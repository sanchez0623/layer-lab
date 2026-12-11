"""手工选股回测 API（mode=manual）与标的档案/搜索端点测试。

覆盖：
- POST /api/backtests/jobs mode=manual 的校验链：symbols 必填 / 代码规范化去重 /
  非双创 400 / 无日线 400 / pick_index 越界 400 / funnel 拒绝 symbols；
- 契约透传：规范化后的标准代码回写 params，symbols/index_gate/first_day_entry
  传给引擎工厂，manual 强制不建 ScreenCache / L1 指标槽；
- GET /api/symbols/{symbol}/profile 的异常映射（400/404）与参数透传；
- GET /api/symbols/search 的分页信封与 q 校验。

引擎用毫秒级替身替换（真实引擎生命周期由 T1 的 test_backtest_manual 覆盖），
本文件只验证「API 层契约」。数据用 tmp_path 造的小 quan parquet 目录，不联网。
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
    """小 quan 数据目录：双创有日线、主板只有代码、300008 有代码无日线。"""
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
    add_stock("300002", 50.0)
    add_stock("688001", 80.0)
    add_stock("600000", 10.0)    # 沪市主板：不进双创代码表
    add_stock("300009", 20.0)    # 退市样本
    _write_parquet(root / "daily.parquet", daily, DAILY_SCHEMA)
    _write_parquet(root / "adj_factor.parquet", adj, ADJ_SCHEMA)
    _write_parquet(root / "stock_basic.parquet", [
        {"code": "300001", "name": "创业一号", "st": False, "list_date": "2020-01-02", "delisted": False},
        {"code": "300002", "name": "*ST创业二", "st": True, "list_date": "2015-06-01", "delisted": False},
        {"code": "688001", "name": "科创一号", "st": False, "list_date": "2019-07-22", "delisted": False},
        {"code": "600000", "name": "浦发银行", "st": False, "list_date": "1999-11-10", "delisted": False},
        {"code": "300008", "name": "无日线样本", "st": False, "list_date": "2021-05-06", "delisted": False},
        {"code": "300009", "name": "退市样本", "st": False, "list_date": "2010-01-04", "delisted": True},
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
# 1) 手工模式端到端：接受规范化后的标的并完成
# ---------------------------------------------------------------------------


def test_manual_job_accepts_and_completes(quan_dir, tmp_path, monkeypatch):
    application, client = _make_app(quan_dir, tmp_path, monkeypatch)
    captured = _install_stub_builder(application)

    submitted = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "手工回测", "initial_cash": 1_000_000,
        "symbols": ["300001", "688001", "300001"],   # 重复 + 6 位代码
        "config": {},
    })
    assert submitted.status_code == 202, submitted.text
    job = _wait_terminal(client, submitted.json()["job_id"])
    assert job["status"] == "COMPLETED"

    params = captured["params"]
    # 重复代码去重保序、统一成标准代码（sz./sh. 前缀）
    assert params["symbols"] == ["sz.300001", "sh.688001"]
    assert params["mode"] == "manual"
    assert params["index_gate"] == "auto"
    assert params["first_day_entry"] is True


# ---------------------------------------------------------------------------
# 2) symbols 必填
# ---------------------------------------------------------------------------


def test_manual_requires_symbols(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "空标的", "symbols": [],
    })
    assert response.status_code == 400
    assert "至少" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 3) 非法代码格式 → 400
# ---------------------------------------------------------------------------


def test_manual_rejects_invalid_symbol(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    for bad in ("abc", "12345", "600000.SH.SZ"):
        response = client.post("/api/backtests/jobs", json={
            "mode": "manual", "name": "非法代码", "symbols": [bad],
        })
        assert response.status_code == 400, (bad, response.text)


# ---------------------------------------------------------------------------
# 4) 非双创标的 → 400（含主板 600000，即使本地有日线）
# ---------------------------------------------------------------------------


def test_manual_rejects_non_gem_star(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "主板", "symbols": ["600000"],
    })
    assert response.status_code == 400
    assert "仅支持创业板/科创板" in response.json()["detail"]

    # 混入一只主板也要整单拒绝（不能只回测其中一只）
    mixed = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "混合", "symbols": ["300001", "600000"],
    })
    assert mixed.status_code == 400


# ---------------------------------------------------------------------------
# 5) 本地无日线数据 → 400
# ---------------------------------------------------------------------------


def test_manual_rejects_symbol_without_daily(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "无日线", "symbols": ["300008"],
    })
    assert response.status_code == 400
    assert "没有可用数据" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 6) 每账户 pick_index 不能超过手工标的数量
# ---------------------------------------------------------------------------


def test_manual_pick_index_out_of_range(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "越界名次",
        "symbols": ["300001", "688001"],
        "accounts": [{"name": "账户A", "initial_cash": 1_000_000, "pick_index": 3}],
    })
    assert response.status_code == 400
    assert "超过手工标的数量" in response.json()["detail"]

    # 名次不越过标的数量即可提交（多账户各取一只）。
    application, client2 = _make_app(quan_dir, tmp_path, monkeypatch)
    _install_stub_builder(application)
    accepted = client2.post("/api/backtests/jobs", json={
        "mode": "manual", "name": "多账户",
        "symbols": ["300001", "688001"],
        "accounts": [
            {"name": "账户A", "initial_cash": 1_000_000, "pick_index": 1},
            {"name": "账户B", "initial_cash": 2_000_000, "pick_index": 2},
        ],
    })
    assert accepted.status_code == 202, accepted.text
    assert _wait_terminal(client2, accepted.json()["job_id"])["status"] == "COMPLETED"


# ---------------------------------------------------------------------------
# 7) funnel 模式拒绝非空 symbols
# ---------------------------------------------------------------------------


def test_funnel_rejects_symbols(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    response = client.post("/api/backtests/jobs", json={
        "mode": "funnel", "name": "漏斗",
        "screener": {"boards": ["创业板"]},
        "symbols": ["300001"],
    })
    assert response.status_code == 400
    assert "不支持手工指定标的" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 8) 契约：manual 透传 symbols/index_gate/first_day_entry，且不建缓存
# ---------------------------------------------------------------------------


def test_manual_builder_passes_contract_and_skips_caches(quan_dir, tmp_path, monkeypatch):
    import app.main as main_module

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
            "index_gate": index_gate, "first_day_entry": first_day_entry,
            "random_pick": random_pick, "seed": seed, "universe": universe,
        })
        return object()

    monkeypatch.setattr(main_module, "build_funnel_engine", fake_build_funnel_engine)
    params = {
        "mode": "manual", "name": "手工", "initial_cash": 1_000_000,
        "start_date": "2024-01-01", "end_date": "2024-06-30",
        "config": {}, "fees": None, "screener": None,
        "accounts": [{"name": "账户A", "initial_cash": 1_000_000, "pick_index": 1}],
        "symbols": ["sz.300001", "sh.688001"],
        "index_gate": "off", "first_day_entry": False,
    }
    execution = application.state.backtest_jobs._builder(params, {}, None, None)

    assert captured["symbols"] == ["sz.300001", "sh.688001"]
    assert captured["index_gate"] == "off"
    assert captured["first_day_entry"] is False
    # manual 不建作业级选股缓存与 L1 指标表（大表纯浪费内存）。
    assert captured["screen_cache"] is None
    assert captured["l1_metrics_slot"] is None
    # 账户规格里统一注入三参数（进程级并行路径同样从这里取）。
    account = captured["account"]
    assert account["symbols"] == ["sz.300001", "sh.688001"]
    assert account["index_gate"] == "off"
    assert account["first_day_entry"] is False
    assert account["start_date"] == "2024-01-01"
    assert len(execution.engines) == 1


# ---------------------------------------------------------------------------
# 11) 标的搜索：分页信封 + q 校验
# ---------------------------------------------------------------------------


def test_symbols_search_api(quan_dir, tmp_path, monkeypatch):
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)

    by_code = client.get("/api/symbols/search?q=300001")
    assert by_code.status_code == 200, by_code.text
    body = by_code.json()
    assert body["total"] == 1 and body["page"] == 1
    item = body["items"][0]
    assert item == {
        "symbol": "sz.300001", "code": "300001", "name": "创业一号",
        "board": "创业板", "exchange": "sz",
    }

    # 名称子串（只含双创代码表；600000 主板不出现）
    by_name = client.get("/api/symbols/search?q=创业").json()
    assert {row["code"] for row in by_name["items"]} == {"300001", "300002"}

    # 服务端分页信封
    paged = client.get("/api/symbols/search?q=300&page=1&page_size=1").json()
    assert paged["total"] == 4 and paged["total_pages"] == 4
    assert paged["has_next"] is True and len(paged["items"]) == 1
    assert client.get("/api/symbols/search?q=300&page_size=201").status_code == 422

    # q 必填 / 全空白 → 400
    assert client.get("/api/symbols/search").status_code == 422
    assert client.get("/api/symbols/search?q=%20%20").status_code == 400


# ---------------------------------------------------------------------------
# 12) 标的档案端点：异常映射 + 参数透传（依赖 T1 的 app.symbols 模块）
# ---------------------------------------------------------------------------


def test_symbol_profile_endpoint_maps_errors_and_passes_args(quan_dir, tmp_path, monkeypatch):
    symbols_module = pytest.importorskip("app.symbols")
    _, client = _make_app(quan_dir, tmp_path, monkeypatch)
    calls: list[dict] = []

    def fake_profile(store, market, raw, *, start_date=None, end_date=None, include_quote=False):
        calls.append({
            "raw": raw, "start_date": start_date, "end_date": end_date,
            "include_quote": include_quote,
        })
        if raw == "bad-code":
            raise ValueError("标的代码不合法")
        if raw == "300999":
            raise LookupError("本地没有任何记录")
        return {"symbol": "sz.300001", "code": "300001", "backtestable": True}

    monkeypatch.setattr(symbols_module, "build_symbol_profile", fake_profile)

    ok = client.get(
        "/api/symbols/300001/profile?start_date=2024-01-01&end_date=2024-06-30&include_quote=true"
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["symbol"] == "sz.300001"
    assert calls[-1] == {
        "raw": "300001", "start_date": "2024-01-01", "end_date": "2024-06-30",
        "include_quote": True,
    }

    assert client.get("/api/symbols/bad-code/profile").status_code == 400
    assert client.get("/api/symbols/300999/profile").status_code == 404
    # include_quote 默认 false（离线可用）
    assert client.get("/api/symbols/300001/profile").status_code == 200
    assert calls[-1]["include_quote"] is False
