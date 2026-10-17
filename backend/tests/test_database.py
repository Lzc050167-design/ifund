"""Regression tests use synthetic in-memory data only."""
from __future__ import annotations

import unittest

from app.db.sqlite import SqliteDatabase
from app.db.base import UniqueViolation


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.db = SqliteDatabase(':memory:')
        self.db.init_db('CREATE TABLE sample(id INTEGER PRIMARY KEY, name TEXT UNIQUE);')

    def tearDown(self):
        self.db._conn().close()

    def test_transaction_rolls_back_all_writes(self):
        with self.assertRaises(ValueError):
            with self.db.transaction():
                self.db.insert('sample', {'name': 'first'})
                raise ValueError('second operation failed')
        self.assertEqual(self.db.count('sample'), 0)

    def test_nested_failure_preserves_outer_transaction(self):
        with self.db.transaction():
            self.db.insert('sample', {'name': 'outer'})
            with self.assertRaises(UniqueViolation):
                with self.db.transaction():
                    self.db.insert('sample', {'name': 'inner'})
                    self.db.insert('sample', {'name': 'outer'})
            self.db.insert('sample', {'name': 'last'})
        self.assertEqual([r['name'] for r in self.db.select('sample')], ['outer', 'last'])

    def test_structured_or_preserves_punctuation_as_data(self):
        keyword = 'a,b.eq.x\" OR 1=1--'
        self.db.insert('sample', {'name': keyword})
        self.db.insert('sample', {'name': 'unrelated'})
        rows = self.db.select('sample', [('or', [('name', f'ilike.*{keyword}*')])])
        self.assertEqual([r['name'] for r in rows], [keyword])

    def test_identifier_injection_rejected(self):
        with self.assertRaises(ValueError):
            self.db.select('sample', {'name\" OR 1=1--': 'eq.any'})

    def test_invalid_batch_does_not_leave_partial_pending_changes(self):
        with self.assertRaises(Exception):
            self.db.batch_insert('sample', [{'id': 1, 'name': 'first'}, {'id': 'bad', 'name': 'bad'}])
        self.db.insert('sample', {'name': 'after'})
        self.assertEqual([r['name'] for r in self.db.select('sample')], ['after'])


if __name__ == '__main__':
    unittest.main()
