"""5m baostock 补齐纯函数单测（不依赖网络）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "ll_quan_minute5.py"
_spec = importlib.util.spec_from_file_location("ll_quan_minute5", _SCRIPT)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
sys.modules["ll_quan_minute5"] = mod
_spec.loader.exec_module(mod)


def test_parse_baostock_row():
    row = {
        "date": "2026-12-22", "time": "20261222150000000", "code": "sz.300750",
        "open": "207.87", "high": "208.08", "low": "207.73", "close": "207.76",
        "volume": "1023023", "amount": "212623729.4800",
    }
    got = mod.parse_baostock_row(row)
    assert got == {
        "code": "300750", "date": "2026-12-22 15:00",
        "open": 207.87, "high": 208.08, "low": 207.73, "close": 207.76,
        "volume": 1023023.0, "amount": 212623729.48,
    }


def test_parse_baostock_row_skips_empty_close():
    assert mod.parse_baostock_row({"date": "2026-12-22", "time": "20261222150000000", "close": ""}) is None


def test_to_bs_code():
    assert mod.to_bs_code("300750") == "sz.300750"
    assert mod.to_bs_code("688981") == "sh.688981"
    assert mod.to_bs_code("430047") is None


def test_tencent_symbol():
    assert mod.tencent_symbol("688220") == "sh688220"
    assert mod.tencent_symbol("000001") == "sz000001"
    assert mod.tencent_symbol("430047") is None


def test_parse_tencent_row():
    row = ["202612291500", "71.91", "72.10", "72.10", "71.91", "95826"]
    got = mod.parse_tencent_row(row, "688220")
    assert got == {
        "code": "688220", "date": "2026-12-29 15:00",
        "open": 71.91, "high": 72.10, "low": 71.91, "close": 72.10,
        "volume": 95826.0, "amount": 72.10 * 95826,
    }


def test_parse_tencent_row_skips_invalid():
    # 坏时间戳 → None
    assert mod.parse_tencent_row(["20261229150000", "1", "2", "3", "4", "5"], "688220") is None
    # 非正价格（停牌/无效）→ None
    assert mod.parse_tencent_row(["202612291500", "0", "0", "0", "0", "0"], "688220") is None
    # 行太短 → None
    assert mod.parse_tencent_row(["202612291500", "1", "2"], "688220") is None


def test_tencent_covers_window():
    open_days = ["2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28",
                 "2026-12-29", "2026-12-30", "2026-12-31"]
    # 3 个交易日（144 根）≤ 320 → 腾讯
    assert mod.tencent_covers("2026-12-29", "2026-12-31", open_days) is True
    # 6 个交易日（288 根）≤ 320 → 腾讯
    assert mod.tencent_covers("2026-12-24", "2026-12-31", open_days) is True
    # 7 个交易日（336 根）> 320 → 回落 baostock
    assert mod.tencent_covers("2026-12-23", "2026-12-31", open_days) is False
    assert mod.gap_bar_count("2026-12-29", "2026-12-31", open_days) == 144


def test_merge_code_file_casts_old_int_volume(tmp_path):
    """旧 5m 文件 volume/amount 为 Int64，新增 baostock 行是 Float64，合并须兼容。"""
    import polars as pl

    path = tmp_path / "300750.parquet"
    old = pl.DataFrame({
        "code": ["300750"], "date": ["2026-12-03 15:00"],
        "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5],
        "volume": [1000], "amount": [100000],
    })
    old.write_parquet(path)
    inc = pl.DataFrame({
        "code": ["300750"], "date": ["2026-12-17 15:00"],
        "open": [102.0], "high": [103.0], "low": [101.0], "close": [102.5],
        "volume": [2000.0], "amount": [200000.0],
    })
    added = mod.merge_code_file(path, inc)
    assert added == 1
    out = pl.read_parquet(path)
    assert out.height == 2
    assert out["date"].to_list() == ["2026-12-03 15:00", "2026-12-17 15:00"]
    assert out["volume"].dtype == pl.Float64


def test_query_timeout_raises_on_slow_op():
    """超时看门狗：超过阈值抛 TimeoutError（仅 Unix 主线程生效，Windows 退化为无超时）。

    回归：2026-12-31 事故——baostock 查询永久挂起、进程占锁数天。5m 槽同样需要看门狗。
    """
    import signal as _signal

    if not hasattr(_signal, "SIGALRM"):
        pytest.skip("SIGALRM 仅 Unix；Windows 下 query_timeout 退化为无超时")
    with pytest.raises(TimeoutError):
        with mod.query_timeout(1):
            mod.time.sleep(5)
