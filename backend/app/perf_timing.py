"""回测耗时计时工具（回测耗时日志特性 · 第一步）。

目标：给回测引擎里各阶段（prepare_data / screen_daily / finalize_metrics /
save_checkpoint 等）做**低开销**计时，收尾一次性汇总成可 JSON 化的结构，随报告
回传父进程落库。设计取舍（见 AGENTS.md 项目记忆）：

- **热路径零锁零 IO**：每次计时只做 2 次 :func:`time.perf_counter` + 内存 dict
  自增，不加锁、不写盘、不序列化，把对回测本身耗时的影响压到最低。
- **双口径**：``count`` / ``total`` / ``max`` 无条件累计（不受阈值影响）；
  单次耗时 ≥ 阈值的样本才额外存进慢样本 ring buffer（默认阈值 5s，高频操作如
  ``screen_daily`` 由调用方传更低的 ``threshold`` 覆盖到 1s）。
- **跨线程合并只在收尾做一次**：引擎用线程池并行算分位等阶段时，每个线程拿到
  自己独立的 slot（:class:`threading.local`），slot 首次创建时才在锁内登记进
  受锁列表；:meth:`PerfTimingsCollector.drain` 收尾一次性合并所有线程 slot，
  按累计耗时降序产出可 ``json.dumps`` 的 dict。热路径访问 slot 不经过锁。

用法（回测引擎内）::

    from .perf_timing import PerfTimingsCollector

    self.perf = PerfTimingsCollector()

    with self.perf.record("prepare_data"):
        ...  # 阶段逻辑

    # 高频操作单独调低阈值；块内可补充 detail（仅当该次成为慢样本才会被保存）
    with self.perf.record("screen_daily", threshold=1.0) as h:
        h.detail = {"date": "2026-01-05"}
        ...  # 选股逻辑

    # 收尾：把结果挂到报告上随报告回父进程（引擎从不直接写主进程 sqlite）
    report["data_info"]["perf_timings"] = self.perf.drain()
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

# 慢样本默认阈值（秒）。screen_daily 等高频操作由调用方传更低的 threshold 覆盖。
DEFAULT_SLOW_THRESHOLD_SECONDS = 5.0

# 单个 operation 慢样本 ring buffer 封顶条数：只保留最慢的 N 条。
MAX_SLOW_SAMPLES = 20


class _DetailHolder:
    """``record()`` 块内补充 detail 的轻量容器。

    调用方在 ``with collector.record("op") as h:`` 块内设置 ``h.detail = ...``，
    若该次样本最终进入慢样本，则优先使用块内补充的 detail（覆盖构造时传入的初始值）。
    用 ``__slots__`` 保持轻量，热路径创建它只有一次属性赋值。
    """

    __slots__ = ("detail",)

    def __init__(self, detail: Any = None) -> None:
        self.detail = detail


@dataclass
class _SlowSample:
    """一条慢样本：耗时（秒）+ 可选明细（日期 / 标的等）。"""

    seconds: float
    detail: Any = None


@dataclass
class _OpStats:
    """单个 operation 的聚合统计 + 慢样本 ring buffer。

    ``count`` / ``total`` / ``max`` 无条件累计；``slow_samples`` 为按耗时降序的
    慢样本列表，封顶 :data:`MAX_SLOW_SAMPLES` 条，满了保留最慢的 N 条。
    """

    count: int = 0
    total: float = 0.0
    max: float = 0.0
    slow_samples: List[_SlowSample] = field(default_factory=list)

    def accumulate(self, seconds: float, threshold: float, detail: Any = None) -> None:
        """累计一次样本。热路径仅内存自增，无锁无 IO。"""
        # 无条件聚合：不受阈值影响。
        self.count += 1
        self.total += seconds
        if seconds > self.max:
            self.max = seconds
        # 慢样本：仅当达到阈值才进入 ring buffer（双口径的第二口径）。
        if seconds >= threshold:
            self._add_slow(_SlowSample(seconds, detail))

    def _add_slow(self, sample: _SlowSample) -> None:
        """把慢样本并入 ring buffer，保持「最慢 N 条」降序。

        未封顶直接插入；已封顶时，若新样本慢于当前保留集中最快的（末位），则替换
        掉那条最快的并重排，从而始终保留到目前为止最慢的 N 条。
        """
        buf = self.slow_samples
        if len(buf) < MAX_SLOW_SAMPLES:
            buf.append(sample)
            buf.sort(key=lambda s: s.seconds, reverse=True)
            return
        # 已封顶：buf[-1] 是当前保留集中最快的；新样本更快则直接丢弃。
        if sample.seconds > buf[-1].seconds:
            buf[-1] = sample
            buf.sort(key=lambda s: s.seconds, reverse=True)


class PerfTimingsCollector:
    """回测耗时收集器：每线程独立 slot，收尾一次性跨线程合并。

    一个回测实例化一个 collector（引擎持有 ``self.perf``）。线程并行时每个线程
    通过 :class:`threading.local` 拿到独立 slot；slot 首次创建时才在
    :data:`_lock` 内登记进 :data:`_slots`，之后热路径访问 slot 只走
    ``getattr``，不加锁。
    """

    def __init__(self) -> None:
        self._local = threading.local()
        self._slots: List[Dict[str, _OpStats]] = []
        self._lock = threading.Lock()

    # ------------------------------------------------------------- 热路径 --

    def _local_slot(self) -> Dict[str, _OpStats]:
        """取当前线程的 slot；首次访问创建并在锁内登记，之后只读。"""
        slot = getattr(self._local, "slot", None)
        if slot is None:
            slot = {}
            self._local.slot = slot
            with self._lock:
                self._slots.append(slot)
        return slot

    @contextmanager
    def record(
        self,
        operation: str,
        threshold: Optional[float] = None,
        detail: Any = None,
    ) -> Iterator[_DetailHolder]:
        """计时一个 operation 的一次执行。

        ``threshold`` 为该次样本进入慢样本的阈值（秒），``None`` 用
        :data:`DEFAULT_SLOW_THRESHOLD_SECONDS`；``detail`` 为初始明细，可在块内
        通过 yield 出的 holder 补充（``h.detail = ...``）。热路径只有 2 次
        ``perf_counter`` + 内存自增。即使块内抛异常也会在 ``finally`` 里记录。
        """
        holder = _DetailHolder(detail)
        thr = DEFAULT_SLOW_THRESHOLD_SECONDS if threshold is None else float(threshold)
        start = time.perf_counter()
        try:
            yield holder
        finally:
            elapsed = time.perf_counter() - start
            slot = self._local_slot()
            stats = slot.get(operation)
            if stats is None:
                stats = slot[operation] = _OpStats()
            stats.accumulate(elapsed, thr, holder.detail)

    # ------------------------------------------------------------- 收尾 --

    def drain(self) -> Dict[str, Dict[str, Any]]:
        """跨线程合并所有登记的 slot，按累计耗时降序返回可 JSON 化 dict。

        结构::

            {
                op: {
                    "count": int,
                    "total_seconds": float,
                    "max_seconds": float,
                    "mean_seconds": float,
                    "slow_samples": [{"seconds": float, "detail": any}, ...],
                },
                ...
            }

        只应在收尾调用一次。合并时把各线程的慢样本并入后取整体最慢的
        :data:`MAX_SLOW_SAMPLES` 条。
        """
        with self._lock:
            slots = list(self._slots)

        merged: Dict[str, Dict[str, Any]] = {}
        for slot in slots:
            for op, stats in slot.items():
                agg = merged.get(op)
                if agg is None:
                    agg = merged[op] = {"count": 0, "total": 0.0, "max": 0.0, "slow": []}
                agg["count"] += stats.count
                agg["total"] += stats.total
                if stats.max > agg["max"]:
                    agg["max"] = stats.max
                agg["slow"].extend(stats.slow_samples)

        result: Dict[str, Dict[str, Any]] = {}
        for op, agg in merged.items():
            slow_sorted = sorted(
                agg["slow"], key=lambda s: s.seconds, reverse=True
            )[:MAX_SLOW_SAMPLES]
            count = agg["count"]
            total = agg["total"]
            result[op] = {
                "count": count,
                "total_seconds": total,
                "max_seconds": agg["max"],
                "mean_seconds": (total / count) if count else 0.0,
                "slow_samples": [
                    {"seconds": s.seconds, "detail": s.detail} for s in slow_sorted
                ],
            }

        # 按累计耗时降序，方便展示端直接做横向条形图。
        return dict(
            sorted(result.items(), key=lambda kv: kv[1]["total_seconds"], reverse=True)
        )