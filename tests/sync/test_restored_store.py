"""A store put back from a backup, or built again from its sources, keeps what it holds and loses nothing it had sent."""
import os
import shutil
import unittest
from datetime import datetime, timezone

from kb import store
from kb.sync import records, state

from .support import World, put_item, put_summary


class RestoredStoreTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.close)
        (self.a, self.b), _ = self.world.group("computer 1", "computer 2")

    def all_sync(self, *computers):
        for computer in computers:
            self.assertIsNone(computer.sync().stalled)

    def back_up(self, computer):
        computer.client.close()
        shutil.copy(computer.store, computer.store + ".backup")
        computer.open()

    def restore(self, computer):
        computer.client.close()
        shutil.copy(computer.store + ".backup", computer.store)
        computer.open()

    def rebuild(self, computer):
        computer.client.close()
        computer.client = None
        os.remove(computer.store)
        computer.open()

    def ingested(self, computer, source):
        """As an ingest of one source leaves the store: with the time of the run, and of this source's read."""
        for key in ("last_ingest", f"ok:{source}@desk"):
            store.set_watermark(computer.db, store.STATE, key,
                                datetime.fromtimestamp(self.world.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        computer.db.commit()

    def text(self, computer, key):
        item = computer.text("notes", key)
        return item and item["rows"][0]

    def summarize(self, computer, key, fact):
        put_summary(computer.db, "notes", key, computer.text("notes", key)["meta"]["hash"], [("atom", "Fact", fact)])

    def test_a_backup_put_back_gets_what_this_computer_sent_since(self):
        a, b = self.a, self.b
        old, edited, gone = (a.item("notes", n, f"{n}, first text") for n in ("old", "edited", "gone"))
        self.all_sync(a, b)
        self.back_up(a)
        new = a.item("notes", "new", "written after the backup")
        a.item("notes", "edited", "edited after the backup")
        store.delete_item(a.db, "notes", gone)
        self.all_sync(a, b)

        self.restore(a)
        self.all_sync(a)
        self.assertEqual([self.text(a, k) for k in (old, edited, gone, new)],
                         ["old, first text", "edited after the backup", None, "written after the backup"])
        self.assertEqual(records.changes(a.db, a.prefix), [], "nothing to send again")
        self.assertTrue(a.client.compact(), "a snapshot from the restored store")
        self.all_sync(b)
        self.assertEqual([self.text(b, k) for k in (old, edited, gone, new)],
                         ["old, first text", "edited after the backup", None, "written after the backup"],
                         "and the snapshot deletes nothing elsewhere")

    def test_a_backup_put_back_reads_a_snapshot_made_since(self):
        a, b = self.a, self.b
        a.item("notes", "old", "first text")
        self.all_sync(a, b)
        self.back_up(a)
        new = a.item("notes", "new", "written after the backup")
        self.all_sync(a, b)
        self.assertTrue(b.client.compact())
        self.restore(a)
        self.all_sync(a)
        self.assertEqual(self.text(a, new), "written after the backup")

    def test_a_backup_put_back_keeps_what_was_written_here_since(self):
        a, b = self.a, self.b
        key = a.item("notes", "plan", "first text")
        self.all_sync(a, b)
        self.back_up(a)
        a.item("notes", "plan", "second text")
        self.all_sync(a, b)
        self.restore(a)
        a.item("notes", "plan", "third text, read before the first sync")
        self.all_sync(a, b)
        self.assertEqual([self.text(c, key) for c in (a, b)], ["third text, read before the first sync"] * 2)

    def test_an_edit_the_backup_held_unsent_gives_way_to_what_was_sent_after_it(self):
        a, b = self.a, self.b
        key = a.item("notes", "plan", "first text", meta={"host": "desk"})
        self.all_sync(a, b)
        a.item("notes", "plan", "second text", meta={"host": "desk"})
        self.ingested(a, "notes")
        self.back_up(a)
        self.world.tick(60)
        a.item("notes", "plan", "third text", meta={"host": "desk"})
        self.all_sync(a, b)
        self.restore(a)
        self.world.tick(60)
        self.ingested(a, "mail")
        self.all_sync(a, b)
        self.assertEqual([self.text(c, key) for c in (a, b)], ["third text"] * 2, "no note was read since the backup")
        self.restore(a)
        a.item("notes", "plan", "fourth text", meta={"host": "desk"})
        self.ingested(a, "notes")
        self.all_sync(a, b)
        self.assertEqual([self.text(c, key) for c in (a, b)], ["fourth text"] * 2)

    def test_a_backup_put_back_after_the_last_pull_signs_nothing_over_what_was_sent(self):
        a, b = self.a, self.b
        a.item("notes", "old", "first text")
        self.all_sync(a, b)
        self.back_up(a)
        new = a.item("notes", "new", "written after the backup")
        self.all_sync(a, b)
        self.restore(a)
        a.item("notes", "old", "second text")
        a.client.push()
        self.all_sync(b, a)
        self.assertEqual([self.text(c, new) for c in (a, b)], ["written after the backup"] * 2)
        self.assertEqual(self.text(b, a.key("old")), "second text")

    def test_a_rebuilt_store_keeps_what_it_read_before_its_first_sync(self):
        a, b = self.a, self.b
        plan, lost, same = (b.item("notes", n, f"{n}, first text") for n in ("plan", "lost", "same"))
        self.all_sync(b, a)
        self.rebuild(b)
        b.item("notes", "plan", "a newer text")
        b.item("notes", "same", "same, first text")
        self.assertEqual(b.sync().sent, 1, "only the text that changed goes out")
        self.all_sync(a)
        for computer in (a, b):
            self.assertEqual([self.text(computer, k) for k in (plan, lost, same)],
                             ["a newer text", "lost, first text", "same, first text"])

    def test_a_rebuilt_store_keeps_an_item_that_came_back_after_its_delete(self):
        a, b = self.a, self.b
        key = b.item("notes", "plan", "first text")
        self.all_sync(b, a)
        store.delete_item(b.db, "notes", key)
        self.all_sync(b, a)
        self.assertFalse(a.has("notes", key))
        for text in ("the file is back", "first text"):  # with another text, and as it was sent before the delete
            self.rebuild(b)
            b.item("notes", "plan", text)
            self.all_sync(b, a)
            self.assertEqual([self.text(c, key) for c in (a, b)], [text] * 2)

    def test_a_summary_of_an_older_text_stays_out_of_a_rebuilt_store(self):
        a, b = self.a, self.b
        key = b.item("notes", "plan", "first text")
        self.summarize(b, key, "a fact of the first text")
        self.all_sync(b, a)
        self.assertEqual(len(records.read_summary(a.db, "notes", key)["rows"]), 1)
        self.rebuild(b)
        b.item("notes", "plan", "second text")
        self.all_sync(b, a)
        for computer in (a, b):
            self.assertEqual(records.read_summary(computer.db, "notes", key)["rows"], [], computer.name)

    def test_a_rebuilt_store_gets_the_summary_of_the_text_it_read(self):
        a, b = self.a, self.b
        for text in ("first text", "second text"):
            key = b.item("notes", "plan", text)
            self.summarize(b, key, f"a fact of the {text}")
            self.all_sync(b, a)
        self.rebuild(b)
        b.item("notes", "plan", "second text")
        self.assertEqual(b.sync().sent, 0)
        self.all_sync(a)
        for computer in (a, b):
            self.assertEqual([r["content"] for r in records.read_summary(computer.db, "notes", key)["rows"]],
                             ["a fact of the second text"], computer.name)

    def test_a_snapshot_leaves_items_read_under_an_earlier_install_id(self):
        a, b = self.a, self.b
        earlier = "c-aaaaaaaaaaaaa:plan"
        put_item(b.db, "notes", earlier, "2026-10-01", "Plan", "read before this computer was set up again", {})
        mine = a.item("notes", "note", "from the other computer")
        self.all_sync(b, a, b)
        store.delete_item(a.db, "notes", mine)
        self.all_sync(a)
        self.assertTrue(a.client.compact())
        self.all_sync(b)
        self.assertTrue(b.has("notes", earlier))
        self.assertFalse(b.has("notes", mine))

    def test_a_rebuilt_store_takes_a_newer_record_over_one_its_mask_changed(self):
        b, key = self.b, self.b.key("plan")

        def record(v, text):
            return records.Record("item", "notes", key, v, {
                "ts": "2026-10-01", "title": "Plan", "meta": {"hash": f"hash {v}"}, "rows": [text]})
        with state.tx(b.db):
            for rec in (record(1, "password: " + "hunter2-made-up-Zq81"), record(2, "the second text")):
                records.apply(b.db, [rec], b.prefix, adopting=True)
                self.assertNotIn("made-up", self.text(b, key))
        self.assertEqual(self.text(b, key), "the second text")


if __name__ == "__main__":
    unittest.main()
