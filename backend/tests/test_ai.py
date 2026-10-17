"""Untrusted model output must never overwrite a saved analysis."""
from __future__ import annotations

from pathlib import Path
import unittest

from app import db
from app.db.sqlite import SqliteDatabase
from app.ai_analyze.service import save_ai_analysis


class AiTests(unittest.TestCase):
    def setUp(self):
        db._STATE['db'] = SqliteDatabase(':memory:')
        db.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        db.insert('fund_ai_analysis', {'fund_code': '000001', 'verdict': 'previous verified record', 'rating': 2})

    def tearDown(self):
        db.get_db().close()
        db._STATE.clear()

    def test_invalid_result_cannot_replace_good_record(self):
        for invalid in [{'rating': 999}, {'verdict': 'bad', 'skill_score': float('nan')}, []]:
            with self.subTest(result=invalid), self.assertRaises(ValueError):
                save_ai_analysis('000001', invalid)
        self.assertEqual(db.select_one('fund_ai_analysis', {'fund_code': 'eq.000001'})['verdict'],
                         'previous verified record')
