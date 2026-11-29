"""单轮个股腿敞口封顶 max_invested_pct + ETF beta 双腿预算校验（S1 验证实验配套）。

覆盖两块改动：
1. ``max_invested_pct``（默认 0.60）：本轮累计永久投入（``account.permanent_cost``，
   现成字段）达到 ``equity × max_invested_pct`` 后，日线加仓（``on_daily``）与
   尾盘加仓（``_tail_add_requests``）**都不再发新的加仓单**——硬顶、先到先停、
   剩余档位不补。做T 占用（t_cost）不计入个股腿预算。
2. 双腿预算：并存模式（``etf_beta_coexist=True``）下 ``max_invested_pct +
   etf_position_pct`` 必须 ≤ 1.0，``__post_init__`` 联合校验；≤ 1.0 正常放行。

资金/风控改动，按 AGENTS.md 铁律补 pytest。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.strategy import LayeredTStrategy

SYM = "sz.301205"  # 创业板：min_qty=100, step=100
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
    """closes=[100,108,104,106,103]、day1 high=115：触发「浮盈右侧回撤5%」加仓信号
    （复用 test_tail_add_amount_scale 已验证的价格路径）。"""
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (103, 106, 99)]
    return [_daily(BASE_DAY + timedelta(days=i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]


def _account_with_base(cfg: StrategyConfig, *, cash: float | None = None) -> BrokerAccount:
    """通过真实 broker 成交建 600 股底仓（正确置 permanent_cost / seq=1）。

    底仓成本 ≈ 600×103 = 61,800（永久投入）。
    """
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="t")
    acct.sequence_index = 1
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=600, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    assert acct.permanent_cost > 0
    if cash is not None:
        acct.cash = cash
    return acct


def _fire_tail_add(cfg: StrategyConfig, *, cash: float = 4_000_000.0):
    strat = LayeredTStrategy(cfg)
    acct = _account_with_base(cfg, cash=cash)
    hist = _history()
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    bar = _m5(datetime(2026, 11, 10, 14, 35), 107.0)  # 尾盘窗口 14:30–14:50
    return strat, acct, bar, hist


# ---------------------------------------------------------------------------
# 改动 1：单轮 max_invested_pct 封顶
# ---------------------------------------------------------------------------

def test_add_stops_after_cap_reached():
    """累计永久投入已达 max_invested_pct 预算 → 尾盘加仓不再发单（先到先停）。

    底仓 permanent_cost≈61,800；设 max_invested_pct=0.01 → 预算≈40,600 < 61,800，
    已超顶。即便加仓信号可触发（同状态默认配置下发 1 单），此处也须返回 []。
    """
    cfg = StrategyConfig(max_invested_pct=0.01)
    strat, acct, bar, hist = _fire_tail_add(cfg)
    budget = cfg.max_invested_pct * acct.equity
    assert acct.permanent_cost >= budget  # 已达/超预算
    assert strat._add_cap_blocked(acct) is True
    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)
    assert orders == []  # 不再发新的加仓单


def test_add_under_cap_still_fires():
    """未达上限（默认 0.60，预算≈2.4M >> 底仓 61,800）→ 加仓正常发单（回归护栏）。"""
    cfg = StrategyConfig()  # max_invested_pct 默认 0.60
    strat, acct, bar, hist = _fire_tail_add(cfg)
    assert strat._add_cap_blocked(acct) is False
    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)
    assert len(orders) == 1 and orders[0].side == "BUY"


def test_daily_add_stops_after_cap_reached():
    """日线加仓（on_daily）同样受封顶约束：达预算 → 不发单。

    min_add_gap_days=0 消除间隔干扰，隔离验证封顶这一条闸。
    """
    cfg = StrategyConfig(max_invested_pct=0.01, min_add_gap_days=0)
    acct = _account_with_base(cfg)
    strat = LayeredTStrategy(cfg)
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    # 构造日线加仓序列：末根 close=107 落在 recent_high(115)×0.95 之下、low≥前三低，
    # price_return>0 → 右侧回撤加仓信号可触发。
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (107, 108, 105)]
    hist = [_daily(BASE_DAY + timedelta(days=6 + i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]
    bar = hist[-1]
    orders = strat.on_daily(hist, [], acct, session_index=300, has_intraday=False)
    assert orders == []  # 已达个股腿预算，日线加仓不再发单


def test_cap_counts_only_permanent_cost_not_t():
    """做T 占用（t_cost）不计入个股腿预算：仅有 T 仓时封顶不误拦永久加仓。

    永久投入为 0、只有 t_cost → _add_cap_blocked 应为 False（做T 是独立账本）。
    """
    cfg = StrategyConfig(max_invested_pct=0.01)
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="t")
    pos = acct.position(SYM)
    pos.t_qty = 1000
    pos.t_cost = 200_000.0  # 远超 1% 预算，但属做T，不算个股腿
    pos.last_price = 100.0
    strat = LayeredTStrategy(cfg)
    assert acct.permanent_cost == 0.0
    assert strat._add_cap_blocked(acct) is False


def test_max_invested_pct_validation():
    """domain 层：max_invested_pct 越界（≤0 或 >1）→ ValueError。"""
    for bad in (0.0, -0.1, 1.1, 2.0):
        with pytest.raises(ValueError):
            StrategyConfig(max_invested_pct=bad)


# ---------------------------------------------------------------------------
# 改动 2：ETF beta 双腿预算（并存模式 ≤100%）
# ---------------------------------------------------------------------------

def test_dual_leg_budget_autoclamps_over_100():
    """并存模式下 max_invested_pct + etf_position_pct > 1 → 自动夹取 etf 腿到剩余额度（不报错）。"""
    cfg = StrategyConfig(etf_beta_coexist=True, max_invested_pct=0.70, etf_position_pct=0.40)
    # etf 腿被夹到 1.0 - 0.70 = 0.30，两腿合计恰好 1.0
    assert cfg.etf_position_pct == pytest.approx(0.30)
    assert cfg.max_invested_pct + cfg.etf_position_pct <= 1.0 + 1e-9


def test_dual_leg_budget_allows_sum_within_100():
    """并存模式下两腿相加 ≤ 1.0（0.60 + 0.40 = 1.0）→ 正常放行。"""
    cfg = StrategyConfig(etf_beta_coexist=True, max_invested_pct=0.60, etf_position_pct=0.40)
    assert cfg.max_invested_pct + cfg.etf_position_pct == pytest.approx(1.0)


def test_dual_leg_budget_boundary_exactly_100_ok():
    """恰好 = 1.0 放行（容差 1e-9），不因浮点误差误拒。"""
    cfg = StrategyConfig(etf_beta_coexist=True, max_invested_pct=0.6, etf_position_pct=0.4)
    assert cfg.etf_beta_coexist is True


def test_mutual_exclusive_mode_no_dual_leg_constraint():
    """互斥模式（etf_beta_coexist=False）两腿不同时持有，无联合约束：相加 >1 也放行。"""
    cfg = StrategyConfig(etf_beta_coexist=False, max_invested_pct=0.80, etf_position_pct=0.40)
    assert cfg.etf_beta_coexist is False
    assert cfg.max_invested_pct + cfg.etf_position_pct > 1.0