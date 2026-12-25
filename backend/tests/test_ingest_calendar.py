"""交易日历补全与目标交易日判定单测（不联网 / 不依赖 baostock）。"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "ingest_calendar.py"
_spec = importlib.util.spec_from_file_location("ingest_calendar", _SCRIPT)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
sys.modules["ingest_calendar"] = mod
_spec.loader.exec_module(mod)


def _calendar(path: Path, days: list[str]) -> Path:
    pl.DataFrame({"date": days, "is_open": [1] * len(days)}).write_parquet(path)
    return path


def test_parse_fuyao_open_days():
    payload = {"code": 0, "data": {"item": [
        {"date": "20261223"}, {"date": "20261224"}, {"date": "20261225"},
    ]}}
    assert mod.parse_fuyao_open_days(payload) == ["2026-12-23", "2026-12-24", "2026-12-25"]
    with pytest.raises(ValueError):
        mod.parse_fuyao_open_days({"code": 2003, "message": "Missing X-api-key"})


def test_ensure_calendar_fresh_skips_network(tmp_path: Path):
    cal = _calendar(tmp_path / "trade_calendar.parquet",
                    ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
                     "2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30",
                     "2026-12-31", "2027-01-04"])

    def boom(_s, _e):
        raise AssertionError("fresh calendar must not call network")

    days = mod.ensure_trade_calendar(cal, today="2026-12-25", fetchers=(boom,))
    assert days[-1] == "2027-01-04"


def test_ensure_calendar_refreshes_once_when_stale(tmp_path: Path):
    """2026-12-25 故障复现：日历停在 12-22，必须刷新才能让目标日前进。"""
    cal = _calendar(tmp_path / "trade_calendar.parquet",
                    ["2026-12-18", "2026-12-21", "2026-12-22"])
    calls: list[tuple[str, str]] = []

    def fake(start, end):
        calls.append((start, end))
        return ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
                "2026-12-25", "2026-12-28", "2027-01-04"]

    days = mod.ensure_trade_calendar(cal, today="2026-12-25", fetchers=(fake,))
    assert days[0] == "2026-12-18" and days[-1] == "2027-01-04"
    assert "2026-12-23" in days and "2026-12-24" in days
    assert len(calls) == 1
    assert calls[0][0] <= "2026-12-21" and calls[0][1] >= "2027-01-01"
    # 落盘后第二次调用直接命中新鲜缓存，不再联网
    again = mod.ensure_trade_calendar(
        cal, today="2026-12-25",
        fetchers=(lambda s, e: (_ for _ in ()).throw(AssertionError("should skip")),),
    )
    assert again == days
    # resolve 能在 12-25 盘前/盘后正确选出 12-24 / 12-25
    assert mod.resolve_target_end(again, datetime(2026, 12, 25, 21, 0)) == "2026-12-25"
    assert mod.resolve_target_end(again, datetime(2026, 12, 25, 10, 9)) == "2026-12-24"


def test_ensure_calendar_falls_back_to_second_source(tmp_path: Path):
    cal = _calendar(tmp_path / "trade_calendar.parquet", ["2026-12-22"])

    def fail(_s, _e):
        raise RuntimeError("fuyao down")

    def ok(_s, _e):
        return ["2026-12-23", "2026-12-24", "2026-12-25", "2027-01-04"]

    days = mod.ensure_trade_calendar(cal, today="2026-12-25", fetchers=(fail, ok))
    assert days[0] == "2026-12-22" and days[-1] == "2027-01-04"


def test_ensure_calendar_all_sources_fail_weekday_fallback_not_persisted(tmp_path: Path):
    cal = _calendar(tmp_path / "trade_calendar.parquet", ["2026-12-18", "2026-12-22"])

    def fail(_s, _e):
        raise RuntimeError("all down")

    days = mod.ensure_trade_calendar(cal, today="2026-12-25", fetchers=(fail,))
    # 12-23(三) 12-24(四) 12-25(五) 为工作日近似；文件保持原样
    assert "2026-12-23" in days and "2026-12-24" in days and "2026-12-25" in days
    assert mod.read_open_days(cal) == ["2026-12-18", "2026-12-22"]
    assert mod.resolve_target_end(days, datetime(2026, 12, 25, 21, 0)) == "2026-12-25"


def test_resolve_target_end_boundaries_and_weekend():
    days = ["2026-12-24", "2026-12-25", "2026-12-28"]
    assert mod.resolve_target_end(days, datetime(2026, 12, 25, 15, 4)) == "2026-12-24"
    assert mod.resolve_target_end(days, datetime(2026, 12, 25, 15, 5)) == "2026-12-25"
    # 周六 01:00 的 5m 槽取周五
    assert mod.resolve_target_end(days, datetime(2026, 12, 26, 1, 0)) == "2026-12-25"
    # 周一盘中取上一交易日周五
    assert mod.resolve_target_end(days, datetime(2026, 12, 28, 10, 30)) == "2026-12-25"
    # 周一收盘后取周一
    assert mod.resolve_target_end(days, datetime(2026, 12, 28, 21, 0)) == "2026-12-28"


def test_ths_ingest_uses_shared_calendar_module():
    """ths_ingest_daily 必须引用共享日历补全（防止回退成只读旧日历）。"""
    text = _SCRIPT.with_name("ths_ingest_daily.py").read_text(encoding="utf-8")
    assert "ensure_trade_calendar" in text and "resolve_target_end" in text
    m5 = _SCRIPT.with_name("ll_quan_minute5.py").read_text(encoding="utf-8")
    assert "ensure_trade_calendar" in m5 and "resolve_target_end" in m5
