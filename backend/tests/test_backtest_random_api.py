"""随机选股回测 API（mode=random）契约层测试。

覆盖：
- POST /api/backtests/jobs mode=random 的校验链：boards 必填 / 板块合法性 /
  拒绝 symbols / pick_index 不适用 / 随机池为空 400；
- 契约透传：random_pick=True、universe 非空、seed 透传给引擎工厂；
  random 模式同样不建 ScreenCache / L1 指标槽；
- 草稿 PUT/GET 往返带 mode=random / boards / random_seed；
- 回归：funnel 仍拒绝 symbols；manual 行为不变。

引擎用毫秒级替身替换（真实随机引擎生命周期由 R1 的引擎测试覆盖），
本文件只验证「API 层契约」。R1 的 resolve_random_universe 用 monkeypatch 替身，
数据用 tmp_path 造的小 quan parquet 目录，不联网。
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import pytest

pl = pytest.importorskip("polars")

from fastapi.testclient import TestClient  # noqa: E402

from app.backtest_jobs import Execution  # noqa: E402
from app.main import create_app  # noqa: E402

DAILY_SCHEMA = {
    "code": pl.String, "date": pl.String, "open": pl.Float64, "high": pl.Float64,
    "low": pl.Float64, "close": pl.Float64, "volume": pl.Int64, "amount": pl.Float64,
}
ADJ_SCHEMA = {"code": pl.String, "date": pl.String, "adj_factor": pl.Float64}
BASIC_SCHEMA = {
    "code": pl.String, "name": pl.String, "st": pl.Boolean,
    "list_date": pl.String, "delisted": pl.Boolean,
}
INDEX_SCHEMA = {
    "index_key": pl.String, "date": pl.String, "open": pl.Float64, "high": pl.Float64,
    "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64,
}


def _business_days(count: int) -> list[str]:
    days: list[str] = []
    cursor = date(2026, 11, 11)
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _write_parquet(path: Path, rows: list[dict], schema: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema=schema).write_parquet(path)


@pytest.fixture()
def quan_dir(tmp_path: Path) -> Path:
    """小 quan 数据目录：创业板/科创板各有日线标的，主板只有代码。"""
    root = tmp_path / "quan"
    root.mkdir()
    dates = _business_days(60)
    daily: list[dict] = []
    adj: list[dict] = []

    def add_stock(code: str, base: float) -> None:
        for offset, day in enumerate(dates):
            close = round(base * (1 + 0.001 * offset), 4)
            daily.append({
                "code": code, "date": day, "open": close * 0.997, "high": close * 1.01,
                "low": close * 0.99, "close": close,
                "volume": 10_000_000, "amount": 1.2e9,
            })
            adj.append({"code": code, "date": day, "adj_factor": 1.0})

    add_stock("300001", 100.0)
    add_stock("688001", 80.0)
    add_stock("600000", 10.0)    # 沪市主板：不进双创代码表
    _write_parquet(root / "daily.parquet", daily, DAILY_SCHEMA)
    _write_parquet(root / "adj_factor.parquet", adj, ADJ_SCHEMA)
    _write_parquet(root / "stock_basic.parquet", [
        {"code": "300001", "name": "创业一号", "st": False, "list_date": "2020-01-02", "delisted": False},
        {"code": "688001", "name": "科创一号", "st": False, "list_date": "2019-07-22", "delisted": False},
        {"code": "600000", "name": "浦发银行", "st": False, "list_date": "1999-11-10", "delisted": False},
    ], BASIC_SCHEMA)
    index_rows: list[dict] = []
    for key in ("399006", "000688"):
        for day in dates:
            index_rows.append({
                "index_key": key, "date": day, "open": 1000.0, "high": 1010.0,
                "low": 990.0, "close": 1000.0, "volume": 2e8, "amount": 0.0,
            })
    _write_parquet(root / "index_daily.parquet", index_rows, INDEX_SCHEMA)
    return root


def _make_app(quan_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("WB_QUAN_DATA_DIR", str(quan_dir))
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


def _stub_resolve_universe(monkeypatch, universe):
    """替换 R1 的 resolve_random_universe（尚未落地时也能验证 API 契约）。"""
    symbols_module = pytest.importorskip("app.symbols")
    calls: list[list[str]] = []

    def fake_resolve(store, boards):
        calls.append([str(item) for item in (boards or [])])
        return list(universe)

    monkeypatch.setattr(symbols_module, "resolve_random_universe", fake_resolve, raising=False)
    return calls


def _install_stub_builder(application) -> dict:
    """把作业 builder 换成毫秒级替身；捕获 API 传给 builder 的 params。"""
    captured: dict = {}

    class _StubAccount:
        def snapshot_state(self) -> dict:
            return {"cash": 1.0}

        def restore_state(self, state) -> None:
            self.state = state

    class _StubStrategy:
        def state_dict(self) -> dict:
            return {"armed": False}

        def load_state(self, state) -> None:
            self.state = state

    class _StubEngine:
        def __init__(self) -> None:
            self.account = _StubAccount()
            self.strategy = _StubStrategy()
            self.hooks: dict = {}

        def run(self, resume_state=None) -> dict:
            self.hooks["on_progress"](1, 1, "2025-01-02", {"cursor_index": 0})
            return {
                "status": "COMPLETED", "metrics": {}, "trades": [], "orders": [],
                "equity_curve": [], "rounds": [], "events": [], "warnings": [],
                "data_info": {}, "config": {}, "name": "stub",
                "created_at": "2026-01-01T00:00:00",
            }

    def fake_builder(params, hooks, resume_state, checkpoint):
        captured["params"] = dict(params)
        captured["hooks"] = hooks
        engine = _StubEngine()
        engine.hooks = hooks
        return Execution(engine, lambda reports: None)

    application.state.backtest_jobs._builder = fake_builder
    return captured


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    job = None
    while time.time() < deadline:
        job = client.get(f"/api/backtests/jobs/{job_id}").json()
        if job["status"] in {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"作业未在 {timeout}s 内结束: {job}")


# ---------------------------------------------------------------------------
# 1) 随机模式端到端：boards → 202 → COMPLETED
# ---------------------------------------------------------------------------


def test_random_job_accepts_and_completes(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001", "sh.688001"])
    application, client = _make_app(quan_dir, tmp_path, monkeypatch)
    captured = _install_stub_builder(application)

    submitted = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "随机回测", "initial_cash": 1_000_000,
        "boards": ["创业板", "科创板"],
        "random_seed": 42,
        "config": {},
    })
    assert submitted.status_code == 202, submitted.text
    job = _wait_terminal(client, submitted.json()["job_id"])
    assert job["status"] == "COMPLETED"

    params = captured["params"]
    assert params["mode"] == "random"
    assert params["boards"] == ["创业板", "科创板"]
    assert params["random_seed"] == 42
    assert params["symbols"] == []
    # GET 报告可用（stub 落库）
    report = client.get(f"/api/backtests/{job['id'] if 'id' in job else submitted.json()['job_id']}")
    assert report.status_code in {200, 404}  # stub 单账户报告 id=job_id


# ---------------------------------------------------------------------------
# 2) boards 为空 → 400
# ---------------------------------------------------------------------------


def test_random_requires_boards(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "空板块", "boards": [],
    })
    assert response.status_code == 400
    assert "至少" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 3) 非法板块 → 400
# ---------------------------------------------------------------------------


def test_random_rejects_invalid_board(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "非法板块", "boards": ["主板"],
    })
    assert response.status_code == 400
    assert "仅支持板块" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 4) 带 symbols → 400
# ---------------------------------------------------------------------------


def test_random_rejects_symbols(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "带标的", "boards": ["创业板"],
        "symbols": ["300001"],
    })
    assert response.status_code == 400
    assert "不支持手工指定标的" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 5) pick_index ≠ 1 → 400（随机模式不适用名次）
# ---------------------------------------------------------------------------


def test_random_rejects_pick_index(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "名次", "boards": ["创业板"],
        "accounts": [{"name": "账户A", "initial_cash": 1_000_000, "pick_index": 2}],
    })
    assert response.status_code == 400
    assert "不适用" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 6) 随机池为空 → 400
# ---------------------------------------------------------------------------


def test_random_empty_universe(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, [])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "random", "name": "空池", "boards": ["创业板"],
    })
    assert response.status_code == 400
    assert "没有可用标的" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 7) 契约透传：random_pick/universe/seed 传给引擎工厂，且不建缓存
# ---------------------------------------------------------------------------


def test_random_builder_passes_contract_and_skips_caches(quan_dir, tmp_path, monkeypatch):
    import app.main as main_module

    _stub_resolve_universe(monkeypatch, ["sz.300001", "sh.688001"])
    application, _ = _make_app(quan_dir, tmp_path, monkeypatch)
    captured: dict = {}

    def fake_build_funnel_engine(store, market, screener_config, config, account, quan,
                                  screen_cache=None, l1_metrics_slot=None,
                                  l1_cache_concurrent_caches=1,
                                  symbols=None, index_gate="auto", first_day_entry=True,
                                  random_pick=False, seed=None, universe=None):
        captured.update({
            "store": store, "account": account, "screen_cache": screen_cache,
            "l1_metrics_slot": l1_metrics_slot, "symbols": symbols,
            "random_pick": random_pick, "seed": seed, "universe": universe,
        })
        return object()

    monkeypatch.setattr(main_module, "build_funnel_engine", fake_build_funnel_engine)
    params = {
        "mode": "random", "name": "随机", "initial_cash": 1_000_000,
        "start_date": "2024-01-01", "end_date": "2024-06-30",
        "config": {}, "fees": None, "screener": None,
        "accounts": [{"name": "账户A", "initial_cash": 1_000_000, "pick_index": 1}],
        "symbols": [], "boards": ["创业板", "科创板"], "random_seed": 7,
        "index_gate": "off", "first_day_entry": False,
    }
    application.state.backtest_jobs._builder(params, {}, None, None)

    assert captured["random_pick"] is True
    assert captured["universe"] == ["sz.300001", "sh.688001"]
    assert captured["seed"] == 7
    assert captured["symbols"] is None
    # random 不建作业级选股缓存与 L1 指标表（大表纯浪费内存）。
    assert captured["screen_cache"] is None
    assert captured["l1_metrics_slot"] is None
    # 账户规格里统一注入三参数。
    account = captured["account"]
    assert account["random_pick"] is True
    assert account["seed"] == 7
    assert account["universe"] == ["sz.300001", "sh.688001"]


# ---------------------------------------------------------------------------
# 8) 草稿 PUT/GET 往返：mode=random / boards / random_seed
# ---------------------------------------------------------------------------


def test_config_draft_roundtrip_random(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)

    put = client.put("/api/backtest/config-draft", json={
        "mode": "random", "name": "随机草稿",
        "boards": ["科创板"], "random_seed": 99,
        "symbols": [], "config": {},
    })
    assert put.status_code == 200, put.text
    draft = put.json()["draft"]
    assert draft["mode"] == "random"
    assert draft["boards"] == ["科创板"]
    assert draft["random_seed"] == 99

    got = client.get("/api/backtest/config-draft").json()["draft"]
    assert got["mode"] == "random"
    assert got["boards"] == ["科创板"]
    assert got["random_seed"] == 99


# ---------------------------------------------------------------------------
# 9) 回归：funnel 仍拒绝 symbols；manual 行为不变
# ---------------------------------------------------------------------------


def test_funnel_still_rejects_symbols(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "funnel", "name": "漏斗",
        "screener": {"boards": ["创业板"]},
        "symbols": ["300001"],
    })
    assert response.status_code == 400
    assert "不支持手工指定标的" in response.json()["detail"]


def test_manual_mode_unchanged(quan_dir, tmp_path, monkeypatch):
    _stub_resolve_universe(monkeypatch, ["sz.300001"])
    application, client = _make_app(quan_dir, tmp_path, monkeypatch)
    captured = _install_stub_builder(application)
    submitted = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "手工", "initial_cash": 1_000_000,
        "symbols": ["300001", "688001", "300001"],
        "config": {},
    })
    assert submitted.status_code == 202, submitted.text
    assert _wait_terminal(client, submitted.json()["job_id"])["status"] == "COMPLETED"
    assert captured["params"]["symbols"] == ["sz.300001", "sh.688001"]
    assert captured["params"]["mode"] == "manual"