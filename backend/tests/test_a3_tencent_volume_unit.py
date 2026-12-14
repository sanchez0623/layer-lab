"""A3 浮亏加仓 × 腾讯个股成交量单位回归。

2026-12-14 根因链：
- 腾讯个股 volume 已是股，旧入口错误 ×100；
- A3 的缩量条件 `bar.volume < 前5日均量` 因此恒假；
- 切回 cumulative 口径也救不了，因为量纲已经先错了 100 倍。

本测试用真实 `_tencent_volume_to_shares` 输出喂 `_add_signal`：
- 归一化后（原始股量 1,296）A3 触发；
- 旧错误结果（×100 → 129,600）A3 不触发。
"""

from datetime import datetime, timedelta

import pytest

import app.market as market_module
from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.strategy import ADD_SIGNAL_A3, LayeredTStrategy, a3_label


SYMBOL = "sh.688220"
RAW_VOLUME = 1_296.0
WRONG_SCALED_VOLUME = RAW_VOLUME * 100
PRICES = [100.0, 98.0, 96.0, 94.0, 92.0, 90.0]
HISTORY_VOLUMES = [2_000.0, 2_100.0, 2_050.0, 1_980.0, 2_020.0]


def _bar(day: int, close: float, volume: float) -> Bar:
    low = close * 0.98
    return Bar(
        timestamp=datetime(2026, 12, 1, 15, 0) + timedelta(days=day),
        symbol=SYMBOL, open=close * 1.01, high=close * 1.02, low=low,
        close=close, volume=volume, amount=close * volume,
        timeframe="daily", prev_close=None,
    )


def _account() -> BrokerAccount:
    account = BrokerAccount(4_000_000, StrategyConfig(slippage_bps=0, volume_participation=1.0))
    account.new_day("2026-11-30")
    account.submit(OrderRequest(
        symbol=SYMBOL, side="BUY", quantity=1_000,
        execution_mode="NEXT_BAR", purpose="PERMANENT",
    ))
    account.process_bar(_bar(-1, 105.0, 1_200.0))
    account.new_day("2026-12-01")
    account.sequence_index = 1
    return account


def _history(last_volume: float) -> list[Bar]:
    bars = [_bar(i, close, volume) for i, (close, volume) in enumerate(
        zip(PRICES[:5], HISTORY_VOLUMES)
    )]
    bars.append(_bar(5, PRICES[-1], last_volume))
    return bars


def test_a3_triggers_with_tencent_stock_volume_normalized_to_shares():
    """个股 volume 归一为股后，A3 缩量条件成立。"""
    normalized = market_module._tencent_volume_to_shares(SYMBOL, RAW_VOLUME)
    assert normalized == pytest.approx(RAW_VOLUME)

    account = _account()
    strategy = LayeredTStrategy(account.config)
    strategy.last_add_price = 105.0
    strategy.had_new_low = True

    signal = strategy._add_signal(_history(normalized), account)
    assert signal == a3_label(0)
    assert signal.startswith(ADD_SIGNAL_A3)


def test_a3_blocked_by_old_wrong_stock_volume_scaling():
    """旧错误 ×100 让当前量远大于前5日均量，A3 恒假。"""
    account = _account()
    strategy = LayeredTStrategy(account.config)
    strategy.last_add_price = 105.0
    strategy.had_new_low = True

    assert strategy._add_signal(_history(WRONG_SCALED_VOLUME), account) == ""


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
