"""回测报告「日线数据源」判源与存量迁移回归测试。

回归背景：旧报告 data_info.daily_source 写的是适配层标签 quan_parquet，
列表把 502 份 ths 报告标成了 quan_parquet /「—」。修复后用
report_source.resolve_daily_source 作唯一真相源，启动时一次性迁移摘要列。
"""
from __future__ import annotations

import json
import sqlite3

from app.report_source import resolve_daily_source
from app.storage import SQLiteStorage


def _report(data_info: dict) -> dict:
    return {
        "id": "bt1", "name": "测试", "status": "COMPLETED",
        "created_at": "2026-12-18T00:00:00", "data_info": data_info,
    }


# ---------------------------------------------------------------------------
# 判源优先级
# ---------------------------------------------------------------------------

def test_true_declared_source_wins_over_fingerprint():
    """v4.0.4 真值优先于存量指纹（防止上游标的数变化后误判新报告）。"""
    report = _report({"daily_source": "ths", "codes_with_daily": 2031})
    assert resolve_daily_source(report) == "ths"


def test_legacy_provider_label_is_resolved_by_fingerprint():
    """quan_parquet 是适配层标签：必须按 codes_with_daily 还原真实源。"""
    assert resolve_daily_source(_report({
        "daily_source": "quan_parquet", "codes_with_daily": 2023,
    })) == "ths"
    assert resolve_daily_source(_report({
        "daily_source": "quan_parquet", "codes_with_daily": 2031,
    })) == "quan"


def test_missing_declared_source_also_uses_fingerprint():
    assert resolve_daily_source(_report({"codes_with_daily": 2023})) == "ths"
    assert resolve_daily_source(_report({"codes_with_daily": 2031})) == "quan"


def test_provider_label_alone_is_never_a_source():
    """没有指纹佐证时 quan_parquet 不能当源返回，否则错误标签继续扩散。"""
    assert resolve_daily_source(_report({"daily_source": "quan_parquet"})) is None
    assert resolve_daily_source(_report({"daily_source": ""})) is None


def test_universe_db_legacy_source_is_preserved():
    assert resolve_daily_source(_report({"daily_source": "universe_db"})) == "universe_db"


def test_unknown_or_broken_report_returns_none():
    assert resolve_daily_source(None) is None
    assert resolve_daily_source({}) is None
    assert resolve_daily_source({"data_info": "bad"}) is None
    assert resolve_daily_source(_report({"codes_with_daily": 9999})) is None


# ---------------------------------------------------------------------------
# 存量迁移
# ---------------------------------------------------------------------------

def _seed_legacy_db(path: sqlite3.Connection, rows: list[tuple[str, dict]]) -> None:
    """造一个「升级前」的库：无摘要列、无迁移标记。"""
    path.execute(
        "CREATE TABLE backtests(id TEXT PRIMARY KEY,name TEXT,status TEXT,"
        "created_at TEXT,payload TEXT)"
    )
    path.execute(
        "CREATE TABLE app_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)"
    )
    for rid, info in rows:
        report = _report(info)
        report["id"] = rid
        path.execute(
            "INSERT INTO backtests(id,name,status,created_at,payload) VALUES(?,?,?,?,?)",
            (rid, f"报告{rid}", "COMPLETED", "2026-12-18T00:00:00",
             json.dumps(report, ensure_ascii=False)),
        )
    path.commit()


def test_startup_migration_fixes_legacy_daily_source(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as con:
        _seed_legacy_db(con, [
            ("ths1", {"daily_source": "quan_parquet", "codes_with_daily": 2023}),
            ("qan1", {"daily_source": "quan_parquet", "codes_with_daily": 2031}),
            ("ths2", {"codes_with_daily": 2023}),
            ("unk1", {"daily_source": "quan_parquet"}),
        ])

    storage = SQLiteStorage(db)  # 补列 + 一次性迁移
    listed = {item["id"]: item["daily_source"] for item in storage.query_backtests()["items"]}
    assert listed["ths1"] == "ths"
    assert listed["qan1"] == "quan"
    assert listed["ths2"] == "ths"
    assert listed["unk1"] is None, "判不出仍显示 —，不能写回 quan_parquet"

    with storage._connect() as con:
        assert con.execute(
            "SELECT 1 FROM app_settings WHERE key='backtests_daily_source_v2_migrated'"
        ).fetchone() is not None


def test_migration_is_idempotent_and_keeps_manual_correction(tmp_path):
    """迁移标记落库后，人工修正过的值不会被下次启动覆盖。"""
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as con:
        _seed_legacy_db(con, [("ths1", {"daily_source": "quan_parquet", "codes_with_daily": 2023})])

    storage = SQLiteStorage(db)
    with storage._connect() as con:
        con.execute("UPDATE backtests SET daily_source='quan' WHERE id='ths1'")
    SQLiteStorage(db)  # 第二次构造，不应再扫描

    with storage._connect() as con:
        row = con.execute("SELECT daily_source FROM backtests WHERE id='ths1'").fetchone()
    assert row["daily_source"] == "quan"


def test_new_report_save_uses_resolved_source(tmp_path):
    """新报告落库时同样走统一判源，不再写适配层标签。"""
    storage = SQLiteStorage(tmp_path / "new.db")
    report = _report({"daily_source": "quan_parquet", "codes_with_daily": 2023})
    storage.save_backtest(report)
    listed = storage.query_backtests()["items"][0]
    assert listed["daily_source"] == "ths"
