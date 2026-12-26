import json
import logging
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from kb import config, ingest, search, store
from kb.sources import Excludes, Gone, Item, Progress, Run, antigravity
from kb.sources.antigravity import TYPE, Options

LOG = logging.getLogger("superhistory-test-antigravity")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


def make_summaries_db(app_dir, rows, changed=None):
    """`changed` is each row's last_modified_time; without it the table has no such column."""
    os.makedirs(app_dir, exist_ok=True)
    path = os.path.join(app_dir, "conversation_summaries.db")
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', "
        "workspace_uris TEXT NOT NULL DEFAULT '[]', "
        "parent_conversation_id TEXT NOT NULL DEFAULT '', "
        "nesting_depth INTEGER NOT NULL DEFAULT 0)"
    )
    for row in rows:
        db.execute(
            "INSERT INTO conversation_summaries(conversation_id, title, workspace_uris, parent_conversation_id, "
            "nesting_depth) VALUES (?, ?, ?, ?, ?)", row
        )
    if changed:
        db.execute("ALTER TABLE conversation_summaries ADD COLUMN last_modified_time datetime")
        db.execute("UPDATE conversation_summaries SET last_modified_time=?", (changed,))
    db.commit()
    db.close()
    return path


def turns(prompt, reply="On it.", ts="2026-11-30T10:00:00Z", model="gemini-4-neon"):
    return [
        {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": ts,
         "content": f"<USER_REQUEST>\n<t3_code_instructions>\nLONG HARNESS RULES\n</t3_code_instructions>\n\n"
                    f"<user_request>\n{prompt}\n</user_request><runtime_info>info</runtime_info>\n</USER_REQUEST>\n"
                    f"<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-30.\n</ADDITIONAL_METADATA>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-30T10:00:05Z",
         "model": model, "thinking": "SECRET_INTERNAL_THOUGHT", "content": reply, "tool_calls": []},
    ]


class AntigravityCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.root = os.path.join(self.home, ".gemini", "antigravity")
        os.makedirs(self.root)
        patch = mock.patch.dict(os.environ, {"HOME": self.home})
        patch.start()
        self.addCleanup(patch.stop)

    def write_session(self, conv_id, records, filename="transcript_full.jsonl", root=None, mtime=None):
        path = os.path.join(root or self.root, "brain", conv_id, ".system_generated", "logs", filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def run_type(self, since=None, patterns=(), **opts):
        opts.setdefault("roots", (self.root,))
        return list(TYPE.extract(Run(Options(**opts), Excludes(patterns), since)))

    def items(self, **kw):
        return {e.source_id: e for e in self.run_type(**kw) if isinstance(e, Item)}


class ReadingTest(AntigravityCase):
    def test_summaries_are_read_from_a_folder_whose_name_holds_uri_characters(self):
        app_dir = os.path.join(self.tmp.name, "app #1 ?x %41")
        make_summaries_db(app_dir, [("c1", "Odd Folder Title", "[]", "", 0)])
        self.assertEqual(antigravity._load_summaries(app_dir)["c1"]["title"], "Odd Folder Title")

    def test_conversation_extracts_clean_turns_tools_and_summary_metadata(self):
        cid = "aaaaaaaa-0000-4000-8000-000000000001"
        make_summaries_db(self.root, [
            (cid, "Fix Flaky Zebra Test", json.dumps(["file:///work/my%20app"]), "", 0),
        ])
        records = [
            *turns("Fix the flaky zebra test", reply="Checking test now."),
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-30T10:00:10Z",
             "model": "gemini-4-neon", "thinking": "HIDDEN_THINKING", "content": "",
             "tool_calls": [
                 {"name": "read_file", "args": {"Path": '"/work/my app/tests/test_zebra.py"'}},
                 {"name": "run_command", "args": {"CommandLine": "pytest -k zebra"}},
             ]},
            {"step_index": 3, "type": "GENERIC", "source": "MODEL", "created_at": "2026-11-30T10:00:12Z",
             "status": "DONE", "content": "Created At: 2026-11-30\nCompleted At: 2026-11-30\ndef test_zebra(): pass"},
            {"step_index": 4, "type": "GENERIC", "source": "MODEL", "created_at": "2026-11-30T10:00:15Z",
             "status": "ERROR", "error": "AssertionError: zebra stripes", "content": ""},
            {"step_index": 5, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-11-30T10:00:16Z",
             "content": "SYSTEM_NOISE_BODY"},
            {"step_index": 6, "type": "CHECKPOINT", "source": "SYSTEM", "created_at": "2026-11-30T10:00:17Z",
             "content": "CHECKPOINT_NOISE"},
        ]
        path = self.write_session(cid, records)
        item = self.items()[cid]
        self.assertEqual(item.title, "Fix Flaky Zebra Test")
        self.assertEqual(item.ts, "2026-11-30T10:00:17Z")
        self.assertEqual(item.meta, {"path": path, "cwd": "/work/my app", "started": "2026-11-30T10:00:00Z",
                                     "model": "gemini-4-neon"})
        self.assertTrue(item.content.startswith("Antigravity session in /work/my app (gemini-4-neon)\n\n"))
        for kept in ("USER: Fix the flaky zebra test", "ASSISTANT: Checking test now.",
                     "TOOL read_file: /work/my app/tests/test_zebra.py", "TOOL run_command: pytest -k zebra",
                     "RESULT: def test_zebra(): pass", "ERROR: AssertionError: zebra stripes"):
            self.assertIn(kept, item.content)
        for dropped in ("LONG HARNESS RULES", "ADDITIONAL_METADATA", "SECRET_INTERNAL_THOUGHT", "HIDDEN_THINKING",
                        "SYSTEM_NOISE_BODY", "CHECKPOINT_NOISE", "Created At:"):
            self.assertNotIn(dropped, item.content)

    def test_prefers_full_transcript_and_falls_back_to_compact(self):
        self.write_session("both", turns("from compact"), filename="transcript.jsonl")
        self.write_session("both", turns("from full"), filename="transcript_full.jsonl")
        self.write_session("compact-only", turns("only compact"), filename="transcript.jsonl")
        got = self.items()
        self.assertIn("USER: from full", got["both"].content)
        self.assertNotIn("from compact", got["both"].content)
        self.assertIn("USER: only compact", got["compact-only"].content)

    def test_marks_subagents_from_summaries_db_or_delegated_prompt(self):
        make_summaries_db(self.root, [
            ("nested", "Nested Worker", '["file:///work/app"]', "parent-1", 1),
            ("top", "Top Chat", '["file:///work/app"]', "", 0),
        ])
        self.write_session("nested", turns("do the work"))
        self.write_session("top", turns("why is backup off?"))
        self.write_session("delegated", turns('[T3 Code: the agent in T3 thread "abc" sent this message]\n\nAct as the research sub-agent.'))
        got = self.items()
        self.assertTrue(got["nested"].meta.get("subagent"))
        self.assertFalse(got["top"].meta.get("subagent", False))
        self.assertTrue(got["delegated"].meta.get("subagent"))

    def test_glob_roots_excludes_and_watermark_work(self):
        acp = os.path.join(self.home, ".t3-v2", "userdata", "providers", "antigravity", "hash1", "antigravity-acp")
        make_summaries_db(acp, [
            ("keep", "Keep Me", json.dumps([f"file://{self.home}/code/public"]), "", 0),
            ("skip", "Private", json.dumps([f"file://{self.home}/code/private-client"]), "", 0),
        ])
        now = time.time()
        self.write_session("keep", turns("public task"), root=acp, mtime=now - 10)
        self.write_session("skip", turns("secret task"), root=acp, mtime=now - 10)
        self.write_session("empty", [{"type": "SYSTEM_MESSAGE", "content": "nothing"}], root=acp, mtime=now - 10)
        glob_root = os.path.join(self.home, ".t3-v2", "userdata", "providers", "antigravity", "*", "antigravity-acp")
        events = self.run_type(roots=(glob_root,), patterns=("~/code/private-client",))
        self.assertEqual([e.source_id for e in events if isinstance(e, Item)], ["keep"])
        self.assertEqual([e.source_id for e in events if isinstance(e, Gone)], ["skip"])
        self.assertTrue(any(isinstance(e, Progress) for e in events))
        # Since watermark newer than mtime yields no items.
        self.assertEqual(self.items(roots=(glob_root,), since=now), {})

    def test_tool_input_secrets_and_auth_codes_are_masked_or_dropped(self):
        records = [
            *turns("Why does the verification code email never arrive?"),
            {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-11-30T10:00:08Z",
             "content": "Your verification code is 482913."},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T10:00:10Z",
             "tool_calls": [{"name": "custom_tool", "args": {"body": "ghp_" + "A1" * 12}}]},
        ]
        self.write_session("sec", records)
        content = self.items()["sec"].content
        self.assertNotIn("482913", content)
        self.assertIn("verification code email never arrive", content)
        self.assertNotIn("A1A1A1", content)
        self.assertIn("[masked]", content)

    def test_end_to_end_ingest_and_search(self):
        make_summaries_db(self.root, [("s1", "Zebra Debug", '["file:///work/app"]', "", 0)])
        self.write_session("s1", turns("debug zebra stripes", reply="Fixed the zebra stripes bug."))
        cfg = config.parse(f'machine = "m1"\n[sources.antigravity]\nroots = [{json.dumps(self.root)}]\n')
        db = store.connect(os.path.join(self.tmp.name, "kb.sqlite"))
        self.addCleanup(db.close)
        self.assertEqual(ingest.run(db, cfg, LOG, with_summaries=False), 0)
        hits = search.search(db, "zebra stripes")
        self.assertEqual([h["source"] for h in hits], ["antigravity"])
        self.assertEqual(hits[0]["title"], "Zebra Debug")

    def test_a_summary_row_that_changes_after_the_transcript_stopped_brings_the_session_back(self):
        now = time.time()
        for sid in ("renamed", "private", "still"):
            self.write_session(sid, turns(f"debug the {sid} zebra"), mtime=now - 7200)
        cfg = config.parse(f'machine = "m1"\n[sources.antigravity]\nroots = [{json.dumps(self.root)}]\n'
                           'exclude = ["~/code/private-client"]\n')
        db = store.connect(os.path.join(self.tmp.name, "kb.sqlite"))
        self.addCleanup(db.close)

        def titles():
            self.assertEqual(ingest.run(db, cfg, LOG, with_summaries=False), 0)
            return dict(db.execute("SELECT source_id, title FROM docs WHERE source='antigravity'"))
        self.assertEqual(titles(), {f"m1:{sid}": f"debug the {sid} zebra" for sid in ("renamed", "private", "still")})
        # As Antigravity writes it, with nine digits of a second.
        stamp = time.strftime("%Y-%m-%d %H:%M:%S.123456789+00:00", time.gmtime(now + 5))
        make_summaries_db(self.root, [
            ("renamed", "Zebra Debug", '["file:///work/app"]', "", 0),
            ("private", "Client Work", json.dumps([f"file://{self.home}/code/private-client"]), "", 0),
        ], stamp)
        self.assertEqual(titles(), {"m1:renamed": "Zebra Debug", "m1:still": "debug the still zebra"})

    def test_a_summary_row_with_an_old_time_or_none_that_reads_brings_nothing_back(self):
        now = time.time()
        for n, stamp in enumerate(("2026-01-01 10:00:00.5+00:00", "0001-01-01 00:00:00+00:00", "soon", None)):
            root = os.path.join(self.tmp.name, f"app{n}")
            self.write_session("s1", turns("debug zebra"), root=root, mtime=now - 7200)
            make_summaries_db(root, [("s1", "Zebra Debug", "[]", "", 0)], stamp)
            with self.subTest(stamp=stamp):
                self.assertEqual(self.items(since=now - 3600, roots=(root,)), {})
                self.assertEqual(self.items(roots=(root,))["s1"].title, "Zebra Debug")

    def test_without_summaries_db_uses_first_prompt_and_preserves_line_separators(self):
        records = turns("first\u2028second\x85third\nsecond line", reply="done\u2029now")
        records[0]["content"] = (
            "<USER_REQUEST>\nkeep <t3_code_instructions>literal\n"
            "<ADDITIONAL_METADATA>\nclock\n</ADDITIONAL_METADATA>\n"
            "first\u2028second\x85third\n</USER_REQUEST>"
        )
        self.write_session("plain", records)
        item = self.items()["plain"]
        self.assertIsNone(item.meta["cwd"])
        self.assertIn("keep <t3_code_instructions>literal", item.content)
        self.assertNotIn("clock", item.content)
        self.assertIn("first\u2028second\x85third", item.content)
        self.assertIn("done\u2029now", item.content)


if __name__ == "__main__":
    unittest.main()
