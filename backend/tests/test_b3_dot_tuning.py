"""B3 做T参数化调优的回归测试（纯参数调整 + 补缺失字段）。

覆盖 7 个待优化参数的默认值、config 可覆盖、strategy 正确读取：
1. t_stop_loss_pct（新增，默认 -0.015 = -1.5%）：T 腿硬止损，浮亏到线即平。
2. t_target_net_spread（默认 0.03 → 0.012 = 1.2%）：T 净利止盈目标价差。
3. t_exit_cutoff_day（默认 T+1）：T 退出截止日，不强撑到 T+2+。
4. t_min_base_entries（默认 1 → 3）：当日已有 ≥3 笔底仓买入才允许做T。
5. t_min_amplitude（默认 0.04 → 0.035 = 3.5%）：日内振幅门槛。
6. t_entry_start（新增，默认 11:00）：做T入场窗口下限，避开开盘高波动。
7. t_deep_drop_pct（默认 0.10 → None 禁用）：移除「深跌加仓/恐慌做T」旁路。

资金/规则判定改动，按 AGENTS.md 铁律补 pytest。
"""
from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, Position, StrategyConfig
from app.strategy import LayeredTStrategy

SYM = "sz.301205"  # 创业板：min_qty=100 / step=100


def _daily(ts: datetime, close: float) -> Bar:
    """日线：振幅约 6%（满足做T振幅门槛），换手率缺失。"""
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=close * 1.03, low=close * 0.97,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        prev_close=close,
    )


def _m5(ts: datetime, close: float) -> Bar:
    """5 分钟 bar：带盘口（做T准入需要 bid/ask）。"""
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=close * 1.01, low=close * 0.99,
        close=close, volume=500_000, amount=close * 500_000, timeframe="5m",
        prev_close=close, bid=close - 0.01, ask=close + 0.01,
    )


def _history() -> list[Bar]:
    base = datetime(2026, 11, 2, 15, 0)
    closes = [98.0, 100.5, 99.0, 101.0, 100.0]
    return [_daily(base + timedelta(days=i), c) for i, c in enumerate(closes)]


def _account(sequence_index: int = 5) -> BrokerAccount:
    acct = BrokerAccount(initial_cash=2_000_000.0, config=StrategyConfig(), name="t")
    acct.sequence_index = sequence_index
    acct.positions[SYM] = Position(
        symbol=SYM, permanent_qty=6_000, permanent_cost=600_000.0, last_price=100.0,
    )
    return acct


def _t_position_account(*, t_qty: int = 1_000, t_cost: float = 100_000.0,
                        today_t_qty: int = 1_000) -> BrokerAccount:
    """已有 T 仓（均价 100）+ 充足可卖底仓；today_t_qty=t_qty 为当日新建仓（T0）。"""
    acct = _account()
    pos = acct.positions[SYM]
    pos.t_qty = t_qty
    pos.t_cost = t_cost
    pos.today_t_buy_qty = today_t_qty
    return acct


# ---- 1. t_stop_loss_pct（T 腿硬止损 -1.5%）--------------------------------

def test_t_stop_loss_triggers_on_drawdown():
    """T 仓浮亏 ≤ -1.5%（均价100 → close 98 = -2%）→ 立即发 SELL，止损优先。"""
    acct = _t_position_account()
    acct.config = StrategyConfig(t_stop_loss_pct=-0.015)
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 10, 40), 98.0)  # 未到净利止盈目标、未到尾盘截止
    requests = strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08)
    assert len(requests) == 1
    assert requests[0].side == "SELL" and requests[0].purpose == "T"
    assert requests[0].reason == "T止损1.5%"
    assert strat.t_exit_submitted is True


def test_t_stop_loss_disabled_when_zero():
    """t_stop_loss_pct=0 关闭：同样的浮亏 bar 不发止损单（回落到旧行为）。"""
    acct = _t_position_account()
    acct.config = StrategyConfig(t_stop_loss_pct=0.0)
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 10, 40), 98.0)
    assert strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08) == []


def test_t_stop_loss_not_hit_when_above_threshold():
    """浮亏未到 -1.5%（close 99 = -1%）→ 不止损。"""
    acct = _t_position_account()
    acct.config = StrategyConfig(t_stop_loss_pct=-0.015)
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 10, 40), 99.0)
    assert strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08) == []


def test_t_stop_loss_validation():
    """正值（非 0/负）→ ValueError。"""
    with pytest.raises(ValueError):
        StrategyConfig(t_stop_loss_pct=0.01)


# ---- 6. t_entry_start（入场窗口下限 11:00）--------------------------------

def test_t_entry_blocked_before_1100():
    """显式设 t_entry_start="11:00"：10:30 即使准入通过也不发做T买入单。"""
    acct = _account(sequence_index=5)
    acct.config = StrategyConfig(t_entry_start="11:00")
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 10, 30), 100.0)
    assert strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08) == []


def test_t_entry_allowed_after_1100():
    """11:05 准入通过 → 发做T买入单。"""
    acct = _account(sequence_index=5)
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 11, 5), 100.0)
    requests = strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08)
    assert len(requests) == 1 and requests[0].purpose == "T"
    assert requests[0].side == "BUY"


def test_t_entry_start_configurable():
    """t_entry_start 设 09:35 → 恢复上午追跌窗口（向后兼容开关）。"""
    acct = _account(sequence_index=5)
    acct.config = StrategyConfig(t_entry_start="09:35")
    strat = LayeredTStrategy(acct.config)
    strat.start_day(True)
    bar = _m5(datetime(2026, 11, 10, 10, 30), 100.0)
    requests = strat.on_intraday(_history(), [bar], bar, acct, live_turnover=0.08)
    assert len(requests) == 1 and requests[0].purpose == "T"


def test_t_entry_start_validation():
    with pytest.raises(ValueError):
        StrategyConfig(t_entry_start="25:00")


# ---- 4/5/7. t_min_base_entries / t_min_amplitude / t_deep_drop_pct 门槛 ----

def _eligible_kwargs():
    return {"live_turnover": 0.08}


def test_t_min_base_entries_default_3_gates_entry():
    """默认 t_min_base_entries=3：sequence_index<3 不准入，≥3 准入（深跌旁路已禁用）。"""
    cfg = StrategyConfig()
    assert cfg.t_min_base_entries == 3
    strat = LayeredTStrategy(cfg)
    bar = _m5(datetime(2026, 11, 10, 11, 5), 100.0)
    hist = _history()
    below = _account(sequence_index=2)
    assert strat._t_eligible(hist, bar, below, **_eligible_kwargs()) is False
    at = _account(sequence_index=3)
    assert strat._t_eligible(hist, bar, at, **_eligible_kwargs()) is True


def test_t_min_amplitude_default_035():
    """默认 t_min_amplitude=0.035；且 config 可覆盖（低振幅被门槛挡下）。"""
    cfg = StrategyConfig()
    assert cfg.t_min_amplitude == 0.035
    bar = _m5(datetime(2026, 11, 10, 11, 5), 100.0)
    hist = _history()
    # 显式传入当日振幅 3%（低于 3.5% 门槛）→ 不准入
    strat = LayeredTStrategy(cfg)
    acct = _account(sequence_index=5)
    assert strat._t_eligible(hist, bar, acct, daily_amplitude=0.03,
                             live_turnover=0.08) is False
    # 振幅 4%（≥ 门槛）→ 准入
    assert strat._t_eligible(hist, bar, acct, daily_amplitude=0.04,
                             live_turnover=0.08) is True


def test_t_deep_drop_pct_disabled_when_set_to_none():
    """显式设 t_deep_drop_pct=None（禁用深跌旁路）：深跌 bar 不再绕过底仓笔数门槛。"""
    cfg = StrategyConfig(t_deep_drop_pct=None)
    assert cfg.t_deep_drop_pct is None
    strat = LayeredTStrategy(cfg)
    # sequence_index=1（<3），即使当日深跌 -12% 也不准入（旁路已关）
    acct = _account(sequence_index=1)
    deep = _m5(datetime(2026, 11, 10, 11, 5), 88.0)  # prev_close=100 → -12%
    assert strat._t_eligible(_history(), deep, acct, **_eligible_kwargs()) is False


# ---- 2/3. t_target_net_spread / t_exit_cutoff_day 默认值与可覆盖 -----------

def test_t_target_net_spread_default_and_override():
    """默认 1.2%；net target = 均价×(1+净目标+往返成本)，覆盖后目标价随之变化。"""
    cfg = StrategyConfig()
    assert cfg.t_target_net_spread == 0.012
    strat = LayeredTStrategy(cfg)
    base = 100.0 * (1 + cfg.t_target_net_spread + strat._t_roundtrip_cost())
    cfg2 = StrategyConfig(t_target_net_spread=0.05)
    strat2 = LayeredTStrategy(cfg2)
    higher = 100.0 * (1 + cfg2.t_target_net_spread + strat2._t_roundtrip_cost())
    assert higher > base


def test_t_exit_cutoff_day_default_t1():
    """默认 t_exit_cutoff_day=T+1，且仅接受 T+0/T+1（校验）。"""
    assert StrategyConfig().t_exit_cutoff_day == "T+1"
    with pytest.raises(ValueError):
        StrategyConfig(t_exit_cutoff_day="T+2")


def test_new_fields_roundtrip_via_from_dict():
    """7 个字段均可经 from_dict 覆盖（可视化/快照可配置）。"""
    payload = {
        "t_stop_loss_pct": -0.02, "t_target_net_spread": 0.015,
        "t_exit_cutoff_day": "T+0", "t_min_base_entries": 5,
        "t_min_amplitude": 0.05, "t_entry_start": "10:00",
        "t_deep_drop_pct": None,
    }
    cfg = StrategyConfig.from_dict(payload)
    assert cfg.t_stop_loss_pct == -0.02
    assert cfg.t_target_net_spread == 0.015
    assert cfg.t_exit_cutoff_day == "T+0"
    assert cfg.t_min_base_entries == 5
    assert cfg.t_min_amplitude == 0.05
    assert cfg.t_entry_start == "10:00"
    assert cfg.t_deep_drop_pct is None