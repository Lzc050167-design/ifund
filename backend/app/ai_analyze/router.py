"""AI 定性分析蓝图：流式分析 + 提示词管理。"""
from __future__ import annotations

import json
import logging
import threading

from flask import Blueprint, Response, jsonify, request, stream_with_context

from flask_jwt_extended import jwt_required

from app.preset_access import current_user_id

from .service import (
    analyze_fund_streaming,
    get_prompt,
    set_prompt,
    reset_prompt,
    DEFAULT_SYSTEM_PROMPT,
    DEFAULT_USER_PROMPT_TEMPLATE,
)

logger = logging.getLogger(__name__)

bp = Blueprint("ai_analyze", __name__, url_prefix="/api/fund")
_ACTIVE: dict[tuple[int, str], threading.Event] = {}


@bp.post("/<code>/ai-analyze")
@jwt_required()
def ai_analyze(code):
    """Start one bounded job; cancellation is scoped to the authenticated user."""
    key = (current_user_id(), code)
    cancel = threading.Event()
    stream = analyze_fund_streaming(code, cancel)
    first = next(stream)
    if first.get('type') == 'error':
        stream.close()
        return jsonify({'detail': first['detail']}), first.get('status', 400)
    _ACTIVE[key] = cancel

    def generate():
        try:
            yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n"
            for item in stream:
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            cancel.set()
            stream.close()
            _ACTIVE.pop(key, None)

    response = Response(stream_with_context(generate()), mimetype='text/event-stream',
                        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
    response.call_on_close(stream.close)
    return response


@bp.post('/<code>/ai-analyze/cancel')
@jwt_required()
def cancel_analysis(code):
    """Stop between provider calls; the active call has a 30 second read timeout."""
    active = _ACTIVE.get((current_user_id(), code))
    if active:
        active.set()
    return jsonify({'ok': True})


@bp.get("/ai-prompt")
@jwt_required()
def get_ai_prompt():
    """获取 AI 分析提示词。"""
    return jsonify({
        "system": get_prompt("ai_analyze_system", DEFAULT_SYSTEM_PROMPT),
        "user": get_prompt("ai_analyze_user", DEFAULT_USER_PROMPT_TEMPLATE),
    })


@bp.put("/ai-prompt")
@jwt_required()
def update_ai_prompt():
    """更新 AI 分析提示词。"""
    data = request.get_json(silent=True) or {}
    if "system" in data:
        set_prompt("ai_analyze_system", data["system"])
    if "user" in data:
        set_prompt("ai_analyze_user", data["user"])
    return jsonify({"ok": True})


@bp.delete("/ai-prompt")
@jwt_required()
def reset_ai_prompt():
    """恢复默认：删除 app_settings 覆盖，回落到 prompts/*.md 文件默认值，并返回默认内容。"""
    reset_prompt("ai_analyze_system")
    reset_prompt("ai_analyze_user")
    return jsonify({
        "system": DEFAULT_SYSTEM_PROMPT,
        "user": DEFAULT_USER_PROMPT_TEMPLATE,
    })
