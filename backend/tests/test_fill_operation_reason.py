"""成交明细「操作原因」单测：委托的 reason 传递到成交记录并在序列化中保留。

口径：撮合产生的每笔成交（Fill）带上其对应委托（Order）的 reason
（建仓 / 整体止盈 / 止损X% / T止盈 / 最大持仓N日强平 …），
前端成交明细据此展示「操作原因」列。旧报告成交行无该字段，须能优雅反序列化为空串。
"""

from datetime import datetime

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig


def make_bar(day: int, price: float = 10.0) -> Bar:
    return Bar(
        timestamp=datetime(2025, 1, day, 9, 30), symbol="TEST",
        open=price, high=price * 1.02, low=price * 0.98, close=price,
        volume=100_000, amount=price * 100_000, prev_close=10.0,
    )


def config() -> StrategyConfig:
    return StrategyConfig(slippage_bps=0, volume_participation=1.0)


def _run_buy_sell() -> tuple[BrokerAccount, object, object]:
    account = BrokerAccount(100_000, config())
    account.new_day("2025-01-01")
    account.submit(OrderRequest(
        symbol="TEST", side="BUY", quantity=100, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="价格轨收益达到15%",
    ))
    buy = account.process_bar(make_bar(1))[0]
    account.new_day("2025-01-02")
    account.submit(OrderRequest(
        symbol="TEST", side="SELL", quantity=100, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="整体止盈",
    ))
    sell = account.process_bar(make_bar(2, 11))[0]
    return account, buy, sell


def test_fill_carries_order_reason():
    """每笔成交的 reason 等于其委托的 reason。"""
    _, buy, sell = _run_buy_sell()
    assert buy.reason == "价格轨收益达到15%"
    assert sell.reason == "整体止盈"


def test_fill_reason_survives_serialization_roundtrip():
    """to_dict 带 reason，from_dict 还原后仍在。"""
    account, _, _ = _run_buy_sell()
    state = account.to_dict(include_internal=True)
    assert all("reason" in fill for fill in state["trades"])
    restored = BrokerAccount.from_dict(state)
    reasons = {fill.reason for fill in restored.trades}
    assert {"价格轨收益达到15%", "整体止盈"} <= reasons


def test_legacy_fill_without_reason_deserializes_to_empty():
    """旧账户/旧报告成交行没有 reason 字段，反序列化须优雅降级为空串，不抛错。"""
    account, buy, _ = _run_buy_sell()
    state = account.to_dict(include_internal=True)
    for fill in state["trades"]:
        fill.pop("reason", None)
    restored = BrokerAccount.from_dict(state)
    assert all(fill.reason == "" for fill in restored.trades)
    # to_dict 重新带上默认空串，前端据此展示「—」。
    assert all(fill.to_dict()["reason"] == "" for fill in restored.trades)
