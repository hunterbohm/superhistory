"""tests/run.py, which splits the suite into CI's shards: every test runs in exactly one, and a shard that runs other
tests than it was given fails."""
import collections
import contextlib
import io
import os
import trace
import unittest

from tests import run


class Sample(unittest.TestCase):
    """Tests for the runner to run in a process of its own."""

    def test_one(self):
        pass

    def test_two(self):
        pass


class SplitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tests = run.discover()
        cls.units = run.units(cls.tests, run.load_timings())

    def test_every_shard_count_runs_each_discovered_test_exactly_once(self):
        found = [run.test_name(t) for t in self.tests]
        self.assertEqual(len(found), len(set(found)), "discovery gives each test one name")
        self.assertGreater(len(found), 2000)
        for shards in (1, 8):
            for workers in (1, 2, 3):
                with self.subTest(shards=shards, workers=workers):
                    given = []
                    for shard in run.partition(self.units, shards, workers):
                        workers_names, timed_names = run.plan(shard, workers)
                        self.assertTrue(all(workers_names), "no worker is given no tests")
                        self.assertLessEqual(len(workers_names), workers)
                        given += [name for names in workers_names for name in names] + timed_names
                    self.assertEqual(collections.Counter(given), collections.Counter(found))

    def test_the_split_is_the_same_each_time(self):
        again = run.units(run.discover(), run.load_timings())
        first = [[u.names for u in shard] for shard in run.partition(self.units, 8, 2)]
        self.assertEqual([[u.names for u in shard] for shard in run.partition(again, 8, 2)], first)

    def test_a_class_s_tests_stay_together_in_its_process(self):
        for shard in run.partition(self.units, 8, 2):
            workers_names, timed_names = run.plan(shard, 2)
            for names in workers_names + [timed_names]:
                classes = [name.rsplit(".", 1)[0] for name in names]
                runs = [c for i, c in enumerate(classes) if i == 0 or classes[i - 1] != c]
                self.assertEqual(len(runs), len(set(runs)), "each class's tests are next to each other")

    def test_a_unit_s_tests_are_all_timed_or_all_not(self):
        timed = {run.test_name(t) for t in self.tests if run.timed(t)}
        mixed = [u.key for u in self.units if {name in timed for name in u.names} != {u.timed}]
        self.assertEqual(mixed, [])
        self.assertTrue(any(u.timed for u in self.units) and not all(u.timed for u in self.units))

    def test_clocked_classes_are_timed_and_others_not(self):
        timed = {f"{type(t).__module__}.{type(t).__qualname__}" for t in self.tests if run.timed(t)}
        for name in ("tests.sync.test_egress.HideTimeTest",  # reads the CPU clock in the test
                     "tests.test_mask_speed.CostTest",  # a module function that reads the clock
                     "tests.test_wrappings.ReviewElevenTest"):  # a cap scaled by this machine's speed
            self.assertIn(name, timed)
        for name in ("tests.sync.test_egress.HideBarTest", "tests.test_write_fuzz.WriteSequenceFuzz",
                     "tests.test_run.SplitTest"):
            self.assertNotIn(name, timed)


class NeededTest(unittest.TestCase):
    """What a change needs run: every test but those only the mask can change, when it left alone all they use."""
    MASK = "tests.test_mask.LinearTimeTest.test_every_shape_is_linear_up_to_a_megabyte"
    # Held to an older mask, loaded by its path from tests/fixtures.
    FROZEN = "tests.test_mask_speed.SameAsBeforeTest.test_every_output_and_origin_is_the_one_from_before"
    # The mask and the store; a file read by its path; a process of its own.
    OTHERS = {"tests.test_store.RemaskTest.test_remask_removes_old_values_from_rows_and_index",
              "tests.test_name.ProductNameTest.test_the_product_name_is_written_only_in_its_constants",
              "tests.test_run.RunTest.test_a_shard_that_runs_its_tests_passes",
              "tests.test_search.FtsQueryTest.test_only_stopwords_gives_empty_query"}

    @classmethod
    def setUpClass(cls):
        cls.tests = run.discover()

    def needed(self, *changed):
        return {run.test_name(t) for t in run.needed(self.tests, changed)}

    def test_a_change_beside_the_mask_leaves_out_its_tests_alone(self):
        kept = self.needed("kb/search.py", "tests/test_search.py", "README.md")
        self.assertFalse({self.MASK, self.FROZEN} & kept)
        self.assertLessEqual(self.OTHERS, kept)

    def test_a_change_to_what_the_mask_s_tests_share_leaves_out_nothing(self):
        for path in ("kb/mask.py", "kb/gitleaks.py", "kb/__init__.py", "tests/fixtures/main_mask.py",
                     "tests/samples.py", "tests/run.py", ".github/workflows/ci.yml", "pyproject.toml"):
            with self.subTest(path):
                self.assertEqual(run.needed(self.tests, ["kb/search.py", path]), self.tests)

    def test_a_change_to_a_file_of_the_mask_s_tests_keeps_those_that_use_it(self):
        self.assertIn(self.MASK, self.needed("tests/test_mask.py"))
        kept = self.needed("tests/test_mask_speed.py")
        self.assertNotIn(self.MASK, kept)
        # tests/test_mask_split.py takes `session` and `before` from it.
        self.assertLessEqual({self.FROZEN, "tests.test_mask_split.SameWithTheShortcutsOffTest."
                              "test_every_output_and_origin_is_the_one_read_without_the_shortcuts"}, kept)

    def test_the_mask_s_tests_run_no_other_code_of_the_package(self):
        # The rule goes by names, so a call the names hide is looked for by running a few that take little time.
        took = run.load_timings()
        few = [t for t in self.tests if run.only_the_mask(t) and took.get(run.test_name(t), 1) < 0.02][::20]
        self.assertGreater(len(few), 10)
        tracer = trace.Trace(count=0, countfuncs=1)
        tracer.runfunc(lambda: [t.run(unittest.TestResult()) for t in few])
        kb = os.path.join(run.ROOT, "kb") + os.sep
        ran = {os.path.relpath(file, run.ROOT).replace(os.sep, "/") for file, _, _ in tracer.results().calledfuncs
               if file.startswith(kb)}
        self.assertLessEqual(ran, set(run.MASK))
        self.assertIn("kb/mask.py", ran)


class RunTest(unittest.TestCase):
    def shard(self, workers_names, timed_names=()):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = run.run_shard(workers_names, list(timed_names))
        return code, out.getvalue()

    def test_a_shard_that_runs_its_tests_passes(self):
        code, out = self.shard([["tests.test_run.Sample.test_one"]], ["tests.test_run.Sample.test_two"])
        self.assertEqual(code, 0, out)
        self.assertIn("2 of 2 tests ran; passed", out)

    def test_a_module_that_fails_to_import_is_a_unit_and_fails(self):
        # As discovery makes it for a test file that raises on import.
        failed = unittest.loader._make_failed_import_test("tests.no_such_module", unittest.TestSuite)[0]
        units = run.units(run.flatten(failed), {})
        self.assertEqual([u.names for u in units], [["tests.no_such_module"]])
        code, out = self.shard(*run.plan(units, 2))
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)

    def test_a_shard_that_runs_more_tests_than_it_was_given_fails(self):
        # A class's name runs both its tests, where the shard was given one.
        code, out = self.shard([["tests.test_run.Sample"]])
        self.assertEqual(code, 1)
        self.assertIn("2 of 1 tests ran", out)

    def test_no_worker_starts_with_no_tests_and_a_shard_with_none_fails(self):
        with self.assertRaises(AssertionError):
            run._run_one([], "empty")
        self.assertEqual(self.shard([])[0], 1)

    def test_ran_reads_unittest_s_count(self):
        self.assertEqual(run._ran("...\n----\nRan 1 test in 0.001s\n\nOK\n"), 1)
        self.assertEqual(run._ran("Ran 12 tests in 3.2s\n"), 12)
        self.assertIsNone(run._ran("Traceback (most recent call last):\n"))


if __name__ == "__main__":
    unittest.main()
