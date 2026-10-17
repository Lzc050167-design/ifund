#!/usr/bin/env python3
"""fund_nav worker：增量拉取单位净值走势 + 累计收益率走势。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_BACKEND_DIR = os.getenv("IFUND_BACKEND_DIR") or str(Path(__file__).resolve().parents[3])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
os.chdir(_BACKEND_DIR)

# pylint: disable=wrong-import-position
import datetime
import logging

import akshare as ak  # pylint: disable=import-error

from app import db as database

from app.common import worker_base
from app.fund_nav.crud import nav_crud
from app.trade_calendar.crud import calendar_crud


def _acc_nav_map(code):
    """累计净值走势 → ``{trade_date: 累计净值}``。

    累计净值（复权口径，分红除息日不断崖）在「累计净值走势」接口里，
    「单位净值走势」接口**不返回**该列，故需单独拉一次按日期对齐。
    接口异常时返回空表，降级为只存单位净值。
    """
    try:
        frame = ak.fund_open_fund_info_em(symbol=code, indicator="累计净值走势")
    except Exception:  # pylint: disable=broad-exception-caught
        logging.exception("累计净值采集失败: %s", code)
        return {}
    return {
        str(row["净值日期"]): worker_base.safe_float(row.get("累计净值"))
        for _, row in frame.iterrows()
    }


def _nav_rows(code, _stored, now):
    frame = ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势")
    acc_map = _acc_nav_map(code)
    previous = {row['trade_date']: row.get('acc_nav') for row in database.select('fund_nav',
                                                                        {'fund_code': f'eq.{code}'})}
    rows = []
    for _, row in frame.iterrows():
        day = str(row["净值日期"])
        rows.append({
            "fund_code": code, "trade_date": day,
            "nav": worker_base.safe_float(row.get("单位净值")),
            "acc_nav": acc_map.get(day) if acc_map.get(day) is not None else previous.get(day),
            "daily_return": worker_base.safe_float(row.get("日增长率")),
            "fetch_time": now,
        })
    return rows


def _cum_rows(code, _stored, now):
    frame = ak.fund_open_fund_info_em(symbol=code, indicator="累计收益率走势")
    rows = []
    for _, row in frame.iterrows():
        day = str(row["日期"])
        rows.append({
            "fund_code": code, "trade_date": day,
            "cum_return": worker_base.safe_float(row.get("累计收益率")),
            "fetch_time": now,
        })
    return rows


def _process_one(code):
    base = calendar_crud.base_trade_date()
    nav_stored = nav_crud.stored_latest(code, 'fund_nav')
    cum_stored = nav_crud.stored_latest(code, 'fund_cum_return')
    now = datetime.datetime.now().isoformat()
    refreshed = False
    # Full upstream series are returned anyway; re-upsert them to retain historical corrections.
    if not (base and nav_stored and nav_stored >= base):
        rows = _nav_rows(code, nav_stored, now)
        if not rows:
            raise ValueError(f'{code} 上游单位净值为空')
        nav_crud.insert_rows('fund_nav', rows)
        refreshed = True
    if not (base and cum_stored and cum_stored >= base):
        rows = _cum_rows(code, cum_stored, now)
        if not rows:
            raise ValueError(f'{code} 上游累计收益为空')
        nav_crud.insert_rows('fund_cum_return', rows)
        refreshed = True
    return 'success' if refreshed else 'skip'


if __name__ == "__main__":
    worker_base.main(_process_one)
