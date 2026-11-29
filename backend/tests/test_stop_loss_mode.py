"""止损模式下拉（fixed / ATR 自适应）单测：domain 校验 + strategy._effective_stop_loss。

覆盖：
1. ``stop_loss_mode`` 取值校验（fixed/atr 之外 400）+ ATR 三参数（mult/floor/cap）校验。
2. ``_effective_stop_loss`` 两模式：fixed=固定 stop_loss_pct；atr=-clamp(floor, mult×ATR/价, cap)。
3. clamp 边界：高波动（大 ATR）→ cap；低波动（小 ATR）→ floor；ATR=0 / 价格 ≤0 → -floor。
4. 硬止损判定走生效阈值：atr 模式下 close_reason 用实际生效幅度。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, StrategyConfig
from app.strategy import LayeredTStrategy

SYM = "sz.301205"  # 创业板
BASE = datetime(2026, 11, 4, 15, 0)


def _daily(i: int, close: float, high: float, low: float) -> Bar:
    ts = BASE + timedelta(days=i)
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=high, low=low,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        turnover_rate=None, prev_close=close,
    )


# ---------------------------------------------------------------------------
# domain 校验
# ---------------------------------------------------------------------------

def test_stop_loss_mode_validation():
    """stop_loss_mode 只允许 fixed/atr；非法值 ValueError。"""
    assert StrategyConfig(stop_loss_mode="fixed").stop_loss_mode == "fixed"
    assert StrategyConfig(stop_loss_mode="atr").stop_loss_mode == "atr"
    for bad in ("ATR", "trailing", "", "adaptive"):
        with pytest.raises(ValueError):
            StrategyConfig(stop_loss_mode=bad)


def test_stop_loss_atr_params_validation():
    """ATR 三参数：mult 须正；floor/cap 须在 (0,1] 且 floor <= cap。"""
    with pytest.raises(ValueError):
        StrategyConfig(stop_loss_mode="atr", stop_loss_atr_mult=0.0)
    with pytest.raises(ValueError):
        StrategyConfig(stop_loss_mode="atr", stop_loss_atr_mult=-1.0)
    for bad in (0.0, -0.1, 1.1):
        with pytest.raises(ValueError):
            StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=bad)
        with pytest.raises(ValueError):
            StrategyConfig(stop_loss_mode="atr", stop_loss_atr_cap=bad)
    # floor > cap → clamp 区间为空，源头拦下
    with pytest.raises(ValueError):
        StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.30, stop_loss_atr_cap=0.25)
    # 合法：floor == cap（退化为固定幅度）
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.2, stop_loss_atr_cap=0.2)
    assert cfg.stop_loss_atr_floor == cfg.stop_loss_atr_cap


# ---------------------------------------------------------------------------
# _effective_stop_loss 两模式 + clamp 边界
# ---------------------------------------------------------------------------

def _high_vol_history() -> list[Bar]:
    """ATR=10 的等幅震荡（high-low=10），价格 100 → 2×ATR/价 = 0.20，落在 [0.10, 0.25] 内。"""
    return [_daily(i, 100.0, 105.0, 95.0) for i in range(20)]


def _extreme_vol_history() -> list[Bar]:
    """ATR=30 的剧烈震荡（high-low=30），价格 100 → 2×ATR/价 = 0.60 > cap → 触顶。"""
    return [_daily(i, 100.0, 115.0, 85.0) for i in range(20)]


def _low_vol_history() -> list[Bar]:
    """ATR=1 的窄幅震荡（high-low=1），价格 100 → 2×ATR/价 = 0.02 < floor → 取 floor。"""
    return [_daily(i, 100.0, 100.5, 99.5) for i in range(20)]


def test_effective_stop_loss_fixed_mode():
    """fixed 模式：恒返回 stop_loss_pct（负数），与 ATR 无关。"""
    bar = _daily(20, 100.0, 101.0, 99.0)
    cfg = StrategyConfig(stop_loss_mode="fixed", stop_loss_pct=-0.10)
    strat = LayeredTStrategy(cfg)
    assert strat._effective_stop_loss(_high_vol_history(), bar) == pytest.approx(-0.10)
    assert strat._effective_stop_loss(_low_vol_history(), bar) == pytest.approx(-0.10)
    # 默认 fixed + stop_loss_pct=0 → 0（关闭，向后兼容）
    assert LayeredTStrategy(StrategyConfig())._effective_stop_loss(_high_vol_history(), bar) == 0.0


def test_effective_stop_loss_atr_mid_band():
    """atr 模式：2×ATR/价 落在 [floor, cap] 内 → 取该幅度（取负）。ATR=10、价=100 → 0.20。"""
    bar = _daily(20, 100.0, 105.0, 95.0)
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_mult=2.0,
                         stop_loss_atr_floor=0.10, stop_loss_atr_cap=0.25)
    assert LayeredTStrategy(cfg)._effective_stop_loss(_high_vol_history(), bar) == pytest.approx(-0.20)


def test_effective_stop_loss_atr_clamps_to_floor():
    """低波动（小 ATR）→ 幅度触底 floor（收紧止损，抗震荡磨损）。"""
    bar = _daily(20, 100.0, 100.5, 99.5)
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.10, stop_loss_atr_cap=0.25)
    assert LayeredTStrategy(cfg)._effective_stop_loss(_low_vol_history(), bar) == pytest.approx(-0.10)


def test_effective_stop_loss_atr_clamps_to_cap():
    """高波动（大 ATR）→ 幅度封顶 cap（更宽止损，不误杀高波动股）。ATR=30、价=100 → 0.60 触顶 0.25。"""
    bar = _daily(20, 100.0, 115.0, 85.0)
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.10, stop_loss_atr_cap=0.25)
    assert LayeredTStrategy(cfg)._effective_stop_loss(_extreme_vol_history(), bar) == pytest.approx(-0.25)


def test_effective_stop_loss_atr_zero_atr_falls_back_to_floor():
    """ATR=0（历史不足/无波幅）→ 回落 -floor，不崩、不给出 0 止损。"""
    bar = _daily(20, 100.0, 100.0, 100.0)  # 单根、无波幅
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.10, stop_loss_atr_cap=0.25)
    assert LayeredTStrategy(cfg)._effective_stop_loss([], bar) == pytest.approx(-0.10)
    assert LayeredTStrategy(cfg)._effective_stop_loss([bar], bar) == pytest.approx(-0.10)


def test_effective_stop_loss_atr_nonpositive_price_falls_back_to_floor():
    """价格 ≤0（脏数据）→ 回落 -floor。"""
    bar = _daily(20, 0.0, 0.0, 0.0)
    cfg = StrategyConfig(stop_loss_mode="atr", stop_loss_atr_floor=0.10, stop_loss_atr_cap=0.25)
    assert LayeredTStrategy(cfg)._effective_stop_loss(_high_vol_history(), bar) == pytest.approx(-0.10)


# ---------------------------------------------------------------------------
# 硬止损判定走生效阈值
# ---------------------------------------------------------------------------

def _account_with_long_position(cfg: StrategyConfig, entry: float = 100.0) -> BrokerAccount:
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="t")
    acct.sequence_index = 1
    pos = acct.position(SYM)
    pos.permanent_qty = 600
    pos.permanent_cost = 600 * entry
    pos.last_price = entry
    return acct


def test_hard_stop_atr_mode_triggers_with_effective_magnitude():
    """atr 模式：浮亏跌破 ATR 自适应阈值即清仓，close_reason 用实际生效幅度。

    on_daily 以 history[-1] 为决策 bar，故把暴跌 bar 追加到 history 末尾。
    """
    hist = [_daily(i, 100.0, 105.0, 95.0) for i in range(19)]
    bar = _daily(19, 60.0, 62.0, 58.0)  # 暴跌：price_return=-40%
    hist.append(bar)
    cfg = StrategyConfig(stop_loss_mode="atr", slippage_bps=0, volume_participation=1.0)
    acct = _account_with_long_position(cfg)
    strat = LayeredTStrategy(cfg)
    strat.round_entry_date = hist[0].date
    effective_stop = strat._effective_stop_loss(hist, bar)
    assert effective_stop < 0
    assert -0.40 <= effective_stop  # 浮亏 -40% 已跌破生效阈值（幅度 ≤40%）
    orders = strat.on_daily(hist, [], acct, session_index=100, has_intraday=False)
    assert orders, "ATR 自适应止损应触发清仓"
    assert strat.close_reason == f"止损{abs(effective_stop) * 100:.0f}%"


def test_hard_stop_fixed_mode_unchanged():
    """fixed 模式回归护栏：-10% 止损、浮亏 -12% 触发，reason=止损10%。"""
    hist = [_daily(i, 100.0, 101.0, 99.0) for i in range(19)]
    bar = _daily(19, 88.0, 90.0, 86.0)  # 浮亏 -12%
    hist.append(bar)
    cfg = StrategyConfig(stop_loss_mode="fixed", stop_loss_pct=-0.10,
                         slippage_bps=0, volume_participation=1.0)
    acct = _account_with_long_position(cfg)
    strat = LayeredTStrategy(cfg)
    strat.round_entry_date = hist[0].date
    orders = strat.on_daily(hist, [], acct, session_index=100, has_intraday=False)
    assert orders
    assert strat.close_reason == "止损10%"
