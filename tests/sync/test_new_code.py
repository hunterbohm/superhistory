"""A recovery code is shown before it can take effect, whatever stops after that, and a clock far ahead stays here."""
import os
import re
import shutil
import tempfile
import unittest

from kb.sync import keys, relay, state
from kb.sync.client import SyncError

from .network import Network, run_cli
from .support import World

LOGIN = ("sync", "login", "--app", "https://app.test", "--relay", "https://relay.test", "--label")
CODE = re.compile(r"VRC1(?:-[0-9A-Z]{1,4})+")
DAY = 86400.0


class ShownCodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="superhistory-new-code-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.net = Network()
        self.fake = self.net.relay

    def kb(self, name, *argv, typed=(), cut=None, lost=True):
        """(exit code, output, the codes in it) of a command on computer `name`. From the first request that starts with
        `cut` on, the connection is down: `lost`, once the server has done that request, else before it gets there."""
        down = []

        def before(method, path, headers):
            if down or (not lost and f"{method} {path}".startswith(cut)):
                down.append(1)
                raise relay.TransportError("the connection is down")

        def after(method, path, status):
            if f"{method} {path}".startswith(cut):
                down.append(1)
                raise relay.TransportError("the answer was lost")
        if cut:
            self.fake.before_hooks.append(before)
            self.fake.after_hooks.append(after)
        try:
            with self.net.wired():
                code, out = run_cli(os.path.join(self.tmp, name), *argv, answers=typed)
        finally:
            self.fake.before_hooks.clear()
            self.fake.after_hooks.clear()
        self.assertEqual(bool(down), bool(cut), out)
        return code, out, CODE.findall(out)

    def set_up(self):
        self.kb("a", *LOGIN, "computer 1")
        return self.kb("a", "sync", "init")[2][0]

    def recovers(self, name, code):
        """The exit code of a recovery with `code` on a new computer, and the code it then shows."""
        self.kb(name, *LOGIN, f"computer {name}")
        rc, out, codes = self.kb(name, "sync", "recover", typed=(code,))
        return rc, codes

    def test_a_first_code_is_shown_when_nothing_after_the_group_works(self):
        self.kb("a", *LOGIN, "computer 1")
        rc, out, codes = self.kb("a", "sync", "init", cut="POST /sync/group")
        self.assertEqual((rc, len(codes)), (1, 1), out)
        self.assertIn("Keep this recovery code", out)
        rc, out, again = self.kb("a", "sync", "init")
        self.assertEqual((rc, again), (0, []), "the group is there, so no other code is made: " + out)
        self.assertEqual(self.recovers("b", codes[0])[0], 0, "the code that was shown opens the group")

    def test_a_first_code_whose_group_was_never_made_gives_way_to_the_next_one(self):
        self.kb("a", *LOGIN, "computer 1")
        first = self.kb("a", "sync", "init", cut="POST /sync/group", lost=False)
        second = self.kb("a", "sync", "init")
        self.assertEqual((first[0], second[0], len(second[2])), (1, 0, 1))
        self.assertNotEqual(first[2], second[2])
        self.assertEqual(self.recovers("b", second[2][0])[0], 0)

    def test_a_replaced_code_is_shown_when_the_upload_after_it_fails(self):
        old = self.set_up()
        rc, out, codes = self.kb("a", "sync", "recovery-code", "--new", cut="PUT /sync/packs/")
        self.assertEqual((rc, len(codes)), (1, 1), out)
        self.assertIn("Keep your old recovery code as well", out)
        self.assertNotEqual(self.recovers("b", old)[0], 0, "the old code is out of effect")
        self.assertEqual(self.recovers("c", codes[0])[0], 0, "the code that was shown opens the group")

    def test_a_replaced_code_is_shown_when_the_answer_to_the_change_is_lost(self):
        self.set_up()
        rc, out, codes = self.kb("a", "sync", "recovery-code", "--new", cut="POST /sync/rotate")
        self.assertEqual((rc, len(codes)), (1, 1), out)
        self.assertEqual(self.kb("a", "sync")[0], 0)
        self.assertEqual(self.recovers("b", codes[0])[0], 0, "the code that was shown opens the group")

    def test_a_change_the_relay_never_got_leaves_the_old_code_in_effect(self):
        old = self.set_up()
        rc, out, codes = self.kb("a", "sync", "recovery-code", "--new", cut="POST /sync/rotate", lost=False)
        self.assertEqual(rc, 1)
        self.assertIn("Keep your old recovery code as well", out)
        for code, says in ((codes[0], "is not the one in effect"), (old, "is in effect")):
            rc, out, _ = self.kb("a", "sync", "recover", typed=(code,))
            self.assertEqual(rc, 0)
            self.assertIn(f"That recovery code {says}", out)
        self.assertEqual(self.recovers("b", old)[0], 0)

    def test_a_recovery_shows_its_code_and_can_be_finished_wherever_it_stopped(self):
        # The answer to the change is lost, or the change landed and the upload after it fails.
        for cut in ("POST /sync/rotate", "PUT /sync/packs/"):
            with self.subTest(cut):
                self.setUp()
                old = self.set_up()
                self.kb("b", *LOGIN, "computer 2")
                rc, out, codes = self.kb("b", "sync", "recover", typed=(old,), cut=cut)
                self.assertEqual((rc, len(codes)), (1, 1), out)
                self.assertIn("Keep both recovery codes", out)
                self.assertNotEqual(self.recovers("c", old)[0], 0, "the old code is out of effect")
                rc, out, again = self.kb("b", "sync", "recover", typed=(old,))
                self.assertEqual((rc, again), (0, []), out)
                self.assertIn("That recovery code is not the one in effect", out)
                self.assertIn("That recovery code is in effect", self.kb("b", "sync", "recover", typed=(codes[0],))[1])
                self.assertEqual(self.recovers("d", codes[0])[0], 0, "the code that was shown opens the group")

    def test_a_recovery_that_stops_before_its_change_starts_again(self):
        old = self.set_up()
        self.kb("b", *LOGIN, "computer 2")
        for cut, shown in (("PUT /v1/roster", 0), ("POST /sync/rotate", 1)):
            rc, out, codes = self.kb("b", "sync", "recover", typed=(old,), cut=cut, lost=False)
            self.assertEqual((rc, len(codes)), (1, shown), out)
            rc, out, _ = self.kb("b", "sync")
            self.assertEqual(rc, 1)
            self.assertIn("not in the sync group yet. Run `superhistory sync recover`", out)
        self.assertEqual(self.recovers("b", old)[0], 0)

    def test_a_computer_in_a_group_with_others_has_nothing_to_recover(self):
        world = World()
        self.addCleanup(world.close)
        (a, b), code = world.group("computer 1", "computer 2")
        with self.assertRaisesRegex(SyncError, "nothing to recover"):
            a.client.recover(code, world.browser())
        self.assertIsNone(b.sync().stalled, "and nobody was removed")

    def test_no_code_is_shown_when_the_change_is_never_asked_for(self):
        self.set_up()
        rc, out, codes = self.kb("a", "sync", "recovery-code", "--new", cut="GET /sync/state")
        self.assertEqual((rc, codes), (1, []))
        self.assertNotIn("Keep your old", out)

    def test_each_try_shows_its_own_code_and_the_last_one_is_in_effect(self):
        self.set_up()
        turned_back = []

        def before(method, path, headers):
            if (method, path) == ("POST", "/sync/rotate") and not turned_back:
                turned_back.append(1)
                raise relay.RelayError(409, "version_changed")
        self.fake.before_hooks.append(before)
        rc, out, codes = self.kb("a", "sync", "recovery-code", "--new")
        self.assertEqual((rc, len(codes), len(set(codes))), (0, 2, 2), out)
        self.assertIn("This code replaces the one above", out)
        self.assertNotEqual(self.recovers("b", codes[0])[0], 0)
        self.assertEqual(self.recovers("c", codes[1])[0], 0)

    def test_a_computer_removed_between_two_tries_gets_no_part_of_the_code_that_lands(self):
        world = World()
        self.addCleanup(world.close)
        (a, b, c), _ = world.group("computer 1", "computer 2", "computer 3")
        real, seen, answers = a.client.relay.rotate, [], []

        def rotate(*args, **kwargs):
            if not answers:  # the keys of this try are already locked to computer 2 as well
                c.client.remove("computer 2", world.browser(), clear=False)
            try:
                result = real(*args, **kwargs)
            except relay.RelayError as exc:
                answers.append(exc.status)
                raise
            answers.append(200)
            return result
        a.client.relay.rotate = rotate
        code = a.client.new_recovery_code(seen.append)
        self.assertEqual((answers, len(seen), seen[-1]), ([409, 200], 2, code))
        self.assertNotEqual(*seen)
        d = world.computer("computer 4")
        d.login()
        with self.assertRaises(keys.Refused):
            d.client.recover(seen[0], world.browser())
        d.client.recover(code, world.browser())


class ClockAheadTest(unittest.TestCase):
    def test_a_clock_far_ahead_does_not_stop_the_group(self):
        world = World()
        self.addCleanup(world.close)
        (a, b), _ = world.group("computer 1", "computer 2")
        a.offset = 30 * DAY
        first = a.item("notes", "first", "written while the clock is 30 days ahead")
        self.assertIsNone(a.sync().stalled)
        self.assertTrue(a.client.compact())
        a.offset = 0.0
        self.assertIsNone(a.sync().stalled, "its own pack is one it takes back")
        second = b.item("notes", "second", "from the other computer")
        self.assertIsNone(b.sync().stalled)
        self.assertIsNone(a.sync().stalled)
        self.assertTrue(b.has("notes", first) and a.has("notes", second))
        a.item("notes", "first", "written once the clock is right")
        a.sync()
        b.sync()
        self.assertEqual(b.text("notes", first)["rows"], ["written once the clock is right"])

    def test_the_relays_clock_does_not_date_a_record(self):
        world = World()
        self.addCleanup(world.close)
        (a, b), _ = world.group("computer 1", "computer 2")

        class Early:
            date = 0.0
            request = staticmethod(world.fake.request)
        a.client.relay.t = Early()
        key = a.item("notes", "first", "made up")
        a.sync()
        self.assertGreater(state.version(a.db, ("item", "notes", key, ""))[0], (world.now - 60) * 1000)

    def test_the_transport_reads_the_servers_clock_from_its_answers(self):
        for said, read in (("Sat, 26 Dec 2026 07:28:00 GMT", 1798270080), ("soon", None), (None, None)):
            with self.subTest(said):
                self.assertEqual(relay._epoch(said), read)
        fake = Network().relay
        url, server = fake.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        transport = relay.HttpTransport(url)
        self.assertIsNone(relay.App(transport).now_ms(), "nothing asked yet")
        transport.request("GET", "/healthz")
        self.assertAlmostEqual(relay.App(transport).now_ms() / 1000, fake.clock(), delta=60)


if __name__ == "__main__":
    unittest.main()
