"""THS 日线非全量物化补数纯函数单测（不依赖 baostock/网络）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import polars as pl
import pytest

from app.ths_schema import THS_DAILY_COLUMNS, sh_ms

# deploy/ths_ingest_daily.py 是宿主机 standalone 脚本，按路径加载
_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "ths_ingest_daily.py"
_spec = importlib.util.spec_from_file_location("ths_ingest_daily", _SCRIPT)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
sys.modules["ths_ingest_daily"] = mod  # dataclass 需要模块已注册到 sys.modules
_spec.loader.exec_module(mod)


def _dump(path: Path, rows: list[dict], end: str = "2026-12-16") -> Path:
    data = []
    for row in rows:
        data.append({
            "thscode": row["thscode"], "currency": "CNY", "interval": "1d", "adjusted": "none",
            "date_ms": sh_ms(row.get("date", end)), "open_price": 10.0, "high_price": 11.0,
            "low_price": 9.0, "close_price": 10.5, "volume": 100.0, "turnover": 1000.0,
        })
    pl.DataFrame(data, schema={c: pl.String if c in ("thscode", "currency", "interval", "adjusted")
                               else pl.Int64 if c == "date_ms" else pl.Float64 for c in THS_DAILY_COLUMNS}).write_parquet(path)
    return path


def test_plan_gaps_deterministic_and_skips_bj():
    last = {"300750.SZ": "2026-12-16", "600519.SH": "2026-12-14",
            "430047.BJ": "2026-12-01", "688981.SH": "2026-12-22"}
    gaps = mod.plan_gaps(last, "2026-12-22", ["2026-12-14", "2026-12-15", "2026-12-16",
                                              "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"])
    assert [g.thscode for g in gaps] == ["600519.SH", "300750.SZ"]
    assert gaps[0].start == "2026-12-15"
    assert gaps[1].start == "2026-12-17"
    assert all(g.end == "2026-12-22" for g in gaps)


def test_build_ths_chunk_dedup_and_shanghai_midnight():
    rows = [
        {"code": "300750", "date": "2026-12-17", "open": "10", "high": "11",
         "low": "9", "close": "10.5", "volume": "100", "amount": "1000"},
        {"code": "sz.300750", "date": "2026-12-17", "open": "10", "high": "11",
         "low": "9", "close": "99.9", "volume": "100", "amount": "1000"},
    ]
    frame = mod.build_ths_chunk(rows)
    assert frame.height == 1
    assert frame["close_price"].to_list() == [99.9]
    assert frame["date_ms"].to_list() == [sh_ms("2026-12-17")]


def test_merge_streaming_and_completeness(tmp_path: Path):
    base = _dump(tmp_path / "base.parquet", [
        {"thscode": "300750.SZ", "date": "2026-12-16"},
        {"thscode": "600519.SH", "date": "2026-12-16"},
    ])
    part = tmp_path / "chunk_00000.parquet"
    _dump(part, [
        {"thscode": "300750.SZ", "date": "2026-12-17"},
        {"thscode": "600519.SH", "date": "2026-12-17"},
    ], end="2026-12-17")
    tmp = tmp_path / "candidate.parquet"
    mod.merge_into_dump(base, [part], tmp)
    before = {"rows": 2, "codes": 2, "max_date": "2026-12-16"}
    errors, after = mod.check_candidate(tmp, before=before, added_rows=2,
                                        target_end="2026-12-17", cache=tmp_path / "no_cache.parquet",
                                        require_cache=False)
    assert errors == []
    assert after["rows"] == 4
    assert after["max_date"] == "2026-12-17"
    assert after["non_bj_share_at_target"] == 1.0


def test_check_candidate_rejects_row_loss(tmp_path: Path):
    base = _dump(tmp_path / "base.parquet", [{"thscode": "300750.SZ", "date": "2026-12-16"}])
    errors, _ = mod.check_candidate(base, before={"rows": 2, "codes": 2, "max_date": "2026-12-16"},
                                    added_rows=1, target_end="2026-12-17",
                                    cache=tmp_path / "no_cache.parquet", require_cache=False)
    assert any("行数不守恒" in e for e in errors)


def test_cursor_and_state_atomic(tmp_path: Path):
    cursor = tmp_path / "cursor.json"
    mod.write_cursor(cursor, 150, target_end="2026-12-22")
    assert mod.read_cursor(cursor) == 150
    assert json.loads(cursor.read_text(encoding="utf-8"))["target_end"] == "2026-12-22"
