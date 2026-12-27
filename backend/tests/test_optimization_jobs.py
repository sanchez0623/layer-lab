"""参数优化后台任务管理器单测（用替身 builder 驱动，不跑真实引擎）。

覆盖：
- grid / holdout / walk_forward 的 trial 数量与落库字段；
- 取消（CANCELLED）与续传（跳过已落库 trial）；
- 并发提交拒绝（OptimizationBusyError）；
- 删除只允许终态；
- 进程重启恢复（RUNNING → INTERRUPTED）；
- 提交期参数空间校验（非法 → ValueError）；
- 进程池并行路径（注入替身 runner，复用 process_workers 开关）。
"""

from __future__ import annotations

import threading
import time

import pytest

from app import optimization_jobs as optimization_jobs_module
from app.optimization_jobs import OptimizationBusyError, OptimizationJobManager
from app.storage import SQLiteStorage

TERMINAL = {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}

SPACE = {
    "price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]},
    "max_holding_days": {"type": "int", "values": [10, 20]},
}
BASE = {"start_date": "2024-01-01", "end_date": "2024-12-31", "config": {}}


def wait_for_terminal(storage: SQLiteStorage, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = storage.get_optimization_job(job_id)
        if job and job["status"] in TERMINAL:
            return job
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 在 {timeout}s 内未进入终态：{storage.get_optimization_job(job_id)}")


def wait_for_idle(manager: OptimizationJobManager, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if manager.current_job_id is None:
            return
        time.sleep(0.02)
    raise AssertionError("manager 在超时内未释放空闲槽")


def make_builder():
    """替身 builder：score = price_take_profit*10 + max_holding_days*0.01（确定性）。"""
    state: dict = {"calls": [], "block": None, "started": None}

    def builder(base, config, hooks, context):
        state["calls"].append({
            "start_date": base.get("start_date"), "end_date": base.get("end_date"),
            "price_take_profit": config.price_take_profit,
            "max_holding_days": config.max_holding_days,
        })
        if state["started"] is not None:
            state["started"].set()
        if state["block"] is not None:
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
                "max_drawdown": -0.1,
            },
            "equity_curve": equity,
        }

    return builder, state


def _submit_params(method: str, method_config: dict | None = None) -> dict:
    return {
        "method": method, "score": "sharpe_ratio", "base": dict(BASE),
        "param_space": SPACE, "method_config": method_config or {},
    }


# ---------------------------------------------------------------------------
# 各方法跑通
# ---------------------------------------------------------------------------


def test_grid_job_runs_all_trials(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    view = manager.submit(_submit_params("grid"), "网格优化")
    assert view["status"] == "RUNNING" and view["method"] == "grid"
    assert view["cursor"] == "0/6"
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "COMPLETED", job
    assert job["progress"] == 100.0
    assert len(state["calls"]) == 6

    trials = storage.list_optimization_trials(view["id"])
    assert len(trials) == 6
    assert [trial["trial_index"] for trial in trials] == [0, 1, 2, 3, 4, 5]
    assert all(trial["fold_index"] == 0 and not trial["is_oos"] for trial in trials)
    # 只落摘要：metrics 里没有完整 monthly/robustness，daily_returns 是 40 个日收益
    assert "monthly" not in trials[0]["metrics"]
    assert len(trials[0]["daily_returns"]) == 39
    assert trials[0]["returns_stats"]["n"] == 39
    # 参数与评分对得上
    best = max(trials, key=lambda item: item["score"])
    assert best["params"] == {"price_take_profit": 0.2, "max_holding_days": 20}

    summary = job["summary"]
    assert summary["method"] == "grid"
    assert summary["n_trials"] == 6
    assert summary["best"]["params"] == {"price_take_profit": 0.2, "max_holding_days": 20}
    assert summary["best"]["score"] == pytest.approx(2.2)
    assert summary["verdict"] in {"robust", "fragile", "overfit"}
    assert summary["dsr"] >= 0.0 and summary["pbo_detail"]["n_strategies"] == 6
    assert summary["stability"]["marginal"]["price_take_profit"]["0.2"] > 0
    assert summary["folds"] == []
    wait_for_idle(manager)


def test_holdout_runs_is_then_single_oos(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    params = _submit_params("holdout", {"split_date": "2024-07-01"})
    view = manager.submit(params, "留出法优化")
    assert view["cursor"] == "0/7"
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "COMPLETED", job
    assert len(state["calls"]) == 7

    trials = storage.list_optimization_trials(view["id"])
    is_trials = [trial for trial in trials if not trial["is_oos"]]
    oos_trials = [trial for trial in trials if trial["is_oos"]]
    assert len(is_trials) == 6 and len(oos_trials) == 1
    oos = oos_trials[0]
    assert oos["params"] == {"price_take_profit": 0.2, "max_holding_days": 20}
    # OOS 跑的是 test 区间
    assert state["calls"][-1]["start_date"] == "2024-07-01"
    assert state["calls"][-1]["end_date"] == "2024-12-31"
    assert state["calls"][0]["start_date"] == "2024-01-01"
    assert state["calls"][0]["end_date"] == "2024-06-30"

    summary = job["summary"]
    assert summary["is_oos"]["is_sharpe"] == pytest.approx(2.2)
    assert summary["is_oos"]["oos_sharpe"] == pytest.approx(2.2)
    assert summary["is_oos"]["decay"] == pytest.approx(1.0)
    assert summary["folds"][0]["train"] == ["2024-01-01", "2024-06-30"]
    assert summary["folds"][0]["test"] == ["2024-07-01", "2024-12-31"]
    assert summary["verdict"] != "overfit"
    wait_for_idle(manager)


def test_walk_forward_runs_per_fold(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    params = _submit_params("walk_forward", {
        "train_days": 120, "test_days": 60, "window": "rolling",
    })
    view = manager.submit(params, "滚动优化")
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "COMPLETED", job
    trials = storage.list_optimization_trials(view["id"])
    folds = sorted({trial["fold_index"] for trial in trials})
    assert len(folds) == 2
    for fold in folds:
        fold_trials = [trial for trial in trials if trial["fold_index"] == fold]
        assert len(fold_trials) == 7  # 6 个 IS + 1 个 OOS
        assert sum(1 for trial in fold_trials if trial["is_oos"]) == 1
    summary = job["summary"]
    assert len(summary["folds"]) == 2
    for fold in summary["folds"]:
        assert fold["train"][1] < fold["test"][0]  # 训练/测试无重叠
        assert fold["best_params"] == {"price_take_profit": 0.2, "max_holding_days": 20}
        assert fold["is_score"] == pytest.approx(2.2)
        assert fold["oos_score"] == pytest.approx(2.2)
    assert summary["is_oos"]["decay"] == pytest.approx(1.0)
    wait_for_idle(manager)


# ---------------------------------------------------------------------------
# 生命周期：取消 / 续传 / 删除 / 并发 / 恢复
# ---------------------------------------------------------------------------


def test_cancel_stops_between_trials_and_resume_skips_done(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    state["block"] = threading.Event()
    state["started"] = threading.Event()

    view = manager.submit(_submit_params("grid"), "可取消优化")
    assert state["started"].wait(timeout=5.0), "worker 未启动"
    cancelled = manager.cancel(view["id"])
    assert cancelled["cancelled"] is True and cancelled["status"] == "CANCELLING"
    state["block"].set()  # 放行当前 trial → 引擎返回 CANCELLED
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "CANCELLED", job
    wait_for_idle(manager)

    # 模拟「已跑完 2 个 trial 后被中断」的现场：手工补 2 行已落库 trial
    for index, params in enumerate([
        {"price_take_profit": 0.1, "max_holding_days": 10},
        {"price_take_profit": 0.1, "max_holding_days": 20},
    ]):
        storage.save_optimization_trial({
            "id": f"pre-{index}", "job_id": view["id"], "fold_index": 0,
            "trial_index": index, "params": params,
            "metrics": {"sharpe_ratio": 1.0}, "returns_stats": {"n": 39},
            "daily_returns": [0.001] * 39, "score": 1.0, "is_oos": False,
            "created_at": "2024-01-01T00:00:00",
        })
    state["block"] = None
    state["started"] = None
    state["calls"].clear()

    resumed = manager.resume(view["id"])
    assert resumed["status"] == "RUNNING"
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "COMPLETED", job
    # 6 个组合里前 2 个已落库 → 只补跑剩下 4 个
    assert len(state["calls"]) == 4
    trials = storage.list_optimization_trials(view["id"])
    assert len(trials) == 6
    assert [trial["trial_index"] for trial in trials] == [0, 1, 2, 3, 4, 5]
    assert job["summary"]["best"]["params"] == {"price_take_profit": 0.2, "max_holding_days": 20}
    wait_for_idle(manager)


def test_delete_only_terminal_and_removes_trials(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)

    view = manager.submit(_submit_params("grid"), "待删除优化")
    job = wait_for_terminal(storage, view["id"])
    assert job["status"] == "COMPLETED"
    wait_for_idle(manager)
    assert len(storage.list_optimization_trials(view["id"])) == 6

    result = manager.delete(view["id"])
    assert result == {"deleted": True, "id": view["id"]}
    assert storage.get_optimization_job(view["id"]) is None
    assert storage.list_optimization_trials(view["id"]) == []

    # 运行中拒绝删除
    state["block"] = threading.Event()
    state["started"] = threading.Event()
    running = manager.submit(_submit_params("grid"), "运行中优化")
    assert state["started"].wait(timeout=5.0)
    with pytest.raises(ValueError):
        manager.delete(running["id"])
    manager.cancel(running["id"])
    state["block"].set()
    wait_for_terminal(storage, running["id"])
    wait_for_idle(manager)
    with pytest.raises(KeyError):
        manager.delete("missing-id")


def test_busy_rejects_second_submit(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    state["block"] = threading.Event()
    state["started"] = threading.Event()
    view = manager.submit(_submit_params("grid"), "第一个")
    assert state["started"].wait(timeout=5.0)
    with pytest.raises(OptimizationBusyError):
        manager.submit(_submit_params("grid"), "第二个")
    manager.cancel(view["id"])
    state["block"].set()
    wait_for_terminal(storage, view["id"])
    wait_for_idle(manager)


def test_recover_interrupted(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, _state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    storage.save_optimization_job({
        "id": "job-running", "name": "遗留", "status": "RUNNING", "method": "grid",
        "created_at": "2024-01-01T00:00:00", "updated_at": "2024-01-01T00:00:00",
        "base_params": {"_total_trials": 1}, "progress": 10.0, "summary": None, "error": None,
    })
    assert manager.recover_interrupted() == 1
    job = storage.get_optimization_job("job-running")
    assert job["status"] == "INTERRUPTED"
    assert "续传" in job["error"]
    assert manager.recover_interrupted() == 0


def test_invalid_param_space_rejected_at_submit(tmp_path):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, _state = make_builder()
    manager = OptimizationJobManager(storage, builder)
    bad = _submit_params("grid")
    bad["param_space"] = {"commission_rate": {"type": "float", "values": [0.001]}}
    with pytest.raises(ValueError, match="禁止优化"):
        manager.submit(bad, "非法字段")
    over_limit = _submit_params("grid")
    over_limit["method_config"] = {"max_trials": 2}
    with pytest.raises(ValueError, match="超过上限"):
        manager.submit(over_limit, "超限")
    missing_dates = _submit_params("grid")
    missing_dates["base"] = {"config": {}}
    with pytest.raises(ValueError):
        manager.submit(missing_dates, "缺日期")
    # 未启动任何作业
    assert storage.list_optimization_jobs() == []


# ---------------------------------------------------------------------------
# 进程池并行（注入替身 runner，脱离真实引擎）
# ---------------------------------------------------------------------------


def _fake_trial_runner(spec: dict) -> dict:
    """模块级替身（spawn 子进程可 import）：按 spec 配置返回确定性载荷。"""
    score = float(spec["config"]["price_take_profit"]) * 10.0
    returns = [0.001] * 30
    return {
        "metrics": {"sharpe_ratio": score, "max_drawdown": -0.05},
        "returns_stats": {"n": 30, "mean": 0.001, "std": 0.0, "skew": 0.0, "kurt": 3.0},
        "daily_returns": returns,
    }


def test_process_pool_parallel_path(tmp_path, monkeypatch):
    storage = SQLiteStorage(tmp_path / "opt.db")
    builder, state = make_builder()
    manager = OptimizationJobManager(storage, builder, trial_runner=_fake_trial_runner)
    monkeypatch.setattr(optimization_jobs_module, "process_workers", lambda count: 2)
    base = dict(BASE)
    base["data_dir"] = str(tmp_path)  # 进程路径要求服务端注入的 data_dir
    params = _submit_params("grid")
    params["base"] = base
    view = manager.submit(params, "进程池优化")
    job = wait_for_terminal(storage, view["id"], timeout=60.0)
    assert job["status"] == "COMPLETED", job
    # 进程池路径：父进程 builder 不被调用，trial 由子进程 runner 产出
    assert state["calls"] == []
    trials = storage.list_optimization_trials(view["id"])
    assert len(trials) == 6
    assert max(trial["score"] for trial in trials) == pytest.approx(2.0)
    wait_for_idle(manager)
