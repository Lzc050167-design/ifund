#!/usr/bin/env python3
"""fund_holdings worker：拉取股票/债券持仓，按基金全量替换。"""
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
import re

import requests
from bs4 import BeautifulSoup
from akshare.utils import demjson

from app.common import worker_base
from app.fund_holdings.crud import holdings_crud

_QUARTER_RE = re.compile(r"(\d{4})\s*年\s*第?\s*([1-4])\s*季度")


def _number(value):
    return worker_base.safe_float(value.replace(",", "").rstrip("%"))


def _archive_rows(code, year, kind, now):
    stock = kind == "stock"
    label = "股票" if stock else "债券"
    page = "ccmx" if stock else "ccmx1"
    response = requests.get(
        "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
        params={"type": "jjcc" if stock else "zqcc", "code": code, "year": str(year), "topline": "100", "month": ""},
        headers={"Referer": f"https://fundf10.eastmoney.com/{page}_{code}.html", "User-Agent": "Mozilla/5.0"},
        timeout=(5, 20))
    response.raise_for_status()
    text = response.content.decode("utf-8-sig")
    data = demjson.decode(text[text.index("{"):text.rindex("}") + 1])
    html = data["content"]
    if not isinstance(html, str):
        raise ValueError("东财持仓响应缺少披露内容")
    if not html.strip():
        return []
    soup = BeautifulSoup(html, "lxml")
    rows = []
    for table in soup.select("table"):
        heading = table.find_previous("h4")
        quarter = _QUARTER_RE.search(heading.get_text(strip=True)) if heading else None
        if not quarter or int(quarter[1]) != year:
            raise ValueError("东财持仓报告期无法核对")
        records = table.select("tr")
        headers = [re.sub(r"\s+", "", cell.get_text()) for cell in records[0].find_all(["th", "td"])]
        if not {label + "代码", label + "名称", "占净值比例"}.issubset(headers):
            raise ValueError("东财持仓表字段无法识别")
        for record in records[1:]:
            cells = [td.get_text(strip=True) for td in record.find_all("td")]
            if len(cells) != len(headers):
                raise ValueError("东财持仓表行不完整")
            item = dict(zip(headers, cells))
            value = next((v for k, v in item.items() if k.startswith("持仓市值")), "")
            amount = next((v for k, v in item.items() if k.startswith("持股数")), "")
            rows.append({"fund_code": code, "quarter": f"{year}Q{quarter[2]}", "holding_type": kind,
                         "asset_code": item[label + "代码"], "asset_name": item[label + "名称"],
                         "hold_ratio": _number(item["占净值比例"]), "hold_amount": _number(amount),
                         "hold_market_value": _number(value), "raw_data": "{}", "fetch_time": now})
    if not rows and "暂无" not in soup.get_text(strip=True):
        raise ValueError("东财响应中没有可识别的持仓披露")
    return rows


def _dedup(rows):
    seen = {}
    for row in rows:
        key = (row["fund_code"], row["quarter"], row["holding_type"], row["asset_code"])
        seen[key] = row
    return list(seen.values())


def _process_one(code):
    now = datetime.datetime.now().isoformat()
    year = datetime.date.today().year
    rows = []
    for target_year in (year - 1, year):
        for kind in ("stock", "bond"):
            rows.extend(_archive_rows(code, target_year, kind, now))
    holdings_crud.upsert(code, _dedup(rows))
    return "success"


if __name__ == "__main__":
    worker_base.main(_process_one)
