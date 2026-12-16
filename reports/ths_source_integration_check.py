"""v4.0 日线/因子源切换：真实数据只读对拍（本地跑，不联网、不写 quan 库）。

验证三件事：
1. 默认 quan 模式下，新代码与 HEAD 旧代码逐 Bar 一致（切回零行为变化）；
2. WB_DAILY_SOURCE=ths 模式下，dump schema 映射正确、OHLC/amount 可用；
3. 300750 等脏数据票在 ths 模式下因子单调、quan 污染不再出现；DailyPanel 同步生效。

用法（worktree 根目录）：
    backend/.venv/Scripts/python.exe reports/ths_source_integration_check.py
（worktree 无 venv 时用主仓库 venv 的绝对路径）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

DATA = Path(r"D:\Sanchez\AI\TraeProjects\quan_quant\data")
OUT = ROOT / "reports" / "ths_source_integration_20261216.json"
CODES = ["sz.300750", "sz.300001", "sh.688981", "sh.600519", "sz.000001"]

os.environ["WB_QUAN_DATA_DIR"] = str(DATA)
os.environ.pop("WB_DAILY_SOURCE", None)
os.environ.pop("WB_THS_DAILY_PATH", None)
os.environ["WB_SCHEDULER"] = "0"

from app.quan_data import QuanStore  # noqa: E402

LEGACY = BACKEND / "app" / "quan_data_legacy_tmp.py"


def _signature(bars: list) -> list[list]:
    return [
        [b.date, b.open, b.high, b.low, b.close, b.volume, b.amount, b.prev_close]
        for b in bars
    ]


def _sig_map(result: dict) -> dict:
    return {code: _signature(bars) for code, bars in result.items()}


def factor_series(store: QuanStore, code: str) -> list[tuple[str, float]]:
    frame = store._adj_frame([code.split(".", 1)[1]])
    return sorted(
        (str(row["date"]), float(row["adj_factor"]))
        for row in frame.iter_rows(named=True)
    )


def _load_legacy_store():
    """把 HEAD 版 quan_data.py 导出成同包临时模块，用于逐 Bar 对照。"""
    blob = subprocess.run(
        ["git", "show", "HEAD:backend/app/quan_data.py"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    LEGACY.write_bytes(blob)
    sys.modules.pop("app.quan_data_legacy_tmp", None)
    from app import quan_data_legacy_tmp
    return quan_data_legacy_tmp.QuanStore(DATA)


def main() -> None:
    report: dict = {"data_dir": str(DATA), "codes": CODES}
    legacy = None
    try:
        legacy = _load_legacy_store()
        new_quan = QuanStore(DATA)
        report["switch_default"] = {
            "daily_path": str(new_quan.daily_path),
            "schema": new_quan._daily_schema,
            "same_path_as_legacy": new_quan.daily_path == legacy.daily_path,
        }
        scenarios = [
            ("tail260", dict(max_rows=260)),
            ("full", dict(max_rows=None)),
            ("window", dict(max_rows=None, start="2020-01-01", end="2020-12-31")),
            ("asof", dict(max_rows=260, end="2021-06-30")),
        ]
        parity = {}
        for label, kwargs in scenarios:
            a = _sig_map(new_quan.load_bars(CODES, **kwargs))
            b = _sig_map(legacy.load_bars(CODES, **kwargs))
            parity[label] = {
                "identical": a == b,
                "bars": {k: len(v) for k, v in a.items()},
                "first_close": {k: (v[0][4] if v else None) for k, v in a.items()},
            }
        # DailyPanel 也要逐 Bar 一致（回测选股走这条路径）
        panel = new_quan.load_daily_panel(CODES, end="2021-06-30")
        legacy_panel = legacy.load_daily_panel(CODES, end="2021-06-30")
        parity["daily_panel"] = {
            "identical": _sig_map(panel.history(CODES, "2021-06-30"))
            == _sig_map(legacy_panel.history(CODES, "2021-06-30")),
        }
        report["quan_parity_vs_head"] = parity

        # 摘要（刚修的 _daily_summary 在 quan 模式也应一致）
        report["quan_summary_parity"] = {
            code: new_quan.daily_summary(code) == legacy.daily_summary(code)
            for code in CODES
        }

        # 因子污染对照（quan）
        report["quan_300750"] = {
            "factor_anomaly_codes_has_300750": "300750" in new_quan.factor_anomaly_codes(),
            "factor_points": len(factor_series(new_quan, "sz.300750")),
        }
    finally:
        if LEGACY.exists():
            LEGACY.unlink()

    # ths 模式：新进程内切换环境变量后再建 store
    os.environ["WB_DAILY_SOURCE"] = "ths"
    ths = QuanStore(DATA)
    report["switch_ths"] = {
        "daily_path": str(ths.daily_path),
        "schema": ths._daily_schema,
        "event_path": str(ths.event_path),
        "event_exists": ths.event_path.exists(),
        "factor_anomaly_codes": sorted(ths.factor_anomaly_codes()),
        "adjustment_for_300750": ths.adjustment_for("300750"),
    }
    END = "2026-11-30"  # 用户口径：验证与回测都只到 2026-11-30
    ths_bars = _sig_map(ths.load_bars(CODES, max_rows=None, end=END))
    report["ths_bars"] = {
        code: {
            "count": len(bars),
            "first": bars[0] if bars else None,
            "last": bars[-1] if bars else None,
        }
        for code, bars in ths_bars.items()
    }
    report["ths_summary"] = {
        code: ths.daily_summary_in_range(code, end=END) for code in CODES
    }
    ths_panel = ths.load_daily_panel(CODES, end="2021-06-30")
    ths_panel_bars = _sig_map(ths_panel.history(CODES, "2021-06-30"))
    report["ths_panel"] = {
        code: {"count": len(bars), "last_close": bars[-1][4] if bars else None}
        for code, bars in ths_panel_bars.items()
    }
    # ths 前复权：区间末 bar 应等于不复权收盘（基准因子归一）
    raw_last = {}
    import polars as pl
    def to_thscode(code: str) -> str:
        exchange, number = code.split(".")
        return f"{number}.{exchange.upper()}"

    raw_ms: dict[str, int] = {}
    frame = (
        pl.scan_parquet(DATA / "ths_daily_k_full.parquet")
        .filter(pl.col("thscode").is_in([to_thscode(c) for c in CODES]))
        .filter(pl.col("date_ms") <= int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp() * 1000))
        .select(["thscode", "date_ms", "close_price"])
        .collect()
    )
    for row in frame.iter_rows(named=True):
        ms = int(row["date_ms"])
        if ms >= raw_ms.get(row["thscode"], -1):
            raw_ms[row["thscode"]] = ms
            raw_last[row["thscode"]] = float(row["close_price"])
    report["ths_raw_last_close"] = raw_last

    series = factor_series(ths, "sz.300750")  # 事件流末事件 2026-08-10，天然早于 END
    report["ths_300750"] = {
        "factor_points": len(series),
        "monotonic": all(b[1] >= a[1] - 1e-9 for a, b in zip(series, series[1:])),
        "first": series[0] if series else None,
        "last": series[-1] if series else None,
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "quan_parity": {k: v["identical"] for k, v in parity.items()},
        "quan_summary_parity": report["quan_summary_parity"],
        "ths_schema": ths._daily_schema,
        "ths_300750": report["ths_300750"],
        "out": str(OUT),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
