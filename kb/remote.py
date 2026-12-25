"""Reading a source on another computer. The package travels to it as the program `ssh <host> python3 -` runs, and is
imported there from memory, so that computer needs Python 3.9 or newer and nothing else, and keeps no copy."""
import contextlib
import dataclasses
import functools
import importlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import traceback

import kb
from kb import COMMAND
from kb.mask import holds_secret, id_names, mask, mask_all, memo, secret_in_id
from kb.paths import Paths
from kb.sources import Gone, Item, Progress

# What ssh prints when the computer is off the network, as when a laptop sleeps (before the read, or during it: "Timeout,
# server HOST not responding" once its keep-alives go unanswered). A refused login is a fault.
OFF_NETWORK = re.compile(r"Operation timed out|Connection timed out|No route to host|Host is down|Network is unreachable"
                         r"|Timeout, server \S+ not responding")
# A link that dies during a read, as when the laptop sleeps, ends after about a minute of unanswered keep-alives, so
# its ssh exits and the connection closes instead of waiting for TCP to give up hours later.
KEEPALIVE = ["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
STDERR_TAIL = 600
# SSH can exit 0 after a partial list. A non-JSON line cannot be mistaken for an event or an id.
END = f"#{COMMAND}-end\n"
BOOTSTRAP = """
import importlib.abc, importlib.util, sys


class _Memory(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name in SOURCES:
            return importlib.util.spec_from_loader(name, self, is_package=SOURCES[name][0])
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        is_package, text = SOURCES[module.__name__]
        exec(compile(text, module.__name__.replace(".", "/") + (".py" if not is_package else "/__init__.py"), "exec"),
             module.__dict__)


sys.meta_path.insert(0, _Memory())
from kb.remote import serve
sys.exit(serve(REQUEST))
"""


class HostAway(RuntimeError):
    """ssh could not reach the computer."""


class InterruptedRead(HostAway):
    """The computer went away after it started sending data."""


@functools.lru_cache(maxsize=1)
def package_sources():
    root = pathlib.Path(kb.__file__).parent
    found = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).with_suffix("")
        if "_vendor" in rel.parts:
            continue
        is_package = rel.name == "__init__"
        name = ".".join(rel.parts[:-1] if is_package else rel.parts)
        found[name] = (is_package, path.read_text(encoding="utf-8"))
    return found


def script(request):
    # ascii(), not repr(): the far side reads this from stdin, where Python 3.9 on macOS refuses a non-ASCII byte.
    return (f"SOURCES = {ascii(package_sources())}\nREQUEST = {ascii(request)}\n{BOOTSTRAP}").encode("ascii")


def encode(event):
    if isinstance(event, Item):
        return json.dumps({**event._asdict(), "ts": mask(str(event.ts)), "title": mask(event.title),
                           "content": mask(event.content), "meta": mask_all(event.meta)})
    if isinstance(event, Gone):
        return json.dumps({"source_id": event.source_id, "delete": True, "mark": event.mark})
    return json.dumps({"mark": event.mark})


def decode(line):
    """An event from one line a remote run printed. Raises ValueError on anything else."""
    data = json.loads(line)
    if not isinstance(data, dict) or "mark" not in data:
        raise ValueError("not an event: " + repr(mask_all(data))[:200])
    if set(data) == {"mark"}:
        return Progress(data["mark"])
    if data.get("delete") is True and isinstance(data.get("source_id"), str):
        return Gone(data["source_id"], data["mark"])
    try:
        return Item(**data)
    except TypeError:
        raise ValueError("not an event: " + repr(mask_all(data))[:200]) from None


def serve(request):
    """The far side: run one source with the request's options and print its events or ids, one JSON line each. A
    failure prints a masked traceback, because the reading side quotes this computer's stderr."""
    try:
        return _serve(request)
    except Exception:
        sys.stderr.write(mask(traceback.format_exc()))
        return 1


def indexed_memo(path):
    """kb.mask.memo(path) with an index on the day each entry was last used. Every open drops the entries unused for a
    month, and without the index it read the whole file to find them: 8.6 s on a 4 GB file, 14 times an ingest."""
    if os.path.exists(path):
        with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(path, timeout=2)) as db:
            db.execute("CREATE INDEX IF NOT EXISTS memo_used ON memo(used)")
    return memo(path)


def _serve(request):
    if sys.version_info < (3, 9):
        sys.stderr.write(f"{COMMAND} needs Python 3.9 or newer on this computer\n")
        return 3
    from kb import config
    from kb.sources import Excludes, Run
    kind = importlib.import_module(f"kb.sources.{request['type']}").TYPE
    if sys.platform not in kind.platforms:
        sys.stderr.write(mask(f"the {request['type']} source runs only on {', '.join(sorted(kind.platforms))}\n"))
        return 3
    problems = []
    options = config.options_from(kind.Options, request["options"], "options", problems)
    if problems:
        sys.stderr.write(mask("\n".join(problems)) + "\n")
        return 3
    run = Run(options, Excludes(request["exclude"]), request["since"])
    # Items whose id looks like a secret never leave this computer; the reading side would not store them either.
    if request["verb"] == "live_ids":
        lines = (json.dumps(sid) for sid in kind.live_ids(run) if not secret_in_id(sid))
    else:
        lines = (encode(event) for event in kind.extract(run) if not holds_secret(json.dumps(event.mark, default=str))
                 and (isinstance(event, Progress)
                      or not secret_in_id(event.source_id, id_names(getattr(event, "meta", None)))))
    # A source of files on this computer keeps masking's results here, beside the files (kb.mask.memo).
    cache = Paths.for_user().cache_dir / "mask-memo.sqlite"
    kept = indexed_memo(cache) if kind.reads_files else contextlib.nullcontext()
    with kept:
        for line in lines:
            sys.stdout.write(line + "\n")
    sys.stdout.write(END)
    sys.stdout.flush()
    return 0


class SshReader:
    def __init__(self, host):
        self.host = host

    def events(self, source, since):
        for line in self._run(source, "extract", since):
            yield decode(line)

    def live_ids(self, source):
        ids = [json.loads(line) for line in self._run(source, "live_ids", None)]
        if not all(isinstance(sid, str) for sid in ids):
            raise ValueError("a remote listing returned something other than ids")
        return ids

    def _run(self, source, verb, since):
        request = {"verb": verb, "type": source.type_name, "since": since, "exclude": list(source.exclude),
                   "options": json.loads(json.dumps(dataclasses.asdict(source.options)))}
        with tempfile.TemporaryFile() as program, tempfile.TemporaryFile() as err:
            program.write(script(request))
            program.seek(0)
            try:
                proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *KEEPALIVE,
                                         self.host.ssh, self.host.python, "-"], stdin=program, stdout=subprocess.PIPE, stderr=err,
                                        text=True, encoding="utf-8", errors="replace")
            except OSError as exc:
                raise RuntimeError(mask(f"ssh did not start: {exc}")) from None
            line = ""
            try:
                for line in proc.stdout:
                    if line != END and line.endswith("\n"):
                        yield line
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            finally:
                proc.stdout.close()
            if proc.wait() != 0 or line != END:
                err.seek(0)
                stderr = mask(err.read().decode(errors="replace"))[-STDERR_TAIL:]
                away = proc.returncode == 255 and OFF_NETWORK.search(stderr)
                cut = "" if line == END else " before the end of its answer"
                failed = mask(f"ssh {self.host.name} exited {proc.returncode}{cut}: {stderr}")
                if away and line:
                    raise InterruptedRead(failed)
                raise (HostAway if away else RuntimeError)(failed)
