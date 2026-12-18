"""尾盘加仓/尾盘首仓的「个股优先、补位 ETF 让位」不变式（bugfix/cashparking-tail-add-funding）。

**bug（已由 9b40629f 回测暴露）**：``cash_parking``（补位 ETF）的让位逻辑
``_beta_funding_requests`` 只接在日线路径 ``on_daily`` 上；而 5 分钟数据回测里
所有加仓都走 14:30 尾盘路径 ``_tail_add_requests``（日线加仓分支被
``add_submitted_date`` 挡住，永远到不了），于是：

- 补位 ETF 拿满 70% 预算不放，个股腿把剩余现金花到只剩几十元；
- 尾盘加仓照旧按档位金额下 NEXT_BAR 买单，被 broker 按可用现金缩量成交
  （2020-03-26 实测 7832 股只成交 252 股）；
- 现金被抽干后做T只剩 1 股零头，卡死轮次闭合 → 6 年半不再选股。

**修复**：尾盘加仓与尾盘首仓都先调 ``_beta_funding_requests``，与 ``on_daily``
同口径（架构原则 1）；有让位卖单时个股买单同步降级为 NEXT_OPEN，让 ETF 回款
先到账再成交。现金充足时行为完全不变（仍是一笔 NEXT_BAR，零回归）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.strategy import LayeredTStrategy, board_buy_quantity

SYM = "sz.301205"  # 创业板：min_qty=100, step=100
DEFENSIVE = "sh.510880"
DEFENSIVE2 = "sh.518880"
BASE_DAY = datetime(2026, 11, 4, 15, 0)


def _daily(ts: datetime, close: float, high: float, low: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=high, low=low,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        turnover_rate=None, prev_close=close,
    )


def _m5(ts: datetime, close: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close,
        high=close * 1.005, low=close * 0.995,
        close=close, volume=500_000, amount=close * 500_000, timeframe="5m",
        turnover_rate=None, prev_close=close,
    )


def _history() -> list[Bar]:
    """closes=[100,108,104,106,103]、day1 high=115：今日合成日线 close≈107 落在
    recent_high(115)×0.95=109.25 之下、low≥prior_three_low(99) → 浮盈右侧回撤5%
    加仓信号可触发（复用 test_tail_add_amount_scale 已验证的价格路径）。"""
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (103, 106, 99)]
    return [_daily(BASE_DAY + timedelta(days=i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]


def _cash_parking_config() -> StrategyConfig:
    return StrategyConfig(
        etf_defensive_enabled=True,
        etf_defensive_symbols=[DEFENSIVE, DEFENSIVE2],
        etf_defensive_budget_pct=0.4,
        slippage_bps=0,
    )


def _add_beta_leg(account: BrokerAccount, symbol: str, qty: int, price: float) -> None:
    pos = account.position(symbol)
    pos.beta_qty = qty
    pos.beta_cost = price * qty
    pos.last_price = price


def _account_with_base(cfg: StrategyConfig, *, cash: float) -> BrokerAccount:
    """真实 broker 成交建 600 股底仓（正确置 permanent_cost / seq=1），再压现金。"""
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="tail-funding")
    acct.sequence_index = 1
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=600, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    acct.cash = cash
    return acct


def _fire_tail_add(cfg: StrategyConfig, *, cash: float):
    strat = LayeredTStrategy(cfg)
    acct = _account_with_base(cfg, cash=cash)
    hist = _history()
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    bar = _m5(datetime(2026, 11, 10, 14, 35), 107.0)  # 尾盘窗口 14:30–14:50
    return strat, acct, bar, hist


# ---- 尾盘加仓：现金不足 → 补位腿整体让位 -----------------------------------

def test_tail_add_sells_defensive_legs_when_cash_short():
    """现金不足时：先整体卖全部补位腿，个股买单排在其后并降级为 NEXT_OPEN。"""
    cfg = _cash_parking_config()
    strat, acct, bar, hist = _fire_tail_add(cfg, cash=20_000.0)
    _add_beta_leg(acct, DEFENSIVE, 100_000, 1.1)
    _add_beta_leg(acct, DEFENSIVE2, 80_000, 1.0)

    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)

    assert [o.side for o in orders] == ["SELL", "SELL", "BUY"]
    sells = orders[:-1]
    assert {o.symbol for o in sells} == {DEFENSIVE, DEFENSIVE2}
    assert all(o.purpose == "BETA" for o in sells)
    assert all("整体让位" in o.reason for o in sells)
    assert [o.quantity for o in sells] == [100_000, 80_000]  # 整腿卖出，不留零碎

    buy = orders[-1]
    assert buy.purpose is None or buy.purpose == "PERMANENT"
    assert buy.execution_mode == "NEXT_OPEN"  # 等 ETF 回款到账再成交
    amount = strat._installment_amount(acct, acct.sequence_index)
    assert buy.quantity == board_buy_quantity(SYM, amount, bar.close)
    # 下注额不受「可用现金只剩 2 万」影响（不再被缩量）
    assert buy.quantity > int(20_000 / bar.close / 100) * 100
    assert strat.add_submitted_date == bar.date


def test_tail_add_keeps_next_bar_when_cash_sufficient():
    """回归护栏：现金充足时不发让位卖单，个股买单仍是 NEXT_BAR（行为零变化）。"""
    cfg = _cash_parking_config()
    strat, acct, bar, hist = _fire_tail_add(cfg, cash=4_000_000.0)
    _add_beta_leg(acct, DEFENSIVE, 100_000, 1.1)

    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)

    assert len(orders) == 1
    assert orders[0].side == "BUY"
    assert orders[0].execution_mode == "NEXT_BAR"


def test_tail_add_funding_not_triggered_by_defensive_without_gap():
    """补位腿持仓很大但现金够这笔加仓 → 不让位（缺口按 1.002 预留费用判定）。"""
    cfg = _cash_parking_config()
    strat, acct, bar, hist = _fire_tail_add(cfg, cash=150_000.0)
    _add_beta_leg(acct, DEFENSIVE, 2_000_000, 1.1)

    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)

    amount = strat._installment_amount(acct, acct.sequence_index)
    assert amount * 1.002 <= 150_000.0  # 前提：确实没有缺口
    assert len(orders) == 1 and orders[0].execution_mode == "NEXT_BAR"


# ---- 尾盘首仓：同一不变式 ---------------------------------------------------

def _fire_tail_entry(cfg: StrategyConfig, *, cash: float):
    strat = LayeredTStrategy(cfg)
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="tail-entry-funding")
    acct.cash = cash
    bar = _m5(datetime(2026, 11, 10, 14, 35), 107.0)
    return strat, acct, bar


def test_tail_entry_sells_defensive_legs_when_cash_short():
    """空仓首笔也要让位：现金不足时先卖补位腿，首笔买单降级为 NEXT_OPEN。"""
    cfg = _cash_parking_config()
    strat, acct, bar = _fire_tail_entry(cfg, cash=30_000.0)
    _add_beta_leg(acct, DEFENSIVE, 100_000, 1.1)

    orders = strat._tail_entry_requests(bar, acct, None)

    assert [o.side for o in orders] == ["SELL", "BUY"]
    assert orders[0].symbol == DEFENSIVE and "整体让位" in orders[0].reason
    assert orders[1].execution_mode == "NEXT_OPEN"
    assert orders[1].reason == "尾盘首笔"
    assert strat.entry_submitted_date == bar.date


def test_tail_entry_keeps_next_bar_when_cash_sufficient():
    """回归护栏：现金充足时首笔仍是一笔 NEXT_BAR。"""
    cfg = _cash_parking_config()
    strat, acct, bar = _fire_tail_entry(cfg, cash=4_000_000.0)
    _add_beta_leg(acct, DEFENSIVE, 100_000, 1.1)

    orders = strat._tail_entry_requests(bar, acct, None)

    assert len(orders) == 1
    assert orders[0].side == "BUY"
    assert orders[0].execution_mode == "NEXT_BAR"
