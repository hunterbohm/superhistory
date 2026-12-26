"""Antigravity (Gemini) sessions: one item per conversation under <root>/brain/<id>/.system_generated/logs/.

Reads `transcript_full.jsonl` when present (falling back to `transcript.jsonl`) and enriches title, working folder
(cwd), and subagent flags from the sibling `conversation_summaries.db` when readable. Keeps user messages, assistant
replies, tool calls, and clipped tool results; drops internal thinking, system/checkpoint steps, injected prompt
scaffolding, and auth codes.

The exclude key is the session's working folder (cwd) with the home folder written as "~", such as
"~/code/private-client". A pattern without a slash ("scratch") matches any one folder name in it. A session with no
cwd has the key "". Add the folders to skip under `exclude` in the source's config table.
"""
import contextlib
import glob
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Tuple
from urllib.parse import unquote, urlparse

from kb.ai.cli import WORKDIR_PREFIX
from kb.mask import is_auth_code, mask, mask_all, typed_secrets
from kb.sources import Gone, Item, Progress, SourceType, delegated, epoch, home_key
from kb.sources._files import clip

TOOL_CHARS = 300
ERROR_CHARS = 800
DEFAULT_ROOTS = (
    "~/.gemini/antigravity",
    "~/.gemini/antigravity-cli",
    "~/.t3-v2/userdata/providers/antigravity/*/antigravity-acp",
)
STRIP_BLOCKS = re.compile(
    r"<(t3_code_instructions|runtime_info|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)>.*?</\1>",
    re.S,
)
WRAPPER_TAGS = re.compile(r"</?(?:USER_REQUEST|user_request)>")
TIMING_HEADER = re.compile(r"^(?:(?:Created At|Completed At): [^\n]*\n)+")
TOOL_ARG_KEYS = (
    "CommandLine", "command", "cmd", "Path", "path", "file_path", "pattern",
    "query", "Query", "url", "Url", "Prompt", "prompt", "Description", "description",
)


@dataclass(frozen=True)
class Options:
    roots: Tuple[str, ...] = DEFAULT_ROOTS


def _clip(text, n):
    return clip(text.strip(), n)


def _clean_user_input(text):
    """Strip harness wrappers and injected instructions from a USER_INPUT step."""
    cleaned = STRIP_BLOCKS.sub("", str(text or ""))
    cleaned = WRAPPER_TAGS.sub("", cleaned)
    return cleaned.strip()


def _unquote_arg(value):
    """Antigravity logs sometimes JSON-encode string arg values a second time (e.g. '"/path/to/file"')."""
    if isinstance(value, str) and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return value


def _tool_input(args, name=None):
    if not isinstance(args, dict):
        return str(args or "")
    normalized = {k: _unquote_arg(v) for k, v in args.items()}
    typed = typed_secrets(name, normalized)
    if typed != normalized:
        return json.dumps(mask_all(typed), ensure_ascii=False)
    for key in TOOL_ARG_KEYS:
        if key in normalized:
            value = normalized[key]
            return " ".join(map(str, value)) if isinstance(value, list) else str(value)
    return json.dumps(mask_all(normalized), ensure_ascii=False)


def _cwd_from_uris(raw):
    try:
        uris = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(uris, list):
        return None
    for uri in uris:
        if not isinstance(uri, str):
            continue
        parsed = urlparse(uri)
        if parsed.scheme == "file" and parsed.path:
            return unquote(parsed.path)
        if uri.startswith("/"):
            return uri
    return None


def _changed(text):
    """Epoch seconds of a summary row's own time, or 0 when it has none that can be read. It is written with up to nine
    digits of a second, which Python before 3.11 does not read, so the fraction is dropped."""
    try:
        return epoch(re.sub(r"\.\d+", "", str(text)))
    except (ValueError, OverflowError):
        return 0


def _load_summaries(app_dir):
    """{conversation_id: {title, cwd, subagent, changed}} from conversation_summaries.db when present and readable."""
    db_path = os.path.join(app_dir, "conversation_summaries.db")
    if not os.path.isfile(db_path):
        return {}
    found = {}
    try:
        with contextlib.closing(sqlite3.connect(Path(db_path).absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
            known = {column[1] for column in db.execute("PRAGMA table_info(conversation_summaries)")}
            changed = "last_modified_time" if "last_modified_time" in known else "NULL"
            rows = db.execute(
                f"SELECT conversation_id, title, workspace_uris, parent_conversation_id, nesting_depth, {changed} "
                "FROM conversation_summaries"
            ).fetchall()
    except (sqlite3.Error, OSError):
        return {}
    for cid, title, uris, parent, depth, changed in rows:
        if cid:
            found[cid] = {
                "title": (title or "").strip() or None,
                "cwd": _cwd_from_uris(uris),
                "subagent": bool(parent) or bool(depth),
                "changed": _changed(changed),
            }
    return found


def _iso_mtime(path):
    return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render(path, mark, conv_id=None, summary=None):
    """The Antigravity conversation in `path` as an Item, or None when it holds no user prompt."""
    summary = summary or {}
    conv_id = conv_id or os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    first_prompt = model = first_ts = last_ts = None
    lines = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            ts = o.get("created_at")
            if isinstance(ts, str) and ts:
                first_ts = first_ts or ts
                last_ts = ts
            kind = o.get("type")
            if kind == "USER_INPUT":
                text = _clean_user_input(o.get("content"))
                if not text or is_auth_code(text):
                    continue
                first_prompt = first_prompt or text
                lines.append(f"USER: {text}")
            elif kind == "PLANNER_RESPONSE":
                if not model and isinstance(o.get("model"), str) and o.get("model"):
                    model = o["model"]
                text = str(o.get("content") or "").strip()
                if text and not is_auth_code(text):
                    lines.append(f"ASSISTANT: {text}")
                for tc in o.get("tool_calls") or ():
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    if not name:
                        continue
                    tool_arg = _tool_input(tc.get("args"), name)
                    lines.append(f"TOOL {name}: {_clip(tool_arg, TOOL_CHARS)}")
            elif kind == "GENERIC":
                content = TIMING_HEADER.sub("", str(o.get("content") or "")).strip()
                err = str(o.get("error") or "").strip()
                if err or o.get("status") == "ERROR":
                    body = f"{err}\n{content}".strip() if err and content and err not in content else (err or content)
                    if body:
                        lines.append(f"ERROR: {_clip(body, ERROR_CHARS)}")
                elif content:
                    lines.append(f"RESULT: {_clip(content, TOOL_CHARS)}")
    if not first_prompt:
        return None
    last_ts = last_ts or _iso_mtime(path)
    first_ts = first_ts or last_ts
    cwd = summary.get("cwd")
    raw_title = summary.get("title") or first_prompt
    title = mask(raw_title.splitlines()[0])[:100]
    head = f"Antigravity session in {cwd or '?'}" + (f" ({model})" if model else "")
    meta = {"path": path, "cwd": cwd, "started": first_ts}
    if model:
        meta["model"] = model
    if summary.get("subagent") or delegated(first_prompt):
        meta["subagent"] = True
    return Item(conv_id, last_ts, title, head + "\n\n" + "\n\n".join(lines), meta, mark)


def _expand_roots(roots):
    seen, out = set(), []
    for root in roots:
        expanded = os.path.expanduser(root)
        matches = sorted(glob.glob(expanded)) if any(c in expanded for c in "*?[") else ([expanded] if os.path.isdir(expanded) else [])
        for path in matches:
            if not os.path.isdir(path):
                continue
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                out.append(path)
    return out


def _session_files(app_dir, since, summaries):
    """Yield (conv_id, transcript_path) for sessions in `app_dir` whose transcript or summary row changed after `since`:
    a session's title and folder can come after its last step."""
    brain = app_dir if os.path.basename(app_dir.rstrip("/")) == "brain" else os.path.join(app_dir, "brain")
    try:
        convs = [e for e in os.scandir(brain) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return
    for conv in sorted(convs, key=lambda e: e.name):
        logs_dir = os.path.join(conv.path, ".system_generated", "logs")
        chosen = None
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = os.path.join(logs_dir, name)
            try:
                if os.path.isfile(candidate):
                    chosen = candidate
                    break
            except OSError:
                continue
        if not chosen:
            continue
        try:
            changed = max(os.stat(chosen).st_mtime, summaries.get(conv.name, {}).get("changed", 0))
            if since is not None and changed <= since:
                continue
        except OSError:
            continue
        yield conv.name, chosen


def extract(run):
    started = time.time() - 60
    for root in _expand_roots(run.options.roots):
        app_dir = os.path.dirname(root.rstrip("/")) if os.path.basename(root.rstrip("/")) == "brain" else root
        summaries = _load_summaries(app_dir)
        for conv_id, path in _session_files(root, run.since, summaries):
            try:
                item = render(path, started, conv_id=conv_id, summary=summaries.get(conv_id))
            except OSError:
                continue
            if not item:
                continue
            if run.excludes(home_key(item.meta["cwd"])):
                yield Gone(item.source_id, started)
            else:
                yield item
    yield Progress(started)


TYPE = SourceType(Options, extract, exclude=(WORKDIR_PREFIX + "*",), reads_files=True)
