"""E75 基准两源回测对比（区间固定 2020-01-01 ~ 2026-11-30，本地只读）。

分别用 WB_DAILY_SOURCE=quan / ths 跑同一份 E75 配置（见 reports/e63-e95-run.json），
输出关键指标对比到 reports/ths_backtest_compare_20261216.json。
不写 quan 数据目录、不起服务、不联网。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

DATA = Path(r"D:\Sanchez\AI\TraeProjects\quan_quant\data")
OUT = ROOT / "reports" / "ths_backtest_compare_20261216.json"
START, END = "2020-01-01", "2026-11-30"

os.environ["WB_QUAN_DATA_DIR"] = str(DATA)
os.environ["WB_SCHEDULER"] = "0"
os.environ["WB_TRADING_PROBE"] = "0"

from app.backtest_process import (  # noqa: E402
    build_backtest_services, build_funnel_engine,
)
from app.domain import FeeConfig, StrategyConfig  # noqa: E402
from app.screener import ScreenerConfig  # noqa: E402

CONFIG_PATCH = {
    "withdraw_mode": "none",
    "price_take_profit": 0.1,
    "account_take_profit": 0.1,
    "deep_loss_threshold": -0.08,
    "right_drawdown_max_adds": 2,
}

# E75 不是默认配置，而是在基线作业 76d48313 上打补丁（见 reports/e63-e95-run.json）。
# 基线 enable_t=false、ETF 仓位 50%、双创池 + 特定费率；用默认配置对比会得出假结论。
BASE_JOB = "76d48313"
# app.db 是运行时数据、只在主仓库工作区（worktree 里没有），只读打开。
DB = ROOT.parent.parent / "backend" / "data" / "app.db"


def load_e75_spec() -> dict:
    import sqlite3

    connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT params FROM backtest_jobs WHERE id LIKE ?", (BASE_JOB + "%",)
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise RuntimeError(f"找不到基线作业 {BASE_JOB}: {DB}")
    return json.loads(row[0])


def run_one(source: str, base: dict) -> dict:
    os.environ["WB_DAILY_SOURCE"] = source
    # 沙箱的 safe-delete 会拦截缓存目录删除；ignore_cleanup_errors 保证报告先落盘。
    with tempfile.TemporaryDirectory(
        prefix=f"ths-bt-{source}-", ignore_cleanup_errors=True,
    ) as tmp:
        store, market, quan = build_backtest_services(tmp)
        assert store is quan and quan is not None, "quan 源未启用"
        # 与 main.build_strategy_config 同口径（避免 import main 连带起服务）。
        merged_fees = FeeConfig().to_dict()
        if base.get("fees"):
            merged_fees.update(base["fees"])
        config = StrategyConfig.from_dict({
            **FeeConfig.from_dict(merged_fees).to_strategy_patch(),
            **{**base["config"], **CONFIG_PATCH},
        })
        screener = ScreenerConfig(**{**base["screener"], "chg20_max": -0.25})
        account = {
            "initial_cash": base.get("initial_cash", 4_000_000.0),
            "start_date": START,
            "end_date": END,
            "name": f"E75-{source}",
        }
        engine = build_funnel_engine(store, market, screener, config, account, quan)
        print(f"[{source}] 开始回测 {START} ~ {END}", flush=True)
        started = time.perf_counter()
        report = engine.run()
        elapsed = round(time.perf_counter() - started, 1)
    print(f"[{source}] 完成 elapsed={elapsed}s keys={list(report)[:20]}", flush=True)
    return {"source": source, "elapsed_s": elapsed, "report": report}


def summarize(raw: dict) -> dict:
    report = raw["report"]
    metrics = report.get("metrics") or {}
    out = {"source": raw["source"], "elapsed_s": raw["elapsed_s"]}
    for key in (
        "total_return", "annualized_return", "max_drawdown", "sharpe_ratio",
        "total_rounds", "closed_rounds", "total_trades", "total_fees",
        "exposure", "t_net_profit", "beta_pnl",
    ):
        if key in metrics:
            out[key] = metrics[key]
    for key in (
        "status", "error", "total_return", "annualized_return", "annual_return",
        "max_drawdown", "win_rate", "start_date", "end_date",
    ):
        if key in report:
            out[key] = report[key]
    for key in ("trades", "equity_curve", "daily_equity", "years"):
        value = report.get(key)
        out[key + "_count" if isinstance(value, list) else key] = (
            len(value) if isinstance(value, list) else value
        )
    if isinstance(report.get("data_info"), dict):
        out["data_info"] = {
            k: report["data_info"][k]
            for k in ("provider", "daily", "start", "end", "codes", "warnings")
            if k in report["data_info"]
        }
    return out


def main() -> None:
    import sys

    # 允许只跑一个源（ths 慢，单独补跑时用；另一源读已落盘的 full json）。
    only = None
    if "--source" in sys.argv:
        only = sys.argv[sys.argv.index("--source") + 1]
    base = load_e75_spec()
    result = {
        "start": START, "end": END, "config_patch": CONFIG_PATCH,
        "base_job": BASE_JOB, "base_name": base.get("name"), "runs": {},
    }
    for source in ("quan", "ths"):
        detail = OUT.with_name(OUT.stem + f"-{source}-full.json")
        if only is None or source == only:
            raw = run_one(source, base)
            # 完整报告单独落盘，便于归因；主对比 JSON 只留摘要。
            detail.write_text(
                json.dumps(raw["report"], ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            result[source] = summarize(raw)
        elif detail.exists():
            report = json.loads(detail.read_text(encoding="utf-8"))
            result[source] = summarize({"source": source, "elapsed_s": None, "report": report})
        if source in result:
            print(json.dumps(result[source], ensure_ascii=False, indent=2), flush=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n对比结果：{OUT}")


if __name__ == "__main__":
    main()
