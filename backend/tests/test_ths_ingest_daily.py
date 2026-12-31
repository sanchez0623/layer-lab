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


def test_fuyao_items_to_rows_builds_ths_frame():
    """fuyao 历史 K 线项（adjust=none）→ 复用 build_ths_frame 的列映射 → THS dump schema。"""
    items = [
        {"date_ms": sh_ms("2026-12-29"), "open_price": 69.0, "high_price": 74.17,
         "low_price": 68.81, "close_price": 72.1, "volume": 10546223, "turnover": 760657291.81},
    ]
    rows = mod._fuyao_items_to_rows("688220.SH", items)
    assert rows[0]["code"] == "688220.SH"
    assert rows[0]["close"] == "72.1"
    frame = mod.build_ths_chunk(rows)
    assert frame["thscode"].to_list() == ["688220.SH"]
    assert frame["currency"].to_list() == ["CNY"]
    assert frame["interval"].to_list() == ["1d"]
    assert frame["adjusted"].to_list() == ["none"]
    assert frame["close_price"].to_list() == [72.1]
    assert frame["date_ms"].to_list() == [sh_ms("2026-12-29")]


def test_filter_gap_items_keeps_only_increment():
    """批量窗口会取到缺口起点之前的已入库日期，_filter_gap_items 只留增量。"""
    gap = mod.Gap("688220.SH", "sh.688220", "2026-12-29", "2026-12-30", "2026-12-28")
    items = [
        {"date_ms": sh_ms("2026-12-28"), "close_price": 68.6},   # 已入库，应剔除
        {"date_ms": sh_ms("2026-12-29"), "close_price": 72.1},   # 增量
        {"date_ms": sh_ms("2026-12-30"), "close_price": 72.41},  # 增量
    ]
    kept = mod._filter_gap_items(gap, items)
    assert [it["date_ms"] for it in kept] == [sh_ms("2026-12-29"), sh_ms("2026-12-30")]


def test_fuyao_window_inclusive_end():
    """fuyao 闭区间 [start,end]：end 取缺口终点当天零点（含当日 bar），不加 1 天。

    回归：end=sh_ms(gap.end)+86400000 跨到次日零点，fuyao 返回 code=5003
    Data source unavailable（2026-12-31 线上验证）。
    """
    gaps = [
        mod.Gap("688220.SH", "sh.688220", "2026-12-29", "2026-12-31", "2026-12-28"),
        mod.Gap("000001.SZ", "sz.000001", "2026-12-30", "2026-12-31", "2026-12-29"),
    ]
    start_ms, end_ms = mod._fuyao_window(gaps)
    assert start_ms == sh_ms("2026-12-29")
    assert end_ms == sh_ms("2026-12-31")  # 必须等于缺口终点零点，不得 +86400000


def test_query_timeout_raises_on_slow_op():
    """超时看门狗：超过阈值抛 TimeoutError（仅 Unix 主线程生效，Windows 退化为无超时）。"""
    import signal as _signal

    if not hasattr(_signal, "SIGALRM"):
        pytest.skip("SIGALRM 仅 Unix；Windows 下 query_timeout 退化为无超时")
    with pytest.raises(TimeoutError):
        with mod.query_timeout(1):
            mod.time.sleep(5)
