"""回测耗时日志后端接线：落库 + 查询端点 + 级联删除。

覆盖：
- 漏斗保存路径（POST /api/backtests/funnel）把报告 ``data_info.perf_timings``
  逐 operation 落库，且不混进 ``backtests.payload``；
- ``GET /api/backtests/{id}/perf-logs`` 按 total_ms 降序读回，附 total_ms 汇总；
- 没跑过埋点的旧报告返回 ``{logs: [], total_ms: 0}`` 而非 404；
- ``DELETE /api/backtests/{id}`` 级联清理耗时行（删后 perf-logs 返回空）。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app


def _perf_timings() -> dict:
    """构造一份 drain() 口径的耗时聚合（见 perf_timing.PerfTimingsCollector.drain）。"""
    return {
        # 放一个高频但单次不慢的操作：只有无条件聚合，无慢样本。
        "prepare_data": {
            "count": 1, "total_seconds": 2.0, "max_seconds": 2.0,
            "mean_seconds": 2.0, "slow_samples": [],
        },
        # 放一个含慢样本的操作：慢样本带 detail（日期/标的），验证透传。
        "screen_daily": {
            "count": 120, "total_seconds": 30.5, "max_seconds": 6.0,
            "mean_seconds": 0.25,
            "slow_samples": [
                {"seconds": 6.0, "detail": {"date": "2026-03-05", "symbol": "300001"}},
                {"seconds": 5.5, "detail": {"date": "2026-03-06", "symbol": "300002"}},
            ],
        },
    }


def _report(report_id: str) -> dict:
    """最小可落库报告，data_info 里挂上 perf_timings。"""
    return {
        "id": report_id,
        "name": "耗时日志测试",
        "status": "COMPLETED",
        "created_at": "2026-12-01T10:00:00",
        "config": {},
        "metrics": {},
        "equity_curve": [],
        "trades": [], "orders": [], "rounds": [], "events": [], "warnings": [],
        "data_info": {"mode": "single", "perf_timings": _perf_timings()},
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


def _seed_via_funnel(application, monkeypatch, report_id: str) -> None:
    """替身漏斗回测：返回带 perf_timings 的报告，走真实保存路径落库。"""
    def fake_run_funnel_backtest(**_kwargs):
        return _report(report_id)

    monkeypatch.setattr(main_module, "run_funnel_backtest", fake_run_funnel_backtest)
    # create_funnel_backtest 需要 boards；替身不真跑，随便给一个板块。
    response = TestClient(application).post("/api/backtests/funnel", json={
        "name": "耗时日志测试", "initial_cash": 1_000_000,
        "start_date": "2026-01-01", "end_date": "2026-03-31",
        "screener": {"boards": ["创业板"]}, "config": {},
    })
    assert response.status_code == 200, response.text


def test_perf_logs_persisted_and_readable(api, monkeypatch):
    """保存路径把 perf_timings 落库；查询端点读回并按 total_ms 降序汇总。"""
    application, client = api
    _seed_via_funnel(application, monkeypatch, "bt-perf-001")

    body = client.get("/api/backtests/bt-perf-001/perf-logs")
    assert body.status_code == 200, body.text
    data = body.json()

    # total_ms = 2.0s + 30.5s = 32500ms
    assert data["total_ms"] == pytest.approx(32500.0)
    # 按 total_ms 降序：screen_daily(30500) 在 prepare_data(2000) 前。
    assert [row["operation"] for row in data["logs"]] == ["screen_daily", "prepare_data"]
    screen = data["logs"][0]
    assert screen["count"] == 120
    assert screen["total_ms"] == pytest.approx(30500.0)
    assert screen["max_ms"] == pytest.approx(6000.0)
    # 慢样本整体入库并反序列化回 list，detail 透传。
    assert screen["slow_samples"][0]["detail"]["symbol"] == "300001"

    # perf_timings 不混进报告 payload。
    stored = application.state.storage.get_backtest("bt-perf-001")
    assert "perf_timings" not in (stored.get("data_info") or {})


def test_perf_logs_empty_for_legacy_report(api):
    """没跑过埋点的旧报告：返回空列表 + 0，而非 404。"""
    application, client = api
    application.state.storage.save_backtest({
        "id": "bt-legacy", "name": "旧报告", "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00", "config": {}, "metrics": {},
        "equity_curve": [], "trades": [], "orders": [], "rounds": [],
        "events": [], "warnings": [], "data_info": {"mode": "single"},
    })
    body = client.get("/api/backtests/bt-legacy/perf-logs")
    assert body.status_code == 200, body.text
    assert body.json() == {"logs": [], "total_ms": 0}


def test_delete_report_cascades_perf_logs(api, monkeypatch):
    """删除报告级联清理耗时行：删后 perf-logs 返回空。"""
    application, client = api
    _seed_via_funnel(application, monkeypatch, "bt-perf-del")

    before = client.get("/api/backtests/bt-perf-del/perf-logs").json()
    assert before["logs"], "删除前应有耗时行"

    deleted = client.delete("/api/backtests/bt-perf-del")
    assert deleted.status_code == 200, deleted.text

    after = client.get("/api/backtests/bt-perf-del/perf-logs")
    assert after.status_code == 200, after.text
    assert after.json() == {"logs": [], "total_ms": 0}
