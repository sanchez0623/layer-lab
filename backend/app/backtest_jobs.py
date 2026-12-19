"""回测后台任务管理器：串行队列 + 断点续传 + 可取消 + 进度可见。

设计约束（对齐 AGENTS.md 与用户决策）：
- **单作业串行、不排队**：同一时刻只允许一个回测作业运行；运行期间新提交直接拒绝
  （返回「已有回测正在运行」提示），不进入等待队列。
- **一个作业可驱动 1–5 个账户引擎并行**：多账户回测里每个账户是独立引擎（各自初始资金 /
  选股名次），在同一作业内用线程池并发跑，逐账户产出独立报告。
- **断点续传**：每个交易日边界把账户/策略/引擎状态写检查点；多账户时把 N 份状态打包成
  ``engine_state = {"_multi": True, "states": [...]}``（复用 engine_state 列，不改表结构）。
  被中断（取消、进程重启、发布新版本重建容器）后可从检查点接着跑，结果与一次性跑完逐字段一致。
- **不碰撮合语义**：本模块只做任务调度与状态落盘，撮合/决策全部在 backtest.py 引擎内。
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .domain import utc_now
from .perf_timing import PerfTimingsCollector

RESUMABLE_STATUSES = {"CANCELLED", "INTERRUPTED", "FAILED"}

# 检查点节流：每 N 个交易日才全量写一次状态。
# 背景：多账户 checkpoint 把 5 份引擎状态打包成 ~7MB JSON，若每交易日写一次，
# 1674 天 × 5 账户 ≈ 8366 次全量序列化，实测 save_checkpoint 占作业耗时 83%，
# 且状态（equity_curve/events/trail）逐日膨胀导致越写越慢（近似 O(n²)）。
# 报告由引擎内存完整产出、终态时 on_complete 会删检查点，故 checkpoint 仅服务中断续传：
# 降频只让「中断后最多回退 N 天」，不影响结果正确性。N=20 实测写盘量降 ~20 倍。
CHECKPOINT_EVERY_DAYS = 20


def merge_perf_timings(base: Any, extra: Any) -> dict[str, Any]:
    """把作业层计时（如 save_checkpoint）并入引擎报告的 perf_timings 结构。

    两边都是 :meth:`PerfTimingsCollector.drain` 的产物
    （``{op: {count,total_seconds,max_seconds,mean_seconds,slow_samples}}``）。
    作业层的 ``save_checkpoint`` 与引擎各阶段是不同 operation 键，正常互不重叠；
    若同名（极端情况）则按 count/total 累加、max 取大、慢样本合并后取最慢 N 条，
    保证不丢数据。
    """
    from .perf_timing import MAX_SLOW_SAMPLES

    merged: dict[str, Any] = dict(base or {})
    for op, stats in (extra or {}).items():
        cur = merged.get(op)
        if not cur:
            merged[op] = stats
            continue
        count = int(cur.get("count", 0)) + int(stats.get("count", 0))
        total = float(cur.get("total_seconds", 0.0)) + float(stats.get("total_seconds", 0.0))
        merged[op] = {
            "count": count,
            "total_seconds": total,
            "max_seconds": max(float(cur.get("max_seconds", 0.0)),
                               float(stats.get("max_seconds", 0.0))),
            "mean_seconds": (total / count) if count else 0.0,
            "slow_samples": sorted(
                list(cur.get("slow_samples") or []) + list(stats.get("slow_samples") or []),
                key=lambda s: s.get("seconds", 0.0), reverse=True,
            )[:MAX_SLOW_SAMPLES],
        }
    # 按累计耗时降序重排，保持展示端直接可用的顺序。
    return dict(sorted(merged.items(), key=lambda kv: kv[1]["total_seconds"], reverse=True))


class BacktestBusyError(RuntimeError):
    """已有回测正在运行，拒绝并发提交（串行不排队）。"""


class Execution:
    """builder 的返回值：引擎列表 + 完成回调（逐账户落报告 / 汇总批次摘要）。

    - 单账户：``engines`` 长度 1，``on_complete`` 收到 1 份报告（沿用旧行为，作业 id 即报告 id）。
    - 多账户：``engines`` 长度 N，``on_complete`` 收到 N 份报告，由调用方逐份打标并保存。
    """

    def __init__(self, engines: list[Any] | Any,
                 on_complete: Callable[[list[dict[str, Any]]], Any],
                 process_specs: list[dict[str, Any]] | None = None,
                 runner: Callable[..., None] | None = None) -> None:
        # 兼容旧调用点（传单引擎实例）：统一成列表。
        self.engines: list[Any] = list(engines) if isinstance(engines, list) else [engines]
        self.on_complete = on_complete
        # 进程级并行规格：非空时每个元素 = 一个账户的子进程 spec（引擎在子进程内重建）。
        self.process_specs: list[dict[str, Any]] = list(process_specs or [])
        # 子进程入口；None → 默认 run_engine_child（测试可注入替身，脱离真实引擎）。
        self.runner = runner

    @property
    def engine(self) -> Any:
        """首个引擎：单账户路径与旧调用点的兼容入口。"""
        return self.engines[0] if self.engines else None

    @property
    def is_process(self) -> bool:
        """是否走进程级并行（账户数 > 1 且开关开启）。"""
        return bool(self.process_specs)


def is_multi_state(state: dict[str, Any] | None) -> bool:
    """判断引擎状态是否为多账户打包格式（``{"_multi": True, "states": [...]}``）。"""
    return isinstance(state, dict) and bool(state.get("_multi"))


def multi_states(state: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """取出多账户打包状态里的逐引擎状态列表。"""
    if not is_multi_state(state):
        return None
    return list(state.get("states") or [])


def _engine_on_progress(index: int,
                        on_progress: Callable[[int, int, int, str, dict[str, Any]], None]
                        ) -> Callable[[int, int, str, dict[str, Any]], None]:
    """把引擎侧的 4 参 on_progress 适配成作业侧 5 参（前置 engine_index）。

    引擎的钩子契约保持 (done, total, cursor_date, engine_state) 不变；多账户时
    作业层据 engine_index 给各账户分槽存状态，避免并发回调互相覆盖。
    """

    def adapted(done: int, total: int, cursor_date: str,
                engine_state: dict[str, Any]) -> None:
        on_progress(index, done, total, cursor_date, engine_state)

    return adapted


class BacktestJobManager:
    """管理回测后台任务的生命周期。

    builder(params, hooks, resume_state, checkpoint) -> Execution：
      由 main.py 注入的数据依赖工厂，按 params 重建 1–N 个账户引擎；hooks 透传给引擎
      （多账户时由 builder 给每个引擎包一层，把 engine_index 前置进 on_progress）；
      resume_state/checkpoint 非空时把各引擎的账户/策略恢复到检查点。
      返回 Execution(engines, on_complete)，on_complete(reports) 逐份落报告并汇总批次摘要。
    """

    def __init__(self, storage: Any, builder: Callable[..., Execution]) -> None:
        self._storage = storage
        self._builder = builder
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._current_job_id: str | None = None

    # -- 对外查询 ---------------------------------------------------------

    @property
    def current_job_id(self) -> str | None:
        with self._lock:
            return self._current_job_id

    def is_busy(self) -> bool:
        with self._lock:
            return self._current_job_id is not None

    @staticmethod
    def _job_view(job: dict[str, Any]) -> dict[str, Any]:
        # 账户数：并行回测（多账户）>=2，单个回测=1。提交时 params["accounts"] 为空
        # 表示旧单账户口径，同样按 1 计；供前端在进度面板标注「并行回测 / 单个回测」。
        accounts = (job.get("params") or {}).get("accounts") or []
        return {
            "id": job["id"], "name": job["name"], "status": job["status"],
            "progress": job["progress"], "cursor_date": job["cursor_date"],
            "total_days": job.get("total_days"), "error": job["error"],
            # 账户数（>=2 即并行回测），用于进度面板区分并行/单个。
            "num_accounts": max(1, len(accounts)),
            # 批次结果摘要（多账户作业的逐账户报告 id + 指标）；单账户作业为 None。
            "result": job.get("result"),
            "created_at": job["created_at"], "updated_at": job["updated_at"],
        }

    def get_progress(self, job_id: str) -> dict[str, Any] | None:
        job = self._storage.get_job(job_id)
        return self._job_view(job) if job else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return [self._job_view(job) for job in self._storage.list_jobs(limit=limit)]

    # -- 提交 / 取消 / 续传 ----------------------------------------------

    def submit(self, params: dict[str, Any], name: str) -> dict[str, Any]:
        with self._lock:
            if self._current_job_id is not None:
                raise BacktestBusyError("已有回测正在运行，请等待其完成后再提交（不支持并发/排队）。")
            job_id = str(uuid.uuid4())
            now = utc_now()
            self._storage.create_job({
                "id": job_id, "name": name, "status": "RUNNING", "progress": 0.0,
                "total_days": None, "params": params, "created_at": now, "updated_at": now,
            })
            self._current_job_id = job_id
            self._start_worker(job_id, params, resume_state=None)
            return {"job_id": job_id, "status": "RUNNING"}

    def resume(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if self._current_job_id is not None:
                raise BacktestBusyError("已有回测正在运行，请等待其完成后再续传。")
            job = self._storage.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] not in RESUMABLE_STATUSES:
                raise ValueError(
                    f"任务状态为 {job['status']}，不可续传（仅 {sorted(RESUMABLE_STATUSES)} 可续传）。"
                )
            checkpoint = self._storage.get_checkpoint(job_id)
            resume_state = checkpoint["engine_state"] if checkpoint else None
            self._storage.update_job(job_id, status="RUNNING", error=None)
            self._current_job_id = job_id
            self._start_worker(job_id, job["params"], resume_state=resume_state, checkpoint=checkpoint)
            return {"job_id": job_id, "status": "RUNNING", "resumed": resume_state is not None}

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if self._current_job_id != job_id:
                job = self._storage.get_job(job_id)
                if not job:
                    raise KeyError(job_id)
                return {"job_id": job_id, "status": job["status"], "cancelled": False,
                        "reason": "该任务当前未在运行。"}
            self._cancel_event.set()
            return {"job_id": job_id, "status": "CANCELLING", "cancelled": True}

    def delete(self, job_id: str) -> dict[str, Any]:
        """放弃并彻底删除一个已到终态的作业（作业行 + 检查点）。

        背景：前端「放弃」原本只清前端在途状态 + 写 sessionStorage（刷新即丢），
        服务端那行 CANCELLED/FAILED/INTERRUPTED 永远还在，一刷新又被 list_jobs
        拉回来重新弹「可续传」横幅。这里提供真正的删除，供「放弃」调用。

        安全边界：
        - 只允许删终态作业（CANCELLED / FAILED / INTERRUPTED）。RUNNING / CANCELLING
          一律拒绝——RUNNING 可能真有 worker 在跑（删了会失去唯一的状态账本），
          CANCELLING 应走 cancel() 等它落到终态再删。
        - 删作业行时一并清检查点，避免留下孤儿检查点。
        - 作业行 id 即报告 id，但「放弃」针对的是没跑出报告的终态作业，正常无报告
          可删；即便同 id 报告存在也不在此处删报告（报告有自己的删除入口）。
        """
        with self._lock:
            if self._current_job_id == job_id:
                raise ValueError("该任务正在运行，请先取消再放弃。")
            job = self._storage.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] not in RESUMABLE_STATUSES:
                raise ValueError(
                    f"任务状态为 {job['status']}，不可放弃删除（仅 "
                    f"{sorted(RESUMABLE_STATUSES)} 可删）。"
                )
            self._storage.delete_checkpoint(job_id)
            self._storage.delete_job(job_id)
            return {"job_id": job_id, "status": job["status"], "deleted": True}

    def delete_batch(self, job_id: str) -> dict[str, Any]:
        """删除一个已完成的多账户批次作业及其全部逐账户报告。

        背景：批次作业（accounts 非空）完成后每账户落一份独立报告，逐账户报告 id
        存在 job["result"]["accounts"][*]["id"]，报告本身不存 job_id，这是唯一关联线索。
        因此删批次必须连带删掉这 N 份报告，否则会留下孤儿报告。

        安全边界：
        - RUNNING / CANCELLING 一律拒绝（同 delete：RUNNING 可能真有 worker 在跑）。
        - 只有 result.batch 为真的多账户作业才走这里；单账户作业没有逐账户报告，
          应走单报告删除 / delete()。
        - 先按 accounts 里的报告 id 批量删报告（连带清同 id 的 checkpoints / jobs），
          再清批次作业自身的 checkpoint 与作业行。
        """
        with self._lock:
            if self._current_job_id == job_id:
                raise ValueError("该批次正在运行，请先取消再删除。")
            job = self._storage.get_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] in {"RUNNING", "CANCELLING"}:
                raise ValueError(
                    f"批次状态为 {job['status']}，不可删除；请先取消并等它落到终态。"
                )
            result = job.get("result")
            if not (isinstance(result, dict) and result.get("batch")):
                raise ValueError("该作业不是多账户批次，请走单报告删除。")
            ids = [str(a["id"]) for a in result.get("accounts", []) if a.get("id")]
            deleted_reports = self._storage.delete_backtests(ids)
            self._storage.delete_checkpoint(job_id)
            self._storage.delete_job(job_id)
            return {
                "job_id": job_id,
                "deleted_reports": deleted_reports,
                "deleted": True,
            }

    def recover_interrupted(self) -> int:
        """进程启动时清理遗留任务（worker 线程与取消事件都在内存里，重启后不会再跑）：
        - RUNNING → INTERRUPTED：容器重启=被打断，可从检查点续传。
        - CANCELLING → CANCELLED：重启时正在取消，取消请求已随进程丢失，转可续传终态。
        两种都收敛到「可续传终态」，保证前端刷新后能重新挂上并提供续跑入口。
        """
        count = 0
        for job in self._storage.list_jobs_by_status("RUNNING"):
            self._storage.update_job(job["id"], status="INTERRUPTED",
                                     error="进程重启导致回测中断，可从检查点续传。")
            count += 1
        for job in self._storage.list_jobs_by_status("CANCELLING"):
            self._storage.update_job(job["id"], status="CANCELLED",
                                     error="进程重启时任务正在取消，已转为可续传终态。")
            count += 1
        return count

    # -- 内部：工作线程 ---------------------------------------------------

    def _start_worker(self, job_id: str, params: dict[str, Any],
                      resume_state: dict[str, Any] | None,
                      checkpoint: dict[str, Any] | None = None) -> None:
        self._cancel_event.clear()
        # 可变容器：progress 回调在 builder 构造引擎之后才可能触发（引擎 run 时才回调），
        # 这里用 holder 让闭包在触发时读到已构造好的引擎，避免引用未赋值的局部变量。
        # 多账户：states / progress / cursors 按 engine_index 分槽，各账户引擎并发回调互不覆盖。
        holder: dict[str, Any] = {
            "engines": [], "states": {}, "progress": {}, "cursors": {},
            "last_ckpt_day": -1,  # 上次写检查点时的「最慢账户进度」里程碑
            "running": True,      # 作业运行标志（里程碑时核对 DB，避免每交易日建连）
        }
        # 作业层计时器：save_checkpoint 在作业层（不在引擎内）调用，单独用一个
        # collector 记录；作业完成时把它的 drain() 并入各报告的 perf_timings。
        # 每个作业新建一个，避免跨作业累加（manager 是长生命周期单例）。
        checkpoint_perf = PerfTimingsCollector()

        def on_progress(engine_index: int, done: int, total: int,
                        cursor_date: str, engine_state: dict[str, Any],
                        account_state: dict[str, Any] | None = None,
                        strategy_state: dict[str, Any] | None = None) -> None:
            # 引擎交易日边界同步回调；读取账户/策略快照一并落检查点 + 更新进度。
            # 线程路径：引擎在 holder["engines"]，快照由引擎读；进程路径：子进程经 Pipe
            # 直接把 account/strategy 快照随进度传回（引擎不在本进程，读不到）。
            with self._lock:
                # 取消/终止响应由引擎侧 should_cancel()（内存 _cancel_event）保证，≤1 交易日。
                # 这里原本每交易日都 get_job() 读一次 SQLite 连接（py-spy 实测建连是瓶颈），
                # 降为「每 CHECKPOINT_EVERY_DAYS 里程碑才核对一次 DB 状态」；其余回调用内存
                # holder["running"] 判断（由里程碑核对 + worker 启动/终止时维护）。
                if self._cancel_event.is_set():
                    return
                if holder.get("running", True) is False:
                    return
                engines = holder["engines"]
                engine = engines[engine_index] if 0 <= engine_index < len(engines) else None
                if account_state is None and engine is not None:
                    account_state = engine.account.snapshot_state()
                if strategy_state is None and engine is not None:
                    strategy_state = engine.strategy.state_dict()
                account_state = account_state or {}
                strategy_state = strategy_state or {}
                holder["states"][engine_index] = {
                    "account_state": account_state,
                    "strategy_state": strategy_state,
                    "engine_state": engine_state,
                }
                holder["progress"][engine_index] = (done, total)
                holder["cursors"][engine_index] = cursor_date
                count = int(holder.get("count") or len(engines))
                progress = self._aggregate_progress(holder, done, total)
                # 多账户：所有引擎都至少报过一次进度才落检查点，否则缺槽位无法续跑
                # （作业刚起就被打断时宁可整作业重跑，也不写半份状态）。
                if count > 1 and len(holder["states"]) < count:
                    return
                # 进度与检查点节流（2026-12-17 性能修复）：
                # py-spy 实测瓶颈不是 7MB checkpoint 序列化，而是每次 on_progress 的
                # update_job（sqlite3.connect + PRAGMA journal_mode=WAL）——每交易日×5账户
                # ≈8366 次建连/锁竞争，内存紧张时表现为 CPU 空等、进度停滞。
                # 用「最慢账户 done 里程碑」把 update_job + checkpoint 一起降频到每
                # CHECKPOINT_EVERY_DAYS 天一次：DB 写 8366→~420 次；断点回退≤N 天，
                # 结果由引擎内存完整产出、不受影响。首次里程碑无条件写基线（短作业/早期取消可续跑）。
                done_days = [d for d, _ in holder["progress"].values()]
                min_done = min(done_days) if done_days else done
                last_day = int(holder.get("last_ckpt_day") or -1)
                if last_day >= 0 and min_done - last_day < CHECKPOINT_EVERY_DAYS:
                    return
                holder["last_ckpt_day"] = min_done
                # 里程碑时核对一次 DB 状态（降级为每 N 天一次，非每交易日）：
                # 若作业已被外部改成非 RUNNING，标记 holder 让后续回调直接跳过。
                db_job = self._storage.get_job(job_id)
                if not db_job or db_job["status"] != "RUNNING":
                    holder["running"] = False
                    return
                self._storage.update_job(job_id, progress=progress,
                                         cursor_date=self._aggregate_cursor_date(holder, cursor_date),
                                         cursor_index=engine_state.get("cursor_index"),
                                         total_days=total)
                if count > 1:
                    # 多账户：逐引擎状态打包进 engine_state 列，行级 account/strategy/cursor
                    # 一律留空，续跑按槽位恢复——否则会被读成「某一个账户」的局部状态。
                    row_account_state, row_strategy_state, row_cursor_index = {}, {}, None
                else:
                    row_account_state, row_strategy_state = account_state, strategy_state
                    row_cursor_index = engine_state.get("cursor_index")
                # save_checkpoint 落盘计时（作业层操作，与引擎各阶段分属不同 operation 键）。
                with checkpoint_perf.record("save_checkpoint", detail={
                    "cursor_date": self._aggregate_cursor_date(holder, cursor_date),
                    "engines": count,
                }):
                    self._storage.save_checkpoint(
                        job_id, self._aggregate_cursor_date(holder, cursor_date),
                        row_cursor_index, row_account_state, row_strategy_state,
                        self._checkpoint_engine_state(holder, count),
                    )

        def should_cancel() -> bool:
            return self._cancel_event.is_set()

        def worker() -> None:
            try:
                execution = self._builder(
                    params,
                    {"on_progress": on_progress, "should_cancel": should_cancel},
                    resume_state, checkpoint,
                )
                if execution.is_process:
                    # 进程级并行：引擎在子进程内重建，父进程只做调度/进度/汇总。
                    account_count = len(execution.process_specs)
                    holder["count"] = account_count
                    reports = self._run_engines_process(
                        execution.process_specs, on_progress, execution.runner,
                    )
                else:
                    engines = list(execution.engines)
                    holder["engines"] = engines
                    holder["count"] = len(engines)
                    # 引擎侧钩子在这里统一接线（引擎自身的钩子契约仍是 4 参）：
                    # 多账户时给每个引擎包上 engine_index，作业层据此分槽落检查点。
                    for index, engine in enumerate(engines):
                        engine.hooks = {
                            "on_progress": _engine_on_progress(index, on_progress),
                            "should_cancel": should_cancel,
                        }
                    resume_slots = multi_states(resume_state)
                    if len(engines) > 1:
                        # 多账户作业：逐引擎还原账户/策略状态，然后并发跑 N 个引擎。
                        # 报告不共用 job_id（job_id 不是报告 id），逐份打标后由 on_complete 落库。
                        self._restore_multi_from_checkpoint(engines, resume_slots)
                        reports = self._run_engines(engines, resume_slots)
                    else:
                        engine = engines[0] if engines else None
                        self._restore_from_checkpoint(engine, checkpoint)
                        reports = [engine.run(resume_state=resume_state)] if engine else []
                # 把作业层 save_checkpoint 计时并入各报告的 perf_timings：引擎各阶段
                # 计时已随报告回传（线程路径直接来自 engine.run，进程路径经 Pipe 回传），
                # 这里再叠加作业层记录的 save_checkpoint（作为其中一个 operation 键）。
                # 线程/进程模式 on_progress 都在父进程执行，故两种模式都能并入。
                checkpoint_timings = checkpoint_perf.drain()
                if checkpoint_timings:
                    for report in reports:
                        if not isinstance(report, dict):
                            continue
                        data_info = report.get("data_info")
                        if not isinstance(data_info, dict):
                            data_info = report["data_info"] = {}
                        data_info["perf_timings"] = merge_perf_timings(
                            data_info.get("perf_timings"), checkpoint_timings,
                        )
                account_count = int(holder.get("count") or len(reports))
                if any(report.get("status") == "CANCELLED" for report in reports):
                    self._storage.update_job(job_id, status="CANCELLED",
                                             error="已按请求在交易日边界停止，可从检查点续传。")
                else:
                    # 单账户：job_id 即报告 id，前端完成后据 job_id 取完整报告
                    # （GET /api/backtests/{id}）。多账户：逐份打标保存，批次摘要落作业行。
                    if account_count <= 1 and reports:
                        reports[0]["id"] = job_id
                    # 「落报告 → 删检查点 → 置 COMPLETED」必须在一把锁内原子完成，且
                    # **顺序不能反**：终态必须最后落库。原因——wait_for_terminal 等外部
                    # 观察者轮询 get_job **不持本锁**，一旦看到 COMPLETED 就立刻断言/操作
                    # （如「完成后清检查点」）。若先置 COMPLETED 再删检查点，存在「状态已
                    # 可见、检查点还没删」的窗口，观察者会读到残留检查点（CI 偶发复现
                    # test_*_completes_with_callback）。把删检查点放在置终态之前，终态一
                    # 可见检查点必然已清。用 self._lock（manager 锁，与 storage 锁是两把，
                    # 不会死锁）原子化，滞留的 on_progress 要么在块前完整写完（随即被删）、
                    # 要么在块后看到非 RUNNING 直接 return，不会再插入写检查点。
                    with self._lock:
                        summary = execution.on_complete(reports)
                        self._storage.delete_checkpoint(job_id)
                        self._storage.update_job(
                            job_id, status="COMPLETED", progress=100.0,
                            result=summary if isinstance(summary, dict) else None,
                        )
            except Exception as cause:  # noqa: BLE001 任务线程兜底，错误落库供前端展示
                self._storage.update_job(job_id, status="FAILED", error=str(cause))
            finally:
                with self._lock:
                    if self._current_job_id == job_id:
                        self._current_job_id = None
                    self._cancel_event.clear()

        thread = threading.Thread(target=worker, name=f"backtest-job-{job_id[:8]}", daemon=True)
        thread.start()

    @staticmethod
    def _aggregate_progress(holder: dict[str, Any], done: int, total: int) -> float:
        """进度 = 各账户进度的平均（同一条时间线，口径一致），且单调不回退。"""
        pairs = [(d, t) for _, (d, t) in holder["progress"].items() if t]
        ratios = [d / t for d, t in pairs] or [0.0]
        progress = round(100.0 * (sum(ratios) / len(ratios)), 2)
        progress = max(progress, float(holder.get("last_progress") or 0.0))
        holder["last_progress"] = progress
        return progress

    @staticmethod
    def _aggregate_cursor_date(holder: dict[str, Any], cursor_date: str | None) -> str | None:
        """作业级游标取各账户最小值（最慢的那个），与 checkpoint 的恢复口径一致。"""
        dates = [date for date in holder["cursors"].values() if date]
        return min(dates) if dates else cursor_date

    @staticmethod
    def _checkpoint_engine_state(holder: dict[str, Any], count: int) -> dict[str, Any]:
        """把 N 个引擎的状态打包进检查点的 engine_state 列（单账户沿用旧格式）。"""
        states = holder["states"]
        if count <= 1:
            return (states.get(0) or {}).get("engine_state") or {}
        return {
            "_multi": True,
            "states": [
                states.get(index) or {"account_state": {}, "strategy_state": {}, "engine_state": {}}
                for index in range(count)
            ],
        }

    def _run_engines(self, engines: list[Any],
                     multi_states: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """并发跑 N 个账户引擎并收集各自报告。

        每个引擎都挂了同一个 ``should_cancel``（``_cancel_event``），取消时全部在交易日
        边界停止；某个引擎抛错直接向上抛，由 worker 兜底把作业置 FAILED（可续传）。
        """
        reports: list[dict[str, Any] | None] = [None] * len(engines)

        def _one(index: int) -> dict[str, Any]:
            slot = (
                multi_states[index]
                if multi_states and index < len(multi_states) else None
            )
            return engines[index].run(resume_state=(slot or {}).get("engine_state") or None)

        with ThreadPoolExecutor(max_workers=max(1, len(engines)),
                                thread_name_prefix="backtest-engine") as pool:
            futures = [pool.submit(_one, index) for index in range(len(engines))]
            errors: list[BaseException] = []
            for index, future in enumerate(futures):
                try:
                    reports[index] = future.result()
                except Exception as cause:  # noqa: BLE001 透传给 worker 兜底
                    errors.append(cause)
        if errors:
            raise errors[0]
        return [report or {} for report in reports]

    def _run_engines_process(self, specs: list[dict[str, Any]],
                             on_progress: Callable[..., None],
                             runner: Callable[..., None] | None = None,
                             ) -> list[dict[str, Any]]:
        """进程级并行跑 N 个账户引擎（每个一个子进程），经 Pipe 收进度/结果。

        子进程在各自进程内重建引擎并跑一个账户，突破 GIL 对 CPU 密集模拟的串行化。
        取消：共享 ``multiprocessing.Event`` 置位 → 各子进程在交易日边界停止并返回
        CANCELLED 报告。某子进程抛错 → 该错误经 Pipe 回传，worker 兜底置 FAILED。
        ``runner`` 默认 ``run_engine_child``（真实子进程入口）；测试可注入替身以脱离
        真实引擎/数据源（Windows spawn 下替身需为可导入模块的顶层函数）。
        """
        import multiprocessing
        import time

        if runner is None:
            from .backtest_process import run_engine_child

            runner = run_engine_child

        cancel_event = multiprocessing.Event()
        children: list[Any] = []
        pipes: list[Any] = []
        try:
            for spec in specs:
                parent_conn, child_conn = multiprocessing.Pipe(duplex=False)
                proc = multiprocessing.Process(
                    target=runner, args=(spec, child_conn, cancel_event),
                    name=f"backtest-account-{len(children)}", daemon=True,
                )
                proc.start()
                child_conn.close()  # 父进程持有的是 parent 端
                children.append(proc)
                pipes.append(parent_conn)

            reports: list[dict[str, Any] | None] = [None] * len(specs)
            remaining = len(specs)
            while remaining:
                for index, conn in enumerate(pipes):
                    if conn.poll():
                        msg = conn.recv()
                        kind = msg[0]
                        if kind == "progress":
                            (_, done, total, cursor_date, engine_state,
                             account_state, strategy_state) = msg
                            on_progress(index, done, total, cursor_date, engine_state,
                                        account_state, strategy_state)
                        elif kind == "done":
                            reports[index] = msg[1]
                            remaining -= 1
                        elif kind == "error":
                            raise RuntimeError(f"回测子进程失败：\n{msg[1]}")
                # 用户取消：置共享事件让子进程在交易日边界停下。
                if self._cancel_event.is_set():
                    cancel_event.set()
                time.sleep(0.01)
            return [report or {} for report in reports]
        finally:
            for proc in children:
                if proc.is_alive():
                    proc.terminate()
                proc.join()
            for conn in pipes:
                conn.close()

    @staticmethod
    def _restore_from_checkpoint(engine: Any, checkpoint: dict[str, Any] | None) -> None:
        if not checkpoint:
            return
        account_state = checkpoint.get("account_state") or {}
        strategy_state = checkpoint.get("strategy_state") or {}
        if account_state and hasattr(engine, "account"):
            engine.account.restore_state(account_state)
        if strategy_state and hasattr(engine, "strategy"):
            engine.strategy.load_state(strategy_state)

    @staticmethod
    def _restore_multi_from_checkpoint(engines: list[Any],
                                       states: list[dict[str, Any]] | None) -> None:
        """多账户检查点恢复：逐引擎还原账户/策略状态。

        引擎自身状态（游标 / 净值曲线 / 轨迹…）由 ``run(resume_state=...)`` 传入，
        这里只补账户与策略两份。
        """
        if not states:
            return
        for index, engine in enumerate(engines):
            slot = states[index] if index < len(states) else None
            if not slot:
                continue
            account_state = slot.get("account_state") or {}
            strategy_state = slot.get("strategy_state") or {}
            if account_state and hasattr(engine, "account"):
                engine.account.restore_state(account_state)
            if strategy_state and hasattr(engine, "strategy"):
                engine.strategy.load_state(strategy_state)