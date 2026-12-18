"""一次性修复回测报告列表的「数据源」列（存量报告被误标 quan_parquet / 空）。

背景：v4.0.4 之前 data_info.daily_source 写的是适配层标识 quan_parquet，
列表直接拿它当数据源，导致 ths 报告也被标成 quan_parquet 或显示「—」。
本脚本按报告自身 codes_with_daily 指纹纠正，幂等，先备份再写。

用法：
    backend/.venv/Scripts/python.exe backend/scripts/migrate_backtest_daily_source.py
    backend/.venv/Scripts/python.exe backend/scripts/migrate_backtest_daily_source.py --db /data/app.db
    ... --dry-run          # 只看会改多少，不写
    ... --force            # 忽略已完成标记，强制重扫
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.storage import SQLiteStorage, _decompress_report_payload  # noqa: E402
from app.report_source import resolve_daily_source  # noqa: E402

DEFAULT_DB = BACKEND / "data" / "app.db"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB), help="app.db 路径")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--force", action="store_true", help="忽略迁移标记强制重扫")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        raise SystemExit(f"数据库不存在: {db}")

    raw = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = raw.execute(
        "SELECT id,payload,daily_source FROM backtests"
        " WHERE daily_source IS NULL OR daily_source IN ('','quan_parquet')"
        " ORDER BY created_at"
    ).fetchall()
    raw.close()

    import json
    import zlib

    plan: list[tuple[str, str]] = []
    unresolved = 0
    for rid, payload, old in rows:
        try:
            report = json.loads(_decompress_report_payload(payload))
        except (ValueError, TypeError, zlib.error):
            continue
        source = resolve_daily_source(report)
        if source:
            plan.append((rid, source))
        else:
            unresolved += 1

    dist = Counter(src for _, src in plan)
    print(f"数据库: {db}")
    print(f"待修正 {len(plan)} 份（ths {dist.get('ths', 0)} / quan {dist.get('quan', 0)} "
          f"/ universe_db {dist.get('universe_db', 0)}），无法判定 {unresolved} 份")
    for rid, src in plan[:8]:
        print(f"  {rid[:8]}  -> {src}")
    if len(plan) > 8:
        print(f"  ... 其余 {len(plan)-8} 份")

    if args.dry_run:
        print("\n--dry-run：未写库")
        return

    if args.force or plan:
        backup = db.with_name(
            db.name + ".bak-before-source-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        )
        src = sqlite3.connect(db)
        dst = sqlite3.connect(backup)
        src.backup(dst)  # 落盘备份，失败即中止
        dst.close()
        src.close()
        print(f"\n已备份: {backup}")

    if args.force:
        con = sqlite3.connect(db)
        con.execute("DELETE FROM app_settings WHERE key='backtests_daily_source_v2_migrated'")
        con.commit()
        con.close()

    storage = SQLiteStorage(db)  # 构造时自动跑幂等迁移
    print(f"完成。当前 daily_source 分布：")
    con = sqlite3.connect(db)
    for value, n in con.execute("SELECT daily_source,count(*) FROM backtests GROUP BY daily_source"):
        print(f"  {str(value):14s} {n}")


if __name__ == "__main__":
    main()
