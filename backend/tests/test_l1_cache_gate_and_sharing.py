"""L1 向量化缓存的内存自适应门控与作业级共享单测。

覆盖：
- 门控语义：``LAYERLAB_L1_CACHE`` 的 auto/1/0 与非法值处理、自动门槛（探测值用
  monkeypatch 假造，不依赖本机真实内存）；
- 内存不足 → 完全不构建缓存、走旧逐 Bar 路径、报告 warnings 有明确提示；
- 强制关闭 → 完全不构建缓存；
- 共享槽单元语义：同键只构建一次，并发/重复调用复用同一对象；
- 多账户线程模式：两个引擎共享一个 ``L1MetricsCacheSlot`` → 只构建 1 次，
  且两账户报告与各自独立引擎（不共享）逐字段一致。
"""

from __future__ import annotations

import copy

import pytest

import app.backtest as backtest_mod
import app.l1_metrics as l1_mod
from app.backtest import FunnelRotationBacktest, L1MetricsCacheSlot
from app.domain import StrategyConfig
from app.screener import ScreenerConfig
from app.universe import BOARD_GEM

from test_backtest_funnel import _DummyMarket, _build_store

ACCOUNTS = [
    {"name": "账户A", "initial_cash": 4_000_000.0, "pick_index": 1},
    {"name": "账户B", "initial_cash": 5_000_000.0, "pick_index": 2},
]
LOW_MEMORY_MB = 100.0
SKIP_WARNING_MARK = "已跳过 L1 向量化缓存，回落到逐 Bar 选股（较慢）"


def _screener_config() -> ScreenerConfig:
    """与 test_backtest_multi_account 同款宽松 L1 配置（保证假数据能选出票）。"""
    return ScreenerConfig(
        boards=[BOARD_GEM], enable_fundamental_veto=False,
        chg20_min=None, chg_window_days=20, l1_stabilize_days=0,
        l0_ret20_open=None, min_amount=5e8,
    )


def _engine(store, account: dict, *, slot: L1MetricsCacheSlot | None = None,
            concurrent_caches: int = 1) -> FunnelRotationBacktest:
    return FunnelRotationBacktest(
        store=store, market=_DummyMarket(), screener_config=_screener_config(),
        initial_cash=account["initial_cash"], config=StrategyConfig(),
        start_date="2025-08-20", end_date="2025-12-31",
        name=account["name"], pick_index=account["pick_index"],
        l1_metrics_slot=slot,
        l1_cache_concurrent_caches=concurrent_caches,
    )


def _run_engine(engine: FunnelRotationBacktest) -> dict:
    engine.hooks = {"on_progress": lambda *args: None, "should_cancel": lambda: False}
    return engine.run()


def _normalize_report(report: dict) -> dict:
    """去掉与本次计算无关的易变字段，用于「逐字段一致」断言。"""
    report = copy.deepcopy(report)
    report.pop("id", None)
    report.pop("created_at", None)
    (report.get("data_info") or {}).pop("perf_timings", None)
    return report


@pytest.fixture(autouse=True)
def _force_l1_cache_on(monkeypatch):
    """默认强制启用：让单测不依赖运行机器的真实可用内存（32G/2G 跑出同样结果）。

    门控本身的 auto 分支由 test_gate_* 用例用 monkeypatch 假探测值单独覆盖。
    """
    monkeypatch.setenv(l1_mod.L1_CACHE_ENV, "1")
    return monkeypatch


# ---------------------------------------------------------------------------
# 门控语义
# ---------------------------------------------------------------------------


def test_gate_env_explicit_values(monkeypatch):
    """1/true/on 强制启用；0/false/off 强制关闭；均不看内存探测。"""
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: 1.0)
    for value in ("1", "true", "on", "TRUE", " On "):
        monkeypatch.setenv(l1_mod.L1_CACHE_ENV, value)
        assert l1_mod.resolve_l1_cache_enabled() == (True, None), value
    for value in ("0", "false", "off", "OFF", " off "):
        monkeypatch.setenv(l1_mod.L1_CACHE_ENV, value)
        assert l1_mod.resolve_l1_cache_enabled() == (False, None), value


def test_gate_auto_by_available_memory(monkeypatch):
    """未设置 = auto：可用内存 ≥ 门槛才启用，不足则跳过并给出跳过提示。"""
    monkeypatch.delenv(l1_mod.L1_CACHE_ENV, raising=False)
    threshold = l1_mod.L1_CACHE_AUTO_MIN_AVAILABLE_MB

    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: float(threshold))
    enabled, note = l1_mod.resolve_l1_cache_enabled()
    assert enabled is True and note is None

    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: float(threshold) - 1)
    enabled, note = l1_mod.resolve_l1_cache_enabled()
    assert enabled is False
    assert note and "可用内存不足" in note and SKIP_WARNING_MARK in note

    # 进程级并行：同时驻留 N 份 → 门槛按 N 倍放大（单份够、N 份不够要跳过）。
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb",
                        lambda: float(threshold) * 1.5)
    assert l1_mod.resolve_l1_cache_enabled(concurrent_caches=1)[0] is True
    enabled, note = l1_mod.resolve_l1_cache_enabled(concurrent_caches=2)
    assert enabled is False and note and "进程级并行" in note


def test_gate_auto_probe_failure_enables_with_warning(monkeypatch):
    """探测失败（如 Windows 未装 psutil）→ 按启用处理，但必须给 warning。"""
    monkeypatch.delenv(l1_mod.L1_CACHE_ENV, raising=False)
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: None)
    enabled, note = l1_mod.resolve_l1_cache_enabled()
    assert enabled is True
    assert note and "探测不可用" in note


def test_gate_unknown_value_falls_back_to_auto(monkeypatch):
    """无法识别的值按 auto 处理，但要提示，避免用户以为开关已生效。"""
    monkeypatch.setenv(l1_mod.L1_CACHE_ENV, "maybe")
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: 10_000.0)
    enabled, note = l1_mod.resolve_l1_cache_enabled()
    assert enabled is True
    assert note and "无法识别" in note


# ---------------------------------------------------------------------------
# 门控落地：内存不足不构建、强制关闭不构建
# ---------------------------------------------------------------------------


@pytest.fixture
def build_counter(monkeypatch):
    """统计 build_l1_metrics_cache 真正被调用的次数（包住真实实现）。"""
    calls: list[int] = []
    real_build = backtest_mod.build_l1_metrics_cache

    def counted(*args, **kwargs):
        calls.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(backtest_mod, "build_l1_metrics_cache", counted)
    return calls


def test_low_memory_skips_build_and_warns(tmp_path, monkeypatch, build_counter):
    """auto + 可用内存不足 → 不调用构建、不驻留缓存、走旧路径，并在 warnings 提示。"""
    monkeypatch.delenv(l1_mod.L1_CACHE_ENV, raising=False)
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: LOW_MEMORY_MB)
    store = _build_store(tmp_path / "u.db")

    engine = _engine(store, ACCOUNTS[0])

    assert build_counter == [], "内存不足时禁止构建 L1 向量化缓存"
    assert engine._l1_metrics is None, "门控跳过时 _l1_metrics 必须为 None（旧路径）"
    assert any(SKIP_WARNING_MARK in item for item in engine.warnings), engine.warnings

    report = _run_engine(engine)
    assert report["status"] == "COMPLETED"
    assert report["rounds"], "旧逐 Bar 路径仍应正常选出票并成交"


def test_forced_off_skips_build(tmp_path, monkeypatch, build_counter):
    """LAYERLAB_L1_CACHE=0 → 完全不构建缓存，旧路径照常跑通。"""
    monkeypatch.setenv(l1_mod.L1_CACHE_ENV, "0")
    store = _build_store(tmp_path / "u.db")
    engine = _engine(store, ACCOUNTS[0])

    assert build_counter == [], "强制关闭时禁止构建 L1 向量化缓存"
    assert engine._l1_metrics is None
    assert not any(SKIP_WARNING_MARK in item for item in engine.warnings), (
        "强制关闭不是内存门控跳过，不应出现跳过提示"
    )
    report = _run_engine(engine)
    assert report["status"] == "COMPLETED"


def test_forced_on_builds_even_when_memory_low(tmp_path, monkeypatch):
    """LAYERLAB_L1_CACHE=1 → 强制启用，即使探测到内存偏低也要尝试构建。"""
    monkeypatch.setenv(l1_mod.L1_CACHE_ENV, "1")
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: LOW_MEMORY_MB)
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return None   # UniverseStore 单测桩：无 parquet 管线 → 工厂返回 None

    monkeypatch.setattr(backtest_mod, "build_l1_metrics_cache", counted)
    store = _build_store(tmp_path / "u.db")
    engine = _engine(store, ACCOUNTS[0])
    assert len(calls) == 1
    assert engine._l1_metrics is None        # 数据源不支持，容忍 None 回落旧路径


# ---------------------------------------------------------------------------
# 共享槽：同键只构建一次
# ---------------------------------------------------------------------------


def test_slot_get_or_build_caches_single_instance():
    """同键只构建一次；键变化才重建；build_count 反映真实构建次数。"""
    slot = L1MetricsCacheSlot()
    calls: list[str] = []

    def builder(tag: str):
        calls.append(tag)
        return object()

    first = slot.get_or_build(("k",), lambda: builder("a"))
    second = slot.get_or_build(("k",), lambda: builder("a"))
    assert first is second
    assert calls == ["a"]
    assert slot.build_count == 1

    third = slot.get_or_build(("k2",), lambda: builder("b"))
    assert third is not first
    assert calls == ["a", "b"]
    assert slot.build_count == 2


def test_slot_reuse_wins_over_low_memory_gate(tmp_path, monkeypatch):
    """同作业已有缓存可复用时，后续引擎不再跑门控（不因「缓存吃掉内存」误判而回落）。"""
    sentinel = object()
    monkeypatch.setattr(backtest_mod, "build_l1_metrics_cache", lambda *a, **k: sentinel)
    store = _build_store(tmp_path / "u.db")
    slot = L1MetricsCacheSlot()

    # 第一个引擎：强制启用，构建一次（假缓存对象，不真正跑选股）。
    monkeypatch.setenv(l1_mod.L1_CACHE_ENV, "1")
    first = _engine(store, ACCOUNTS[0], slot=slot)
    assert first._l1_metrics is sentinel

    # 第二个引擎：内存门控此刻「判定不足」，但槽里已有缓存 → 必须复用，不回落旧路径。
    monkeypatch.delenv(l1_mod.L1_CACHE_ENV, raising=False)
    monkeypatch.setattr(l1_mod, "_probe_available_memory_mb", lambda: LOW_MEMORY_MB)
    second = _engine(store, ACCOUNTS[1], slot=slot)
    assert second._l1_metrics is sentinel, "应复用已构建缓存，不因当前内存偏低而回落"
    assert slot.build_count == 1


# ---------------------------------------------------------------------------
# 多账户线程模式：N 个引擎只建 1 次，报告与独立旧路径一致
# ---------------------------------------------------------------------------


def test_multi_account_thread_mode_builds_cache_once_and_reports_match(
    tmp_path, build_counter,
):
    """两个账户共用一个 L1 缓存槽 → 只构建 1 次；报告与各自独立引擎逐字段一致。

    UniverseStore 单测桩不支持 parquet 管线，构建工厂返回 None → 两条路径都走旧逐
    Bar 路径；这里验证的正是「共享去重逻辑」与「共享不改变报告口径」（真实 quan 数据
    的向量化新旧路径逐字段一致由 test_l1_vectorized_parity 与真实数据脚本覆盖）。
    """
    store = _build_store(tmp_path / "u.db")
    slot = L1MetricsCacheSlot()
    shared_engines = [_engine(store, account, slot=slot) for account in ACCOUNTS]

    # 构造期（_prepare_data_impl）即完成共享：两个引擎只调用了一次构建工厂。
    assert len(build_counter) == 1, f"期望只构建 1 次，实际 {len(build_counter)} 次"
    assert slot.build_count == 1
    assert shared_engines[0]._l1_metrics is shared_engines[1]._l1_metrics

    shared_reports = [_run_engine(engine) for engine in shared_engines]

    # 对照：两个各自独立构建（无共享槽）的引擎 = 优化前单账户口径。
    isolated_engines = [_engine(store, account) for account in ACCOUNTS]
    isolated_reports = [_run_engine(engine) for engine in isolated_engines]
    assert len(build_counter) == 3, "共享 1 次 + 两个独立引擎各 1 次"

    for shared, isolated in zip(shared_reports, isolated_reports):
        assert _normalize_report(shared) == _normalize_report(isolated)
        assert shared["rounds"], "两账户都应正常成交"
