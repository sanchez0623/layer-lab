"""参数优化 API 端到端（TestClient / httpx）：param-schema / 提交 / 查询 / trial 分页 /
导出 / 取消 / 删除。

用替身 builder 替换 ``application.state.optimization_jobs``，不跑真实回测引擎
（真实引擎的优化链路另由 ``test_optimization_jobs.py`` 的调度测试 + 回测单测覆盖）。
"""

from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.optimization_jobs import OptimizationJobManager

TERMINAL = {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}

SPACE = {
    "price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]},
    "max_holding_days": {"type": "int", "values": [10, 20]},
}
BASE = {
    "mode": "funnel",
    "start_date": "2024-01-01",
    "end_date": "2024-12-31",
    "screener": {"boards": ["创业板"]},
}


def _stub_builder(state: dict):
    def builder(base, config, hooks, context):
        state["calls"].append(base.get("start_date"))
        if state.get("started") is not None:
            state["started"].set()
        if state.get("block") is not None:
            state["block"].wait(timeout=5.0)
        if hooks["should_cancel"]():
            return {"status": "CANCELLED", "metrics": {}, "equity_curve": []}
        score = round(float(config.price_take_profit) * 10
                      + float(config.max_holding_days or 0) * 0.01, 6)
        equity = [
            {"date": f"2024-01-{index:02d}",
             "equity": 1_000_000.0 * (1.0 + 0.002 * score * index)}
            for index in range(1, 41)
        ]
        return {
            "status": "COMPLETED",
            "metrics": {
                "sharpe_ratio": score, "calmar_ratio": score / 2,
                "annualized_return": score / 5, "total_return": score / 10,
                "max_drawdown": -0.1, "win_rate": 0.6, "profit_factor": 1.8,
            },
            "equity_curve": equity,
        }

    return builder


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    application = create_app()
    state: dict = {"calls": [], "block": None, "started": None}
    application.state.optimization_jobs = OptimizationJobManager(
        application.state.storage, _stub_builder(state),
    )
    client = TestClient(application)
    return client, application, state


def _wait(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get(f"/api/optimizations/{job_id}").json()
        if payload["status"] in TERMINAL:
            return payload
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 未在 {timeout}s 内进入终态")


def test_param_schema_endpoint(api):
    client, _app, _state = api
    response = client.get("/api/optimizations/param-schema")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["groups"] == ["做T", "加仓", "止盈止损", "ETF"]
    names = [field["name"] for field in payload["fields"]]
    assert "price_take_profit" in names and "etf_beta_enabled" in names
    assert "commission_rate" not in names and "slippage_bps" not in names
    price_tp = next(field for field in payload["fields"] if field["name"] == "price_take_profit")
    assert price_tp["group"] == "止盈止损" and price_tp["type"] == "float"
    assert price_tp["default"] == 0.15 and price_tp["min"] == 0.01 and price_tp["max"] == 1.0


def test_optimization_end_to_end(api):
    client, _app, state = api
    created = client.post("/api/optimizations", json={
        "name": "端到端优化", "method": "grid", "score": "sharpe_ratio",
        "base": BASE, "param_space": SPACE, "method_config": {},
    })
    assert created.status_code == 202, created.text
    view = created.json()
    for key in ("id", "name", "status", "method", "progress", "cursor",
                "created_at", "updated_at", "error", "summary"):
        assert key in view
    assert view["name"] == "端到端优化" and view["method"] == "grid"
    job_id = view["id"]

    detail = _wait(client, job_id)
    assert detail["status"] == "COMPLETED", detail
    assert detail["progress"] == 100.0
    assert detail["cursor"] == "6/6"
    summary = detail["summary"]
    assert isinstance(summary, dict)
    assert summary["method"] == "grid" and summary["n_trials"] == 6
    assert summary["best"]["params"] == {"price_take_profit": 0.2, "max_holding_days": 20}
    assert summary["best"]["score"] == pytest.approx(2.2)
    assert summary["verdict"] in {"robust", "fragile", "overfit"}
    assert "thresholds" in summary and "stability" in summary
    assert summary["pbo_detail"]["n_strategies"] == 6

    # 列表分页信封
    listing = client.get("/api/optimizations", params={"page": 1, "page_size": 10}).json()
    assert set(listing) >= {"items", "total", "page", "page_size", "total_pages",
                            "has_prev", "has_next"}
    assert listing["total"] == 1 and listing["items"][0]["id"] == job_id

    # trial 分页（可带 fold_index）
    trials = client.get(f"/api/optimizations/{job_id}/trials",
                        params={"page": 1, "page_size": 2, "fold_index": 0}).json()
    assert trials["total"] == 6 and len(trials["items"]) == 2
    assert trials["has_next"] is True
    first = trials["items"][0]
    assert "daily_returns" not in first  # 列表不带日收益明细
    assert first["params"] and first["metrics"] and first["returns_stats"]
    page3 = client.get(f"/api/optimizations/{job_id}/trials",
                       params={"page": 3, "page_size": 2}).json()
    assert len(page3["items"]) == 2 and page3["has_next"] is False

    # 导出
    csv_response = client.get(f"/api/optimizations/{job_id}/export", params={"format": "csv"})
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    body = csv_response.content.decode("utf-8-sig")
    assert body.splitlines()[0].startswith("fold_index,trial_index,is_oos,score,params")
    assert len(body.strip().splitlines()) == 7  # 表头 + 6 行
    json_response = client.get(f"/api/optimizations/{job_id}/export", params={"format": "json"})
    assert json_response.status_code == 200
    exported = json.loads(json_response.content)
    assert exported["job"]["id"] == job_id
    assert len(exported["trials"]) == 6
    assert "daily_returns" in exported["trials"][0]

    # 取消（任务已终态 → 不生效）与删除
    cancelled = client.post(f"/api/optimizations/{job_id}/cancel").json()
    assert cancelled["cancelled"] is False
    deleted = client.delete(f"/api/optimizations/{job_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": job_id}
    assert client.get(f"/api/optimizations/{job_id}").status_code == 404
    assert client.get(f"/api/optimizations/{job_id}/trials").status_code == 404
    assert client.get(f"/api/optimizations/{job_id}/export").status_code == 404


def test_optimization_walk_forward_endpoint(api):
    client, _app, _state = api
    created = client.post("/api/optimizations", json={
        "name": "滚动优化", "method": "walk_forward", "score": "sharpe_ratio",
        "base": BASE, "param_space": SPACE,
        "method_config": {"train_days": 120, "test_days": 60, "window": "rolling"},
    })
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    detail = _wait(client, job_id)
    assert detail["status"] == "COMPLETED", detail
    summary = detail["summary"]
    assert len(summary["folds"]) == 2
    assert summary["is_oos"]["decay"] == pytest.approx(1.0)
    trials = client.get(f"/api/optimizations/{job_id}/trials",
                        params={"fold_index": 1, "page_size": 50}).json()
    assert trials["total"] == 7
    assert sum(1 for item in trials["items"] if item["is_oos"]) == 1


def test_optimization_request_validation(api):
    client, _app, _state = api
    forbidden = client.post("/api/optimizations", json={
        "name": "非法", "method": "grid", "base": BASE,
        "param_space": {"commission_rate": {"type": "float", "values": [0.001]}},
    })
    assert forbidden.status_code == 400
    assert "禁止优化" in forbidden.json()["detail"]

    over_limit = client.post("/api/optimizations", json={
        "name": "超限", "method": "grid", "base": BASE, "param_space": SPACE,
        "method_config": {"max_trials": 3},
    })
    assert over_limit.status_code == 400
    assert "超过上限" in over_limit.json()["detail"]

    bad_value = client.post("/api/optimizations", json={
        "name": "非法候选值", "method": "grid", "base": BASE,
        "param_space": {"price_take_profit": {"type": "float", "values": [5.0]}},
    })
    assert bad_value.status_code == 400

    missing_boards = client.post("/api/optimizations", json={
        "name": "缺板块", "method": "grid",
        "base": {"mode": "funnel", "start_date": "2024-01-01", "end_date": "2024-12-31"},
        "param_space": SPACE,
    })
    assert missing_boards.status_code == 400

    missing_split = client.post("/api/optimizations", json={
        "name": "缺切分日", "method": "holdout", "base": BASE, "param_space": SPACE,
    })
    assert missing_split.status_code == 400

    # 校验失败不产生任何任务
    assert client.get("/api/optimizations").json()["total"] == 0


def test_optimization_busy_and_cancel_via_api(api):
    client, _app, state = api
    state["block"] = threading.Event()
    state["started"] = threading.Event()
    created = client.post("/api/optimizations", json={
        "name": "运行中", "method": "grid", "base": BASE, "param_space": SPACE,
    })
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    assert state["started"].wait(timeout=5.0)

    busy = client.post("/api/optimizations", json={
        "name": "并发", "method": "grid", "base": BASE, "param_space": SPACE,
    })
    assert busy.status_code == 409

    running_delete = client.delete(f"/api/optimizations/{job_id}")
    assert running_delete.status_code == 409

    cancel = client.post(f"/api/optimizations/{job_id}/cancel")
    assert cancel.status_code == 200 and cancel.json()["cancelled"] is True
    state["block"].set()
    detail = _wait(client, job_id)
    assert detail["status"] == "CANCELLED", detail
    assert "续传" in detail["error"]
    # 终态后可删
    assert client.delete(f"/api/optimizations/{job_id}").status_code == 200
