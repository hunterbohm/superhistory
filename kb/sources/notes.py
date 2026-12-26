import logging
import os
from dataclasses import dataclass, field
from typing import Dict, Literal, Tuple
from urllib.parse import quote

from kb.mask import masked_log
from kb.sources import SourceType
from kb.sources import _files

LOG = masked_log(logging.getLogger("kb.notes"))


@dataclass(frozen=True)
class Options:
    path: str
    extensions: Tuple[str, ...] = (".md",)
    # Pointers open in Obsidian when the folder is a vault (it has .obsidian/), or always, or never.
    links: Literal["auto", "obsidian", "file"] = "auto"
    # Folders kept elsewhere, read as if they were at a path inside this one: {"07 - Agents" = "~/agents"}. Their
    # notes keep that path in their ids, headers and excludes, so a folder moved out of a vault reads as it did, and
    # get only a path, not a link into the vault. A folder at that path inside is read too, and its notes come first:
    # one that an old path or a sync tool makes again, empty or with one note, must not cost the moved ones.
    mounts: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        # Cleaned here, not where they are used: a config this changes is then read in full (ingest.settings_digest), so
        # notes stored under "Agents//sub" are stored under "Agents/sub" before the old ids are pruned.
        cleaned = {_clean(inside): outside for inside, outside in self.mounts.items()}
        if len(cleaned) == len(self.mounts):  # else two name one folder, and cleaning would drop one of them
            object.__setattr__(self, "mounts", cleaned)


def _clean(inside):
    """A mount's path without "." parts and repeated slashes; "./Agents" would match the default exclude ".*"."""
    if os.path.isabs(inside):
        return inside  # _mounts refuses it
    return "/".join(part for part in inside.split("/") if part not in ("", "."))


def _root(options):
    return os.path.expanduser(options.path)


def _url(options):
    root = _root(options)
    if options.links == "file" or (options.links == "auto" and not os.path.isdir(os.path.join(root, ".obsidian"))):
        return None
    vault = quote(os.path.basename(root.rstrip("/")), safe="")
    return lambda rel: f"obsidian://open?vault={vault}&file={quote(os.path.splitext(rel)[0], safe='')}"


def _mounts(options):
    """(folder, the path it is read at) for each mount."""
    for inside, outside in sorted(options.mounts.items()):
        if os.path.isabs(inside) or ".." in inside.split("/") or not _clean(inside):
            raise ValueError(f"a mount's path must be a folder inside {options.path}: {inside!r}")
        yield os.path.expanduser(outside), inside.strip("/")


def _place_changed(root, inside, since):
    """Whether a folder at a mount's path inside, or the nearest one above it, changed after `since`: a note deleted
    there can uncover an older one in the mount."""
    place = os.path.join(root, inside)
    folders = [folder for folder, _, _ in os.walk(place)]
    while not folders:
        place = os.path.dirname(place)
        folders = [place] if os.path.isdir(place) else []
    return any(max(st.st_mtime, st.st_ctime) > since for st in map(os.stat, folders))


def extract(run):
    root, exts = _root(run.options), tuple(run.options.extensions)
    label = os.path.basename(root.rstrip("/"))
    large = set()
    yield from _files.extract_tree(root, run.since, run.excludes, exts, large, _url(run.options))
    own = set(_files.live_ids(root, run.excludes, exts)) if run.options.mounts else ()
    for folder, inside in _mounts(run.options):
        if not run.excludes(inside) and os.path.isdir(folder):
            since = None if run.since and _place_changed(root, inside, run.since) else run.since
            for item in _files.extract_tree(folder, since, run.excludes, exts, large, prefix=inside, label=label):
                if item.source_id not in own:
                    yield item
    if large:
        LOG.warning("%s: skipped %d note%s over %s bytes; a copy stored before one grew is kept", run.options.path,
                    len(large), "s" if len(large) != 1 else "", f"{_files.MAX_BYTES:,}")


def live_ids(run):
    """Every note's id. A mount whose folder is missing raises, as an unreadable folder does, so its notes are kept,
    unless this folder has notes that are read at that path: then it was not moved out yet."""
    exts = tuple(run.options.extensions)
    own = _files.live_ids(_root(run.options), run.excludes, exts)
    ids = set(own)
    for folder, inside in _mounts(run.options):
        moved = os.path.isdir(folder) or not any(
            i.startswith(f"{inside}/") and size <= _files.MAX_BYTES for i, size in own.items())
        if moved and not run.excludes(inside):
            ids.update(_files.live_ids(folder, run.excludes, exts, prefix=inside))
    return ids


TYPE = SourceType(Options, extract, live_ids, exclude=(".*", "node_modules", "*.sync-conflict-*"), summarize=False)
