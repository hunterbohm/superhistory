"""The source contract. A source type is a module here that defines TYPE, a SourceType:

    @dataclass(frozen=True)
    class Options:            # the config keys of a [sources.NAME] table, with their defaults
        path: str

    def extract(run):         # yields Item, Gone or Progress events
        ...

    TYPE = SourceType(Options, extract, live_ids=None, exclude=(".*",))

The module's name is the type's name, so adding a type needs no list edit. Sources only read: they never write to,
lock or change what they read, and they drop 2FA and password-reset messages one message at a time.
"""
import fnmatch
import importlib
import os
import pkgutil
import re
from datetime import datetime, timezone
from typing import Any, Callable, FrozenSet, Iterable, Iterator, NamedTuple, Optional, Tuple, Union

Mark = Union[int, float, str]

# Whitespace inside one line: \s also matches U+2028, U+2029, U+0085, the control characters that break lines, and
# \x1f, none of which is a space in mail or YAML.
SPACE = r"[^\S\n\r\x0b\x0c\x1c-\x1f\x85\u2028\u2029]"


class Item(NamedTuple):
    source_id: str      # unique within the source; the runner adds "<machine>:"
    ts: str             # ISO 8601 UTC
    title: str
    content: str
    meta: dict          # url and/or path for the pointer, and anything else worth keeping
    mark: Mark          # how far this run read; the largest mark of a run is the next run's `since`


class Gone(NamedTuple):
    """The item left the source, such as a mail thread now skipped."""
    source_id: str
    mark: Mark


class Progress(NamedTuple):
    """Moves the watermark past a stretch with nothing to store."""
    mark: Mark


Event = Union[Item, Gone, Progress]


class Run(NamedTuple):
    options: Any                  # the type's Options, parsed from the config
    excludes: "Excludes"
    since: Optional[Mark]         # the last run's largest mark, or None on the first run
    model: Any = None             # the AI plug-in, for types that need one
    plugins_dir: str = ""         # the folder source plug-ins are run from, for the plugin type
    # The time an item is stored under, given its source_id, or None: for a source whose listing names an item's time,
    # to read only what changed. Known only where the store is, so never on another computer.
    stored: Callable[[str], Optional[str]] = lambda source_id: None


class SourceType(NamedTuple):
    Options: type
    extract: Callable[[Run], Iterator[Event]]
    # Every current source_id, so removed items get pruned.
    live_ids: Optional[Callable[[Run], Iterable[str]]] = None
    exclude: Tuple[str, ...] = ()
    summarize: bool = True
    # Text other people wrote (mail, texts): its summaries keep only decisions and paths, never "a command that worked".
    others_wrote: bool = False
    needs_model: bool = False
    platforms: FrozenSet[str] = frozenset({"darwin", "linux"})
    # For a source that reads an online account rather than this computer (Gmail, GitHub): Options -> a key naming
    # the account, such as "gmail:sam@example.com", or None when the options do not say which account. One computer
    # reads each account, so its items have one writer; the Sync client uses the key to refuse a second reader.
    account: Optional[Callable[[Any], str]] = None
    # For a source whose watermark must never pass an item that was not stored: any item the store refuses fails the run
    # and nothing of the run is kept, instead of the item being skipped with a warning.
    all_or_nothing: bool = False
    # For a source that reads files on the computer that reads it, as agent sessions are: masking keeps its results in
    # a file on that computer too (kb.mask.memo), so a session read again is masked again only where it grew.
    reads_files: bool = False


def iso(seconds):
    """A UTC time to the second, as items store it, from epoch seconds."""
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text):
    """Epoch seconds from an ISO 8601 time ending in Z or an offset."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def type_names():
    return tuple(sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_")))


def load_type(name):
    """The SourceType named `name`, or None."""
    if name not in type_names():
        return None
    return importlib.import_module(f"{__name__}.{name}").TYPE


class Excludes:
    """Glob patterns over a slash-separated key, such as a note's path inside its folder. A pattern without a slash
    matches any one part of the key ("node_modules", ".*"). A pattern with one matches from the start of the key, where
    * stays inside one part and ** spans parts ("Journal/2025", "Archive/**/old"). A match on a folder covers
    everything under it."""

    def __init__(self, patterns):
        self.patterns = tuple(patterns)
        # One regex of each sort, asked once a part and once a key: a walk asks about every file in a folder, every run.
        globs = [p.strip("/") for p in self.patterns]
        names = [fnmatch.translate(g) for g in globs if "/" not in g]
        paths = [_path_regex(g) for g in globs if "/" in g]
        self._name = re.compile("|".join(names)).match if names else None
        self._path = re.compile(rf"(?:{'|'.join(paths)})(?:/[\s\S]*)?").fullmatch if paths else None

    def __call__(self, key):
        parts = [part for part in key.split("/") if part]
        if self._name and any(map(self._name, parts)):
            return True
        return bool(self._path and parts and self._path("/".join(parts)))


def home_key(path, home=None):
    """A path with the home folder written as "~", which is what patterns such as "~/code/old-client" match."""
    path = str(path or "")
    home = (home or os.path.expanduser("~")).rstrip("/")
    if home and path.rstrip("/") == home:
        return "~"
    if home and path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


# The opening lines of a prompt one agent hands another: a delegated task, a code review round, a judge's brief. The
# session it starts is a helper run whose words repeat its parent's, so search ranks it lower and summarize skips it.
# Only wording that agents write and people do not: an owner may well type "Review PR <url>" himself.
DELEGATED = re.compile(
    r"^(?:\[T3 Code: the agent in T3 thread |Act as the [\w-]+ sub-agent\b"
    r"|Read ~/\.claude/plugins/marketplaces/\S*worker\.md|You own the .{1,80}\btrack\b|Round \d+ review of PR\b"
    r"|Review this PR\. Reply AGREE|Not a PR review\.|Codex review of\b)", re.M)
# How far into a prompt its opening lines may run: a note a tool puts first, such as T3 Code's, comes before them.
DELEGATED_CHARS = 600


def delegated(prompt):
    """Whether `prompt`, a session's first message, is a task another agent handed this one."""
    return bool(DELEGATED.search(str(prompt or "")[:DELEGATED_CHARS]))


def _path_regex(pattern):
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)
