"""§6.1 口径统一：模拟盘对齐回测「清仓→次日收盘重筛」。"""
from __future__ import annotations

from app import rotation
from app.broker import BrokerAccount


def _account(*, pending_date: str = "2026-12-16", symbol: str = "sh.688200") -> BrokerAccount:
    account = BrokerAccount(initial_cash=4_000_000.0)
    rotation.set_pool(
        account,
        [{"symbol": symbol, "code": symbol, "name": "样本"}],
        enabled=True,
    )
    account.rotation_index = 0
    account.rotation_pending_advance = True
    account.rotation_pending_date = pending_date
    return account


def test_no_rescreen_on_liquidation_day():
    account = _account()
    assert rotation.should_rescreen(account, today="2026-12-16", current_symbol="sh.688200",
                                    is_close=True) is False


def test_no_rescreen_next_day_before_close():
    account = _account()
    assert rotation.should_rescreen(account, today="2026-12-17", current_symbol="sh.688200",
                                    is_close=False) is False


def test_rescreen_next_day_at_close():
    account = _account()
    assert rotation.should_rescreen(account, today="2026-12-17", current_symbol="sh.688200",
                                    is_close=True) is True


def test_legacy_account_without_pending_date_keeps_behavior():
    account = _account(pending_date="")
    assert rotation.should_rescreen(account, today="2026-12-16", current_symbol="sh.688200",
                                    is_close=False) is True


def test_rescreen_and_advance_clears_pending_date():
    account = _account()
    run = {"id": "r1", "first": {"code": "sh.688200"}, "gate": {"open": True}, "pool": []}
    event = rotation.rescreen_and_advance(
        account, lambda: run, today="2026-12-17", current_symbol="sh.688200", is_close=True,
    )
    assert event["same_symbol"] is True
    assert account.rotation_pending_advance is False
    assert account.rotation_pending_date == ""


def test_no_candidate_keeps_pending_and_date():
    account = _account()
    run = {"id": "r2", "first": None, "gate": {"open": True}, "pool": []}
    event = rotation.rescreen_and_advance(
        account, lambda: run, today="2026-12-17", current_symbol="sh.688200", is_close=True,
    )
    assert event["waiting"] is True
    assert account.rotation_pending_advance is True
    assert account.rotation_pending_date == "2026-12-16"


def test_pending_date_serialization_roundtrip():
    account = _account()
    restored = BrokerAccount.from_dict(account.to_dict())
    assert restored.rotation_pending_date == "2026-12-16"
