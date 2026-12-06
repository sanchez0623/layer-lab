"""向量化 L1 漏斗的指标表缓存（L1MetricsCache）。

背景：回测 ``screen_daily`` 占总耗时 90.6%（2584s/2852s），根因是每个选股日为全池
2031 只各建 260 根 Bar ≈ 52 万个 Python Bar 对象、再逐 Bar 算指标（702 日 × 52 万 ≈
3.7 亿次对象操作）。本模块在回测开始时用 polars 对全池**一次性**算好滚动指标表，
之后每个选股日只切一日（``metrics_asof``）+ 阈值比较，不再逐日重建 Bar、不在 Python
循环里算指标。

调用契约（必须遵守，否则快路径会静默选不出票/选错票）：

1. ``codes`` 必须是**全池候选**（含 L0 关门板块里可能走个股 bypass 的票）——缓存只为
   传入的 code 建行，漏传的票在快路径下永远不会被选出。
2. ``screening_dates`` 必须是回测要用的**全部**选股日——``metrics_asof`` 只对这些日期
   有表；漏传的日期会切到空表。
3. ``screening_dates`` 为空 / ``codes`` 为空时工厂直接返回 ``None``（由调用方回落旧
   逐 Bar 路径），绝不返回「半张空表」让快路径静默选不出票。
4. **cfg 必须与 ``run_screener`` 使用的完全一致**：``_L1_PREFILTER=True`` 时构建期会
   按 cfg 的 L1 阈值（chg 窗口/超跌带/周高回撤/企稳/反弹下限）把「确定无法通过 L1」的
   行直接不落表。快路径仍会逐字段再判一遍阈值（幂等，选股结果不变），但若拿收紧的 cfg
   建缓存、用放宽的 cfg 选股，被预筛丢掉的行就再也不会出现。缓存与选股必须同源 cfg。

``metrics_asof`` 的语义（``_L1_PREFILTER=True``）：返回该选股日**通过 L1 阈值预筛的
候选行**（不是旧语义的全池全量行）；``_L1_PREFILTER=False`` 时回到「全池指标表」。
两种情况列契约都是 ``METRIC_COLUMNS``。

口径一致性（红线）：与 ``screener.run_screener`` 现有逐 Bar 路径**逐字段一致**
（浮点差异 ≤ 1e-12 相对量级；仅 ma20 有 ≤ 5e-5 的 round 噪声，见下）。

- 复权：前复权价 = 原始价 × adj_factor(该 bar，前向填充) / adj_factor(截至 as_of 的
  最后一个因子)，与 ``QuanStore._adjust_frame`` 完全同式（``_factor_ref`` 即截至 end
  的最后一个因子）；窗口起点前的最后一个因子按旧 ``base`` 兜底，再退 1.0。
- 因子不可靠票（``QuanStore._unreliable_factor_codes``）：旧路径是**逐 as_of** 判断
  「截至 as_of 是否存在因子回退」，一旦某票首次回退日 ≤ as_of 就整窗降级为原始价。
  这里按「首次回退日」切分：首次回退日之前的 as_of 走正常前复权，之后的 as_of 走
  原始价，与旧路径逐个 as_of 的判定完全一致（不会出现「拿最晚日期判全历史」的错位）。
- 滚动指标：旧路径每个 as_of 取「截至 as_of 的最近 260 根」（``load_history(max_rows=260)``
  + 300 交易日窗口下推），各滚动窗口（chg_window_days+1 / week52=250 / ma20=20 /
  stabilize=N）都落在该窗口内；滚动是**后视**的，故对「截至最晚 as_of 的加载区间」
  一次性滚动再切 as_of 行，与逐 as_of 在窗口内算结果相同。
- ``sessions`` / ``week52_high`` 的窗口边界需要「截至 as_of 的 300 交易日窗口」：长期
  停牌 / 稀疏票在最近 300 个交易日内可能不足 250 根 bar，旧路径只用窗口内的 bar 算
  52 周高与上市天数。这里用「全市场交易日网格 + 300 窗口滚动计数/最大值」精确复刻。
- 数值层同样复刻旧路径：``QuanStore._bar_from_row`` 用 ``domain.price()`` 把 OHLC
  round 到 4 位小数、``domain.money()`` 把 amount round 到 2 位（均为
  ``round(x + 1e-10, n)``）。这里先除 as_of 因子再 round，并在 **round 后的价**上算
  滚动指标 → close / prev_close / week52_high / drawdown_52w / chg20d / day_change /
  recent_low / amount / avg_amount_20d 与旧路径逐位一致（浮点乘除顺序差 ≤ 1e-15）。
  已知边界：``ma20`` 是「后复权序率先求 20 根均值、再按 as_of 因子缩放 + round」，
  旧路径是「逐根先缩放 + round 再求均值」；均值与缩放可交换，两者只差每根 round 的
  舍入噪声（≤ 5e-5 绝对量级）。
- ``prev_close`` 复刻 ``_bar_from_row`` 的 previous=上一根复权 close 链（缺失 / <=0
  回退自身 close）。

输出 ``code`` 为**标准代码**（``sh.688001`` 形式），与 ``UniverseRow.code`` /
``Candidate.code`` 一致，下游按 code 直接过滤。列清单见 ``METRIC_COLUMNS``，只保留
快路径真正消费的列（不含 high/low/board）；``turnover_rate`` 恒 None、``ma20`` 仅
``l1_above_ma20`` 开启、``recent_low`` 仅 ``l1_stabilize_days>0`` 时才落表，其余情况
由 ``metrics_asof`` 查询时补 None 列（对外列契约完整）。

已知边界（无法低成本对齐，需下游知悉）：

- 指标表只在「个股当日有日线」时才有行；``as_of`` 当日停牌的个股旧路径会拿最近一根
  bar（若末根日期不早于 recent_cutoff）继续参与漏斗，快路径会漏掉它。停牌票在回测中
  本就无法成交，影响限于 eligible 列表的展示差异。
- ``as_of`` 非交易日时旧路径仍会用最近一根 bar 选股，缓存按日期精确匹配 → 返回空表；
  回测 timeline 都是交易日，正常场景不受影响。
- 长期停牌票的 52 周高/窗口边界依赖 300 交易日窗口；若 index 日历不可用、只能用日线
  日期重建窗口网格，偶尔缺失的极少数交易日可能使窗口边界差 1 个交易日（对密集交易票
  无影响）。

内存策略（2G 服务器 / 可用 766M 的硬约束下设计，实测于 2071 只 × 1674 个 timeline 日）：

- L1 安全预筛（``_L1_PREFILTER``）：缓存只落「可能通过 L1」的行（实测 152万→27万行
  继续降），快路径再判阈值幂等。这是把常驻内存从 ~300MB 压到 ~30MB 的关键。
- 构建按 code 分块（``_CHUNK_SIZE``），每块算完立刻转成「按 date 排序」的小表存入
  ``self._chunks``，并只记录「date → 各块行区间」索引；**不做全表 concat、不做逐日
  DataFrame 复制**。``metrics_asof`` 用零拷贝 ``slice`` + 小块 ``concat`` 拼当日表。
- 全市场交易日日历优先读 ``index_daily.parquet``（几十 KB，2005 年至今全市场交易日），
  避免为拿交易日而全扫 700 万行 ``daily.parquet``（旧 ``_recent_cutoff`` 的峰值来源）。
  索引日历覆盖不到最早窗口（早期回测 / 无 index 文件）时才回落日线扫描。
- 日线窗口一次性读取后在内存分块（逐块重扫 parquet 会让每块解码缓冲滞留在 RSS 上）。
  当前实测（本机 psutil，baseline ~67MB）：1674 个选股日 **构建 8.9s、RSS +500MB /
  峰值 +568MB**；702 个选股日 **构建 7.8s、RSS +377MB / 峰值 +447MB**。
  剩余峰值主要是 parquet 全历史解码后的内存滞留（daily.parquet 30 年行组无法按日期
  剪枝）与滚动临时列，已经接近该数据布局下的下限；若服务器内存仍不足，可调小
  ``_CHUNK_SIZE`` 或只在真正会选股的日期上构建。
- 内存自适应门控（``LAYERLAB_L1_CACHE``，见 ``resolve_l1_cache_enabled``）：服务器
  ECS 可用内存仅 ~766MB，而本缓存单份常驻 +246MB / 峰值 +285MB，余量不足时会直接
  被宿主 OOM killer 杀进程。因此**默认按可用内存自动决定**是否启用：≥门槛才构建，
  否则不构建、回落到优化前的逐 Bar 路径（行为与优化前完全一致，只是慢）。本地 32G
  开发机自动即为启用，同一套代码无需分叉。
- 多账户共享：线程模式下同一作业的 N 个账户引擎共享**同一份** L1MetricsCache
  （由 ``backtest.L1MetricsCacheSlot`` 去重，常驻内存不随账户数放大）；进程级并行
  （``backtest_process``）下每个子进程地址空间独立、**无法跨进程共享**，每个子进程
  仍各建一份（N×内存）——属于固有限制，内存门控会按子进程并发数放大门槛兜底。
"""

from __future__ import annotations

import os
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import Any, Sequence

from .quan_data import infer_exchange, pure_code
from .screener import ScreenerConfig

# 分块大小：每块约 10 只代码。块越小，单块中间帧/滚动临时列的峰值越低（实测 1674 个
# 选股日全池：10 只/块峰值 +568MB，25 只/块 +667MB，100 只/块 +885MB）；块多只是多跑
# 几次内存过滤，构建仍为秒级（8-9s vs 旧逐日路径 2584s）。
_CHUNK_SIZE = 10
# L1 安全预筛开关：缓存与 run_screener 用同一份 ScreenerConfig 时，把「确定无法通过
# 旧 L1 阈值」的行在构建期就剔除（快路径仍会再逐字段判一次，幂等，结果不变），缓存
# 规模从「全池 × 选股日」降到「L1 幸存者」，常驻/峰值内存降一个数量级。
# 置 False 回到「全池指标表」旧语义（内存高约 2 倍，供排查/对拍用）。
_L1_PREFILTER = True
# 尾窗上限：与旧路径 ``load_history(max_rows=260)`` / ``panel.history(max_rows=260)``
# 完全一致（week52 需 250 根，取 260 留余量）。
_WINDOW_CAP = 260
# 起点前推的安全交易日数（与 QuanStore._WINDOW_BUFFER 同值）：最早选股日之前还要保留
# 多少根，保证 chg(21)/week52(250)/ma20(20)/stabilize(4) 滚动窗口在首个选股日就满窗。
_START_BUFFER_SESSIONS = 40
# 旧路径 ``_recent_cutoff(max_rows + _WINDOW_BUFFER)`` 下推的交易日窗口长度：
# sessions / week52_high 的窗口边界必须按这个交易日数复刻。
_HISTORY_SESSIONS = _WINDOW_CAP + _START_BUFFER_SESSIONS

# 指标表列清单（顺序即输出顺序）：只保留 screener 向量化快路径**真正消费**的列。
# high/low/board 刻意不落表（每行省 ~32B，2000 只 × 1674 日可省 ~80MB）；
# 快路径的 Candidate.high/low/board 不来自指标表。
METRIC_COLUMNS: tuple[str, ...] = (
    "code",
    "date",
    "close",
    "prev_close",
    "chg20d",
    "week52_high",
    "drawdown_52w",
    "ma20",
    "recent_low",
    "avg_amount_20d",
    "day_change",
    "amount",
    "turnover_rate",
    "sessions",
)

# 参与复权缩放的 OHLC 列（volume/amount 不复权；open 不向下游输出也不参与指标，不读）。
_ADJUSTED_OHLC = ("high", "low", "close")
# 构建时从日线 parquet 读取的列：只读指标与窗口统计真正用到的列（不读 volume/open，
# 2000 只 × 1674 日可省约 60MB 解码内存）。
_READ_COLUMNS = ("code", "date", "high", "low", "close", "amount")


# ---------------------------------------------------------------------------
# 内存自适应门控（LAYERLAB_L1_CACHE）：让同一套代码在 32G 本机跑满速、
# 在 2G / 可用 766MB 的 ECS 上安全不 OOM。
# ---------------------------------------------------------------------------

# 环境变量名（风格对齐现有 LAYERLAB_DAILY_PANEL）：
# - 未设置（默认）→ auto：探测可用内存，≥ 门槛才启用，否则跳过；
# - 1 / true / on → 强制启用（显式要提速时用）；
# - 0 / false / off → 强制关闭（排障 / 确认内存不够时用）。
L1_CACHE_ENV = "LAYERLAB_L1_CACHE"

# 自动模式的最低可用内存门槛（MB）。
# 来历：生产 ECS 可用内存仅 ~766MB；L1MetricsCache 实测单份常驻 +246MB / 峰值
# +285MB（1674 个选股日，见模块 docstring 的实测数据）。766 - 285 = 481MB，还要
# 同时容纳回测本身（持仓日线 / 5 分钟数据 / 报告）与 uvicorn + SQLite，余量不足，
# 故取 512MB 作为「可以开一份缓存」的门槛：低于它宁可按优化前的逐 Bar 路径慢跑，
# 也不能触发宿主 OOM killer（3.3.1 上线后服务器回测反复中断的根因）。
L1_CACHE_AUTO_MIN_AVAILABLE_MB = 512


def _probe_available_memory_mb() -> float | None:
    """探测当前可用内存（MB）：Linux 读 /proc/meminfo 的 MemAvailable；其余平台用 psutil。

    返回 ``None`` 表示探测不可用（探测失败），调用方按「启用」处理并打 warning。
    psutil 是**可选**依赖（局部 import）：没装时不能让后端起不来，只能退化为探测失败。
    """
    # Linux：MemAvailable 已扣除不可回收缓存，是最贴近「还能花多少内存」的指标。
    try:
        with open("/proc/meminfo", "r", encoding="ascii", errors="ignore") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return float(line.split()[1]) / 1024.0
    except OSError:
        pass
    # Windows / macOS：psutil 若已安装则用它（virtual_memory().available 同口径）。
    try:
        import psutil  # 局部导入：不把 psutil 变成后端硬依赖

        return float(psutil.virtual_memory().available) / (1024.0 * 1024.0)
    except Exception:  # noqa: BLE001 - 未安装 / 平台异常都按「探测失败」处理
        return None


def resolve_l1_cache_enabled(
    concurrent_caches: int = 1,
) -> tuple[bool, str | None]:
    """解析 ``LAYERLAB_L1_CACHE``，返回 ``(是否启用, 需要写进 warnings 的提示或 None)``。

    语义（与 ``LAYERLAB_DAILY_PANEL`` 同风格）：
    - 未设置 → 自动：可用内存 ≥ ``L1_CACHE_AUTO_MIN_AVAILABLE_MB * concurrent_caches``
      才启用，否则跳过（回落旧逐 Bar 路径，行为与优化前完全一致）；
    - ``1`` / ``true`` / ``on`` → 强制启用（不看内存）；
    - ``0`` / ``false`` / ``off`` → 强制关闭（不看内存）；
    - 其他无法识别的值 → 按自动处理，并给一条 warning 便于排障。

    ``concurrent_caches > 1`` 用于进程级并行：N 个子进程地址空间独立，无法共享缓存，
    会各自驻留一份，故自动模式按 N 倍门槛判断，避免「单份够、N 份 OOM」。强制启用
    （显式 ``LAYERLAB_L1_CACHE=1``）优先于该放大系数，用户需自行确认内存。

    探测失败（如 Windows 未装 psutil）按**启用**处理并给 warning——优先保证本地/未知
    环境下功能可用，同时把「为什么可能 OOM / 怎么关」直接写进报告 warnings。

    跳过/探测失败时的提示会由 ``FunnelRotationBacktest`` 追加到 ``self.warnings``，
    前端报告可见，便于线上排障。
    """
    raw = os.getenv(L1_CACHE_ENV, "").strip().lower()
    if raw in ("1", "true", "on"):
        return True, None
    if raw in ("0", "false", "off"):
        return False, None
    note: str | None = None
    if raw not in ("", "auto"):
        # 无法识别的值：按自动处理，但明确提示，避免用户以为开关生效了。
        note = (
            f"无法识别的 {L1_CACHE_ENV}={raw!r}（支持 1/true/on 与 0/false/off），"
            f"已按自动模式处理"
        )
    multiplier = max(1, int(concurrent_caches))
    need_mb = float(L1_CACHE_AUTO_MIN_AVAILABLE_MB * multiplier)
    available = _probe_available_memory_mb()
    if available is None:
        probe_note = (
            "L1 向量化缓存的内存探测不可用（Linux /proc/meminfo 与 psutil 均不可用），"
            "已按启用处理；若遇到 OOM 可设 LAYERLAB_L1_CACHE=0 强制关闭"
        )
        return True, f"{note}；{probe_note}" if note else probe_note
    if available < need_mb:
        # 进程级并行时注明是「N 份缓存」的门槛，避免误读成单进程门槛。
        scope = "，进程级并行需同时驻留多份" if multiplier > 1 else ""
        skip_note = (
            f"可用内存不足（{available:.0f}MB < {need_mb:.0f}MB{scope}），"
            f"已跳过 L1 向量化缓存，回落到逐 Bar 选股（较慢）"
        )
        return False, f"{note}；{skip_note}" if note else skip_note
    return True, note


def build_l1_metrics_cache(
    store: Any,
    codes: Sequence[Any],
    cfg: ScreenerConfig | None = None,
    screening_dates: Sequence[str] | None = None,
    *,
    index_history: dict[str, list[Any]] | None = None,
) -> "L1MetricsCache | None":
    """构建 L1 指标表缓存；数据源不支持 parquet 管线时返回 ``None``。

    返回 ``None``（而非抛错）是为了让 ``run_screener`` 在拿到 ``None`` 时干净地回落到
    现有逐 Bar 路径：``UniverseStore``（单测桩 / 无 quan parquet 的部署）没有
    ``_adjust_frame`` / ``daily_path``，此时向量化快路径不可用，行为完全不变。

    **调用契约（必须遵守，否则快路径会静默丢票）：**

    1. ``codes`` 必须是**全池候选**（含 L0 关门板块里可能走个股 bypass 的票）——
       缓存只为传入的 code 建行，漏传的票在快路径下永远不会被选出。
    2. ``screening_dates`` 必须是回测要用的**全部**选股日——``metrics_asof`` 只对
       这些日期有表；漏传的日期会切到空表，静默选不出票。
    3. ``screening_dates`` 为空 / ``codes`` 为空时直接返回 ``None``（由调用方回落
       旧路径），绝不返回「半张空表」让快路径静默选不出票。
    4. ``cfg`` 必须与随后调用的 ``run_screener`` 用同一份配置：``_L1_PREFILTER=True``
       时构建期会按 cfg 的 L1 阈值预筛掉「确定无法通过」的行（快路径再判一次阈值，
       结果不变）；若建缓存与选股用了不同 cfg，被预筛的行不会再出现。
    """
    if not codes or not screening_dates:
        return None
    try:
        if not (
            hasattr(store, "_pl")
            and hasattr(store, "daily_path")
            and hasattr(store, "_adjust_frame")
            and Path(store.daily_path).exists()
        ):
            return None
    except OSError:
        return None
    return L1MetricsCache(
        store, codes, cfg or ScreenerConfig(), screening_dates,
        index_history=index_history,
    )


class L1MetricsCache:
    """驻留内存的 L1 滚动指标表：一次性算好，逐选股日 ``metrics_asof`` 切一日。"""

    def __init__(
        self,
        store: Any,
        codes: Sequence[Any],
        cfg: ScreenerConfig | None = None,
        screening_dates: Sequence[str] | None = None,
        *,
        index_history: dict[str, list[Any]] | None = None,
    ) -> None:
        self._store = store
        self._cfg = cfg or ScreenerConfig()
        # ``index_history`` 暂未参与 L1 指标（L0 门在 run_screener 里单独算），
        # 保留入参仅为接口对齐，避免上游接线时传参报错。
        self._index_history = index_history
        self.dates: list[str] = sorted({
            str(day)[:10] for day in (screening_dates or []) if day
        })
        # 分块存储：每块是「按 date 排序」的指标小表；_ranges 记录每个选股日落在
        # 各块中的行区间，metrics_asof 用零拷贝 slice 拼当日表。
        self._chunks: list[Any] = []
        self._ranges: dict[str, list[tuple[int, int, int]]] = {}
        self._columns: list[str] = list(METRIC_COLUMNS)
        self._empty: Any = None
        self._start: str | None = None
        self._session_dates: list[str] = []
        self._pure_to_standard: dict[str, str] = {}
        self._column_dtypes: dict[str, Any] = {}
        self._init_empty()
        if not self.dates or not codes:
            return
        pl = store._pl
        # 标准代码 ↔ 纯代码映射（日线/因子 parquet 的 code 列都是纯代码）。
        pure_to_standard: dict[str, str] = {}
        for raw in codes:
            code = getattr(raw, "code", raw)
            try:
                pure = pure_code(code)
            except ValueError:
                continue
            pure_to_standard.setdefault(pure, f"{infer_exchange(pure)}.{pure}")
        if not pure_to_standard:
            return
        self._pure_to_standard = pure_to_standard
        self._columns_available = self._daily_columns()
        if not {"code", "date", "close"} <= set(self._columns_available):
            return
        if not self._resolve_sessions():
            return
        # 代码映射表：一次建好，块内 join 出标准代码。
        self._code_map = pl.DataFrame({
            "code": list(pure_to_standard.keys()),
            "_std": list(pure_to_standard.values()),
        })
        # 只存当前配置真正会被快路径消费的列（省常驻内存）：ma20 仅在 l1_above_ma20
        # 开启时用；recent_low 仅在 l1_stabilize_days>0 时用；turnover_rate 在 quan
        # 数据源恒为 None。未落表的列由 metrics_asof 在查询时补成 None 列，因此对外
        # 的 METRIC_COLUMNS 契约/列顺序不变。
        self._storage_columns = self._resolve_storage_columns()
        standards = list(pure_to_standard.values())
        # 日线窗口**一次**读出全池（截到 [起点, 最晚选股日]），之后逐块从内存帧切片。
        # 逐块重扫 parquet 会让每次解码的 Arrow/mimalloc 缓冲滞留在 RSS 上（21 块累计
        # 可多占 ~700MB）；一次读只留一份窗口帧（~160MB 逻辑）。
        raw_all = self._load_window_daily(list(pure_to_standard.keys()))
        if raw_all is None or raw_all.height == 0:
            return
        try:
            for begin in range(0, len(standards), _CHUNK_SIZE):
                block = standards[begin:begin + _CHUNK_SIZE]
                metrics = self._compute_block(block, raw_all)
                if metrics is None or not metrics.height:
                    continue
                self._store_chunk(metrics)
                metrics = None
        finally:
            raw_all = None
        if not self._chunks:
            return
        # 注意：_empty 保持 _init_empty 建立的**完整** METRIC_COLUMNS schema（不随
        # 落表列裁剪），保证 metrics_asof 在空结果时列契约一致。

    def _resolve_storage_columns(self) -> list[str]:
        """落表列 = METRIC_COLUMNS 去掉当前配置不可能被消费的列（查询时补 None）。

        - ``turnover_rate``：quan 日线无该字段，恒为 None，不落表；
        - ``ma20``：仅 ``l1_above_ma20`` 开启时快路径才用；
        - ``recent_low``：仅 ``l1_stabilize_days > 0`` 时快路径才用。
        """
        needed = set(METRIC_COLUMNS) - {"turnover_rate"}
        if not self._cfg.l1_above_ma20:
            needed.discard("ma20")
        if int(self._cfg.l1_stabilize_days) <= 0:
            needed.discard("recent_low")
        return [name for name in METRIC_COLUMNS if name in needed]

    # -- 空表 & 交易日日历 ------------------------------------------------

    def _init_empty(self) -> None:
        """初始化同 schema 的空表（无数据 / 早退时 metrics_asof 也返回表而非 None）。"""
        pl = self._store._pl
        self._empty = pl.DataFrame(schema={
            "code": pl.String, "date": pl.String,
            "close": pl.Float64, "prev_close": pl.Float64,
            "chg20d": pl.Float64, "week52_high": pl.Float64,
            "drawdown_52w": pl.Float64, "ma20": pl.Float64,
            "recent_low": pl.Float64, "avg_amount_20d": pl.Float64,
            "day_change": pl.Float64, "amount": pl.Float64,
            "turnover_rate": pl.Float64, "sessions": pl.Int64,
        })

    def _store_chunk(self, metrics: Any) -> None:
        """把一块结果按 date 排序后存下，并登记「选股日 → 块内行区间」索引。"""
        metrics = metrics.sort(["date", "code"])
        chunk_index = len(self._chunks)
        self._chunks.append(metrics)
        counts = metrics.group_by("date", maintain_order=True).len()
        offset = 0
        for day, count in counts.iter_rows():
            day = str(day)[:10]
            count = int(count)
            self._ranges.setdefault(day, []).append((chunk_index, offset, offset + count))
            offset += count

    def _iter_session_dates(self, end: str) -> list[str]:
        """≤ end 的全市场交易日（升序）。

        优先 ``index_daily.parquet``（几十 KB，2005 年至今全市场交易日），避免为了
        拿交易日而全扫 700 万行 ``daily.parquet``；index 缺失时回落日线日期。
        """
        store = self._store
        pl = store._pl
        index_path = getattr(store, "index_path", None)
        if index_path is not None and Path(index_path).exists():
            try:
                frame = (
                    pl.scan_parquet(index_path)
                    .select(pl.col("date"))
                    .filter(pl.col("date") <= end)
                    .unique()
                    .sort("date")
                    .collect()
                )
                dates = [str(value)[:10] for value in frame["date"].to_list() if value]
                if dates:
                    return dates
            except Exception:  # noqa: BLE001 - index 损坏时回落日线
                pass
        try:
            frame = (
                pl.scan_parquet(store.daily_path)
                .select(pl.col("date"))
                .unique()
                .sort("date")
                .collect()
            )
        except Exception:  # noqa: BLE001
            return []
        return [
            str(value)[:10] for value in frame["date"].to_list()
            if value and str(value)[:10] <= end
        ]

    def _resolve_sessions(self) -> bool:
        """确定加载起点 + 300 交易日窗口用的交易日网格（升序，从起点到最晚选股日）。

        起点 = 截至**最早**选股日的 300 交易日窗口起点（与旧路径每个 as_of 的
        ``load_history(max_rows=260)`` 下推口径一致；用最晚选股日推会让回测早期
        选股日落在加载区间之外、切不出任何行）。
        """
        sessions = self._iter_session_dates(self.dates[-1])
        if not sessions:
            return False
        r0 = bisect_right(sessions, self.dates[0])
        if r0 >= _HISTORY_SESSIONS:
            self._start = sessions[r0 - _HISTORY_SESSIONS]
            self._session_dates = sessions[r0 - _HISTORY_SESSIONS:]
            return True
        # 索引日历覆盖不到最早窗口（早期回测 / 无 index 文件）→ 回落旧日线口径。
        try:
            start = self._store._recent_cutoff(_HISTORY_SESSIONS, self.dates[0])
        except Exception:  # noqa: BLE001 - 日历不可用时退化为不设下界
            start = None
        if start is None:
            return False
        self._start = start
        if start < sessions[0]:
            # 起点早于 index 日历覆盖范围（2005 年前）：用日线日期重建窗口网格。
            daily_sessions = self._daily_sessions(start, self.dates[-1])
            if not daily_sessions:
                return False
            sessions = daily_sessions
        cut = max(0, bisect_left(sessions, start))
        self._session_dates = sessions[cut:]
        return bool(self._session_dates)

    def _daily_sessions(self, start: str, end: str) -> list[str]:
        """[start, end] 内全市场出现过的交易日（升序；仅 index 日历不足时回落）。"""
        store = self._store
        pl = store._pl
        try:
            frame = (
                pl.scan_parquet(store.daily_path)
                .select(pl.col("date"))
                .filter((pl.col("date") >= start) & (pl.col("date") <= end))
                .unique()
                .sort("date")
                .collect()
            )
        except Exception:  # noqa: BLE001
            return []
        return [str(value)[:10] for value in frame["date"].to_list() if value]

    # -- 数据加载 ---------------------------------------------------------

    def _daily_columns(self) -> list[str]:
        """日线 parquet 中与指标相关且实际存在的列（缺列时按需降级）。"""
        store = self._store
        pl = store._pl
        try:
            have = set(pl.scan_parquet(store.daily_path).collect_schema().names())
        except Exception:  # noqa: BLE001 - schema 读取失败按最小列集处理
            have = set(_READ_COLUMNS)
        return [name for name in _READ_COLUMNS if name in have]

    def _load_window_daily(self, pure_codes: list[str]) -> Any | None:
        """一次读出全池 [起点, 最晚选股日] 的不复权日线窗口。

        逐块重扫 parquet 会让每块解码的 Arrow/mimalloc 缓冲滞留在 RSS 上（21 块可
        多占数百 MB）；这里只读一次窗口帧（2000 只 × 1974 行 ≈ 160MB 逻辑），块内再
        按 code 切片。
        """
        store = self._store
        pl = store._pl
        scan = pl.scan_parquet(store.daily_path).filter(
            pl.col("code").is_in(pure_codes)
        )
        if self._start:
            scan = scan.filter(pl.col("date") >= self._start)
        scan = scan.filter(pl.col("date") <= self.dates[-1])
        scan = scan.select(self._columns_available)
        # 不在全量帧上做 sort：2.95M 行排序会额外复制整帧（实测 +340MB 峰值）。
        # 日线 parquet 本身按 (code, date) 有序，且块内切片后还会再 sort 一次。
        return scan.collect()

    # -- 单块：基础帧 + 两种复权口径（正常 / 因子异常后原始价） -----------------

    def _prepare_block(
        self, standards: list[str], raw_all: Any,
    ) -> tuple[Any | None, Any | None]:
        """从全池窗口帧切出一块代码，拼上逐 bar 因子，返回 ``(base, first_dip_frame)``。

        base 列：code/date/OHLC/amount + ``_factor``（窗口内前向填充，窗口前最后一个
        因子兜底，再退 1.0）+ 未用列。first_dip_frame 列：code/``_dip_first``（该票
        历史上首次因子回退日，无回退为无行）——旧路径逐 as_of 判不可靠，等价于
        「as_of >= 首次回退日」。
        """
        store = self._store
        pl = store._pl
        end = self.dates[-1]
        pure_codes = [code.split(".", 1)[1] for code in standards]
        daily = raw_all.filter(pl.col("code").is_in(pure_codes))
        if daily.height == 0:
            return None, None
        # 列缺失时按旧建 Bar 口径降级（amount 缺失按 0；OHLC 实际不会缺）。
        if "amount" not in daily.columns:
            daily = daily.with_columns(pl.lit(0.0).alias("amount"))
        for column in _ADJUSTED_OHLC:
            if column not in daily.columns:
                daily = daily.with_columns(pl.lit(0.0).alias(column))
        # 旧 ``_bar_from_row`` 用 ``float(row.get(x) or 0)``：parquet 空值按 0 处理。
        # 先 fill_null(0)，否则滚动均值会跳过空值（分母变小）而与旧路径不等。
        daily = daily.with_columns([
            pl.col(column).fill_null(0.0).alias(column)
            for column in ("high", "low", "close", "amount")
        ]).sort(["code", "date"])

        pure_codes = [code.split(".", 1)[1] for code in standards]
        adj_path = getattr(store, "adj_path", None)
        if adj_path is None or not Path(adj_path).exists():
            return daily.with_columns(pl.lit(1.0).alias("_factor")), None
        adj_scan = (
            pl.scan_parquet(adj_path)
            .filter(pl.col("code").is_in(pure_codes))
            .filter(pl.col("date") <= end)
        )
        # 1) 窗口内因子（窗口内前向填充）。
        adj_win = (
            adj_scan.filter(pl.col("date") >= self._start)
            .select(["code", "date", "adj_factor"])
            .sort(["code", "date"])
            .collect()
        )
        # 2) 窗口前最后一个因子：复刻 _adjust_frame(cutoff) 的 base 兜底。
        adj_base = (
            adj_scan.filter(pl.col("date") < self._start)
            .sort(["code", "date"])
            .group_by("code", maintain_order=True)
            .agg(pl.col("adj_factor").last().alias("_factor_base"))
            .collect()
        )
        # 3) 首次因子回退日（后复权累计因子本应单调不减；回退 = 该票因子不可靠）。
        first_dip = (
            adj_scan.sort(["code", "date"])
            .with_columns(pl.col("adj_factor").diff().over("code").alias("_diff"))
            .filter(pl.col("_diff") < -1e-9)
            .group_by("code")
            .agg(pl.col("date").min().alias("_dip_first"))
            .collect()
        )
        merged = daily.join(adj_win, on=["code", "date"], how="left").sort(["code", "date"])
        merged = merged.with_columns(
            pl.col("adj_factor").forward_fill().over("code")
        )
        if adj_base.height:
            merged = merged.join(adj_base, on="code", how="left").with_columns(
                pl.coalesce([
                    pl.col("adj_factor"), pl.col("_factor_base"), pl.lit(1.0),
                ]).alias("_factor")
            )
        else:
            merged = merged.with_columns(
                pl.coalesce([pl.col("adj_factor"), pl.lit(1.0)]).alias("_factor")
            )
        return merged, first_dip

    def _metrics_frame(self, base: Any, *, raw: bool) -> Any | None:
        """在基础帧上算一块的指标表（只保留选股日行）。

        ``raw=True`` 时按「因子不可靠 → 原始价」口径（逐 bar 乘数 = 1）；否则按正常
        前复权口径（后复权序列 ÷ 本行 as_of 因子）。
        """
        pl = self._store._pl
        cfg = self._cfg
        chg_shift = int(cfg.chg_window_days)   # 旧 bars[-chg_need]，chg_need = chg_window_days+1
        stabilize = int(cfg.l1_stabilize_days)
        factor = pl.lit(1.0) if raw else pl.col("_factor")
        merged = base.with_columns(factor.alias("_used_factor"))
        # 后复权序列 = 原始价 × 逐 bar 因子；raw 口径下因子恒 1（= 原始价）。
        merged = merged.with_columns([
            (pl.col(column) * pl.col("_used_factor")).alias(column)
            for column in _ADJUSTED_OHLC
        ])

        # 复刻旧逐 Bar 路径的数值层：``QuanStore._bar_from_row`` 用 ``domain.price()``
        # 把 OHLC round 到 4 位小数、``domain.money()`` 把 amount round 到 2 位
        # （都是 ``round(value + 1e-10, n)``）。必须先除 as_of 因子再 round，才能与旧
        # 路径逐位相同；滚动指标也必须在 round 后的价上算（旧路径就是拿 Bar 值算的）。
        def _price(expr: Any) -> Any:
            return (expr / pl.col("_used_factor") + 1e-10).round(4)

        merged = merged.with_columns(
            _price(pl.col("close")).alias("_adj_close"),
            _price(pl.col("close").shift(1).over("code")).alias("_prev_close"),
            _price(pl.col("close").shift(chg_shift).over("code")).alias("_base_close"),
            (pl.col("amount") + 1e-10).round(2).alias("_amount"),
            # week52 候选集：窗口内 high（>0）的**后复权**最大值。round 单调不减，故
            # max(price(x)) == price(max(x))，无需逐根先 round。
            pl.when(pl.col("high") > 0).then(pl.col("high")).otherwise(0.0)
            .rolling_max(250, min_periods=1).over("code").alias("_high250"),
        )
        merged = merged.with_columns(
            # prev_close：前一根复权 close；无效（<=0 / 缺失）时回退自身 close。
            pl.when(pl.col("_prev_close") > 0)
            .then(pl.col("_prev_close"))
            .otherwise(pl.col("_adj_close"))
            .alias("prev_close"),
            # chg20d：两根 close 都以本行 as_of 因子缩放后再比值（旧 bars[-chg_need]）。
            pl.when(pl.col("_base_close") > 0)
            .then(pl.col("_adj_close") / pl.col("_base_close") - 1.0)
            .otherwise(pl.lit(None, dtype=pl.Float64))
            .alias("chg20d"),
            # avg_amount_20d：旧路径对 20 根「money 后的 amount」求均值。
            pl.col("_amount").rolling_mean(20, min_periods=1).over("code")
            .alias("avg_amount_20d"),
            # day_change：前收无效（<=0 / 缺失）时按 0.0，与旧实现一致。
            pl.when(pl.col("_prev_close") > 0)
            .then(pl.col("_adj_close") / pl.col("_prev_close") - 1.0)
            .otherwise(0.0)
            .alias("day_change"),
        )
        if self._cfg.l1_above_ma20:
            # ma20：先对后复权 close 求 20 根均值，再按本行 as_of 因子缩放 + round。
            # （旧路径是「逐根按 as_of 因子缩放→round→求均值」；均值与缩放可交换，
            #   与旧路径只差每根 round 的舍入噪声 ≤5e-5 绝对量级。）
            merged = merged.with_columns(
                _price(pl.col("close").rolling_mean(20, min_periods=1).over("code"))
                .alias("ma20")
            )
        if stabilize > 0:
            # 企稳：排除当日的近 N 日最低（旧 bars[-(N+1):-1] = shift(1) 后取 N 根最小）。
            # min_periods=1：窗口内不足 N 根时按现有根数取最小值（旧 Python slice 同义）；
            # round 单调，故 min(price(x)) == price(min(x))。
            merged = merged.with_columns(
                _price(
                    pl.col("low").shift(1).over("code")
                    .rolling_min(stabilize, min_periods=1).over("code")
                ).alias("recent_low")
            )

        # ── L1 安全预筛（内存关键）────────────────────────────────────────
        # 缓存与 run_screener 使用**同一份** ScreenerConfig，因此「确定无法通过旧 L1
        # 阈值」的行可以不落表：快路径仍会逐字段再判一遍阈值（幂等），选股结果不变；
        # 缓存规模从「全池 × 全部选股日」降到「L1 幸存者」，常驻内存降一个数量级。
        # 预筛只用与旧路径**逐位一致**的指标（chg20d / close / recent_low），
        # 不使用 ma20（它有 ≤5e-5 的 round 近似），保证绝不误删旧路径会选出的票。
        # 契约：build_l1_metrics_cache 与 run_screener 必须传同一个 cfg 对象/配置。
        cfg = self._cfg
        chg_need = chg_shift + 1
        if _L1_PREFILTER:
            keep = (
                (pl.col("_adj_close") > 0)
                & pl.col("chg20d").is_not_null()
                & (pl.col("chg20d") < float(cfg.chg20_max))
                & pl.col("date").is_in(self.dates)
                # 历史根数 < chg_need 的票旧路径直接跳过（窗口内精确 gate 在下面）。
                & (pl.col("date").rank("dense").over("code") >= chg_need)
            )
            if cfg.chg20_min is not None:
                keep = keep & (pl.col("chg20d") > float(cfg.chg20_min))
            if cfg.l1_min_rebound is not None:
                keep = keep & (pl.col("chg20d") > float(cfg.l1_min_rebound))
            if stabilize > 0:
                keep = keep & (pl.col("recent_low").is_not_null()) & (
                    pl.col("_adj_close") > pl.col("recent_low")
                )
            candidates = merged.filter(keep)
        else:
            candidates = merged.filter(pl.col("date").is_in(self.dates))
        if candidates.height == 0:
            return None
        candidate_codes = candidates["code"].unique().to_list()
        # 窗口统计（300 交易日网格）只给「有 L1 候选行」的票算，其余票直接跳过。
        prices = merged.filter(pl.col("code").is_in(candidate_codes)).select(
            ["code", "date", "high"]
        )
        stats = self._window_stats(prices)
        if stats is not None and stats.height:
            candidates = candidates.join(stats, on=["code", "date"], how="left")
        candidates = candidates.with_columns(
            pl.col("_win_cnt").fill_null(0),
            pl.col("_win_hi").fill_null(0.0),
        )
        # sessions = min(窗口内 bar 数, 260)，与旧 len(bars) 一致。
        candidates = candidates.with_columns(
            pl.min_horizontal(pl.col("_win_cnt"), pl.lit(_WINDOW_CAP))
            .cast(pl.Int64).alias("sessions"),
        )
        if _L1_PREFILTER:
            # 窗口内 bar 数不足 chg_need = 旧 len(bars) < chg_need 跳过。
            candidates = candidates.filter(pl.col("sessions") >= chg_need)
            if candidates.height == 0:
                return None
        # week52_high：旧路径取窗口内 bars[-250:] 的最高价。
        #  - 窗口内 >=250 根：后视 250 根（且这些根必在 300 交易日窗口内）；
        #  - 窗口内 < 250 根（长期停牌/次新）：只用 300 交易日窗口内的全部 bar。
        week52_basis = (
            pl.when(pl.col("_win_cnt") >= 250)
            .then(pl.col("_high250"))
            .otherwise(pl.col("_win_hi"))
        )
        # 先除 as_of 因子再 round（与旧 price(adjusted_high) 同口径）；
        # 全无有效 high 时回退当日 close，与旧 default=close 一致。
        week52 = _price(week52_basis)
        week52 = pl.when(week52 > 0).then(week52).otherwise(pl.col("_adj_close"))
        candidates = candidates.with_columns(
            week52.alias("week52_high"),
            (1.0 - pl.col("_adj_close") / week52).alias("drawdown_52w"),
            # 输出列统一换成「旧 Bar 口径」的 round 后复权值。
            pl.col("_adj_close").alias("close"),
            pl.col("_amount").alias("amount"),
        )
        # 52 周高回撤阈值（旧路径同条件：close < week52_high*(1-回撤)）；仅预筛模式剔除。
        if _L1_PREFILTER:
            candidates = candidates.filter(
                pl.col("close")
                < pl.col("week52_high") * (1.0 - float(cfg.week52_drawdown))
            )
            if candidates.height == 0:
                return None
        # turnover_rate：quan 日线无换手率字段（恒 None），不落表，查询时补 None。
        # 纯代码 → 标准代码（与 UniverseRow.code / Candidate.code 对齐）。
        candidates = candidates.join(self._code_map, on="code", how="left").with_columns(
            pl.coalesce([pl.col("_std"), pl.col("code")]).alias("code"),
        )
        return candidates.select(self._storage_columns)

    def _compute_block(self, standards: list[str], raw_all: Any) -> Any | None:
        """对一块代码算滚动指标并只保留选股日行；按「首次因子回退日」切复权口径。"""
        pl = self._store._pl
        base, first_dip = self._prepare_block(standards, raw_all)
        if base is None:
            return None
        adjusted = self._metrics_frame(base, raw=False)
        if adjusted is None:
            return None
        if first_dip is None or first_dip.height == 0:
            return adjusted
        # 有因子回退的票：回退日之前的 as_of 用正常前复权（旧路径当时尚不可靠判定），
        # 回退日及之后整窗降级原始价。两种口径各算一遍后按行拼接（滚动窗口都基于
        # 完整历史，故不会因为拼接顺序丢失前视窗口）。
        dip_codes = first_dip["code"].to_list()
        raw_base = base.filter(pl.col("code").is_in(dip_codes))
        if raw_base.height == 0:
            return adjusted
        raw = self._metrics_frame(raw_base, raw=True)
        if raw is None:
            return adjusted
        # _metrics_frame 输出的 code 已转成标准代码，这里把首次回退日映射成标准代码后
        # 再按行拼接（base 仍用纯代码）。
        dip_map = (
            first_dip.join(self._code_map, on="code", how="left")
            .with_columns(
                pl.coalesce([pl.col("_std"), pl.col("code")]).alias("code"),
                pl.col("_dip_first").alias("_dip_switch"),
            )
            .select(["code", "_dip_switch"])
        )
        adjusted = adjusted.join(dip_map, on="code", how="left")
        raw = raw.join(dip_map, on="code", how="left")
        keep_adjusted = adjusted.filter(
            pl.col("_dip_switch").is_null() | (pl.col("date") < pl.col("_dip_switch"))
        ).drop("_dip_switch")
        keep_raw = raw.filter(
            pl.col("_dip_switch").is_not_null() & (pl.col("date") >= pl.col("_dip_switch"))
        ).drop("_dip_switch")
        if keep_raw.height == 0:
            return keep_adjusted
        if keep_adjusted.height == 0:
            return keep_raw
        return pl.concat([keep_adjusted, keep_raw], how="vertical_relaxed")

    def _window_stats(self, prices: Any) -> Any | None:
        """逐「代码 × 选股日」在最近 300 交易日窗口内的 bar 数 / 有效最高价。

        旧路径每个 as_of 只看「截至 as_of 的 300 交易日」窗口内的 bar；对长期停牌票，
        窗口内 bar 数可能 < 250，52 周高与 sessions 都必须按窗口内实际 bar 算，不能
        用全历史。这里在「代码 × 交易日」网格上做 300 窗口滚动，精确复刻该边界。
        """
        pl = self._store._pl
        sessions = self._session_dates
        if not sessions:
            return None
        pure_codes = sorted(prices["code"].unique().to_list())
        if not pure_codes:
            return None
        grid = pl.DataFrame({"code": pure_codes}).join(
            pl.DataFrame({"date": sessions}), how="cross",
        )
        # 该块实际有日线的 (code, date)：_has=1；有效 high（>0）用于 52 周高。
        present = prices.with_columns(
            pl.when(pl.col("high") > 0).then(pl.col("high")).otherwise(0.0).alias("_hi"),
            pl.lit(1, dtype=pl.Int64).alias("_has"),
        ).select(["code", "date", "_hi", "_has"])
        grid = grid.join(present, on=["code", "date"], how="left").sort(["code", "date"])
        grid = grid.with_columns(
            pl.col("_hi").fill_null(0.0),
            pl.col("_has").fill_null(0),
        )
        grid = grid.with_columns(
            # 最近 300 个交易日内出现日线的次数（= 旧 len(bars) 窗口内的 bar 数）。
            pl.col("_has").rolling_sum(_HISTORY_SESSIONS, min_periods=1)
            .over("code").alias("_win_cnt"),
            # 最近 300 个交易日内的最高有效 high（= 旧 bars[-250:] 的候选集合）。
            pl.col("_hi").rolling_max(_HISTORY_SESSIONS, min_periods=1)
            .over("code").alias("_win_hi"),
        )
        return (
            grid.filter(pl.col("date").is_in(self.dates))
            .select(["code", "date", "_win_cnt", "_win_hi"])
        )

    # -- 对外接口 ---------------------------------------------------------

    def metrics_asof(self, as_of: str) -> Any:
        """切出某选股日的候选指标行（polars DataFrame）。

        ``_L1_PREFILTER=True``（默认）时返回**通过 L1 阈值预筛的候选行**（构建期用同一
        份 cfg 筛出，快路径仍会再逐字段判一次阈值，结果幂等）；``_L1_PREFILTER=False``
        时返回全池指标行。两种情况列契约都是 ``METRIC_COLUMNS``。

        ``as_of`` 非选股日 / 当日无任何日线时返回同 schema 空表。
        输出 ``code`` 为标准代码（``sh.688001``），``date`` 为该选股日。

        实现：用「选股日 → 各块行区间」索引零拷贝 slice 各块，再拼当日小表；不做全表
        filter，也不为每个选股日预先复制一份 DataFrame（省常驻内存）。
        """
        key = str(as_of)[:10]
        specs = self._ranges.get(key)
        if not specs:
            return self._empty
        if len(specs) == 1:
            chunk_index, start, end = specs[0]
            frame = self._chunks[chunk_index].slice(start, end - start)
        else:
            pl = self._store._pl
            frame = pl.concat(
                [
                    self._chunks[chunk_index].slice(start, end - start)
                    for chunk_index, start, end in specs
                ],
                how="vertical_relaxed",
            )
        # 未落表的列（turnover_rate / 配置未启用的 ma20 / recent_low）在查询时补 None，
        # 保证对外的 METRIC_COLUMNS 契约与列顺序不变。
        missing = [
            name for name in self._columns if name not in self._storage_columns
        ]
        if missing:
            pl = self._store._pl
            frame = frame.with_columns([
                pl.lit(None, dtype=pl.Float64).alias(name) for name in missing
            ])
        return frame.select(self._columns)
