"""5m baostock 补齐纯函数单测（不依赖网络）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
