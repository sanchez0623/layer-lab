"""参数优化后台任务管理器：顺序跑 trial + 进度/取消/恢复 + 复用回测引擎。

设计约束（对齐 AGENTS.md）：
- **复用同一套回测引擎**：每个 trial 都是一次完整的 ``FunnelRotationBacktest.run()``
  （配置快照天然满足「交易进行中的逻辑定格」，架构原则 1/3），本模块不含任何交易逻辑。
- **单一作业串行、不排队**：同一时刻只允许一个优化作业在跑（与回测作业同口径），
  运行期间新提交返回「已有优化任务在运行」（端点 409）。
- **只落摘要**：每 trial 落 metrics 摘要 + returns_stats + 日收益，不落完整
  ``equity_curve``（2000 个 trial 全量曲线会把库撑爆）。
- **可选进程池并行**：设置 ``LAYERLAB_BACKTEST_PROCESS_POOL`` 且传入 ``trial_runner``
  时，同一折内的多个 trial 走子进程并行（复用 ``process_workers`` 开关语义）。
"""

from __future__ import annotations

import threading
import traceback
import uuid
from typing import Any, Callable, Sequence

from .backtest import ScreenCache
from .backtest_process import build_funnel_engine, build_backtest_services, process_workers
from .domain import StrategyConfig, utc_now
from .optimization import (
    DEFAULT_MAX_TRIALS,
    SCORE_FIELDS,
    expand_grid,
    extract_score,
    make_walk_forward_folds,
    parse_param_space,
    sample_random,
    summarize,
    trial_payload,
    validate_param_space,
)

TERMINAL_STATUSES = {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}
RESUMABLE_STATUSES = {"CANCELLED", "FAILED", "INTERRUPTED"}


class OptimizationBusyError(RuntimeError):
    """已有优化任务在运行，拒绝并发提交（串行不排队）。"""


class _Cancelled(RuntimeError):
    """内部信号：作业被取消（在 trial 边界抛出）。"""


# ---------------------------------------------------------------------------
# 引擎装配（进程路径与主进程共用，防止口径漂移）
# ---------------------------------------------------------------------------


def build_optimization_engine(
    store: Any,
    market: Any,
    screener_config: Any,
    config: StrategyConfig,
    base: dict[str, Any],
    quan: Any = None,
    screen_cache: Any = None,
    l1_metrics_slot: Any = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> Any:
    """按「回测基线 base + 本 trial 的配置」建一个漏斗引擎。

    只做参数搬运：交易/撮合/选股全部由 ``FunnelRotationBacktest`` 承担（架构原则 1）。
    ``base`` 字段与 ``/api/optimizations`` 请求体 ``base`` 一致：
    mode/initial_cash/start_date/end_date/screener/symbols/boards/index_gate/first_day_entry。
    """
    mode = str(base.get("mode") or "funnel")
    if mode not in {"funnel", "manual", "random"}:
        raise ValueError(f"不支持的优化基线模式: {mode}")
    manual = mode == "manual"
    random_pick = mode == "random"
    symbols = [str(item) for item in (base.get("symbols") or [])] if manual else None
    universe: list[str] | None = None
    seed = base.get("random_seed") if random_pick else None
    if random_pick:
        from .symbols import resolve_random_universe  # noqa: PLC0415

        universe = resolve_random_universe(store, [
            str(item) for item in (base.get("boards") or [])
        ])
        if not universe:
            raise ValueError("所选板块在本地日线库中没有可用标的。")
    account = {
        "name": base.get("name") or "参数优化",
        "initial_cash": float(base.get("initial_cash") or 4_000_000.0),
        "pick_index": int(base.get("pick_index") or 1),
        "start_date": start_date if start_date is not None else base.get("start_date"),
        "end_date": end_date if end_date is not None else base.get("end_date"),
    }
    return build_funnel_engine(
        store, market, screener_config, config, account, quan,
        screen_cache=screen_cache,
        l1_metrics_slot=l1_metrics_slot,
        symbols=symbols,
        index_gate=str(base.get("index_gate") or "auto"),
        first_day_entry=bool(base.get("first_day_entry", True)),
        random_pick=random_pick,
        seed=seed,
        universe=universe,
    )


def run_optimization_trial_child(spec: dict[str, Any]) -> dict[str, Any]:
    """子进程入口（模块级，可被 spawn pickle）：重建服务 → 跑一个 trial → 回摘要。

    ``spec`` 键：``data_dir`` / ``base`` / ``config``（trial 的完整配置 dict）/
    ``screener``（ScreenerConfig dict）/ ``start_date`` / ``end_date``。
    """
    try:
        from .screener import ScreenerConfig  # noqa: PLC0415

        store, market, quan = build_backtest_services(spec["data_dir"])
        config = StrategyConfig.from_dict(spec["config"])
        screener = ScreenerConfig.from_dict({
            **(spec.get("screener") or {}), "enable_fundamental_veto": False,
        })
        engine = build_optimization_engine(
            store, market, screener, config, spec["base"], quan,
            screen_cache=ScreenCache(),
            start_date=spec.get("start_date"), end_date=spec.get("end_date"),
        )
        report = engine.run()
        payload = trial_payload(report)
        if report.get("status") == "CANCELLED":
            return {**payload, "cancelled": True}
        return payload
    except Exception:  # noqa: BLE001 子进程兜底：错误作为 trial 失败回传，不拖垮整个作业
        return {"error": traceback.format_exc(), "metrics": {}, "returns_stats": {},
                "daily_returns": []}


# ---------------------------------------------------------------------------
# 作业管理器
# ---------------------------------------------------------------------------


class OptimizationJobManager:
    """管理参数优化后台任务的生命周期。

    builder(base, config, hooks, context) -> report dict：
      由 ``main.create_app`` 注入的数据依赖工厂（内部复用 ``build_funnel_engine``）。
    context_factory() -> dict：作业级共享上下文（选股缓存 / L1 指标槽），默认空。
    trial_runner(spec) -> payload：可选的进程级并行入口，默认 None（纯线程顺序跑）。
    """

    def __init__(
        self,
        storage: Any,
        builder: Callable[..., dict[str, Any]],
        context_factory: Callable[[], dict[str, Any]] | None = None,
        trial_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._storage = storage
        self._builder = builder
        self._context_factory = context_factory
        self._trial_runner = trial_runner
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
        base_params = job.get("base_params") or {}
        total = int(base_params.get("_total_trials") or 0)
        progress = float(job.get("progress") or 0.0)
        done = round(progress / 100.0 * total) if total else 0
        return {
            "id": job["id"], "name": job["name"], "status": job["status"],
            "method": job["method"], "progress": progress,
            "cursor": f"{min(done, total)}/{total}" if total else "0/0",
            "created_at": job["created_at"], "updated_at": job["updated_at"],
            "error": job.get("error"), "summary": job.get("summary"),
        }

    def get(self, job_id: str) -> dict[str, Any] | None:
        job = self._storage.get_optimization_job(job_id)
        return self._job_view(job) if job else None

    def list(self) -> list[dict[str, Any]]:
        return [self._job_view(job) for job in self._storage.list_optimization_jobs()]

    def trials(self, job_id: str, fold_index: int | None = None) -> list[dict[str, Any]]:
        return self._storage.list_optimization_trials(job_id, fold_index=fold_index)

    # -- 提交 / 取消 / 删除 / 恢复 ----------------------------------------

    def submit(self, params: dict[str, Any], name: str) -> dict[str, Any]:
        with self._lock:
            if self._current_job_id is not None:
                raise OptimizationBusyError(
                    "已有参数优化任务在运行，请等待其完成后再提交（不支持并发/排队）。"
                )
            plan = self._plan(params)
            job_id = str(uuid.uuid4())
            now = utc_now()
            base_params = {
                "method": plan["method"], "score": plan["score"],
                "base": plan["base"], "param_space": params.get("param_space") or {},
                "method_config": plan["method_config"],
                "_total_trials": plan["total_trials"],
            }
            self._storage.save_optimization_job({
                "id": job_id, "name": name, "status": "RUNNING",
                "method": plan["method"], "created_at": now, "updated_at": now,
                "base_params": base_params, "progress": 0.0, "summary": None, "error": None,
            })
            self._current_job_id = job_id
            self._start_worker(job_id, base_params, plan)
            return self._job_view(self._storage.get_optimization_job(job_id))

    def resume(self, job_id: str) -> dict[str, Any]:
        """从已完成 trial 断点续跑：跳过已落库的 (fold_index, trial_index)。"""
        with self._lock:
            if self._current_job_id is not None:
                raise OptimizationBusyError("已有参数优化任务在运行，请等待其完成后再续传。")
            job = self._storage.get_optimization_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] not in RESUMABLE_STATUSES:
                raise ValueError(
                    f"任务状态为 {job['status']}，不可续传（仅 {sorted(RESUMABLE_STATUSES)} 可续传）。"
                )
            base_params = job.get("base_params") or {}
            plan = self._plan({"method": job["method"], "score": base_params.get("score"),
                               "base": base_params.get("base"),
                               "param_space": base_params.get("param_space"),
                               "method_config": base_params.get("method_config")})
            self._storage.update_optimization_job(job_id, status="RUNNING", error=None)
            self._current_job_id = job_id
            self._start_worker(job_id, base_params, plan, resume=True)
            return self._job_view(self._storage.get_optimization_job(job_id))

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._storage.get_optimization_job(job_id)
            if not job:
                raise KeyError(job_id)
            if self._current_job_id != job_id:
                return {"id": job_id, "status": job["status"], "cancelled": False,
                        "reason": "该任务当前未在运行。"}
            self._cancel_event.set()
            return {"id": job_id, "status": "CANCELLING", "cancelled": True}

    def delete(self, job_id: str) -> dict[str, Any]:
        """删除作业及其全部 trial（运行中拒绝，避免删掉唯一的状态账本）。"""
        with self._lock:
            if self._current_job_id == job_id:
                raise ValueError("该任务正在运行，请先取消再删除。")
            job = self._storage.get_optimization_job(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] not in TERMINAL_STATUSES:
                raise ValueError(f"任务状态为 {job['status']}，不可删除；请先取消。")
            deleted = self._storage.delete_optimization_job(job_id)
            return {"deleted": bool(deleted), "id": job_id}

    def recover_interrupted(self) -> int:
        """进程启动时把遗留 RUNNING/CANCELLING 收敛到可续传终态。"""
        count = 0
        for status, target, message in (
            ("RUNNING", "INTERRUPTED", "进程重启导致优化中断，可续传（跳过已完成 trial）。"),
            ("CANCELLING", "CANCELLED", "进程重启时任务正在取消，已转为可续传终态。"),
        ):
            for job in self._storage.list_optimization_jobs_by_status(status):
                self._storage.update_optimization_job(job["id"], status=target, error=message)
                count += 1
        return count

    # -- 计划（参数空间 → trial 列表 + 折窗口） ---------------------------

    def _plan(self, params: dict[str, Any]) -> dict[str, Any]:
        method = str(params.get("method") or "grid")
        if method not in ("grid", "random", "holdout", "walk_forward"):
            raise ValueError(f"不支持的优化方法: {method}")
        score = str(params.get("score") or "sharpe_ratio")
        if score not in SCORE_FIELDS:
            raise ValueError(f"不支持的评分键: {score}（可选 {', '.join(SCORE_FIELDS)}）")
        base = params.get("base") or {}
        if not isinstance(base, dict):
            raise ValueError("base 必须是对象")
        method_config = dict(params.get("method_config") or {})
        max_trials = int(method_config.get("max_trials") or DEFAULT_MAX_TRIALS)
        space = parse_param_space(params.get("param_space"))
        space = validate_param_space(space, base.get("config") or {}, max_trials)
        if method == "random":
            n = min(max_trials, space.size())
            combos = sample_random(space, n, method_config.get("seed"))
        else:
            combos = expand_grid(space)
        start, end = base.get("start_date"), base.get("end_date")
        if not start or not end:
            raise ValueError("base.start_date / base.end_date 必填（优化区间）")
        folds: list[dict[str, Any]] = []
        if method == "grid":
            folds = [{"fold": 0, "train": [start, end], "test": None}]
        elif method == "random":
            folds = [{"fold": 0, "train": [start, end], "test": None}]
        elif method == "holdout":
            split = method_config.get("split_date")
            if not split:
                raise ValueError("holdout 方法必须提供 method_config.split_date（IS/OOS 切分日）")
            from datetime import datetime, timedelta  # noqa: PLC0415

            split_day = datetime.strptime(str(split)[:10], "%Y-%m-%d").date()
            start_day = datetime.strptime(str(start)[:10], "%Y-%m-%d").date()
            end_day = datetime.strptime(str(end)[:10], "%Y-%m-%d").date()
            if not start_day < split_day <= end_day:
                raise ValueError("split_date 必须落在 (start_date, end_date] 区间内")
            folds = [{
                "fold": 0,
                "train": [start, (split_day - timedelta(days=1)).isoformat()],
                "test": [split_day.isoformat(), end],
            }]
        else:  # walk_forward
            windows = make_walk_forward_folds(
                start, end,
                int(method_config.get("train_days") or 0),
                int(method_config.get("test_days") or 0),
                str(method_config.get("window") or "rolling"),
                method_config.get("folds"),
            )
            folds = [
                {"fold": index, "train": [window["train_start"], window["train_end"]],
                 "test": [window["test_start"], window["test_end"]]}
                for index, window in enumerate(windows)
            ]
        oos_count = sum(1 for fold in folds if fold["test"])
        total = len(combos) * len(folds) + oos_count
        return {
            "method": method, "score": score, "base": base, "combos": combos,
            "folds": folds, "method_config": method_config, "total_trials": total,
            "fold_windows": [
                {"fold": fold["fold"], "train": fold["train"], "test": fold["test"]}
                for fold in folds
            ],
        }

    # -- 内部：工作线程 ---------------------------------------------------

    def _start_worker(self, job_id: str, base_params: dict[str, Any],
                      plan: dict[str, Any], resume: bool = False) -> None:
        self._cancel_event.clear()

        def worker() -> None:
            try:
                self._execute(job_id, plan, resume=resume)
            except _Cancelled:
                self._storage.update_optimization_job(
                    job_id, status="CANCELLED", error="已按请求停止（可续传：跳过已完成 trial）。",
                )
            except Exception as cause:  # noqa: BLE001 任务线程兜底，错误落库供前端展示
                self._storage.update_optimization_job(
                    job_id, status="FAILED", error=str(cause) or traceback.format_exc(),
                )
            finally:
                with self._lock:
                    if self._current_job_id == job_id:
                        self._current_job_id = None
                    self._cancel_event.clear()

        thread = threading.Thread(
            target=worker, name=f"optimization-job-{job_id[:8]}", daemon=True,
        )
        thread.start()

    def _execute(self, job_id: str, plan: dict[str, Any], resume: bool = False) -> None:
        base = plan["base"]
        base_config = StrategyConfig.from_dict(base.get("config") or {})
        combos: list[dict[str, Any]] = plan["combos"]
        folds: list[dict[str, Any]] = plan["folds"]
        total = int(plan["total_trials"]) or 1
        context = self._context_factory() if self._context_factory else {}
        stored: dict[tuple[int, int], dict[str, Any]] = {}
        if resume:
            for row in self._storage.list_optimization_trials(job_id):
                stored[(int(row["fold_index"]), int(row["trial_index"]))] = row
        done = len(stored)

        def record(fold_index: int, trial_index: int, params: dict[str, Any],
                   payload: dict[str, Any], is_oos: bool) -> dict[str, Any]:
            nonlocal done
            row = {
                "id": str(uuid.uuid4()), "job_id": job_id, "fold_index": fold_index,
                "trial_index": trial_index, "params": params,
                "metrics": payload.get("metrics") or {},
                "returns_stats": payload.get("returns_stats") or {},
                "daily_returns": payload.get("daily_returns") or [],
                "score": extract_score(payload.get("metrics"), plan["score"]),
                "is_oos": is_oos, "error": payload.get("error"),
                "created_at": utc_now(),
            }
            self._storage.save_optimization_trial(row)
            done += 1
            self._storage.update_optimization_job(
                job_id, progress=round(100.0 * min(done, total) / total, 2),
            )
            return self._trial_from_row(row)

        slot = 0
        for fold in folds:
            if self._cancel_event.is_set():
                raise _Cancelled()
            fold_index = int(fold["fold"])
            slots = list(range(slot, slot + len(combos)))
            slot += len(combos)
            oos_slot = slot if fold.get("test") else None
            if oos_slot is not None:
                slot += 1
            # IS：本折全部组合（已落库的跳过，其余按批跑，可走进程池）
            pending = [
                (trial_index, params) for trial_index, params in zip(slots, combos)
                if (fold_index, trial_index) not in stored
            ]
            payloads = self._run_batch(
                base, base_config, [params for _, params in pending], fold["train"], context,
            )
            fold_results: list[dict[str, Any]] = [
                record(fold_index, trial_index, params, payload, False)
                for (trial_index, params), payload in zip(pending, payloads)
            ]
            for trial_index in slots:
                row = stored.get((fold_index, trial_index))
                if row is not None:
                    fold_results.append(self._trial_from_row(row))
            if oos_slot is None:
                continue
            best = None
            for trial in fold_results:
                if trial["score"] is None:
                    continue
                if best is None or trial["score"] > best["score"]:
                    best = trial
            if best is None:
                continue  # 该折全部失败：跳过 OOS，避免拿空参数跑
            if (fold_index, oos_slot) in stored:
                continue
            if self._cancel_event.is_set():
                raise _Cancelled()
            payload = self._run_trial(base, base_config, best["params"], fold["test"], context)
            record(fold_index, oos_slot, best["params"], payload, True)

        collected = [
            self._trial_from_row(row)
            for row in self._storage.list_optimization_trials(job_id)
        ]
        summary = summarize(
            plan["method"], plan["score"], collected, {"fold_windows": plan["fold_windows"]},
        )
        self._storage.update_optimization_job(
            job_id, status="COMPLETED", progress=100.0, summary=summary, error=None,
        )

    @staticmethod
    def _trial_from_row(row: dict[str, Any]) -> dict[str, Any]:
        """DB 行 → 内存 trial（summarize/compute_* 的输入结构）。"""
        return {
            "fold_index": int(row["fold_index"]), "trial_index": int(row["trial_index"]),
            "params": row.get("params") or {}, "score": row.get("score"),
            "metrics": row.get("metrics") or {},
            "returns_stats": row.get("returns_stats") or {},
            "daily_returns": row.get("daily_returns") or [],
            "is_oos": bool(row.get("is_oos")),
        }

    def _run_batch(self, base: dict[str, Any], base_config: StrategyConfig,
                   params_list: Sequence[dict[str, Any]], window: Sequence[str],
                   context: dict[str, Any]) -> list[dict[str, Any]]:
        """跑一批 trial：默认顺序执行；配置了 trial_runner 且开关打开时走进程池。"""
        if not params_list:
            return []
        workers = process_workers(len(params_list)) if self._trial_runner else 0
        if workers < 2:
            return [
                self._run_trial(base, base_config, params, window, context)
                for params in params_list
            ]
        specs = [
            self._trial_spec(base, base_config, params, window) for params in params_list
        ]
        import multiprocessing  # noqa: PLC0415

        with multiprocessing.get_context("spawn").Pool(processes=workers) as pool:
            results = pool.map(self._trial_runner, specs)
        payloads: list[dict[str, Any]] = []
        for result in results:
            if not isinstance(result, dict):
                payloads.append({"error": "子进程返回非法载荷", "metrics": {},
                                 "returns_stats": {}, "daily_returns": []})
                continue
            if result.get("cancelled"):
                raise _Cancelled()
            payloads.append(result)
        return payloads

    @staticmethod
    def _trial_spec(base: dict[str, Any], base_config: StrategyConfig,
                    params: dict[str, Any], window: Sequence[str]) -> dict[str, Any]:
        """构造可 pickle 的子进程 spec（引擎在子进程内按同口径重建）。"""
        data_dir = str(base.get("data_dir") or "")
        if not data_dir:
            raise RuntimeError("进程池并行需要 base.data_dir（服务端注入）")
        return {
            "data_dir": data_dir,
            "base": {key: value for key, value in base.items() if key != "config"},
            "config": {**base_config.to_dict(), **(params or {})},
            "screener": dict(base.get("screener") or {}),
            "start_date": window[0], "end_date": window[1],
        }


    def _run_trial(self, base: dict[str, Any], base_config: StrategyConfig,
                   params: dict[str, Any], window: Sequence[str],
                   context: dict[str, Any]) -> dict[str, Any]:
        """跑一个 trial（配置快照 = base 配置 + 本 trial 参数），返回落库载荷。"""
        config_dict = {**base_config.to_dict(), **(params or {})}
        try:
            config = StrategyConfig.from_dict(config_dict)
        except ValueError as exc:
            return {"error": f"参数组合非法：{exc}", "metrics": {},
                    "returns_stats": {}, "daily_returns": []}
        trial_base = {**base, "start_date": window[0], "end_date": window[1]}
        try:
            report = self._builder(
                trial_base, config, {"should_cancel": self._cancel_event.is_set}, context,
            )
        except Exception as exc:  # noqa: BLE001 单个 trial 失败不影响整批
            return {"error": f"{type(exc).__name__}: {exc}", "metrics": {},
                    "returns_stats": {}, "daily_returns": []}
        if isinstance(report, dict) and report.get("status") == "CANCELLED":
            raise _Cancelled()
        payload = trial_payload(report if isinstance(report, dict) else {})
        return payload
