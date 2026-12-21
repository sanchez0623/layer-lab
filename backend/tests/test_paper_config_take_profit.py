"""模拟盘 /config 放行 price_take_profit / account_take_profit 的接口边界测试。

口径（docs/agents/ui-param-sections.md §5.6）：
- 合法值 → 200 且 account.config 两字段更新并落库；
- 0 → 400（Pydantic 放行 ge=0，由 StrategyConfig.__post_init__ 业务校验拦下）；
- 1.5 → 422（Pydantic le=1）；
- 未知字段 → 422（extra="forbid"）。
"""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return TestClient(create_app())


@pytest.fixture
def account_id(client):
    demo = client.post("/api/datasets/demo").json()
    account = client.post("/api/paper/accounts", json={
        "name": "止盈阈值", "initial_cash": 4_000_000,
        "dataset_id": demo["intraday"]["id"],
    }).json()
    return account["id"]


def _config_url(account_id: str) -> str:
    return f"/api/paper/accounts/{account_id}/config"


def test_config_updates_both_take_profit_thresholds(client, account_id):
    """两字段都能局部更新：200，且 account.config 更新 + 持久化往返仍是新值。"""
    response = client.post(_config_url(account_id), json={
        "price_take_profit": 0.10,
        "account_take_profit": 0.12,
    })
    assert response.status_code == 200, response.text
    config = response.json()["config"]
    assert config["price_take_profit"] == 0.10
    assert config["account_take_profit"] == 0.12

    reloaded = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    assert reloaded["price_take_profit"] == 0.10
    assert reloaded["account_take_profit"] == 0.12


def test_config_partial_update_does_not_sync_other_track(client, account_id):
    """只改账户轨时价格轨保持原值（两轨独立，不做自动同步）。"""
    original = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    original_price = original["price_take_profit"]

    response = client.post(_config_url(account_id), json={"account_take_profit": 0.08})
    assert response.status_code == 200, response.text
    config = response.json()["config"]
    assert config["account_take_profit"] == 0.08
    assert config["price_take_profit"] == original_price
    assert original_price != 0.08


@pytest.mark.parametrize("field", ["price_take_profit", "account_take_profit"])
def test_config_zero_returns_400(client, account_id, field):
    """0 是「合法浮点、业务非法」：domain 校验 → 400，detail 含字段名。"""
    response = client.post(_config_url(account_id), json={field: 0})
    assert response.status_code == 400, response.text
    assert field in response.json()["detail"]


@pytest.mark.parametrize("field", ["price_take_profit", "account_take_profit"])
def test_config_over_one_returns_422(client, account_id, field):
    """>1 在请求模型层被 le=1 拦下 → 422。"""
    response = client.post(_config_url(account_id), json={field: 1.5})
    assert response.status_code == 422, response.text


def test_config_unknown_field_returns_422(client, account_id):
    """extra="forbid"：未知字段（含费率键）→ 422。"""
    response = client.post(_config_url(account_id), json={"unknown_field": 1})
    assert response.status_code == 422, response.text
    assert client.post(
        _config_url(account_id), json={"commission_rate": 0.001},
    ).status_code == 422
