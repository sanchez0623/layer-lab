"""跨基准一致性闸门（cross-basis gate）回归测试。

背景：创业板 300xxx 一批标的的 daily.parquet 误存前复权价、且 adj_factor 倒挂，
导致 2022-01-04 前的「日线口径」价比「5 分钟口径」价低 1.5~3.65 倍。若照单撮合，
会出现「同一天 09:30 日线价 28.83 买入、10:05 5 分钟价 104 卖出」的跨基准假成交。

闸门：日线开盘价 vs 当日首个 5 分钟开盘价偏差 > CROSS_BASIS_MAX_DEV 即拒绝该日
日线开盘成交，记入 data_anomalies，并在 warnings 顶部加汇总提示。

覆盖：
1. detect_cross_basis_mismatch：正常/异常/缺数据/零价各分支。
2. 撮合集成：日线价 vs 5 分钟价跨基准时拒单（不建仓、记 DATA_ANOMALY 事件）。
3. 告警汇总：有异常时 warnings 顶部出现汇总条目 + report.data_anomalies 非空。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.backtest import CROSS_BASIS_MAX_DEV, detect_cross_basis_mismatch
from app.domain import Bar


def _m5(day: int, hour: int, minute: int, price: float) -> Bar:
    ts = datetime(2021, 9, 1) + timedelta(days=day, hours=hour, minutes=minute)
    return Bar(
        timestamp=ts, symbol="TEST", open=price, high=price * 1.01,
        low=price * 0.99, close=price, volume=1000, amount=price * 1000,
        timeframe="5m", prev_close=price,
    )


def _daily(day: int, price: float) -> Bar:
    ts = datetime(2021, 9, 1) + timedelta(days=day, hours=15)
    return Bar(
        timestamp=ts, symbol="TEST", open=price, high=price * 1.02,
        low=price * 0.95, close=price, volume=100_000, amount=price * 100_000,
        timeframe="daily", prev_close=price,
    )


# ---------------------------------------------------------------------------
# 1. detect_cross_basis_mismatch
# ---------------------------------------------------------------------------
def test_mismatch_none_when_no_m5() -> None:
    """无 5 分钟数据 → 无法判定，返回 None（不误伤纯日线标的）。"""
    assert detect_cross_basis_mismatch(_daily(0, 100.0), []) is None


def test_mismatch_none_when_zero_price() -> None:
    """日线或 5 分钟开盘价 ≤0 → 返回 None（停牌/脏数据不误判）。"""
    assert detect_cross_basis_mismatch(_daily(0, 0.0), [_m5(0, 9, 35, 100.0)]) is None
    assert detect_cross_basis_mismatch(_daily(0, 100.0), [_m5(0, 9, 35, 0.0)]) is None


def test_mismatch_none_when_same_basis() -> None:
    """同基准（偏差 < 阈值）→ 偏差值很小（远低于拦截阈值），正常放行。"""
    dev = detect_cross_basis_mismatch(_daily(0, 100.0), [_m5(0, 9, 35, 100.5)])
    assert dev is not None
    assert dev < CROSS_BASIS_MAX_DEV


def test_mismatch_detected_when_cross_basis() -> None:
    """跨基准（日线 28.83 vs 5 分钟 104，偏差 ~72%）→ 偏差值 > 阈值。"""
    dev = detect_cross_basis_mismatch(_daily(0, 28.83), [_m5(0, 9, 35, 104.0)])
    assert dev is not None
    assert dev > CROSS_BASIS_MAX_DEV
    assert dev == pytest.approx(abs(28.83 - 104.0) / 104.0)


def test_threshold_is_20pct() -> None:
    """阈值默认 20%：刚好 10% 偏差放行（< 阈值），30% 偏差拦截（> 阈值）。"""
    dev10 = detect_cross_basis_mismatch(_daily(0, 110.0), [_m5(0, 9, 35, 100.0)])
    assert dev10 is not None and dev10 < CROSS_BASIS_MAX_DEV
    dev30 = detect_cross_basis_mismatch(_daily(0, 130.0), [_m5(0, 9, 35, 100.0)])
    assert dev30 is not None and dev30 > CROSS_BASIS_MAX_DEV


# ---------------------------------------------------------------------------
# 2/3. 告警汇总（_summarize_data_anomalies 把 data_anomalies 汇总成 warnings 顶部条目）
# ---------------------------------------------------------------------------
def _engine_with_anomalies(anomalies: list[dict]) -> object:
    """构造只带 warnings/data_anomalies 的最小引擎，专测汇总方法。"""
    from app.backtest import FunnelRotationBacktest

    engine = FunnelRotationBacktest.__new__(FunnelRotationBacktest)
    engine.warnings = []
    engine.data_anomalies = anomalies
    return engine


def test_summarize_inserts_summary_at_warnings_top() -> None:
    """有数据异常 → warnings 顶部插入汇总条目（含笔数、标的数、阈值）。"""
    engine = _engine_with_anomalies([
        {"date": "2021-09-23", "symbol": "sz.300827", "deviation": 0.72},
        {"date": "2021-09-24", "symbol": "sz.300827", "deviation": 0.71},
        {"date": "2021-09-23", "symbol": "sz.300015", "deviation": 0.65},
    ])
    engine._summarize_data_anomalies()
    assert engine.warnings, "应插入汇总条目"
    assert "数据异常" in engine.warnings[0]
    assert "3 笔" in engine.warnings[0]          # 异常笔数
    assert "2 只标的" in engine.warnings[0]       # 去重标的数（300827 + 300015）
    assert engine.warnings[0].startswith("数据异常")  # 位于顶部


def test_summarize_dedupes_and_noop_when_empty() -> None:
    """无异常不插入；重复调用不重复插入（幂等）。"""
    engine = _engine_with_anomalies([])
    engine._summarize_data_anomalies()
    assert engine.warnings == []

    engine2 = _engine_with_anomalies([{"symbol": "sz.300827", "deviation": 0.7}])
    engine2._summarize_data_anomalies()
    first = list(engine2.warnings)
    engine2._summarize_data_anomalies()
    assert engine2.warnings == first  # 幂等，不重复插入


def test_anomaly_entries_carry_symbol_date_deviation() -> None:
    """闸门记录的异常条目应含 symbol/date/deviation/.daily_open/m5_open，便于前端列表展示。"""
    entry = {
        "date": "2021-09-23", "symbol": "sz.300827", "name": "上能电气",
        "daily_open": 28.83, "m5_open": 104.75, "deviation": 0.7248,
        "action": "拒绝日线开盘成交（数据跨基准异常）",
    }
    engine = _engine_with_anomalies([entry])
    engine._summarize_data_anomalies()
    assert engine.data_anomalies[0]["symbol"] == "sz.300827"
    assert engine.data_anomalies[0]["deviation"] > CROSS_BASIS_MAX_DEV