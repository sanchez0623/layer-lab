"""补位 ETF（cash_parking）模拟盘配置 + 逆回购收益落库（v4.8.0）单测。

覆盖：
- ``POST /api/paper/accounts/{id}/config`` 接受并持久化 7 个 ``etf_defensive_*`` 字段；
- 非法值：开启但空标的 → 400（``StrategyConfig.__post_init__``）；budget > 0.7 → 422
  （Pydantic ``le=0.7``）；标的代码格式错 → 422；
- ``GET /switches`` 含「补位 ETF（cash_parking）」分组，条目结构与 ETF beta 同构；
- ``paper_equity.repo_income``：存储 roundtrip / 缺省按 0 / 旧库缺列幂等补列且旧行默认 0；
- 模拟盘日终计提：``repo_income`` 落库、同日重复日终不重复计提且沿用当日收益、
  关闭逆回购时为 0；
- ``GET /metrics`` 的 ``repo_income_total`` = 该账户逐日净值 ``repo_income`` 合计。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.storage import SQLiteStorage

DEFENSIVE_GROUP = "补位 ETF（cash_parking）"
DEFENSIVE_KEYS = {
    "etf_defensive_enabled", "etf_defensive_symbols", "etf_defensive_budget_pct",
    "etf_defensive_exit_ma_days", "etf_defensive_exit_ma_enabled",
    "etf_defensive_hard_stop_enabled", "etf_defensive_hard_stop_pct",
}
DEFENSIVE_PATCH = {
    "etf_defensive_enabled": True,
    "etf_defensive_symbols": ["sh.511010", "sh.518880"],
    "etf_defensive_budget_pct": 0.5,
    "etf_defensive_exit_ma_days": 30,
    "etf_defensive_exit_ma_enabled": True,
    "etf_defensive_hard_stop_enabled": True,
    "etf_defensive_hard_stop_pct": 0.08,
}


def _repo_fee(principal: float) -> float:
    """镜像 apply_repo_income 的手续费规则：成交额 0.001%，1 元起、30 元封顶。"""
    return min(max(principal * 0.00001, 1.0), 30.0)


def _row(day: str, ts: str, equity: float = 1_000_000.0, **overrides) -> dict:
    row = {
        "date": day, "ts": ts, "equity": equity, "cash": equity,
        "market_value": 0.0, "beta_value": 0.0, "invested": 0.0,
        "position_qty": 0, "beta_qty": 0,
    }
    row.update(overrides)
    return row


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    return create_app()


@pytest.fixture
def client(application):
    return TestClient(application)


@pytest.fixture
def account_id(client):
    created = client.post("/api/paper/accounts", json={
        "name": "补位ETF与逆回购", "initial_cash": 1_000_000.0,
    })
    assert created.status_code == 200, created.text
    return created.json()["id"]


# ------------------------------------------------------------ /config 配置 ----

def test_config_accepts_and_persists_etf_defensive_fields(application, client, account_id):
    """7 个补位 ETF 字段局部更新：200，响应与落库往返均为新值。"""
    response = client.post(
        f"/api/paper/accounts/{account_id}/config", json=DEFENSIVE_PATCH,
    )
    assert response.status_code == 200, response.text
    config = response.json()["config"]
    for key, value in DEFENSIVE_PATCH.items():
        assert config[key] == value, key

    # 端点读回（账户快照）与存储层 payload 都持久化。
    reloaded = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    for key, value in DEFENSIVE_PATCH.items():
        assert reloaded[key] == value, key
    stored = application.state.storage.get_paper(account_id)["config"]
    for key, value in DEFENSIVE_PATCH.items():
        assert stored[key] == value, key


def test_config_partial_update_keeps_other_defensive_fields(client, account_id):
    """只改一个补位字段时其余补位字段保持账户原值（局部更新语义）。"""
    assert client.post(
        f"/api/paper/accounts/{account_id}/config", json=DEFENSIVE_PATCH,
    ).status_code == 200

    response = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={"etf_defensive_budget_pct": 0.3},
    )
    assert response.status_code == 200, response.text
    config = response.json()["config"]
    assert config["etf_defensive_budget_pct"] == pytest.approx(0.3)
    assert config["etf_defensive_symbols"] == DEFENSIVE_PATCH["etf_defensive_symbols"]
    assert config["etf_defensive_enabled"] is True
    assert config["etf_defensive_exit_ma_days"] == 30
    assert config["etf_defensive_hard_stop_pct"] == pytest.approx(0.08)


def test_config_enabled_with_empty_symbols_returns_400(client, account_id):
    """开启但未勾选标的：Pydantic 放行（list 可空），StrategyConfig 业务校验 → 400。"""
    response = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={"etf_defensive_enabled": True, "etf_defensive_symbols": []},
    )
    assert response.status_code == 400, response.text
    assert "etf_defensive_symbols" in response.json()["detail"]


def test_config_enable_only_uses_existing_symbols(client, account_id):
    """已配置过标的时，只发 enabled=True 也能开启（沿用账户原标的，不要求重发）。"""
    assert client.post(
        f"/api/paper/accounts/{account_id}/config", json=DEFENSIVE_PATCH,
    ).status_code == 200
    # 先关掉（标的不动），再只发开关重新开启。
    off = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={"etf_defensive_enabled": False},
    )
    assert off.status_code == 200, off.text
    assert off.json()["config"]["etf_defensive_enabled"] is False
    on = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={"etf_defensive_enabled": True},
    )
    assert on.status_code == 200, on.text
    config = on.json()["config"]
    assert config["etf_defensive_enabled"] is True
    assert config["etf_defensive_symbols"] == DEFENSIVE_PATCH["etf_defensive_symbols"]


def test_config_enabled_with_zero_budget_returns_400(client, account_id):
    """开启但预算 0：ge=0 放行，StrategyConfig 校验 (0,0.70] → 400。"""
    response = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={**DEFENSIVE_PATCH, "etf_defensive_budget_pct": 0},
    )
    assert response.status_code == 400, response.text
    assert "etf_defensive_budget_pct" in response.json()["detail"]


def test_config_budget_above_0_7_returns_422(client, account_id):
    response = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={**DEFENSIVE_PATCH, "etf_defensive_budget_pct": 0.71},
    )
    assert response.status_code == 422, response.text


def test_config_bad_defensive_symbol_returns_422(client, account_id):
    response = client.post(
        f"/api/paper/accounts/{account_id}/config",
        json={**DEFENSIVE_PATCH, "etf_defensive_symbols": ["510880"]},
    )
    assert response.status_code == 422, response.text


def test_config_defensive_numeric_bounds_return_422(client, account_id):
    for patch in (
        {"etf_defensive_exit_ma_days": 1},
        {"etf_defensive_exit_ma_days": 251},
        {"etf_defensive_hard_stop_pct": 0},
        {"etf_defensive_hard_stop_pct": 1},
    ):
        response = client.post(
            f"/api/paper/accounts/{account_id}/config", json=patch,
        )
        assert response.status_code == 422, (patch, response.text)


# ------------------------------------------------------------ /switches ------

def test_switches_expose_cash_parking_group(client, account_id):
    """默认关闭：补位分组存在、7 个字段齐全、结构同构、enabled 跟总开关。"""
    body = client.get(f"/api/paper/accounts/{account_id}/switches").json()
    assert DEFENSIVE_GROUP in body["switches"]
    items = {item["key"]: item for item in body["switches"][DEFENSIVE_GROUP]}
    assert set(items) == DEFENSIVE_KEYS
    for item in items.values():
        assert set(item) == {"key", "label", "enabled", "value", "group", "hint"}
        assert item["group"] == DEFENSIVE_GROUP
        assert item["enabled"] is False
    assert items["etf_defensive_enabled"]["value"] == "关闭"
    assert items["etf_defensive_symbols"]["value"] == "未配置"


def test_switches_show_cash_parking_values_after_config(client, account_id):
    assert client.post(
        f"/api/paper/accounts/{account_id}/config", json=DEFENSIVE_PATCH,
    ).status_code == 200
    body = client.get(f"/api/paper/accounts/{account_id}/switches").json()
    items = {item["key"]: item for item in body["switches"][DEFENSIVE_GROUP]}

    assert items["etf_defensive_enabled"]["enabled"] is True
    assert items["etf_defensive_enabled"]["value"] == "开启"
    assert items["etf_defensive_symbols"]["value"] == "sh.511010、sh.518880"
    assert items["etf_defensive_budget_pct"]["value"] == "50%"
    assert items["etf_defensive_exit_ma_days"]["value"] == "30 日"
    assert items["etf_defensive_exit_ma_enabled"]["value"] == "开启"
    assert items["etf_defensive_hard_stop_pct"]["value"] == "8%"
    assert items["etf_defensive_hard_stop_enabled"]["value"] == "开启"


def test_switches_defensive_exit_switches_off_show_closed(client, account_id):
    """自身均线/硬止损开关关闭：对应数值项显示「关闭」，但数值本身保留在配置里。"""
    patch = {
        **DEFENSIVE_PATCH,
        "etf_defensive_exit_ma_enabled": False,
        "etf_defensive_hard_stop_enabled": False,
    }
    assert client.post(
        f"/api/paper/accounts/{account_id}/config", json=patch,
    ).status_code == 200
    body = client.get(f"/api/paper/accounts/{account_id}/switches").json()
    items = {item["key"]: item for item in body["switches"][DEFENSIVE_GROUP]}
    assert items["etf_defensive_exit_ma_enabled"]["value"] == "关闭"
    assert items["etf_defensive_hard_stop_enabled"]["value"] == "关闭"
    assert items["etf_defensive_exit_ma_days"]["value"] == "关闭"
    assert items["etf_defensive_hard_stop_pct"]["value"] == "关闭"
    # 数值未丢失（随时可重开）。
    config = client.get(f"/api/paper/accounts/{account_id}").json()["config"]
    assert config["etf_defensive_exit_ma_days"] == 30
    assert config["etf_defensive_hard_stop_pct"] == pytest.approx(0.08)


# --------------------------------------------------- storage: repo_income ----

def test_paper_equity_repo_income_roundtrip_and_default_zero(tmp_path):
    storage = SQLiteStorage(tmp_path / "equity.db")
    storage.save_paper_equity("acc-1", _row(
        "2026-03-02", "2026-03-02T15:00:00", repo_income=6.35,
    ))
    # 缺省 repo_income（旧调用方/关闭逆回购）→ 落库为 0（列 NOT NULL DEFAULT 0）。
    storage.save_paper_equity("acc-1", _row("2026-03-03", "2026-03-03T15:00:00"))
    storage.save_paper_equity("acc-1", _row(
        "2026-03-04", "2026-03-04T15:00:00", repo_income=None,
    ))

    rows = storage.list_paper_equity("acc-1")
    assert [row["repo_income"] for row in rows] == pytest.approx([6.35, 0.0, 0.0])
    assert "repo_income" in rows[0]
    daily = storage.list_paper_equity_daily("acc-1")
    assert daily[0]["repo_income"] == pytest.approx(6.35)


def test_legacy_paper_equity_without_repo_income_gets_column_idempotently(tmp_path):
    """旧库 paper_equity 无 repo_income 列：启动时幂等补列，旧行默认 0，新写入可用。"""
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE paper_equity ("
        "account_id TEXT NOT NULL, date TEXT NOT NULL, ts TEXT NOT NULL, "
        "equity REAL, cash REAL, market_value REAL, beta_value REAL, "
        "invested REAL, position_qty INTEGER, beta_qty INTEGER, "
        "source TEXT NOT NULL DEFAULT 'live', "
        "PRIMARY KEY (account_id, date, ts))"
    )
    connection.execute(
        "INSERT INTO paper_equity(account_id,date,ts,equity,cash,market_value,"
        "beta_value,invested,position_qty,beta_qty,source) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("legacy-1", "2026-01-05", "2026-01-05T15:00:00",
         1_000_000.0, 1_000_000.0, 0.0, 0.0, 0.0, 0, 0, "live"),
    )
    connection.commit()
    connection.close()

    storage = SQLiteStorage(db_path)  # 启动即 _initialize（幂等补列）
    with sqlite3.connect(db_path) as check:
        columns = [row[1] for row in check.execute("PRAGMA table_info(paper_equity)")]
    assert "repo_income" in columns

    old_rows = storage.list_paper_equity("legacy-1")
    assert old_rows[0]["repo_income"] == 0.0
    assert old_rows[0]["equity"] == pytest.approx(1_000_000.0)

    storage.save_paper_equity("legacy-1", _row(
        "2026-01-06", "2026-01-06T15:00:00", repo_income=3.5,
    ))
    daily = storage.list_paper_equity_daily("legacy-1")
    assert [row["repo_income"] for row in daily] == pytest.approx([0.0, 3.5])

    # 再次启动（列已存在）不报错，数据不丢。
    SQLiteStorage(db_path)
    assert len(storage.list_paper_equity("legacy-1")) == 2


# ------------------------------------------- 日终计提 → repo_income 落库 ----

def _tick(timestamp: str, symbol: str = "sz.000001") -> dict:
    return {
        "symbol": symbol, "timestamp": timestamp,
        "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
        "volume": 0, "amount": 0.0,
    }


def _create_repo_account(client, *, enabled: bool = True) -> str:
    created = client.post("/api/paper/accounts", json={
        "name": "repo-paper", "initial_cash": 365_000.0,
        "config": {
            "idle_cash_repo_enabled": enabled,
            "repo_yield_min": 0.01, "repo_yield_max": 0.01,
        },
    })
    assert created.status_code == 200, created.text
    return created.json()["id"]


def test_close_writes_repo_income_and_same_day_keeps_daily_income(
    application, client,
):
    """日终计提：repo_income 写入当日快照；同日重复日终不重复计提且沿用当日收益。"""
    account_id = _create_repo_account(client)
    storage = application.state.storage

    first = client.post(
        f"/api/paper/accounts/{account_id}/ticks", json=_tick("2026-03-02T15:00:00"),
    )
    assert first.status_code == 200, first.text
    # 空仓 → idle = equity = 365,000，rate 固定 1% → 毛息 10 元，扣手续费后为净收益。
    income1 = 365_000.0 * 0.01 / 365.0 - _repo_fee(365_000.0)
    cash_after_day1 = 365_000.0 + income1
    assert first.json()["cash"] == pytest.approx(cash_after_day1)

    rows = storage.list_paper_equity(account_id)
    assert rows[-1]["repo_income"] == pytest.approx(income1)
    daily = storage.list_paper_equity_daily(account_id)
    assert daily[0]["cash"] == pytest.approx(cash_after_day1)
    assert daily[0]["repo_income"] == pytest.approx(income1)

    # 同一天再推一次日终（不同 ts）：不重复计提进 cash，但当日快照仍带当日 repo_income。
    second = client.post(
        f"/api/paper/accounts/{account_id}/ticks", json=_tick("2026-03-02T15:05:00"),
    )
    assert second.status_code == 200, second.text
    assert second.json()["cash"] == pytest.approx(cash_after_day1)
    daily = storage.list_paper_equity_daily(account_id)
    assert len(daily) == 1
    assert daily[0]["ts"] == "2026-03-02T15:05:00"
    assert daily[0]["repo_income"] == pytest.approx(income1)

    # 次日日终：再计提一次；当日快照 repo_income = 次日净收益。
    third = client.post(
        f"/api/paper/accounts/{account_id}/ticks", json=_tick("2026-03-03T15:00:00"),
    )
    assert third.status_code == 200, third.text
    daily = storage.list_paper_equity_daily(account_id)
    assert [row["date"] for row in daily] == ["2026-03-02", "2026-03-03"]
    income2 = daily[1]["repo_income"]
    assert income2 > 0
    assert daily[1]["cash"] == pytest.approx(cash_after_day1 + income2)
    assert third.json()["cash"] == pytest.approx(cash_after_day1 + income2)

    # /metrics 的 repo_income_total = 逐日净值 repo_income 合计。
    metrics = client.get(f"/api/paper/accounts/{account_id}/metrics").json()["metrics"]
    assert metrics["repo_income_total"] == pytest.approx(income1 + income2)


def test_close_with_repo_disabled_records_zero_repo_income(application, client):
    account_id = _create_repo_account(client, enabled=False)
    response = client.post(
        f"/api/paper/accounts/{account_id}/ticks", json=_tick("2026-03-02T15:00:00"),
    )
    assert response.status_code == 200, response.text
    rows = application.state.storage.list_paper_equity(account_id)
    assert rows and rows[-1]["repo_income"] == 0.0
    assert rows[-1]["cash"] == pytest.approx(365_000.0)
    metrics = client.get(f"/api/paper/accounts/{account_id}/metrics").json()["metrics"]
    assert metrics["repo_income_total"] == 0.0


# ------------------------------------------------------------ /metrics -------

def test_metrics_repo_income_total_zero_without_snapshots(client, account_id):
    body = client.get(f"/api/paper/accounts/{account_id}/metrics").json()
    assert body["metrics"]["repo_income_total"] == 0.0


def test_metrics_repo_income_total_sums_daily_snapshots(application, client, account_id):
    """直接落库两日快照：repo_income_total = 当日最后一条 repo_income 的合计。"""
    storage = application.state.storage
    storage.save_paper_equity(account_id, _row(
        "2026-03-02", "2026-03-02T15:00:00", repo_income=6.35,
    ))
    # 同日更晚一条覆盖当日口径（沿用同一收益），不应被重复计入。
    storage.save_paper_equity(account_id, _row(
        "2026-03-02", "2026-03-02T15:05:00", repo_income=6.35,
    ))
    storage.save_paper_equity(account_id, _row(
        "2026-03-03", "2026-03-03T15:00:00", repo_income=6.36,
    ))

    metrics = client.get(f"/api/paper/accounts/{account_id}/metrics").json()["metrics"]
    assert metrics["repo_income_total"] == pytest.approx(12.71)
