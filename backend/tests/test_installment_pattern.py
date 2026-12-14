"""16 笔加仓模式（v3.19）单测。

覆盖：四种模式金额序列派生 + A3 严格度、缩放口径(fixed/equity)继承、
旧配置零行为变化、轮次快照定格（中途切模式不影响在途轮次）、API 接线。
"""

import pytest
from fastapi.testclient import TestClient

from app.domain import INSTALLMENT_PATTERNS, StrategyConfig, installment_pattern_presets
from app.main import create_app
from app.strategy import LayeredTStrategy

LEGACY_AMOUNTS = [100000.0] * 4 + [200000.0] * 4 + [300000.0] * 4 + [400000.0] * 4


def test_four_patterns_derive_amounts_and_strictness():
    presets = installment_pattern_presets()
    assert set(presets) == set(INSTALLMENT_PATTERNS)
    assert presets["tier_increasing"]["amounts"] == LEGACY_AMOUNTS
    assert presets["tier_decreasing"]["amounts"] == [400000.0] * 4 + [300000.0] * 4 \
        + [200000.0] * 4 + [100000.0] * 4
    assert presets["tier_flat"]["amounts"] == [250000.0] * 16
    for name in ("tier_increasing", "tier_decreasing", "tier_flat"):
        cfg = StrategyConfig(installment_pattern=name)
        assert cfg.installment_amounts == presets[name]["amounts"]
        assert cfg.add_tier_strict is True
        assert sum(cfg.installment_amounts) == 4_000_000
    uniform = StrategyConfig(installment_pattern="uniform")
    assert uniform.installment_amounts == LEGACY_AMOUNTS
    assert uniform.add_tier_strict is False


def test_pattern_overrides_explicit_amounts_and_strictness():
    """pattern 是真相源：同时传入 amounts/strict 时以 pattern 派生为准。"""
    cfg = StrategyConfig(
        installment_pattern="tier_flat",
        installment_amounts=[1.0] * 16,
        add_tier_strict=False,
    )
    assert cfg.installment_amounts == [250000.0] * 16
    assert cfg.add_tier_strict is True


def test_legacy_config_unchanged():
    """旧账户/旧报告无 pattern → 完全沿用原 amounts/strict，零行为变化。"""
    cfg = StrategyConfig.from_dict({
        "installment_amounts": [100000.0] * 16,
        "add_tier_strict": False,
    })
    assert cfg.installment_pattern is None
    assert cfg.installment_amounts == [100000.0] * 16
    assert cfg.add_tier_strict is False


def test_invalid_pattern_rejected():
    with pytest.raises(ValueError, match="installment_pattern"):
        StrategyConfig(installment_pattern="too_aggressive")


@pytest.mark.parametrize("pattern", ["tier_increasing", "tier_decreasing", "tier_flat", "uniform"])
def test_equity_scaling_applies_to_every_pattern(pattern):
    """用户要求：两种新模式继承既有缩放逻辑（equity × 权益/初始本金，含 floor）。"""
    from app.broker import BrokerAccount

    cfg = StrategyConfig(installment_pattern=pattern, installment_scale_mode="equity", installment_scale_floor=0.5)
    acct = BrokerAccount(initial_cash=4_000_000, config=cfg, name="scale")
    acct.cash = 6_000_000.0  # 权益 1.5×
    strategy = LayeredTStrategy(cfg)
    for index in (0, 4, 8, 12, 15):
        assert strategy._installment_amount(acct, index) == pytest.approx(
            cfg.installment_amounts[index] * 1.5
        )
    # floor 生效：权益腰斩也至少按 0.5× 下注
    acct.cash = 1_000_000.0
    assert strategy._installment_amount(acct, 0) == pytest.approx(cfg.installment_amounts[0] * 0.5)


def test_round_snapshot_freezes_pattern_mid_round():
    """首仓定格：轮次中途改模式，在途轮次金额/严格度不变，下一轮用新配置。"""
    from app.broker import BrokerAccount
    from app.domain import Fill

    cfg = StrategyConfig(installment_pattern="tier_increasing")
    acct = BrokerAccount(initial_cash=4_000_000, config=cfg, name="freeze")
    strategy = LayeredTStrategy(cfg)
    fill = Fill(
        id="f1", order_id="o1", symbol="sz.300001", side="BUY", purpose="PERMANENT",
        quantity=100, price=10.0, amount=1000.0, commission=5.0, stamp_tax=0.0,
        transfer_fee=0.0, total_fee=5.0, slippage=0.0, cash_flow=-1005.0,
        timestamp="2026-01-05T14:35:00",
    )
    strategy.on_fill(fill, session_index=0)
    assert strategy.round_installment_snapshot["installment_pattern"] == "tier_increasing"
    assert strategy._installment_amount(acct, 0) == pytest.approx(100000.0)

    # 用户中途切到「平均加仓」：账户 config 变了，但本轮快照不变
    acct.config = StrategyConfig(installment_pattern="tier_flat")
    strategy.config = acct.config
    assert strategy._installment_amount(acct, 0) == pytest.approx(100000.0)
    assert strategy._round_config("add_tier_strict") is True

    # 轮次闭合后快照清空，新一轮首仓定格新配置
    strategy.reset_round(acct)
    assert strategy.round_installment_snapshot is None
    strategy.on_fill(fill, session_index=1)
    assert strategy._installment_amount(acct, 0) == pytest.approx(250000.0)


def test_uniform_snapshot_freezes_tier_strictness():
    cfg = StrategyConfig(installment_pattern="uniform")
    strategy = LayeredTStrategy(cfg)
    strategy.round_installment_snapshot = {
        "add_tier_strict": False,
        "installment_amounts": LEGACY_AMOUNTS,
    }
    strategy.config = StrategyConfig(installment_pattern="tier_decreasing")
    assert strategy._round_config("add_tier_strict", True) is False
    assert strategy._installment_amount  # 快照金额仍生效


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return TestClient(create_app())


@pytest.fixture
def account_id(client):
    demo = client.post("/api/datasets/demo").json()
    account = client.post("/api/paper/accounts", json={
        "name": "模式接线", "initial_cash": 4_000_000,
        "dataset_id": demo["intraday"]["id"],
    }).json()
    return account["id"]


@pytest.mark.parametrize("pattern,first,strict", [
    ("tier_increasing", 100000.0, True),
    ("tier_decreasing", 400000.0, True),
    ("tier_flat", 250000.0, True),
    ("uniform", 100000.0, False),
])
def test_paper_config_endpoint_accepts_pattern(client, account_id, pattern, first, strict):
    """模拟盘局部更新端点接受新模式并派生金额/严格度，持久化往返一致。"""
    resp = client.post(f"/api/paper/accounts/{account_id}/config", json={
        "installment_pattern": pattern,
    })
    assert resp.status_code == 200, resp.text
    config = resp.json()["config"]
    assert config["installment_pattern"] == pattern
    assert config["installment_amounts"][0] == first
    assert config["add_tier_strict"] is strict
    reloaded = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    assert reloaded["installment_amounts"] == config["installment_amounts"]


def test_paper_config_endpoint_rejects_bad_pattern(client, account_id):
    resp = client.post(f"/api/paper/accounts/{account_id}/config", json={
        "installment_pattern": "nope",
    })
    assert resp.status_code == 422
