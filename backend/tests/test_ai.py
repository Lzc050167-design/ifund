"""Untrusted model output must never overwrite a saved analysis."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

import requests

from app import db
from app.db.migrations import migrate
from app.db.sqlite import SqliteDatabase
from app.ai_analyze.service import _deepseek_config, analyze_fund_streaming, save_ai_analysis


class AiTests(unittest.TestCase):
    def setUp(self):
        db._STATE['db'] = SqliteDatabase(':memory:')
        db.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        migrate(db.get_db())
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

    def provider_stream(self, deltas, finish):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        chunks = [{'choices': [{'delta': delta, 'finish_reason': None}]} for delta in deltas]
        if finish:
            chunks.append({'choices': [{'delta': {}, 'finish_reason': finish}]})
        lines = [b'data: ' + json.dumps(chunk).encode() for chunk in chunks]
        response.iter_lines.return_value = [b': keep-alive', b'', *lines] + ([b'data: [DONE]'] if finish else [])
        return response

    @unittest.skipUnless(os.name == 'nt', 'Windows proxy settings')
    @patch('urllib.request.getproxies_registry', return_value={'https': 'http://127.0.0.1:7897'})
    @patch('urllib.request.proxy_bypass_registry', return_value=False)
    @patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'unit-test-key', 'NO_PROXY': 'localhost'}, clear=True)
    def test_windows_proxy_with_only_bypass_environment(self, _bypass, _registry):
        self.assertEqual(_deepseek_config().get('proxies'), {'https': 'http://127.0.0.1:7897'})
        with patch.dict(os.environ, NO_PROXY='api.deepseek.com'):
            self.assertFalse(_deepseek_config().get('proxies'))
        with patch.dict(os.environ, HTTPS_PROXY='http://explicit.test'):
            self.assertFalse(_deepseek_config().get('proxies'))

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key', AI_TIMEOUT_SECONDS='150')
    @patch('app.ai_analyze.service.requests.post')
    def test_streamed_tool_call_continues_and_saves_result(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        tool = {'id': 'call_1', 'type': 'function',
                'function': {'name': 'inspect_dimension', 'arguments': '{"dimension":"profile"}'}}
        start = {**tool, 'index': 0, 'function': {**tool['function'], 'arguments': '{"dimension":'}}
        result = {'verdict': 'verified', 'rating': 1, 'recommend': 0, 'skill_score': 50,
                  'luck_verdict': 'mixed', 'concentration': 'focused', 'confidence': 'low'}
        responses = iter([
            self.provider_stream([{'reasoning_content': 'inspect'}, {'tool_calls': [start]},
                                  {'tool_calls': [{'index': 0, 'function': {'arguments': '"profile"}'}}]}],
                                 'tool_calls'),
            self.provider_stream([{'content': json.dumps(result)}], 'stop'),
        ])

        def slow_provider(*_args, **kwargs):
            if not (kwargs.get('stream') and kwargs['json'].get('stream')):
                raise requests.ReadTimeout('waiting for the complete response')
            if kwargs['timeout'][1] < 45:
                raise requests.ReadTimeout('provider paused between chunks for 45 seconds')
            return next(responses)

        post.side_effect = slow_provider
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual([e['type'] for e in events], ['started', 'round', 'chunk', 'done'])
        self.assertTrue(post.call_args.kwargs['stream'])
        self.assertTrue(post.call_args.kwargs['json']['stream'])
        history = post.call_args.kwargs['json']['messages']
        self.assertEqual(history[2]['tool_calls'], [tool])
        self.assertEqual(history[2]['reasoning_content'], 'inspect')
        self.assertEqual(history[3]['tool_call_id'], 'call_1')
        self.assertEqual(db.select_one('fund_ai_analysis', {'fund_code': 'eq.000001'})['verdict'], 'verified')

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_invalid_tool_arguments_allow_model_to_correct_call(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        call = {'index': 0, 'id': 'bad', 'type': 'function',
                'function': {'name': 'inspect_dimension', 'arguments': '{"dimension":"pro'}}
        result = {'verdict': 'corrected', 'rating': 1, 'recommend': 0, 'skill_score': 50,
                  'luck_verdict': 'mixed', 'concentration': 'focused', 'confidence': 'low'}
        fixed = {**call, 'id': 'fixed', 'function': {'name': 'inspect_dimension', 'arguments': '{"dimension":"nav"}'}}
        post.side_effect = [self.provider_stream([{'tool_calls': [call]}], 'tool_calls'),
                            self.provider_stream([{'tool_calls': [fixed]}], 'tool_calls'),
                            self.provider_stream([{'content': json.dumps(result)}], 'stop')]
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual([e['type'] for e in events], ['started', 'round', 'round', 'chunk', 'done'])
        self.assertEqual(events[1]['args'], {})
        self.assertIn('参数', events[1]['observation'])
        self.assertEqual(events[2]['args'], {'dimension': 'nav'})

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_incomplete_provider_stream_preserves_record(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        post.return_value = self.provider_stream([{'content': '{"verdict":'}], None)
        post.return_value.json.side_effect = ValueError('incomplete body')
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual(events[-1]['type'], 'error')
        self.assertIn('中断', events[-1]['detail'])
        self.assertEqual(db.select_one('fund_ai_analysis', {'fund_code': 'eq.000001'})['verdict'],
                         'previous verified record')
        self.assertEqual(post.call_count, 3)

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_disconnect_and_server_busy_recover_in_current_round(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        call = {'index': 0, 'id': 'first', 'type': 'function',
                'function': {'name': 'inspect_dimension', 'arguments': '{"dimension":"nav"}'}}
        partial = self.provider_stream([{'content': 'discard this fragment'}], None)
        busy = self.provider_stream([], None)
        busy.status_code = 503
        busy.headers = {'Retry-After': '0'}
        result = dict(verdict='recovered', rating=1, recommend=0, skill_score=50,
                      luck_verdict='mixed', concentration='focused', confidence='low')
        post.side_effect = [self.provider_stream([{'tool_calls': [call]}], 'tool_calls'), partial, busy,
                            self.provider_stream([{'content': json.dumps(result)}], 'stop')]
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual([e['type'] for e in events], ['started', 'round', 'retry', 'retry', 'chunk', 'done'])
        self.assertEqual(events[-1]['tool_calls'], 1)
        self.assertEqual(db.select_one('fund_ai_analysis', {'fund_code': 'eq.000001'})['verdict'], 'recovered')

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_last_round_concludes_after_repeated_tool_calls(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        call = {'index': 0, 'id': 'tool', 'type': 'function',
                'function': {'name': 'inspect_dimension', 'arguments': '{"dimension":"nav"}'}}
        result = dict(verdict='concluded', rating=1, recommend=0, skill_score=50,
                      luck_verdict='mixed', concentration='focused', confidence='low')

        def provider(*_args, **kwargs):
            if 'tools' in kwargs['json']:
                return self.provider_stream([{'tool_calls': [call]}], 'tool_calls')
            return self.provider_stream([{'content': json.dumps(result)}], 'stop')

        post.side_effect = provider
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual(events[-1]['type'], 'done')
        self.assertEqual(post.call_count, 6)

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_cancel_at_reconnect_releases_slot(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        post.side_effect = requests.ConnectionError('offline')
        cancel = Event()
        stream = analyze_fund_streaming('000001', cancel)
        self.assertEqual(next(stream)['type'], 'started')
        self.assertEqual(next(stream)['type'], 'retry')
        cancel.set()
        self.assertIn('取消', list(stream)[-1]['detail'])
        self.assertEqual(post.call_count, 1)
        following = analyze_fund_streaming('000001')
        try:
            self.assertEqual(next(following)['type'], 'started')
        finally:
            following.close()

    @patch.dict('os.environ', DEEPSEEK_API_KEY='unit-test-key')
    @patch('app.ai_analyze.service.requests.post')
    def test_permanent_errors_and_long_rate_limit_do_not_replay(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        for status in (401, 402, 429):
            with self.subTest(status=status):
                post.reset_mock()
                response = self.provider_stream([], None)
                response.status_code = status
                response.headers = {'Retry-After': '600'}
                post.return_value = response
                events = list(analyze_fund_streaming('000001'))
                self.assertEqual([e['type'] for e in events], ['started', 'error'])
                self.assertEqual(post.call_count, 1)

    @patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test', 'HTTPS_PROXY': 'http://127.0.0.1:1',
                             'NO_PROXY': 'localhost'}, clear=True)
    @patch('app.ai_analyze.service.requests.post')
    def test_local_proxy_outage_retries_direct_and_saves(self, post):
        db.insert('funds', {'code': '000001', 'name': 'test'})
        result = dict(verdict='recovered', rating=1, recommend=0, skill_score=50,
                      luck_verdict='mixed', concentration='focused', confidence='low')

        def provider(*_args, **kwargs):
            # requests merges environment proxies unless the scheme has an explicit override.
            if (kwargs.get('proxies') or {}).get('https') != '':
                raise requests.exceptions.ProxyError('local relay unavailable')
            return self.provider_stream([{'content': json.dumps(result)}], 'stop')

        post.side_effect = provider
        events = list(analyze_fund_streaming('000001'))
        self.assertEqual(events[-1]['type'], 'done')
        self.assertEqual(post.call_count, 2)
        self.assertIn('代理', events[1]['detail'])
