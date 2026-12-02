from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modules import db_delta_sync as delta
from tools.shared_db_writer.__main__ import Publication, PublicationReplaced


class SharedWriterTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "replica.db"
        self.target = self.root / "published.db"
        self.table = "measurements"
        self.seed(self.source, [(1, "first"), (2, "second")])
        self.seed(self.target, [(1, "first")])
        self.publication = Publication.select("hv4", self.source, self.target, self.table)

    def seed(self, path, rows):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"CREATE TABLE {self.table} (id INTEGER PRIMARY KEY, value TEXT)")
            db.executemany(f"INSERT INTO {self.table} VALUES (?, ?)", rows)

    def rows(self):
        with closing(delta.connect(self.target)) as db:
            return db.execute(f"SELECT * FROM {self.table} ORDER BY id").fetchall()

    def test_check_is_read_only_and_restart_resumes_in_place(self):
        before = self.target.stat()
        self.assertIn("pending batch rows 1", self.publication.check())
        self.assertEqual(self.target.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.rows(), [(1, "first")])
        self.assertIn("appended 1 rows", self.publication.publish())
        restarted = Publication.select("hv4", self.source, self.target, self.table)
        self.assertIsNone(restarted.publish())
        self.assertEqual(self.rows(), [(1, "first"), (2, "second")])
        self.assertEqual(self.target.stat().st_ino, before.st_ino)

    def test_mismatched_checkpoint_stops_publication(self):
        with closing(delta.connect(self.source, "rw")) as db, db:
            db.execute(f"UPDATE {self.table} SET value='different' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "committed row 1 differs"):
            self.publication.publish()
        self.assertEqual(self.rows(), [(1, "first")])

    def test_replaced_file_is_fenced(self):
        replacement = self.root / "replacement.db"
        self.seed(replacement, [(1, "first")])
        replacement.replace(self.target)
        with self.assertRaises(PublicationReplaced):
            self.publication.publish()
        self.assertEqual(self.rows(), [(1, "first")])

    def test_reader_lock_can_be_retried_without_duplicates(self):
        with closing(delta.connect(self.target)) as reader, patch.object(delta, "SQLITE_TIMEOUT", 0):
            reader.execute("BEGIN")
            reader.execute(f"SELECT * FROM {self.table}").fetchall()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.publication.publish()
        self.assertIn("appended 1 rows", self.publication.publish())
        self.assertEqual(self.rows(), [(1, "first"), (2, "second")])
