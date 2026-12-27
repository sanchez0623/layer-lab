"""L1 向量化快路径 vs 逐 Bar 旧路径 一致性（parity）回归测试。

红线（见 ``backend/app/l1_metrics.py`` 模块注释）：同一份数据、同一 ``as_of``、
同一 ``ScreenerConfig`` 下，两条路径的 L1→L4 漏斗结果必须**逐字段一致**——

- 旧路径：``run_screener(..., metrics_frame=None)``（每个选股日按 as_of 加载最近
  260 根 Bar，在 Python 里逐 Bar 算指标）；
- 新路径：``run_screener(..., metrics_frame=<L1MetricsCache>)``（回测开始时一次性
  用 polars 算好滚动指标表，逐日切一日做阈值比较）。

本文件用三层数据源覆盖不同运行环境的对比逻辑：

1. **合成 quan parquet**（``tmp_path``，不依赖本机 D 盘真实数据）：最贴近真实链路，
   覆盖复权（中途 2:1 拆股）、因子坏票（adj_factor 回退 → 旧路径降级原始价）、
   L1 安全预筛、多分块（``_CHUNK_SIZE=10``，12 只代码 → 2 块拼接）等。
   需本地有 polars，CI 与本地都能跑。
2. **UniverseStore 桩 + 手工指标表**：完全不碰 parquet 管线，专门覆盖
   ``_l1_vectorized`` 的阈值比较与 ``run_screener`` 接线逻辑（快路径实际消费哪些
   列/条件），保证即使 parquet 管线不可用，对比逻辑本身也有测试。
3. **真实 quan 数据**（默认路径 ``D:\\...\\quan_quant\\data`` 存在时）：挑 40~80 只
   流动性正常、窗口内日线齐全的标的 × 3 个选股日做逐字段对拍。CI（Ubuntu，没有
   D 盘路径）自动 skip，不会红。

浮点口径：优先按 ``pytest.approx(rel=1e-12, abs=1e-12)`` 比较。已知的理论尾差来源
（均来自两份实现的乘除/round 顺序，不是口径 bug）：

- ``chg20d`` / ``day_change``：旧路径「先按 as_of 因子缩放再相除」vs 快路径
  「先乘逐 bar 因子求后复权序列、再除以本行因子」，浮点乘除顺序差 ~1e-16 相对量级；
- ``ma20``：旧路径「逐根先 round 再求 20 根均值」vs 快路径「先求均值再缩放 round」，
  差 ≤5e-5 绝对量级（``Candidate`` 不直接暴露 ma20，本文件不单独比较该字段；它只
  影响 ``l1_above_ma20`` 阈值边界判定）。

已知边界（``l1_metrics.py`` 文档）：as_of 当日停牌的个股旧路径会拿最近一根 bar
继续参与，快路径按日期精确匹配会漏——本文件的合成/真实样本都只选「窗口内日线齐全、
as_of 当日有日线」的标的，刻意避开该边界，避免把边界差异误判成口径 bug。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

# L1 向量化链路整体依赖 polars；未安装时（或其 parquet 写读不可用）整文件 skip，
# 与 test_screener_panel_cache.py 的处理方式一致。
pl = pytest.importorskip("polars")

import app.screener as screener_module
from app import quan_data
from app.domain import Bar
from app.l1_metrics import METRIC_COLUMNS, build_l1_metrics_cache
from app.quan_data import QuanStore
from app.screener import ScreenerConfig, run_screener
from app.universe import (
    BOARD_GEM,
    BOARD_INDEX,
    BOARD_STAR,
    UniverseRow,
    UniverseStore,
)

# ---------------------------------------------------------------------------
# 通用断言工具
# ---------------------------------------------------------------------------

# 任务要求的逐字段对比清单：code / close / chg20d / week52_high / drawdown_52w /
# day_change / avg_amount_20d / sessions / turnover / amount。
# prev_close 也一并比较（同源公式，没有理论尾差），多一层保险。
_FLOAT_FIELDS = (
    "close",
    "chg20d",
    "week52_high",
    "drawdown_52w",
    "day_change",
    "avg_amount_20d",
    "amount",
    "prev_close",
)
_INT_FIELDS = ("sessions",)
_IDENTITY_FIELDS = ("code", "name", "board", "as_of")


def _assert_candidate_equal(left, right, *, where: str) -> None:
    """逐字段比较两只 Candidate；浮点用 1e-12 相对/绝对误差。"""
    for name in _IDENTITY_FIELDS:
        assert getattr(left, name) == getattr(right, name), (
            f"{where}: {left.code}.{name} 不一致: "
            f"{getattr(left, name)!r} != {getattr(right, name)!r}"
        )
    # score 本身就是 chg20d，单独用容差比较（下方 _FLOAT_FIELDS 已含 chg20d）。
    assert float(left.score) == pytest.approx(
        float(right.score), rel=1e-12, abs=1e-12
    ), f"{where}: {left.code}.score 不一致: {left.score!r} != {right.score!r}"
    for name in _FLOAT_FIELDS:
        left_value = getattr(left, name)
        right_value = getattr(right, name)
        assert float(left_value) == pytest.approx(
            float(right_value), rel=1e-12, abs=1e-12
        ), (
            f"{where}: {left.code}.{name} 不一致: "
            f"{left_value!r} != {right_value!r}"
        )
    for name in _INT_FIELDS:
        assert getattr(left, name) == getattr(right, name), (
            f"{where}: {left.code}.{name} 不一致: "
            f"{getattr(left, name)!r} != {getattr(right, name)!r}"
        )
    # turnover：quan 数据源恒为 None；两边必须同为 None（或同为同一数值）。
    assert left.turnover == right.turnover, (
        f"{where}: {left.code}.turnover 不一致: "
        f"{left.turnover!r} != {right.turnover!r}"
    )


def _assert_parity(old, new, *, where: str) -> None:
    """整份 ScreeningResult 的漏斗/候选逐字段一致性（旧路径 vs 快路径）。"""
    assert old.as_of == new.as_of, f"{where}: as_of 不一致 {old.as_of} != {new.as_of}"
    # funnel 全量比较：after_l1/after_l2/after_l3/eligible 及 universe/after_l0/
    # deep_checked 一并比较（任何阶段计数不同都说明两条路径已经分叉）。
    assert old.funnel == new.funnel, f"{where}: funnel 不一致 {old.funnel} != {new.funnel}"
    assert old.gate == new.gate, f"{where}: L0 gate 不一致"
    # 候选顺序也应对齐（旧路径按 target_rows 顺序构造 Candidate，L4 池按
    # (chg20d, code) 排序；同一份输入两条路径应得到相同顺序）。
    assert [candidate.code for candidate in old.pool] == [
        candidate.code for candidate in new.pool
    ], f"{where}: pool 代码顺序/集合不一致"
    assert [candidate.code for candidate in old.eligible] == [
        candidate.code for candidate in new.eligible
    ], f"{where}: eligible 代码顺序/集合不一致"
    for left, right in zip(old.pool, new.pool):
        _assert_candidate_equal(left, right, where=f"{where}/pool")
    for left, right in zip(old.eligible, new.eligible):
        _assert_candidate_equal(left, right, where=f"{where}/eligible")


# 关闭 L4 财务深筛的联网依赖：两条路径都拿到「财务数据不可用」的同一结果，
# 不影响 L1~L3 的对比，也避免单测打 baostock / 写缓存。
@pytest.fixture
def no_fundamental_network(monkeypatch):
    def fake_check(self, code):  # noqa: ANN001 - 替换 FundamentalService.check
        return dict(screener_module.FUNDAMENTAL_UNAVAILABLE)

    monkeypatch.setattr(screener_module.FundamentalService, "check", fake_check)
    yield


@pytest.fixture(autouse=True)
def _force_l1_cache_enabled(monkeypatch):
    """显式强制启用 L1 向量化缓存。

    上游后续可能给 ``build_l1_metrics_cache`` / 回测接线加内存自适应门控
    （``LAYERLAB_L1_CACHE``：默认按可用内存自动决定启用与否）。本测试验证的是
    「缓存已构建时的两条路径一致性」，必须保证缓存一定被构建，不能被 CI 机器的
    内存探测结果左右（否则会出现「缓存被门控跳过 → 快路径没被测到」的假绿/假红）。
    """
    monkeypatch.setenv("LAYERLAB_L1_CACHE", "1")
    yield


def _run_pair(store, cfg, as_of, cache):
    """同一输入分别跑旧路径与新路径，返回 (old, new)。"""
    old = run_screener(store, None, cfg, as_of=as_of, metrics_frame=None)
    new = run_screener(store, None, cfg, as_of=as_of, metrics_frame=cache)
    return old, new


# ---------------------------------------------------------------------------
# 合成 quan parquet 数据源
# ---------------------------------------------------------------------------

_N_DAYS = 420
# 选股日：早期（窗口内 bar 数 <250，覆盖 week52 的「稀疏窗口」分支）、中期、末期。
_AS_OF_INDICES = (180, 330, 419)
_SYNTHETIC_END = date(2026, 11, 11)

_DAILY_SCHEMA = {
    "code": pl.String, "date": pl.String, "open": pl.Float64, "high": pl.Float64,
    "low": pl.Float64, "close": pl.Float64, "volume": pl.Int64, "amount": pl.Float64,
}
_ADJ_SCHEMA = {"code": pl.String, "date": pl.String, "adj_factor": pl.Float64}
_BASIC_SCHEMA = {
    "code": pl.String, "name": pl.String, "st": pl.Boolean,
    "list_date": pl.String, "delisted": pl.Boolean,
}
_INDEX_SCHEMA = {
    "index_key": pl.String, "date": pl.String, "open": pl.Float64, "high": pl.Float64,
    "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64,
}


def business_days(end_day: date, count: int) -> list[str]:
    """截至 end_day 的 count 个工作日（升序，YYYY-MM-DD）。"""
    days: list[str] = []
    cursor = end_day
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _write_parquet(path: Path, rows: list[dict], schema: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema=schema).write_parquet(path)


def _v_rebound_shape(
    n: int, *, peak: float, base: float, dip: float, rebound: tuple[float, ...],
) -> list[float]:
    """构造「长期平台 → 阴跌到 base → 急跌到 dip → 末几日反弹」的形态。

    末 21 根（``closes[-21]``）正好是 base，使 ``chg20d = 末根/base - 1`` 落在
    L1 超跌带内；末 4 根反弹把 close 抬到 20 日均线之上（``l1_above_ma20``）且
    高于前 3 日最低价（``l1_stabilize_days``），用于覆盖 B1 收紧配置。
    """
    closes = [float(peak)] * n
    decline_start = n - 50
    decline_end = n - 21
    span = decline_end - decline_start
    for index in range(decline_start, decline_end):
        closes[index] = round(
            peak + (base - peak) * (index - decline_start) / span, 6
        )
    closes[decline_end] = float(base)
    dip_start = decline_end + 1
    dip_end = n - len(rebound)
    for index in range(dip_start, dip_end):
        closes[index] = float(dip)
    for offset, value in enumerate(rebound):
        closes[n - len(rebound) + offset] = float(value)
    return closes


def _closes_for(profile: str, n: int) -> list[float]:
    """按场景返回「复权后应呈现」的目标收盘序列。"""
    if profile == "crash":
        # 单边阴跌 1%/日：chg20d ≈ -18.2%，52 周回撤极大 → 默认配置 L1 命中。
        return [round(100.0 * 0.99**index, 6) for index in range(n)]
    if profile == "too_deep":
        # 1.5%/日阴跌：chg20d ≈ -26.1%，只有默认配置（chg20_min=None）能命中，
        # 收紧配置 chg20_min=-0.25 会把它挡在超跌带外。
        return [round(100.0 * 0.985**index, 6) for index in range(n)]
    if profile == "shallow_drawdown":
        # 前段横盘（52 周高≈101）→ 末 20 日跌到 80：chg20d=-20% 但回撤仅 20.8%，
        # 被 week52_drawdown=0.30 挡住（覆盖 L1 回撤条件）。
        return [100.0] * (n - 20) + [
            round(100.0 * 0.99 ** (offset + 1), 6) for offset in range(20)
        ]
    if profile == "v_stabilized":
        return _v_rebound_shape(
            n, peak=150.0, base=125.0, dip=87.5,
            rebound=(93.75, 97.5, 100.0, 100.0),
        )
    if profile == "v_stabilized2":
        return _v_rebound_shape(
            n, peak=300.0, base=250.0, dip=175.0,
            rebound=(187.5, 195.0, 200.0, 200.0),
        )
    if profile == "high_day_change":
        # L1 命中但末根日涨幅 5.77%（> day_change_max=5%）→ L2 一票否决。
        closes = [160.0] * n
        decline_start = n - 50
        decline_end = n - 21
        span = decline_end - decline_start
        for index in range(decline_start, decline_end):
            closes[index] = round(
                160.0 + (140.0 - 160.0) * (index - decline_start) / span, 6
            )
        closes[decline_end] = 140.0
        for index in range(decline_end + 1, n - 4):
            closes[index] = 96.0
        closes[n - 4] = 100.0
        closes[n - 3] = 102.5
        closes[n - 2] = 104.0
        closes[n - 1] = 110.0
        return closes
    raise AssertionError(f"未知 profile: {profile}")


def _factor_plan(kind: str, n: int) -> list[float]:
    """逐 bar 复权因子序列。

    - ``none``：恒 1.0；
    - ``split``：窗口中途 1.0 → 2.0（2:1 拆股，前复权应把拆股前价格折半）；
    - ``dip``：因子从 1.2 回退到 0.9（因子不可靠 → 旧路径整窗降级原始价，
      快路径按「首次回退日」切分，两条路径必须仍一致）。
    """
    if kind == "split":
        split_at = n // 2
        return [1.0 if index < split_at else 2.0 for index in range(n)]
    if kind == "dip":
        return [
            1.0 if index < 200 else (1.2 if index < 250 else 0.9)
            for index in range(n)
        ]
    return [1.0] * n


def _synthetic_specs() -> list[dict]:
    """12 只代码（创业板/科创板各 6 只），每只负责覆盖一类漏斗分支。"""
    return [
        # 默认配置 L1 命中（深跌 + 回撤够大）。
        {"code": "sz.300001", "profile": "crash", "name": "深跌创业", "amount": 1.2e9},
        {"code": "sh.688001", "profile": "crash", "name": "深跌科创", "amount": 1.2e9},
        # 只有默认配置能命中（chg20_min 收紧后被挡）。
        {"code": "sz.300002", "profile": "too_deep", "name": "超深跌", "amount": 1.2e9},
        # 52 周回撤不足 → L1 剔除。
        {"code": "sh.688002", "profile": "shallow_drawdown", "name": "浅回撤", "amount": 1.2e9},
        # 收紧配置（企稳/站上均线/反弹下限）命中。
        {"code": "sz.300003", "profile": "v_stabilized", "name": "企稳创业", "amount": 1.2e9},
        {"code": "sh.688003", "profile": "v_stabilized2", "name": "企稳科创", "amount": 1.2e9},
        # L1 命中但 L3 当日成交额不足（10 亿 < 5 亿门槛）。
        {"code": "sz.300004", "profile": "v_stabilized", "name": "缩量票", "amount": 1.0e8},
        # L1 命中但 L2 因 ST 名称否决。
        {"code": "sh.688004", "profile": "v_stabilized", "name": "ST测试"},
        # L1 命中但 L2 因当日涨幅 >5% 否决。
        {"code": "sz.300005", "profile": "high_day_change", "name": "脉冲票"},
        # 复权：中途 2:1 拆股。
        {"code": "sh.688005", "profile": "crash", "name": "拆股票", "factor": "split"},
        # 复权：因子回退（不可靠因子 → 原始价口径）。
        {"code": "sz.300006", "profile": "crash", "name": "坏因子", "factor": "dip"},
        # L3 20 日均额不足（当日 12 亿够，但近 20 日日均仅 1.55 亿）。
        {
            "code": "sh.688006", "profile": "v_stabilized", "name": "均额不足",
            "amount": 1.2e9, "amount_plan": "avg_low",
        },
    ]


def _amount_for(spec: dict, index: int) -> float:
    if spec.get("amount_plan") == "avg_low":
        last = _N_DAYS - 1
        if index >= last - 19:
            return 1.2e9 if index == last else 1.0e8
    return float(spec.get("amount", 1.2e9))


def _build_synthetic_quan(tmp_path: Path) -> tuple[QuanStore, list[str], list[str]]:
    """写一套合成 quan parquet（daily/adj_factor/index/stock_basic），返回 store。

    ``QuanStore`` 有 ``_pl`` / ``daily_path`` / ``_adjust_frame``，能触发真实的
    ``build_l1_metrics_cache`` 管线（含 L1 预筛、分块、复权、因子回退切分）。
    """
    root = tmp_path / "quan"
    root.mkdir()
    dates = business_days(_SYNTHETIC_END, _N_DAYS)
    specs = _synthetic_specs()
    daily: list[dict] = []
    adj: list[dict] = []
    basic: list[dict] = []
    for spec in specs:
        pure = spec["code"].split(".", 1)[1]
        target = _closes_for(spec["profile"], _N_DAYS)
        factors = _factor_plan(spec.get("factor", "none"), _N_DAYS)
        ref = factors[-1]
        for index, day in enumerate(dates):
            # 未复权原始价 = 目标复权价 × 窗口末因子 / 本 bar 因子，
            # 这样「截至末日的」前复权序列恰好呈现目标形态。
            raw_close = round(target[index] * ref / factors[index], 6)
            daily.append({
                "code": pure, "date": day,
                "open": raw_close,
                "high": round(raw_close * 1.01, 6),
                "low": round(raw_close * 0.99, 6),
                "close": raw_close,
                "volume": 10_000_000,
                "amount": _amount_for(spec, index),
            })
            adj.append({"code": pure, "date": day, "adj_factor": factors[index]})
        basic.append({
            "code": pure, "name": spec["name"], "st": False,
            "list_date": "2000-01-01", "delisted": False,
        })
    _write_parquet(root / "daily.parquet", daily, _DAILY_SCHEMA)
    _write_parquet(root / "adj_factor.parquet", adj, _ADJ_SCHEMA)
    _write_parquet(root / "stock_basic.parquet", basic, _BASIC_SCHEMA)

    # 板块指数：单边阴跌（ret20<0 → L0 默认开门）；index_daily 同时给
    # L1MetricsCache 提供全市场交易日历（_iter_session_dates 优先读它）。
    index_rows: list[dict] = []
    for board in (BOARD_GEM, BOARD_STAR):
        key = BOARD_INDEX[board].split(".", 1)[1]
        for index, day in enumerate(dates):
            index_close = round(3000.0 * 0.999**index, 4)
            index_rows.append({
                "index_key": key, "date": day,
                "open": index_close * 0.999,
                "high": index_close * 1.002,
                "low": index_close * 0.998,
                "close": index_close,
                "volume": 2e8,
                "amount": 0.0,
            })
    _write_parquet(root / "index_daily.parquet", index_rows, _INDEX_SCHEMA)

    store = QuanStore(root)
    codes = [spec["code"] for spec in specs]
    as_ofs = [dates[index] for index in _AS_OF_INDICES]
    return store, codes, as_ofs


def _default_config() -> ScreenerConfig:
    """全默认配置（chg20_min=None 等 B1 字段都取默认值）。"""
    return ScreenerConfig()


def _tightened_config() -> ScreenerConfig:
    """收紧配置：超跌带上/下限 + 站上 ma20 + 3 日企稳 + 反弹下限。"""
    return ScreenerConfig(
        chg20_min=-0.25,
        l1_above_ma20=True,
        l1_stabilize_days=3,
        l1_min_rebound=-0.35,
    )


# ---------------------------------------------------------------------------
# 场景 1/2：合成 quan parquet —— 默认配置 / 收紧配置 逐字段对拍
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "config_factory"),
    [
        ("default", _default_config),
        ("tightened", _tightened_config),
    ],
)
def test_synthetic_quan_parity(tmp_path, scenario, config_factory, no_fundamental_network):
    """合成 quan 数据：旧逐 Bar 路径 vs 向量化快路径，3 个 as_of 逐字段一致。"""
    store, codes, as_ofs = _build_synthetic_quan(tmp_path)
    cfg = config_factory()
    # 前提自检：默认配置 chg20_min 确为 None（任务要求的「全默认」场景）。
    if scenario == "default":
        assert cfg.chg20_min is None

    cache = build_l1_metrics_cache(store, codes, cfg, as_ofs)
    assert cache is not None, "合成 quan parquet 应能构建 L1MetricsCache"

    funnels: list[tuple[str, dict, dict]] = []
    results = []
    for as_of in as_ofs:
        old, new = _run_pair(store, cfg, as_of, cache)
        _assert_parity(old, new, where=f"synthetic/{scenario}/as_of={as_of}")
        # 前提自检：L0 开门且全池都进入 L1（否则可能是 L0 关门导致空转）。
        assert old.funnel["after_l0"] == len(codes), (
            f"synthetic/{scenario}/as_of={as_of}: L0 未把全池放行，"
            f"after_l0={old.funnel['after_l0']} != {len(codes)}"
        )
        funnels.append((as_of, old.funnel, new.funnel))
        results.append(old)

    # 非空校验：避免「两条路径都什么也没选出来」的等价断言空转。
    assert any(funnel["after_l1"] > 0 for _, funnel, _ in funnels), (
        f"synthetic/{scenario}: 所有选股日 after_l1 都是 0，场景失去对比意义"
    )
    last = results[-1]
    last_funnel = funnels[-1][1]
    last_codes = {candidate.code for candidate in last.eligible}
    if scenario == "default":
        # 默认配置在最末期：超深跌票能过；L1 回撤不足 / L2 / L3 各否决分支的票被挡。
        assert "sz.300002" in last_codes, last_funnel
        for excluded in (
            "sh.688002",  # L1 52 周回撤不足（20.8% < 30%）
            "sh.688004",  # L2 ST 名称否决
            "sz.300005",  # L2 当日涨幅 >5% 否决
            "sz.300004",  # L3 当日成交额不足
            "sh.688006",  # L3 20 日均额不足
        ):
            assert excluded not in last_codes, f"{excluded} 不应进入 eligible: {last_funnel}"
        # 复权（中途拆股）/ 因子回退（原始价口径）的票也完整走完 L1→L4。
        assert {"sh.688005", "sz.300006"} <= last_codes, last_funnel
        # 末期精确的 eligible 集合（守住 L2/L3 各分支的计数语义）。
        assert last_codes == {
            "sz.300001", "sh.688001", "sz.300002", "sz.300003",
            "sh.688003", "sh.688005", "sz.300006",
        }, last_funnel
    else:
        # 收紧配置在最末期：企稳/反弹形态的票应过 L1，且 L2/L3 后仍有 eligible。
        assert last_funnel["after_l1"] >= 2, last_funnel
        assert last_codes == {"sz.300003", "sh.688003"}, last_funnel
        # chg20_min=-0.25：默认配置能过的超深跌票（-26.1%）被挡在超跌带外。
        assert "sz.300002" not in last_codes
        # l1_above_ma20 / l1_stabilize_days：单边阴跌票（close < ma20、未企稳）被挡。
        assert "sz.300001" not in last_codes and "sh.688001" not in last_codes


def test_synthetic_metrics_asof_contract(tmp_path, no_fundamental_network):
    """L1MetricsCache 对外列契约 + L1 预筛语义（不假设行数=全池数）。

    ``_L1_PREFILTER=True`` 时 ``metrics_asof`` 返回的是**该日通过 L1 阈值预筛的
    候选行**，很多日期合法为空表；这里只断言：列契约完整、行数 ≤ 全池数、且落表行
    满足预筛条件（chg20d < chg20_max）。空表也合法，不视为缓存失效。
    """
    store, codes, as_ofs = _build_synthetic_quan(tmp_path)
    cfg = _tightened_config()
    cache = build_l1_metrics_cache(store, codes, cfg, as_ofs)
    assert cache is not None
    for as_of in as_ofs:
        frame = cache.metrics_asof(as_of)
        assert frame.columns == list(METRIC_COLUMNS), (
            f"metrics_asof({as_of}) 列契约不一致: {frame.columns}"
        )
        assert frame.height <= len(codes)
        if frame.height:
            assert frame["date"].unique().to_list() == [as_of]
            # 预筛条件（构建期用同一份 cfg）：chg20d < chg20_max。
            assert frame["chg20d"].max() < cfg.chg20_max


# ---------------------------------------------------------------------------
# 场景 3：UniverseStore 桩 + 手工指标表（不依 parquet 管线）
# ---------------------------------------------------------------------------

_STUB_N_DAYS = 320
_STUB_END = date(2026, 11, 11)
_STUB_AS_OF_INDICES = (200, 260, 310)


def _stub_specs() -> list[dict]:
    """桩场景代码表：形态复用合成场景，覆盖阈值各分支即可。"""
    return [
        {"code": "sz.300101", "profile": "crash", "name": "深跌甲"},
        {"code": "sh.688101", "profile": "crash", "name": "深跌乙"},
        {"code": "sz.300102", "profile": "too_deep", "name": "超深跌"},
        {"code": "sh.688102", "profile": "shallow_drawdown", "name": "浅回撤"},
        {"code": "sz.300103", "profile": "v_stabilized", "name": "企稳甲"},
        {"code": "sh.688103", "profile": "high_day_change", "name": "脉冲票"},
    ]


def _make_store_bars(code: str, closes: list[float], dates: list[str]) -> list[Bar]:
    """把收盘序列做成带 prev_close 链的日线 Bar（与 UniverseStore 落库口径一致）。"""
    bars: list[Bar] = []
    previous: float | None = None
    for day, close in zip(dates, closes):
        bars.append(
            Bar(
                timestamp=datetime.strptime(day, "%Y-%m-%d"),
                symbol=code,
                open=close,
                high=round(close * 1.01, 6),
                low=round(close * 0.99, 6),
                close=close,
                volume=1e6,
                amount=1.2e9,
                timeframe="daily",
                turnover_rate=None,
                prev_close=previous if previous is not None else close,
            )
        )
        previous = close
    return bars


def _build_stub_universe_store(tmp_path: Path) -> tuple[UniverseStore, list[str], list[str]]:
    store = UniverseStore(tmp_path / "universe.db")
    dates = business_days(_STUB_END, _STUB_N_DAYS)
    codes: list[str] = []
    for spec in _stub_specs():
        closes = _closes_for(spec["profile"], _STUB_N_DAYS)
        board = BOARD_GEM if spec["code"].startswith("sz.") else BOARD_STAR
        store.upsert_rows([
            UniverseRow(
                code=spec["code"], board=board, name=spec["name"],
                ipo_date="2000-01-01",
            )
        ])
        store.upsert_daily(spec["code"], _make_store_bars(spec["code"], closes, dates))
        codes.append(spec["code"])
    # 板块指数：持续下跌 → L0 默认开门。
    for board in (BOARD_GEM, BOARD_STAR):
        index_code = BOARD_INDEX[board]
        index_closes = [round(3000.0 * 0.999**index, 4) for index in range(_STUB_N_DAYS)]
        store.upsert_index(index_code, _make_store_bars(index_code, index_closes, dates))
    as_ofs = [dates[index] for index in _STUB_AS_OF_INDICES]
    return store, codes, as_ofs


_METRIC_SCHEMA = {
    "code": pl.String,
    "date": pl.String,
    "close": pl.Float64,
    "prev_close": pl.Float64,
    "chg20d": pl.Float64,
    "week52_high": pl.Float64,
    "drawdown_52w": pl.Float64,
    "ma20": pl.Float64,
    "recent_low": pl.Float64,
    "avg_amount_20d": pl.Float64,
    "day_change": pl.Float64,
    "amount": pl.Float64,
    "turnover_rate": pl.Float64,
    "sessions": pl.Int64,
}


def _empty_metrics_frame() -> "pl.DataFrame":
    return pl.DataFrame(schema=_METRIC_SCHEMA)


def _metrics_from_bars(code: str, bars: list[Bar], cfg: ScreenerConfig, as_of: str) -> dict:
    """按旧逐 Bar 路径的公式手工算一行指标（与 ``run_screener`` 逐字段同口径）。"""
    chg_need = int(cfg.chg_window_days) + 1
    close = bars[-1].close
    prev_close = bars[-1].prev_close
    if prev_close is None or prev_close <= 0:
        prev_close = bars[-2].close if len(bars) >= 2 else close
    day_change = close / prev_close - 1 if prev_close > 0 else 0.0
    chg20d = None
    if len(bars) >= chg_need:
        base = bars[-chg_need].close
        chg20d = close / base - 1 if (close > 0 and base > 0) else None
    week52_high = max((bar.high for bar in bars[-250:] if bar.high > 0), default=close)
    drawdown = 1 - close / week52_high if week52_high > 0 else 0.0
    window20 = bars[-20:]
    avg_amount = (
        sum(bar.amount for bar in window20) / len(window20) if window20 else 0.0
    )
    ma20 = None
    if cfg.l1_above_ma20 and bars:
        window = bars[-20:]
        ma20 = sum(bar.close for bar in window) / len(window)
    recent_low = None
    if int(cfg.l1_stabilize_days) > 0 and len(bars) > 1:
        recent_low = min(
            bar.low for bar in bars[-int(cfg.l1_stabilize_days) - 1:-1]
        )
    return {
        "code": code,
        "date": as_of,
        "close": close,
        "prev_close": prev_close,
        "chg20d": chg20d,
        "week52_high": week52_high,
        "drawdown_52w": drawdown,
        "ma20": ma20,
        "recent_low": recent_low,
        "avg_amount_20d": avg_amount,
        "day_change": day_change,
        "amount": bars[-1].amount,
        "turnover_rate": bars[-1].turnover_rate,
        "sessions": len(bars),
    }


class _HandcraftedMetricsCache:
    """鸭子类型的指标缓存桩：只实现 ``metrics_asof``（快路径唯一消费的接口）。"""

    def __init__(self, frames: dict[str, "pl.DataFrame"]) -> None:
        self._frames = frames

    def metrics_asof(self, as_of: str) -> "pl.DataFrame":
        return self._frames.get(str(as_of)[:10], _empty_metrics_frame())


def _build_handcrafted_cache(
    store: UniverseStore, codes: list[str], as_ofs: list[str],
) -> _HandcraftedMetricsCache:
    """用 UniverseStore 现成的 Bar 手工拼指标表（与旧路径同公式，不依赖 parquet）。"""
    # 指标表列与 cfg 无关：这里把 ma20 / recent_low 两列都填上，同一份表即可复用于
    # 默认/收紧两套配置（run_screener 只取当前 cfg 真正开启的列）。
    all_columns_cfg = ScreenerConfig(l1_above_ma20=True, l1_stabilize_days=3)
    frames: dict[str, "pl.DataFrame"] = {}
    for as_of in as_ofs:
        # 与 run_screener 旧路径完全同源：end=as_of、max_rows=260。
        history = store.load_history(codes, max_rows=260, end=as_of)
        rows: list[dict] = []
        for code in codes:
            bars = history.get(code) or []
            if not bars:
                continue
            rows.append(_metrics_from_bars(code, bars, all_columns_cfg, as_of))
        frames[as_of] = (
            pl.DataFrame(rows, schema=_METRIC_SCHEMA)
            if rows else _empty_metrics_frame()
        )
    return _HandcraftedMetricsCache(frames)


def test_universe_store_stub_parity(tmp_path, no_fundamental_network):
    """UniverseStore 桩 + 手工指标 DataFrame：覆盖快路径阈值比较/接线逻辑。

    这条用例完全不依赖 parquet 管线（``build_l1_metrics_cache`` 对 UniverseStore
    返回 None），因此 CI 上即使没有 quan 数据也有效验证「同输入 → 新旧路径同输出」。
    """
    store, codes, as_ofs = _build_stub_universe_store(tmp_path)
    cache = _build_handcrafted_cache(store, codes, as_ofs)

    checked = 0
    for scenario, cfg in (
        ("default", _default_config()),
        ("tightened", _tightened_config()),
    ):
        for as_of in as_ofs:
            old, new = _run_pair(store, cfg, as_of, cache)
            _assert_parity(old, new, where=f"stub/{scenario}/as_of={as_of}")
            assert old.funnel["after_l0"] == len(codes)
            checked += 1
            # 默认配置下至少有一只在所有选股日都过 L1（深跌形态），确保快路径
            # 真正跑完了 L1 阈值比较而不是空表短路。
            if scenario == "default":
                assert old.funnel["after_l1"] >= 1, old.funnel
    assert checked == 6


def test_build_cache_returns_none_without_parquet_pipeline(tmp_path):
    """无 parquet 管线（UniverseStore）时工厂返回 None，调用方干净回落旧路径。"""
    store, codes, as_ofs = _build_stub_universe_store(tmp_path)
    assert build_l1_metrics_cache(store, codes, _default_config(), as_ofs) is None


# ---------------------------------------------------------------------------
# 场景 4：真实 quan 数据（本机默认路径存在时；CI 自动 skip）
# ---------------------------------------------------------------------------


_REAL_DATA_DIR: Path | None = (
    Path(quan_data.DEFAULT_QUAN_DATA_DIR)
    if Path(quan_data.DEFAULT_QUAN_DATA_DIR).is_dir()
    else None
)


def _pure(code: str) -> str:
    return code.split(".", 1)[1]


def _select_real_sample(
    store: QuanStore,
) -> tuple[list[UniverseRow], list[str]] | None:
    """从真实数据里挑「窗口内日线齐全、流动性正常、近期确有 L1 候选」的样本。

    返回 ``(rows, as_ofs)``；数据不足或近期无候选时返回 None（调用方 skip）。
    选择规则刻意避开已知边界：
    - 只保留窗口内每个交易日都有日线的标的（避开 as_of 当日停牌 → 旧路径拿
      最近一根 bar、快路径按日期精确匹配会漏的已知差异）；
    - 只保留旧路径 ``_recent_cutoff`` 能取满 260 根窗口的选股日（真实数据里
      ``trade_calendar.parquet`` 只覆盖最近约 40 个交易日，落在该区间的 as_of
      会让旧路径窗口被人为截短，属于数据快照问题，不是口径问题）。
    """
    pl_ = store._pl
    boards = [BOARD_GEM, BOARD_STAR]
    index_bars = store.load_index(BOARD_INDEX[BOARD_GEM], max_rows=600)
    if len(index_bars) < 320:
        return None
    index_dates = [bar.date for bar in index_bars]

    # 全市场交易日（升序）：用于复核旧路径 _recent_cutoff 是否落在 300 交易日窗口。
    daily_dates = sorted(
        str(value)[:10]
        for value in pl_.scan_parquet(store.daily_path)
        .select("date").unique().collect()["date"].to_list()
        if value
    )
    # 性能：QuanStore._recent_cutoff 单次约 0.1s（内部重扫全量日线日期列），不能对
    # 最近 90 个交易日逐个调用。这里每 6 个交易日抽样复核一次（近期合法性是连续
    # 区间，抽样足以定位），并对结果做本地去重缓存。
    cutoff_cache: dict[str, str | None] = {}

    def _cutoff(day: str) -> str | None:
        if day not in cutoff_cache:
            cutoff_cache[day] = store._recent_cutoff(300, day)
        return cutoff_cache[day]

    valid_days: list[str] = []
    for day in index_dates[-90:][::6]:
        cutoff = _cutoff(day)
        if not cutoff:
            continue
        count = bisect_right(daily_dates, day) - bisect_left(daily_dates, cutoff)
        if count >= 260:
            valid_days.append(day)
    if len(valid_days) < 3:
        return None
    candidate_days = valid_days

    rows = store.list_codes(boards)
    if not rows:
        return None
    rows_by_pure = {_pure(row.code): row for row in rows}
    union_start = _cutoff(candidate_days[0])
    if not union_start:
        return None
    frame = (
        pl_.scan_parquet(store.daily_path)
        .filter(pl_.col("code").is_in(list(rows_by_pure)))
        .filter(pl_.col("date") >= union_start)
        .filter(pl_.col("date") <= candidate_days[-1])
        .select(["code", "date", "close", "amount"])
        .collect()
    )
    if frame.height == 0:
        return None
    global_dates = [
        day for day in daily_dates if union_start <= day <= candidate_days[-1]
    ]
    expected_bars = len(global_dates)
    by_code: dict[str, dict[str, tuple[float, float]]] = {}
    for code, day, close, amount in frame.iter_rows():
        by_code.setdefault(code, {})[day] = (float(close or 0), float(amount or 0))

    # 「窗口内日线齐全」的标的（每个全市场交易日都有 bar）→ 两条路径窗口逐字节一致。
    dense_codes = [
        code for code, values in by_code.items() if len(values) == expected_bars
    ]
    if len(dense_codes) < 20:
        return None
    aligned = {code: [by_code[code].get(day) for day in global_dates] for code in dense_codes}
    date_pos = {day: index for index, day in enumerate(global_dates)}

    # 用「20 日收益（原始收盘比值，仅作选样代理）+ 当日成交额」给候选选股日打分，
    # 优先挑近期确实存在超跌票的日期，保证真实数据的 L1 分支被真正执行。
    scored: list[tuple[int, int, str]] = []
    for day in candidate_days:
        position = date_pos.get(day)
        if position is None or position < 20:
            continue
        hits = 0
        for code in dense_codes:
            current = aligned[code][position]
            base = aligned[code][position - 20]
            if current is None or base is None:
                continue
            close, amount = current
            base_close = base[0]
            if amount < 5e8 or close <= 0 or base_close <= 0:
                continue
            if close / base_close - 1 < -0.15:
                hits += 1
        scored.append((hits, -position, day))
    scored.sort(reverse=True)
    if not scored or scored[0][0] <= 0:
        return None

    chosen_days: list[str] = []
    for _, negative_position, day in scored:
        position = -negative_position
        if any(abs(position - date_pos[other]) < 5 for other in chosen_days):
            continue
        chosen_days.append(day)
        if len(chosen_days) == 3:
            break
    if len(chosen_days) < 3:
        return None
    chosen_days.sort()

    # 最终样本：窗口内日线齐全 + 三个选股日都流动性正常（成交额 ≥5 亿）。
    eligible_codes: list[str] = []
    for code in sorted(dense_codes):
        ok = True
        for day in chosen_days:
            cell = aligned[code][date_pos[day]]
            if cell is None or cell[1] < 5e8:
                ok = False
                break
        if ok:
            eligible_codes.append(code)
    # 两个板块轮流取（最多 80 只），避免样本被单个板块包圆。
    codes_by_board: dict[str, list[str]] = {}
    for code in eligible_codes:
        codes_by_board.setdefault(rows_by_pure[code].board, []).append(code)
    queues = [list(values) for values in codes_by_board.values()]
    sample_codes: list[str] = []
    while len(sample_codes) < 80 and any(queues):
        for queue in queues:
            if queue and len(sample_codes) < 80:
                sample_codes.append(queue.pop(0))
    if len(sample_codes) < 10:
        return None
    chosen_rows = [rows_by_pure[code] for code in sample_codes]
    return chosen_rows, chosen_days


def test_real_quan_data_parity(monkeypatch, no_fundamental_network):
    """真实 quan 数据：40~80 只流动性正常标的 × 3 个选股日，新旧路径逐字段对拍。

    CI（Ubuntu，无 D 盘 quan 数据）自动 skip，不会红。L0 用 ``l0_ret20_open=1.0``
    强制开门，把对比焦点收敛到 L1 指标口径（L0 两路径共用同一段代码，不是被测对象）。
    """
    if _REAL_DATA_DIR is None:
        pytest.skip(f"真实 quan 数据目录不存在（{quan_data.DEFAULT_QUAN_DATA_DIR}），跳过")
    # 本用例只验证 quan daily.parquet 的 parity：显式钉 quan 源（默认已切 ths）。
    monkeypatch.setenv("WB_DAILY_SOURCE", "quan")
    try:
        store = QuanStore(_REAL_DATA_DIR)
    except Exception as exc:  # noqa: BLE001 - 数据目录损坏/缺文件
        pytest.skip(f"真实 quan 数据不可用: {exc}")

    sample = _select_real_sample(store)
    if sample is None:
        pytest.skip("真实数据样本不足（窗口内日线齐全 + 流动性正常 + 近期有超跌票）")
    chosen_rows, as_ofs = sample
    codes = [row.code for row in chosen_rows]
    # 把选股范围收敛到样本（避免 run_screener 为全池 2000+ 只重建 Bar）：
    # 缓存 codes 与 run_screener 的 target_rows 必须同源，否则快路径会漏票。
    monkeypatch.setattr(store, "list_codes", lambda boards=None: list(chosen_rows))

    # 性能：QuanStore._recent_cutoff 每次调用都会重扫全量日线日期列（约 0.1s/次），
    # 本用例会跑 6 次 run_screener、每路径都要调用。缓存结果（纯函数、同一份数据，
    # 语义完全不变）可把测试耗时压到数秒，不改变被测逻辑。
    from functools import lru_cache

    memo_cutoff = lru_cache(maxsize=None)(store._recent_cutoff)
    monkeypatch.setattr(store, "_recent_cutoff", memo_cutoff)

    configs = (
        # 默认 L1 阈值（chg20_min=None 等）；L0 强制开门（见 docstring）。
        ("default", ScreenerConfig(l0_ret20_open=1.0)),
        (
            "tightened",
            ScreenerConfig(
                l0_ret20_open=1.0,
                chg20_min=-0.25,
                l1_above_ma20=True,
                l1_stabilize_days=3,
                l1_min_rebound=-0.35,
            ),
        ),
    )
    for scenario, cfg in configs:
        cache = build_l1_metrics_cache(store, codes, cfg, as_ofs)
        assert cache is not None, f"真实 quan 数据应能构建 L1MetricsCache（{scenario}）"
        funnels: list[dict] = []
        for as_of in as_ofs:
            old, new = _run_pair(store, cfg, as_of, cache)
            _assert_parity(old, new, where=f"real/{scenario}/as_of={as_of}")
            assert old.funnel["after_l0"] == len(codes), old.funnel
            funnels.append(old.funnel)
        if scenario == "default":
            # 选样时已确保近期存在 20 日跌幅 <-15% 的票；这里再确认真实 L1 有新候选
            # 被真正选出来（非空跑对比）。
            assert any(funnel["after_l1"] > 0 for funnel in funnels), funnels
