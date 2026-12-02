"""B2 结构性改动回归测试：止损锚 stop_loss_anchor（S2/S2b）+ 硬二元「未 arm 即清」（M1）
+ trailing ATR 自适应（M5）。

覆盖：
1. stop_loss_anchor=first_entry：加仓摊低均价后分母固定（首仓成本），收益口径高于 avg_cost。
2. stop_loss_anchor=avg_cost：分母用移动均价 permanent_cost（旧行为，向后兼容）。
3. 老账户无首仓快照（round_first_entry_cost=None）→ 回落 permanent_cost，不崩。
4. 硬二元「未 arm 即清」：持有 ≥max_holding_days 且未 arm → 清仓（+8% 也清）。
5. 硬二元不误伤已 arm 赢家：trailing_armed=True → 不清，trailing 接管。
6. trailing ATR 自适应 clamp：低波动取下限、带内取 2×ATR/价、高波动取上限、关闭回退固定值。
7. domain 校验：stop_loss_anchor / trailing_atr_cap 越界抛 ValueError。
"""
from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.strategy import LayeredTStrategy


def daily(day: int, close: float, high: float | None = None, low: float | None = None,
          volume: float = 1_000) -> Bar:
    high = high if high is not None else close * 1.02
    low = low if low is not None else close * 0.95
    return Bar(
        timestamp=datetime(2025, 1, 1) + timedelta(days=day), symbol="TEST",
        open=close, high=high, low=low, close=close,
        volume=volume, amount=close * volume, prev_close=close,
    )


def funded_account(price: float = 10.0) -> BrokerAccount:
    config = StrategyConfig(slippage_bps=0, volume_participation=1.0)
    account = BrokerAccount(4_000_000, config)
    account.new_day("2024-12-31")
    account.submit(OrderRequest(symbol="TEST", side="BUY", quantity=1_000, execution_mode="NEXT_BAR"))
    account.process_bar(daily(-1, price))
    account.new_day("2025-01-01")
    account.sequence_index = 1
    return account


def _cost(account: BrokerAccount) -> float:
    pos = account.position("TEST")
    return pos.permanent_cost / pos.permanent_qty


# ---------------------------------------------------------------------------
# 改动 1：止损锚 stop_loss_anchor
# ---------------------------------------------------------------------------
def _account_after_add() -> tuple[BrokerAccount, float]:
    """建首仓 1000 股 @10，再加仓 1000 股 @8（摊低均价）。返回 (account, 首仓成本)。"""
    account = funded_account(price=10.0)
    first_entry_cost = account.position("TEST").permanent_cost  # 1000@10 ≈ 10000
    account.new_day("2025-01-03")
    account.submit(OrderRequest(symbol="TEST", side="BUY", quantity=1_000, execution_mode="NEXT_BAR"))
    account.process_bar(daily(2, 8.0))
    return account, first_entry_cost


def test_first_entry_anchor_denominator_fixed_after_add():
    """first_entry 锚：加仓摊低均价后分母固定为首仓成本 → 同价位收益高于 avg_cost。"""
    account, first_entry_cost = _account_after_add()
    pos = account.position("TEST")
    assert pos.permanent_cost > first_entry_cost  # 加仓后总成本上升、均价下移

    common = dict(slippage_bps=0, volume_participation=1.0)
    first = LayeredTStrategy(StrategyConfig(stop_loss_anchor="first_entry", **common))
    first.round_first_entry_cost = first_entry_cost
    avg = LayeredTStrategy(StrategyConfig(stop_loss_anchor="avg_cost", **common))

    # 现价 10.0：浮盈 = 2000×10 - 总成本（含费，从持仓读，不硬猜）。
    floating = pos.permanent_qty * 10.0 - pos.permanent_cost
    pr_first, _ = first._returns(account, "TEST", 10.0, 0.0)
    pr_avg, _ = avg._returns(account, "TEST", 10.0, 0.0)
    assert pr_first == pytest.approx(floating / first_entry_cost)
    assert pr_avg == pytest.approx(floating / pos.permanent_cost)
    assert pr_first > pr_avg  # 固定小分母 → first_entry 收益口径更高（越加越快离场）


def test_avg_cost_anchor_matches_legacy():
    """avg_cost 锚 = 旧行为：分母用移动均价 permanent_cost（与 first_entry 快照无关）。"""
    account, first_entry_cost = _account_after_add()
    avg = LayeredTStrategy(StrategyConfig(stop_loss_anchor="avg_cost", slippage_bps=0,
                                          volume_participation=1.0))
    avg.round_first_entry_cost = first_entry_cost  # avg_cost 锚应忽略该快照
    pos = account.position("TEST")
    floating = pos.permanent_qty * 10.0 - pos.permanent_cost
    pr, ar = avg._returns(account, "TEST", 10.0, 0.0)
    assert pr == pytest.approx(floating / pos.permanent_cost)
    assert ar == pytest.approx((floating + account.t_net_profit) / pos.permanent_cost)


def test_first_entry_triggers_stop_sooner():
    """同一浮亏价位，first_entry 锚先触发止损（分母固定小 → 更快到止损线）。"""
    account, first_entry_cost = _account_after_add()
    # 现价 8.5：first_entry 收益 = (2000×8.5-18000)/10000 = -10% → 触发 -10% 止损；
    # avg_cost 收益 = -1000/18000 ≈ -5.6% → 未触发。
    common = dict(slippage_bps=0, volume_participation=1.0, stop_loss_pct=-0.10)
    first = LayeredTStrategy(StrategyConfig(stop_loss_anchor="first_entry", **common))
    first.round_first_entry_cost = first_entry_cost
    first.round_entry_date = "2025-01-01"
    avg = LayeredTStrategy(StrategyConfig(stop_loss_anchor="avg_cost", **common))
    avg.round_entry_date = "2025-01-01"

    req_first = first.on_daily([daily(3, 8.5)], [], account, 3, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in req_first)
    assert "止损" in first.close_reason
    assert not any(item.side == "SELL" and item.purpose == "PERMANENT"
                   for item in avg.on_daily([daily(3, 8.5)], [], account, 3, False))


def test_returns_fallback_when_no_first_entry_snapshot():
    """老账户无首仓快照（round_first_entry_cost=None）→ 回落 permanent_cost，不崩。"""
    account = funded_account(price=10.0)
    strat = LayeredTStrategy(StrategyConfig(stop_loss_anchor="first_entry", slippage_bps=0,
                                            volume_participation=1.0))
    assert strat.round_first_entry_cost is None
    pos = account.position("TEST")
    floating = pos.permanent_qty * 10.0 - pos.permanent_cost
    pr, _ = strat._returns(account, "TEST", 10.0, 0.0)
    assert pr == pytest.approx(floating / pos.permanent_cost)  # 退化为 avg_cost 口径


def test_on_fill_snapshots_first_entry_cost_and_reset_clears():
    """on_fill 建首仓时快照首仓成本；reset_round 清零；加仓不覆盖首仓快照。"""
    account = funded_account(price=10.0)
    strategy = LayeredTStrategy(StrategyConfig(slippage_bps=0, volume_participation=1.0))
    first_fill = [f for f in account.trades if f.purpose == "PERMANENT"][-1]
    strategy.on_fill(first_fill, 0)
    snapshot = strategy.round_first_entry_cost
    assert snapshot == pytest.approx(first_fill.price * first_fill.quantity)
    # 再加仓：首仓快照保持不变（固定锚）。
    strategy.on_fill(first_fill, 1)
    assert strategy.round_first_entry_cost == snapshot
    # 轮次闭合清零。
    strategy.reset_round(account)
    assert strategy.round_first_entry_cost is None


# ---------------------------------------------------------------------------
# 改动 2：硬二元「未 arm 即清」（M1）
# ---------------------------------------------------------------------------
def _strategy_with_deadline(account: BrokerAccount) -> LayeredTStrategy:
    config = StrategyConfig(
        slippage_bps=0, volume_participation=1.0,
        trailing_take_profit_enabled=True, trailing_drawdown_pct=0.06,
        max_holding_days=22,
    )
    strategy = LayeredTStrategy(config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    strategy.round_entry_date = "2025-01-01"
    return strategy


def test_hard_binary_clears_unarmed_even_in_profit():
    """持有 ≥22 天、trailing 未 arm、浮盈 +8%：仍立即清仓（弱家路径，不论浮盈）。"""
    account = funded_account()
    strategy = _strategy_with_deadline(account)
    cost = _cost(account)
    # +8% < 15% 激活点 → 未 arm；22 天阈值触发硬二元清仓。
    history = [daily(i, cost * 1.08) for i in range(1, 23)]
    requests = strategy.on_daily(history, [], account, 22, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy.trailing_armed is False
    assert "未arm即清" in strategy.close_reason


def test_hard_binary_spares_armed_winner():
    """已 arm 的赢家不被硬二元清仓：trailing 接管，+16%（回撤 4% < 6%）继续持有。"""
    account = funded_account()
    strategy = _strategy_with_deadline(account)
    cost = _cost(account)
    # 先涨到 +20% 激活 trailing（trailing_armed 闩锁）。
    strategy.on_daily([daily(1, cost * 1.20)], [], account, 1, False)
    assert strategy.trailing_armed is True
    # 持有到 22 天，浮盈 +16%（峰值 +20%，回撤 4% < 6%）：已 arm → 不被硬二元清仓。
    history = [daily(i, cost * 1.16) for i in range(1, 23)]
    requests = strategy.on_daily(history, [], account, 22, False)
    assert not any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy.trailing_armed is True


def test_hard_binary_disabled_by_default():
    """max_holding_days=None（默认）时不触发硬二元，向后兼容旧行为。"""
    account = funded_account()
    config = StrategyConfig(slippage_bps=0, volume_participation=1.0,
                            trailing_take_profit_enabled=True)
    strategy = LayeredTStrategy(config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    strategy.round_entry_date = "2025-01-01"
    cost = _cost(account)
    history = [daily(i, cost * 1.08) for i in range(1, 40)]
    assert strategy.on_daily(history, [], account, 39, False) == []
    assert strategy.liquidating is False


# ---------------------------------------------------------------------------
# 改动 2b：超期未 arm 处理模式（下拉框：unarmed_clear / tp_override）
# ---------------------------------------------------------------------------
def _strategy_with_mode(account: BrokerAccount, *, mode: str, max_days: int = 22,
                        tp_override: float | None = 0.03,
                        trailing: bool = False) -> LayeredTStrategy:
    config = StrategyConfig(
        slippage_bps=0, volume_participation=1.0,
        trailing_take_profit_enabled=trailing, trailing_drawdown_pct=0.06,
        max_holding_days=max_days, max_holding_mode=mode, holding_tp_override=tp_override,
    )
    strategy = LayeredTStrategy(config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    strategy.round_entry_date = "2025-01-01"
    return strategy


def test_tp_override_mode_reduces_threshold_and_clears():
    """tp_override 模式：持有 ≥22 日、浮盈 +5%（≥降阈后 3%）→ 到降阈线即清（旧「超期降阈止盈」行为）。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override")
    cost = _cost(account)
    # 持有 25 天、+5%：降阈到 3% → 触发止盈清仓（非「未arm即清」）。
    history = [daily(i, cost * 1.05) for i in range(1, 26)]
    requests = strategy.on_daily(history, [], account, 25, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy.liquidating is True
    assert "止盈降至3%" in strategy.close_reason
    assert "未arm即清" not in strategy.close_reason


def test_tp_override_mode_waits_below_reduced_threshold():
    """tp_override 模式：持有 ≥22 日但 +2% < 降阈后 3%：不硬清（等回落/继续持有到降阈线）。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override")
    cost = _cost(account)
    history = [daily(i, cost * 1.02) for i in range(1, 26)]
    assert strategy.on_daily(history, [], account, 25, False) == []
    assert strategy.liquidating is False


def test_tp_override_mode_no_reduction_below_days():
    """tp_override 模式：未到天数阈值（持有 20 天 < 22 天）不降阈，+5% 维持原 15% 止盈不清。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override")
    cost = _cost(account)
    history = [daily(i, cost * 1.05) for i in range(1, 21)]
    assert strategy.on_daily(history, [], account, 20, False) == []
    assert strategy.liquidating is False


def test_unarmed_clear_mode_is_default_and_clears_hard():
    """unarmed_clear（默认模式）：持有 ≥22 日未 arm → 硬清（实验 M1，现有行为）。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="unarmed_clear")
    cost = _cost(account)
    # +8% < 15% 激活点 → 未 arm；22 天阈值触发硬二元清仓。
    history = [daily(i, cost * 1.08) for i in range(1, 23)]
    requests = strategy.on_daily(history, [], account, 22, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert "未arm即清" in strategy.close_reason


def test_max_holding_mode_invalid_raises():
    with pytest.raises(ValueError):
        StrategyConfig(max_holding_mode="bogus")


# ---------------------------------------------------------------------------
# 用户本意回归：超期降阈（tp_override）后达到降阈止盈应直接清仓，
# 而不是仍叠加移动止盈（trailing）去追踪。方案A开启时同样如此。
# ---------------------------------------------------------------------------
def test_tp_override_with_trailing_clears_not_arms():
    """超期降阈到 3% 后 +5%（≥3%）：直接清仓（旧超期降阈行为），不 arm 移动止盈。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override", trailing=True)
    cost = _cost(account)
    history = [daily(i, cost * 1.05) for i in range(1, 26)]
    requests = strategy.on_daily(history, [], account, 25, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy.liquidating is True
    assert strategy.trailing_armed is False
    assert "止盈降至3%" in strategy.close_reason


def test_tp_override_with_trailing_waits_below_threshold():
    """超期降阈但浮盈 +2% < 3%：不硬清（方案A开启同口径），等涨到降阈线。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override", trailing=True)
    cost = _cost(account)
    history = [daily(i, cost * 1.02) for i in range(1, 26)]
    assert strategy.on_daily(history, [], account, 25, False) == []
    assert strategy.liquidating is False
    assert strategy.trailing_armed is False


def test_tp_override_armed_winner_keeps_trailing():
    """已 arm 的赢家（>15% 激活）在超期降阈后仍走移动止盈，不被降阈打断。"""
    account = funded_account()
    strategy = _strategy_with_mode(account, mode="tp_override", trailing=True)
    cost = _cost(account)
    # 先涨到 +20% 激活 trailing（trailing_armed 闩锁）。
    strategy.on_daily([daily(1, cost * 1.20)], [], account, 1, False)
    assert strategy.trailing_armed is True
    # 持有到 25 天（超期降阈到 3%），浮盈 +16%（峰值 +20%，回撤 4% < 6%）：继续持有。
    history = [daily(i, cost * 1.16) for i in range(1, 26)]
    requests = strategy.on_daily(history, [], account, 25, False)
    assert not any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy.trailing_armed is True


def test_max_holding_days_out_of_range_raises():
    with pytest.raises(ValueError):
        StrategyConfig(max_holding_days=0)
    with pytest.raises(ValueError):
        StrategyConfig(max_holding_days=251)


# ---------------------------------------------------------------------------
# 改动 3：trailing ATR 自适应（M5）
# ---------------------------------------------------------------------------
def test_trailing_adaptive_low_vol_clamps_to_floor():
    """低波动（小 ATR）：2×ATR/价 < 下限 → 阈值取下限 trailing_drawdown_pct(0.06)。"""
    strategy = LayeredTStrategy(StrategyConfig(slippage_bps=0, volume_participation=1.0,
                                               trailing_atr_adaptive=True,
                                               trailing_drawdown_pct=0.06,
                                               trailing_atr_cap=0.15))
    history = [daily(i, 100.0, high=100.01, low=99.99) for i in range(20)]
    bar = daily(20, 100.0, high=100.01, low=99.99)
    assert strategy._effective_trailing_drawdown(history, bar) == pytest.approx(0.06)


def test_trailing_adaptive_in_band_uses_atr():
    """带内（下限 < 2×ATR/价 < 上限）：阈值 = 2×ATR/价。"""
    strategy = LayeredTStrategy(StrategyConfig(slippage_bps=0, volume_participation=1.0,
                                               trailing_atr_adaptive=True,
                                               trailing_drawdown_pct=0.06,
                                               trailing_atr_cap=0.15))
    # TR=5 → ATR=5，2×5/100 = 0.10（在 [0.06, 0.15] 带内）。
    history = [daily(i, 100.0, high=102.5, low=97.5) for i in range(20)]
    bar = daily(20, 100.0, high=102.5, low=97.5)
    assert strategy._effective_trailing_drawdown(history, bar) == pytest.approx(0.10)


def test_trailing_adaptive_high_vol_clamps_to_cap():
    """高波动（大 ATR）：2×ATR/价 > 上限 → 阈值取上限 trailing_atr_cap(0.15)。"""
    strategy = LayeredTStrategy(StrategyConfig(slippage_bps=0, volume_participation=1.0,
                                               trailing_atr_adaptive=True,
                                               trailing_drawdown_pct=0.06,
                                               trailing_atr_cap=0.15))
    # TR=60 → ATR=60，2×60/100 = 1.2 > 0.15 → clamp 到上限。
    history = [daily(i, 100.0, high=130.0, low=70.0) for i in range(20)]
    bar = daily(20, 100.0, high=130.0, low=70.0)
    assert strategy._effective_trailing_drawdown(history, bar) == pytest.approx(0.15)


def test_trailing_adaptive_disabled_uses_fixed():
    """trailing_atr_adaptive=False：回退固定 trailing_drawdown_pct（旧行为，对照实验）。"""
    strategy = LayeredTStrategy(StrategyConfig(slippage_bps=0, volume_participation=1.0,
                                               trailing_atr_adaptive=False,
                                               trailing_drawdown_pct=0.08,
                                               trailing_atr_cap=0.15))
    history = [daily(i, 100.0, high=130.0, low=70.0) for i in range(20)]
    bar = daily(20, 100.0, high=130.0, low=70.0)
    assert strategy._effective_trailing_drawdown(history, bar) == pytest.approx(0.08)


def test_trailing_close_signal_records_effective_threshold():
    """清仓诊断记录实际生效阈值（ATR 自适应值），便于报告归因。"""
    account = funded_account()
    config = StrategyConfig(slippage_bps=0, volume_participation=1.0,
                            trailing_take_profit_enabled=True, trailing_drawdown_pct=0.06,
                            trailing_atr_adaptive=True, trailing_atr_cap=0.15)
    strategy = LayeredTStrategy(config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    cost = _cost(account)
    assert strategy.on_daily([daily(1, cost * 1.20)], [], account, 1, False) == []  # 激活
    # 单根 bar history → ATR=0 → 回落下限 0.06；抬峰值 +30% 后回落 +20%（回撤 10%）清仓。
    strategy.on_daily([daily(2, cost * 1.30)], [], account, 2, False)
    requests = strategy.on_daily([daily(3, cost * 1.20)], [], account, 3, False)
    assert any(item.side == "SELL" and item.purpose == "PERMANENT" for item in requests)
    assert strategy._close_signal["trailing_drawdown_pct"] == pytest.approx(0.06)


# ---------------------------------------------------------------------------
# domain 校验
# ---------------------------------------------------------------------------
def test_stop_loss_anchor_validation():
    with pytest.raises(ValueError):
        StrategyConfig(stop_loss_anchor="avg")
    with pytest.raises(ValueError):
        StrategyConfig(stop_loss_anchor="")
    assert StrategyConfig(stop_loss_anchor="first_entry").stop_loss_anchor == "first_entry"
    assert StrategyConfig(stop_loss_anchor="avg_cost").stop_loss_anchor == "avg_cost"
    # 老账户/回测缺键 → 走默认 avg_cost（旧行为，向后兼容；first_entry 为 opt-in）。
    assert StrategyConfig.from_dict({}).stop_loss_anchor == "avg_cost"


def test_trailing_atr_cap_validation():
    with pytest.raises(ValueError):
        StrategyConfig(trailing_atr_cap=0.0)
    with pytest.raises(ValueError):
        StrategyConfig(trailing_atr_cap=1.5)
    # cap 必须 > 下限（trailing_drawdown_pct）。
    with pytest.raises(ValueError):
        StrategyConfig(trailing_drawdown_pct=0.06, trailing_atr_cap=0.06)
    with pytest.raises(ValueError):
        StrategyConfig(trailing_drawdown_pct=0.20, trailing_atr_cap=0.15)
    ok = StrategyConfig(trailing_atr_cap=0.15)
    assert ok.trailing_atr_adaptive is True
    assert ok.trailing_atr_cap == pytest.approx(0.15)
    assert StrategyConfig.from_dict({}).trailing_atr_adaptive is True
    assert StrategyConfig.from_dict({}).trailing_atr_cap == pytest.approx(0.15)