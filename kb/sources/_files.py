import os
import re
import time
from datetime import datetime, timezone

from kb import mask as masking
from kb.sources import SPACE, Item

MAX_BYTES = 1_000_000
FILENAME_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T_-](\d{2})(\d{2}))?(?!\d)")
FRONT_DATE = re.compile(rf"^(?:date|created){SPACE}*:{SPACE}*(.*)$", re.I)
ANY_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")
DELIMITER = re.compile(r"---[ \t]*\r?")


def clip(text, limit):
    """kb.mask.clip(), with the masked text kept in the memo file (kb.mask.memo) where one is open, however short the
    text is: mask() keeps none under MEMO_LEAST characters. An agent session is read whole each time it grows, and most
    of its tool calls and results are short, so masking them again was most of the work of reading it again."""
    memo = masking._MEMO
    if memo.file is None or len(text) >= masking.MEMO_LEAST:
        return masking.clip(text, limit)
    found = memo.get("text", text)
    if found is None:
        found = masking.mask(text)
        memo.put("text", text, found)
    return found if len(found) <= limit else found[:limit] + " …"


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(m):
    y, mo, d, hh, mm = m.groups()
    try:
        if hh is None:
            return _iso(datetime(int(y), int(mo), int(d), tzinfo=timezone.utc))
        return _iso(datetime(int(y), int(mo), int(d), int(hh), int(mm)))
    except ValueError:
        return None


def frontmatter(text):
    """The lines between a first line of `---` and the next line of `---`, or "". Only a line feed ends a line here,
    so `---` followed by U+2028 or a form feed is no delimiter."""
    first, _, rest = text.partition("\n")
    if DELIMITER.fullmatch(first):
        lines = rest.split("\n")
        for i, line in enumerate(lines):
            if DELIMITER.fullmatch(line):
                return "\n".join(lines[:i])
    return ""


def item_ts(stem, text, mtime):
    m = FILENAME_DATE.match(stem)
    if m:
        ts = _stamp(m)
        if ts:
            return ts
    for line in frontmatter(text).split("\n"):  # YAML breaks lines at line feeds, not at U+2028
        fm = FRONT_DATE.match(line)
        m = fm and ANY_DATE.search(fm.group(1))
        if m:
            ts = _stamp(m)
            if ts:
                return ts
    return _iso(datetime.fromtimestamp(mtime, timezone.utc))


def walk(root, excluded, exts, since=None, complete=False, prefix=""):
    """Yield (absolute path, relative posix path, stat, changed) for every wanted file; with `prefix`, the files read
    as if `root` were at that path inside the folder (kb.sources.notes' mounts).

    A rename keeps a file's mtime, and renaming a folder touches none of the files inside, so a file also counts
    as changed when its own ctime or any ancestor folder's mtime/ctime is newer than `since`.
    A complete walk raises on a folder it cannot read.
    """
    def newer(st, floor):
        return floor is None or max(st.st_mtime, st.st_ctime) > floor

    def scan(path, rel, touched):
        try:
            entries = list(os.scandir(path))
        except OSError:
            if complete:
                raise
            return
        for e in entries:
            erel = f"{rel}/{e.name}" if rel else e.name
            if e.is_symlink() or excluded(erel):
                continue
            if e.is_dir():
                yield from scan(e.path, erel, touched or newer(e.stat(), since))
            elif e.name.endswith(exts):
                st = e.stat()
                yield e.path, erel, st, touched or newer(st, since)
    yield from scan(root, prefix, newer(os.stat(root), since))


def extract_tree(root, since, excluded, exts, large, url=None, prefix="", label=None):
    """An Item for each wanted file that changed. The relative path of each file over MAX_BYTES, changed or not, is
    added to the set `large` instead."""
    started = time.time() - 60
    label = label or os.path.basename(root.rstrip("/"))
    for path, rel, st, changed in walk(root, excluded, exts, since, prefix=prefix):
        if st.st_size > MAX_BYTES:
            large.add(rel)
            continue
        if not changed:
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        if "\0" in text:
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        folder = rel.rpartition("/")[0]
        meta = {"path": path}
        if url:
            meta["url"] = url(rel)
        yield Item(rel, item_ts(stem, text, st.st_mtime), stem, f"{label}/{folder}".rstrip("/") + "\n\n" + text,
                   meta, started)


def live_ids(root, excluded, exts, prefix=""):
    """{relative path: size} of every wanted file, one over MAX_BYTES too, so a copy stored before it grew is kept."""
    return {rel: st.st_size for _, rel, st, _ in walk(root, excluded, exts, complete=True, prefix=prefix)}
