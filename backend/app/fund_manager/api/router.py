"""基金经理 API：/api/fund_manager。"""
from __future__ import annotations

import json
from pathlib import Path

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app import db as database
from app import preset_access
from app.common.sync_launcher import start_sync_task
from app.common.task_support import get_running, terminate_flow
from app.fund_manager.crud import manager_crud

bp = Blueprint("fund_manager", __name__, url_prefix="/api/fund_manager")

_WORKER_SCRIPT = str(Path(__file__).resolve().parents[1] / "fetch" / "worker.py")


@bp.post("/sync")
@jwt_required()
def sync():
    """触发经理数据采集任务。"""
    if get_running("fetch_fund_manager"):
        return jsonify({"detail": "已有运行中的任务"}), 409
    codes = None
    preset_id = request.args.get("presetId", type=int)
    if preset_id:
        uid = preset_access.current_user_id()
        if not preset_access.owned_preset(preset_id, uid):
            return jsonify({'detail': '预设不存在'}), 404
        snap = database.select_one("fund_snapshots", {"preset_id": f"eq.{preset_id}", "user_id": f"eq.{uid}"})
        items = json.loads(snap.get("items_json") or "[]") if snap else []
        codes = [it["code"] for it in items if it.get("code")]
        if not codes:
            return jsonify({'detail': '预设镜像为空，未启动全量采集'}), 400
    if codes is None and not database.select_one("funds"):
        return jsonify({"detail": "当前基金名单为空，请先同步基金名单"}), 400
    task_id = start_sync_task("fetch_fund_manager", _WORKER_SCRIPT, codes=codes)
    return jsonify({"task_id": task_id})


@bp.get("/task/running")
def task_running():
    """查询当前是否有运行中的采集任务。"""
    task = get_running("fetch_fund_manager")
    return jsonify(task)


@bp.post("/task/<int:task_id>/terminate")
@jwt_required()
def terminate_endpoint(task_id):
    """终止指定任务。"""
    return terminate_flow('fund_manager', task_id)


@bp.get('/task/latest')
def task_latest():
    """Retain final collection outcomes for the UI."""
    return jsonify(database.select_one('fetch_tasks', {'task_type': 'eq.fetch_fund_manager', 'order': 'id.desc'}))


@bp.get("/list")
@jwt_required()
def list_managers():
    """分页列表。"""
    keyword = request.args.get("keyword", "")
    coverage = request.args.get("coverage", "all")
    preset_id = request.args.get("presetId", type=int)
    page = max(1, request.args.get("page", 1, type=int))
    page_size = min(200, request.args.get("pageSize", 50, type=int))
    sort_field = request.args.get("sortField", "code")
    sort_order = request.args.get("sortOrder", "asc")
    total, items = manager_crud.list_summary(
        keyword=keyword, coverage=coverage, preset_id=preset_id,
        skip=(page - 1) * page_size, limit=page_size,
        order_field=sort_field, order_dir=sort_order,
    )
    return jsonify({"total": total, "items": items})


@bp.get("/tenure/<code>")
@jwt_required()
def tenure(code):
    """单只基金完整任职史。"""
    rows = manager_crud.get_tenure(code)
    return jsonify(rows)


@bp.get("/stats")
@jwt_required()
def stats():
    """覆盖率统计。"""
    return jsonify(manager_crud.coverage_stats())
