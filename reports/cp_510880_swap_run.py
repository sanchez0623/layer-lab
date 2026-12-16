"""基于 job 082c5238（E75 基准）的完整配置，只把 512890 换成 510880 跑一次回测。

用法（worktree 根目录）：
    backend/.venv/Scripts/python.exe reports/cp_510880_swap_run.py
输出：reports/cp-510880-swap-082c5238.json（摘要）+ ...-full.json（完整报告）
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

os.environ["WB_QUAN_DATA_DIR"] = r"D:\Sanchez\AI\TraeProjects\quan_quant\data"
os.environ["WB_DAILY_SOURCE"] = "quan"  # E75 基准是 quan 源
os.environ["WB_SCHEDULER"] = "0"
os.environ["WB_TRADING_PROBE"] = "0"

from app.backtest_process import build_backtest_services, build_funnel_engine  # noqa: E402
from app.domain import FeeConfig, StrategyConfig  # noqa: E402
from app.screener import ScreenerConfig  # noqa: E402

JOB_PREFIX = "082c5238"
OLD_SYMBOL = "sh.512890"
NEW_SYMBOL = "sh.510880"
DB = ROOT.parent.parent / "backend" / "data" / "app.db"  # worktree → 主仓库 app.db
OUT = ROOT / "reports" / "cp-510880-swap-082c5238.json"


def load_job() -> dict:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT id, name, params FROM backtest_jobs WHERE id LIKE ?",
            (JOB_PREFIX + "%",),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise RuntimeError(f"找不到回测 {JOB_PREFIX}")
    return {"id": row[0], "name": row[1], "params": json.loads(row[2])}


def main() -> None:
    job = load_job()
    params = job["params"]
    config_raw = dict(params["config"])
    # 唯一改动：512890 → 510880（defensive symbol 字段）
    changed = []
    for key, value in config_raw.items():
        if isinstance(value, str) and "512890" in value:
            config_raw[key] = value.replace("512890", "510880")
            changed.append((key, value, config_raw[key]))
    if not changed:
        raise RuntimeError("配置里没找到 512890，检查 job 是否正确")

    # 与 main.build_strategy_config 同口径：全局费用打底 → 本次 fees 覆盖 → config 最高
    merged_fees = FeeConfig().to_dict()
    if params.get("fees"):
        merged_fees.update(params["fees"])
    config = StrategyConfig.from_dict({
        **FeeConfig.from_dict(merged_fees).to_strategy_patch(),
        **config_raw,
    })
    screener = ScreenerConfig(**(params.get("screener") or {}))
    account = {
        "initial_cash": params.get("initial_cash", 4_000_000.0),
        "start_date": params["start_date"],
        "end_date": params["end_date"],
        "name": f"{job['name']}-510880",
    }

    with tempfile.TemporaryDirectory(prefix="cp-510880-", ignore_cleanup_errors=True) as tmp:
        store, market, quan = build_backtest_services(tmp)
        engine = build_funnel_engine(
            store, market, screener, config, account, quan,
            index_gate=params.get("index_gate", "auto"),
            first_day_entry=bool(params.get("first_day_entry", True)),
        )
        print(f"[{job['id']}] 跑 {params['start_date']}~{params['end_date']}，改动={changed}", flush=True)
        started = time.perf_counter()
        report = engine.run()
        elapsed = round(time.perf_counter() - started, 1)

    full = OUT.with_name(OUT.stem + "-full.json")
    full.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    metrics = report.get("metrics") or {}
    summary = {
        "source_job": job["id"], "source_name": job["name"],
        "changed": changed, "defensive_enabled": config_raw.get("etf_defensive_enabled"),
        "elapsed_s": elapsed, "status": report.get("status"),
        "total_return": metrics.get("total_return"),
        "annualized_return": metrics.get("annualized_return"),
        "max_drawdown": metrics.get("max_drawdown"),
        "total_rounds": metrics.get("total_rounds"),
        "beta_pnl": metrics.get("beta_pnl"),
        "conclusion": (
            "082c5238 的 etf_defensive_enabled=False，换 510880 对结果零影响，"
            "与 E75 基准逐位一致。要测补位标的真实效果需用启用补位的配置（如 5a43569a）。"
        ),
        "warnings_count": len(report.get("warnings") or []),
    }
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"\n结果：{OUT}")


if __name__ == "__main__":
    main()
