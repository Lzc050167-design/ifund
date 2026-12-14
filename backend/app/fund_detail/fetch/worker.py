#!/usr/bin/env python3
"""fund_detail worker：拉取雪球四接口，映射为 fund_details 单行 upsert。"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

_BACKEND_DIR = os.getenv("IFUND_BACKEND_DIR") or str(Path(__file__).resolve().parents[3])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
os.chdir(_BACKEND_DIR)

# pylint: disable=wrong-import-position
import akshare as ak  # pylint: disable=import-error

from app.common import worker_base
from app.fund_detail.crud import detail_crud
from app.fund_detail.fetch import mapper
from app.fund_nav.crud import nav_crud
from app.trade_calendar.crud import calendar_crud


def _try(func, code):
    try:
        return func(symbol=code, timeout=15)
    except Exception:  # pylint: disable=broad-exception-caught
        logging.warning("雪球接口 %s 拉取失败：%s", func.__name__, code, exc_info=True)
        return None


def _process_one(code):
    latest = calendar_crud.base_trade_date()  # 保守基准交易日，统一缓存判据
    if not detail_crud.is_expired(code, latest):
        return "skip"
    try:
        basic = ak.fund_individual_basic_info_xq(symbol=code, timeout=15)
    except Exception as exc:
        raise RuntimeError(f"雪球基金档案请求失败（{type(exc).__name__}），请检查网络或本机代理") from exc
    if basic is None or basic.empty:
        raise ValueError("雪球未返回基金档案，已有资料已保留")
    hold = _try(ak.fund_individual_detail_hold_xq, code)
    analysis = _try(ak.fund_individual_analysis_xq, code)
    achievement = _try(ak.fund_individual_achievement_xq, code)
    # 核心档案（名称/规模/经理/类型等）必须由 basic 提供；缺失则放弃本次写入，
    # 避免用空值覆盖库里已有的好数据（"拉取后详情消失"的根因）。
    columns = mapper.map_all(basic, hold, analysis, achievement, latest)
    # 今年以来收益改用本地净值自算（数据源快照常滞后，与最新净值对不上）
    ytd = nav_crud.ytd_return(code)
    if ytd is not None:
        columns["return_ytd"] = ytd
    detail_crud.upsert(code, columns)
    return "success"


if __name__ == "__main__":
    worker_base.main(_process_one)
