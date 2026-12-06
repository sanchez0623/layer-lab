"""任务3：尾盘 14:30 加仓的「当日量」改用 risk_volume_caliber 折算口径。

旧行为：``_tail_add_requests`` 用 ``_today_daily_bar``（默认 cumulative）把 14:30 累计量
（≈全天 88%）直与前 5 日**全天**均量比 → 系统性偏松。
新行为：传 ``volume_caliber=config.risk_volume_caliber``（默认 annualized、可切 debiased），
把累计量折回全天量当量再比 → 变严（这正是需求意图）。``cumulative`` 档仍可选（回滚用）。
"""

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.strategy import INTRADAY_BARS_PER_DAY, _VOLUME_CUM_FRACTION, LayeredTStrategy

SYM = "sz.301205"  # 创业板：min_qty=100, step=100
BASE_DAY = datetime(2026, 11, 4, 15, 0)
TODAY = datetime(2026, 11, 10)


def _daily(ts: datetime, close: float, high: float, low: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=high, low=low,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        turnover_rate=None, prev_close=close,
    )


def _m5(ts: datetime, close: float, volume: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=close * 1.005, low=close * 0.995,
        close=close, volume=volume, amount=close * volume, timeframe="5m",
        turnover_rate=None, prev_close=close,
    )


def _history() -> list[Bar]:
    """近 5 日日线：今日合成日线 close≈107 落在 recent_high(115)×0.95 之下、不破前3日低点
    → 浮盈右侧回撤加仓价格路径可触发（复用 test_tail_add_amount_scale 已验证形态）。"""
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (103, 106, 99)]
    return [_daily(BASE_DAY + timedelta(days=i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]


def _account_with_base(cfg: StrategyConfig) -> BrokerAccount:
    """真实 broker 成交建 600 股底仓（正确置 permanent_cost / seq=1）。"""
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="t")
    acct.sequence_index = 1
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=600, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    return acct


def _today_recent(decision_bar: Bar, count: int = 33, volume: float = 20_000) -> list[Bar]:
    """当日已收盘 5 分钟序列（含决策 bar）：09:35 起逐根 +5min，末尾为决策 bar。"""
    start = TODAY.replace(hour=9, minute=35)
    bars = [_m5(start + timedelta(minutes=5 * k), 107.0, volume) for k in range(count - 1)]
    bars.append(decision_bar)
    return bars


def _synthesized_today_volume(cfg: StrategyConfig) -> float:
    """跑 _tail_add_requests，用 spy 捕获喂给 _add_signal 的合成今日日线 volume。"""
    strat = LayeredTStrategy(cfg)
    acct = _account_with_base(cfg)
    hist = _history()
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    decision_bar = _m5(TODAY.replace(hour=14, minute=35), 107.0, 20_000)  # 尾盘窗口 14:30–14:50
    recent = _today_recent(decision_bar)

    seen: dict = {}
    orig = strat._add_signal

    def spy(history, account):
        seen["today_volume"] = history[-1].volume
        return ""  # 只捕获合成 bar，不真正发单

    strat._add_signal = spy  # type: ignore[method-assign]
    strat._tail_add_requests(hist, recent, decision_bar, acct, session_index=200)
    assert "today_volume" in seen, "应已走到 _add_signal 并合成今日日线"
    return seen["today_volume"]


def _cumulative_volume(decision_bar_volume: float = 20_000, count: int = 33) -> float:
    return decision_bar_volume * count


def test_tail_add_today_volume_annualized_is_full_day_equivalent():
    """annualized（默认）：14:30 累计量折回全天量当量 = 累计 × 48/已过根数。"""
    cfg = StrategyConfig(risk_volume_caliber="annualized")
    cum = _cumulative_volume(20_000, 33)  # 660_000
    elapsed = 33
    annualized = _synthesized_today_volume(cfg)
    assert annualized == pytest.approx(cum * INTRADAY_BARS_PER_DAY / elapsed)  # 960_000
    assert annualized > cum  # 折回全天量，大于 14:30 累计量


def test_tail_add_today_volume_debiased_is_full_day_equivalent():
    """debiased：用 _VOLUME_CUM_FRACTION 去偏折回全天量，同样 > 累计量。"""
    cfg = StrategyConfig(risk_volume_caliber="debiased")
    cum = _cumulative_volume(20_000, 33)
    elapsed = 33
    debiased = _synthesized_today_volume(cfg)
    fraction = _VOLUME_CUM_FRACTION[min(max(elapsed, 1), INTRADAY_BARS_PER_DAY) - 1]
    assert debiased == pytest.approx(cum / max(fraction, 1e-9))
    assert debiased > cum


def test_tail_add_today_volume_cumulative_is_rollback():
    """cumulative（回滚档）：不折算，today volume = 14:30 累计量（旧行为）。"""
    cfg = StrategyConfig(risk_volume_caliber="cumulative")
    cum = _cumulative_volume(20_000, 33)
    assert _synthesized_today_volume(cfg) == pytest.approx(cum)


def test_caliber_changes_tail_add_volume_result():
    """annualized / debiased 折算结果与 cumulative 不同（折算确实生效，非恒等）。"""
    cum = _cumulative_volume(20_000, 33)
    annualized = _synthesized_today_volume(StrategyConfig(risk_volume_caliber="annualized"))
    debiased = _synthesized_today_volume(StrategyConfig(risk_volume_caliber="debiased"))
    cumulative = _synthesized_today_volume(StrategyConfig(risk_volume_caliber="cumulative"))
    assert cumulative == pytest.approx(cum)
    assert annualized != pytest.approx(cumulative)
    assert debiased != pytest.approx(cumulative)
    # 三条口径互不相同（debiased 用实测分布，annualized 用线性年化）。
    assert len({round(annualized), round(debiased), round(cumulative)}) == 3