"""Atomic HTTP ledger commands, optionally replayable by Idempotency-Key."""
from __future__ import annotations

from functools import wraps
import hashlib
import json

from flask import jsonify, make_response, request

from app import db as database, preset_access


class _RejectedCommand(Exception):
    """Carry an HTTP rejection through the transaction rollback boundary."""

    def __init__(self, response):
        super().__init__('Rejected command')
        self.response = response


def ledger_write(function):
    """Hold one transaction through validation, writes and successful-response recording."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        key = request.headers.get('Idempotency-Key')
        if key and (len(key) > 128 or not key.isascii()):
            raise ValueError('Idempotency-Key 无效')
        uid = preset_access.current_user_id()
        canonical = json.dumps([request.method, request.path, sorted(request.args.items(multi=True)),
                                request.get_json(silent=True)], sort_keys=True, allow_nan=False)
        fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
        try:
            with database.transaction():
                if key:
                    old = database.select_one('request_results', {'user_id': f'eq.{uid}', 'request_key': f'eq.{key}'})
                    if old:
                        if old['fingerprint'] != fingerprint:
                            return jsonify({'detail': '同一请求键不能用于不同内容'}), 409
                        return jsonify(json.loads(old['result_json'])), old['status_code']
                response = make_response(function(*args, **kwargs))
                if response.status_code >= 400:
                    raise _RejectedCommand(response)
                if key:
                    database.insert('request_results', {'user_id': uid, 'request_key': key, 'fingerprint': fingerprint,
                                    'result_json': json.dumps(response.get_json(), ensure_ascii=False, allow_nan=False),
                                    'status_code': response.status_code})
                return response
        except _RejectedCommand as rejected:
            return rejected.response
    return wrapped
