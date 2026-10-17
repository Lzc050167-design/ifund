"""交易日历蓝图：同步拉取（无 worker 子进程）。"""
from __future__ import annotations


from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app import db as database
from app.common import task_runner
from app.config import BACKEND_DIR
from app.trade_calendar.crud import calendar_crud

bp = Blueprint("trade_calendar", __name__, url_prefix="/api/trade_calendar")

TASK_TYPE = "fetch_trade_calendar"


@bp.get("/dates")
def get_dates():
    """列出交易日，可选 ?year= 过滤。"""
    year = request.args.get("year")
    return jsonify({"dates": calendar_crud.list_dates(year)})


@bp.get("/task/latest")
def latest_task():
    """最近一次同步任务状态。"""
    row = database.select_one("fetch_tasks", {
        "task_type": f"eq.{TASK_TYPE}", "order": "id.desc",
    })
    return jsonify(row or {})


@bp.post("/sync")
@jwt_required()
def sync():
    """Refresh in a supervised subprocess so the HTTP server stays responsive."""
    task_id = task_runner.launch_worker(BACKEND_DIR / 'app/common/catalog_worker.py', TASK_TYPE,
                                        extra_args=['calendar'])
    return jsonify({'task_id': task_id}), 202
