"""v4.1.0「最大个股持仓金额」上限（equity 口径，单只个股累计永久投入封顶）。

口径（资金规则类硬要求，按 AGENTS.md 铁律补 pytest）：
- ``StrategyConfig.max_stock_position_amount``（元，**0 = 不限**，字段非空 float、
  默认 0.0；老配置/显式 null 映射为 0.0）：仅 ``equity`` 金额口径生效；
  ``fixed`` 模式零行为变化。
- 封顶 = ``min(等比缩放金额, 上限 − account.permanent_cost)``；成本口径是
  ``permanent_cost``（含买入费用），做T/逆T/ETF 腿不计入。
- 达上限先到先停：剩余额度为 0 时返回 0，四条永久仓发单路径（on_daily 首仓/加仓、
  _tail_entry_requests、_tail_add_requests）直接 return []，不产出 quantity=0 废单。
- 做T（``_t_order_amount``）不占上限额度、不缩量。
- 轮次定格：首仓成交时写入 ``round_installment_snapshot``，中途改 config 不影响在途轮次。
- 模拟盘接线：``AccountConfigRequest`` 白名单（ge=0）、``/api/strategy/defaults``
  顶层返回、``paper_strategy_switches`` 加仓分组展示。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.main import create_app
from app.paper_analytics import paper_strategy_switches
from app.strategy import LayeredTStrategy

SYM = "sz.301205"  # 创业板：min_qty=100, step=100
OTHER = "sz.301206"  # 另一只个股（构造「上限已被别的持仓吃满」的首仓场景）
BASE_DAY = datetime(2026, 11, 4, 15, 0)


def _daily(ts: datetime, close: float, high: float, low: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=high, low=low,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        turnover_rate=None, prev_close=close,
    )


def _m5(ts: datetime, close: float) -> Bar:
    return Bar(
        timestamp=ts, symbol=SYM, open=close,
        high=close * 1.005, low=close * 0.995,
        close=close, volume=500_000, amount=close * 500_000, timeframe="5m",
        turnover_rate=None, prev_close=close,
    )


def _history() -> list[Bar]:
    """closes=[100,108,104,106,103]、day1 high=115：触发「浮盈右侧回撤5%」加仓信号
    （复用 test_max_invested_cap / test_tail_add_amount_scale 已验证的价格路径）。"""
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (103, 106, 99)]
    return [_daily(BASE_DAY + timedelta(days=i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]


def _account_with_base(cfg: StrategyConfig, *, cash: float | None = None) -> BrokerAccount:
    """通过真实 broker 成交建 600 股底仓（正确置 permanent_cost / seq=1）。

    底仓成本 ≈ 600×103 = 61,800（永久投入）。
    """
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg, name="t")
    acct.sequence_index = 1
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=600, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    assert acct.permanent_cost > 0
    if cash is not None:
        acct.cash = cash
    return acct


def _fire_tail_add(cfg: StrategyConfig, *, cash: float = 4_000_000.0):
    strat = LayeredTStrategy(cfg)
    acct = _account_with_base(cfg, cash=cash)
    hist = _history()
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    bar = _m5(datetime(2026, 11, 10, 14, 35), 107.0)  # 尾盘窗口 14:30–14:50
    return strat, acct, bar, hist


def _set_position(account: BrokerAccount, symbol: str, *, qty: int, cost: float,
                  price: float) -> None:
    """直接构造持仓（永久仓数量/成本/最新价），让 equity 与 permanent_cost 可精确控制。"""
    pos = account.position(symbol)
    pos.permanent_qty = qty
    pos.permanent_cost = cost
    pos.last_price = price


def _capped_equity_config(**overrides) -> StrategyConfig:
    """equity 口径 + 多到少档位（首档 40 万）+ 上限 50 万：缩放 2× 时首档 80 万必触顶。"""
    patch = {
        "installment_pattern": "tier_decreasing",
        "installment_scale_mode": "equity",
        "installment_scale_floor": 0.5,
        "max_stock_position_amount": 500_000.0,
    }
    patch.update(overrides)
    return StrategyConfig(**patch)


# ---------------------------------------------------------------------------
# 1. domain 层：默认 0.0 / 0 保持 0.0 / None 映射 0.0 / 负数 ValueError / float 化
# ---------------------------------------------------------------------------

def test_default_is_zero() -> None:
    """默认 0.0 = 不封顶：字段非空 float，存储/接口/UI 统一以 0 表示不限。"""
    cfg = StrategyConfig()
    assert cfg.max_stock_position_amount == 0.0
    assert isinstance(cfg.max_stock_position_amount, float)


def test_zero_stays_zero() -> None:
    """0 = 不限且保持 0.0（不再归一为 None）。"""
    assert StrategyConfig(max_stock_position_amount=0).max_stock_position_amount == 0.0
    assert StrategyConfig(max_stock_position_amount=0.0).max_stock_position_amount == 0.0


def test_none_maps_to_zero() -> None:
    """老配置/显式 null → 0.0（向后兼容，字段非空）。"""
    cfg = StrategyConfig(max_stock_position_amount=None)
    assert cfg.max_stock_position_amount == 0.0
    assert isinstance(cfg.max_stock_position_amount, float)
    # 走 from_dict 的老快照（键存在但值为 null）同样映射为 0.0。
    loaded = StrategyConfig.from_dict({"max_stock_position_amount": None})
    assert loaded.max_stock_position_amount == 0.0


def test_to_dict_serializes_zero_not_null() -> None:
    """存储/接口口径：to_dict() 输出 0.0（不是 null），落库与前端拿到同一表示。"""
    dumped = StrategyConfig().to_dict()
    assert dumped["max_stock_position_amount"] == 0.0
    assert dumped["max_stock_position_amount"] is not None


def test_negative_raises_value_error_with_field_name() -> None:
    """负数在源头拦下，错误消息含字段名（端点 from_dict 兜底 → 400）。"""
    with pytest.raises(ValueError, match="max_stock_position_amount"):
        StrategyConfig(max_stock_position_amount=-1)


def test_value_coerced_to_float() -> None:
    """非 None 值统一 float 化（int 传入也落成 float，序列化/比较口径一致）。"""
    cfg = StrategyConfig(max_stock_position_amount=500_000)
    assert isinstance(cfg.max_stock_position_amount, float)
    assert cfg.max_stock_position_amount == pytest.approx(500_000.0)


# ---------------------------------------------------------------------------
# 2. fixed 模式：上限完全忽略（16 档 + 越界收敛逐项与改动前一致）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cash", [4_000_000.0, 8_000_000.0])
def test_fixed_mode_ignores_cap_all_tiers(cash: float) -> None:
    """fixed 口径（含权益 2× 场景）：16 档与越界收敛的返回值不受上限影响。"""
    plain = StrategyConfig(installment_pattern="tier_decreasing")
    capped = StrategyConfig(installment_pattern="tier_decreasing",
                            max_stock_position_amount=50_000.0)
    acct_plain = BrokerAccount(initial_cash=4_000_000.0, config=plain)
    acct_capped = BrokerAccount(initial_cash=4_000_000.0, config=capped)
    acct_plain.cash = cash
    acct_capped.cash = cash
    strat_plain = LayeredTStrategy(plain)
    strat_capped = LayeredTStrategy(capped)
    for index in range(16):
        expected = plain.installment_amounts[index]
        assert strat_plain._installment_amount(acct_plain, index) == pytest.approx(expected)
        assert strat_capped._installment_amount(acct_capped, index) == pytest.approx(expected)
    # 越界收敛到最后一笔（原逻辑），上限同样不改变结果。
    assert strat_capped._installment_amount(acct_capped, 99) == pytest.approx(
        plain.installment_amounts[-1]
    )


# ---------------------------------------------------------------------------
# 3. equity 模式：单笔封顶 / 剩余额度 / 达上限返回 0
# ---------------------------------------------------------------------------

def test_equity_single_order_capped_at_limit() -> None:
    """权益 2×、首档 40 万（缩放后 80 万）、上限 50 万 → 首笔封顶 50 万。"""
    cfg = _capped_equity_config()
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    acct.cash = 8_000_000.0  # equity = 8M / initial 4M → scale 2
    strat = LayeredTStrategy(cfg)
    assert strat._installment_amount(acct, 0) == pytest.approx(500_000.0)


def test_equity_remaining_headroom_caps_next_order() -> None:
    """已投入永久成本 30 万、档位 40 万（scale 1.0）、上限 50 万 → 本笔 20 万。"""
    cfg = _capped_equity_config()
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    _set_position(acct, SYM, qty=3000, cost=300_000.0, price=100.0)
    acct.cash = 3_700_000.0  # equity = 3.7M + 0.3M = 4M → scale 1.0
    strat = LayeredTStrategy(cfg)
    assert strat._installment_amount(acct, 0) == pytest.approx(200_000.0)


def test_equity_returns_zero_when_cap_reached() -> None:
    """已投入 ≥ 上限 → 剩余额度 0，任何档位都返回 0（先到先停）。"""
    cfg = _capped_equity_config()
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    _set_position(acct, SYM, qty=5000, cost=500_000.0, price=100.0)
    acct.cash = 3_500_000.0  # equity = 4M
    strat = LayeredTStrategy(cfg)
    for index in (0, 5, 15, 99):
        assert strat._installment_amount(acct, index) == pytest.approx(0.0)


def test_equity_cap_zero_unlimited_unchanged() -> None:
    """cap=0（默认，不限）：equity 缩放行为与 v4.0 完全一致（回归护栏）。"""
    cfg = StrategyConfig(installment_scale_mode="equity", installment_scale_floor=0.5)
    assert cfg.max_stock_position_amount == 0.0
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    acct.cash = 8_000_000.0
    assert LayeredTStrategy(cfg)._installment_amount(acct, 0) == pytest.approx(200_000.0)


def test_equity_cap_zero_equals_unset_all_tiers() -> None:
    """equity + cap=0 与「未设置上限」逐项一致：16 档与越界收敛都不封顶。"""
    default_cfg = StrategyConfig(installment_pattern="tier_decreasing",
                                 installment_scale_mode="equity",
                                 installment_scale_floor=0.5)
    zero_cfg = StrategyConfig(installment_pattern="tier_decreasing",
                              installment_scale_mode="equity",
                              installment_scale_floor=0.5,
                              max_stock_position_amount=0.0)
    assert zero_cfg.max_stock_position_amount == 0.0
    acct_default = BrokerAccount(initial_cash=4_000_000.0, config=default_cfg)
    acct_zero = BrokerAccount(initial_cash=4_000_000.0, config=zero_cfg)
    acct_default.cash = 8_000_000.0
    acct_zero.cash = 8_000_000.0
    strat_default = LayeredTStrategy(default_cfg)
    strat_zero = LayeredTStrategy(zero_cfg)
    for index in range(16):
        expected = strat_default._installment_amount(acct_default, index)
        assert strat_zero._installment_amount(acct_zero, index) == pytest.approx(expected)
    assert strat_zero._installment_amount(acct_zero, 99) == pytest.approx(
        strat_default._installment_amount(acct_default, 99)
    )


# ---------------------------------------------------------------------------
# 4. 四条永久仓发单路径：headroom=0 时不发 0 股废单
# ---------------------------------------------------------------------------

def test_tail_add_no_orders_when_cap_reached() -> None:
    """尾盘加仓：底仓 permanent_cost 已 ≥ 上限 → 返回 []（不发 PERMANENT BUY 废单）。"""
    cfg = _capped_equity_config(max_stock_position_amount=50_000.0)
    strat, acct, bar, hist = _fire_tail_add(cfg)
    assert acct.permanent_cost >= cfg.max_stock_position_amount  # 底仓 ≈ 61,800 > 5 万
    assert strat._installment_amount(acct, acct.sequence_index) == pytest.approx(0.0)
    orders = strat._tail_add_requests(hist, [bar], bar, acct, session_index=200)
    assert orders == []
    assert not any(order.purpose == "PERMANENT" for order in orders)


def test_daily_add_no_orders_when_cap_reached() -> None:
    """日线加仓：达上限 → on_daily 返回 []（与尾盘加仓同一道闸）。"""
    cfg = _capped_equity_config(max_stock_position_amount=50_000.0, min_add_gap_days=0)
    acct = _account_with_base(cfg)
    assert acct.permanent_cost >= cfg.max_stock_position_amount
    strat = LayeredTStrategy(cfg)
    strat.last_add_price = 103.0
    strat.last_add_session = 100
    # 末根 close=107 落在 recent_high(115)×0.95 之下、low≥前三低 → 加仓信号可触发。
    spec = [(100, 103, 97), (108, 115, 105), (104, 107, 101),
            (106, 109, 102), (107, 108, 105)]
    hist = [_daily(BASE_DAY + timedelta(days=6 + i), c, h, l)
            for i, (c, h, l) in enumerate(spec)]
    orders = strat.on_daily(hist, [], acct, session_index=300, has_intraday=False)
    assert orders == []
    assert not any(order.purpose == "PERMANENT" for order in orders)


def _account_with_cap_consumed_elsewhere(cfg: StrategyConfig) -> BrokerAccount:
    """当前标的空仓/序列未开，但账户累计永久投入已被别的持仓吃满上限。"""
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    _set_position(acct, OTHER, qty=5000, cost=60_000.0, price=10.0)
    acct.cash = 4_000_000.0 - 50_000.0  # equity 仍 ≈ 4M
    return acct


def test_daily_first_entry_no_waste_order_when_headroom_zero() -> None:
    """日线首仓：剩余额度 0 → 返回 []，不产出 quantity=0 的废单。"""
    cfg = _capped_equity_config(max_stock_position_amount=50_000.0)
    acct = _account_with_cap_consumed_elsewhere(cfg)
    strat = LayeredTStrategy(cfg)
    hist = _history()
    bar = hist[-1]
    assert strat._installment_amount(acct, 0) == pytest.approx(0.0)
    orders = strat.on_daily(hist, [], acct, session_index=300, has_intraday=False)
    assert orders == []
    assert not any(order.quantity == 0 for order in orders)


def test_tail_entry_no_waste_order_when_headroom_zero() -> None:
    """尾盘首仓：剩余额度 0 → 返回 []，且不占用当日首仓提交标记。"""
    cfg = _capped_equity_config(max_stock_position_amount=50_000.0)
    acct = _account_with_cap_consumed_elsewhere(cfg)
    strat = LayeredTStrategy(cfg)
    bar = _m5(datetime(2026, 11, 10, 14, 35), 107.0)
    assert strat._installment_amount(acct, 0) == pytest.approx(0.0)
    orders = strat._tail_entry_requests(bar, acct, None)
    assert orders == []
    assert strat.entry_submitted_date is None


# ---------------------------------------------------------------------------
# 5. 做T 不受上限影响（独立账本）
# ---------------------------------------------------------------------------

def test_t_order_amount_ignores_position_cap() -> None:
    """同一配置下底仓已吃满上限：_installment_amount=0，但 _t_order_amount 仍按未封顶金额。"""
    cfg = _capped_equity_config()
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    _set_position(acct, SYM, qty=5000, cost=500_000.0, price=100.0)
    acct.cash = 7_500_000.0  # equity = 7.5M + 0.5M = 8M → scale 2
    strat = LayeredTStrategy(cfg)
    assert strat._installment_amount(acct, 0) == pytest.approx(0.0)
    # 做T 档位 = sequence_index=0 的 40 万 × 2 = 80 万，不被上限封顶。
    assert strat._t_order_amount(acct) == pytest.approx(800_000.0)


# ---------------------------------------------------------------------------
# 6. 轮次定格：快照值优先于 config
# ---------------------------------------------------------------------------

def test_round_snapshot_freezes_cap() -> None:
    """首仓时快照上限 50 万；轮内把 config 改成 80 万，仍按 50 万封顶。"""
    cfg = _capped_equity_config()
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    acct.cash = 8_000_000.0
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=100, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    fills = acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    fill = fills[-1]
    strat = LayeredTStrategy(cfg)
    strat.on_fill(fill, session_index=100)
    snapshot = strat.round_installment_snapshot
    assert snapshot is not None
    assert snapshot["max_stock_position_amount"] == pytest.approx(500_000.0)

    # 轮内改 config：上限提到 80 万（缩放后首档 80 万，若不读快照就会按 80 万放行）。
    strat.config = _capped_equity_config(max_stock_position_amount=800_000.0)
    expected = 500_000.0 - acct.permanent_cost
    assert expected > 0
    assert strat._installment_amount(acct, 0) == pytest.approx(expected)


def test_round_snapshot_freezes_zero_as_float() -> None:
    """cap=0（不限）也定格：快照写入 float 0.0，轮内改为 50 万仍按 0 不限执行。"""
    cfg = StrategyConfig(installment_pattern="tier_decreasing",
                         installment_scale_mode="equity",
                         installment_scale_floor=0.5)  # max_stock_position_amount 默认 0.0
    acct = BrokerAccount(initial_cash=4_000_000.0, config=cfg)
    acct.cash = 8_000_000.0
    hist = _history()
    acct.submit(OrderRequest(symbol=SYM, side="BUY", quantity=100, purpose="PERMANENT",
                             execution_mode="NEXT_BAR"), hist[-1].timestamp)
    fills = acct.process_bar(hist[-1], modes={"NEXT_BAR"})
    strat = LayeredTStrategy(cfg)
    strat.on_fill(fills[-1], session_index=100)
    snapshot = strat.round_installment_snapshot
    assert snapshot is not None
    assert snapshot["max_stock_position_amount"] == 0.0
    assert isinstance(snapshot["max_stock_position_amount"], float)

    # 轮内把 config 改成 50 万：快照 0.0（不限）仍生效，本笔按缩放后约 80 万放行。
    strat.config = _capped_equity_config(max_stock_position_amount=500_000.0)
    assert strat._installment_amount(acct, 0) == pytest.approx(800_000.0, rel=1e-4)


# ---------------------------------------------------------------------------
# 7. 模拟盘接线：API 白名单 / defaults / 开关面板
# ---------------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return TestClient(create_app())


@pytest.fixture
def account_id(client):
    demo = client.post("/api/datasets/demo").json()
    account = client.post("/api/paper/accounts", json={
        "name": "最大个股持仓", "initial_cash": 4_000_000,
        "dataset_id": demo["intraday"]["id"],
    }).json()
    return account["id"]


def test_api_config_accepts_and_persists_cap(client, account_id) -> None:
    """POST /config 传 500000 → 200，账户 config 落库为 500000（重读往返一致）。"""
    resp = client.post(f"/api/paper/accounts/{account_id}/config",
                       json={"max_stock_position_amount": 500_000})
    assert resp.status_code == 200, resp.text
    assert resp.json()["config"]["max_stock_position_amount"] == pytest.approx(500_000.0)
    reloaded = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    assert reloaded["max_stock_position_amount"] == pytest.approx(500_000.0)


def test_api_config_zero_clears_to_unlimited(client, account_id) -> None:
    """POST /config 传 0 → 200 且回读 0.0（清回不限），重读一致。"""
    client.post(f"/api/paper/accounts/{account_id}/config",
                json={"max_stock_position_amount": 500_000})
    resp = client.post(f"/api/paper/accounts/{account_id}/config",
                       json={"max_stock_position_amount": 0})
    assert resp.status_code == 200, resp.text
    assert resp.json()["config"]["max_stock_position_amount"] == 0.0
    reloaded = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    assert reloaded["max_stock_position_amount"] == 0.0


def test_api_config_rejects_negative(client, account_id) -> None:
    """传 -1 → 422：Field(ge=0) 在 Pydantic 层拦截，与仓库既有资金字段口径一致。"""
    resp = client.post(f"/api/paper/accounts/{account_id}/config",
                       json={"max_stock_position_amount": -1})
    assert resp.status_code == 422


def test_strategy_defaults_exposes_cap(client) -> None:
    """/api/strategy/defaults 顶层与 config 都返回 0.0（0 = 不限，不再是 null）。"""
    body = client.get("/api/strategy/defaults").json()
    assert "max_stock_position_amount" in body
    assert body["max_stock_position_amount"] == 0.0
    assert body["config"]["max_stock_position_amount"] == 0.0


def _switch_item(account: BrokerAccount) -> dict:
    switches = paper_strategy_switches(account)["switches"]["加仓"]
    return next(item for item in switches if item["key"] == "max_stock_position_amount")


def test_switch_enabled_for_equity_with_value() -> None:
    """equity 且有值 → enabled=True，value 形如 "50万"。"""
    cfg = StrategyConfig(installment_scale_mode="equity", max_stock_position_amount=500_000.0)
    item = _switch_item(BrokerAccount(initial_cash=4_000_000.0, config=cfg))
    assert item["enabled"] is True
    assert item["value"] == "50万"
    assert item["group"] == "加仓"


def test_switch_disabled_in_fixed_mode() -> None:
    """fixed 口径 → 上限不生效，enabled=False（value 仍展示配置值）。"""
    cfg = StrategyConfig(max_stock_position_amount=500_000.0)  # installment_scale_mode=fixed
    item = _switch_item(BrokerAccount(initial_cash=4_000_000.0, config=cfg))
    assert item["enabled"] is False


def test_switch_disabled_when_zero() -> None:
    """equity 但 cap=0（不限）→ enabled=False，value="不限"。"""
    cfg = StrategyConfig(installment_scale_mode="equity")
    assert cfg.max_stock_position_amount == 0.0
    item = _switch_item(BrokerAccount(initial_cash=4_000_000.0, config=cfg))
    assert item["enabled"] is False
    assert item["value"] == "不限"
