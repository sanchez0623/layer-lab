"""补位 ETF（cash_parking 模式）单测。

语义：个股与 159915 双空仓、且 T 日未选出个股 → T+1 开盘等权买入勾选的 ETF；
159915 恢复入场 / 个股买入现金不足 → 整体让位卖出；自身硬止损 / 跌破自身 MA 也卖。
用最小引擎实例只测决策层，不加载真实行情。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.backtest import FunnelRotationBacktest
from app.beta_sleeve import cash_parking_entry_allowed, cash_parking_exit_reason
from app.broker import BrokerAccount
from app.domain import Bar, StrategyConfig

PRIMARY = "sz.159915"
DEFENSIVE = "sh.512890"
SECOND = "sh.518880"  # 黄金 ETF：与红利低波相关性不同，仅作多候选测试样本
INDEX_BOARD = "创业板"
DAY = "2025-03-03"


def _bars(closes: list[float], symbol: str, end_date: str = DAY) -> list[Bar]:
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
    defensive_closes: list[float] | None = None, day: str = DAY,
    symbols: tuple[str, ...] = (DEFENSIVE,), budget: float = 0.4,
    exit_ma_enabled: bool = True, hard_stop_enabled: bool = True,
) -> tuple[FunnelRotationBacktest, BrokerAccount]:
    cfg = StrategyConfig(
        etf_beta_enabled=True,
        etf_defensive_enabled=defensive,
        etf_defensive_exit_ma_enabled=exit_ma_enabled,
        etf_defensive_hard_stop_enabled=hard_stop_enabled,
        etf_defensive_symbols=list(symbols),
        etf_defensive_budget_pct=budget,
        slippage_bps=0, volume_participation=1.0,
    )
    account = BrokerAccount(1_000_000.0, cfg, name="cash-parking-test")
    engine = FunnelRotationBacktest.__new__(FunnelRotationBacktest)
    engine.config = cfg
    engine.account = account
    engine.etf_enabled = True
    engine.etf_symbol = PRIMARY
    engine.etf_defensive_enabled = defensive
    engine.etf_defensive_symbols = symbols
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
    engine.index_history = {INDEX_BOARD: _bars(idx, "sz.399006")}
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


def _add_second(engine, *, closes: list[float] | None = None) -> None:
    bars = _bars(closes or [1.0] * 30, SECOND)
    engine.etf_bars_by_symbol[SECOND] = {bar.date: bar for bar in bars}
    rolling: list[float] = []
    by_date: dict[str, list[float]] = {}
    for bar in bars:
        rolling.append(float(bar.close))
        by_date[bar.date] = list(rolling[-250:])
    engine._defensive_closes_upto[SECOND] = by_date


def _pending(account: BrokerAccount) -> list:
    return [o for o in account.orders if o.status in {"PENDING", "PARTIALLY_FILLED"}]


# ---- 纯判定函数 ------------------------------------------------------------

def test_cash_parking_entry_requires_both_flat_and_no_stock_target():
    assert cash_parking_entry_allowed(
        stock_held=False, primary_held=False, stock_target_selected=False,
    ) is True
    # 个股已持有 / 主腿已持有 / T 日已选股，任一命中都不买补位
    assert cash_parking_entry_allowed(
        stock_held=True, primary_held=False, stock_target_selected=False,
    ) is False
    assert cash_parking_entry_allowed(
        stock_held=False, primary_held=True, stock_target_selected=False,
    ) is False
    assert cash_parking_entry_allowed(
        stock_held=False, primary_held=False, stock_target_selected=True,
    ) is False


def test_cash_parking_exit_priority_and_own_signals():
    closes = [1.0] * 30
    # 让位优先：主腿恢复 / 个股资金不足，先于自身技术信号
    assert cash_parking_exit_reason(
        closes, 1.0, 1.0, exit_ma_days=20, hard_stop_pct=0.06,
        primary_entry_ok=True, stock_funding_needed=False,
    ) == "腾现金买159915"
    assert cash_parking_exit_reason(
        closes, 1.0, 1.0, exit_ma_days=20, hard_stop_pct=0.06,
        primary_entry_ok=False, stock_funding_needed=True,
    ) == "个股资金不足，补位ETF整体让位"
    # 自身硬止损
    assert "硬止损" in cash_parking_exit_reason(
        closes, 1.0, 0.9, exit_ma_days=20, hard_stop_pct=0.06,
        primary_entry_ok=False, stock_funding_needed=False,
    )
    # 自身跌破 MA（成本 1.05，1.0 只跌 4.8%，不触 6% 硬止损；MA20=1.25）
    assert "跌破20日线" in cash_parking_exit_reason(
        [1.5] * 20 + [1.0] * 10, 1.05, 1.0,
        exit_ma_days=20, hard_stop_pct=0.06,
        primary_entry_ok=False, stock_funding_needed=False,
    )


def test_cash_parking_exit_switches_can_be_disabled():
    """两条技术出场各可单独关闭：传 0 即跳过该项；让位始终优先、不受开关影响。"""
    flat = [0.9] * 30
    # 硬止损关闭：成本 1.0、现价 0.90（跌 10%），均线走平不触发出场
    assert cash_parking_exit_reason(
        flat, 1.0, 0.9, exit_ma_days=20, hard_stop_pct=0,
        primary_entry_ok=False, stock_funding_needed=False,
    ) is None
    # 均线出场关闭：现价 1.0 跌破 MA20（1.25），硬止损未触发（成本 1.05 仅跌 4.8%）
    assert cash_parking_exit_reason(
        [1.5] * 20 + [1.0] * 10, 1.05, 1.0,
        exit_ma_days=0, hard_stop_pct=0.06,
        primary_entry_ok=False, stock_funding_needed=False,
    ) is None
    # 两条都关：让位卖出仍然生效
    assert cash_parking_exit_reason(
        flat, 1.0, 0.9, exit_ma_days=0, hard_stop_pct=0,
        primary_entry_ok=True, stock_funding_needed=False,
    ) == "腾现金买159915"
    assert cash_parking_exit_reason(
        flat, 1.0, 0.9, exit_ma_days=0, hard_stop_pct=0,
        primary_entry_ok=False, stock_funding_needed=True,
    ) == "个股资金不足，补位ETF整体让位"


# ---- 配置校验 / 老配置兼容 -------------------------------------------------

def test_default_config_has_no_defensive_behavior():
    cfg = StrategyConfig()
    assert cfg.etf_defensive_enabled is False
    with pytest.raises(ValueError, match="相同的代码"):
        StrategyConfig(
            etf_defensive_enabled=True, etf_defensive_symbols=[PRIMARY],
            etf_defensive_budget_pct=0.4,
        )
    with pytest.raises(ValueError, match="含非法代码"):
        StrategyConfig(
            etf_defensive_enabled=True, etf_defensive_symbols=["512890"],
            etf_defensive_budget_pct=0.4,
        )


def test_cash_parking_config_validation():
    cfg = StrategyConfig(
        etf_defensive_enabled=True,
        etf_defensive_symbols=[DEFENSIVE, SECOND],
        etf_defensive_budget_pct=0.4,
    )
    assert cfg.etf_defensive_symbols == [DEFENSIVE, SECOND]
    assert cfg.etf_defensive_hard_stop_pct == pytest.approx(0.06)
    # 必须至少一只
    with pytest.raises(ValueError, match="至少勾选一只"):
        StrategyConfig(etf_defensive_enabled=True, etf_defensive_budget_pct=0.4)
    # 预算必须 >0 且 ≤70%
    with pytest.raises(ValueError, match=r"\(0,0\.70\]"):
        StrategyConfig(
            etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE],
            etf_defensive_budget_pct=0.8,
        )
    with pytest.raises(ValueError, match=r"\(0,0\.70\]"):
        StrategyConfig(
            etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE],
            etf_defensive_budget_pct=0.0,
        )
    # 重复勾选
    with pytest.raises(ValueError, match="重复"):
        StrategyConfig(
            etf_defensive_enabled=True,
            etf_defensive_symbols=[DEFENSIVE, "SH.512890"],
            etf_defensive_budget_pct=0.4,
        )
    # 独立硬止损范围
    with pytest.raises(ValueError, match="hard_stop"):
        StrategyConfig(
            etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE],
            etf_defensive_budget_pct=0.4, etf_defensive_hard_stop_pct=1.2,
        )


def test_defensive_exit_switches_default_on_and_snapshot_compat():
    """新增开关默认开启（旧行为不变）；旧快照没有这两个键时也回落为开启。"""
    cfg = StrategyConfig()
    assert cfg.etf_defensive_exit_ma_enabled is True
    assert cfg.etf_defensive_hard_stop_enabled is True
    snap = StrategyConfig.from_snapshot({
        "etf_defensive_enabled": True,
        "etf_defensive_symbols": [DEFENSIVE],
        "etf_defensive_budget_pct": 0.4,
    })
    assert snap.etf_defensive_exit_ma_enabled is True
    assert snap.etf_defensive_hard_stop_enabled is True
    # 开关关闭时不再校验被隐藏的数值（避免旧非法值卡住提交）
    off = StrategyConfig(
        etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE],
        etf_defensive_budget_pct=0.4,
        etf_defensive_exit_ma_enabled=False, etf_defensive_exit_ma_days=0,
        etf_defensive_hard_stop_enabled=False, etf_defensive_hard_stop_pct=0,
    )
    assert off.etf_defensive_exit_ma_days == 0
    assert off.etf_defensive_hard_stop_pct == 0


def test_legacy_weak_trend_fields_dropped_and_disabled():
    """老 weak_trend 快照的废弃字段被丢弃，且不会自动启用 cash_parking。"""
    legacy = {
        "etf_defensive_enabled": True,
        "etf_defensive_symbol": DEFENSIVE,
        "etf_defensive_entry_ma_days": 20,
        "etf_defensive_weak_ma_days": 60,
        "etf_defensive_budget_pct": 0.5,
    }
    cfg = StrategyConfig.from_dict(legacy)
    assert cfg.etf_defensive_enabled is False
    assert cfg.etf_defensive_symbols == []
    snap = StrategyConfig.from_snapshot(legacy)
    assert snap.etf_defensive_enabled is False


# ---- 引擎决策 --------------------------------------------------------------

def test_primary_takes_priority_over_defensive():
    engine, account = _engine(index_closes=[100.0 + i * 0.1 for i in range(70)])
    engine._manage_beta(DAY)
    orders = _pending(account)
    assert len(orders) == 1
    assert orders[0].symbol == PRIMARY


def test_primary_held_never_rebuys_even_if_trend_still_up():
    """回归：主腿持仓期间不得重复建仓（2026-12-16 重复买入 bug）。

    上升趋势里 primary_entry_ok 持续为真，若缺「已持仓即 return」守卫，
    每天都会按剩余可用现金再买一次，持仓被反复累加、制造虚假收益。
    """
    engine, account = _engine(index_closes=[100.0 + i * 0.1 for i in range(70)])
    pos = account.position(PRIMARY)
    pos.beta_qty = 200_000
    pos.beta_cost = 400_000.0  # 均价 2.0 = 现价，不触发硬止损/均线出场
    pos.last_price = 2.0
    engine._manage_beta(DAY)
    beta_buys = [o for o in _pending(account) if o.purpose == "BETA" and o.side == "BUY"]
    assert beta_buys == [], "主腿已持仓却仍发出 BUY"


def test_primary_held_blocks_defensive_too():
    """主腿持仓时既不加主腿，也不买补位（双空仓才允许补位）。

    指数走弱会让主腿触发出场 SELL，故只断言没有任何 BUY（补位买单不应出现）。
    """
    engine, account = _engine()  # 指数走弱，补位本可入场
    pos = account.position(PRIMARY)
    pos.beta_qty = 200_000
    pos.beta_cost = 400_000.0
    pos.last_price = 2.0
    engine._manage_beta(DAY)
    beta_buys = [o for o in _pending(account) if o.purpose == "BETA" and o.side == "BUY"]
    assert beta_buys == []


def test_double_flat_buys_defensive_without_ma_filter():
    """双空仓即买，不要求补位 ETF 自身站上均线。"""
    engine, account = _engine(defensive_closes=[1.0] * 30)  # 完全走平，无上升趋势
    engine._manage_beta(DAY)
    orders = _pending(account)
    assert len(orders) == 1
    assert orders[0].symbol == DEFENSIVE
    assert "双空仓" in orders[0].reason


def test_stock_target_selected_blocks_defensive_buy():
    """T 日已选出个股 → 不发补位买单，避免与个股买单抢现金。"""
    engine, account = _engine()
    engine._current_symbol = "300001"
    engine._manage_beta(DAY)
    assert _pending(account) == []


def test_pending_stock_buy_blocks_defensive_buy():
    engine, account = _engine()
    account.submit(__import__("app.domain", fromlist=["OrderRequest"]).OrderRequest(
        symbol="300001", side="BUY", quantity=1000, purpose="PERMANENT",
        execution_mode="NEXT_OPEN", reason="尾盘个股买单",
    ))
    engine._manage_beta(DAY)
    defensive_buys = [
        o for o in _pending(account) if o.purpose == "BETA" and o.side == "BUY"
    ]
    assert defensive_buys == []  # 个股买单在途 → 不发补位买单抢现金


def test_disabled_defensive_stays_cash():
    engine, account = _engine(defensive=False)
    engine._manage_beta(DAY)
    assert _pending(account) == []


def test_primary_recovery_yields_all_defensive_legs():
    engine, account = _engine(index_closes=[100.0 + i * 0.1 for i in range(70)])
    for sym, price, qty in ((DEFENSIVE, 1.1, 10_000), (SECOND, 1.05, 10_000)):
        pos = account.position(sym)
        pos.beta_qty = qty
        pos.beta_cost = price * qty
        pos.last_price = price
    engine.etf_defensive_symbols = (DEFENSIVE, SECOND)
    _add_second(engine)
    engine._manage_beta(DAY)
    orders = [o for o in _pending(account) if o.side == "SELL"]
    assert {o.symbol for o in orders} == {DEFENSIVE, SECOND}
    assert all("腾现金买159915" in o.reason for o in orders)


def test_defensive_exits_on_own_ma_break():
    engine, account = _engine(
        index_closes=[100.0] * 30 + [70.0] * 40,
        defensive_closes=[1.5] * 20 + [1.0] * 10,
    )
    pos = account.position(DEFENSIVE)
    pos.beta_qty = 10_000
    pos.beta_cost = 10_500.0  # 均价 1.05：1.0 只跌 4.8%，不触 6% 硬止损
    pos.last_price = 1.0
    engine._manage_beta(DAY)
    orders = [o for o in _pending(account) if o.side == "SELL"]
    assert len(orders) == 1
    assert orders[0].symbol == DEFENSIVE
    assert "补位ETF跌破20日线" in orders[0].reason


def test_defensive_exit_switches_off_keep_position():
    """两条技术出场都关闭时，跌破均线/硬止损都不再卖出（只剩让位）。"""
    engine, account = _engine(
        index_closes=[100.0] * 30 + [70.0] * 40,
        defensive_closes=[1.5] * 20 + [1.0] * 10,
        exit_ma_enabled=False, hard_stop_enabled=False,
    )
    pos = account.position(DEFENSIVE)
    pos.beta_qty = 10_000
    pos.beta_cost = 10_500.0  # 均价 1.05：现价 1.0 本可触发均线出场
    pos.last_price = 1.0
    engine._manage_beta(DAY)
    assert [o for o in _pending(account) if o.side == "SELL"] == []


def test_defensive_exit_switches_off_still_yield_on_primary_recovery():
    """关闭自身技术出场不影响让位：159915 恢复入场时补位腿仍整体卖出。"""
    engine, account = _engine(
        index_closes=[100.0 + i * 0.1 for i in range(70)],
        exit_ma_enabled=False, hard_stop_enabled=False,
    )
    pos = account.position(DEFENSIVE)
    pos.beta_qty = 10_000
    pos.beta_cost = 10_500.0
    pos.last_price = 1.0
    engine._manage_beta(DAY)
    orders = [o for o in _pending(account) if o.side == "SELL"]
    assert len(orders) == 1
    assert orders[0].symbol == DEFENSIVE
    assert "腾现金买159915" in orders[0].reason


def test_multiple_defensive_equal_split_budget():
    engine, account = _engine()
    _add_second(engine)
    engine.etf_defensive_symbols = (DEFENSIVE, SECOND)
    engine._manage_beta(DAY)
    orders = _pending(account)
    assert {o.symbol for o in orders} == {DEFENSIVE, SECOND}
    amounts = [o.quantity * (1.1 if o.symbol == DEFENSIVE else 1.0) for o in orders]
    assert max(amounts) - min(amounts) < 1000  # 各拿 40% 的一半，差异仅来自整手取整


def test_held_defensive_not_rebought():
    engine, account = _engine()
    pos = account.position(DEFENSIVE)
    pos.beta_qty = 1_000
    pos.beta_cost = 1_000.0
    pos.last_price = 1.0
    engine._manage_beta(DAY)
    buys = [o for o in _pending(account) if o.side == "BUY"]
    assert buys == []  # 已持有的腿不重复买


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
    assert summary["defensive_symbols"] == [DEFENSIVE]
    assert summary["by_symbol"][PRIMARY]["pnl"] == pytest.approx(8.0)
    assert summary["by_symbol"][DEFENSIVE]["pnl"] == pytest.approx(98.0)


# ---- 个股资金不足：整体让位 -------------------------------------------------

def test_funding_sells_all_defensive_legs():
    """个股买入现金不足 → 整体卖出全部补位腿（不是按缺口部分卖）。"""
    from app.domain import OrderRequest
    cfg = StrategyConfig(
        etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE, SECOND],
        etf_defensive_budget_pct=0.4, slippage_bps=0,
    )
    account = BrokerAccount(1_000_000.0, cfg, name="funding-test")
    for sym, price in ((DEFENSIVE, 1.1), (SECOND, 1.0)):
        pos = account.position(sym)
        pos.beta_qty = 100_000
        pos.beta_cost = price * 100_000
        pos.last_price = price
    # 现金已大部分投入个股：只剩 20 万，而个股要买 90 万 → 资金缺口触发让位
    account.cash = 200_000.0
    strategy = __import__("app.strategy", fromlist=["LayeredTStrategy"]).LayeredTStrategy(cfg)
    orders = strategy._beta_funding_requests(account, 900_000.0)
    assert {o.symbol for o in orders} == {DEFENSIVE, SECOND}
    assert all(o.side == "SELL" and o.purpose == "BETA" for o in orders)
    assert all("整体让位" in o.reason for o in orders)
    for o in orders:
        assert o.quantity == 100_000  # 全部可卖数量


def test_funding_noop_when_cash_sufficient():
    from app.strategy import LayeredTStrategy
    cfg = StrategyConfig(
        etf_defensive_enabled=True, etf_defensive_symbols=[DEFENSIVE],
        etf_defensive_budget_pct=0.4,
    )
    account = BrokerAccount(1_000_000.0, cfg, name="funding-noop")
    pos = account.position(DEFENSIVE)
    pos.beta_qty = 100_000
    pos.last_price = 1.1
    strategy = LayeredTStrategy(cfg)
    assert strategy._beta_funding_requests(account, 10_000.0) == []
