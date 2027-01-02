"""补位 ETF 开启时，beta 主腿仍需按剩余缺口给个股让位。

历史语义：v3.21.0 cash_parking 改造后补位分支直接 return，导致 159915 主腿不再补位。
本测试锁定新的资金让位顺序：先整体卖补位腿，补位回款不足时再按剩余缺口部分卖主腿。
"""
from __future__ import annotations

import pytest

from app.broker import BrokerAccount
from app.domain import Position, StrategyConfig
from app.strategy import LayeredTStrategy

ETF = "sz.159915"
CP = "sh.518880"
CASH = 100_000.0
NEEDED = 400_000.0
GAP = NEEDED * 1.002 - CASH  # 300_800


def build_account(
    *,
    coexist: bool,
    defensive: bool,
    cash: float = CASH,
    beta_qty: int = 0,
    beta_price: float = 2.0,
    cp_qty: int = 0,
    cp_price: float = 1.0,
) -> tuple[BrokerAccount, LayeredTStrategy]:
    config = StrategyConfig(
        etf_beta_coexist=coexist,
        etf_defensive_enabled=defensive,
        etf_defensive_symbols=[CP] if defensive else [],
        etf_defensive_budget_pct=0.5 if defensive else 0.0,
        etf_defensive_exit_ma_enabled=False,
        etf_defensive_hard_stop_enabled=False,
        idle_cash_repo_enabled=False,
    )
    account = BrokerAccount(1_000_000.0, config, name="funding-test")
    account.cash = cash
    if cp_qty:
        account.positions[CP] = Position(symbol=CP, beta_qty=cp_qty, last_price=cp_price)
    if beta_qty:
        account.positions[ETF] = Position(symbol=ETF, beta_qty=beta_qty, last_price=beta_price)
    return account, LayeredTStrategy(config)


def test_defensive_proceeds_enough_sells_only_defensive() -> None:
    account, strategy = build_account(
        coexist=True, defensive=True, cp_qty=400_000, cp_price=1.0, beta_qty=100_000,
    )
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [CP]
    assert orders[0].quantity == 400_000
    assert orders[0].reason == "个股买入现金不足，补位ETF整体让位"


def test_defensive_shortfall_sells_beta_residual() -> None:
    account, strategy = build_account(
        coexist=True, defensive=True, cp_qty=100_000, cp_price=1.0,
        beta_qty=200_000, beta_price=2.0,
    )
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [CP, ETF]
    # residual = 300800 - 100000/1.002 ≈ 201000；价 2.0 / step 100 → 100500 份
    assert orders[0].quantity == 100_000
    assert orders[1].quantity == 100_500
    assert orders[1].reason == "个股买入现金不足，beta主腿补流动性"


def test_no_shortfall_emits_nothing() -> None:
    account, strategy = build_account(
        coexist=True, defensive=True, cash=500_000.0, cp_qty=100_000, beta_qty=100_000,
    )
    assert strategy._beta_funding_requests(account, NEEDED) == []


def test_no_defensive_keeps_legacy_partial_beta_sale() -> None:
    account, strategy = build_account(coexist=True, defensive=False, beta_qty=200_000)
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [ETF]
    assert orders[0].quantity == 150_400
    assert orders[0].reason == "个股买入现金不足，beta主腿补流动性"


def test_defensive_with_mutual_exclusive_does_not_sell_beta() -> None:
    account, strategy = build_account(
        coexist=False, defensive=True, cp_qty=100_000, beta_qty=200_000,
    )
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [CP]


def test_no_defensive_position_falls_back_to_beta() -> None:
    account, strategy = build_account(
        coexist=True, defensive=True, cp_qty=0, beta_qty=200_000,
    )
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [ETF]
    assert orders[0].quantity == 150_400


def test_beta_below_min_lot_is_not_sold() -> None:
    account, strategy = build_account(
        coexist=True, defensive=True, cp_qty=100_000, beta_qty=50,
    )
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [CP]
    assert all(o.symbol != ETF for o in orders)


@pytest.mark.parametrize("pct", [0.5, 0.7, 1.0])
def test_etf_position_pct_accepts_new_upper_range(pct: float) -> None:
    assert StrategyConfig(etf_position_pct=pct).etf_position_pct == pytest.approx(pct)


def test_funding_sell_disabled_keeps_defensive_sales_but_skips_primary() -> None:
    """etf_funding_sell_enabled=False：仍可卖补位 ETF，但不再卖 159915 主腿。"""
    account, strategy = build_account(
        coexist=True, defensive=True, cp_qty=100_000, cp_price=1.0,
        beta_qty=200_000, beta_price=2.0,
    )
    account.config.etf_funding_sell_enabled = False
    orders = strategy._beta_funding_requests(account, NEEDED)
    assert [o.symbol for o in orders] == [CP]


def test_funding_sell_disabled_without_defensive_returns_empty() -> None:
    account, strategy = build_account(coexist=True, defensive=False, beta_qty=200_000)
    account.config.etf_funding_sell_enabled = False
    assert strategy._beta_funding_requests(account, NEEDED) == []
