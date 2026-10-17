"""Online backup and restore verify actual SQLite data rather than file existence."""
from __future__ import annotations

import shutil
from contextlib import closing
import sqlite3
import unittest
import uuid
from pathlib import Path

from app.local_service import backup_database, restore_database, database_lock


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).parent / '.scratch' / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.path = self.root / 'data.db'
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE ledger(id INTEGER PRIMARY KEY, amount INTEGER)')
            conn.execute('INSERT INTO ledger VALUES(1, 12345)')

    def tearDown(self):
        assert self.root.resolve().is_relative_to((Path(__file__).parent / '.scratch').resolve())
        shutil.rmtree(self.root)

    def test_online_backup_restore_preserves_committed_wal_data(self):
        with closing(sqlite3.connect(self.path)) as live, live:
            live.execute('INSERT INTO ledger VALUES(2, 100)')
            live.commit()
            backup = backup_database(self.path, self.root / 'backups', 'manual')
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('DELETE FROM ledger')
        restore_database(self.path, backup, self.root / 'backups')
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*), SUM(amount) FROM ledger').fetchone(), (2, 12445))

    def test_corrupt_backup_never_overwrites_live_data(self):
        bad = self.root / 'bad.sqlite'
        bad.write_bytes(b'not a database')
        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            restore_database(self.path, bad, self.root / 'backups')
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('SELECT SUM(amount) FROM ledger').fetchone()[0], 12345)

    def test_same_database_has_single_service_instance(self):
        with database_lock(self.path):
            with self.assertRaises(RuntimeError):
                with database_lock(self.path):
                    self.fail('A second service acquired the same database lock')
