"""模拟盘新建默认配置与回测同口径（v4.0.1）。

/api/strategy/defaults 同时给模拟盘新建账户和回测页回落默认用；
E75 基线 patch 生效后，模拟盘默认应与回测验证过的参数一致，
且费率只由全局 fee_config 决定、已有账户快照不受影响（架构原则 3）。
"""
import pytest
from fastapi.testclient import TestClient

from app.domain import PAPER_DEFAULT_CONFIG_PATCH, StrategyConfig
from app.main import create_app


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return TestClient(create_app())


def test_patch_fields_match_defaults_endpoint(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    cfg = client.get("/api/strategy/defaults").json()["config"]
    for key, value in PAPER_DEFAULT_CONFIG_PATCH.items():
        assert key in cfg, f"默认配置缺字段 {key}"
        assert cfg[key] == value, f"{key}: 期望 {value}, 实际 {cfg[key]}"


def test_key_e75_fields_applied(tmp_path, monkeypatch):
    """E75 基线的关键差异字段确实生效（否则等于没同步）。"""
    client = _client(tmp_path, monkeypatch)
    cfg = client.get("/api/strategy/defaults").json()["config"]
    assert cfg["installment_scale_mode"] == "equity"
    assert cfg["enable_t"] is False
    assert cfg["slippage_model"] == "impact"
    assert cfg["impact_coefficient"] == pytest.approx(0.01)
    assert cfg["etf_position_pct"] == pytest.approx(0.5)
    assert cfg["etf_beta_coexist"] is True
    assert cfg["withdraw_mode"] == "none"
    assert cfg["price_take_profit"] == pytest.approx(0.1)
    assert cfg["max_holding_days"] == 22


def test_fees_still_from_global_not_patch(tmp_path, monkeypatch):
    """patch 不含费率字段；默认费率仍来自全局 fee_config（万分之→小数）。"""
    client = _client(tmp_path, monkeypatch)
    body = client.get("/api/strategy/defaults").json()
    assert body["fees"]["commission_rate"] == 0.5
    assert body["config"]["commission_rate"] == pytest.approx(0.00005)


def test_patch_has_no_fee_fields():
    fee_like = {"commission_rate", "min_commission", "stamp_tax_rate",
                "handling_fee_rate", "regulatory_fee_rate", "transfer_fee_rate"}
    assert not (set(PAPER_DEFAULT_CONFIG_PATCH) & fee_like)


def test_new_paper_account_uses_e75_default(tmp_path, monkeypatch):
    """新建模拟账户（不显式传 config）拿到的是 E75 默认，而非旧 StrategyConfig 默认。"""
    client = _client(tmp_path, monkeypatch)
    acct = client.post("/api/paper/accounts", json={
        "name": "默认同步验证", "auto_strategy": True,
    }).json()
    cfg = acct["config"]
    assert cfg["installment_scale_mode"] == "equity"
    assert cfg["enable_t"] is False
    assert cfg["etf_position_pct"] == pytest.approx(0.5)
    assert cfg["withdraw_mode"] == "none"
