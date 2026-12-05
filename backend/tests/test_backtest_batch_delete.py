"""批次删除 / 报告批量删除。

覆盖：
- ``SQLiteStorage.delete_backtests``：批量删报告 + 级联清 checkpoints / jobs，
  含部分存在、空列表。
- ``BacktestJobManager.delete_batch``：COMPLETED 批次作业连带删 N 份逐账户报告、
  检查点、作业行；非批次 / RUNNING / 不存在的边界。
- ``DELETE /api/backtests/jobs/{id}/batch`` 与 ``POST /api/backtests/batch-delete``
  端点：正常删除、跳过运行中、空 / 未知 ids 容错。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.backtest_jobs import BacktestJobManager
from app.main import create_app
from app.storage import SQLiteStorage


def _report(report_id: str, name: str = "批次报告") -> dict:
    """构造一份最小可落库报告。"""
    return {
        "id": report_id,
        "name": name,
        "status": "COMPLETED",
        "created_at": "2026-11-13T00:00:00",
        "config": {},
        "metrics": {},
        "equity_curve": [],
        "trades": [],
        "orders": [],
        "rounds": [],
        "events": [],
        "warnings": [],
        "data_info": {"mode": "single"},
    }


def _batch_result(account_ids: list[str]) -> dict:
    """构造批次作业的 result 摘要：逐账户报告 id 是唯一关联线索。"""
    return {
        "batch": True,
        "name": "多账户批次",
        "accounts": [
            {"id": account_id, "index": index, "name": f"账户{index + 1}"}
            for index, account_id in enumerate(account_ids)
        ],
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


# ---------------------------------------------------------------------------
# SQLiteStorage.delete_backtests
# ---------------------------------------------------------------------------


def test_delete_backtests_removes_and_cascades(tmp_path):
    storage = SQLiteStorage(tmp_path / "app.db")
    storage.save_backtest(_report("bt-1"))
    storage.save_backtest(_report("bt-2"))
    for rid in ("bt-1", "bt-2"):
        storage.create_job({
            "id": rid, "name": "任务", "status": "COMPLETED", "progress": 100.0,
            "params": {}, "created_at": "2026-11-13T00:00:00",
            "updated_at": "2026-11-13T00:00:00",
        })
        storage.save_checkpoint(rid, "2026-11-13", 1, {}, {}, {})

    deleted = storage.delete_backtests(["bt-1", "bt-2"])
    assert deleted == 2
    assert storage.get_backtest("bt-1") is None
    assert storage.get_backtest("bt-2") is None
    assert storage.get_job("bt-1") is None
    assert storage.get_checkpoint("bt-1") is None


def test_delete_backtests_partial_existing(tmp_path):
    storage = SQLiteStorage(tmp_path / "app.db")
    storage.save_backtest(_report("bt-exists"))
    deleted = storage.delete_backtests(["bt-exists", "bt-missing"])
    assert deleted == 1
    assert storage.get_backtest("bt-exists") is None


def test_delete_backtests_empty_returns_zero(tmp_path):
    storage = SQLiteStorage(tmp_path / "app.db")
    assert storage.delete_backtests([]) == 0
    assert storage.delete_backtests([""]) == 0


# ---------------------------------------------------------------------------
# BacktestJobManager.delete_batch
# ---------------------------------------------------------------------------


def _seed_batch_job(storage: SQLiteStorage, job_id: str, account_ids: list[str],
                    status: str = "COMPLETED") -> None:
    storage.create_job({
        "id": job_id, "name": "批次", "status": status, "progress": 100.0,
        "params": {}, "created_at": "2026-11-13T00:00:00",
        "updated_at": "2026-11-13T00:00:00",
    })
    if status == "COMPLETED":
        storage.update_job(job_id, result=_batch_result(account_ids))
    for rid in account_ids:
        storage.save_backtest(_report(rid))


def test_delete_batch_removes_reports_job_and_checkpoint(api):
    application, _client = api
    storage = application.state.storage
    manager = BacktestJobManager(storage, lambda params, name: None)
    account_ids = ["bt-a", "bt-b", "bt-c"]
    _seed_batch_job(storage, "job-batch", account_ids)
    storage.save_checkpoint("job-batch", "2026-11-13", 5, {}, {}, {})

    result = manager.delete_batch("job-batch")
    assert result == {"job_id": "job-batch", "deleted_reports": 3, "deleted": True}
    for rid in account_ids:
        assert storage.get_backtest(rid) is None
    assert storage.get_job("job-batch") is None
    assert storage.get_checkpoint("job-batch") is None


def test_delete_batch_rejects_non_batch_job(api):
    application, _client = api
    storage = application.state.storage
    manager = BacktestJobManager(storage, lambda params, name: None)
    # 单账户作业：没有 result.batch。
    storage.create_job({
        "id": "job-single", "name": "单账户", "status": "COMPLETED", "progress": 100.0,
        "params": {}, "created_at": "2026-11-13T00:00:00",
        "updated_at": "2026-11-13T00:00:00",
    })
    with pytest.raises(ValueError, match="不是多账户批次"):
        manager.delete_batch("job-single")


def test_delete_batch_rejects_running(api):
    application, _client = api
    storage = application.state.storage
    manager = BacktestJobManager(storage, lambda params, name: None)
    _seed_batch_job(storage, "job-running", ["bt-x"], status="RUNNING")
    with pytest.raises(ValueError, match="不可删除"):
        manager.delete_batch("job-running")
    assert storage.get_job("job-running") is not None


def test_delete_batch_missing_raises_keyerror(api):
    application, _client = api
    manager = BacktestJobManager(application.state.storage, lambda params, name: None)
    with pytest.raises(KeyError):
        manager.delete_batch("job-nope")


# ---------------------------------------------------------------------------
# DELETE /api/backtests/jobs/{id}/batch
# ---------------------------------------------------------------------------


def test_endpoint_delete_batch_success(api):
    application, client = api
    storage = application.state.storage
    account_ids = ["bt-ep-1", "bt-ep-2"]
    _seed_batch_job(storage, "job-ep", account_ids)

    response = client.delete("/api/backtests/jobs/job-ep/batch")
    assert response.status_code == 200, response.text
    assert response.json()["deleted_reports"] == 2
    for rid in account_ids:
        assert storage.get_backtest(rid) is None


def test_endpoint_delete_batch_not_found(api):
    _application, client = api
    assert client.delete("/api/backtests/jobs/job-nope/batch").status_code == 404


# ---------------------------------------------------------------------------
# POST /api/backtests/batch-delete
# ---------------------------------------------------------------------------


def test_batch_delete_endpoint_deletes_and_skips_running(api):
    application, client = api
    storage = application.state.storage
    storage.save_backtest(_report("bt-del-1"))
    storage.save_backtest(_report("bt-del-2"))
    # 运行中的报告应被跳过。
    storage.save_backtest(_report("bt-run"))
    storage.create_job({
        "id": "bt-run", "name": "运行中", "status": "RUNNING", "progress": 10.0,
        "params": {}, "created_at": "2026-11-13T00:00:00",
        "updated_at": "2026-11-13T00:00:00",
    })

    response = client.post(
        "/api/backtests/batch-delete",
        json={"ids": ["bt-del-1", "bt-del-2", "bt-run", "bt-unknown"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"deleted": 2, "skipped": 2}
    assert storage.get_backtest("bt-del-1") is None
    assert storage.get_backtest("bt-run") is not None


def test_batch_delete_endpoint_empty_and_invalid_ids(api):
    _application, client = api
    assert client.post("/api/backtests/batch-delete", json={"ids": []}).json() == {
        "deleted": 0, "skipped": 0,
    }
    assert client.post(
        "/api/backtests/batch-delete", json={"ids": ["nope-1", "nope-2"]},
    ).json() == {"deleted": 0, "skipped": 2}
    # ids 非数组 → 400。
    assert client.post("/api/backtests/batch-delete", json={"ids": "bt-1"}).status_code == 400
