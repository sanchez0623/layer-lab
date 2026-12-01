"""做T每日次数可配置（t_daily_count）的回归测试。

背景：做T从「每日 1 次（bool t_traded_today）」升级为「每日可配置上限
（int t_traded_today_count，默认 1 = 旧行为，可放大到每天多次）」。_t_eligible 以
「当日已成交回合 >= t_daily_count」拦截；T BUY 成交时 +1、T SELL 成交时复位
t_order_submitted（释放入场闩锁），每回合需先平掉上一回合 T 仓才能再开。

覆盖：
1. 默认 t_daily_count=1（旧行为每日一次）：第 1 次准入通过（count=0），T BUY 成交后
   count=1，当日已达上限 → 不再准入。
2. t_daily_count=2 允许第二次：T BUY 成交（count=1）后不因计数拦截；T SELL 成交
   释放 t_order_submitted 闩锁后可再准入（开第二回合）。
3. 达到上限后不再允许：count=2 且 t_daily_count=2 → _t_eligible 恒 False。
4. t_order_submitted 复位：T BUY 成交置 True，T SELL 成交复位 False（闩锁开合）。
5. 配置校验：t_daily_count=0 / 21 抛 ValueError；5 正常构造。
6. on_intraday 全流程：能触发做T BUY 入场的 5 分钟 bar → T BUY 委托；完整回合
   （BUY fill → 涨到目标价 → SELL fill → 再次准入）验证计数与闩锁联动。
"""

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, Fill, Position, StrategyConfig
from app.strategy import LayeredTStrategy

SYM = "sz.301205"  # 创业板：min_qty=100 / step=100


def _daily(ts: datetime, close: float) -> Bar:
    """日线：振幅约 6%（满足做T ≥4% 门槛），换手率缺失（模拟 quan 源）。"""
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
    """5 根日线，涨跌交替避免单边下跌过滤；末根 close=100 便于股数折算。"""
    base = datetime(2026, 11, 2, 15, 0)
    closes = [98.0, 100.5, 99.0, 101.0, 100.0]
    return [_daily(base + timedelta(days=i), c) for i, c in enumerate(closes)]


def _funded(t_daily_count: int = 1) -> tuple[BrokerAccount, LayeredTStrategy, list[Bar]]:
    """建满底仓（今日可卖充足）+ 现金充裕的账户与做T用的日线历史。

    sequence_index=5 ≥ t_min_base_entries(1)，满足做T准入的底仓笔数门槛；
    position.t_qty=0（未持有T仓）。t_daily_count 可指定。
    """
    cfg = StrategyConfig(t_daily_count=t_daily_count)
    acct = BrokerAccount(initial_cash=2_000_000.0, config=cfg, name="t")
    acct.sequence_index = 5
    acct.positions[SYM] = Position(
        symbol=SYM, permanent_qty=6_000, permanent_cost=600_000.0, last_price=100.0,
    )
    return acct, LayeredTStrategy(cfg), _history()


def _t_buy_bar(minute: int = 40) -> Bar:
    """做T开仓时段（09:35–14:00）内的 5 分钟 bar，close=100。"""
    return _m5(datetime(2026, 11, 10, 10, minute), 100.0)


def _t_fill(side: str, price: float = 100.0, quantity: int = 1_000) -> Fill:
    """构造一笔做T成交（purpose=T），用于直接驱动 on_fill。"""
    return Fill(
        id=f"TF-{side}", order_id="OT1", symbol=SYM, side=side,
        quantity=quantity, price=price, amount=price * quantity,
        commission=1.0, stamp_tax=0.0, transfer_fee=0.3, total_fee=1.3,
        slippage=1.0, timestamp="2026-11-10T10:40:00", purpose="T",
        cash_flow=-price * quantity if side == "BUY" else price * quantity,
    )


# _t_eligible 准入参数：显式传「当日至今累计」振幅/换手，与 test_t_eligible_cumulative_intraday
# 同口径——振幅 5% ≥ t_min_amplitude(0.035)、换手 0.08 落 [0.03,0.12]、bar 有 bid/ask 价差、
# volume≥100、sequence_index≥t_min_base_entries，确保 _t_eligible 唯一被测的是 t_daily_count 门。
def _eligible(acct, strat, hist, bar=None) -> bool:
    return strat._t_eligible(
        history=hist, bar=bar or _t_buy_bar(), account=acct,
        daily_amplitude=0.05, daily_turnover_rate=0.08,
    )


def test_t_daily_count_default_1_once_per_day():
    """默认 t_daily_count=1（旧行为）：第 1 次准入，T BUY 后 count=1 达上限。"""
    acct, strat, hist = _funded()  # t_daily_count=1
    assert strat.t_traded_today_count == 0
    # 第 1 次：count=0 < 1 → 准入
    assert _eligible(acct, strat, hist) is True
    # T BUY 成交 → count=1
    strat.on_fill(_t_fill("BUY"), 0)
    assert strat.t_traded_today_count == 1
    # 当日已达上限（1 >= 1）。先释放「回合平仓」闩锁与 T 仓，单独验证 count 门，
    # 证明挡住再入场的不是 t_order_submitted，而是计数上限。
    strat.t_order_submitted = False
    acct.position(SYM).t_qty = 0
    assert _eligible(acct, strat, hist) is False


def test_t_daily_count_2_allows_second_round():
    """t_daily_count=2：T BUY（count=1）后不因计数拦截；T SELL 释放闩锁后可开第二回合。

    注意：T BUY 成交后 t_order_submitted 闩锁会挡住**回合未平**时的再入场（这是设计上
    的互斥——需先平掉上一回合 T 仓），所以「count=1 不拦截」在回合平仓（T SELL）后验证。
    """
    acct, strat, hist = _funded(t_daily_count=2)
    bar = _t_buy_bar()
    # 第 0 回合：准入
    assert _eligible(acct, strat, hist) is True
    # T BUY 成交 → count=1，t_order_submitted 上锁（回合未平，无法立即再开）
    strat.on_fill(_t_fill("BUY"), 0)
    assert strat.t_traded_today_count == 1
    assert strat.t_order_submitted is True
    # 回合未平（t_order_submitted=True）：即使 count=1 < 2 也暂不能准入（闩锁互斥）。
    # 这证明挡住的是闩锁而非计数上限——count=1 本身并未达到 t_daily_count=2。
    assert _eligible(acct, strat, hist) is False
    # T SELL 成交 → 释放 t_order_submitted；T 仓归零（broker 撮合后）
    strat.on_fill(_t_fill("SELL"), 0)
    acct.position(SYM).t_qty = 0
    assert strat.t_order_submitted is False
    # count=1 < 2 → 可开第二回合
    assert _eligible(acct, strat, hist) is True


def test_t_daily_count_reached_cap_blocks_entry():
    """count 已达上限（count=t_daily_count=2）→ _t_eligible 恒 False。"""
    acct, strat, hist = _funded(t_daily_count=2)
    strat.t_traded_today_count = 2
    strat.t_order_submitted = False
    assert _eligible(acct, strat, hist) is False


def test_t_order_submitted_reset_on_sell_and_set_on_buy():
    """T BUY 成交置 t_order_submitted=True；T SELL 成交复位 False（闩锁开合）。"""
    acct, strat, hist = _funded()
    assert strat.t_order_submitted is False
    assert strat.t_exit_submitted is False
    strat.on_fill(_t_fill("BUY"), 0)
    assert strat.t_order_submitted is True
    assert strat.t_exit_submitted is False  # T BUY 成交复位退出标记
    strat.on_fill(_t_fill("SELL"), 0)
    assert strat.t_order_submitted is False
    assert strat.t_exit_submitted is True  # T SELL 成交置退出标记


def test_t_daily_count_validation():
    """t_daily_count 必须在 1~20：0 / 21 抛 ValueError，5 正常构造。"""
    with pytest.raises(ValueError):
        StrategyConfig(t_daily_count=0)
    with pytest.raises(ValueError):
        StrategyConfig(t_daily_count=21)
    ok = StrategyConfig(t_daily_count=5)
    assert ok.t_daily_count == 5


def test_on_intraday_full_round_with_daily_count_2():
    """on_intraday 全流程：T BUY 入场 → count+1 → 涨到目标价 T SELL → 第二回合可再准入。"""
    acct, strat, hist = _funded(t_daily_count=2)
    strat.start_day(True)
    bar = _t_buy_bar()  # 10:40，做T开仓时段
    requests = strat.on_intraday(hist, [bar], bar, acct, live_turnover=0.08)
    assert len(requests) == 1
    assert requests[0].purpose == "T" and requests[0].side == "BUY"
    buy_qty = requests[0].quantity

    # 模拟 T BUY 成交：策略计数 +1、闩锁上锁；账户建立 T 仓
    strat.on_fill(_t_fill("BUY", price=100.0, quantity=buy_qty), 0)
    assert strat.t_traded_today_count == 1
    assert strat.t_order_submitted is True
    pos = acct.position(SYM)
    pos.t_qty = buy_qty
    pos.t_cost = buy_qty * 100.0
    pos.today_t_buy_qty = buy_qty

    # 涨到净利目标价 → T SELL（reason=T净利止盈）
    target = 100.0 * (1 + strat.config.t_target_net_spread + strat._t_roundtrip_cost())
    up_bar = _m5(datetime(2026, 11, 10, 10, 45), round(target, 2) + 0.1)
    sells = strat.on_intraday(hist, [up_bar], up_bar, acct, live_turnover=0.08)
    assert len(sells) == 1
    assert sells[0].purpose == "T" and sells[0].side == "SELL"
    assert sells[0].reason == "T净利止盈"
    assert sells[0].quantity == buy_qty

    # T SELL 成交：释放闩锁、T 仓归零，count 保持 1（不再 +1）
    strat.on_fill(_t_fill("SELL", price=round(target, 2) + 0.1, quantity=buy_qty), 0)
    pos.t_qty = 0
    pos.t_cost = 0.0
    pos.today_t_buy_qty = 0
    assert strat.t_order_submitted is False
    assert strat.t_exit_submitted is True
    assert strat.t_traded_today_count == 1

    # count=1 < 2 → 第二回合可再准入
    assert _eligible(acct, strat, hist) is True
