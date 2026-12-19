"""回测后台任务 / 断点续传 / 可取消 / 进度的 pytest 覆盖。

被测对象：
- app.backtest_jobs.BacktestJobManager（submit/resume/cancel/get_progress/recover_interrupted）
- 引擎侧协作契约（on_progress / should_cancel / run(resume_state=...)）用轻量替身引擎驱动；
  真实漏斗引擎的断点续传等价性见 test_backtest_funnel.py::test_funnel_resume_equivalence_*。

约定：全部用确定性替身（无网络、无行情），每个用例都在亚秒级完成。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from datetime import datetime

import pytest

from app.backtest_jobs import BacktestBusyError, BacktestJobManager, Execution
from app.storage import SQLiteStorage

TERMINAL = {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}


def wait_for_terminal(manager: BacktestJobManager, storage: SQLiteStorage,
                      job_id: str, timeout: float = 5.0) -> dict:
    """轮询直到任务进入终态，返回最终 job 视图。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = storage.get_job(job_id)
        if job and job["status"] in TERMINAL:
            return job
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 在 {timeout}s 内未进入终态："
                         f"{storage.get_job(job_id)}")


def wait_for_checkpoint(storage: SQLiteStorage, job_id: str,
                        timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        checkpoint = storage.get_checkpoint(job_id)
        if checkpoint:
            return checkpoint
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 在 {timeout}s 内未写入检查点")


def wait_for_idle(manager: BacktestJobManager, timeout: float = 5.0) -> None:
    """等待 manager 的空闲槽释放（worker 的 finally 在终态落库后才清 _current_job_id）。

    终态行与槽释放之间存在窗口：status 已是 COMPLETED 但 _current_job_id 尚未清空，
    此时 submit/resume 会被串行守护拒绝。轮询 DB 状态不足以对齐，需额外等槽位空闲。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        with manager._lock:
            if manager._current_job_id is None:
                return
        time.sleep(0.02)
    raise AssertionError(f"manager 在 {timeout}s 内未释放空闲槽（_current_job_id 未清）")


# --------------------------------------------------------------------------
# 测试用假引擎（仅用于驱动 BacktestJobManager 的调度逻辑，不依赖真实撮合）
# --------------------------------------------------------------------------


class _StubAccount:
    def snapshot_state(self) -> dict:
        return {"cash": 1.0}

    def restore_state(self, state: dict) -> None:
        self.state = state


class _StubStrategy:
    def state_dict(self) -> dict:
        return {"armed": False}

    def load_state(self, state: dict) -> None:
        self.state = state


class _BlockingEngine:
    """run() 阻塞在 release 上，供测试在「运行中」窗口内做并发提交/取消。"""

    def __init__(self, release: threading.Event, started: threading.Event) -> None:
        self.release = release
        self.started = started
        self.account = _StubAccount()
        self.strategy = _StubStrategy()
        self.hooks: dict = {}

    def run(self, resume_state=None) -> dict:
        self.started.set()
        self.release.wait(timeout=5.0)
        return {"status": "COMPLETED", "metrics": {}, "trades": [], "orders": [],
                "equity_curve": [], "rounds": [], "events": [], "warnings": [],
                "data_info": {}, "config": {}, "name": "blocking"}


class _PacedEngine:
    """逐日推进并在每日之间等待 pace 事件，可确定性地在「处理中」被取消；

    支持从 resume_state["cursor_index"] 续跑，用于验证 manager 的
    取消 → 写检查点 → 续传 → 完成 的完整生命周期。
    """

    def __init__(self, total_days: int = 4, pace: threading.Event | None = None) -> None:
        self.total_days = total_days
        self.pace = pace
        self.account = _StubAccount()
        self.strategy = _StubStrategy()
        self.hooks: dict = {}

    def run(self, resume_state=None) -> dict:
        start_after = int(resume_state.get("cursor_index", -1)) if resume_state else -1
        equity = list(resume_state.get("equity_curve", [])) if resume_state else []
        for index in range(start_after + 1, self.total_days):
            if self.hooks.get("should_cancel") and self.hooks["should_cancel"]():
                return {"status": "CANCELLED", "equity_curve": equity, "metrics": {},
                        "trades": [], "orders": [], "rounds": []}
            date = f"2025-01-{index + 1:02d}"
            equity.append({"date": date, "equity": 1.0})
            self.hooks["on_progress"](index + 1, self.total_days, date,
                                      {"cursor_index": index, "equity_curve": equity})
            if self.pace is not None and index < self.total_days - 1:
                self.pace.wait(timeout=5.0)
        return {"status": "COMPLETED", "equity_curve": equity, "metrics": {},
                "trades": [], "orders": [], "rounds": [], "events": [], "warnings": [],
                "data_info": {}, "config": {}, "name": "paced"}


# --------------------------------------------------------------------------
# 1. 进度发射
# --------------------------------------------------------------------------


def test_progress_hook_fires_once_per_day_and_is_monotonic():
    total_days = 12
    calls: list[dict] = []
    engine = _PacedEngine(total_days=total_days, pace=None)
    engine.hooks = {
        "on_progress": lambda done, total, cursor_date, state:
            calls.append({"done": done, "total": total, "cursor_date": cursor_date}),
    }
    report = engine.run()
    assert report["status"] == "COMPLETED"

    assert len(calls) == total_days                      # 每个交易日恰好一次
    assert [call["done"] for call in calls] == list(range(1, total_days + 1))
    assert {call["total"] for call in calls} == {total_days}
    dates = [call["cursor_date"] for call in calls]
    assert dates == sorted(dates)                        # cursor_date 单调推进
    assert len(set(dates)) == total_days                 # 无重复日期

    progress = [100.0 * call["done"] / call["total"] for call in calls]
    assert all(b >= a for a, b in zip(progress, progress[1:]))   # 非递减
    assert progress[0] == pytest.approx(100.0 / total_days)
    assert progress[-1] == pytest.approx(100.0)


# --------------------------------------------------------------------------
# 2. 串行不排队：运行中提交直接拒绝
# --------------------------------------------------------------------------


def test_submit_while_running_raises_busy_then_recovers(tmp_path):
    storage = SQLiteStorage(tmp_path / "busy.db")
    release = threading.Event()
    started = threading.Event()
    completed: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _BlockingEngine(release, started)
        engine.hooks = hooks
        # on_complete 收到「报告列表」：单账户作业是长度 1 的列表（多账户是 N 份）。
        return Execution(engine, lambda reports: completed.extend(reports))

    manager = BacktestJobManager(storage, builder)
    first = manager.submit({}, "任务1")
    job1 = first["job_id"]
    assert started.wait(timeout=5.0), "第一个任务未开始运行"

    with pytest.raises(BacktestBusyError):
        manager.submit({}, "任务2")          # 运行中串行拒绝，不排队

    release.set()                            # 放行，让第一个任务完成
    job = wait_for_terminal(manager, storage, job1)
    assert job["status"] == "COMPLETED"
    assert len(completed) == 1               # on_complete 被调用

    second = manager.submit({}, "任务3")     # 空闲后可再次提交
    job2 = second["job_id"]
    release.set()
    assert wait_for_terminal(manager, storage, job2)["status"] == "COMPLETED"


# --------------------------------------------------------------------------
# 3. 通过 manager 跑一个完整生命周期（替身引擎）
# --------------------------------------------------------------------------


def test_job_lifecycle_via_manager_completes_with_callback(tmp_path):
    """通过 manager 跑回测：终态 COMPLETED、进度 ~100、on_complete 被调用。"""
    storage = SQLiteStorage(tmp_path / "lifecycle.db")
    total_days = 12
    reports: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=total_days, pace=None)
        engine.hooks = hooks
        return Execution(engine, lambda batch: reports.extend(batch))

    manager = BacktestJobManager(storage, builder)
    submitted = manager.submit({"name": "生命周期"}, "生命周期回测")
    job = wait_for_terminal(manager, storage, submitted["job_id"])

    assert job["status"] == "COMPLETED"
    assert job["progress"] == pytest.approx(100.0)
    assert job["total_days"] == total_days
    assert len(reports) == 1 and reports[0]["status"] == "COMPLETED"   # on_complete 哨兵
    assert storage.get_checkpoint(submitted["job_id"]) is None         # 完成后清检查点


def test_job_view_num_accounts(tmp_path):
    """进度面板区分并行/单个回测：accounts 非空 → num_accounts 为其长度；空 → 按 1 计。"""
    storage = SQLiteStorage(tmp_path / "num_accounts.db")
    reports: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=1, pace=None)
        engine.hooks = hooks
        return Execution(engine, lambda batch: reports.extend(batch))

    manager = BacktestJobManager(storage, builder)

    def submit_and_check(params: dict, name: str, expected: int) -> None:
        # num_accounts 在提交时即写入作业行（params 落库），运行中/终态都可读。
        job_id = manager.submit(params, name)["job_id"]
        assert manager.get_progress(job_id)["num_accounts"] == expected
        # 收尾：等到终态，且 manager 空闲槽释放（finally 清 _current_job_id 在终态落库之后），
        # 避免下一个 submit 撞上「运行中串行拒绝」的竞态窗口。
        assert wait_for_terminal(manager, storage, job_id, timeout=5.0)["status"] == "COMPLETED"
        wait_for_idle(manager, timeout=5.0)

    # 多账户（并行回测）：accounts 两个 → num_accounts=2
    submit_and_check(
        {"name": "并行", "accounts": [{"name": "A"}, {"name": "B"}]}, "并行回测", 2)
    # 单账户（单个回测）：显式 1 个账户 → num_accounts=1
    submit_and_check({"name": "单个", "accounts": [{"name": "A"}]}, "单个回测", 1)
    # 旧单账户口径：accounts 为空 → 后端按单账户跑，num_accounts 兜底为 1
    submit_and_check({"name": "旧口径"}, "旧口径回测", 1)


# --------------------------------------------------------------------------
# 4. 通过 manager 取消，再续传到完成
# --------------------------------------------------------------------------


def test_cancel_via_manager_then_resume_completes(tmp_path):
    storage = SQLiteStorage(tmp_path / "cancel_resume.db")
    pace = threading.Event()                 # 初始不置位 → 引擎每日之间阻塞
    finished: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=4, pace=pace)
        engine.hooks = hooks
        return Execution(engine, lambda reports: finished.extend(reports))

    manager = BacktestJobManager(storage, builder)
    submitted = manager.submit({}, "可取消任务")
    job_id = submitted["job_id"]

    wait_for_checkpoint(storage, job_id)     # 至少跑完一天、写了检查点
    result = manager.cancel(job_id)
    assert result["cancelled"] is True
    pace.set()                               # 放行，让引擎在下一日边界命中取消

    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "CANCELLED"      # 不是 COMPLETED
    assert finished == []                    # 取消不触发 on_complete

    resumed = manager.resume(job_id)         # 从检查点续传
    assert resumed["resumed"] is True
    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "COMPLETED"
    assert len(finished) == 1                # 续传跑完后 on_complete 被调用


# --------------------------------------------------------------------------
# 4b. 多账户（1–N 个引擎）并行：各自报告 + 打包检查点 + 续传等价
# --------------------------------------------------------------------------


def test_multi_engine_execution_collects_all_reports(tmp_path):
    """一个作业驱动 N 个账户引擎：on_complete 收到 N 份报告，批次摘要落作业行。"""
    storage = SQLiteStorage(tmp_path / "multi.db")
    finished: list[dict] = []
    total_days = 4

    def builder(params, hooks, resume_state, checkpoint):
        engines = [
            _PacedEngine(total_days=total_days, pace=None) for _ in range(3)
        ]
        for engine in engines:
            engine.hooks = hooks                       # manager 会按 engine_index 重接线

        def on_complete(batch):
            # 真实引擎 _finalize 自带 uuid id；多账户报告不共用 job_id，这里模拟补 id。
            for index, report in enumerate(batch):
                report.setdefault("id", f"r{index}")
            finished.extend(batch)
            return {"batch_id": "b1", "accounts": [report["id"] for report in batch]}

        return Execution(engines, on_complete)

    manager = BacktestJobManager(storage, builder)
    submitted = manager.submit({}, "多账户任务")
    job_id = submitted["job_id"]

    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "COMPLETED"
    assert job["progress"] == pytest.approx(100.0)
    assert len(finished) == 3                        # 每个账户一份独立报告
    assert all(report["status"] == "COMPLETED" for report in finished)
    assert storage.get_checkpoint(job_id) is None     # 完成后清检查点

    result = storage.get_job(job_id)["result"]
    assert result["batch_id"] == "b1"                # 批次摘要落作业行
    assert len(result["accounts"]) == 3
    # 作业视图透出 result（前端批次结果页据此展示）
    assert manager.get_progress(job_id)["result"]["batch_id"] == "b1"


def test_multi_engine_cancel_then_resume_matches_full_run(tmp_path):
    """多账户作业取消后写「_multi 打包检查点」，续传后逐账户结果与一次性跑完一致。"""
    storage = SQLiteStorage(tmp_path / "multi_resume.db")
    pace = threading.Event()
    finished: list[dict] = []
    total_days = 4

    def builder(params, hooks, resume_state, checkpoint):
        engines = [_PacedEngine(total_days=total_days, pace=pace) for _ in range(2)]
        for engine in engines:
            engine.hooks = hooks
        return Execution(engines, lambda batch: finished.extend(batch))

    manager = BacktestJobManager(storage, builder)
    job_id = manager.submit({}, "多账户可取消任务")["job_id"]

    wait_for_checkpoint(storage, job_id)             # 两个引擎都至少报过一次进度才落盘
    result = manager.cancel(job_id)
    assert result["cancelled"] is True
    pace.set()                                      # 放行，让引擎在下一日边界命中取消
    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "CANCELLED"
    assert finished == []                            # 取消不触发 on_complete

    # 检查点是打包格式：N 份 {account_state, strategy_state, engine_state}
    checkpoint = storage.get_checkpoint(job_id)
    assert checkpoint["engine_state"].get("_multi") is True
    states = checkpoint["engine_state"]["states"]
    assert len(states) == 2
    assert all(slot["engine_state"]["cursor_index"] >= 0 for slot in states)

    resumed = manager.resume(job_id)
    assert resumed["resumed"] is True
    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "COMPLETED"
    assert len(finished) == 2

    # 与一次性跑完逐字段一致（断点续传核心保证，多账户同样成立）
    def one_shot() -> dict:
        engine = _PacedEngine(total_days=total_days, pace=None)
        engine.hooks = {
            "on_progress": lambda *args: None, "should_cancel": lambda: False,
        }
        return engine.run()

    for report in finished:
        assert report["status"] == "COMPLETED"
        assert report["equity_curve"] == one_shot()["equity_curve"]
        assert len(report["equity_curve"]) == total_days
    assert storage.get_checkpoint(job_id) is None


# --------------------------------------------------------------------------
# 5. 进程重启恢复：RUNNING → INTERRUPTED → 可续传
# --------------------------------------------------------------------------


def _seed_orphan_job(storage: SQLiteStorage, status: str = "RUNNING") -> str:
    now = datetime.now().isoformat(timespec="seconds")
    orphan = str(uuid.uuid4())
    storage.create_job({
        "id": orphan, "name": "遗留任务", "status": status, "progress": 40.0,
        "params": {}, "created_at": now, "updated_at": now,
    })
    return orphan


def _seed_orphan_running_job(storage: SQLiteStorage) -> str:
    return _seed_orphan_job(storage, "RUNNING")


def test_recover_interrupted_flags_running_jobs_as_interrupted(tmp_path):
    """进程重启后遗留的 RUNNING 任务应被 recover_interrupted 标为 INTERRUPTED（可续传态）。"""
    storage = SQLiteStorage(tmp_path / "recover_flag.db")

    def builder(params, hooks, resume_state, checkpoint):  # pragma: no cover - 不会被调用
        raise AssertionError("本用例不应真正运行引擎")

    manager = BacktestJobManager(storage, builder)
    orphan = _seed_orphan_running_job(storage)

    assert manager.recover_interrupted() == 1
    job = storage.get_job(orphan)
    assert job["status"] == "INTERRUPTED"
    assert job["status"] in {"CANCELLED", "INTERRUPTED", "FAILED"}   # 属可续传集合


def test_recover_converts_zombie_cancelling_to_resumable_cancelled(tmp_path):
    """进程重启时正处 CANCELLING 的任务：取消事件随进程丢失、worker 已死，
    必须转为 CANCELLED（可续传终态），否则永远卡在非终态、前端刷新后无法续跑。"""
    storage = SQLiteStorage(tmp_path / "recover_cancelling.db")

    def builder(params, hooks, resume_state, checkpoint):  # pragma: no cover - 不会被调用
        raise AssertionError("本用例不应真正运行引擎")

    manager = BacktestJobManager(storage, builder)
    cancelling = _seed_orphan_job(storage, "CANCELLING")
    running = _seed_orphan_job(storage, "RUNNING")

    assert manager.recover_interrupted() == 2
    job = storage.get_job(cancelling)
    assert job["status"] == "CANCELLED"
    assert "可续传" in (job["error"] or "")
    assert storage.get_job(running)["status"] == "INTERRUPTED"

    # CANCELLED 在可续传集合内：能直接续跑到完成
    finished: list[dict] = []

    def resume_builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=2, pace=None)
        engine.hooks = hooks
        return Execution(engine, lambda reports: finished.extend(reports))

    manager._builder = resume_builder
    manager.resume(cancelling)
    assert wait_for_terminal(manager, storage, cancelling)["status"] == "COMPLETED"
    assert len(finished) == 1


def test_resume_after_recover_completes(tmp_path):
    storage = SQLiteStorage(tmp_path / "recover_resume.db")
    finished: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=3, pace=None)
        engine.hooks = hooks
        return Execution(engine, lambda reports: finished.extend(reports))

    manager = BacktestJobManager(storage, builder)
    orphan = _seed_orphan_running_job(storage)
    manager.recover_interrupted()

    manager.resume(orphan)                   # INTERRUPTED 在可续传集合内
    job = wait_for_terminal(manager, storage, orphan)
    assert job["status"] == "COMPLETED"
    assert len(finished) == 1


def test_update_job_error_none_clears_persisted_error(tmp_path):
    """update_job(error=None) 必须真把 error 写成 NULL（清空）。

    回归锁：旧实现里所有列共用「value is not None 才更新」的约定，导致 resume 时
    传 error=None 被当成「没传这个参数」跳过，中断时落库的错误文案永远清不掉，
    前端点「继续」后红字提示一路残留（2026-11-24 踩坑）。
    """
    storage = SQLiteStorage(tmp_path / "clear_error.db")
    job_id = _seed_orphan_job(storage, "INTERRUPTED")
    storage.update_job(job_id, error="进程重启导致回测中断，可从检查点续传。")
    assert storage.get_job(job_id)["error"] == "进程重启导致回测中断，可从检查点续传。"

    storage.update_job(job_id, error=None)   # resume 续跑时的清空动作
    assert storage.get_job(job_id)["error"] is None


def test_resume_clears_interrupted_error_in_progress_view(tmp_path):
    """resume 后轮询 get_progress 拿到的 error 必须为空——前端红字提示据此消失。

    复刻线上场景：recover_interrupted 写入中断 error → 点「继续」resume →
    轮询期间/终态 get_progress 都不应再带回中断文案（否则前端红字残留到终态）。
    """
    storage = SQLiteStorage(tmp_path / "resume_clear.db")
    finished: list[dict] = []

    def builder(params, hooks, resume_state, checkpoint):
        engine = _PacedEngine(total_days=2, pace=None)
        engine.hooks = hooks
        return Execution(engine, lambda reports: finished.extend(reports))

    manager = BacktestJobManager(storage, builder)
    job_id = _seed_orphan_running_job(storage)
    manager.recover_interrupted()
    assert manager.get_progress(job_id)["error"]     # 中断时确有 error

    manager.resume(job_id)                           # 点「继续」
    assert manager.get_progress(job_id)["error"] is None   # 续跑即清（轮询不再带回红字）
    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "COMPLETED"
    assert job["error"] is None                      # 终态也不残留中断文案


# --------------------------------------------------------------------------
# 6. 边界
# --------------------------------------------------------------------------


def test_cancel_before_first_day_returns_cancelled_report():
    """取消在首个交易日处理前触发：引擎返回 CANCELLED + 空曲线，而不是抛错。"""
    engine = _PacedEngine(total_days=4, pace=None)
    engine.hooks = {"should_cancel": lambda: True}
    report = engine.run()
    assert report["status"] == "CANCELLED"
    assert report["equity_curve"] == []
    assert report["trades"] == []


# --------------------------------------------------------------------------
# 7. 放弃删除（前端「放弃」按钮 → DELETE /backtests/jobs/{id}）
# --------------------------------------------------------------------------


def test_delete_removes_terminal_job_and_checkpoint(tmp_path):
    """放弃删除：终态作业（含检查点）被彻底清掉，list_jobs 不再返回。"""
    storage = SQLiteStorage(tmp_path / "delete.db")
    cancelled = _seed_orphan_job(storage, "CANCELLED")
    storage.save_checkpoint(cancelled, "2025-01-24", 12, {}, {}, {"cursor_index": 12})
    assert storage.get_checkpoint(cancelled) is not None

    def builder(params, hooks, resume_state, checkpoint):  # pragma: no cover
        raise AssertionError("本用例不应真正运行引擎")

    manager = BacktestJobManager(storage, builder)
    result = manager.delete(cancelled)

    assert result["deleted"] is True
    assert result["status"] == "CANCELLED"
    assert storage.get_job(cancelled) is None           # 作业行已删
    assert storage.get_checkpoint(cancelled) is None    # 检查点一并清掉
    assert all(job["id"] != cancelled for job in manager.list_jobs(50))


def test_delete_refuses_running_job(tmp_path):
    """RUNNING 作业不可放弃删除：可能真有 worker 在跑，删了会失去唯一状态账本。"""
    storage = SQLiteStorage(tmp_path / "delete_running.db")

    def builder(params, hooks, resume_state, checkpoint):  # pragma: no cover
        raise AssertionError("本用例不应真正运行引擎")

    manager = BacktestJobManager(storage, builder)
    running = _seed_orphan_job(storage, "RUNNING")

    with pytest.raises(ValueError):
        manager.delete(running)
    assert storage.get_job(running) is not None   # 未被删除


def test_delete_missing_job_raises_key_error(tmp_path):
    storage = SQLiteStorage(tmp_path / "delete_missing.db")

    def builder(params, hooks, resume_state, checkpoint):  # pragma: no cover
        raise AssertionError("本用例不应真正运行引擎")

    manager = BacktestJobManager(storage, builder)
    with pytest.raises(KeyError):
        manager.delete("no-such-job")


def test_checkpoint_throttle_resume_matches_full_run_across_milestones(tmp_path):
    """检查点节流（每 CHECKPOINT_EVERY_DAYS 天写一次）后，跨里程碑取消再续跑，
    结果与一次性跑完逐字段一致——验证「降频只回退里程碑、不损坏续跑正确性」。

    用可控暂停引擎跑到第 31 天（已跨过 day≈20 里程碑、写过第二份 checkpoint）时阻塞，
    manager 取消后续跑，最终 equity_curve 与全程完全相同。
    """
    from app.backtest_jobs import CHECKPOINT_EVERY_DAYS

    total = 42
    block_at = CHECKPOINT_EVERY_DAYS + 11  # 31：跨过首个里程碑但未到第二个
    reached = threading.Event()
    release = threading.Event()
    finished: list[dict] = []

    class _MilestoneEngine:
        def __init__(self):
            self.account = _StubAccount()
            self.strategy = _StubStrategy()
            self.hooks: dict = {}
            self._blocked_once = False

        def run(self, resume_state=None):
            start = int(resume_state.get("cursor_index", -1)) if resume_state else -1
            equity = list(resume_state.get("equity_curve", [])) if resume_state else []
            for index in range(start + 1, total):
                if self.hooks.get("should_cancel") and self.hooks["should_cancel"]():
                    return {"status": "CANCELLED", "equity_curve": equity, "metrics": {},
                            "trades": [], "orders": [], "rounds": []}
                equity.append({"date": f"d{index}", "equity": 1.0 + index})
                self.hooks["on_progress"](index + 1, total, f"d{index}",
                                          {"cursor_index": index, "equity_curve": equity})
                # 首次运行到 block_at 时停住，等测试线程取消后再放行
                if not self._blocked_once and index + 1 == block_at:
                    self._blocked_once = True
                    reached.set()
                    release.wait(timeout=5.0)
            return {"status": "COMPLETED", "equity_curve": equity, "metrics": {},
                    "trades": [], "orders": [], "rounds": [], "events": [], "warnings": [],
                    "data_info": {}, "config": {}, "name": "milestone"}

    def builder(params, hooks, resume_state, checkpoint):
        engine = _MilestoneEngine()
        engine.hooks = hooks
        return Execution(engine, lambda reports: finished.extend(reports))

    storage = SQLiteStorage(tmp_path / "throttle_resume.db")
    manager = BacktestJobManager(storage, builder)
    job_id = manager.submit({}, "节流续跑")["job_id"]

    assert reached.wait(timeout=5.0), "引擎未到达里程碑暂停点"
    assert manager.cancel(job_id)["cancelled"] is True
    release.set()
    cancelled = wait_for_terminal(manager, storage, job_id)
    assert cancelled["status"] == "CANCELLED"

    ckpt = storage.get_checkpoint(job_id)
    assert ckpt is not None
    ckpt_day = int(ckpt["engine_state"].get("cursor_index", -1)) + 1
    assert ckpt_day >= CHECKPOINT_EVERY_DAYS, f"检查点未跨过首里程碑: day={ckpt_day}"

    resumed = manager.resume(job_id)
    assert resumed["resumed"] is True
    done = wait_for_terminal(manager, storage, job_id)
    assert done["status"] == "COMPLETED"
    assert len(finished) == 1

    full_engine = _MilestoneEngine()
    full_engine.hooks = {"on_progress": lambda *a: None, "should_cancel": lambda: False}
    full = full_engine.run()
    assert finished[0]["equity_curve"] == full["equity_curve"], "跨里程碑续跑的净值与全程不一致"
