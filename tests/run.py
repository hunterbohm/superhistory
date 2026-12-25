"""The whole suite split into balanced shards, each run on a few processes at once, for CI.

`python -m tests.run --shard 3/8 --workers 2` runs the third of eight shards. Every shard finds the tests the way
`python -m unittest discover -s tests -t .` does, and every shard computes the same split, so the eight together run
each discovered test exactly once. `--list` prints the split instead of running it.

How the split is made:
- A unit is a TestCase class's tests, or a single test of a class heavier than SPLIT_CLASS seconds, so one heavy class
  cannot hold up a shard. A module that fails to import is a unit too, and its run fails loudly.
- A unit's weight is the sum of its tests' seconds in tests/timings.json; a test missing from it weighs DEFAULT_SECONDS.
- A test is timed when its code reads a clock (CPU time, a wall clock, or a cap scaled by this machine's speed), or its
  setUp, or a function, method, class or constant it names does. A class's timed tests are a unit apart from its
  others. Timed units run one after another in a process of their own, after the rest, so no other test competes for
  the CPU while they are timed. The rest are shared among the workers.
- The units go to shards heaviest first, each to the shard with the least work so far: first the timed units, by
  their weight, then the untimed ones, each adding its weight divided by the workers. Ties go to the lower shard, so
  the split is the same on every machine.

A shard fails if any of its processes fails, or if the tests its processes ran are not the tests it was given.

`--changed-since REF` leaves out the tests only the mask can change (only_the_mask) when nothing they use changed since
REF. CI asks for it on a pull request alone: main and the nightly run every test.
"""
import argparse
import ast
import functools
import json
import os
import re
import subprocess
import sys
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIMINGS = os.path.join(ROOT, "tests", "timings.json")
DEFAULT_SECONDS = 1.0  # a test timings.json does not know yet
SPLIT_CLASS = 60.0  # a class heavier than this is scheduled test by test
# What marks code that times itself: a CPU or wall clock read, or a cap scaled by this machine's speed (tests/speed.py).
CLOCK = re.compile(r"process_time|perf_counter|monotonic\(|time\.time\(|scaled\(")
NAME = re.compile(r"[A-Za-z_]\w*")
ATTRIBUTE = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)")


def discover():
    """Every test, in the order `unittest discover` runs them."""
    return flatten(unittest.defaultTestLoader.discover(os.path.join(ROOT, "tests"), top_level_dir=ROOT))


def flatten(suite):
    if isinstance(suite, unittest.TestSuite):
        return [test for item in suite for test in flatten(item)]
    return [suite]


def failed_import(test):
    return type(test).__name__ == "_FailedTest"


def test_name(test):
    """The name `python -m unittest` runs the test by. A module that failed to import runs by its own name, which
    fails the same way."""
    return test._testMethodName if failed_import(test) else test.id()


_FILES = {}


def _definitions(module_name):
    """{qualified name: source} for every class, function and assignment at the top of a module or a class's body, the
    module read once. (inspect.getsource reads the whole file again for each class before Python 3.13, which took a
    minute and a half over this suite.)"""
    if module_name not in _FILES:
        found = {}
        path = getattr(sys.modules.get(module_name), "__file__", None)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            lines = text.splitlines()

            def visit(node, prefix):
                for child in ast.iter_child_nodes(node):
                    if not hasattr(child, "lineno"):
                        continue
                    first = min([child.lineno] + [d.lineno for d in getattr(child, "decorator_list", [])])
                    source = "\n".join(lines[first - 1:child.end_lineno])
                    if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        found[prefix + child.name] = source
                        if isinstance(child, ast.ClassDef):
                            visit(child, prefix + child.name + ".")
                    elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                        for target in child.targets if isinstance(child, ast.Assign) else [child.target]:
                            for name in ast.walk(target):
                                if isinstance(name, ast.Name):
                                    found[prefix + name.id] = source
            visit(ast.parse(text), "")
        except (OSError, TypeError, SyntaxError, ValueError):
            pass
        _FILES[module_name] = found
    return _FILES[module_name]


def _ours(module_name):
    """Whether a module is the tests package's. This runner reads a clock only to report how long a shard took."""
    return (module_name or "").split(".")[0] == "tests" and module_name != "tests.run"


def _chain(cls):
    """(module, qualified name) of each class cls is made of that the tests package defines, cls first."""
    return [(c.__module__, c.__qualname__) for c in cls.__mro__ if _ours(c.__module__)]


def _reached(roots, chain):
    """(module, qualified name, source) of each of roots, pairs of the first two, and of everything they name. A name
    is looked up on the test's classes (chain), in the module that names it, as a function or class it imports from the
    tests package, and as `module.name` for a module of the tests package it imports. Of another test class, only what
    is used (`OtherTest.helper`) counts, not the whole class with its own timed tests."""
    seen, todo = set(), list(roots)
    while todo:
        module_name, qualname = node = todo.pop()
        if node in seen:
            continue
        seen.add(node)
        source = _definitions(module_name).get(qualname)
        if source is None:
            continue
        yield module_name, qualname, source
        module = sys.modules.get(module_name)
        for name in set(NAME.findall(source)):
            for owner, cq in chain:
                if f"{cq}.{name}" in _definitions(owner):
                    todo.append((owner, f"{cq}.{name}"))
            other = getattr(module, name, None)
            if _test_class(other):
                continue  # only what is used of another test class counts, below, not its timed tests
            if name in _definitions(module_name):
                todo.append((module_name, name))
            if (callable(other) and _ours(getattr(other, "__module__", None)) and other.__module__ != module_name
                    and hasattr(other, "__qualname__")):
                todo.append((other.__module__, other.__qualname__))
        for name, attribute in set(ATTRIBUTE.findall(source)):
            other = getattr(module, name, None)
            if isinstance(other, types.ModuleType) and _ours(other.__name__):
                todo.append((other.__name__, attribute))
            elif _test_class(other):
                todo += [(m, f"{cq}.{attribute}") for m, cq in _chain(other)]


def _test_class(obj):
    return isinstance(obj, type) and issubclass(obj, unittest.TestCase) and _ours(obj.__module__)


FIXTURES = ("setUp", "tearDown", "setUpClass", "tearDownClass")


def _code(test):
    """(module, qualified name, source) of the test: its own code, a setUp or tearDown of its classes, and anything
    those name. For a test whose code cannot be found, that of its classes whole."""
    chain = _chain(type(test))
    own = [(m, f"{cq}.{test._testMethodName}") for m, cq in chain if f"{cq}.{test._testMethodName}" in _definitions(m)]
    return _reached(own[:1] + [(m, f"{cq}.{f}") for m, cq in chain for f in FIXTURES] if own else chain, chain)


def timed(test):
    """Whether the test reads a clock. A module that failed to import times nothing."""
    return not failed_import(test) and any(CLOCK.search(source) for _, _, source in _code(test))


MASK = ("kb/__init__.py", "kb/mask.py", "kb/gitleaks.py")
MASK_MODULES = ("kb", "kb.mask", "kb.gitleaks")
# Code that may reach more than it names: another module of kb, a process, or a module or file found by its path.
ELSEWHERE = re.compile(r"\bkb\.(?!mask\b|gitleaks\b)[a-z_]|\bfrom kb import (?!(?:mask|gitleaks)\b(?! *,))"
                       r"|\bsubprocess\b|sys\.executable|run_cli|\bimport_module\b")
BY_PATH = re.compile(r"spec_from_file|__file__|\bopen\(|read_text|\bPath\(")
# These load an older mask from tests/fixtures under a constant's name, or hold code as text to mask. One left out of
# the set, or renamed, only has more tests run.
KNOWN = {"tests.speed._frozen_mask", "tests.test_mask_against_today._main", "tests.test_mask_speed._load",
         "tests.test_mask_speed.SNIPPETS"}


@functools.lru_cache(maxsize=None)
def _imports(module_name):
    """The modules of the tests package a module's file imports, at its top or inside a function."""
    with open(sys.modules[module_name].__file__, encoding="utf-8") as fh:
        nodes = [n for n in ast.walk(ast.parse(fh.read())) if isinstance(n, (ast.Import, ast.ImportFrom))]
    named = {f"{n.module}.{a.name}" if isinstance(n, ast.ImportFrom) else a.name for n in nodes for a in n.names}
    named |= {n.module for n in nodes if isinstance(n, ast.ImportFrom)}
    return {name for name in named if name in sys.modules and _ours(name)}


def _with_imports(module_name):
    """The module, and all of the tests package that it imports and they import."""
    seen, todo = set(), [module_name]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += _imports(name)
    return seen


def only_the_mask(test):
    """Whether kb/mask.py and kb/gitleaks.py are all of kb the test can run. A file it reads by its path must be one of
    tests/fixtures, the older masks it is compared with."""
    if failed_import(test):
        return False
    masks = False
    for module_name, qualname, source in _code(test):
        by_path = BY_PATH.search(source) and "fixtures" not in source and f"{module_name}.{qualname}" not in KNOWN
        if by_path or ELSEWHERE.search(source):
            return False
        module = sys.modules.get(module_name)
        for name in set(NAME.findall(source)):
            used = getattr(module, name, None)
            home = used.__name__ if isinstance(used, types.ModuleType) else getattr(used, "__module__", None)
            if isinstance(home, str) and home.split(".")[0] == "kb":
                if home not in MASK_MODULES:
                    return False
                masks = True
    return masks


def changed_since(ref):
    return subprocess.check_output(["git", "diff", "--name-only", "--no-renames", ref, "HEAD"], cwd=ROOT,
                                   universal_newlines=True).splitlines()


def needed(tests, changed):
    """The tests a change to these files can fail: all of them, less those of the mask alone when it left the mask, the
    test files they are in or import, and what every test shares as they were."""
    def shared(path):
        return (path in MASK or path.startswith((".github/", "tests/fixtures/")) or path == "pyproject.toml"
                or path.startswith("tests/") and not os.path.basename(path).startswith("test_"))
    if any(shared(path) for path in changed):
        return tests
    touched = {path[:-3].replace("/", ".") for path in changed if path.endswith(".py")}
    return [t for t in tests if not only_the_mask(t) or _with_imports(type(t).__module__) & touched]


def load_timings(path=TIMINGS):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)["seconds"]
    except FileNotFoundError:
        return {}


ABOUT = ("Seconds each test took, read by tests/run.py to balance CI's shards; only how they compare matters. Measured "
         "on a 4-vCPU Linux VM under Python 3.12, four test modules at once. Remake it with `python -m tests.run "
         "--timings-from LOG...`, each LOG the output of `python3.12 -m unittest --durations 0 <module>`.")
DURATION = re.compile(r"^\s*([\d.]+)s\s+\S+ \(([\w.]+)\)\s*$", re.M)


def write_timings(logs, tests, path=TIMINGS):
    """timings.json from `unittest --durations 0` logs. A test of a logged module that its log leaves out took under
    a millisecond, which unittest does not list."""
    seconds = {}
    for log in logs:
        with open(log, encoding="utf-8", errors="replace") as fh:
            for took, name in DURATION.findall(fh.read()):
                seconds[name] = round(float(took), 3)
    logged = {name.rsplit(".", 2)[0] for name in seconds}
    for test in tests:
        name = test_name(test)
        if name not in seconds and type(test).__module__ in logged:
            seconds[name] = 0.0
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"about": ABOUT, "seconds": dict(sorted(seconds.items()))}, fh, indent=0)
        fh.write("\n")
    return seconds


class Unit:
    """Tests that go to one shard together: a class, a single test, or a module that failed to import."""

    def __init__(self, key, names, seconds, is_timed, index):
        self.key, self.names, self.seconds, self.timed = key, names, seconds, is_timed
        self.index = index  # where its first test comes in discovery's order

    def cost(self, workers):
        return self.seconds if self.timed else self.seconds / workers


def units(tests, timings):
    """The tests as units, in discovery's order: each class's untimed tests, and its timed tests, each tests by test
    when the class is heavier than SPLIT_CLASS."""
    by_class, position = {}, {}
    for n, test in enumerate(tests):
        key = test_name(test) if failed_import(test) else f"{type(test).__module__}.{type(test).__qualname__}"
        by_class.setdefault(key, []).append(test)
        position[id(test)] = n
    out = []
    for key, members in by_class.items():
        heavy = sum(timings.get(test_name(t), DEFAULT_SECONDS) for t in members) > SPLIT_CLASS
        for is_timed in (False, True):
            group = [t for t in members if timed(t) == is_timed]
            if not group:
                continue
            names = [test_name(t) for t in group]
            seconds = [timings.get(name, DEFAULT_SECONDS) for name in names]
            if heavy and len(group) > 1:
                out += [Unit(name, [name], s, is_timed, position[id(t)]) for name, s, t in zip(names, seconds, group)]
            else:
                out.append(Unit(key + (" (timed)" if is_timed else ""), names, sum(seconds), is_timed,
                                position[id(group[0])]))
    return out


def _lpt(items, bins, cost, loads=None):
    """Heaviest first, each to the bin with the least so far; ties go to the lower bin and the earlier unit."""
    loads, out = list(loads or [0.0] * bins), [[] for _ in range(bins)]
    for item in sorted(items, key=lambda u: (-cost(u), u.index)):
        i = min(range(bins), key=lambda b: (loads[b], b))
        loads[i] += cost(item)
        out[i].append(item)
    return out, loads


def partition(all_units, shards, workers):
    """Each shard's units: the timed ones spread evenly first, then the rest around them. How much faster several
    workers are than one depends on the runner's CPU, so the timed time each shard spends alone is kept about the same
    and only the untimed share leans on the guess that W workers are W times as fast."""
    timed_by_shard, loads = _lpt([u for u in all_units if u.timed], shards, lambda u: u.seconds)
    rest, _ = _lpt([u for u in all_units if not u.timed], shards, lambda u: u.seconds / workers, loads)
    return [a + b for a, b in zip(timed_by_shard, rest)]


def _names(some_units):
    """Their test names in discovery's order, so a class's tests run one after another in a process."""
    return [name for unit in sorted(some_units, key=lambda u: u.index) for name in unit.names]


def plan(shard_units, workers):
    """(each worker's test names, the timed test names) for one shard. No worker is given no tests."""
    untimed = [u for u in shard_units if not u.timed]
    groups = [g for g in _lpt(untimed, workers, lambda u: u.seconds)[0] if g]
    return [_names(g) for g in groups], _names([u for u in shard_units if u.timed])


def _ran(output):
    found = re.findall(r"^Ran (\d+) tests? in ", output, re.M)
    return int(found[-1]) if found else None


def _run_one(names, label):
    """Starts `python -m unittest` on names; never with none, since that would discover the whole suite."""
    assert names, "an empty worker would run the whole suite"
    return subprocess.Popen([sys.executable, "-m", "unittest", *names], cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"), label, len(names)


def run_shard(workers_names, timed_names):
    """Runs the workers at once, then the timed tests alone. Returns 0 when every process passed and ran exactly the
    tests it was given."""
    results = []

    def finish(started):
        out = []
        for proc, label, given, began in started:
            output = proc.communicate()[0]
            seconds = time.monotonic() - began
            ran = _ran(output)
            print(f"===== {label}: {given} tests given, {ran} ran, {seconds:.0f} s, exit {proc.returncode} =====")
            print(output, flush=True)
            out.append((label, given, ran, seconds, proc.returncode))
        return out

    started = []
    for i, names in enumerate(workers_names, 1):
        proc, label, given = _run_one(names, f"worker {i}")
        started.append((proc, label, given, time.monotonic()))
    results += finish(started)
    if timed_names:
        proc, label, given = _run_one(timed_names, "timed, alone")
        results += finish([(proc, label, given, time.monotonic())])
    given = sum(r[1] for r in results)
    ran = sum(r[2] or 0 for r in results)
    ok = given > 0 and all(r[4] == 0 and r[2] == r[1] for r in results)
    print("summary: " + ", ".join(f"{label} {seconds:.0f} s ({r} of {g} tests)" for label, g, r, seconds, _ in results)
          + f"; {ran} of {given} tests ran; {'passed' if ok else 'FAILED'}")
    for label, g, r, _, code in results:
        if r != g:
            print(f"{label} was given {g} tests and ran {r}", file=sys.stderr)
    return 0 if ok else 1


def _shard(text):
    i, n = (int(x) for x in text.split("/"))
    if not 1 <= i <= n:
        raise argparse.ArgumentTypeError(f"shard {text}: want i/N with 1 <= i <= N")
    return i, n


def show(shards, workers):
    for i, shard_units in enumerate(shards, 1):
        workers_names, timed_names = plan(shard_units, workers)
        untimed = sum(u.seconds for u in shard_units if not u.timed)
        timed_s = sum(u.seconds for u in shard_units if u.timed)
        print(f"shard {i}: {sum(len(u.names) for u in shard_units)} tests, untimed {untimed:.0f} s over {workers} "
              f"workers, timed {timed_s:.0f} s alone, about {untimed / workers + timed_s:.0f} s")
        for w, names in enumerate(workers_names, 1):
            print(f"  worker {w}: {len(names)} tests")
        print(f"  timed: {len(timed_names)} tests")
        for unit in sorted(shard_units, key=lambda u: -u.seconds):
            print(f"    {unit.seconds:8.1f} s  {'timed ' if unit.timed else ''}{unit.key} ({len(unit.names)})")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests.run", description=__doc__.split("\n")[0])
    parser.add_argument("--shard", type=_shard, default=(1, 1), help="i/N: run the i-th of N shards (default 1/1)")
    parser.add_argument("--workers", type=int, default=4, help="processes at once for the untimed tests (default 4)")
    parser.add_argument("--list", action="store_true", help="print the split, for every shard, and run nothing")
    parser.add_argument("--changed-since", metavar="REF",
                        help="leave out the tests only the mask can change, when nothing they use changed since REF")
    parser.add_argument("--timings-from", nargs="+", metavar="LOG",
                        help="remake tests/timings.json from `unittest --durations 0` logs, and run nothing")
    args = parser.parse_args(argv)
    if args.timings_from:
        print(f"{len(write_timings(args.timings_from, discover()))} tests in {TIMINGS}")
        return 0
    (i, n), workers = args.shard, max(1, args.workers)
    tests = discover()
    if args.changed_since:
        kept = needed(tests, changed_since(args.changed_since))
        print(f"{len(tests) - len(kept)} of {len(tests)} tests left out: only the mask can change them, and it has not")
        tests = kept
    shards = partition(units(tests, load_timings()), n, workers)
    if args.list:
        show(shards, workers)
        return 0
    if not shards[i - 1]:
        print(f"shard {i}/{n} has no tests", file=sys.stderr)
        return 1
    workers_names, timed_names = plan(shards[i - 1], workers)
    return run_shard(workers_names, timed_names)


if __name__ == "__main__":
    sys.exit(main())
