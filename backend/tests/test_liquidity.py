from __future__ import annotations

import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from app.perpetual.algo import liquidity, loader


def fund(code="007353", name="工银科技创新3年封闭混合"):
    return {"code": code, "name": name}


def row(buy="开放申购", sell="开放赎回", name="工银科技创新混合", next_day=""):
    return [name, buy, sell, next_day, "10000"]


def screen(rows, terms=None, as_of=None):
    with (patch.object(liquidity, "snapshot", return_value=({"rows": rows, "checked": 100}, False)),
          patch.object(liquidity, "verified_terms", return_value=terms or {})):
        return liquidity.screen([fund()], as_of)


def test_names_cannot_veto_a_fund():
    with patch.object(loader.database, "select", return_value=[
        dict(fund_code="007353", fund_type="混合型-偏股", fund_name="工银科技创新3年封闭混合"),
        dict(fund_code="501096", fund_type="混合型-偏股", fund_name="国联安科创3年灵活配置混合"),
        dict(fund_code="000001", fund_type="股票型", fund_name="年月季"),
        dict(fund_code="110011", fund_type="QDII-混合偏股", fund_name="普通名称")]):
        assert [f["code"] for f in loader.load_universe()] == ["007353", "501096", "000001"]
    funds, report = screen({"007353": row()})
    assert funds[0]["name"] == "工银科技创新混合"
    assert not report["items"]


@pytest.mark.parametrize("code,buy,sell", [
    ("001117", "暂停申购", "暂停赎回"), ("009468", "开放申购", "暂停赎回"),
    ("000003", "暂停申购", "开放赎回"), ("000004", "封闭期", "封闭期")])
def test_actual_restrictions(code, buy, sell):
    with patch.object(liquidity, "snapshot", return_value=({"rows": {code: row(buy, sell)}, "checked": 100}, False)):
        funds, report = liquidity.screen([fund(code, "普通基金")], None)
    assert not funds and report["blocked"] == 1


def test_unknown_limits_and_terms():
    for rows in ({}, {"007353": row("", "")}, {"007353": row(sell="未知")}):
        funds, report = screen(rows)
        assert not funds and report["pending"] == 1
    funds, report = screen({"007353": row(buy="限大额")})
    assert funds and report["limited"] == 1 and "10000" in report["items"][0]["reason"]
    funds, report = screen({"007353": row(name="示例一年持有期混合")})
    assert funds and report["items"][0]["status"] == "期限提示"
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for rule in ({"minimum_days": 30}, {"closed_until": tomorrow}, {"periodic": True}):
        funds, report = screen({"007353": row()}, {"007353": rule})
        assert not funds and report["blocked"] == 1
    funds, _ = screen({"007353": row()}, {"007353": {"closed_until": "2000-01-01"}})
    assert funds


def test_historical_never_uses_live_state():
    with patch.object(liquidity, "snapshot", side_effect=AssertionError):
        funds, report = liquidity.screen([fund()], "2021-01-01")
    assert funds and report["mode"] == "historical"


def test_parse_and_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("IFUND_RUNTIME_DIR", str(tmp_path))
    data = [["007353", "测试", "股票型", "", "", "开放申购", "开放赎回", "", "", "10000"]]
    text = 'var reData={datas:' + json.dumps(data) + ',record:"1",pages:"1"}'
    assert liquidity.parse(text)["007353"] == row(name="测试")
    for invalid in ("<html>", text.replace('record:"1"', 'record:"2"'), text.replace('pages:"1"', 'pages:"2"')):
        with pytest.raises(ValueError):
            liquidity.parse(invalid)
    with (patch.object(liquidity, "download", return_value={"007353": row()}) as download,
          patch.object(liquidity.time, "time", return_value=100000)):
        assert liquidity.snapshot()[0]["rows"]["007353"] == row()
        liquidity.snapshot()
        download.assert_called_once()
    with patch.object(liquidity, "download", side_effect=ValueError):
        with patch.object(liquidity.time, "time", return_value=103600):
            assert liquidity.snapshot()[1]
        with patch.object(liquidity.time, "time", return_value=200000):
            funds, report = liquidity.screen([fund()], None)
            assert not funds and report["pending"] == 1


def test_contract_file_validation_and_no_future_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("IFUND_RUNTIME_DIR", str(tmp_path))
    path = tmp_path / "perpetual_terms.json"
    path.write_text('{"007353":{"minimum_days":30}}', encoding="utf8")
    assert liquidity.verified_terms()["007353"]["minimum_days"] == 30
    for invalid in ('{"007353":{"minimum_days":"30"}}', '{"007353":{"closed_until":"bad"}}', '[]'):
        path.write_text(invalid, encoding="utf8")
        with pytest.raises(ValueError):
            liquidity.verified_terms()
    with pytest.raises(ValueError):
        liquidity.screen([fund()], (date.today() + timedelta(days=1)).isoformat())
