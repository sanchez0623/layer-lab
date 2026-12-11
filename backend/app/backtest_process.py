"""多账户回测进程级并行：每个账户一个独立子进程，突破 CPython GIL 对 CPU 密集模拟的串行化。

默认关闭（``LAYERLAB_BACKTEST_PROCESS_POOL`` 未设置 / 0 / off → 走线程路径，服务器行为不变）。
显式开启后：``auto`` → 按本机核数；``N>=2`` → 最多 N 个子进程；``1``/``on`` 同 auto。

引擎不可 pickle（持 sqlite/parquet 连接与闭包钩子），但构建引擎所需的**参数**
（resolved config / screener / 账户规格）与**产物**（报告 dict）均可跨进程传递：
子进程内重建 store/market/quan（与 create_app 注入口径一致），再建引擎、跑一个账户，
进度与结果经 Pipe 回传；父进程据此更新作业进度/检查点并汇总报告。

⚠️ 内存：进程级并行下每个子进程有**独立地址空间**，线程模式里共享的
``L1MetricsCache``（``backtest.L1MetricsCacheSlot``）**无法跨进程共享** —— 每个子进程
仍各建一份 polars 指标表（单份常驻 +246MB / 峰值 +285MB），总内存约 N×。这是进程模型的
固有限制，不是实现缺陷：小内存机器（2G ECS / 可用 766MB）请保持默认线程模式，或在开启
进程池的同时设 ``LAYERLAB_L1_CACHE=0``。父进程会把子进程并发数写进 spec，子进程据此
按 N 倍门槛做内存自适应门控（见 ``l1_metrics.resolve_l1_cache_enabled``），内存只够
一份时自动回落旧逐 Bar 路径，避免 N 份同时驻留触发 OOM。
"""
from __future__ import annotations

import os
import traceback
from pathlib import Path
from typing import Any

from .backtest import FunnelRotationBacktest, ScreenCache
from .market import MarketDataService
from .quan_data import QuanStore, quan_data_dir
from .universe import UniverseStore


def process_workers(account_count: int) -> int:
    """进程级并行开关：返回要用的子进程数；0 = 走线程路径（默认，服务器安全）。

    - 未设置 / ``0`` / ``off`` / ``false`` / ``no`` / ``none`` → 0（线程）。
    - ``auto`` / ``on`` / ``true`` / ``yes`` / ``1`` → ``os.cpu_count()``。
    - 正整数 N → min(N, 账户数)。
    - 单账户或不足 2 个可用进程 → 0（无并行收益，退回线程）。
    """
    raw = os.environ.get("LAYERLAB_BACKTEST_PROCESS_POOL", "").strip().lower()
    if raw in ("", "0", "off", "false", "no", "none"):
        return 0
    if raw in ("auto", "on", "true", "yes", "1"):
        n = os.cpu_count() or 1
    else:
        try:
            n = int(raw)
        except ValueError:
            n = os.cpu_count() or 1
    if account_count <= 1:
        return 0
    workers = min(max(1, int(n)), account_count)
    return workers if workers >= 2 else 0


def build_backtest_services(data_dir: str | Path) -> tuple[Any, Any, Any]:
    """重建回测用 (store, market, quan)，与 create_app 注入口径完全一致。

    子进程无法 pickle 父进程的引擎/服务，故在子进程内按同一规则重建：
    quan 源可用（``quan_data_dir`` 非 None 且可实例化）→ 用 QuanStore；
    否则回落 ``WB_UNIVERSE_DB`` 或 ``data_dir/universe.db`` 的 UniverseStore。
    """
    data_dir = Path(data_dir)
    quan_dir = quan_data_dir()
    quan = None
    if quan_dir is not None:
        try:
            quan = QuanStore(quan_dir, cache_db=data_dir / "quan_cache.db")
        except (ImportError, ValueError):
            quan = None
    market = MarketDataService(data_dir / "cache", quan=quan)
    if quan is not None:
        store = quan
    else:
        override = os.environ.get("WB_UNIVERSE_DB")
        store = UniverseStore(Path(override) if override else data_dir / "universe.db")
    return store, market, quan


def build_funnel_engine(store: Any, market: Any, screener_config: Any, config: Any,
                        account: dict[str, Any], quan: Any,
                        screen_cache: "ScreenCache | None" = None,
                        l1_metrics_slot: Any = None,
                        l1_cache_concurrent_caches: int = 1,
                        symbols: list[str] | None = None,
                        index_gate: str = "auto",
                        first_day_entry: bool = True,
                        random_pick: bool = False,
                        seed: int | None = None,
                        universe: list[str] | None = None) -> FunnelRotationBacktest:
    """按账户规格建单个漏斗引擎。工厂（主进程）与子进程共用，防止口径漂移。

    ``account`` 需含 initial_cash / name / pick_index / start_date / end_date；
    手工选股模式下还需 symbols（标准代码列表，主进程已规范化校验）。
    ``l1_metrics_slot``：作业级 L1 指标表共享槽（线程模式由 main 的 builder 传入，
    N 个引擎共享一份）；子进程里没有跨进程共享，传 None 即各自构建。
    ``l1_cache_concurrent_caches``：同一机器上会同时驻留的缓存份数（进程级并行时
    = 子进程数），仅用于自动内存门控按 N 倍门槛判断。

    ``symbols`` / ``index_gate`` / ``first_day_entry``：手工选股回测契约参数；
    ``random_pick`` / ``seed`` / ``universe``：随机选股回测契约参数（task-9）。
    未显式传时回落到 account 规格里的同名字段（兼容 main.py 两种注入形态）。
    """
    if symbols is None:
        symbols = account.get("symbols") or None
    if index_gate == "auto":
        index_gate = str(account.get("index_gate") or "auto")
    if account.get("first_day_entry") is not None:
        first_day_entry = bool(account.get("first_day_entry"))
    if not random_pick:
        random_pick = bool(account.get("random_pick") or False)
    if seed is None:
        seed = account.get("seed")
    if universe is None:
        universe = account.get("universe") or None
    return FunnelRotationBacktest(
        store=store, market=market, screener_config=screener_config,
        initial_cash=float(account["initial_cash"]), config=config,
        start_date=account.get("start_date"), end_date=account.get("end_date"),
        name=account.get("name") or "回测", quan=quan,
        pick_index=int(account.get("pick_index") or 1),
        screen_cache=screen_cache,
        l1_metrics_slot=l1_metrics_slot,
        l1_cache_concurrent_caches=l1_cache_concurrent_caches,
        symbols=symbols,
        index_gate=index_gate,
        first_day_entry=first_day_entry,
        random_pick=random_pick,
        seed=seed,
        universe=universe,
    )


def run_engine_child(spec: dict[str, Any], conn: Any, cancel_event: Any) -> None:
    """子进程入口：重建服务与引擎，跑一个账户，进度/结果经 ``conn`` 回传。

    ``spec`` 键：
    - ``data_dir``: 服务重建根目录；
    - ``config`` / ``screener``: 已解析的配置对象（可 pickle）；
    - ``account``: 账户规格（initial_cash/name/pick_index/start_date/end_date）；
    - ``resume_slot``: 断点槽（account_state/strategy_state/engine_state）或 None；
    - ``symbols`` / ``index_gate`` / ``first_day_entry``: 手工选股回测参数（可选；
      缺省回落到 ``account`` 规格里的同名字段 / 漏斗模式默认）；
    - ``l1_cache_concurrency``: 本次进程级并行同时驻留的缓存份数（= 子进程数），
      供内存门控按 N 倍门槛判断（跨进程无法共享缓存，见模块 docstring 的内存说明）。

    消息协议：``("progress", done, total, cursor_date, engine_state, account_state,
    strategy_state)`` 与 ``("done", report)`` 与 ``("error", traceback)``。
    """
    try:
        store, market, quan = build_backtest_services(spec["data_dir"])
        # 进程级并行下 L1MetricsCache 无法跨进程共享：每个子进程各建一份，父进程把
        # 并发份数带进来，让自动内存门控按 N 倍门槛判断，内存不足时自动回落旧路径。
        engine = build_funnel_engine(
            store, market, spec["screener"], spec["config"], spec["account"], quan,
            screen_cache=ScreenCache(),
            l1_cache_concurrent_caches=int(spec.get("l1_cache_concurrency") or 1),
            # 手工选股参数：契约要求从 spec 同名 3 键透传；父进程若把它们放在 account
            # 规格里（build_funnel_engine 内部回退），这里传 None 也兼容。
            symbols=spec.get("symbols"),
            index_gate=spec.get("index_gate") or "auto",
            first_day_entry=bool(spec.get("first_day_entry", True)),
            # 随机选股参数（task-9）：与 main.py 进程路径逐字一致透传，缺省回落 account。
            random_pick=bool(spec.get("random_pick", False)),
            seed=spec.get("seed"),
            universe=spec.get("universe"),
        )

        def progress(done: int, total: int, cursor_date: str,
                     engine_state: dict[str, Any]) -> None:
            try:
                conn.send(("progress", done, total, cursor_date, engine_state,
                           engine.account.snapshot_state(), engine.strategy.state_dict()))
            except Exception:
                # 父进程已退出/管道断：静默，引擎继续跑到自然结束或取消。
                pass

        engine.hooks = {"on_progress": progress, "should_cancel": cancel_event.is_set}
        slot = spec.get("resume_slot") or {}
        if slot.get("account_state"):
            engine.account.restore_state(slot["account_state"])
        if slot.get("strategy_state"):
            engine.strategy.load_state(slot["strategy_state"])
        report = engine.run(resume_state=slot.get("engine_state") or None)
        conn.send(("done", report))
    except Exception:
        try:
            conn.send(("error", traceback.format_exc()))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
