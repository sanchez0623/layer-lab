"""任务1：浮盈右侧回撤加仓节流（单轮 ≤3 次 + 相邻交易日不能连加）。

只约束 ADD_SIGNAL_RIGHT_DRAWDOWN（浮盈右侧回撤5%）；A3 浮亏加仓不受这两条闸。
节流从本轮成交记录推导（_round_permanent_buys / _right_drawdown_blocked），
不新增 strategy state 字段（架构原则：单一真相源）。
"""

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, Fill, StrategyConfig
from app.strategy import (
    ADD_SIGNAL_A3,
    ADD_SIGNAL_RIGHT_DRAWDOWN,
    LayeredTStrategy,
    a3_label,
)


DAY0 = datetime(2025, 1, 1)


def daily(day: int, close: float, low: float | None = None, volume: float = 1_000) -> Bar:
    low = low if low is not None else close * 0.95
    return Bar(
        timestamp=DAY0 + timedelta(days=day), symbol="TEST",
        open=close, high=close * 1.02, low=low, close=close,
        volume=volume, amount=close * volume, prev_close=close,
    )


def rd_fill(day: int, *, seq: int) -> Fill:
    """一笔本轮回撤加仓成交（reason = ADD_SIGNAL_RIGHT_DRAWDOWN），成交日 = daily(day) 同一天。"""
    ts = (DAY0 + timedelta(days=day)).replace(hour=14, minute=35)
    return Fill(
        id=f"RD{seq}", order_id=f"O{seq}", symbol="TEST", side="BUY", quantity=1_000,
        price=10.0, amount=10_000.0, commission=1.0, stamp_tax=0.0,
        transfer_fee=0.3, total_fee=1.3, slippage=0.0,
        timestamp=ts.isoformat(), purpose="PERMANENT", cash_flow=-10_001.3,
        reason=ADD_SIGNAL_RIGHT_DRAWDOWN,
    )


def profitable_account(*, seq: int = 1) -> tuple[BrokerAccount, LayeredTStrategy]:
    """构造一个「浮盈」账户（持仓成本 10、现价 ~11 → price_return > 0），序列号 = seq。"""
    account = BrokerAccount(4_000_000, StrategyConfig(slippage_bps=0, volume_participation=1.0))
    account.new_day("2025-01-01")
    account.sequence_index = seq
    position = account.position("TEST")
    position.permanent_qty = 1_000
    position.permanent_cost = 10_000.0
    strategy = LayeredTStrategy(account.config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    return account, strategy


def drawdown_history() -> list[Bar]:
    """浮盈右侧回撤 5% 的日线形态：近期高点 11.0，回撤到 10.4（≥5%），且不破前3日低点。"""
    return [
        daily(1, 10.5, low=10.4),
        daily(2, 10.8, low=10.7),
        daily(3, 11.0, low=10.9),   # recent_high = 11.0
        daily(4, 10.9, low=10.6),
        daily(5, 10.4, low=10.3),   # 回撤 bar：close 10.4 ≤ 11.0×0.95=10.45；low 10.3 ≥ 前3日低点
    ]


def test_count_gate_blocks_fourth_right_drawdown_in_round():
    """单轮第 3 次回撤加仓后，第 4 次被次数闸拦：_right_drawdown_blocked=True、_add_signal 不返回回撤信号。"""
    account, strategy = profitable_account(seq=3)
    # 本轮已有 3 笔回撤加仓（= right_drawdown_max_adds 默认 3）
    account.trades = [rd_fill(2, seq=1), rd_fill(3, seq=2), rd_fill(4, seq=3)]
    history = drawdown_history()
    bar = history[-1]
    # 次数闸：已达 3 次 → 拦
    assert strategy._right_drawdown_blocked(account, bar, history[:-1]) is True
    # 即便价格条件满足，_add_signal 也不再返回回撤信号
    assert strategy._add_signal(history, account) != ADD_SIGNAL_RIGHT_DRAWDOWN


def test_count_gate_allows_below_limit():
    """单轮仅 2 笔回撤加仓、间隔也够 → 不拦（次数闸未触发）。"""
    account, strategy = profitable_account(seq=2)
    account.trades = [rd_fill(2, seq=1), rd_fill(3, seq=2)]
    history = drawdown_history()
    # 当前 bar = daily(5)（01-06），距最近一笔回撤加仓（01-03）≥ 2 交易日 → 放行
    assert strategy._right_drawdown_blocked(account, history[-1], history[:-1]) is False


def test_gap_gate_blocks_adjacent_trading_day():
    """相邻交易日（gap=1 < right_drawdown_gap_days 默认 2）第二次回撤加仓被间隔闸拦。"""
    account, strategy = profitable_account(seq=1)
    # 最近一笔回撤加仓在 daily(4)=01-05；当前 bar = daily(5)=01-06（相邻下一交易日）→ gap=1
    account.trades = [rd_fill(4, seq=1)]
    history = drawdown_history()
    assert strategy._right_drawdown_blocked(account, daily(5, 10.4, low=10.3), history) is True


def test_gap_gate_allows_after_one_full_trading_day():
    """隔 1 个完整交易日（gap=2 = right_drawdown_gap_days）第二次回撤加仓放行。"""
    account, strategy = profitable_account(seq=1)
    account.trades = [rd_fill(4, seq=1)]  # 01-05 成交
    history = drawdown_history()  # 含 01-06（中间那个完整交易日）
    # bar = daily(6)=01-07：gap = (01-05, 01-07] = {01-06, 01-07} = 2 → 放行
    assert strategy._right_drawdown_blocked(account, daily(6, 10.4, low=10.3), history) is False


def test_no_drawdown_add_record_is_not_blocked():
    """本轮无回撤加仓记录 → 不拦（闸仅在已有回撤加仓后生效）。"""
    account, strategy = profitable_account(seq=1)
    account.trades = []
    history = drawdown_history()
    assert strategy._right_drawdown_blocked(account, history[-1], history[:-1]) is False


def test_a3_signal_unaffected_by_throttle():
    """A3 浮亏加仓不受这两条闸影响：即便回撤闸会拦，浮亏场景照常触发 A3。"""
    # 浮亏账户：持仓成本 10、现价 9.x → price_return < 0
    account = BrokerAccount(4_000_000, StrategyConfig(slippage_bps=0, volume_participation=1.0))
    account.new_day("2025-01-01")
    account.sequence_index = 1
    position = account.position("TEST")
    position.permanent_qty = 1_000
    position.permanent_cost = 10_000.0
    strategy = LayeredTStrategy(account.config)
    strategy.last_add_price = 10.0
    strategy.last_add_session = 0
    # 本轮已有一笔回撤加仓（若误套到 A3 会拦）+ 隔日
    account.trades = [rd_fill(5, seq=1)]
    # 阴跌缩量反弹：A3 档1（seq 0-3）只需浮亏 + 缩量 < 5日均量
    closes = [10.0, 9.8, 9.6, 9.4, 9.2, 9.3]
    history = [
        daily(i, close, low=close * 0.99, volume=1_000 if i < 5 else 700)
        for i, close in enumerate(closes)
    ]
    signal = strategy._add_signal(history, account)
    assert signal.startswith(ADD_SIGNAL_A3)
    assert signal == a3_label(0)


@pytest.mark.parametrize(
    "field", ["right_drawdown_max_adds", "right_drawdown_gap_days"],
)
def test_invalid_throttle_config_raises(field):
    """right_drawdown_max_adds / right_drawdown_gap_days < 1 时 StrategyConfig 抛 ValueError。"""
    with pytest.raises(ValueError):
        StrategyConfig(**{field: 0})
    with pytest.raises(ValueError):
        StrategyConfig(**{field: -1})