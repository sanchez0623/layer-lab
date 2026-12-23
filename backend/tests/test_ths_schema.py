"""THS schema 单一真相源单测：上海零点、代码映射、缓存映射往返。"""
from __future__ import annotations

import polars as pl

from app.ths_schema import (
    CACHE_COLUMNS,
    THS_COLUMN_MAP,
    THS_DAILY_COLUMNS,
    build_cache_frame,
    build_ths_frame,
    ms_to_day,
    sh_ms,
    to_bs_code,
    to_thscode,
)


def test_shanghai_midnight_epoch_roundtrip():
    assert sh_ms("2026-12-16") == 1797350400000
    assert ms_to_day(sh_ms("2026-12-16")) == "2026-12-16"
    assert ms_to_day(sh_ms("2026-12-23")) == "2026-12-23"


def test_code_mapping():
    assert to_thscode("sz.300750") == "300750.SZ"
    assert to_thscode("sh.688981") == "688981.SH"
    assert to_bs_code("300750.SZ") == "sz.300750"
    assert to_bs_code("688981.SH") == "sh.688981"
    assert to_bs_code("430047.BJ") is None


def test_build_ths_frame_from_quan_rows():
    raw = pl.DataFrame([
        {"code": "300750", "date": "2026-12-17", "open": 10.0, "high": 11.0,
         "low": 9.0, "close": 10.5, "volume": 100.0, "amount": 1000.0},
        {"code": "sh.688981", "date": "2026-12-18", "open": 20.0, "high": 21.0,
         "low": 19.0, "close": 20.5, "volume": 200.0, "amount": 2000.0},
        {"code": "430047", "date": "2026-12-18", "open": 5.0, "high": 5.0,
         "low": 5.0, "close": 5.0, "volume": 1.0, "amount": 5.0},
    ])
    frame = build_ths_frame(raw.lazy()).collect()
    assert frame.columns == list(THS_DAILY_COLUMNS)
    assert frame["thscode"].to_list() == ["300750.SZ", "688981.SH", "430047.BJ"]
    assert frame["date_ms"].to_list() == [sh_ms("2026-12-17"), sh_ms("2026-12-18"), sh_ms("2026-12-18")]
    assert frame["adjusted"].to_list() == ["none"] * 3
    assert frame["interval"].to_list() == ["1d"] * 3


def test_build_ths_frame_handles_empty_amount():
    raw = pl.DataFrame([{
        "code": "300750", "date": "2026-12-17", "open": "10.0", "high": "10.0",
        "low": "10.0", "close": "10.0", "volume": "", "amount": "",
    }])
    frame = build_ths_frame(raw.lazy()).collect()
    assert frame["volume"].to_list() == [0.0]
    assert frame["turnover"].to_list() == [0.0]


def test_cache_frame_roundtrip():
    ths = pl.DataFrame([
        {"thscode": "300750.SZ", "currency": "CNY", "interval": "1d", "adjusted": "none",
         "date_ms": sh_ms("2026-12-17"), "open_price": 10.0, "high_price": 11.0,
         "low_price": 9.0, "close_price": 10.5, "volume": 100.0, "turnover": 1000.0},
    ])
    cache = build_cache_frame(ths.lazy()).collect()
    assert cache.columns == list(CACHE_COLUMNS)
    assert cache.to_dicts() == [{
        "code": "300750", "date": "2026-12-17", "open": 10.0, "high": 11.0,
        "low": 9.0, "close": 10.5, "volume": 100.0, "amount": 1000.0,
    }]
    # 列映射字典与实现保持一致
    assert THS_COLUMN_MAP["turnover"] == "amount"
