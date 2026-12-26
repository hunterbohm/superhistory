import json
import logging
import os
import random
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from kb import search, store
from tests import legacy_store


def iso(delta=timedelta(0)):
    return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def long_body(term):
    return f"{term} leads the first line\n" + "padding line of ordinary text\n" * 200


def summary_row(kind, text):
    return {"kind": kind, "ts": iso(), "title": kind, "content": text, "metadata": {}}


# The version an earlier mask() recorded on its rows.
STALE = "0123456789abcdef"


class TempDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "data", "superhistory.sqlite")
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)

    def add(self, sid, content, title="t", ts=None, source="s", meta=None):
        changed = store.store_item(self.db, source, sid, ts or iso(), title, content, meta or {})
        self.db.commit()
        return changed

    def rows(self, **where):
        sql = "SELECT kind, source, source_id, title, content, metadata FROM docs"
        if where:
            sql += " WHERE " + " AND ".join(f"{k}=?" for k in where)
        return self.db.execute(sql + " ORDER BY id", tuple(where.values())).fetchall()

    def fts_ids(self, term):
        return sorted(r[0] for r in self.db.execute(
            "SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?", (f'"{term}"',)))

    def assert_fts_consistent(self):
        self.db.execute("INSERT INTO docs_fts(docs_fts) VALUES('integrity-check')")


class ConnectTest(TempDB):
    def test_creates_missing_folders_and_reopens_with_data(self):
        self.add("a", "kept across connections")
        self.db.close()
        again = store.connect(self.path)
        self.addCleanup(again.close)
        self.assertEqual(again.execute("SELECT content FROM docs").fetchall(), [("kept across connections",)])

    def test_a_store_can_live_in_memory(self):
        db = store.connect(":memory:")
        self.addCleanup(db.close)
        store.store_item(db, "notes", "a", "2026-01-01T00:00:00Z", "a", "kept in memory", {})
        self.assertEqual(db.execute("SELECT content FROM docs").fetchall(), [("kept in memory",)])
        with self.assertRaises(FileNotFoundError):  # SQLite takes "" for a store it throws away
            store.connect("")

    def test_readonly_connection_reads_but_cannot_write(self):
        self.add("a", "readable")
        ro = store.connect(self.path, readonly=True)
        self.addCleanup(ro.close)
        self.assertEqual(ro.execute("SELECT count(*) FROM docs").fetchone()[0], 1)
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("DELETE FROM docs")

    def test_exclusive_lock_is_held_by_one_run_at_a_time(self):
        lock = os.path.join(self.tmp.name, "data", "superhistory.lock")
        with store.exclusive(lock) as first:
            self.assertTrue(first)
            with store.exclusive(lock) as second:
                self.assertFalse(second)
        with store.exclusive(lock) as again:
            self.assertTrue(again)


def without_indexes(path):
    """Leaves the store at `path` as a version before docs_brief and docs_item_masked left it: neither, and
    docs_item."""
    with sqlite3.connect(path) as raw:
        raw.executescript("DROP INDEX docs_brief; DROP INDEX docs_item_masked; "
                          "CREATE INDEX docs_item ON docs(source, source_id, kind);")
    raw.close()


class IndexTest(TempDB):
    """Two indexes say which item, kind and mask version a row has without reading its text. A writer adds them to a
    store from before them; until one has, a reader answers the same from the rows."""

    def chunks(self, count, version=None):
        text = "an ordinary line of a session\n" * 1300
        self.db.executemany(
            "INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
            "VALUES ('raw', 's', 'long', ?, 't', ?, ?, ?)",
            [(iso(), text, json.dumps({"chunk": n, "chunks": count}), version or store.VERSION) for n in range(count)])
        self.db.commit()
        return [r[0] for r in self.db.execute("SELECT id FROM docs WHERE source_id = 'long' ORDER BY id")]

    def reader(self):
        self.db.close()
        db = store.connect(self.path, readonly=True)
        self.addCleanup(db.close)
        return db

    def test_a_writer_adds_them_to_a_store_from_before_them(self):
        self.add("a", "short note")
        self.db.close()
        without_indexes(self.path)
        again = store.connect(self.path)
        self.addCleanup(again.close)
        names = {name for (name,) in again.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertLessEqual({"docs_brief", "docs_item_masked"}, names)
        self.assertNotIn("docs_item", names, "docs_item_masked answers what it did")

    def test_a_reader_of_a_store_from_before_them_tells_current_and_unversioned_rows_the_same(self):
        self.add("a", "short note")
        self.add("b", long_body("kumquat"))
        chunks = self.chunks(3)
        stale = self.chunks(2, version=STALE)[len(chunks):]
        ids = [r[0] for r in self.db.execute("SELECT id FROM docs ORDER BY id")]
        with_them = store.current(self.db, ids), store.unversioned(self.db, ids)
        self.assertFalse(with_them[0] & set(chunks + stale), "one stale chunk makes every chunk of its item old")
        self.assertTrue(with_them[0])
        self.db.close()
        without_indexes(self.path)
        db = store.connect(self.path, readonly=True)
        self.addCleanup(db.close)
        self.assertEqual(store.by_id(db), "")
        self.assertEqual((store.current(db, ids), store.unversioned(db, ids)), with_them)

    def test_telling_whether_a_chunk_is_current_does_not_read_its_items_text(self):
        # Each chunk's text fills ten pages, and a row's mask version comes after its text. Read from the rows, the
        # question costs every page of the item; from the index, a handful.
        first = self.chunks(150)[:1]

        def cost(db):
            def once():
                start = time.perf_counter()
                for _ in range(20):
                    self.assertEqual(store.current(db, first), set(first))
                return time.perf_counter() - start
            return min(once() for _ in range(3))

        with_them = cost(self.reader())
        without_indexes(self.path)
        from_the_rows = cost(store.connect(self.path, readonly=True))
        self.assertLess(with_them * 5, from_the_rows)


class ChunkTest(unittest.TestCase):
    def assert_lossless_and_bounded(self, text):
        parts = store.chunk(text)
        self.assertTrue(parts)
        self.assertTrue(all(len(p) <= 4000 for p in parts), [len(p) for p in parts])
        self.assertEqual("".join(parts), text)
        return parts

    def test_short_text_is_one_chunk(self):
        self.assertEqual(store.chunk("hello"), ["hello"])
        self.assertEqual(store.chunk("x" * 4000), ["x" * 4000])

    def test_just_over_the_limit_splits(self):
        parts = self.assert_lossless_and_bounded("x\n" * 2001)
        self.assertEqual(len(parts), 2)

    def test_many_lines(self):
        text = "".join(f"line {i} " + "w" * (i % 97) + "\n" for i in range(3000))
        parts = self.assert_lossless_and_bounded(text)
        self.assertGreater(len(parts), 5)

    def test_one_line_longer_than_the_limit(self):
        for n in (4001, 8000, 8001, 12345):
            with self.subTest(n):
                self.assert_lossless_and_bounded("y" * n)

    def test_long_line_between_normal_lines(self):
        text = "head\n" + "z" * 9000 + "\ntail\n"
        parts = self.assert_lossless_and_bounded(text)
        self.assertIn("head\n", parts[0])
        self.assertTrue(parts[-1].endswith("tail\n"))

    def test_odd_line_breaks_and_unicode(self):
        text = ("a\r\nb\x0bc\x0cd eé\U0001f600\n" * 800) + "no newline at end"
        self.assert_lossless_and_bounded(text)

    def test_random_inputs(self):
        rng = random.Random(7)
        alphabet = "ab \n\t.é"
        for _ in range(60):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(3900, 20000))) + "!"
            self.assert_lossless_and_bounded(text)


class StoreItemTest(TempDB):
    def test_short_item_is_one_doc_row(self):
        self.assertTrue(self.add("a", "short body", title="Title", meta={"url": "http://x"}))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        kind, source, sid, title, content, meta = rows[0]
        self.assertEqual((kind, source, sid, title, content), ("doc", "s", "a", "Title", "short body"))
        self.assertIn('"url": "http://x"', meta)
        self.assertIn('"hash"', meta)

    def test_a_secret_with_a_line_separator_inside_is_masked_whole(self):
        for separator in ("\u2028", "\u2029", "\x85"):
            for text in (f"export password=abc{separator}def12345", f"export password={separator}password"):
                self.add("sep", text)
                stored = self.db.execute("SELECT content FROM docs WHERE source_id='sep'").fetchone()[0]
                self.assertEqual(stored, "export password=[masked]", repr(text))

    def test_a_long_items_text_comes_back_whole_from_its_chunks(self):
        for tail in ("\u2028", "\n   \n", "\u2029\x85"):
            body = "x" * 8000 + tail
            self.add("whole", body)
            rid = self.db.execute("SELECT id FROM docs WHERE source_id='whole' LIMIT 1").fetchone()[0]
            self.assertEqual("".join(r[4] for r in store.item_rows(self.db, rid)), body, repr(tail))

    def test_long_item_is_raw_chunks_only(self):
        body = "".join(f"line {i}\n" for i in range(2000))
        self.assertGreater(len(body), 4000)
        self.add("big", body)
        rows = self.rows()
        self.assertGreater(len(rows), 1)
        self.assertEqual({r[0] for r in rows}, {"raw"})
        self.assertTrue(all(len(r[4]) <= 4000 for r in rows))
        self.assertEqual("".join(r[4] for r in rows), body)
        chunks = [self.db.execute("SELECT json_extract(metadata,'$.chunk'), json_extract(metadata,'$.chunks') "
                                  "FROM docs WHERE id=?", (i,)).fetchone()
                  for i in range(1, len(rows) + 1)]
        self.assertEqual(chunks, [(i, len(rows)) for i in range(len(rows))])

    def test_item_rows_returns_the_whole_item_in_chunk_order_from_any_row(self):
        body = "".join(f"line {i}\n" for i in range(2000))
        self.add("big", body)
        self.add("other", "unrelated")
        store.replace_rows(self.db, "s", "big", [summary_row("atom", "a fact")], kinds=("atom",))
        self.db.commit()
        atom_id = self.db.execute("SELECT id FROM docs WHERE kind='atom'").fetchone()[0]
        for rid in (1, atom_id):
            with self.subTest(rid):
                self.assertEqual("".join(r[4] for r in store.item_rows(self.db, rid)), body)

    def test_item_rows_of_a_short_item_is_its_doc(self):
        self.add("a", "just this")
        rows = store.item_rows(self.db, 1)
        self.assertEqual([(r[1], r[3], r[4]) for r in rows], [("s", "t", "just this")])

    def test_rerun_is_a_noop(self):
        self.assertTrue(self.add("a", "same body", title="same"))
        before = self.db.execute("SELECT id FROM docs").fetchall()
        self.assertFalse(self.add("a", "same body", title="same"))
        self.assertEqual(self.db.execute("SELECT id FROM docs").fetchall(), before)

    def test_rerun_of_long_item_is_a_noop(self):
        body = long_body("needle")
        self.assertTrue(self.add("a", body))
        ids = self.db.execute("SELECT id FROM docs").fetchall()
        self.assertFalse(self.add("a", body))
        self.assertEqual(self.db.execute("SELECT id FROM docs").fetchall(), ids)

    def test_title_change_counts_as_change(self):
        self.add("a", "body", title="one")
        self.assertTrue(self.add("a", "body", title="two"))
        self.assertEqual([r[3] for r in self.rows()], ["two"])

    def test_changed_content_replaces_item_rows(self):
        self.add("a", long_body("alpha"))
        self.add("b", "other item")
        self.assertTrue(self.add("a", "now short and about beta"))
        rows = self.rows(source_id="a")
        self.assertEqual([(r[0], r[4]) for r in rows], [("doc", "now short and about beta")])
        self.assertEqual(len(self.rows(source_id="b")), 1)

    def test_changed_long_content_keeps_summaries_until_it_turns_short(self):
        self.add("a", long_body("alpha"))
        store.replace_rows(self.db, "s", "a", [summary_row("segment", "segment summary"),
                                               summary_row("atom", "atom fact")], kinds=store.SUMMARY_KINDS)
        self.db.commit()
        self.assertTrue(self.add("a", long_body("gamma")))
        kinds = [r[0] for r in self.rows(source_id="a")]
        self.assertEqual((kinds.count("segment"), kinds.count("atom"), kinds.count("doc")), (1, 1, 0))
        self.assertTrue(self.add("a", "rewritten into a short doc"))
        self.assertEqual([r[0] for r in self.rows(source_id="a")], ["doc"])

    def test_replace_rows_only_touches_given_kinds(self):
        self.add("a", long_body("alpha"))
        raw_before = len(self.rows(kind="raw"))
        store.replace_rows(self.db, "s", "a", [summary_row("segment", "s1"), summary_row("atom", "a1")],
                           kinds=store.SUMMARY_KINDS)
        store.replace_rows(self.db, "s", "a", [summary_row("atom", "a2")], kinds=("atom",))
        self.assertEqual(len(self.rows(kind="raw")), raw_before)
        self.assertEqual([r[4] for r in self.rows(kind="segment")], ["s1"])
        self.assertEqual([r[4] for r in self.rows(kind="atom")], ["a2"])
        store.replace_rows(self.db, "s", "a", [], kinds=("raw",))
        self.assertEqual(len(self.rows(kind="raw")), 0)
        self.assertEqual(len(self.rows(kind="segment")), 1)

    def test_replace_rows_leaves_other_items_alone(self):
        self.add("a", "one")
        self.add("b", "two")
        store.replace_rows(self.db, "s", "a", [], kinds=store.ITEM_KINDS)
        self.assertEqual([r[2] for r in self.rows()], ["b"])

    def test_same_source_id_in_two_sources_is_two_items(self):
        self.add("a", "one", source="gmail")
        self.add("a", "two", source="vault")
        self.assertFalse(self.add("a", "one", source="gmail"))
        self.assertEqual(len(self.rows()), 2)

    def test_secrets_never_reach_the_table(self):
        self.add("a", "deploy with sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx and password: sw0rdfish9",
                 title="key ghp_" + "A1b2C3d4E5" * 4)
        text = " ".join(" ".join(map(str, r)) for r in self.rows())
        for secret in ("sk-ant-api03", "sw0rdfish9", "ghp_"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.fts_ids("sw0rdfish9"), [])

    def test_masked_secret_rotation_is_not_a_change(self):
        self.add("a", "deploy key sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx")
        self.assertFalse(self.add("a", "deploy key sk-ant-api03-ZzYyXxWwVvUuTtSsRrQqPpOo"))

    def test_title_is_cut_to_300(self):
        self.add("a", "body", title="T" * 500)
        self.assertEqual(len(self.rows()[0][3]), 300)

    def test_delete_item_removes_every_kind(self):
        self.add("a", long_body("alpha"))
        store.replace_rows(self.db, "s", "a", [summary_row("atom", "y")], kinds=("atom",))
        self.add("b", "keep")
        store.delete_item(self.db, "s", "a")
        self.assertEqual([r[2] for r in self.rows()], ["b"])

    def test_watermarks_round_trip(self):
        self.assertIsNone(store.get_watermark(self.db, "s", "k"))
        store.set_watermark(self.db, "s", "k", 12.5)
        store.set_watermark(self.db, "s", "k", 99.25)
        self.assertEqual(store.get_watermark(self.db, "s", "k"), "99.25")

    def test_watermarks_are_kept_per_source_and_key(self):
        store.set_watermark(self.db, "s", "k", "1")
        store.set_watermark(self.db, "s", "other", "2")
        store.set_watermark(self.db, "t", "k", "3")
        self.assertEqual([store.get_watermark(self.db, *sk) for sk in (("s", "k"), ("s", "other"), ("t", "k"))],
                         ["1", "2", "3"])


class ListedAgainTest(TempDB):
    """Most sources list items the store holds already. Nothing about one that is stored as given is masked again."""
    LONG = "plain words about lunch plans. " * 400

    def store(self, content, meta=None, title="Plan"):
        return store.store_item(self.db, "vault", "plan.md", "2026-10-01T00:00:00Z", title, content, meta or {"path": "a"})

    def rows(self):
        return self.db.execute("SELECT kind, ts, title, content, metadata, masked FROM docs ORDER BY id").fetchall()

    def test_an_unchanged_item_is_not_masked_again(self):
        for content in ("short words", self.LONG):
            with self.subTest(size=len(content)):
                self.assertTrue(self.store(content))
                before = self.rows()
                with mock.patch.object(store, "mask", wraps=store.mask) as mask, \
                        mock.patch.object(store, "mask_with_origin", wraps=store.mask_with_origin) as origin:
                    self.assertFalse(self.store(content))
                mask.assert_not_called()
                origin.assert_not_called()
                self.assertEqual(self.rows(), before)

    def test_a_secret_is_masked_each_time_it_is_listed(self):
        text = "password=x7Rt9Lm2Qp\n" + self.LONG
        for content in (text[:200], text):
            with self.subTest(size=len(content)):
                self.store(content)
                before = self.rows()
                self.assertFalse(self.store(content))
                self.assertEqual(self.rows(), before)
                self.assertNotIn("x7Rt9Lm2Qp", str(before))

    def test_new_metadata_is_masked_and_stored(self):
        self.store(self.LONG)
        self.assertTrue(self.store(self.LONG, {"path": "b", "note": "password=x7Rt9Lm2Qp"}))
        stored = [json.loads(row[4]) for row in self.rows()]
        self.assertEqual({m["path"] for m in stored}, {"b"})
        self.assertNotIn("x7Rt9Lm2Qp", str(stored))
        self.assertFalse(self.store(self.LONG, {"path": "b", "note": "password=x7Rt9Lm2Qp"}))

    def test_an_item_with_a_row_of_another_mask_version_is_masked_again(self):
        self.store(self.LONG)
        self.db.execute("UPDATE docs SET masked='older' WHERE id=(SELECT max(id) FROM docs)")
        with mock.patch.object(store, "mask", wraps=store.mask) as mask:
            self.store(self.LONG)
        mask.assert_called()


class MovedItemTest(TempDB):
    def metas(self, kind):
        return [json.loads(r[5]) for r in self.rows(kind=kind)]

    def test_a_moved_file_points_to_its_new_path(self):
        self.add("a", "same words", meta={"path": "/old/Notes/a.md"})
        self.assertTrue(self.add("a", "same words", meta={"path": "/new/Notes/a.md"}))
        self.assertEqual([m["path"] for m in self.metas("doc")], ["/new/Notes/a.md"])
        self.assertFalse(self.add("a", "same words", meta={"path": "/new/Notes/a.md"}))

    def test_a_moved_item_keeps_the_mask_version_of_each_row(self):
        body = long_body("pelican")
        self.add("a", body, meta={"path": "/old/a.md"})
        store.replace_rows(self.db, "s", "a", [{"kind": "segment", "ts": iso(), "title": "seg", "content": "summary",
                                                "metadata": {"path": "/old/a.md", "of_hash": "h1"}}], ())
        self.db.execute("UPDATE docs SET masked='0123456789abcdef' WHERE kind='segment'")  # an earlier version's
        self.db.commit()
        self.assertTrue(self.add("a", body, meta={"path": "/new/a.md"}))
        self.assertEqual(sorted({(k, v) for k, v in self.db.execute("SELECT kind, masked FROM docs")}),
                         [("raw", store.VERSION), ("segment", "0123456789abcdef")])

    def test_a_moved_long_item_keeps_its_summaries_and_points_them_to_the_new_path(self):
        body = long_body("pelican")
        self.add("a", body, meta={"path": "/old/a.md", "url": "obsidian://old"})
        store.replace_rows(self.db, "s", "a", [
            {"kind": "segment", "ts": iso(), "title": "seg", "content": "pelican summary",
             "metadata": {"path": "/old/a.md", "url": "obsidian://old", "of_hash": "h1"}}], ())
        self.db.commit()
        self.assertTrue(self.add("a", body, meta={"path": "/new/a.md"}))
        raw = self.metas("raw")
        self.assertEqual({m["path"] for m in raw}, {"/new/a.md"})
        self.assertEqual(sorted(m["chunk"] for m in raw), list(range(len(raw))))
        self.assertFalse(any("url" in m for m in raw))
        segment, = self.metas("segment")
        self.assertEqual((segment["path"], segment["of_hash"]), ("/new/a.md", "h1"))
        self.assertNotIn("url", segment)
        self.assert_fts_consistent()
        self.assertEqual(len(self.fts_ids("pelican")), 2)


class HealthTest(TempDB):
    def test_a_failure_is_listed_until_the_unit_next_succeeds(self):
        store.record_failure(self.db, "notes@laptop", RuntimeError("disk gone\nsecond line"))
        failing = store.failing(self.db)
        self.assertEqual([unit for unit, _ in failing], ["notes@laptop"])
        self.assertIn("disk gone", failing[0][1])
        self.assertNotIn("second line", failing[0][1])
        self.assertEqual(store.succeeded(self.db), [])
        store.record_ok(self.db, "notes@laptop")
        self.assertEqual(store.failing(self.db), [])
        self.assertEqual([unit for unit, _ in store.succeeded(self.db)], ["notes@laptop"])

    def test_a_failure_with_no_message_names_the_error_type(self):
        store.record_failure(self.db, "summarize", KeyError())
        self.assertIn("KeyError", store.failing(self.db)[0][1])

    def test_failures_are_per_unit(self):
        store.record_failure(self.db, "a@laptop", RuntimeError("x"))
        store.record_failure(self.db, "b@laptop", RuntimeError("y"))
        store.record_ok(self.db, "a@laptop")
        self.assertEqual([unit for unit, _ in store.failing(self.db)], ["b@laptop"])

    def test_state_an_older_kb_wrote_shows_no_secret_and_goes_at_the_next_failure(self):
        token = "ghp_" + "Zq7Lm2Xc9Vb4Nn8Rt1Yw" + "Kd5Hs3Pf"
        # An older superhistory cut a failure line to 200 characters before masking it, and kept positions read from any id.
        self.db.executemany("INSERT INTO ingest_state(source, key, watermark) VALUES (?, ?, ?)", [
            (store.STATE, "fail:notes@desk", "2026-10-28T10:00:00Z " + "r" * 170 + " and " + token[:19]),
            ("_summarize_failed", "notes|desk:token=walrus2secret9.md", "3f2a9c"),
            ("notes", "desk", json.dumps({"key-" + token + ".md": 1.0}))])
        self.db.commit()
        [(unit, line)] = store.failing(self.db)
        self.assertEqual(unit, "notes@desk")
        self.assertTrue(line.startswith("2026-10-28T10:00:00Z"), "when it failed still shows")
        self.assertNotIn(token[4:15], line)
        store.record_failure(self.db, "gmail@desk", RuntimeError("sign-in failed"))
        [(unit, line)] = store.failing(self.db)
        self.assertEqual(unit, "gmail@desk", "the older line is gone")
        self.assertIn("sign-in failed", line)
        state = json.dumps(self.db.execute("SELECT * FROM ingest_state").fetchall())
        self.assertNotIn(token[4:15], state)
        self.assertNotIn("walrus2secret9", state)

    def test_away_keeps_the_first_miss_and_clears(self):
        store.record_away(self.db, "laptop")
        first = store.away(self.db)
        self.assertEqual([host for host, _ in first], ["laptop"])
        store.record_away(self.db, "laptop")
        self.assertEqual(store.away(self.db), first)
        store.clear_away(self.db, "laptop")
        self.assertEqual(store.away(self.db), [])

    def test_last_ingest_reads_back(self):
        self.assertIsNone(store.last_ingest(self.db))
        store.set_watermark(self.db, store.STATE, "last_ingest", "2026-01-01T00:00:00Z")
        self.assertEqual(store.last_ingest(self.db), "2026-01-01T00:00:00Z")


class RemaskTest(TempDB):
    def test_an_older_row_replaced_by_a_write_leaves_no_bytes_after_the_next_remask(self):
        # An earlier version's mask kept the password; today's ingest writes the item again, masked.
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, masked) VALUES "
                        "('doc', 's', 'a', ?, 't', 'redis-cli -a Qx7RedisBytes2026zz ping', ?)", (iso(), STALE))
        self.db.commit()
        store.store_item(self.db, "s", "a", iso(), "t", "redis-cli -a Qx7RedisBytes2026zz ping", {})
        self.db.commit()
        self.assertTrue(store.rebuild_owed(self.db), "the old row's words may still sit in the index and the file")
        store.remask(self.db)
        with open(self.path, "rb") as fh:
            self.assertNotIn(b"qx7redisbytes2026zz", fh.read().lower())

    def test_remask_removes_old_values_from_rows_and_index(self):
        leaked = "GITHUB_TOKEN=abcdef1234567890abcdef1234567890"
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, masked) VALUES "
                        "('doc', 's', 'a', ?, 't', ?, ?)", (iso(), f"deploy with {leaked} today", STALE))
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, masked) VALUES "
                        "('atom', 's', 'a', ?, 't', ?, ?)", (iso(), f"fact: {leaked}", STALE))
        self.db.commit()
        self.assertEqual(self.fts_ids("abcdef1234567890abcdef1234567890"), [1, 2])
        self.assertEqual(store.remask(self.db), (2, 0))
        self.assertEqual([r for r in self.rows() if "abcdef1234567890" in r[4]], [], "its summary's row too")
        self.assertEqual(self.fts_ids("abcdef1234567890abcdef1234567890"), [])
        self.assert_fts_consistent()
        self.assertEqual(store.remask(self.db), (0, 0))
        with open(self.path, "rb") as fh:
            self.assertNotIn(b"abcdef1234567890abcdef1234567890", fh.read())



class ChunkMaskTest(TempDB):
    def test_no_chunk_holds_a_token_the_whole_item_glued_to_a_word(self):
        from kb.mask import mask
        text = "a" * 4000 + "ghp_" + "A1" * 12
        self.assertTrue(store.store_item(self.db, "s", "item", iso(), "title", text, {}))
        rows = self.db.execute("SELECT content, metadata, masked FROM docs WHERE source_id='item' ORDER BY id").fetchall()
        self.assertGreater(len(rows), 1)
        for content, meta, version in rows:
            with self.subTest(content=content[:20]):
                self.assertEqual(mask(content), content, "a row recorded current masks clean")
                self.assertEqual(version, store.VERSION)
        self.assertNotIn("A1A1A1A1", "".join(r[0] for r in rows))
        self.assertEqual(json.loads(rows[0][1])["hash"], store.item_hash("title", "".join(r[0] for r in rows)))
        self.assertFalse(store.store_item(self.db, "s", "item", iso(), "title", text, {}), "the same text again is no change")


class ChunkChainTest(TempDB):
    def test_a_chain_of_tokens_glued_across_chunks_leaves_no_current_row_with_one_and_the_same_text_is_no_change(self):
        from kb.mask import mask
        text = "a" * 4000 + ("." + "a" * 3991).join(["ghp_" + "A" * 4996] * 17)
        self.assertTrue(store.store_item(self.db, "s", "item", iso(), "t", text, {}))
        self.assertFalse(store.store_item(self.db, "s", "item", iso(), "t", text, {}), "the same text again is no change")
        rows = self.db.execute("SELECT content, masked FROM docs WHERE source_id='item'").fetchall()
        self.assertEqual([c[:8] for c, v in rows if v == store.VERSION and mask(c) != c], [])
        joined = "".join(c for (c,) in self.db.execute("SELECT content FROM docs WHERE source_id='item' AND kind='raw' "
                                                        "ORDER BY json_extract(metadata, '$.chunk')"))
        self.assertEqual(mask(joined), joined, "and the item masks clean as one text")


class ItemHashTest(TempDB):
    """An item's rows record the hash of its title and text as stored, masked, never of text a mask has since changed:
    with the masked text beside it, such a hash would confirm a guess at the secret."""
    TEXT = "Office VPN\nuser: walrus\nvpn_pw: walrus2secret9\n"


    def test_an_item_and_its_summary_stored_together_keep_one_hash_when_the_mask_changes_the_text(self):
        import hashlib
        text = "ghp_" + "A1" * 6 + "\u2060" + "A1" * 6  # a token split by a word joiner, which main's mask left
        sent = hashlib.sha1(("title\0" + text).encode()).hexdigest()[:16]
        rows = [{"kind": kind, "ts": iso(), "title": "title", "content": text if kind == "doc" else "summary",
                 "metadata": {field: sent, **({"prefix": "0f1e2d3c4b5a6978"} if kind == "segment" else {})}}
                for kind, field in (("doc", "hash"), ("segment", "of_hash"))]
        store.replace_rows(self.db, "s", "id", rows, store.ITEM_KINDS + store.SUMMARY_KINDS)
        item, summary = [json.loads(m) for (m,) in self.db.execute("SELECT metadata FROM docs ORDER BY id")]
        self.assertNotEqual(item["hash"], sent)
        self.assertEqual(summary, {"of_hash": item["hash"]}, "the summary follows its item; its prefix hash goes")
    def older(self, sid, size=store.CHUNK, times=1):
        """An item as an earlier version of the mask stored it, which missed the password, and the hash it recorded.
        Its rows record that version: rows that record none are an older superhistory's, which remask leaves to superhistory rebuild."""
        legacy_store.store_item(self.db, "s", sid, iso(), "Office VPN", self.TEXT * times, {}, size)
        self.db.execute("UPDATE docs SET masked=? WHERE source_id=?", (STALE, sid))
        self.db.commit()
        return self.hashes(sid).pop()

    def item(self, sid):
        rows = self.db.execute("SELECT title, content, metadata FROM docs WHERE source_id=? AND kind IN ('doc','raw') "
                               "ORDER BY json_extract(metadata, '$.chunk')", (sid,)).fetchall()
        return rows[0][0], "".join(r[1] for r in rows)

    def hashes(self, sid):
        return {json.loads(m)["hash"] for (m,) in self.db.execute(
            "SELECT metadata FROM docs WHERE source_id=? AND kind IN ('doc','raw')", (sid,))}

    def failed(self, sid):
        return store.get_watermark(self.db, store.SUMMARY_FAILED, f"s|{sid}")

    def test_remask_records_the_hash_of_the_masked_item(self):
        before = {"short": self.older("short"), "long": self.older("long", size=40, times=3)}
        store.remask(self.db)
        for sid in before:
            with self.subTest(sid=sid):
                title, text = self.item(sid)
                self.assertNotIn("walrus2secret9", text)
                self.assertEqual(self.hashes(sid), {store.item_hash(title, text)})
                self.assertNotEqual(self.hashes(sid), {before[sid]})

    def test_summaries_follow_their_item_to_its_new_hash_and_no_older_hash_stays(self):
        before = self.older("long", size=40, times=3)
        self.older("other", size=40, times=3)
        for of_hash, prefix in ((before, "1f2e3d4c5b6a7980"), ("0a1b2c3d4e5f6a7b", "0f1e2d3c4b5a6978")):
            self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                            "VALUES ('segment', 's', 'long', ?, 'Part', 'summary', ?, ?)",
                            (iso(), json.dumps({"of_hash": of_hash, "from_chars": 0, "of_chars": 99, "prefix": prefix}),
                             STALE))
        store.set_watermark(self.db, store.SUMMARY_FAILED, "s|long", before)
        store.set_watermark(self.db, store.SUMMARY_FAILED, "s|other", "0a1b2c3d4e5f6a7b")
        self.db.commit()
        store.remask(self.db)
        after = self.hashes("long").pop()
        summaries = [json.loads(m) for (m,) in self.db.execute(
            "SELECT metadata FROM docs WHERE kind='segment' ORDER BY id")]
        self.assertEqual(summaries, [{"of_hash": after, "from_chars": 0, "of_chars": 99},
                                     {"from_chars": 0, "of_chars": 99}])
        self.assertEqual((self.failed("long"), self.failed("other")), (after, None))
        with open(self.path, "rb") as fh:
            stored = fh.read()
        for old in (before, "1f2e3d4c5b6a7980", "0a1b2c3d4e5f6a7b", "0f1e2d3c4b5a6978"):
            self.assertNotIn(old.encode(), stored)

    def test_rows_another_store_sent_record_the_hash_of_their_masked_text(self):
        sent = legacy_store.chunk(self.TEXT * 3, 40)
        rows = [{"kind": "raw", "ts": iso(), "title": "Office VPN", "content": part,
                 "metadata": {"hash": "0a1b2c3d4e5f6a7b", "chunk": i, "chunks": len(sent)}} for i, part in enumerate(sent)]
        store.replace_rows(self.db, "s", "sent", rows, ("raw",))
        title, text = self.item("sent")
        self.assertNotIn("walrus2secret9", text)
        self.assertEqual(self.hashes("sent"), {store.item_hash(title, text)})

    def test_a_title_cut_beside_a_token_is_hashed_as_stored_and_stored_once(self):
        title = "x" * 279 + " AKIA" + "B" * 16 + "C" * 5
        self.assertTrue(self.add("a", "body", title=title))
        self.assertFalse(self.add("a", "body", title=title))
        stored_title, text = self.item("a")
        self.assertNotIn("AKIA", stored_title)
        self.assertEqual(self.hashes("a"), {store.item_hash(stored_title, text)})


class MaskVersionTest(TempDB):
    """A row records the mask() version it was masked with. Only a row of today's version, and for a chunk only if
    every chunk of its item is, may be cut as it is stored; ingest and remask bring rows of an earlier version up to
    date. old() writes a row of an earlier version."""
    TOKEN = "sk-ant-api03-version-" + "Q" * 24

    def old(self, sid, content, kind="doc", meta=None, version=None):
        version = STALE if version is None else version
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                        "VALUES (?, 's', ?, ?, 't', ?, ?, ?)", (kind, sid, iso(), content, json.dumps(meta or {}),
                                                                 version))
        self.db.commit()

    def ids(self, sid=None):
        sql, args = "SELECT id FROM docs", ()
        if sid:
            sql, args = sql + " WHERE source_id=?", (sid,)
        return [r[0] for r in self.db.execute(sql + " ORDER BY id", args)]

    def test_rows_store_writes_are_current(self):
        self.add("a", "short note")
        self.add("b", long_body("kumquat"))
        self.db.commit()
        self.assertEqual(store.current(self.db, self.ids()), set(self.ids()))
        self.assertEqual(store.old_rows(self.db), 0)

    def test_rows_of_another_version_are_old_and_rows_of_none_are_not_remasked(self):
        self.add("a", "short note")
        self.old("b", "older note")
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                        "VALUES ('doc', 's', 'c', ?, 't', 'an older superhistory', '{}', NULL)", (iso(),))
        self.assertEqual(store.current(self.db, self.ids()), set(self.ids("a")))
        self.assertEqual(store.old_rows(self.db), 1, "a row of no version is the older superhistory's, which a rebuild replaces")

    def test_a_chunk_is_current_only_while_every_chunk_of_its_item_is(self):
        self.add("a", long_body("kumquat"))
        chunks = self.ids("a")
        self.db.execute("UPDATE docs SET masked=NULL WHERE id=?", (chunks[-1],))
        self.assertEqual(store.current(self.db, chunks), set())

    def test_a_new_mask_version_makes_every_stored_row_old(self):
        self.add("a", "short note")
        with mock.patch.object(store, "VERSION", "next"):
            self.assertEqual(store.current(self.db, self.ids()), set())
            self.assertEqual(store.old_rows(self.db), 1)
            store.remask(self.db)
            self.assertEqual(store.current(self.db, self.ids()), set(self.ids()))

    def test_a_store_from_before_versions_does_not_open_unless_it_is_empty(self):
        path = os.path.join(self.tmp.name, "old.sqlite")
        old = sqlite3.connect(path)
        old.executescript(store.SCHEMA.replace("  metadata TEXT NOT NULL DEFAULT '{}',\n  masked TEXT\n",
                                               "  metadata TEXT NOT NULL DEFAULT '{}'\n"))
        self.assertNotIn("masked", [column[1] for column in old.execute("PRAGMA table_info(docs)")])
        old.commit()
        old.close()
        writer = store.connect(path)
        self.assertIn("masked", [column[1] for column in writer.execute("PRAGMA table_info(docs)")], "empty: it gains it")
        writer.close()
        old = sqlite3.connect(path)
        old.execute("DROP TRIGGER docs_unmask")
        old.executescript("DROP INDEX docs_masked; DROP INDEX docs_brief; DROP INDEX docs_item_masked;")
        old.execute("ALTER TABLE docs DROP COLUMN masked")
        old.execute("INSERT INTO docs(kind, source, source_id, ts, title, content) VALUES ('doc','s','a',?,'t','x')",
                    (iso(),))
        old.commit()
        old.close()
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild):
                store.connect(path, readonly=readonly)

    def test_replace_rows_refuses_an_id_or_source_that_looks_like_a_secret(self):
        row = {"kind": "doc", "ts": iso(), "title": "t", "content": "c", "metadata": {}}
        for source, sid in (("s", f"desk:key-{self.TOKEN}.md"), (self.TOKEN, "a")):
            with self.assertRaises(ValueError) as caught:
                store.replace_rows(self.db, source, sid, [row])
            self.assertNotIn(self.TOKEN[:12], str(caught.exception))
        self.assertEqual(self.ids(), [])

    def test_an_id_without_a_host_is_checked_whole(self):
        for sid in ("password:walrus2secret9", "https://user:walrus9pw@example.com/notes",
                    "Cookie:sessionid=Walrus2Secret987654", "cookie:sessionid=Walrus2Secret987654", "token=>walrus2secret9",
                    "token2:walrus2secret9", "my-password:walrus2secret9"):
            with self.subTest(sid=sid):
                self.assertTrue(store.secret_id("notes", sid), "with no host given")
                self.assertTrue(store.secret_id("notes", f"desk:{sid}", names=("desk",)), "under a host")
                if not sid.startswith(("token2", "my-password")):  # these two can be hosts, if a row says so
                    self.assertTrue(store.secret_id("notes", sid, names=(sid.partition(":")[0],)), "no host is named so")
                with self.assertRaises(ValueError):
                    store.replace_rows(self.db, "notes", sid, [{"kind": "doc", "ts": iso(), "title": "t",
                                                                "content": "c", "metadata": {}}])
                self.old(sid, "walrus deployment")
        self.assertEqual(search.search(self.db, "walrus deployment"), [], "old rows with such ids are left out")
        store.remask(self.db)
        self.assertEqual(self.ids(), [], "and remask deletes them")

    def test_the_host_and_the_readers_id_are_checked_apart(self):
        for host in ("desk", "tokenbox", "secret-lab", "studio-pw", "passwordless", "token2"):
            with self.subTest(host=host):
                self.assertFalse(store.secret_id("notes", f"{host}:Areas/notes-2026-10-27.md", names=(host,)))
                self.assertTrue(store.secret_id("notes", f"{host}:key-{self.TOKEN}.md", names=(host,)))
        self.assertTrue(store.secret_id("notes", f"{self.TOKEN}:a.md", names=(self.TOKEN,)), "a host that is a token")
        self.assertTrue(store.secret_id(self.TOKEN, "desk:a.md", names=("desk",)), "a source that is a token")
        self.assertTrue(store.secret_id("notes", "tokenbox:walrus2secret9.md"), "with no host given, read whole")
        row = {"kind": "doc", "ts": iso(), "title": "t", "content": "c", "metadata": {"host": "tokenbox"}}
        store.replace_rows(self.db, "notes", "tokenbox:Areas/notes-2026-10-27.md", [row])
        self.assertEqual(len(self.ids()), 1, "the row's own host, in its metadata, says how its id is read")

    def test_the_install_prefix_is_checked_apart_from_the_readers_id(self):
        # Decision 111: ids carry the prefix of the install that read them, "<install>:" or "<install>@<host>:".
        install = "c-abcdefghijklm"
        for host in ("desk", "tokenbox", "secret-lab", "studio-pw"):
            for prefix, names in ((f"{install}:", ("studio",)), (f"{install}@{host}:", (host,))):
                with self.subTest(prefix=prefix):
                    self.assertFalse(store.secret_id("notes", f"{prefix}Areas/notes-2026-10-27.md", names))
                    self.assertFalse(store.secret_id("hermes", f"{prefix}secret-project:20261028_101500_a1b2c3",
                                                     names + ("secret-project",)), "a profile named for a secret")
                    self.assertTrue(store.secret_id("notes", f"{prefix}key-{self.TOKEN}.md", names))
                    self.assertTrue(store.secret_id("notes", f"{prefix}password:walrus2secret9", names))
        self.assertTrue(store.secret_id("notes", f"{install}@{self.TOKEN}:a.md", ("desk",)), "a host that is a token")
        row = {"kind": "doc", "ts": iso(), "title": "t", "content": "c", "metadata": {"host": "tokenbox"}}
        store.replace_rows(self.db, "notes", f"{install}@tokenbox:Areas/notes-2026-10-27.md", [row])
        self.assertEqual(len(self.ids()), 1, "an item another install read over SSH, as Sync brings it")

    def test_a_whole_key_with_short_lines_is_masked(self):
        body = ["MC4CAQAw", "BQYDK2Vw", "BCIEIAAB", "AgMEBQYH", "CAkKCwwN", "Dg8QERIT", "FBUWFxgZ", "GhscHR4f"]
        for brk in ("\n", "\r\n", "\\n"):
            with self.subTest(brk=brk):
                key = brk.join(["-----BEGIN PRIVATE KEY-----", *body, "-----END PRIVATE KEY-----"])
                self.assertNotIn("CAkKCwwN", store.mask(key))
                self.add(f"k{len(brk)}", f"notes {key} after")
        self.old("old", "-----BEGIN PRIVATE KEY-----\n" + "\n".join(body) + "\n-----END PRIVATE KEY-----")
        store.remask(self.db)
        self.assertNotIn("CAkKCwwN", json.dumps(self.rows()))

    def test_a_cut_off_key_is_masked_through_the_end_of_its_paragraph(self):
        line = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
        short = ["MC4CAQAw", "BQYDK2Vw", "BCIEIAAB", "AgMEBQYH"]
        for brk in ("\n", "\r\n", "\\n"):
            with self.subTest(brk=brk):
                named = brk.join(["-----BEGIN PRIVATE KEY-----", line, "clientSecretToken: walrus2secret9"])
                spaced = brk.join(["-----BEGIN PRIVATE KEY-----", line, "clientSecretToken = walrus2secret9"])
                ran_on = brk.join(["-----BEGIN PRIVATE KEY-----", line, line + " ledger approved"])
                cut = brk.join(["-----BEGIN PRIVATE KEY-----", *short])
                for text in (named, spaced, ran_on, cut, cut + brk + "notes after", f'{{"key": "{cut}"}}'):
                    masked = store.mask(text)
                    for gone in ("walrus2secret9", *short, line[:12]):
                        self.assertNotIn(gone, masked, text[-30:])
                    self.assertEqual(masked, "[masked]" if text.startswith("-") else '{"key": "[masked]', text[-30:])
                # The next paragraph is not the key's.
                self.assertEqual(store.mask(cut + brk + brk + "notes after"), "[masked]" + brk + brk + "notes after")
                self.add(f"cut{len(brk)}", f"walrus {named}{brk}{cut}")
        self.assertNotIn("walrus2secret9", json.dumps(self.rows()))
        self.assertNotIn("CAkKCwwN", json.dumps(self.rows()))

    def test_remask_reads_an_items_host_only_when_all_its_rows_agree(self):
        sid = "token2:walrus2secret9"
        for hosts in (("token2", None), (None, "token2"), ("token2", "desk")):
            with self.subTest(hosts=hosts):
                for n, host in enumerate(hosts):
                    self.old(sid, "unrelated text" if n == 0 else "walrus ledger", kind="raw",
                             meta={"chunk": n, "chunks": 2, **({"host": host} if host else {})})
                self.assertEqual(search.search(self.db, "walrus"), [])
                store.remask(self.db)
                self.assertEqual(self.ids(sid), [], "remask deletes it")
                self.assertEqual(search.search(self.db, "walrus"), [])

    def test_an_encrypted_key_is_masked_with_its_header_fields(self):
        key = ("-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,0A1B2C3D4E5F60718293A4B5C6D7E8F9"
               "\n\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\nAgMEBQYH\n-----END RSA PRIVATE KEY-----")
        self.assertEqual(store.mask(f"key: {key} done"), "key: [masked] done")

    def test_chunks_are_written_all_at_once(self):
        def chunk(text, n):
            return {"kind": "raw", "ts": iso(), "title": "t", "content": text, "metadata": {"chunk": n, "chunks": 2}}
        # Two writes that each add a chunk would be masked apart, so "password=" and its value would pass.
        for kinds in ((), ("doc",), ("segment", "atom")):
            with self.subTest(kinds=kinds), self.assertRaises(ValueError):
                store.replace_rows(self.db, "s", "desk:a", [chunk("notes password=", 0)], kinds)
        self.assertEqual(self.ids(), [])
        store.replace_rows(self.db, "s", "desk:a", [chunk("notes password=", 0), chunk("walrus2secret9 more", 1)])
        self.assertNotIn("walrus2secret9", "".join(r[4] for r in self.rows()))

    def test_an_update_by_an_older_kb_clears_the_version(self):
        # The statements an older superhistory runs: _repoint's, remask's, and a plain edit of a row's text.
        self.add("a", "same text", meta={"path": "/one"})
        rid = self.ids()[0]
        for sql, args in (("UPDATE docs SET metadata=? WHERE id=?", (json.dumps({"password": "walrus2secret9"}), rid)),
                          ("UPDATE docs SET title=?, content=?, metadata=? WHERE id=?", ("t", "c", "{}", rid)),
                          ("UPDATE docs SET ts=? WHERE id=?", (iso(), rid))):
            with self.subTest(sql=sql):
                self.db.execute("UPDATE docs SET masked=? WHERE id=?", (store.VERSION, rid))
                self.db.execute(sql, args)
                self.assertEqual(store.current(self.db, [rid]), set())
        store.remask(self.db)
        self.assertEqual(store.current(self.db, [rid]), set(), "remask leaves an older superhistory's row")
        self.db.commit()
        with self.assertRaises(store.NeedsRebuild):
            store.connect(self.path)
        self.db.execute("UPDATE docs SET masked=? WHERE id=?", (store.VERSION, rid))
        store.mark_superseded(self.db, "s", "a", ("s", "b"), "c-abcdefghijklm")
        self.assertEqual(store.current(self.db, [rid]), {rid})
        store.clear_superseded(self.db, "s", "a", "c-abcdefghijklm")
        self.assertEqual(store.current(self.db, [rid]), {rid}, "a supersede mark is not the row's text")

    def test_a_rebuild_cut_short_after_the_last_batch_is_finished_by_the_next_remask(self):
        self.old("a", f"note with {self.TOKEN}")
        with mock.patch.object(store, "_rebuild", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                store.remask(self.db, seconds=60)
        self.assertEqual(store.old_rows(self.db), 0)
        self.assertTrue(store.rebuild_owed(self.db))
        self.assertEqual(store.remask(self.db, seconds=60), (0, 0))
        self.assertFalse(store.rebuild_owed(self.db))
        with open(self.path, "rb") as fh:
            self.assertNotIn(self.TOKEN.encode(), fh.read())

    def test_remask_masks_an_old_items_chunks_as_one_text(self):
        text = "." * (store.CHUNK - 16) + self.TOKEN + "." * store.CHUNK
        for n, i in enumerate(range(0, len(text), store.CHUNK)):
            self.old("long", text[i:i + store.CHUNK], kind="raw", meta={"chunk": n, "chunks": 3})
        self.assertEqual(store.remask(self.db)[1], 0)
        joined = "".join(r[4] for r in self.rows(source_id="long"))
        self.assertNotIn(self.TOKEN[:12], joined)
        self.assertNotIn(self.TOKEN[-12:], joined)
        self.assertEqual(store.current(self.db, self.ids("long")), set(self.ids("long")))

    def test_remask_deletes_an_old_item_whose_id_looks_like_a_secret(self):
        self.old(f"desk:key-{self.TOKEN}.md", "a note")
        with self.assertLogs("superhistory-test-remask", "WARNING") as logs:
            self.assertEqual(store.remask(self.db, log=logging.getLogger("superhistory-test-remask")), (1, 0))
        self.assertIn("rename it", logs.output[0], "the deletion is logged")
        self.assertNotIn(self.TOKEN[:12], logs.output[0], "with the id masked")
        self.assertEqual(self.ids(), [])
        with open(self.path, "rb") as fh:
            self.assertNotIn(self.TOKEN.encode(), fh.read())

    def test_remask_keeps_an_old_note_named_with_basic_or_bearer(self):
        for n, name in enumerate(("Courses/Basic Statistics/lecture-01.md", "Wedding/Ring Bearer duties/plan-2026.md",
                                  "ML/sk-learn-pipeline-experiments.md")):
            self.old(f"desk:{name}", f"central limit theorem {n}", meta={"host": "desk"})
        store.remask(self.db)
        self.assertEqual(len(self.ids()), 3)
        self.assertEqual(len(search.search(self.db, "central limit theorem")), 3)

    def test_remask_reads_a_profile_its_rows_record_apart_from_the_id_after_it(self):
        kept = "desk:secret-project:20261028_101500_a1b2c3"
        self.old(kept, "hermes session", meta={"host": "desk", "profile": "secret-project"})
        for sid, profile in (("desk:my-token:walrus2secret9", None), ("desk:my-token:walrus2secret9x", "other")):
            self.old(sid, "hermes session", meta={"host": "desk", **({"profile": profile} if profile else {})})
        store.remask(self.db)
        self.assertEqual([r[0] for r in self.db.execute("SELECT DISTINCT source_id FROM docs")], [kept],
                         "a name the rows do not record is not split off")

    def test_a_profile_named_exactly_as_a_secrets_word_keeps_its_sessions(self):
        for profile in ("secret", "token", "credentials", "password"):
            sid = f"desk:{profile}:20261028_101500_a1b2c3"
            self.old(sid, "hermes session", meta={"host": "desk", "profile": profile, "session_id": "20261028_101500_a1b2c3"})
        self.old("desk:password:walrus2secret9.md", "a note", meta={"host": "desk"})
        store.remask(self.db)
        self.assertEqual(sorted(r[0].split(":")[1] for r in self.db.execute("SELECT DISTINCT source_id FROM docs")),
                         ["credentials", "password", "secret", "token"], "a note with no profile is read whole")

    def test_an_items_names_come_from_its_own_rows_not_its_summaries(self):
        # An older superhistory's summary rows copied only url, path and host, so they record no profile.
        sid = "desk:secret-project:20261028_101500_a1b2c3"
        item = {"host": "desk", "profile": "secret-project", "session_id": "20261028_101500_a1b2c3"}
        for n in range(2):
            self.old(sid, f"hermes session part {n}", kind="raw", meta={**item, "chunk": n, "chunks": 2})
        self.old(sid, "Which plan?\nThe one in the notes.", kind="segment", meta={"host": "desk", "of_hash": "3f2a9c"})
        store.remask(self.db)
        self.assertEqual(len(self.ids(sid)), 3, "remask keeps the item and its summary")
        summary = {"kind": "segment", "ts": iso(), "title": "t", "content": "Which?\nThat one.", "metadata": {"host": "desk"}}
        store.replace_rows(self.db, "s", sid, [summary], store.SUMMARY_KINDS)
        self.assertEqual(len(self.ids(sid)), 3, "a summary written alone takes the item's names")

    def test_remask_stopped_by_its_time_leaves_the_rest_old(self):
        for i in range(120):
            self.old(f"n{i}", f"note {i} with {self.TOKEN}")
        changed, left = store.remask(self.db, seconds=0)
        self.assertEqual((changed, left), (50, 70))
        done = store.current(self.db, self.ids())
        self.assertEqual(len(done), 50)
        for rid in done:
            self.assertNotIn(self.TOKEN, self.db.execute("SELECT content FROM docs WHERE id=?", (rid,)).fetchone()[0])
        self.assertEqual(store.get_watermark(self.db, store.STATE, "remask"), "rebuild")
        self.assertEqual(store.remask(self.db, seconds=60), (70, 0))
        self.assertIsNone(store.get_watermark(self.db, store.STATE, "remask"))
        with open(self.path, "rb") as fh:
            self.assertNotIn(self.TOKEN.encode(), fh.read())

    def test_new_metadata_for_unchanged_text_keeps_the_row_current(self):
        # store_item masks the new metadata before it gives it to the rows.
        self.add("a", "same text", meta={"path": "/one"})
        self.add("a", "same text", meta={"path": "/two"})
        self.assertEqual(json.loads(self.rows()[0][5])["path"], "/two")
        self.assertEqual(store.old_rows(self.db), 0)


class UnversionedRowTest(TempDB):
    """Rows that record no mask version came from an older superhistory. A store that holds one does not open, and a connection
    already open, when an older writer clears a row's version, reads and masks no such row."""
    SECRET = "Qx7RedisBytes2026zz"

    def setUp(self):
        super().setUp()
        self.add("kept", "the pelican plan is current")
        self.db.execute("INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) VALUES "
                        "('doc', 's', 'older', ?, 'older', ?, '{}', NULL)", (iso(), f"pelican api_key: [masked] {self.SECRET}"))
        self.db.commit()

    def test_a_store_with_one_does_not_open(self):
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild) as raised:
                store.connect(self.path, readonly=readonly)
            self.assertIn("superhistory rebuild", str(raised.exception))

    def test_a_store_whose_last_writer_left_rows_in_its_wal_is_refused_untouched(self):
        from tests.support import commit_and_die, store_files
        self.db.close()
        commit_and_die(self.path, "INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                                  "VALUES ('doc', 's', 'in-wal', ?, 'w', 'an older row in the WAL', '{}', NULL)", iso())
        folder = os.path.dirname(self.path)
        before = store_files(folder)
        self.assertGreater(before.get(os.path.basename(self.path) + "-wal", (0,))[0], 0, "the row is in the WAL")
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild):
                store.connect(self.path, readonly=readonly)
            self.assertEqual(store_files(folder), before, "neither the store nor its WAL changed")

    def test_a_linked_store_whose_last_writer_left_rows_in_its_wal_is_refused_untouched(self):
        from tests.support import commit_and_die, store_files
        self.db.close()
        commit_and_die(self.path, "INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                                  "VALUES ('doc', 's', 'in-wal', ?, 'w', 'an older row in the WAL', '{}', NULL)", iso())
        folder = os.path.dirname(self.path)
        before = store_files(folder)
        link = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(folder)), "superhistory.sqlite")
        os.symlink(self.path, link)
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild):
                store.connect(link, readonly=readonly)
            self.assertEqual(store_files(folder), before)

    def test_a_store_with_a_wal_and_no_wal_index_is_refused_untouched(self):
        from tests.support import commit_and_die, store_files
        self.db.close()
        commit_and_die(self.path, "INSERT INTO docs(kind, source, source_id, ts, title, content, metadata, masked) "
                                  "VALUES ('doc', 's', 'in-wal', ?, 'w', 'an older row in the WAL', '{}', NULL)", iso())
        os.remove(self.path + "-shm")
        folder = os.path.dirname(self.path)
        before = store_files(folder)
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild):
                store.connect(self.path, readonly=readonly)
            self.assertEqual(store_files(folder), before)

    def test_an_open_connection_reads_and_remasks_none(self):
        self.assertEqual([h["source_id"] for h in search.search(self.db, "pelican")], ["kept"])
        store.remask(self.db)
        self.assertEqual(self.db.execute("SELECT content, masked FROM docs WHERE source_id='older'").fetchone(),
                         (f"pelican api_key: [masked] {self.SECRET}", None), "left as it was, and not stamped")

    def test_a_store_from_before_versions_does_not_open_and_is_left_as_it_was(self):
        self.db.close()
        old = sqlite3.connect(self.path)
        old.executescript("DROP TRIGGER docs_unmask; DROP INDEX docs_masked; DROP INDEX docs_brief; "
                          "DROP INDEX docs_item_masked; ALTER TABLE docs DROP COLUMN masked;")
        old.commit()
        old.close()
        with open(self.path, "rb") as fh:
            before = fh.read()
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaises(store.NeedsRebuild):
                store.connect(self.path, readonly=readonly)
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), before, "superhistory wrote nothing to it, so the older superhistory still opens it as it was")


class FtsTriggerTest(TempDB):
    def test_insert_is_searchable(self):
        self.add("a", "kumquat marmalade")
        self.assertEqual(len(self.fts_ids("kumquat")), 1)
        self.assert_fts_consistent()

    def test_delete_removes_from_index(self):
        self.add("a", "kumquat marmalade")
        self.add("b", "other")
        self.db.execute("DELETE FROM docs WHERE source_id='a'")
        self.assertEqual(self.fts_ids("kumquat"), [])
        self.assertEqual(len(self.fts_ids("other")), 1)
        self.assert_fts_consistent()

    def test_update_content_and_title_reindexes(self):
        self.add("a", "kumquat marmalade", title="jarring")
        self.db.execute("UPDATE docs SET content='persimmon jam', title='canning'")
        self.assertEqual(self.fts_ids("kumquat"), [])
        self.assertEqual(self.fts_ids("jarring"), [])
        self.assertEqual(len(self.fts_ids("persimmon")), 1)
        self.assertEqual(len(self.fts_ids("canning")), 1)
        self.assert_fts_consistent()

    def test_store_item_replacement_leaves_no_stale_terms(self):
        self.add("a", long_body("kumquat"))
        self.add("a", "persimmon only now")
        self.assertEqual(self.fts_ids("kumquat"), [])
        self.assertEqual(len(self.fts_ids("persimmon")), 1)
        store.delete_item(self.db, "s", "a")
        self.assertEqual(self.fts_ids("persimmon"), [])
        self.assert_fts_consistent()

    def test_updating_other_columns_keeps_index_intact(self):
        self.add("a", "kumquat marmalade")
        self.db.execute("UPDATE docs SET metadata='{\"note\": 1}'")
        self.assertEqual(len(self.fts_ids("kumquat")), 1)
        self.assert_fts_consistent()


if __name__ == "__main__":
    unittest.main()
