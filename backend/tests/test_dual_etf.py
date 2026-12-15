"""双 ETF 互补（A 弱势补位）单测。

覆盖：老配置零行为变化、主腿优先、弱势补位、切回主腿、防御腿自身均线出场、
成交归因按标的拆分。用最小引擎实例只测决策层，不加载真实行情。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.backtest import FunnelRotationBacktest
from app.beta_sleeve import defensive_entry_allowed, weak_trend_entry_allowed
from app.broker import BrokerAccount
from app.domain import Bar, StrategyConfig

PRIMARY = "sz.159915"
DEFENSIVE = "sh.512890"
INDEX_BOARD = "创业板"


def _bars(closes: list[float], symbol: str, end_date: str = "2025-03-03") -> list[Bar]:
    """生成以 end_date 收尾的日线，保证所有序列在决策日同时可见。"""
    start = datetime.fromisoformat(end_date) - timedelta(days=len(closes) - 1)
    return [
        Bar(
            timestamp=start + timedelta(days=i), symbol=symbol,
            open=close, high=close, low=close, close=close,
            volume=1e6, amount=1e8, timeframe="daily",
        )
        for i, close in enumerate(closes)
    ]


def _engine(
    *, defensive: bool = True, index_closes: list[float] | None = None,
    defensive_closes: list[float] | None = None, day: str = "2025-03-03",
) -> tuple[FunnelRotationBacktest, BrokerAccount]:
    cfg = StrategyConfig(
        etf_beta_enabled=True,
        etf_defensive_enabled=defensive,
        etf_entry_max_deviation=0.06,
        slippage_bps=0, volume_participation=1.0,
    )
    account = BrokerAccount(1_000_000.0, cfg, name="dual-etf-test")
    engine = FunnelRotationBacktest.__new__(FunnelRotationBacktest)
    engine.config = cfg
    engine.account = account
    engine.etf_enabled = True
    engine.etf_symbol = PRIMARY
    engine.etf_defensive_enabled = defensive
    engine.etf_defensive_symbol = DEFENSIVE
    engine.etf_defensive_symbols = (DEFENSIVE,)
    engine._beta_fills = []
    engine._beta_source = "test"
    engine._beta_coverage_start = "2025-01-02"
    engine._beta_coverage_end = day
    engine._beta_partial_coverage = False
    engine._beta_entry_date = None
    engine._beta_last_exit_reason = None
    engine._beta_index_board = INDEX_BOARD
    engine.events = []
    engine.warnings = []
    engine.timeline = [day]
    engine._timeline_index = {day: 0}
    engine._current_symbol = None
    idx = index_closes if index_closes is not None else (
        [100.0] * 30 + [90.0] * 30 + [70.0] * 10
    )
    index_bars = _bars(idx, "sz.399006")
    engine.index_history = {INDEX_BOARD: index_bars}
    def_bars = _bars(
        defensive_closes if defensive_closes is not None else [1.0] * 20 + [1.1] * 10,
        DEFENSIVE,
    )
    engine.etf_bars_by_symbol = {
        PRIMARY: {bar.date: bar for bar in _bars([2.0] * 70, PRIMARY)},
        DEFENSIVE: {bar.date: bar for bar in def_bars},
    }
    engine.etf_bars_by_date = engine.etf_bars_by_symbol[PRIMARY]
    engine._defensive_closes_upto = {DEFENSIVE: {}}
    rolling: list[float] = []
    for bar in def_bars:
        rolling.append(float(bar.close))
        engine._defensive_closes_upto[DEFENSIVE][bar.date] = list(rolling[-250:])
    return engine, account


def _pending_orders(account: BrokerAccount) -> list:
    return [order for order in account.orders if order.status in {"PENDING", "PARTIALLY_FILLED"}]


def test_weak_trend_entry_requires_both_conditions():
    weak_index = [100.0] * 10 + [80.0]
    strong_index = [100.0] * 11
    rising_def = [1.0] * 10 + [1.1]
    falling_def = [1.0] * 11
    assert weak_trend_entry_allowed(weak_index, 5, rising_def, 5) is True
    assert weak_trend_entry_allowed(strong_index, 5, rising_def, 5) is False
    assert weak_trend_entry_allowed(weak_index, 5, falling_def, 5) is False
    # 样本不足不得用半截均线做决策
    assert weak_trend_entry_allowed([80.0], 5, rising_def, 5) is False


def test_defensive_entry_allowed_bar_wrapper():
    index_bars = _bars([100.0] * 10 + [80.0], "sz.399006")
    defensive_bars = _bars([1.0] * 10 + [1.1, 1.2, 1.3], DEFENSIVE)
    assert defensive_entry_allowed(index_bars, 5, defensive_bars, 3) is True
    assert defensive_entry_allowed(index_bars, 5, defensive_bars[:2], 3) is False


def test_default_config_has_no_defensive_behavior():
    cfg = StrategyConfig()
    assert cfg.etf_defensive_enabled is False
    assert cfg.etf_defensive_symbol == "sh.512890"
    with pytest.raises(ValueError, match="同一标的"):
        StrategyConfig(etf_defensive_enabled=True, etf_defensive_symbol="sz.159915")
    with pytest.raises(ValueError, match="etf_defensive_symbol"):
        StrategyConfig(etf_defensive_enabled=True, etf_defensive_symbol="512890")


def test_primary_takes_priority_over_defensive():
    # 指数站上 60/20 日线 → 即使防御腿也满足条件，仍只买主腿
    engine, account = _engine(index_closes=[100.0 + i * 0.1 for i in range(70)])
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert len(orders) == 1
    assert orders[0].symbol == PRIMARY
    assert orders[0].purpose == "BETA"


def test_weak_market_buys_defensive_when_primary_blocked():
    engine, account = _engine()
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert len(orders) == 1
    assert orders[0].symbol == DEFENSIVE
    assert "弱势" in orders[0].reason


def test_disabled_defensive_stays_cash_in_weak_market():
    engine, account = _engine(defensive=False)
    engine._manage_beta("2025-03-03")
    assert _pending_orders(account) == []


def test_strong_recovery_switches_back_to_primary():
    engine, account = _engine(index_closes=[100.0 + i * 0.1 for i in range(70)])
    position = account.position(DEFENSIVE)
    position.beta_qty = 10_000
    position.beta_cost = 11_000.0
    position.last_price = 1.1
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert len(orders) == 1
    assert orders[0].side == "SELL"
    assert orders[0].symbol == DEFENSIVE
    assert "切回主ETF" in orders[0].reason


def test_defensive_exits_on_own_ma_break():
    engine, account = _engine(
        index_closes=[100.0] * 30 + [70.0] * 40,
        defensive_closes=[1.5] * 20 + [1.0] * 10,
    )
    position = account.position(DEFENSIVE)
    position.beta_qty = 10_000
    position.beta_cost = 10_400.0  # 均价 1.04 → 未触 6% 硬止损，只触发自身 MA 出场
    position.last_price = 1.0
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert len(orders) == 1
    assert orders[0].symbol == DEFENSIVE
    assert orders[0].side == "SELL"
    assert "防御ETF跌破20日线" in orders[0].reason


def test_beta_summary_splits_pnl_by_symbol():
    engine, _ = _engine()
    engine._beta_fills = [
        {"date": "2025-01-02", "side": "BUY", "symbol": PRIMARY, "quantity": 100,
         "price": 2.0, "fee": 1.0, "realized_pnl": 0.0},
        {"date": "2025-01-10", "side": "SELL", "symbol": PRIMARY, "quantity": 100,
         "price": 2.1, "fee": 1.0, "realized_pnl": 8.0},
        {"date": "2025-02-02", "side": "BUY", "symbol": DEFENSIVE, "quantity": 1000,
         "price": 1.0, "fee": 1.0, "realized_pnl": 0.0},
        {"date": "2025-02-10", "side": "SELL", "symbol": DEFENSIVE, "quantity": 1000,
         "price": 1.1, "fee": 1.0, "realized_pnl": 98.0},
    ]
    summary = engine._beta_summary()
    assert summary["defensive_enabled"] is True
    assert summary["defensive_symbol"] == DEFENSIVE
    assert summary["by_symbol"][PRIMARY]["pnl"] == pytest.approx(8.0)
    assert summary["by_symbol"][DEFENSIVE]["pnl"] == pytest.approx(98.0)


SECOND = "sh.518880"  # 黄金 ETF：与红利低波相关性不同，仅作多候选测试样本


def _add_second_defensive(engine, *, strong: bool = True) -> None:
    closes = [1.0] * 20 + ([1.05] * 10 if strong else [0.95] * 10)
    bars = _bars(closes, SECOND)
    engine.etf_bars_by_symbol[SECOND] = {bar.date: bar for bar in bars}
    rolling: list[float] = []
    by_date: dict[str, list[float]] = {}
    for bar in bars:
        rolling.append(float(bar.close))
        by_date[bar.date] = list(rolling[-250:])
    engine._defensive_closes_upto[SECOND] = by_date


def test_multiple_defensive_config_validation():
    cfg = StrategyConfig(
        etf_defensive_enabled=True,
        etf_defensive_symbols=["sh.512890", "sh.518880"],
        etf_defensive_budget_pct=0.4,
    )
    assert cfg.etf_defensive_symbols == ["sh.512890", "sh.518880"]
    with pytest.raises(ValueError, match="等权分摊"):
        StrategyConfig(
            etf_defensive_enabled=True,
            etf_defensive_symbols=["sh.512890", "sh.518880"],
        )
    with pytest.raises(ValueError, match="重复"):
        StrategyConfig(
            etf_defensive_enabled=True,
            etf_defensive_symbols=["sh.512890", "SH.512890"],
            etf_defensive_budget_pct=0.4,
        )
    with pytest.raises(ValueError, match="0~0.70"):
        StrategyConfig(
            etf_defensive_enabled=True,
            etf_defensive_symbols=[DEFENSIVE],
            etf_defensive_budget_pct=0.8,
        )


def test_multiple_defensive_equal_split_budget():
    engine, account = _engine()
    _add_second_defensive(engine)
    engine.etf_defensive_symbols = (DEFENSIVE, SECOND)
    engine.config.etf_defensive_budget_pct = 0.4
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert {order.symbol for order in orders} == {DEFENSIVE, SECOND}
    amounts = [order.quantity * (1.1 if order.symbol == DEFENSIVE else 1.05)
               for order in orders]
    # 每只各拿可用现金 × 40% / 2，差异只来自整手向下取整
    assert max(amounts) - min(amounts) < 1000


def test_only_eligible_defensive_splits_budget():
    engine, account = _engine()
    _add_second_defensive(engine, strong=False)  # 黄金 ETF 未站上自身 MA20
    engine.etf_defensive_symbols = (DEFENSIVE, SECOND)
    engine.config.etf_defensive_budget_pct = 0.4
    engine._manage_beta("2025-03-03")
    orders = _pending_orders(account)
    assert len(orders) == 1 and orders[0].symbol == DEFENSIVE
    # 未满足条件的候选不参与分摊，全部预算给合格标的
    assert orders[0].quantity * 1.1 == pytest.approx(400_000 / 1.002, rel=0.01)
