from __future__ import annotations

import math
import os
import random
import threading
import uuid
import zlib
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, stdev
from typing import Any, Callable, Literal, Sequence

from .beta_sleeve import (
    cash_parking_entry_allowed, cash_parking_exit_reason, entry_allowed, exit_reason,
    exit_reason_from_closes, rebalance_buy_quantity, reentry_cooldown_ready, target_quantity,
)
from .broker import BrokerAccount, add_position_buy_cost, allocate_ledger_on_sell
from .domain import Bar, Fill, OrderRequest, StrategyConfig, money, price, utc_now
from .etf_data import cache_path as etf_cache_path
from .etf_data import ensure_etf_bars
from .l1_metrics import build_l1_metrics_cache, resolve_l1_cache_enabled
from .market import normalize_symbol
from .perf_timing import PerfTimingsCollector
from .quan_data import daily_source_of
from .screener import ScreenerConfig, run_screener
from .strategy import LayeredTStrategy, board_buy_quantity
from .trading_rules import board_of, rules_for
from .universe import BOARD_GEM, BOARD_INDEX, SUPPORTED_BOARDS, UniverseRow, UniverseStore


# 跨基准一致性闸门：日线开盘价 vs 当日首个 5 分钟 bar 开盘价的相对偏差上限。
# 二者本应同复权基准（都≈真实市价）；偏差超阈说明某一套数据的复权/尺度坏了
# （如 adj_factor 倒挂导致日线偏低数倍），若照单成交会跨基准撮合、凭空造出假盈亏。
# 命中即拒绝该日「日线开盘」成交（改为纯现金、不建仓），并把标的+日期记进数据异常清单。
CROSS_BASIS_MAX_DEV = 0.20


def detect_cross_basis_mismatch(daily_bar: "Bar", m5_bars: list["Bar"]) -> float | None:
    """日线开盘价 vs 当日首个 5 分钟开盘价的相对偏差；无法判定返回 None。

    只用开盘价对开盘价（同为当日最早的可成交价），避免用日线 open 比 5 分钟 close
    引入正常日内波动。偏差 = |daily_open - m5_open| / m5_open。
    """
    if daily_bar is None or not m5_bars:
        return None
    daily_open = float(daily_bar.open or 0.0)
    m5_open = float(m5_bars[0].open or 0.0)
    if daily_open <= 0 or m5_open <= 0:
        return None
    return abs(daily_open - m5_open) / m5_open


def _normalize_fill_timestamp(fill: Fill, bar: Bar) -> None:
    """把「日线口径成交」的时间戳改写为开盘时刻 09:30:00。

    日线 bar 的统一时间戳是收盘 15:00:00（``domain.daily_close_timestamp``），
    走日线口径的建仓/加仓/清仓成交（NEXT_OPEN 开盘撮合）继承的是 bar 时间戳，
    界面上会显示成「15:00 成交」；这里按 bar 粒度改写为同日 09:30:00，与
    「次日开盘成交」的真实语义一致（按 timeframe 判定，不再按 0 点字符串匹配，
    避免误伤真实的 15:00 五分钟收盘 bar）。

    5 分钟成交不受影响：真实 5 分钟 bar 的时间戳是 09:35/15:00 等盘中时刻，保留原值。
    """
    if bar.timeframe == "daily":
        fill.timestamp = f"{bar.date}T09:30:00"


def repo_rate_for_date(date_str: str, config: StrategyConfig) -> float:
    """某交易日的逆回购年化收益率：以日期为种子在 [repo_yield_min, repo_yield_max] 取值。

    用 ``random.Random(f"repo:{date_str}")`` 做确定性随机——同一日期永远取到同一个
    rate，保证同一份回测报告重跑结果完全一致（可复现）。真实国债逆回购利率每天
    随资金面波动，这里用「日内均匀随机」模拟这种日间抖动，而不是固定值。
    """
    low = float(config.repo_yield_min)
    high = float(config.repo_yield_max)
    if high <= low:
        return low
    return random.Random(f"repo:{date_str}").uniform(low, high)


def apply_repo_income(account: BrokerAccount, config: StrategyConfig, date_str: str,
                      calendar_days: int = 1, notional: float | None = None) -> tuple[float, float]:
    """闲置资金逆回购：每个交易日盘后结算，返回 ``(净收益, 计提前闲置资金)``。

    闲置资金 ``idle = account.equity - account.market_value``（= 未被持仓占用的现金，
    含 ETF beta 腿未占用部分——market_value 已含 beta 市值）。仅当
    ``idle_cash_repo_enabled`` 且 ``idle > 0`` 时计提。

    **按自然日计息**（贴合真实国债逆回购）：``利息 = notional × rate × calendar_days / 365``。
    ``calendar_days`` 是本次计提覆盖的自然日数 = 本次交易日 − 上一个交易日（首日为 1）。
    周四做逆回购、下个交易日是周五 → 覆盖 1 天；周五做、下个交易日是周一 → 覆盖 3 天
    （把周末算进去）；节假日前最后一个交易日 → 覆盖整个假期。这样资金在非交易日也
    持续计息，与真实机制一致。

    **手续费**：真实约成交金额的 0.001%（10 万收 1 元、30 元封顶），从利息里扣除，
    ``净收益 = 利息 − 手续费``。``notional`` 是计息本金（首次交收日的闲置资金），
    缺省用当前 ``idle``。

    返回 ``(0.0, 0.0)`` 表示当日未计提（功能关闭 / 净收益 ≤ 0 / 无闲置资金）。调用方把
    income / idle / rate 写进 equity_curve 点（``repo_income`` / ``repo_rate`` /
    ``repo_idle``），供明细弹窗；``repo_idle`` 取**计提前**的闲置资金。
    """
    if not bool(getattr(config, "idle_cash_repo_enabled", False)):
        return 0.0, 0.0
    idle = money(float(account.equity) - float(account.market_value))
    if idle <= 0:
        return 0.0, 0.0
    days = max(1, int(calendar_days))
    rate = repo_rate_for_date(date_str, config)
    principal = float(notional) if notional is not None else idle
    gross = money(idle * rate * days / 365.0)
    if gross <= 0:
        return 0.0, 0.0
    # 手续费：成交金额 × 0.001%，1 元起、30 元封顶（真实规则）。
    fee = min(max(principal * 0.00001, 1.0), 30.0)
    income = money(gross - fee)
    if income <= 0:
        return 0.0, 0.0
    account.cash = money(account.cash + income)
    return income, idle

# 回测指数加载：start 前推的日历天缓冲，保证回测首日往前 ≥21 根（L0 ret20 + 策略大盘门）。
_INDEX_LOOKBACK_BUFFER_DAYS = 45
# 持仓标的日线加载：start 前推的日历天缓冲，保证回测首日往前 ≥250 根（52周高/ATR）。
# 与 max_rows 一起构成「覆盖整个回测区间」的窗口（长区间回测不能只取最近 260 根）。
_DAILY_LOOKBACK_BUFFER_DAYS = 420
_DAILY_WINDOW_MAX_ROWS = 2000

# 「T+1 可卖数量不足」属于隔夜单提交时点的瞬时限制（真实券商次日也会放行，
# 见 broker 的 NEXT_OPEN 次日口径），是交易执行细节而不是数据/近似口径，
# 不进报告顶部「数据与近似口径提醒」（个股与 ETF 一视同仁；拒绝仍记 SIGNAL 事件）。
_TRANSIENT_REJECT_MARKERS = ("T+1可卖数量不足",)


def _is_transient_reject(message: str | None) -> bool:
    text = str(message or "")
    return any(marker in text for marker in _TRANSIENT_REJECT_MARKERS)


# 年化收益率「买入持有」三基准的指数代码：
# 1. 全仓沪深300；2. 全仓中证500；3. 半仓创业板指 + 半仓科创50（399006/000688）。
_BENCHMARK_INDEX_CODES = ("sh.000300", "sh.000905", "sz.399006", "sh.000688")


def _index_interval_return(bars: list[Bar], start: str, end: str) -> float | None:
    """区间 [start, end] 内指数收益：末根收盘 / 首根收盘 - 1；不足两根返回 None。

    只统计落在区间内的 bar（``start <= bar.date <= end``），避免把区间外的
    缓冲段（start 前推的 lookback 数据）算进收益基准。
    """
    window = [item for item in bars if start <= item.date <= end]
    if len(window) < 2 or window[0].close <= 0:
        return None
    return window[-1].close / window[0].close - 1


def compute_buy_hold_benchmarks(
    bars_by_code: dict[str, list[Bar]], timeline: list[str],
) -> list[dict[str, Any]]:
    """计算「买入持有」三基准收益，供年化收益率对比。

    1. 全仓沪深300（sh.000300）；
    2. 全仓中证500（sh.000905）；
    3. 半仓创业板指 + 半仓科创50 = 0.5×sz.399006 + 0.5×sh.000688。

    缺失指数数据（不足两根或首根收盘 <= 0）时对应基准降级为 ``0.0`` 占位，
    不抛错（旧报告 / 数据源缺该指数时优雅降级）。组合基准：一条腿缺失时该
    半仓按 0 收益（现金）处理，两条腿都缺失则 0.0。
    """
    if not timeline:
        return []
    start, end = timeline[0], timeline[-1]
    hs300 = _index_interval_return(bars_by_code.get("sh.000300", []), start, end)
    zz500 = _index_interval_return(bars_by_code.get("sh.000905", []), start, end)
    gem = _index_interval_return(bars_by_code.get("sz.399006", []), start, end)
    star = _index_interval_return(bars_by_code.get("sh.000688", []), start, end)
    composite = None
    if gem is not None or star is not None:
        composite = 0.5 * (gem or 0.0) + 0.5 * (star or 0.0)
    return [
        {"label": "沪深300", "symbol": "sh.000300",
         "return": hs300 if hs300 is not None else 0.0},
        {"label": "中证500", "symbol": "sh.000905",
         "return": zz500 if zz500 is not None else 0.0},
        {"label": "半仓创业板+半仓科创板", "symbol": "组合",
         "return": composite if composite is not None else 0.0},
    ]


def submit_split_requests(
    account: BrokerAccount, requests, timestamp: datetime,
    events: list[dict[str, Any]], warnings: list[str],
) -> None:
    """按板块单笔申报上限拆分策略委托后提交，并把每笔子单记入 SIGNAL 事件。

    策略层按「整笔持仓」生成清仓/止盈委托，但交易所对单笔市价申报有股数上限
    （创业板/科创板 5 万股）。这里统一拆分，回测与模拟盘自动策略共用同一口径。

    拒绝不再静默重复：同一拒绝原因只记一次 warning。历史 bug——176,200 股整笔
    卖出超创业板 5 万股上限，每根 K 线重发一次，单份报告刷出 2.4 万条相同拒绝。
    """
    for request in requests:
        if request.quantity <= 0:
            continue
        for order in account.submit_split(request, timestamp):
            events.append({
                "date": timestamp.isoformat(), "type": "SIGNAL", "order_id": order.id,
                "symbol": order.symbol, "side": order.side, "purpose": order.purpose,
                "quantity": order.quantity, "reason": order.reason, "status": order.status,
                "execution_mode": order.execution_mode,
            })
            if order.status == "REJECTED" and not _is_transient_reject(order.message):
                message = f"[委托被拒] {order.symbol} {order.side} {order.quantity}股：{order.message}"
                if message not in warnings:
                    warnings.append(message)

# 选股 warnings 分两类（整合进换票轨迹，见 _screen）：
# - 全局口径声明：整轮回测不变的口径/数据边界（做T粒度、财务深筛关闭、数据源覆盖盲区），
#   只需在报告顶部提示一次，去重后进 report.warnings。
# - 逐轮决策日志：每次选股「当天为什么这么决策」的动态结果（大盘门开关、有无候选、
#   深度超跌旁路几只），必须挂在对应选股日的轨迹项上，否则平铺成一串无时间戳的行、
#   无法对应到具体哪一轮。这类不再进全局 warnings。
_GLOBAL_WARNING_MARKERS = (
    "enable_fundamental_veto",   # 财务深筛关闭（防未来数据口径）
    "财务深筛已关闭",             # L4 不否决的口径重申
    "数据源未覆盖",               # 非标审计/资金占用等盲区需人工复核
    "漏斗轮动回测启用",           # 5分钟做T / 日线降级 口径
    "漏斗轮动回测为日线口径",
)


def monthly_breakdown(
    equity_curve: list[dict[str, Any]], initial_cash: float,
    withdrawals: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """按自然月汇总账户盈亏，供回测报告「每月盈亏」面板。

    口径（与 performance_metrics 的净值口径一致，含未实现盈亏与手续费）：
    - ``pnl``：当月最后一个交易日权益 - 上月最后一个交易日权益（首月以初始资金为基期），
      再加回当月出金金额（提现会真实扣减权益，但仍是账户赚到的钱），
      即「当月真实盈亏（含出金）」，不把换仓当外部现金流；
    - ``return_rate``：``pnl / 基期权益``；
    - ``trading_days``：当月实际回测交易日数（净值曲线点数）；
    - ``max_drawdown``：当月内从峰值（峰值基期取进入当月时的权益）起的最大回撤，正数；
    - ``cumulative_return``：当月末权益（含截至当月末的累计出金）/ 初始资金 - 1。

    净值曲线按日期升序，顺序扫描天然按月切分；空曲线返回空列表（不抛错，
    供 ``performance_metrics([])`` 之外的读路径兜底）。
    """
    if not equity_curve:
        return []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in equity_curve:
        month = str(item.get("date") or "")[:7]
        if len(month) == 7 and month[4] == "-":
            buckets.setdefault(month, []).append(item)
    # 按月汇总出金：提现真实扣减 equity，但资金已落袋，应计入当月盈亏与累计收益，
    # 避免「盈利出金后统计显示为亏损」的口径偏差（统计数据层面把盈利出金金额考虑上）。
    month_withdrawn: dict[str, float] = {}
    for w in withdrawals or []:
        month = str(w.get("date") or "")[:7]
        if len(month) == 7 and month[4] == "-":
            month_withdrawn[month] = month_withdrawn.get(month, 0.0) + float(w.get("amount", 0.0) or 0.0)
    base_cash = float(initial_cash)
    previous_equity = base_cash
    cumulative_withdrawn = 0.0
    result: list[dict[str, Any]] = []
    for month in sorted(buckets):
        points = buckets[month]
        end_equity = float(points[-1]["equity"])
        month_out = month_withdrawn.get(month, 0.0)
        cumulative_withdrawn += month_out
        pnl = (end_equity - previous_equity) + month_out
        peak = previous_equity
        month_drawdown = 0.0
        for point in points:
            equity = float(point["equity"])
            peak = max(peak, equity)
            if peak > 0:
                month_drawdown = max(month_drawdown, 1 - equity / peak)
        result.append({
            "month": month,
            "start_equity": money(previous_equity),
            "end_equity": money(end_equity),
            "pnl": money(pnl),
            "return_rate": pnl / previous_equity if previous_equity > 0 else 0.0,
            "trading_days": len(points),
            "max_drawdown": month_drawdown,
            "cumulative_return": (end_equity + cumulative_withdrawn) / base_cash - 1
                if base_cash > 0 else 0.0,
            # 闲置资金逆回购当月累计收益（仅开启时 > 0；旧报告无 repo_income 键时为 0）。
            "repo_income": money(sum(float(point.get("repo_income") or 0.0) for point in points)),
        })
        previous_equity = end_equity
    return result


def xirr_annualized(
    cashflows: list[tuple[str, float]], *, lower: float = -0.9999, upper: float = 10.0,
) -> float | None:
    """资金加权年化收益率（XIRR）：让所有现金流按时间折现后净现值为 0 的年化利率。

    与 ``annualized_return``（期初期末两点的时间加权口径）互补：XIRR 把中途的
    盈利提现（真实资金离场）也当成现金流，反映「这笔钱实际什么时候进出」，对
    有出金的账户更贴近真实回报。口径：投入为负（-initial_cash），出金与期末权益
    为正（出金虽离开账户但属赚到的钱回流）。期末那一笔必须是「尚未提走的剩余
    权益」（逐笔提现已按日期单独入流时），否则同一笔提现会在期末现金流里被再计
    一次——具体口径由 ``performance_metrics`` 负责组装。

    解法用二分法（不依赖 scipy，符号变化时必然收敛）：NPV 对 r 单调递减，
    ``[lower, upper]`` 两端 NPV 异号则必有唯一根；无符号变化（全正/全负现金流）
    返回 None 让前端优雅降级。现金流日期不足两条同样返回 None。
    """
    points: list[tuple[datetime, float]] = []
    for raw_date, amount in cashflows:
        amount = float(amount)
        if not amount:
            continue
        try:
            day = datetime.fromisoformat(str(raw_date)[:10])
        except ValueError:
            continue
        points.append((day, amount))
    if len(points) < 2:
        return None
    t0 = min(day for day, _ in points)
    flows = [((day - t0).days / 365.0, amount) for day, amount in points]

    def npv(rate: float) -> float:
        return sum(amount / (1.0 + rate) ** years for years, amount in flows)

    lo, hi = lower, upper
    npv_lo, npv_hi = npv(lo), npv(hi)
    if npv_lo * npv_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        npv_mid = npv(mid)
        if abs(npv_mid) < 1e-9:
            return mid
        if npv_lo * npv_mid <= 0:
            hi, npv_hi = mid, npv_mid
        else:
            lo, npv_lo = mid, npv_mid
    return (lo + hi) / 2


# 回撤深度分桶上限（小数口径）：水下日按「1 - equity/peak」落进 ≤2% / 2–5% /
# 5–10% / >10% 四档。低回撤策略「水下占比」高但多为浅水下，单看占比易误读为
# 「长期深套」，这里把水下天数按深度拆开，供前端并列展示。
DRAWDOWN_DEPTH_BUCKETS: tuple[tuple[str, float], ...] = (
    ("lte_2pct", 0.02), ("2_to_5pct", 0.05), ("5_to_10pct", 0.10),
)


def _empty_depth_distribution() -> dict[str, dict[str, float]]:
    """回撤深度分桶的空骨架（含 gt_10pct 兜底档）。"""
    dist: dict[str, dict[str, float]] = {}
    for key, _ in DRAWDOWN_DEPTH_BUCKETS:
        dist[key] = {"days": 0, "pct_of_underwater": 0.0, "pct_of_trading": 0.0}
    dist["gt_10pct"] = {"days": 0, "pct_of_underwater": 0.0, "pct_of_trading": 0.0}
    return dist


def underwater_stats(equity_curve: list[dict[str, Any]]) -> dict[str, Any]:
    """净值曲线水下时长：从峰值回落到收复的全部区间统计。

    - ``longest_underwater_days``：最长连续水下交易日数（equity 严格低于此前峰值）；
    - ``longest_underwater_calendar_days``：同一段水下区间跨越的日历天数；
    - ``longest_underwater_start`` / ``longest_underwater_end``：该区间起止日期；
    - ``underwater_days`` / ``underwater_ratio``：水下交易日数与占比；
    - ``currently_underwater`` / ``current_drawdown_days``：当前是否仍处水下及已持续天数；
    - ``drawdown_depth_distribution``：水下日按回撤深度（≤2% / 2–5% / 5–10% / >10%）
      的天数拆分，各档给出 ``days``、占水下日的比例 ``pct_of_underwater``、占全部
      交易日的比例 ``pct_of_trading``——把「水下占比高」到底是浅晃还是深套讲清楚。

    逐日比对「此前峰值」（含当日），equity < 峰值即记为水下一天；空曲线返回全 0。
    """
    if not equity_curve:
        return {
            "longest_underwater_days": 0, "longest_underwater_calendar_days": 0,
            "longest_underwater_start": None, "longest_underwater_end": None,
            "underwater_days": 0, "underwater_ratio": 0.0,
            "currently_underwater": False, "current_drawdown_days": 0,
            "drawdown_depth_distribution": _empty_depth_distribution(),
        }
    peak = float(equity_curve[0]["equity"])
    longest = current = total = 0
    longest_start: str | None = None
    longest_end: str | None = None
    current_start: str | None = None
    depth_days = {key: 0 for key, _ in DRAWDOWN_DEPTH_BUCKETS}
    depth_days["gt_10pct"] = 0
    for item in equity_curve:
        equity = float(item["equity"])
        day = str(item.get("date") or "")
        if equity >= peak:
            # 收复峰值（或创新高）：一段水下区间在此结束。
            if current > longest:
                longest, longest_start, longest_end = current, current_start, day
            current = 0
            current_start = None
            peak = max(peak, equity)
            continue
        if current == 0:
            current_start = day
        current += 1
        total += 1
        # 按当日回撤深度归档：depth = (peak - equity) / peak（peak>0，因 equity<peak）。
        # 用减法后再相除，而非 1 - equity/peak——后者在边界值（如 0.95/0.90）上会因
        # 浮点抵消误差产生 0.05000...044，把刚好 5%/10% 的深度错归到下一档。
        depth = (peak - equity) / peak if peak > 0 else 0.0
        for key, upper in DRAWDOWN_DEPTH_BUCKETS:
            if depth <= upper:
                depth_days[key] += 1
                break
        else:
            depth_days["gt_10pct"] += 1
    if current > longest:
        longest, longest_start, longest_end = current, current_start, str(equity_curve[-1].get("date") or "")
    calendar = 0
    if longest and longest_start and longest_end:
        try:
            calendar = max(0, (
                datetime.fromisoformat(longest_end[:10]) - datetime.fromisoformat(longest_start[:10])
            ).days)
        except ValueError:
            calendar = 0
    n = len(equity_curve)
    distribution: dict[str, dict[str, float]] = {}
    for key, _ in DRAWDOWN_DEPTH_BUCKETS:
        days = depth_days[key]
        distribution[key] = {
            "days": days,
            "pct_of_underwater": days / total if total else 0.0,
            "pct_of_trading": days / n if n else 0.0,
        }
    gt = depth_days["gt_10pct"]
    distribution["gt_10pct"] = {
        "days": gt,
        "pct_of_underwater": gt / total if total else 0.0,
        "pct_of_trading": gt / n if n else 0.0,
    }
    return {
        "longest_underwater_days": longest,
        "longest_underwater_calendar_days": calendar,
        "longest_underwater_start": longest_start,
        "longest_underwater_end": longest_end,
        "underwater_days": total,
        "underwater_ratio": total / n,
        "currently_underwater": current > 0,
        "current_drawdown_days": current,
        "drawdown_depth_distribution": distribution,
    }


def cashflow_adjusted_series(
    equity_curve: list[dict[str, Any]], withdrawals: list[dict[str, Any]] | None,
) -> tuple[list[float], list[float]]:
    """把提现视为外部现金流，重建「时间加权」口径的调整后权益序列与日收益序列。

    报告口径（``performance_metrics`` 现有字段）把提现当亏损记在净值曲线上：
    每笔盈利提现直接扣 cash → equity 形成负台阶，于是提现日的日收益、波动、
    maxDD、水下时长都被系统性污染（提现越多，Sharpe 越被压低）。

    这里重建 TWR（Time-Weighted Return）口径：
    - ``adjusted[t] = equity[t] + Σ(截至 t 的提现额)``：把已落袋的提现加回，
      得到「若无提现、利润全部留在账户」的复利净值；
    - ``returns[t] = adjusted[t] / adjusted[t-1] - 1``：把提现日不再记成亏损。

    与 ``annualized_return``（名义加回口径）和 ``xirr_annualized``（资金加权口径）
    互补：TWR 反映「策略本身的风险收益比」，XIRR 反映「这笔钱实际什么时候进出」。
    返回 ``(adjusted_equities, daily_returns)``，长度与 equity_curve 一致（首日收益为 0）。
    """
    wd_by_date: dict[str, float] = {}
    for w in withdrawals or []:
        day = str(w.get("date") or "")[:10]
        amount = float(w.get("amount", 0.0) or 0.0)
        if day and amount:
            wd_by_date[day] = wd_by_date.get(day, 0.0) + amount
    adjusted: list[float] = []
    cum = 0.0
    for item in equity_curve:
        day = str(item.get("date") or "")[:10]
        cum += wd_by_date.get(day, 0.0)
        adjusted.append(float(item["equity"]) + cum)
    returns: list[float] = [0.0]
    for previous, current in zip(adjusted, adjusted[1:]):
        returns.append(current / previous - 1 if previous > 0 else 0.0)
    return adjusted, returns


def cashflow_adjusted_curve(
    equity_curve: list[dict[str, Any]], adjusted_equities: list[float],
) -> list[dict[str, Any]]:
    """把调整后权益序列拼回一条带日期的曲线（供水下统计等按行取 equity/date）。

    复用原始 equity_curve 的所有字段（date/cash/market_value…），只把 ``equity``
    换成 TWR 口径的调整后权益——提现日的负台阶被抹平，水下时长不再被提现污染。
    """
    return [{**item, "equity": adj} for item, adj in zip(equity_curve, adjusted_equities)]


def rolling_3y_returns(
    equity_curve: list[dict[str, Any]],
    withdrawals: list[dict[str, Any]] | None = None,
    years: int = 3,
) -> list[dict[str, Any]]:
    """滚动 N 年收益率序列（默认 3 年，TWR 口径），纯函数、可离线派生。

    口径（与 ``cashflow_adjusted_series`` 同一套 TWR，铁律 1 单一真相源）：
    - 权益用 ``cashflow_adjusted_series`` 重建的调整后净值（提现加回，抹平负台阶），
      不能用原始 ``equity``——提现会把滚动收益系统性压低（实测有报告差近 20pct）；
    - 每个交易日 t 的滚动收益 = nav(t) / nav(t−N 年最近交易日) − 1；起点按**自然年**
      回溯（``date.replace(year=year-N)``，02-29 回退 02-28），取不晚于目标日的最后一个
      交易日（bisect 右插），不是固定 252×N 个交易日——自然年口径与年化收益一致；
    - 起点早于曲线首日（窗口不足 N 年）的交易日不产出点；起点净值 ≤0 也跳过（防除零）；
    - 返回按日期升序，每点 ``{date, start_date, return_rate}``：``date`` 为窗口结束日，
      ``start_date`` 为实际起点交易日，``return_rate`` 为小数（如 0.45 = +45%）。

    空曲线 / 全窗口不足 N 年时返回空列表，不抛错。回测与列表摘要共用本函数，
    避免两处各算一遍口径漂移。
    """
    if not equity_curve or years <= 0:
        return []
    # 按日期升序，防御上游乱序；归一化到 YYYY-MM-DD（ISO datetime 兼容）。
    points = sorted(equity_curve, key=lambda p: str(p.get("date") or "")[:10])
    dates = [str(p.get("date") or "")[:10] for p in points]
    adjusted, _ = cashflow_adjusted_series(points, withdrawals)
    result: list[dict[str, Any]] = []
    for i, end_day in enumerate(dates):
        try:
            end_date = datetime.strptime(end_day, "%Y-%m-%d").date()
        except ValueError:
            continue  # 非法日期（空串 / 非 ISO）：跳过
        target_year = end_date.year - years
        try:
            target = end_date.replace(year=target_year)
        except ValueError:
            # 02-29 回退到目标非闰年的 02-28，而非丢弃整个窗口。
            target = end_date.replace(year=target_year, day=28)
        target_iso = target.isoformat()
        # 取不晚于目标日的最后一个交易日作为起点。
        j = bisect_right(dates, target_iso) - 1
        if j < 0 or j >= i or adjusted[j] <= 0:
            continue
        result.append({
            "date": end_day,
            "start_date": dates[j],
            "return_rate": adjusted[i] / adjusted[j] - 1,
        })
    return result


def cashflow_adjusted_metrics(
    equity_curve: list[dict[str, Any]], initial_cash: float,
    withdrawals: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[float]]:
    """TWR 口径的风险收益指标块：年化/波动/Sharpe/maxDD/Calmar/水下统计。

    与 ``performance_metrics`` 顶层字段（提现当亏损的「账户体验」口径）并列，
    供前端并列展示、让用户自行选择评估口径。旧报告可离线重算（用 equity_curve +
    withdrawals 即可），不需要重跑回测。

    返回 ``(指标块, adjusted_equities)``：后者即「把已落袋提现加回」的逐日权益序列，
    与 ``equity_curve`` 逐点对应，供调用方直接派生曲线字段（``equity_incl_withdrawal``），
    免得多算一遍 ``cashflow_adjusted_series``。
    """
    adjusted, returns = cashflow_adjusted_series(equity_curve, withdrawals)
    nav_returns = returns[1:] if returns else []
    volatility = stdev(nav_returns) * math.sqrt(252) if len(nav_returns) >= 2 else 0.0
    sharpe = (
        mean(nav_returns) / stdev(nav_returns) * math.sqrt(252)
        if len(nav_returns) >= 2 and stdev(nav_returns) > 0 else 0.0
    )
    # maxDD 直接在调整后权益序列上算（峰值/谷底都含加回的提现）。
    peak = adjusted[0] if adjusted else 0.0
    max_drawdown = 0.0
    for equity in adjusted:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, 1 - equity / peak)
    # TWR 累计收益 + 日历年化：与 annualized_return 的 elapsed_days/365 口径一致，
    # 但分母换成「首日调整后权益」（含已加回的提现），避免把提现当期末一次性收益。
    if adjusted and adjusted[0] > 0:
        twr_total_return = adjusted[-1] / adjusted[0] - 1
        start = datetime.fromisoformat(str(equity_curve[0]["date"])).date()
        end = datetime.fromisoformat(str(equity_curve[-1]["date"])).date()
        elapsed_days = max(1, (end - start).days)
        annualized = (
            (adjusted[-1] / adjusted[0]) ** (365 / elapsed_days) - 1
            if adjusted[-1] > 0 else -1.0
        )
    else:
        twr_total_return = 0.0
        annualized = 0.0
    calmar = annualized / max_drawdown if max_drawdown > 0 else 0.0
    # 水下统计按调整后权益重算：复用同一构造，把提现台阶替换为调整后权益。
    underwater = underwater_stats(cashflow_adjusted_curve(equity_curve, adjusted))
    return {
        "annualized_return": annualized,
        "total_return": twr_total_return,
        "volatility": volatility,
        "sharpe_ratio": sharpe,
        "max_drawdown": max_drawdown,
        "calmar_ratio": calmar,
        "underwater": underwater,
    }, adjusted


def exposure_breakdown(equity_curve: list[dict[str, Any]]) -> dict[str, float | None]:
    """敞口拆分：总敞口 / 个股敞口 / ETF beta 敞口（主腿 + 补位）/ 空仓与持有天数占比。

    逐日 ``市值/权益`` 的算术平均（收盘、盘后逆回购计息后口径）。
    - ``exposure_total`` = mean(market_value / equity)
    - ``exposure_stock`` = mean(max(0, market_value - beta_value) / equity)
    - ``exposure_beta`` = mean(beta_value / equity)，含主腿与补位 ETF
    - ``exposure_beta_primary`` / ``exposure_beta_defensive``：按每日分腿字段精确拆分；
      旧报告无分腿字段时返回 ``None``（由读取端点按 beta_symbol 近似补齐）。
    - ``beta_holding_ratio`` / ``beta_primary_holding_ratio``：持有 beta 腿 / 主腿的
      交易日占比（解释「平均敞口 = 持有天数占比 × 持仓日均」）。
    """
    empty: dict[str, float | None] = {
        "exposure_total": 0.0, "exposure_stock": 0.0, "exposure_beta": 0.0,
        "exposure_beta_primary": None, "exposure_beta_defensive": None,
        "idle_ratio": 0.0, "beta_holding_ratio": None, "beta_primary_holding_ratio": None,
    }
    if not equity_curve:
        return empty
    has_primary = any("beta_primary_value" in item for item in equity_curve)
    has_defensive = any("beta_defensive_value" in item for item in equity_curve)
    has_beta_marker = any(("beta_qty" in item or "beta_value" in item) for item in equity_curve)
    total: list[float] = []
    stock: list[float] = []
    beta: list[float] = []
    primary: list[float] = []
    defensive: list[float] = []
    idle = 0
    beta_days = 0
    primary_days = 0
    for item in equity_curve:
        equity = float(item["equity"]) or 0.0
        beta_qty = float(item.get("beta_qty") or 0.0)
        beta_value = float(item.get("beta_value") or 0.0)
        if beta_qty > 0 or beta_value > 0:
            beta_days += 1
        if float(item.get("beta_primary_value") or 0.0) > 0:
            primary_days += 1
        if equity <= 0:
            total.append(0.0)
            stock.append(0.0)
            beta.append(0.0)
            primary.append(0.0)
            defensive.append(0.0)
            idle += 1
            continue
        market_value = float(item.get("market_value") or 0.0)
        total.append(market_value / equity)
        stock.append(max(0.0, market_value - beta_value) / equity)
        beta.append(beta_value / equity)
        primary.append(float(item.get("beta_primary_value") or 0.0) / equity)
        defensive.append(float(item.get("beta_defensive_value") or 0.0) / equity)
        if market_value <= 0:
            idle += 1
    n = len(equity_curve)
    return {
        "exposure_total": mean(total),
        "exposure_stock": mean(stock),
        "exposure_beta": mean(beta),
        "exposure_beta_primary": mean(primary) if has_primary else None,
        "exposure_beta_defensive": mean(defensive) if has_defensive else None,
        "idle_ratio": idle / n,
        "beta_holding_ratio": beta_days / n if has_beta_marker else None,
        "beta_primary_holding_ratio": primary_days / n if has_primary else None,
    }


def performance_metrics(
    equity_curve: list[dict[str, Any]], initial_cash: float,
    rounds: list[dict[str, Any]], trades: list[dict[str, Any]],
    total_fees: float, t_net_profit: float, max_invested: float,
    max_float_loss: float, buy_hold_return: float,
    total_withdrawn: float = 0.0, withdrawn_count: int = 0,
    withdrawals: list[dict[str, Any]] | None = None,
    buy_hold_benchmarks: list[dict[str, Any]] | None = None,
    reverse_t_net_profit: float = 0.0,
) -> dict[str, Any]:
    if not equity_curve:
        raise ValueError("净值曲线为空")
    equities = [float(item["equity"]) for item in equity_curve]
    final_equity = equities[-1]
    # 盈利出金金额：提现明细里「以盈利为基准」（period_profit > 0）的提取额。
    # 提现会真实扣减 equity，但资金已落袋，仍是账户赚到的钱——统计口径要加回来，
    # 否则「盈利出金后净利/收益被低估、甚至显示亏损」。
    if withdrawals:
        profit_withdrawn = sum(
            float(w.get("amount", 0.0) or 0.0) for w in withdrawals
            if float(w.get("period_profit", 0.0) or 0.0) > 0
        )
        if not total_withdrawn:
            total_withdrawn = sum(float(w.get("amount", 0.0) or 0.0) for w in withdrawals)
            withdrawn_count = len(withdrawals)
    else:
        # 未传提现明细时，按「全部出金视为盈利出金」兜底（默认配置下提现仅来自盈利）。
        profit_withdrawn = total_withdrawn
    adjusted_final = final_equity + profit_withdrawn
    net_profit = money(adjusted_final - initial_cash)
    total_return = adjusted_final / initial_cash - 1
    start = datetime.fromisoformat(str(equity_curve[0]["date"])).date()
    end = datetime.fromisoformat(str(equity_curve[-1]["date"])).date()
    elapsed_days = max(1, (end - start).days)
    annualized = (adjusted_final / initial_cash) ** (365 / elapsed_days) - 1 if adjusted_final > 0 else -1.0
    returns = [current / previous - 1 for previous, current in zip(equities, equities[1:]) if previous > 0]
    volatility = stdev(returns) * math.sqrt(252) if len(returns) >= 2 else 0.0
    sharpe = mean(returns) / stdev(returns) * math.sqrt(252) if len(returns) >= 2 and stdev(returns) > 0 else 0.0
    peak = equities[0]
    max_drawdown = 0.0
    for item, equity in zip(equity_curve, equities):
        peak = max(peak, equity)
        drawdown = equity / peak - 1 if peak else 0.0
        item["drawdown"] = drawdown
        max_drawdown = max(max_drawdown, -drawdown)
    calmar = annualized / max_drawdown if max_drawdown > 0 else 0.0
    closed = [item for item in rounds if item["status"] == "CLOSED"]
    wins = [item for item in closed if item["pnl"] > 0]
    losses = [item for item in closed if item["pnl"] < 0]
    gross_profit = sum(item["pnl"] for item in wins)
    gross_loss = -sum(item["pnl"] for item in losses)
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
    # 选股胜率：用轮次的「个股腿」盈亏（stock_pnl，已剔除 ETF beta 腿）判胜负，
    # 与顶层 win_rate（用 pnl，含 ETF）并列。ETF beta 腿跨轮独立持有，其盯市盈亏会被
    # 记进轮次 pnl，导致「选股选错但 ETF 顺手抬成胜」的误判——选股胜率把这条干扰剥掉。
    # 旧报告轮次缺 stock_pnl 时降级为 None（前端隐藏），不参与分母。
    stock_closed = [item for item in closed if item.get("stock_pnl") is not None]
    stock_wins = [item for item in stock_closed if float(item["stock_pnl"]) > 0]
    stock_win_rate = (
        len(stock_wins) / len(stock_closed) if stock_closed else None
    )
    exposure = mean(
        item["market_value"] / item["equity"] if item["equity"] else 0.0
        for item in equity_curve
    )
    # 资金加权年化（XIRR）：把盈利出金当成回流现金流，与时间加权 annualized 互补。
    # 期末现金流口径必须与「逐笔提现」互补、不能重复计入同一笔钱：
    # - 有逐笔提现明细（withdrawals 非空）：提现已按提现日作为正现金流逐笔入流，
    #   期末只计剩余权益 final_equity。若期末用 adjusted_final（= final_equity +
    #   profit_withdrawn，已把提现加回），同一笔提现会被计两次，XIRR 偏高。
    # - 无逐笔明细但 total_withdrawn > 0：无法按日期入流，只能把提现并入期末，
    #   用 adjusted_final 兜底，避免提现直接丢失；此时没有逐笔正现金流，不会重复。
    if withdrawals:
        xirr_final = final_equity
    else:
        xirr_final = adjusted_final
    xirr_flows: list[tuple[str, float]] = [(str(equity_curve[0]["date"]), -float(initial_cash))]
    for withdrawal in withdrawals or []:
        amount = float(withdrawal.get("amount", 0.0) or 0.0)
        if amount:
            xirr_flows.append((str(withdrawal.get("date") or ""), amount))
    xirr_flows.append((str(equity_curve[-1]["date"]), xirr_final))
    xirr = xirr_annualized(xirr_flows)
    # 现金流调整（TWR）口径：把提现视为外部现金流而非亏损，重建日收益/波动/Sharpe/
    # maxDD/Calmar/水下。与顶层字段（账户体验口径）并列输出，供前端并列展示。
    # 旧报告可离线重算（只需 equity_curve + withdrawals），不需重跑回测。
    cashflow_adjusted, adjusted_equities = cashflow_adjusted_metrics(
        equity_curve, initial_cash, withdrawals,
    )
    # 逐点派生「含出金」权益：原始 equity 已扣掉提现已落袋的钱（提现日是负台阶），
    # 这里把「截至当日的累计提现」加回，与 TWR 口径同源。复用上方同一次
    # ``cashflow_adjusted_series`` 的结果，不再另写累加逻辑（铁律 1：口径收敛在共用逻辑）。
    for item, equity_incl in zip(equity_curve, adjusted_equities):
        item["equity_incl_withdrawal"] = equity_incl
    # 敞口拆分：总敞口含 ETF beta 仓；个股/ETF 分项 + 完全空仓占比，避免误读
    # 「exposure 23% = 个股只用 23%」。
    exposure_parts = exposure_breakdown(equity_curve)
    # 顶层水下时长改用现金流调整（TWR）后的曲线：提现日在原始 equity 曲线上是负台阶，
    # 会被误判为「水下一天」。与下方 cashflow_adjusted 块复用同一次 underwater 计算，
    # 保证两个口径一致（不再算两遍）。顶层口径即用户看到的「当前水下/最长水下」。
    underwater = cashflow_adjusted["underwater"]
    # 注意区分：逐行写回 equity_curve 的 item["drawdown"]（上方 L~491）保持**原始口径**，
    # 供前端画原始净值曲线的回撤着色，不受提现调整影响；只有 underwater 块换成了调整口径。
    # 稳健性版本：同时剔除「最大 3 笔盈利」与「最大 3 笔亏损」轮次后重算，看收益
    # 是否靠少数极端项（无论是暴赚还是巨亏）撑起/拖累——双向剔比单向剔盈利更完整。
    monthly_list = monthly_breakdown(equity_curve, initial_cash, withdrawals)
    # 闲置资金逆回购总收益（Σ equity_curve.repo_income）：仅开启逆回购时有值，
    # 自然已含在权益里，这里单独给出供「总收益」块展示构成。
    repo_income_total = money(sum(float(item.get("repo_income") or 0.0) for item in equity_curve))
    top3_win_pnl = sum(item["pnl"] for item in sorted(wins, key=lambda row: row["pnl"], reverse=True)[:3])
    top3_loss_pnl = sum(item["pnl"] for item in sorted(losses, key=lambda row: row["pnl"])[:3])
    robust_net_profit = net_profit - top3_win_pnl - top3_loss_pnl  # top3_loss 为负，减负＝加回最伤亏损
    robust_total_return = (initial_cash + robust_net_profit) / initial_cash - 1 if initial_cash > 0 else 0.0
    robust_annualized = (
        (initial_cash + robust_net_profit) / initial_cash
    ) ** (365 / elapsed_days) - 1 if initial_cash > 0 and initial_cash + robust_net_profit > 0 else -1.0
    return {
        "initial_cash": money(initial_cash), "final_equity": money(final_equity),
        "net_profit": net_profit, "total_return": total_return,
        "annualized_return": annualized, "max_drawdown": max_drawdown,
        "sharpe_ratio": sharpe, "volatility": volatility, "calmar_ratio": calmar,
        "win_rate": len(wins) / len(closed) if closed else 0.0,
        # 选股胜率：剔 ETF 腿后的纯选股胜负（旧报告轮次缺 stock_pnl 时为 None，前端隐藏）。
        "stock_win_rate": stock_win_rate,
        "profit_factor": profit_factor, "total_rounds": len(rounds),
        "closed_rounds": len(closed), "total_trades": len(trades),
        "total_fees": money(total_fees), "t_net_profit": money(t_net_profit),
        "repo_income_total": repo_income_total,
        # t_trade_count 含逆T（RT）：t_net_profit/t_trade_count 是统一「做T净贡献」口径。
        "t_trade_count": sum(1 for item in trades if item["purpose"] in ("T", "RT")),
        # 逆T归因：单独列出（是上面 t_* 的逆T子集，不额外计入权益，避免双重计算）。
        "reverse_t_trade_count": sum(1 for item in trades if item["purpose"] == "RT"),
        "reverse_t_net_profit": money(reverse_t_net_profit),
        "total_withdrawn": money(total_withdrawn), "withdrawn_count": withdrawn_count,
        "profit_withdrawn": money(profit_withdrawn),
        "max_invested": money(max_invested), "exposure": exposure,
        "exposure_total": exposure_parts["exposure_total"],
        "exposure_stock": exposure_parts["exposure_stock"],
        "exposure_beta": exposure_parts["exposure_beta"],
        "exposure_beta_primary": exposure_parts["exposure_beta_primary"],
        "exposure_beta_defensive": exposure_parts["exposure_beta_defensive"],
        "idle_ratio": exposure_parts["idle_ratio"],
        "beta_holding_ratio": exposure_parts["beta_holding_ratio"],
        "beta_primary_holding_ratio": exposure_parts["beta_primary_holding_ratio"],
        "max_float_loss": money(max_float_loss), "buy_hold_return": buy_hold_return,
        "buy_hold_benchmarks": buy_hold_benchmarks or [],
        "monthly": monthly_list,
        # 资金加权年化（XIRR）：出金当成回流现金流，与时间加权 annualized 互补；
        # 有逐笔提现明细时期末用剩余权益 final_equity（提现不重复计），无明细时
        # 用 adjusted_final 兜底。无符号变化的现金流（从未出金且亏损）返回 None，
        # 前端降级隐藏。
        "xirr_annualized": xirr,
        # 稳健性版本：同时剔除「最大 3 笔盈利」+「最大 3 笔亏损」轮次后的净利/收益/年化，
        # 用于判断收益是否靠少数极端项撑起/拖累（``*_excluded`` 记被剔除的金额）。
        "robustness": {
            "excluded_top3_win_pnl": money(top3_win_pnl),
            "excluded_top3_loss_pnl": money(top3_loss_pnl),
            "net_profit": money(robust_net_profit),
            "total_return": robust_total_return,
            "annualized_return": robust_annualized,
        },
        # 净值曲线水下时长：最长连续水下区间 + 水下交易日占比 + 当前是否仍处水下。
        "underwater": underwater,
        # 现金流调整（TWR）口径指标块：把提现当外部现金流而非亏损，重建
        # annualized/total/volatility/sharpe/max_drawdown/calmar/underwater。
        # 与顶层同名字段并列输出（顶层是「提现当亏损」的账户体验口径），
        # 让用户自选评估口径；旧报告可用 equity_curve + withdrawals 离线重算。
        "cashflow_adjusted": cashflow_adjusted,
    }


# -- 轮次盈亏分腿（个股腿 / ETF beta 腿 / 轮内提现 / 轮内逆回购） --------------
# 口径（已用报告 6ceb50df 的 R001 与成交明细互相验证；6e650042 的 R001/R002 验证
# 逆回购项；E63 的 R015 验证建仓日 ETF 建仓的时点口径）：
#   rounds[].pnl = stock_pnl + beta_pnl - withdraw_in_round + repo_in_round
# rounds[].pnl 是「轮内权益变化」，混合了个股腿真实盈亏、ETF beta 腿盈亏（含未实现）、
# 轮内提现与轮内闲置资金逆回购利息。ETF 腿用「资本账户法」计算：
#   beta_pnl = beta_value_end - beta_value_start
#              - Σ(买入金额 + 买入费用) + Σ(卖出金额 - 卖出费用)
# **时点对齐（关键）**：``start_equity`` 是首笔个股买入成交后的权益，已含建仓日
# 09:30 的 ETF 持仓市值。因此 ``beta_value_start`` 必须取**建仓日当日收盘** ETF
# 市值（不是前一交易日），且建仓日当天的 ETF 成交不再计入 Σ 现金流，否则重复扣减、
# 把建仓日 ETF 日内盈亏误记到个股腿残差（E63/R015 曾虚高 36,456.86）。
# 个股腿用恒等式取残差，并把轮内逆回购利息单剔出去（那是账户闲置资金利息，
# 不属于个股也不属于 ETF 腿）：
#   stock_pnl = pnl + withdraw_in_round - beta_pnl - repo_in_round
# R001（688012，2020-08-10~09-21）：pnl=-192112.33、轮内提现 0、ETF 腿=-30339.71
# → 个股腿 = -161772.62，与成交明细里的个股已实现盈亏完全一致。

#: 分腿口径版本。v2：beta 起点取建仓日当日收盘（对齐 start_equity）、建仓日 ETF 成交
#: 不重复计入现金流。v3：轮次盘中闭合（当日净值点尚未追加）时 beta_end 取**全部 beta
#: 腿市值合计**（与 equity_curve.beta_value 同口径）——修复 cash_parking 多补位 ETF
#: 同持时只按「活跃腿」估值、把其余腿市值误记成 ETF 亏损的问题。存量报告轮次无此标记
#: （或为 v2）→ 读时按 v3 重算，让历史报告也自动修正；已写 v3 的轮次幂等跳过。
PNL_SPLIT_VERSION = 3


def _beta_fill_cash_flows(
    beta_fills: list[Any] | None, start_date: str, end_date: str,
    *, include_start: bool = True,
) -> tuple[float, float]:
    """汇总轮次区间 ETF beta 腿的买入 / 卖出现金流。

    兼容两种成交形态：引擎的 ``Fill`` 对象（``account.trades``，带 purpose）与
    报告 ``data_info.beta.fills`` 的紧凑 dict（quantity/price/fee）。买入计
    「成交金额 + 费用」、卖出计「成交金额 - 费用」。默认区间左闭右闭
    ``[start_date, end_date]``：互斥模式下「选到个股换仓」的 ETF 卖出在轮次
    建仓日开盘成交，属于本轮 beta 腿的退出（兼容旧调用）。

    ``include_start=False`` 改为左开右闭 ``(start_date, end_date]``，供 beta_pnl
    分腿使用：建仓日 09:30 的 ETF 买入已含在 ``start_equity``（首笔个股买入后的
    权益）里，再计入现金流会重复扣减，虚增个股腿残差（见 ``decompose_round_pnl``）。
    """
    buy_total = 0.0
    sell_total = 0.0
    for fill in beta_fills or []:
        if isinstance(fill, dict):
            day = str(fill.get("date") or "")
            side = fill.get("side")
            amount = fill.get("amount")
            if amount is None:
                amount = float(fill.get("quantity") or 0.0) * float(fill.get("price") or 0.0)
            fee = fill.get("total_fee", fill.get("fee", 0.0)) or 0.0
        else:
            if getattr(fill, "purpose", None) != "BETA":
                continue
            day = str(getattr(fill, "timestamp", "") or "")[:10]
            side = getattr(fill, "side", None)
            amount = getattr(fill, "amount", 0.0)
            fee = getattr(fill, "total_fee", 0.0)
        if not day or day > end_date:
            continue
        if include_start and day < start_date:
            continue
        if not include_start and day <= start_date:
            continue
        amount = float(amount or 0.0)
        fee = float(fee or 0.0)
        if side == "BUY":
            buy_total += amount + fee
        elif side == "SELL":
            sell_total += amount - fee
    return money(buy_total), money(sell_total)


def beta_peak_capital(
    beta_fills: list[Any] | None, start_date: str, end_date: str,
    previous_day: str | None = None,
) -> float:
    """轮次区间内 ETF beta 腿的**峰值占用资金**（成本口径，与个股腿 ``permanent_cost`` 对齐）。

    轮次收益率分母必须含 ETF 腿自己的资金：否则 ETF 腿利润会被「个股腿-only」的分母
    放大（R006：ETF 赚 77 万 / 个股腿峰值 20 万 → 虚高到 401%）。这里从头回放 beta 成交
    维护成本账本（复用 ``add_position_buy_cost`` / ``allocate_ledger_on_sell``，与撮合是
    同一份实现，不复制第二套口径），峰值取 ``[previous_day or start_date, end_date]`` 窗口
    内的最大持仓成本。

    窗口起点向前一天（``previous_day``）：互斥模式下「选到个股换仓」的 ETF 在建仓日开盘
    卖出，其占用成本发生在窗口之前，须并入峰值；并存模式下 ETF 与个股同持、建仓成交落在
    窗口内。

    **窗口开始时已持有的 ETF 成本也计入峰值**：cash_parking 的补位 ETF 常跨轮持有
    （上一轮之前买入、本轮窗口内零成交），这类轮次此前返回 0.0，分母退化成个股腿-only，
    收益率被放大（报告 1bd2419b 的 R001/R003/R004/R005/R013/R024/R026）。窗口内零成交
    但窗口开始时持有 → 返回窗口开始时的持仓成本（含费）。ETF 关闭 / 从未持有 ETF
    （空 ``beta_fills``）时仍返回 0.0（向后兼容，退化为个股腿-only 口径）。

    ``beta_fills`` 按成交时间升序回放（引擎 ``_beta_fills`` / ``account.trades`` 均为
    成交顺序），遇到窗口后第一笔成交（``day > end_date``）即停止回放。

    ``beta_fills`` 兼容两种形态：引擎的紧凑 dict（``_beta_fills``，已是 BETA 腿）与
    ``Fill`` 对象（``account.trades``，按 ``purpose == "BETA"`` 过滤）。
    """
    window_start = previous_day or start_date
    if not window_start:
        return 0.0
    peak = 0.0
    cost = 0.0
    qty = 0
    # 窗口开始时已持有的成本（跨轮 carry-in）：在进入窗口的第一笔成交前并入峰值；
    # 窗口内零成交时它本身就是本轮的占用峰值。
    carry_in_pending = True

    def apply_fill(side: Any, quantity: int, amount: float, fee: float) -> None:
        """把一笔成交记进 beta 成本账本（复用撮合同一套成本分配实现）。"""
        nonlocal cost, qty
        if side == "BUY":
            cost, _ = add_position_buy_cost(cost, 0.0, float(amount or 0.0), fee)
            qty += quantity
        elif side == "SELL":
            if qty <= 0:
                cost, qty = 0.0, 0
            else:
                sold = min(quantity, qty)
                allocated, _ = allocate_ledger_on_sell(cost, 0.0, sold, qty)
                cost = money(max(0.0, cost - allocated))
                qty -= sold
                if qty == 0:
                    cost = 0.0

    for fill in beta_fills or []:
        if isinstance(fill, dict):
            day = str(fill.get("date") or "")
            side = fill.get("side")
            quantity = int(fill.get("quantity") or 0)
            amount = fill.get("amount")
            if amount is None:
                amount = float(quantity) * float(fill.get("price") or 0.0)
            fee = float(fill.get("total_fee", fill.get("fee", 0.0)) or 0.0)
        else:
            if getattr(fill, "purpose", None) != "BETA":
                continue
            day = str(getattr(fill, "timestamp", "") or "")[:10]
            side = getattr(fill, "side", None)
            quantity = int(getattr(fill, "quantity", 0) or 0)
            amount = float(getattr(fill, "amount", 0.0) or 0.0)
            fee = float(getattr(fill, "total_fee", 0.0) or 0.0)
        if not day:
            continue
        # 成交按时间升序：窗口后第一笔成交即停止回放，窗口内的成交不会出现在它之后。
        if day > end_date:
            break
        if day < window_start:
            # 窗口之前的成交只回放账本（不更新峰值），用于还原窗口开始时的持仓成本。
            apply_fill(side, quantity, amount, fee)
            continue
        if carry_in_pending:
            # 跨轮持有：窗口开始时已持有的成本并入峰值；互斥模式「窗口前建仓、建仓日
            # 开盘卖出」也在这里取到窗口前的建仓成本（若只看卖出后的残值会漏成 0）。
            peak = max(peak, cost)
            carry_in_pending = False
        # 本笔成交**前**已占用的成本也计入峰值（加仓前 / 减仓前）。
        peak = max(peak, cost)
        apply_fill(side, quantity, amount, fee)
        peak = max(peak, cost)
    if carry_in_pending:
        # 窗口内没有任何 ETF 成交：窗口开始时已持有的成本就是本轮占用峰值。
        peak = max(peak, cost)
    return money(peak)


def round_return_rate(
    pnl: float | None, max_invested: float | None,
    max_beta_invested: float | None = 0.0, start_equity: float | None = None,
) -> float | None:
    """轮次收益率 = 净盈亏 / **两腿峰值投入合计**（单一真相源：回测 / 换票轨迹 / 模拟盘共用）。

    分母 = 个股腿峰值投入（``max_invested``）+ ETF beta 腿峰值占用资金
    （``max_beta_invested``，见 :func:`beta_peak_capital`）。两腿分开计，ETF 腿利润不再被
    「个股腿-only」的分母放大。ETF 关闭 / 无 ETF 腿时 ``max_beta_invested=0``，退化为原
    「pnl / max_invested」口径（向后兼容，既有单腿行为与测试不变）。两腿峰值投入合计
    缺失 / 为 0 时回退期初权益（``start_equity``）；仍无有效分母则返回 None。
    """
    if pnl is None:
        return None
    try:
        pnl_value = float(pnl)
    except (TypeError, ValueError):
        return None
    denominator = float(max_invested or 0.0) + float(max_beta_invested or 0.0)
    if denominator <= 0:
        denominator = float(start_equity or 0.0)
    try:
        denominator = float(denominator)
    except (TypeError, ValueError):
        return None
    if denominator <= 0:
        return None
    return pnl_value / denominator


def _round_withdraw_total(
    withdrawals: list[Any] | None, start_date: str, end_date: str,
) -> float:
    """轮次区间 ``(start_date, end_date]`` 内的提现合计。

    左开右闭：建仓日 ``new_day`` 的月度提现发生在建仓撮合之前，属于上一轮；
    轮次结束日当天的提现算本轮。兼容 ``Withdrawal`` 对象与已落库的 dict。
    """
    total = 0.0
    for item in withdrawals or []:
        if isinstance(item, dict):
            day = str(item.get("date") or "")
            amount = item.get("amount")
        else:
            day = str(getattr(item, "date", "") or "")
            amount = getattr(item, "amount", 0.0)
        if start_date < day <= end_date:
            total += float(amount or 0.0)
    return money(total)


def decompose_round_pnl(
    rounds: list[dict[str, Any]] | None,
    equity_curve: list[dict[str, Any]] | None,
    withdrawals: list[dict[str, Any]] | None,
    beta_fills: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """给缺少分腿字段的轮次就地补齐 ``stock_pnl`` / ``beta_pnl`` / ``withdraw_in_round``
    / ``repo_in_round``。

    新回测在轮次闭合时已写好这四个字段；历史报告没有（或旧引擎只写了
    ``stock_pnl`` 而未剔逆回购利息），这里用报告自带的 ``equity_curve`` +
    ``withdrawals`` + ``data_info.beta.fills`` 离线重算，幂等（已同时带
    ``stock_pnl`` 与 ``repo_in_round`` 的轮次跳过）。一趟扫描净值曲线建「日期→序号 /
    日期→beta_value / 日期→repo_income」映射，单轮 O(1) 取前一日基准，买卖成交、
    提现与逆回购利息按区间过滤。

    未结束（OPEN）轮次没有 ``end_date``：用净值曲线最后一个交易日作区间终点
    （其 ``pnl`` 本来就是截至该日的权益变化）；CLOSED 却缺 ``end_date`` 的脏数据
    跳过，不瞎补。返回同一个 ``rounds`` 列表（便于调用方直接使用）。
    """
    rows = [row for row in (rounds or []) if isinstance(row, dict)]
    if not rows:
        return []
    dates: list[str] = []
    beta_by_date: dict[str, float] = {}
    repo_by_date: dict[str, float] = {}
    for point in equity_curve or []:
        day = str(point.get("date") or "")
        if not day:
            continue
        dates.append(day)
        beta_by_date[day] = float(point.get("beta_value") or 0.0)
        repo_by_date[day] = float(point.get("repo_income") or 0.0)
    index = {day: position for position, day in enumerate(dates)}
    last_day = dates[-1] if dates else None

    def beta_value_on(day: str) -> float:
        position = index.get(day)
        if position is not None:
            return beta_by_date[dates[position]]
        # 不在曲线上（停牌 / 脏数据）：退到不晚于该日的最后一个净值点。
        before = bisect_right(dates, day) - 1
        return beta_by_date[dates[before]] if before >= 0 else 0.0

    for row in rows:
        start = str(row.get("start_date") or "")
        end = str(row.get("end_date") or "")
        # 是否带 end_date：CLOSED 轮次有明确平仓日；OPEN 轮次无，后续用末日收尾。
        is_closed = bool(end)
        if not start:
            continue
        if not end:
            if str(row.get("status") or "").upper() == "CLOSED":
                continue
            end = last_day or ""
        pnl = row.get("pnl")
        if not end or pnl is None:
            continue
        position = index.get(start)
        previous = dates[position - 1] if position is not None and position > 0 else None
        # ETF 腿峰值占用资金：无论该轮是否需要重算分腿，都（重新）写入，保证存量报告
        # 读时也能拿到正确的轮次收益率分母（幂等，见 round_return_rate）。
        row["max_beta_invested"] = beta_peak_capital(
            beta_fills, start, end, previous_day=previous,
        )
        # 幂等：仅跳过「新口径 v2（或更高）已写好」的轮次。存量报告轮次虽带 stock_pnl
        # 与 repo_in_round，但是旧口径（起点取前一交易日）算的，必须重算修正——否则
        # 历史报告刷新页面仍显示错误的个股腿（E63/R015 虚高 36,456.86）。
        # （max_beta_invested 仍已在上方刷新。）
        try:
            split_version = int(row.get("pnl_split_version") or 0)
        except (TypeError, ValueError):
            split_version = 0
        if (row.get("stock_pnl") is not None and row.get("repo_in_round") is not None
                and split_version >= PNL_SPLIT_VERSION):
            continue
        # 旧引擎只写 stock_pnl（未剔逆回购利息）、没有 repo_in_round → 重算修正，
        # 让存量报告读时即得到「个股腿不含逆回购利息」的正确口径。
        # 起点对齐 start_equity（首笔个股买入成交后的权益，已含建仓日 ETF 市值）：
        # 取建仓日当日收盘 beta 市值，而非前一交易日；建仓日当天的 ETF 成交也已含在
        # start_equity 里，不再计入现金流，否则重复扣减、把 ETF 日内盈亏记到个股腿。
        beta_start = money(beta_value_on(start))
        beta_end = money(beta_value_on(end))
        buy, sell = _beta_fill_cash_flows(beta_fills, start, end, include_start=False)
        beta_pnl = money(beta_end - beta_start - buy + sell)
        withdraw = _round_withdraw_total(withdrawals, start, end)
        # 轮内逆回购利息：与引擎口径一致——CLOSED 轮次平仓当日不计（pnl 先于当日
        # 计提定格），OPEN 轮次用到最后一个净值点（含末日计提）。旧报告 / 关闭逆回购
        # 时 equity_curve 无 repo_income 键 → 求和为 0，行为不变。
        lo = bisect_left(dates, start)
        hi = bisect_left(dates, end) if is_closed else bisect_right(dates, end)
        repo_in_round = money(sum(repo_by_date.get(d, 0.0) for d in dates[lo:hi]))
        row["repo_in_round"] = repo_in_round
        row["withdraw_in_round"] = withdraw
        row["beta_pnl"] = beta_pnl
        row["stock_pnl"] = money(float(pnl) + withdraw - beta_pnl - repo_in_round)
        row["pnl_split_version"] = PNL_SPLIT_VERSION
    return rows


class ScreenCache:
    """作业级按日选股结果共享缓存（多账户并行回测用）。

    同一作业里 N 个引擎共享同一份行情/筛选配置，``run_screener`` 的结果对每个账户
    完全一致（只有 pick_index/资金不同）。缓存让「某交易日」的 L0→L4 全量筛选只算一次，
    其余引擎直接复用 ``eligible`` 切各自名次，把选股成本从 N× 降到 1×。

    线程安全：``get`` 全程持锁（计算也在锁内），保证同一天只有一个引擎真正计算，
    其余引擎等待后直接命中缓存——这正是目标（选股是重复成本，理应串行只算一次）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, Any] = {}

    def get(self, as_of: str, compute: Callable[[], Any]) -> Any:
        with self._lock:
            cached = self._items.get(as_of)
            if cached is not None:
                return cached
            result = compute()
            self._items[as_of] = result
            return result

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class L1MetricsCacheSlot:
    """作业级 L1 向量化指标表共享槽：同一作业的 N 个账户引擎只构建/驻留一份。

    背景：``L1MetricsCache`` 单份常驻 +246MB / 峰值 +285MB（1674 个选股日）。多账户
    线程模式下 N 个引擎的 store / 选股配置 / 日期区间完全相同，若各建一份就是 N×
    内存（5 账户 ≈ 1.2G+），2G 服务器必 OOM。本槽由 main 的 builder 创建一次、注入
    各引擎；第一个引擎构建后写入槽，其余引擎在构造期（``_prepare_data_impl``）直接
    复用同一对象，选股结果与逐 Bar 路径一致（缓存只是加速，不改变口径）。

    为什么是「槽 + 首个引擎构建」而不是「builder 直接构建缓存」：
    缓存构建依赖只有 ``_prepare_data_impl`` 里才解析出的全池候选（``self.candidates``）
    与交易日时间线（``self.timeline``）。在 builder 里重建这两样等于把数据准备的口径
    逻辑复制一份，容易与引擎漂移；交给首个引擎按原逻辑构建，口径单源、改动最小。

    为什么不用进程级全局注册表：注册表按 (store路径, cfg指纹, timeline起止) 命中，
    生命周期跨作业，长驻 uvicorn 里必须自己管引用计数/释放，否则百 MB 级缓存会泄漏
    在进程上。槽的生命周期挂在 builder 闭包 → Execution → 引擎上，作业结束引擎释放
    即被 GC，天然不跨作业泄漏。

    ⚠️ 进程级并行（backtest_process 每个账户一个子进程）下无法跨进程共享：各子进程
    地址空间独立，槽不存在，每个子进程仍各建一份（N×内存，固有限制）。该路径的内存
    门控按子进程并发数放大门槛（见 ``resolve_l1_cache_enabled`` 的 concurrent_caches）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._built = False
        self._key: tuple | None = None
        self._value: Any = None
        # 实际调用 builder 的次数（构建次数）：供日志/验收确认「N 个引擎只建一次」。
        self.build_count = 0

    def peek(self, key: tuple) -> tuple[bool, Any]:
        """只读查询：返回 ``(是否已有匹配缓存, 缓存值)``，不触发构建。

        用于「复用优先」：同作业后续引擎若发现缓存已由前一个引擎建好，应直接复用，
        不再跑内存门控探测 —— 缓存已经占着内存，复用它不增加占用；若此时因为可用内存
        被这份缓存吃掉而回落旧路径，反而会出现「同作业部分账户向量化、部分账户逐 Bar」
        的不一致行为（结果仍一致，但耗时与 warning 口径混乱）。
        """
        with self._lock:
            if self._built and self._key == key:
                return True, self._value
            return False, None

    def get_or_build(self, key: tuple, builder: Callable[[], Any]) -> Any:
        """取本槽里与 ``key`` 匹配的指标表；没有/键不一致时调用 ``builder`` 构建并写入。

        键不一致理论上不会发生在同一作业内（同 builder 用同一 store/cfg/日期区间）；
        真出现时覆盖重建，避免把另一份口径的指标表错给本引擎。构建在锁内完成，保证
        并发构造/异常路径下也最多只驻留一份。
        """
        with self._lock:
            if self._built and self._key == key:
                return self._value
            value = builder()
            self._built = True
            self._key = key
            self._value = value
            self.build_count += 1
            return value


class FunnelRotationBacktest:
    """选股漏斗轮动回测：每次清仓后重新跑 L0→L4，取当时第一名换票。

    与模拟盘 rotation v2 语义对齐（清仓→重筛→次日建仓），但全程日线口径：
    无 5 分钟数据，T 交易与 tick 级风控降级。数据只读 universe.db 缓存，不联网。
    """

    def __init__(
        self, store: UniverseStore, market: Any,
        screener_config: ScreenerConfig | None = None,
        initial_cash: float = 4_000_000.0, config: StrategyConfig | None = None,
        start_date: str | None = None, end_date: str | None = None,
        name: str = "选股漏斗轮动回测",
        quan: Any = None, hooks: dict[str, Callable[..., Any]] | None = None,
        pick_index: int = 1,
        screen_cache: "ScreenCache | None" = None,
        l1_metrics_slot: "L1MetricsCacheSlot | None" = None,
        l1_cache_concurrent_caches: int = 1,
        *,
        symbols: Sequence[str] | None = None,
        index_gate: Literal["auto", "off"] = "auto",
        first_day_entry: bool = True,
        random_pick: bool = False,
        seed: int | None = None,
        universe: Sequence[str] | None = None,
    ) -> None:
        self.store = store
        self.market = market
        # -- 手工选股模式（symbols 非空即手工；None/空 = 原漏斗轮动行为） ------
        # 手工模式候选来源 = 用户指定代码（已规范化），不跑 L0→L4；其余撮合/策略/
        # 加仓/做T/止盈/ETF beta/费用/逆回购全部复用同一份引擎逻辑（架构原则 1）。
        self.manual_symbols: list[str] = self._normalize_manual_symbols(symbols)
        self.manual = bool(self.manual_symbols)
        # -- 随机选股模式（task-9）------------------------------------------
        # 候选来源从「用户手填的固定 symbols」扩展出「板块池随机抽一只」：symbols 为空
        # 且 random_pick=True 时用 universe（API 从板块解析好的标准代码列表）作随机池，
        # 每轮平仓后重新随机抽一只（不再固定一只）。交易/撮合/加仓/做T/止盈/ETF beta/
        # 费用/逆回购/首日建仓全部复用手工模式那套（self.manual=True → 走 _screen_manual
        # / _manual_first_entry / _prepare_manual_data），只是「选哪只」由名次改成随机
        # —— 架构原则 1：绝不新建第二套引擎。
        # 固定 symbols 优先：symbols 非空时忽略 random_pick（向后兼容，行为不变）。
        self.random_pick = bool(random_pick) and not self.manual
        self._random_seed_requested = seed
        self.random_pool_size = 0
        self._seed_used: int | None = None
        self._rng: random.Random | None = None
        self._day_draw = 0.0
        if self.random_pick:
            self.manual_symbols = self._normalize_manual_symbols(universe)
            if not self.manual_symbols:
                raise ValueError(
                    "随机选股池为空：random_pick=True 需要 universe 提供至少一只"
                    "有日线的双创标的（API 已按板块解析；板块内无任何有日线标的时"
                    "resolve_random_universe 返回空）"
                )
            self.manual = True
            self.random_pool_size = len(self.manual_symbols)
        if index_gate not in ("auto", "off"):
            raise ValueError(f"index_gate 只能是 auto/off，收到 {index_gate!r}")
        # 大盘门策略：auto = 复刻 strategy.on_daily 的板块指数 20 日收益门；
        # off = 完全关闭（首仓/清仓后重建仓都不看指数）。首日强制建仓永远不过门。
        self.index_gate_policy = str(index_gate)
        self.first_day_entry = bool(first_day_entry)
        # ETF beta 腿的趋势信号指数（默认创业板指）：无论大盘门开关，都必须先载入
        # 指数日线，否则 beta 腿会静默失效（见 _beta_index_history）。
        self._beta_index_board = BOARD_GEM
        # 手工模式首日强制建仓的当日成交校验标记（见 run()）。
        self._manual_first_entry_check = False
        self._manual_first_entry_target: str | None = None
        # 作业级按日选股共享缓存（多账户并行时传入，单账户/同步调用为 None = 原行为）。
        self.screen_cache = screen_cache
        # 作业级 L1 向量化指标表共享槽（多账户线程模式由 builder 注入；单账户/直接构造
        # 引擎时为 None = 各建各的，与接线前一致）。生命周期见 L1MetricsCacheSlot。
        self.l1_metrics_slot = l1_metrics_slot
        # 进程级并行时同一机器上会同时驻留的子进程缓存份数（线程模式恒为 1，因为共享
        # 一份）；仅用于自动内存门控按 N 倍门槛判断（见 resolve_l1_cache_enabled）。
        self._l1_cache_concurrent_caches = max(1, int(l1_cache_concurrent_caches))
        # L1 内存门控的提示（跳过 / 探测失败时非空）：断点续传会用检查点里的 warnings
        # 覆盖 self.warnings，这里单独留一份，run() 恢复状态后补回，保证线上可见。
        self._l1_gate_note: str | None = None
        # 可选 QuanStore：提供 5 分钟数据源（做 T 用）。缺省 None → 降级日线口径。
        self.quan = quan
        # 选股名次：每次重筛时选 eligible（L0→L4 通过者，按 Chg20D 升序）里的第几个。
        # 1 = 现行为（第一名，跌幅最深）；多账户回测里各账户可取不同名次做对比。
        # eligible 不足该名次时回退第一名（_screen 内记录实际名次 pick_rank）。
        self.pick_index = max(1, int(pick_index))
        # 持仓标的 5 分钟惰性缓存：任意时刻最多驻留一只标的的持有期分钟数据。
        self._held_m5_code: str | None = None
        self._held_m5_bars: list[Bar] = []
        # 待建仓首仓的执行口径归因（选中 → 首笔成交之间的窗口态）：
        # None=尚未发首仓单；True=换票日首笔发单当日无 5 分钟数据（日线路径降级）；
        # False=尾盘首笔（或当日有 5 分钟数据）。首笔成交时由 _new_round 落进 round 字段。
        self._pending_entry_no_intraday: bool | None = None
        # 引擎内部强制关闭财务深筛：既避免联网财务，也避免用「今天」的季报回看历史（未来数据）。
        base = screener_config or ScreenerConfig()
        self.screener_config = ScreenerConfig.from_dict({**base.to_dict(), "enable_fundamental_veto": False})
        self.config = config or StrategyConfig()
        self.account = BrokerAccount(initial_cash=initial_cash, config=self.config, name=name)
        self.strategy = LayeredTStrategy(self.config)
        self.start_date = datetime.fromisoformat(start_date).date() if start_date else None
        self.end_date = datetime.fromisoformat(end_date).date() if end_date else None
        self.name = name
        # 随机选股：种子派生依赖 name/起始日，必须在它们就位后建 rng（随机模式专用，
        # 非随机模式保持 _rng=None → run() 里每天不消耗随机数，行为与旧版逐字节一致）。
        if self.random_pick:
            self._seed_used = self._derive_random_seed(self._random_seed_requested)
            self._rng = random.Random(self._seed_used)
        self.events: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        # 数据异常清单（独立于 warnings）：跨基准一致性闸门命中的 (标的, 日期, 偏差)，
        # 供报告顶部单独展示「哪些票哪天日线与 5 分钟价对不上、被拒绝成交」。
        self.data_anomalies: list[dict[str, Any]] = []
        self.rounds: list[dict[str, Any]] = []
        self.current_round: dict[str, Any] | None = None
        self.max_invested = 0.0
        self.max_float_loss = 0.0
        # 后台任务协作钩子（默认不传 = 与旧同步行为完全一致），语义同 BacktestEngine。
        self.hooks = hooks or {}
        # 指数 beta 腿（ETF）：与个股轮动共用账户与同一份决策逻辑
        # （beta_sleeve，模拟盘复用），ETF 成交记 BETA 账本，不占轮动序列。
        self.etf_enabled = bool(self.config.etf_beta_enabled)
        self.etf_symbol = self.config.etf_symbol
        # 补位 ETF（cash_parking）：默认关闭，老配置仍是单一 159915 腿。
        # 个股与 159915 双空仓 → T+1 等权买入；159915 要买 / 个股资金不足 → 整体让位。
        self.etf_defensive_enabled = bool(
            self.etf_enabled and self.config.etf_defensive_enabled
        )
        self.etf_defensive_symbols: tuple[str, ...] = tuple(dict.fromkeys(
            list(self.config.etf_defensive_symbols or [])
        ))
        self.etf_bars: list[Bar] = []
        self.etf_bars_by_date: dict[str, Bar] = {}
        # 全部 ETF 标的的日线：symbol → {date: Bar}；主腿也登记在此，统一取价入口。
        self.etf_bars_by_symbol: dict[str, dict[str, Bar]] = {}
        # 每只防御 ETF 截至每日的滚动收盘窗口：symbol → {date: 最近 250 根收盘}。
        self._defensive_closes_upto: dict[str, dict[str, list[float]]] = {}
        self._beta_fills: list[dict[str, Any]] = []
        # 轮次分腿的「前一日 beta 市值」基准：日期 → 当日收盘 beta_value。
        # 建仓/续传时由 equity_curve 重建，之后随每日净值点滚动更新。
        self._beta_value_by_date: dict[str, float] = {}
        self._beta_entry_cost = 0.0
        self._beta_entry_date: str | None = None
        self._beta_last_exit_reason: str | None = None
        self._beta_source = ""
        # 回测耗时计时器：各阶段（prepare_data / screen_daily / finalize_metrics…）
        # 低开销计时，收尾在 _finalize 里 drain() 成可 JSON 化结构随报告回父进程落库。
        # 必须在 _prepare_data() 之前创建，才能覆盖数据准备阶段的耗时。
        self.perf = PerfTimingsCollector()
        # 断点续传前各段已落检查点的耗时聚合（见 _collect_perf_timings / B 段修复）。
        self._resume_perf_timings: dict[str, Any] = {}
        # 向量化 L1 指标表（L1MetricsCache）：数据准备阶段一次性构建，供 _screen 逐日
        # 切一日做阈值过滤；数据源不支持 parquet 管线时为 None（回落逐 Bar 旧路径）。
        # ⚠️ 刻意**不放进** _engine_snapshot 断点快照：它驻留全池逐选股日指标行
        # （百 MB 级），写进检查点会逐日序列化、把 SQLite 检查点撑爆。
        self._l1_metrics: Any = None
        self._prepare_data()
        # 交易日 → 序号：beta 冷却按「平仓后第 N 个交易日」计，避免逐日扫 timeline。
        self._timeline_index: dict[str, int] = {
            day: index for index, day in enumerate(self.timeline)
        }
        if self.etf_enabled:
            self._prepare_etf()

    # -- ETF beta 腿数据 --------------------------------------------------

    @staticmethod
    def _normalize_manual_symbols(symbols: Sequence[str] | None) -> list[str]:
        """手工标的规范化：去空/去重保序 + 引擎侧校验（格式/交易所/双创）。

        异常语义与 API 层一致：非法代码、北交所、非双创（主板/ETF/B 股）都在**引擎侧**
        直接 ``raise ValueError``（中文原因），保证脚本/子进程直连引擎时也不会静默
        跑到「无候选」而不是报错。
        """
        result: list[str] = []
        seen: set[str] = set()
        for raw in symbols or []:
            text = str(raw or "").strip()
            if not text:
                continue
            info = normalize_symbol(text)
            board = board_of(info.standard)
            if board not in SUPPORTED_BOARDS:
                raise ValueError(
                    f"手工选股回测仅支持创业板/科创板标的：{info.standard} 属于"
                    f"{board or '未知板块'}"
                )
            if info.standard in seen:
                continue
            seen.add(info.standard)
            result.append(info.standard)
        return result

    def _derive_random_seed(self, seed: int | None) -> int:
        """随机模式的实际种子：显式 seed 优先；None 时从 name/起始日固定派生。

        派生用 ``zlib.crc32``（跨进程/跨平台稳定，不像 ``hash()`` 受 PYTHONHASHSEED
        影响）：同 name + 起始日重跑必得同一序列，满足「同参数重跑可复现」；实际种子
        写进 ``data_info``（``_seed_used``），用户据此可复现/接续同一组抽样。
        """
        if seed is not None:
            return int(seed)
        basis = f"{self.name}|{self.start_date.isoformat() if self.start_date else ''}|random_pick"
        return zlib.crc32(basis.encode("utf-8")) & 0xFFFFFFFF

    def _advance_daily_random(self) -> None:
        """每个交易日**固定消耗一次**随机数（随机模式续传等价性的关键）。

        随机选股只在「空仓后的选股日」真正用到随机数，若只在那时消耗，断点续传重建
        引擎后随机状态从零开始、且不知道 cursor 之前有哪些天消耗过 → cursor 之后的
        抽样序列会与全量跑错位。解法：把消耗点从「选股日」挪到「每个交易日开头」，每天
        先无条件 ``rng.random()`` 一次（结果存 ``_day_draw``），选股时只用当天的这一个
        随机值、**不再额外消耗**。这样「消耗次数 = 已走过的交易日数」只与天数有关、与
        是否选股无关，续传重放段（cursor 之前的每个交易日）同样各消耗一次，即可让
        cursor 之后的随机序列与全量跑逐日对齐（见 tests/test_backtest_random.py）。
        """
        if self._rng is not None:
            self._day_draw = self._rng.random()

    def _random_choice(self, candidates: list[str]) -> str:
        """从候选里用「当天已消耗的那一次随机值」确定性抽一只（不额外消耗 rng）。

        ``_day_draw ∈ [0,1)`` 均匀映射到候选下标：等价于 ``random.choice`` 的均匀抽样，
        但消耗计数恒为「每天一次」，与选股是否发生解耦（续传等价性，见
        ``_advance_daily_random``）。候选非空由调用方保证。
        """
        return candidates[int(self._day_draw * len(candidates)) % len(candidates)]

    @staticmethod
    def _data_dir() -> Path:
        """与 main.py 同口径的数据目录（ETF 缓存落这里，双端共用）。"""
        default = Path(__file__).resolve().parent.parent / "data"
        return Path(os.environ.get("WB_DATA_DIR", str(default)))

    @property
    def _etf_symbols(self) -> tuple[str, ...]:
        """本轮启用的 ETF 标的（主腿恒在，防御腿按开关追加）。"""
        if self.etf_defensive_enabled and self.etf_defensive_symbols:
            return (self.etf_symbol, *self.etf_defensive_symbols)
        return (self.etf_symbol,)

    def _prepare_etf(self) -> None:
        """装入 ETF 日线（计时外壳）：优先本地缓存，缺失时联网补采一次并落盘。"""
        with self.perf.record("prepare_etf", detail={"symbols": list(self._etf_symbols)}):
            self._prepare_etf_impl()

    def _load_etf_bars(self, symbol: str, start: str | None, end: str | None):
        """单只 ETF 的缓存/补采装载；返回 (bars, source, cache_path)。"""
        path = etf_cache_path(self._data_dir(), symbol)
        fetcher = None
        if getattr(self, "market", None) is not None and hasattr(self.market, "fetch_tencent_daily"):
            exchange, code = symbol.split(".", 1)

            def fetcher(symbol_: str, start_date: str | None, end_date: str | None):
                bars = self.market.fetch_tencent_daily(
                    f"{exchange}{code}", start_date or "2020-01-01", end_date or utc_now()[:10],
                )
                for bar in bars:
                    bar.symbol = symbol_
                return bars

        bars, source = ensure_etf_bars(path, symbol, start, end, fetcher=fetcher)
        # 统一标的代码：缓存/补采可能带腾讯风格（sz159915），撮合按标准代码匹配持仓，
        # 不归一化会出现「有行情但永远不成交」的静默 bug。
        for bar in bars:
            bar.symbol = symbol
        return bars, source, path

    def _prepare_etf_impl(self) -> None:
        """装入主 ETF + 可选防御 ETF 日线；防御数据缺失只关防御腿，不影响主腿。"""
        start = self.timeline[0] if self.timeline else None
        end = self.timeline[-1] if self.timeline else None
        for symbol in self._etf_symbols:
            bars, source, path = self._load_etf_bars(symbol, start, end)
            self.etf_bars_by_symbol[symbol] = {bar.date: bar for bar in bars}
            if symbol in self.etf_defensive_symbols and symbol != self.etf_symbol:
                if not bars:
                    # 多标的时单只数据缺失只剔除该候选，不影响其他补位标的。
                    self.etf_defensive_symbols = tuple(
                        item for item in self.etf_defensive_symbols if item != symbol
                    )
                    if not self.etf_defensive_symbols:
                        self.etf_defensive_enabled = False
                    self.etf_bars_by_symbol.pop(symbol, None)
                    self.warnings.append(
                        f"弱势补位 ETF {symbol} 日线不可用，已从补位候选中剔除"
                    )
                    continue
                # 每日期末的滚动收盘窗口：弱势补位 / 自身 MA 出场都只吃收盘价，
                # 预计算避免主循环里逐日重排整段历史（日线缓存本身按日期升序）。
                rolling: list[float] = []
                by_date: dict[str, list[float]] = {}
                for bar in sorted(bars, key=lambda item: item.date):
                    rolling.append(float(bar.close))
                    by_date[bar.date] = list(rolling[-250:])
                self._defensive_closes_upto[symbol] = by_date
                self.warnings.append(
                    f"补位 ETF（cash_parking）{symbol}：个股与159915双空仓次日等权买入，"
                    f"{self._defensive_exit_text()}，"
                    f"主腿恢复/个股资金不足时整体让位（数据源 {source}）"
                )
                continue
            # ---- 主 ETF 原有口径（保持不变）--------------------------------
            self.etf_bars, self._beta_source = bars, source
            if not self.etf_bars:
                self.etf_enabled = False
                self.etf_defensive_enabled = False
                self.warnings.append(
                    f"ETF beta 腿已启用，但 {self.etf_symbol} 日线缓存与联网补采均不可用，本轮按关闭处理"
                )
                return
            self.etf_bars_by_date = {bar.date: bar for bar in self.etf_bars}
            # 部分覆盖：ETF 日线首根晚于回测起点时，早于该日的时段没有 ETF 行情、
            # beta 腿不会建仓（静默空窗）。必须显式提示，避免误以为 beta 逻辑失效。
            self._beta_coverage_start = self.etf_bars[0].date
            self._beta_coverage_end = self.etf_bars[-1].date
            self._beta_partial_coverage = bool(
                self.timeline and self._beta_coverage_start > self.timeline[0]
            )
            if self._beta_partial_coverage:
                self.warnings.append(
                    f"ETF beta 腿数据部分覆盖：{self.etf_symbol} 日线仅从 {self._beta_coverage_start} 起"
                    f"（回测起点 {self.timeline[0]}），早于该日期的时段不会建仓 ETF"
                )
            if self._beta_source != "cache":
                self.warnings.append(
                    f"ETF beta 腿：{self.etf_symbol} 日线本地缓存未覆盖回测区间，已联网补采并写入 "
                    f"{path.name}（之后回测优先读本地缓存）"
                )
            guards: list[str] = []
            if self.config.etf_entry_max_deviation > 0:
                guards.append(
                    f"指数偏离入场均线 >{self.config.etf_entry_max_deviation * 100:.0f}% 不追高建仓"
                )
            if self.config.etf_reentry_cooldown_days > 0:
                guards.append(
                    f"清仓后冷却 {self.config.etf_reentry_cooldown_days} 个交易日再入场"
                )
            guard_text = f"；入场保护：{'、'.join(guards)}" if guards else ""
            # 并存模式：ETF 与个股可同时持有，建仓额度以「权益×仓位」和「可用现金」的较小者为准。
            mode_text = (
                "；并存模式：与个股同时持有，建仓额度以可用现金封顶"
                if self.config.etf_beta_coexist
                else "；个股空仓期间持有、选到个股后卖出换股"
            )
            self.warnings.append(
                f"ETF beta 腿已启用：{self.etf_symbol}，仓位 {self.config.etf_position_pct * 100:.0f}% 权益，"
                f"入场 指数>{self.config.etf_entry_ma_days}日线，出场 指数<{self.config.etf_exit_ma_days}日线 "
                f"或 ETF 硬止损 {self.config.etf_hard_stop_pct * 100:.1f}%{guard_text}{mode_text}"
            )
        if self.etf_defensive_enabled and self.etf_defensive_symbols:
            budget = float(self.config.etf_defensive_budget_pct or 0.0)
            self.warnings.append(
                f"补位 ETF（cash_parking）候选 {len(self.etf_defensive_symbols)} 只："
                f"{'、'.join(self.etf_defensive_symbols)}；"
                f"总预算=可用现金×{budget * 100:.0f}%，未持仓者等权分摊；"
                f"T日选股当晚不发补位买单（避免与个股买单抢现金）"
            )

    def _etf_bar_for(self, day: str, symbol: str | None = None) -> Bar | None:
        target = symbol or self._beta_active_symbol() or self.etf_symbol
        return self.etf_bars_by_symbol.get(target, self.etf_bars_by_date).get(day)

    def _beta_index_bars(self) -> list[Bar]:
        """ETF beta 腿趋势信号用的板块指数日线（默认创业板指，口径与 funnel 一致）。

        ⚠️ 必须走独立方法、不能就地读 ``self.index_history["创业板"]``：手工模式在
        ``index_gate="off"`` 时不再需要拉大盘门指数，但 beta 腿的趋势信号仍然需要
        指数日线——直接读 index_history 会在 gate=off 时静默拿到空列表，ETF 腿永不
        建仓（且没有任何报错）。_prepare_data 已保证该板块指数一定预载。
        """
        return self.index_history.get(self._beta_index_board) or []

    def _beta_index_history(self, day: str) -> list[Bar]:
        """ETF 对应的板块指数日线（截至 day 收盘，含当日）。创业板 ETF → 创业板指。

        用 ETF 跟踪指数做趋势信号，而不是用 ETF 自身价格算均线：指数不受 ETF
        折溢价/分红影响，信号更稳；成交与止损仍用 ETF 真实价格。
        """
        return [bar for bar in self._beta_index_bars() if bar.date <= day]

    def _has_pending_beta(self, side: str, symbol: str | None = None) -> bool:
        return any(
            order.purpose == "BETA" and order.side == side
            and (symbol is None or order.symbol == symbol)
            and order.status in {"PENDING", "PARTIALLY_FILLED"}
            for order in self.account.orders
        )

    def _has_pending_stock_buy(self) -> bool:
        """是否有未成交的个股买单（含当日已发、次日开盘撮合的 NEXT_OPEN）。"""
        return any(
            order.side == "BUY" and order.purpose != "BETA"
            and order.status in {"PENDING", "PARTIALLY_FILLED"}
            for order in self.account.orders
        )

    @staticmethod
    def _fill_symbol(fill: dict[str, Any]) -> str:
        """旧检查点的 beta 成交没有 symbol 字段，按主腿归属（向后兼容）。"""
        return str(fill.get("symbol") or "")

    def _beta_active_symbol(self) -> str | None:
        """当前实际持有 BETA 份额的 ETF；主腿优先，未持仓返回 None。"""
        for symbol in self._etf_symbols:
            position = self.account.positions.get(symbol)
            if position and position.beta_qty > 0:
                return symbol
        return None

    def _defensive_held(self, symbol: str) -> bool:
        position = self.account.positions.get(symbol)
        return bool(position and position.beta_qty > 0)

    def _defensive_positions(self) -> list[tuple[str, Any]]:
        """当前持有 BETA 份额的补位腿（cash_parking 允许多只同时持有）。"""
        return [
            (symbol, position)
            for symbol in self.etf_defensive_symbols
            if (position := self.account.positions.get(symbol)) and position.beta_qty > 0
        ]

    def _beta_position(self):
        symbol = self._beta_active_symbol() or self.etf_symbol
        return self.account.positions.get(symbol)

    def _beta_qty(self) -> int:
        """全部 ETF 腿的 BETA 持仓合计（cash_parking 可同时持多只补位腿）。"""
        return sum(
            position.beta_qty
            for position in self.account.positions.values()
            if position.beta_qty > 0
        )

    def _beta_last_exit_date(self, symbol: str | None = None) -> str | None:
        """指定 ETF 最近一次清仓日；旧成交无 symbol 时归到主腿。"""
        wanted = symbol or self.etf_symbol
        dates = [
            item["date"] for item in self._beta_fills
            if item["side"] == "SELL" and (self._fill_symbol(item) or self.etf_symbol) == wanted
        ]
        return dates[-1] if dates else None

    def _beta_cooldown_ready(self, day: str, symbol: str | None = None) -> bool:
        """清仓后冷却：按交易日数判断，双 ETF 各自独立计时。"""
        cooldown = int(self.config.etf_reentry_cooldown_days or 0)
        exit_date = self._beta_last_exit_date(symbol)
        if cooldown <= 0 or not exit_date:
            return True
        start = self._timeline_index.get(exit_date)
        end = self._timeline_index.get(day)
        if start is None or end is None:
            return True
        return reentry_cooldown_ready(
            exit_date, day, cooldown, self.timeline[start:end + 1],
        )

    def _defensive_exit_reason(
        self, day: str, symbol: str, entry_cost: float, last_price: float,
        primary_entry_ok: bool,
    ) -> str | None:
        """补位腿出场：让位优先 → 自身硬止损 / 跌破自身 MA（cash_parking 口径）。

        个股资金不足的让位由 strategy._beta_funding_request 在其 BUY 前发单，
        这里只管主腿恢复的让位与自身风险信号，避免两处重复发单。
        两条自身技术出场各受一个显式开关控制：关闭时把对应参数置 0，纯函数
        即跳过该项判定（让位不受开关影响）。
        """
        closes = self._defensive_closes_upto.get(symbol, {}).get(day, [])
        exit_ma_days = (
            int(self.config.etf_defensive_exit_ma_days)
            if self.config.etf_defensive_exit_ma_enabled else 0
        )
        hard_stop_pct = (
            float(self.config.etf_defensive_hard_stop_pct)
            if self.config.etf_defensive_hard_stop_enabled else 0.0
        )
        reason = cash_parking_exit_reason(
            closes, entry_cost, last_price,
            exit_ma_days=exit_ma_days,
            hard_stop_pct=hard_stop_pct,
            primary_entry_ok=primary_entry_ok,
            stock_funding_needed=False,
        )
        if reason and reason.startswith("指数跌破"):
            reason = f"补位ETF跌破{exit_ma_days}日线"
        return reason

    def _defensive_exit_text(self) -> str:
        """补位腿自身技术出场规则的可读描述（含开关关闭状态），供告警文案复用。"""
        ma_on = bool(self.config.etf_defensive_exit_ma_enabled)
        stop_on = bool(self.config.etf_defensive_hard_stop_enabled)
        if not ma_on and not stop_on:
            return "自身硬止损与均线出场均已关闭，只按让位卖出"
        parts: list[str] = []
        if stop_on:
            parts.append(f"自身硬止损 {self.config.etf_defensive_hard_stop_pct * 100:.1f}%")
        if ma_on:
            parts.append(f"跌破 {self.config.etf_defensive_exit_ma_days} 日线")
        text = f"{' 或 '.join(parts)}出场"
        disabled: list[str] = []
        if not stop_on:
            disabled.append("硬止损已关闭")
        if not ma_on:
            disabled.append("均线出场已关闭")
        if disabled:
            text += f"（{'、'.join(disabled)}）"
        return text

    def _manage_beta(self, day: str) -> None:
        """收盘后的 ETF 决策：先处理持仓出场/切腿，再处理空仓入场。"""
        if not self.etf_enabled:
            return
        index_bars = self._beta_index_history(day)
        primary_entry_ok = entry_allowed(
            index_bars, self.config.etf_entry_ma_days,
            self.config.etf_exit_ma_days,
            max_deviation=self.config.etf_entry_max_deviation,
            require_exit_ma=self.config.etf_entry_require_exit_ma,
        )

        # ---- 出场：主腿与补位腿分别判定（可同时持有多条补位腿）---------------
        primary_position = self.account.positions.get(self.etf_symbol)
        primary_qty = primary_position.beta_qty if primary_position else 0
        if primary_qty > 0:
            assert primary_position is not None
            etf_bar = self._etf_bar_for(day, self.etf_symbol)
            entry_cost = (
                primary_position.beta_cost / primary_position.beta_qty
                if primary_position.beta_qty else 0.0
            )
            last_price = etf_bar.close if etf_bar else primary_position.last_price
            reason = exit_reason(
                index_bars, entry_cost, last_price,
                exit_ma_days=self.config.etf_exit_ma_days,
                hard_stop_pct=self.config.etf_hard_stop_pct,
            )
            if reason is None and not self.config.etf_beta_coexist \
                and (self._has_stock_target() or self.account.has_stock_position):
                # 主腿仍守旧互斥口径；补位腿不受此限（可与个股共存）。
                reason = "选到个股换仓"
            if reason and not self._has_pending_beta("SELL", self.etf_symbol):
                self._beta_last_exit_reason = reason
                self._submit_beta_sell(day, primary_qty, reason, symbol=self.etf_symbol)

        for symbol, position in self._defensive_positions():
            if self._has_pending_beta("SELL", symbol):
                continue
            etf_bar = self._etf_bar_for(day, symbol)
            entry_cost = position.beta_cost / position.beta_qty if position.beta_qty else 0.0
            last_price = etf_bar.close if etf_bar else position.last_price
            reason = self._defensive_exit_reason(
                day, symbol, entry_cost, last_price, primary_entry_ok,
            )
            if reason:
                self._beta_last_exit_reason = reason
                self._submit_beta_sell(day, position.beta_qty, reason, symbol=symbol)
        if self._has_pending_beta("SELL"):
            return  # 已有让位/止损卖单在途，当日不再开新仓（回款次日才到）
        if primary_qty > 0:
            # 主腿已持仓：默认只做出场判定；开启再平衡时可在趋势仍成立、无在途订单时
            # 用可用现金把敞口补回目标（只补不减、不卖个股）。
            if (
                self.config.etf_rebalance_enabled
                and primary_entry_ok
                and not self._has_pending_beta("BUY")
                and not self._has_pending_stock_buy()
            ):
                etf_bar = self._etf_bar_for(day, self.etf_symbol)
                if etf_bar is not None and etf_bar.close > 0:
                    rules = rules_for(self.etf_symbol)
                    current_beta = sum(
                        p.beta_qty * p.last_price
                        for p in self.account.positions.values() if p.beta_qty > 0
                    )
                    qty = rebalance_buy_quantity(
                        self.account.equity, self.config.etf_position_pct,
                        current_beta, etf_bar.close,
                        tolerance_pct=self.config.etf_rebalance_tolerance_pct,
                        available_cash=self.account.available_cash,
                        min_qty=rules.min_qty, step=rules.step,
                    )
                    if qty > 0:
                        self._submit_beta_order(
                            day, "BUY", qty, "持仓再平衡补足 ETF 仓位", symbol=self.etf_symbol,
                        )
            return
        # ---- 入场：主腿优先；主腿不能买且双空仓才启用 cash_parking -----------
        if not self.config.etf_beta_coexist:
            if self.account.has_stock_position or self._has_stock_target():
                return
        if self._has_pending_beta("BUY"):
            return
        if primary_entry_ok:
            if not self._beta_cooldown_ready(day, self.etf_symbol):
                return
            etf_bar = self._etf_bar_for(day, self.etf_symbol)
            if etf_bar is None or etf_bar.close <= 0:
                return
            rules = rules_for(self.etf_symbol)
            qty = self._beta_target_quantity(etf_bar.close, rules.min_qty, rules.step)
            if qty > 0:
                self._submit_beta_order(
                    day, "BUY", qty, "指数趋势向上，空仓建 beta 腿", symbol=self.etf_symbol,
                )
            return
        if not self.etf_defensive_enabled:
            return
        # cash_parking：双空仓 + T 日未选股（含未成交个股买单）才买，不读均线。
        if not cash_parking_entry_allowed(
            stock_held=self.account.has_stock_position,
            primary_held=primary_qty > 0,
            stock_target_selected=self._has_stock_target() or self._has_pending_stock_buy(),
        ):
            return
        # 已持有者不重复买；总预算在「当日仍空仓」的候选间等权分摊。
        eligible = [
            symbol for symbol in self.etf_defensive_symbols if not self._defensive_held(symbol)
        ]
        if not eligible:
            return
        budget_pct = float(self.config.etf_defensive_budget_pct or 0.0)
        per_symbol_budget = self.account.available_cash / 1.002 * budget_pct / len(eligible)
        for symbol in eligible:
            etf_bar = self._etf_bar_for(day, symbol)
            if etf_bar is None or etf_bar.close <= 0:
                continue
            rules = rules_for(symbol)
            qty = target_quantity(
                per_symbol_budget, 1.0, etf_bar.close,
                min_qty=rules.min_qty, step=rules.step,
            )
            if qty > 0:
                self._submit_beta_order(
                    day, "BUY", qty, "双空仓，cash_parking 补位", symbol=symbol,
                )

    def _beta_target_quantity(self, price: float, min_qty: int, step: int) -> int:
        """beta 腿建仓份数：按权益×仓位比例，并存模式下再以可用现金封顶。

        并存模式下个股与 ETF 分摊同一笔现金：若按权益算出的预算超过可用现金，
        就只用现金（留 0.2% 给费用），避免出现「额度足够但买不进」的空转，
        也不会挤占个股的加仓资金造成现金透支。

        beta 预算 = min(权益, 可用现金/1.002) × etf_position_pct ≤ etf_position_pct × 权益
        （etf_position_pct 上限 100%）；个股腿另由 strategy._add_cap_blocked 封顶在
        max_invested_pct × 权益。两腿各自受比例与可用现金封顶，现金不足时由
        strategy._beta_funding_requests 让位，因此不卖股、不加杠杆。
        """
        equity = self.account.equity
        if self.config.etf_beta_coexist:
            affordable = self.account.available_cash / 1.002
            equity = min(equity, affordable)
        return target_quantity(
            equity, self.config.etf_position_pct, price,
            min_qty=min_qty, step=step,
        )

    def _has_stock_target(self) -> bool:
        return bool(getattr(self, "_current_symbol", None))

    def _submit_beta_sell(
        self, day: str, qty: int, reason: str, symbol: str | None = None,
    ) -> None:
        self._submit_beta_order(day, "SELL", qty, reason, symbol=symbol)

    def _submit_beta_order(
        self, day: str, side: str, qty: int, reason: str, symbol: str | None = None,
    ) -> None:
        timestamp = datetime.fromisoformat(f"{day}T15:00:00")
        request = OrderRequest(
            symbol=symbol or self.etf_symbol, side=side, quantity=int(qty),
            order_type="MARKET", purpose="BETA", execution_mode="NEXT_OPEN",
            reason=reason,
        )
        for order in self.account.submit_split(request, timestamp):
            self.events.append({
                "date": timestamp.isoformat(), "type": "SIGNAL", "order_id": order.id,
                "symbol": order.symbol, "side": order.side, "purpose": order.purpose,
                "quantity": order.quantity, "reason": order.reason,
                "status": order.status, "execution_mode": order.execution_mode,
            })
            if order.status == "REJECTED" and not _is_transient_reject(order.message):
                message = f"[ETF委托被拒] {order.symbol} {order.side} {order.quantity}份：{order.message}"
                if message not in self.warnings:
                    self.warnings.append(message)

    def _handle_beta_fills(self, fills: list[Fill], bar: Bar | None = None) -> None:
        sold = False
        for fill in fills:
            if fill.purpose != "BETA":
                continue
            # ETF 日线成交与个股日线成交同口径：日线粒度成交 = 次开 09:30:00
            if bar is not None:
                _normalize_fill_timestamp(fill, bar)
            self._beta_fills.append({
                "date": fill.timestamp[:10], "side": fill.side,
                "symbol": fill.symbol,
                "quantity": fill.quantity, "price": fill.price,
                "fee": fill.total_fee, "realized_pnl": fill.realized_pnl,
            })
            if fill.side == "BUY":
                if self._beta_entry_date is None:
                    self._beta_entry_date = fill.timestamp[:10]
                    self._beta_last_exit_reason = None
            else:
                sold = True
            self.events.append({
                "date": fill.timestamp, "type": "ETF_FILL", "fill_id": fill.id,
                "side": fill.side, "quantity": fill.quantity, "price": fill.price,
                "fee": fill.total_fee, "reason": self._beta_last_exit_reason,
            })
        if sold and self._beta_qty() == 0:
            self.events.append({
                "date": fills[-1].timestamp, "type": "ETF_EXIT",
                "reason": self._beta_last_exit_reason or "ETF 清仓",
            })
            self._beta_entry_date = None

    def _beta_summary(self) -> dict[str, Any]:
        buys = [item for item in self._beta_fills if item["side"] == "BUY"]
        sells = [item for item in self._beta_fills if item["side"] == "SELL"]
        pnl = money(sum(item["realized_pnl"] for item in sells))
        # ETF 交易回合胜率：ETF 腿自己的每一笔卖出（平仓）按已实现盈亏判胜负，
        # 独立于个股轮次——回答「ETF 这条腿自己有多少比例的回合是赚的」。
        # 与选股胜率（按轮次 stock_pnl）分母不同、口径不同，前端并列展示、各自标注。
        sell_rounds = len(sells)
        sell_wins = sum(1 for item in sells if float(item.get("realized_pnl") or 0.0) > 0)
        win_rate = (sell_wins / sell_rounds) if sell_rounds else None
        by_symbol: dict[str, dict[str, Any]] = {}
        for item in self._beta_fills:
            symbol = self._fill_symbol(item) or self.etf_symbol
            slot = by_symbol.setdefault(symbol, {
                "buy_count": 0, "sell_count": 0, "pnl": 0.0,
            })
            if item["side"] == "BUY":
                slot["buy_count"] += 1
            else:
                slot["sell_count"] += 1
                slot["pnl"] = money(slot["pnl"] + float(item.get("realized_pnl") or 0.0))
        return {
            "enabled": self.etf_enabled, "symbol": self.etf_symbol,
            "defensive_enabled": self.etf_defensive_enabled,
            "defensive_symbols": list(self.etf_defensive_symbols) if self.etf_defensive_enabled else [],
            "defensive_budget_pct": float(self.config.etf_defensive_budget_pct or 0.0),
            "defensive_hard_stop_pct": float(self.config.etf_defensive_hard_stop_pct),
            "defensive_exit_ma_days": int(self.config.etf_defensive_exit_ma_days),
            "by_symbol": by_symbol,
            "source": self._beta_source,
            "trade_count": len(self._beta_fills),
            "buy_count": len(buys), "sell_count": len(sells),
            "sell_wins": sell_wins,
            "win_rate": win_rate,
            "entry_date": buys[0]["date"] if buys else None,
            "last_exit_date": sells[-1]["date"] if sells else None,
            "exit_reason": self._beta_last_exit_reason,
            "pnl": pnl,
            "position_qty": self._beta_qty(),
            # 逐笔成交（紧凑字段）：供换票轨迹的 BETA_SPAN 区间行拆出「持仓区间 /
            # 持有交易日 / 本轮收益率 / 净盈亏」。beta 成交笔数很少（趋势跟踪，
            # 一年几笔），随报告落库体积可忽略。
            "fills": [
                {
                    "date": item["date"], "side": item["side"],
                    "symbol": self._fill_symbol(item) or self.etf_symbol,
                    "quantity": item["quantity"], "price": item["price"],
                    "fee": item["fee"], "realized_pnl": item["realized_pnl"],
                }
                for item in self._beta_fills
            ],
            # 数据覆盖：ETF 日线首根晚于回测起点时，早期时段不会建仓（见 _prepare_etf）。
            "coverage_start": getattr(self, "_beta_coverage_start", None),
            "coverage_end": getattr(self, "_beta_coverage_end", None),
            "partial_coverage": bool(getattr(self, "_beta_partial_coverage", False)),
        }

    # -- 数据准备 ---------------------------------------------------------

    def _build_l1_metrics(self) -> Any:
        """构建本引擎的 L1 向量化指标表（计时外壳）；数据源不支持 parquet 管线时为 None。

        工厂内部已容忍「非 quan 数据源 / 无 parquet」返回 None —— 必须接受，此时
        ``_screen`` 拿到 metrics_frame=None 走原逐 Bar 路径，输出与优化前完全一致。
        """
        with self.perf.record("build_l1_metrics"):
            return build_l1_metrics_cache(
                self.store, self.candidates, self.screener_config, self.timeline,
                index_history=self.index_history,
            )

    def _l1_cache_key(self) -> tuple:
        """共享槽的匹配键：数据源路径 + cfg 指纹 + 时间线起止 + 候选池规模。

        同一作业的 N 个引擎由同一 builder 用同一 store / ScreenerConfig / 日期区间
        构造，键必然相同；键不同（理论不应发生）时槽会覆盖重建，避免口径错配。
        """
        try:
            cfg_key: Any = self.screener_config.to_dict()
        except Exception:  # noqa: BLE001 - 极端情况下退回 repr，仅用于比对
            cfg_key = repr(self.screener_config)
        return (
            str(getattr(self.store, "daily_path", "")),
            cfg_key,
            self.timeline[0] if self.timeline else "",
            self.timeline[-1] if self.timeline else "",
            len(self.candidates),
        )

    def _prepare_data(self) -> None:
        """数据准备（计时外壳）：读入候选清单、板块指数与交易日时间线。"""
        with self.perf.record("prepare_data"):
            self._prepare_data_impl()

    def _prepare_data_impl(self) -> None:
        """读入候选清单、板块指数与交易日时间线（不联网、不打 baostock）。

        内存关键：不再一次性把全池候选的日线读进 self.history（2G ECS 上全池
        52 万根 Bar 会 OOM）。选股由 run_screener 自己按需 load；持仓标的与
        buy_hold 参照改为用时单标的 load（见 _bars_for / _load_bars）。这里只
        保留候选元数据、指数日线与 distinct 交易日时间线，均为轻量对象。

        手工模式（``symbols`` 非空）走 ``_prepare_manual_data``：候选=用户指定代码，
        不预载 DailyPanel、不构建 L1 向量化指标表（选股漏斗整段被跳过）。
        """
        if self.manual:
            self._prepare_manual_data()
            return
        if self.store.latest_trade_date() is None:
            raise ValueError("universe 日线缓存为空，请先在选股页刷新数据")
        self.candidates = self.store.list_codes(self.screener_config.boards)
        self.name_by_code = {row.code: row.name for row in self.candidates}
        self.board_by_code = {row.code: row.board for row in self.candidates}
        codes = [row.code for row in self.candidates]
        # 全局交易日时间线：候选出现过日线的 distinct 日期 ∩ [start_date, end_date]
        # （轻量：只查日期列，不构建 Bar 对象）。
        timeline = self.store.list_trade_dates(
            codes, start=self.start_date.isoformat() if self.start_date else None,
            end=self.end_date.isoformat() if self.end_date else None,
        )
        self.timeline = sorted(set(timeline))
        # 日线面板：候选池日线预加载一次，逐日选股内存切片（不再每天重扫 parquet +
        # 重建 33 万根 Bar 且不释放 —— 本地 32G 上正是这个逐日累积导致 OOM）。
        # DailyPanel 驻留约 0.5-0.8GB；逐日窗口与 load_history(end=as_of) 逐字节一致，
        # 输出与「每天现读 parquet」完全相同，只是省掉逐日磁盘扫描 + Bar 重建。
        # QuanStore（生产数据源）预加载日线面板；UniverseStore（单测桩）无此方法时
        # 置 None，_screen 回落到每日 store.load_history（原口径，测试/无 parquet 兼容）。
        #
        # ⚠️ 内存护栏（默认关）：DailyPanel 一次性驻留 0.5-0.8GB，在内存受限的部署
        # （如 1.8G 内存的 ECS）上会和回测本身开销叠加，直接触发宿主 OOM killer 杀掉
        # uvicorn（3.3.1 上线后服务器回测反复中断的根因）。因此默认回落到原来的逐日
        # 扫描（慢但内存平缓，小内存机器跑得动）；只有在内存充裕、明确要提速的机器上
        # 才显式设 LAYERLAB_DAILY_PANEL=1 启用预加载。
        _daily_loader = getattr(self.store, "load_daily_panel", None)
        _daily_panel_enabled = os.getenv("LAYERLAB_DAILY_PANEL", "").strip() in ("1", "true", "True")
        self._daily_panel = None
        if _daily_loader is not None and _daily_panel_enabled:
            # 日线面板一次性预加载（内存护栏开启时才走），单独计时供耗时日志展示。
            with self.perf.record("load_daily_panel"):
                self._daily_panel = _daily_loader(
                    codes,
                    start=self.start_date.isoformat() if self.start_date else None,
                    end=self.end_date.isoformat() if self.end_date else None,
                )
        # 有日线的候选数（供报告展示；仅计数，不驻留 Bar）。
        self.codes_with_daily = self.store.count_codes_with_daily(codes)
        if not self.codes_with_daily or not self.timeline:
            raise ValueError("universe 日线缓存为空，请先在选股页刷新数据")
        # 板块指数（L0 门 + 策略大盘门）：锚定回测区间，start 前推缓冲天数字段
        # 保证回测首日往前 ≥21 根（否则 load_index「截至最新日最近 260 根」会让
        # 首日 L0 误判「不足 21 根」降级）。end 用回测区间末，避免引入未来数据。
        index_start = (
            datetime.fromisoformat(self.timeline[0]).date()
            - timedelta(days=_INDEX_LOOKBACK_BUFFER_DAYS)
        ).isoformat()
        index_end = self.timeline[-1]
        self.index_history: dict[str, list[Bar]] = {}
        # 板块指数日线预加载（L0 门 + 大盘门），整段计时（覆盖所有板块）。
        with self.perf.record("prepare_index_history"):
            for board in self.screener_config.boards:
                index_code = BOARD_INDEX[board]
                self.index_history[board] = self.store.load_index(
                    index_code, max_rows=4000,
                    start=index_start, end=index_end,
                )
        # 年化收益率「买入持有」三基准指数日线：000300/000905 不一定在 universe.db，
        # 缺失时回退 market.fetch_index_daily_by_code（内部先试 quan 缓存→baostock→tencent）。
        # 窗口与板块指数一致（start 前推 _INDEX_LOOKBACK_BUFFER_DAYS，end=timeline[-1]）。
        self._benchmark_bars: dict[str, list[Bar]] = {}
        for code in _BENCHMARK_INDEX_CODES:
            self._benchmark_bars[code] = self._load_index_series(code, index_start, index_end)
        # 持仓标的日线惰性缓存：任意时刻最多驻留一只标的的历史。
        self._held_code: str | None = None
        self._held_bars: list[Bar] = []
        # 与 _held_bars 平行的加速结构（换票时一起重建）：
        #   _held_dates：升序 date 字符串数组（供 bisect 切「截至某日」的历史）；
        #   _held_bar_by_date：{date: 当日日线 bar}（供 O(1) 取当日 bar）。
        self._held_dates: list[str] = []
        self._held_bar_by_date: dict[str, Bar] = {}
        # 板块指数升序 date 数组（供 bisect 切「<= 某日」的指数历史，替代逐元素
        # .timestamp.date().isoformat() 过滤）。
        self._index_dates: dict[str, list[str]] = {
            board: [item.date for item in bars]
            for board, bars in self.index_history.items()
        }
        # 日线换手率缓存 {code: {date: turn}}，来自 turnover_daily.parquet（做 T 准入）。
        self._turnover_cache: dict[str, dict[str, float]] | None = None
        # 向量化 L1 指标表：回测开始时用 polars 对全池一次性算好滚动指标（见
        # l1_metrics.py），之后每个选股日只切一日做阈值比较，不再逐 Bar 重建。
        # 选股日集合按 timeline（全部交易日）传给工厂：_screen 实际只在空仓日调用，
        # 但空仓分布取决于撮合过程无法预知，用全交易日集合是最坏的保守口径。
        #
        # 内存自适应门控（LAYERLAB_L1_CACHE，见 l1_metrics.resolve_l1_cache_enabled）：
        # 未设置 → 自动探测可用内存，≥512MB 才构建；不够就**不构建**、回落旧逐 Bar
        # 路径（行为与优化前完全一致，只是慢）——2G 服务器上「不 OOM」优先于「更快」。
        # 1/true/on 强制启用（本地 32G 用）；0/false/off 强制关闭（排障用）。
        # 跳过时写一条 warning 进报告，便于线上判断「为什么慢」。
        self._l1_metrics = None
        _l1_cache_key = self._l1_cache_key()
        _shared_hit = False
        _shared_value: Any = None
        if self.l1_metrics_slot is not None:
            # 复用优先：同作业前一个引擎已建好缓存时直接复用，不再跑内存门控探测
            # （缓存已占用内存，复用它不增加占用；否则可用内存被这份缓存吃掉后，后续
            # 账户会误判「内存不足」回落旧路径，造成同作业账户间口径不一致）。
            _shared_hit, _shared_value = self.l1_metrics_slot.peek(_l1_cache_key)
        if _shared_hit:
            self._l1_metrics = _shared_value
        else:
            _l1_enabled, _l1_note = resolve_l1_cache_enabled(
                concurrent_caches=getattr(self, "_l1_cache_concurrent_caches", 1),
            )
            if _l1_note:
                self._l1_gate_note = _l1_note
                self.warnings.append(_l1_note)
            if _l1_enabled:
                if self.l1_metrics_slot is not None:
                    # 作业级共享：同作业 N 个引擎只构建/驻留一份（构建口径单源，内存不随
                    # 账户数放大）。第一个引擎构建，其余引擎在构造期直接复用同一对象。
                    self._l1_metrics = self.l1_metrics_slot.get_or_build(
                        _l1_cache_key, self._build_l1_metrics,
                    )
                else:
                    # 单账户 / 直接构造引擎（单测、脚本）：与原接线行为一致，各建各的。
                    self._l1_metrics = self._build_l1_metrics()

    def _manual_candidates(self) -> list[UniverseRow]:
        """手工候选元数据（code/board/name）：固定模式逐只查，随机模式按板块批量查。

        随机池可能上千只，逐只 ``store.get_code`` 会退化成几千次单查（conventions.md
        的性能教训）；这里随机模式改为「按池内板块各批量 list_codes 一次」再按代码
        建索引，把查询数压到「板块数（≤2）」。缺失代码表记录时用标准代码兜底（名称=代码，
        板块由 board_of 推），与固定模式同口径、不阻断回测。
        """
        if not self.random_pick:
            rows: list[UniverseRow] = []
            for code in self.manual_symbols:
                row = self.store.get_code(code)
                name = ((row.name or "").strip() if row else "") or code
                rows.append(UniverseRow(code=code, board=board_of(code), name=name))
            return rows
        by_board: dict[str, dict[str, UniverseRow]] = {}
        for board in sorted({board_of(code) for code in self.manual_symbols}):
            by_board[board] = {
                row.code: row for row in self.store.list_codes([board])
            }
        result: list[UniverseRow] = []
        for code in self.manual_symbols:
            row = by_board.get(board_of(code), {}).get(code)
            name = ((row.name or "").strip() if row else "") or code
            result.append(UniverseRow(code=code, board=board_of(code), name=name))
        return result

    def _prepare_manual_data(self) -> None:
        """手工/随机选股模式的数据准备：候选池 + 单标的日线 + 板块指数 + 数据提示。

        与漏斗模式的区别只有「候选从哪来」：
        - 固定模式候选 = 用户指定的 ``symbols``；随机模式候选 = 板块池（``universe``，
          API 已按 ``resolve_random_universe`` 解析为「板块内至少有一根日线」的标准代码）。
          两者都不读全池 ``list_codes`` 跑 L0→L4；
        - 不预载 DailyPanel、不构建 L1 向量化指标表（L0→L4 整段被跳过）；
        - 交易日时间线仍是这批标的的 distinct 交易日 ∩ [start, end]（与漏斗同口径）；
        - 指数日线仍要载入：大盘门（index_gate=auto）与 ETF beta 腿趋势信号都要用，
          gate=off 时也载入（beta 腿不能因此静默失效）。

        随机模式与固定模式的**唯一**数据准备差异：随机池可能上千只，**不预载全池日线**
        （会把漏斗当初避免的 OOM 原样请回来），改为持仓/首仓时按需单只加载
        （``_manual_bar_on``）。候选元数据、时间线、指数都还是全池口径。
        """
        if self.store.latest_trade_date() is None:
            raise ValueError("universe 日线缓存为空，请先在选股页刷新数据")
        # -- 候选：固定手工标的 / 随机池（缺失代码表记录时用标准代码兜底，不阻断回测）
        candidates = self._manual_candidates()
        self.candidates = candidates
        self.name_by_code = {row.code: row.name for row in self.candidates}
        self.board_by_code = {row.code: row.board for row in self.candidates}
        codes = [row.code for row in self.candidates]
        # -- 交易日时间线：这批标的出现日线的 distinct 日期 ∩ [start, end] ----------
        # 只查日期列（不构建 Bar），随机池上千只也是一次轻量 IN 查询。
        timeline = self.store.list_trade_dates(
            codes, start=self.start_date.isoformat() if self.start_date else None,
            end=self.end_date.isoformat() if self.end_date else None,
        )
        self.timeline = sorted(set(timeline))
        if not self.timeline:
            raise ValueError(
                "所选标的在回测区间内没有日线数据，请检查代码/板块与起止日期"
            )
        # 手工/随机模式不做全池向量化：DailyPanel/L1 指标表都跳过（L0→L4 整段跳过）。
        self._daily_panel = None
        self._l1_metrics = None
        self._turnover_cache = None
        # -- 单标的日线：固定模式逐只预载（数量少）；随机模式不预载（池可能上千只，
        #    预载=把漏斗避免的 OOM 请回来），改持仓/首仓时按需加载（_manual_bar_on）。
        self._manual_bars: dict[str, list[Bar]] = {}
        self._manual_dates: dict[str, list[str]] = {}
        self._manual_bar_by_date: dict[str, dict[str, Bar]] = {}
        if not self.random_pick:
            for code in codes:
                bars = self._load_bars(code)
                if not bars:
                    raise ValueError(
                        f"手工标的 {code} 在回测区间内没有日线数据，请检查代码与起止日期"
                    )
                self._manual_bars[code] = bars
        elif not self.store.count_codes_with_daily(codes):
            # 随机池里一只有日线的都没有 → 与「手工标的无日线」同口径直接报错，
            # 不让回测静默跑成「永远选不到票」。
            raise ValueError(
                "随机选股池内没有任何标的在回测区间内有日线数据，请检查板块与起止日期"
            )
        self.codes_with_daily = len(self._manual_bars) or self.store.count_codes_with_daily(codes)
        for code, bars in self._manual_bars.items():
            self._manual_dates[code] = [bar.date for bar in bars]
            self._manual_bar_by_date[code] = {bar.date: bar for bar in bars}
        self._held_code = None
        self._held_bars = []
        self._held_dates: list[str] = []
        self._held_bar_by_date: dict[str, Bar] = {}
        # as-of 当日可用池：``_manual_available_codes`` 按 as_of 日期 memoize 的结果，
        # 以及「起始日可用标的数」（报告血缘 as_of_pool_size）。起始日池子在数据准备阶段
        # 一次性算好——``_prepare_manual_data`` 无论全量跑还是续传重建引擎都会执行，保证
        # 两边 data_info.selection.as_of_pool_size 一致（续传等价性比对 selection 用）。
        # 这里只做**一次**单日批量查询（as_of=timeline[0]，只碰单日 Bar、用完即弃），
        # 不预载全池多年历史（随机模式 lazy-load 刻意避免的 OOM 不因此回归）。
        self._asof_pool_cache: dict[str, list[str]] = {}
        self._asof_start_pool_size: int | None = None
        if self.random_pick and self.timeline:
            self._asof_start_pool_size = len(
                self._manual_available_codes(self.timeline[0])
            )
        # -- 板块指数：候选涉及板块 + ETF beta 腿固定创业板块指 -------------------
        index_start = (
            datetime.fromisoformat(self.timeline[0]).date()
            - timedelta(days=_INDEX_LOOKBACK_BUFFER_DAYS)
        ).isoformat()
        index_end = self.timeline[-1]
        boards = sorted({self.board_by_code.get(code, "") for code in codes})
        boards = [board for board in boards if board]
        if self.etf_enabled and self._beta_index_board not in boards:
            boards.append(self._beta_index_board)
        self.index_history: dict[str, list[Bar]] = {}
        with self.perf.record("prepare_index_history"):
            for board in boards:
                index_code = BOARD_INDEX.get(board)
                if not index_code:
                    continue
                self.index_history[board] = self.store.load_index(
                    index_code, max_rows=4000, start=index_start, end=index_end,
                )
        self._index_dates: dict[str, list[str]] = {
            board: [item.date for item in bars]
            for board, bars in self.index_history.items()
        }
        # -- 三基准「买入持有」指数（与漏斗同口径；缺失时占位 0.0，不抛错） --------
        self._benchmark_bars: dict[str, list[Bar]] = {}
        for code in _BENCHMARK_INDEX_CODES:
            self._benchmark_bars[code] = self._load_index_series(code, index_start, index_end)
        # -- 数据覆盖提示（只加文案，不改行为） ---------------------------------
        self._warn_manual_data_coverage()

    def _warn_manual_data_coverage(self) -> None:
        """手工模式数据覆盖提示：无换手率 / 指数滞后 / 指数不足 21 根。

        「只加文案不改行为」：这些数据缺陷本身已由各消费方优雅降级（做 T 准入自然
        不通过、大盘门按既有口径保守关门），这里只是把「为什么没做 T / 为什么没建仓」
        显式写进报告，避免用户以为策略失效。
        """
        # 随机池可能上千只：逐只查 turnover 摘要 = 几千次单查（conventions.md 教训），
        # 且随机模式本就不保证每只都有换手（做 T 准入自然按标的降级）。这里跳过全池
        # 扫描，不产「无换手率」warning（换手缺失的影响已由逐标的准入降级体现）。
        missing_turnover = [] if self.random_pick else [
            code for code in self.manual_symbols
            if not (self.store.turnover_summary(code) or {}).get("last_date")
        ]
        if missing_turnover:
            self.warnings.append(
                f"手工标的无日线换手率数据（{len(missing_turnover)}/{len(self.manual_symbols)} 只）："
                "做 T 准入的换手条件无法满足，T 交易不会触发"
            )
        last_day = self.timeline[-1]
        for board, bars in self.index_history.items():
            index_code = BOARD_INDEX.get(board) or ""
            if not bars:
                self.warnings.append(
                    f"板块指数 {index_code}（{board}）无日线数据：大盘门降级为开门"
                    + ("；ETF beta 腿趋势信号同样无数据" if self.etf_enabled else "")
                )
                continue
            if bars[-1].date < last_day:
                self.warnings.append(
                    f"板块指数 {index_code}（{board}）日线仅到 {bars[-1].date}"
                    f"（回测末日 {last_day}）：大盘门沿用截至该日的指数数据"
                )
            if len(bars) < 21:
                self.warnings.append(
                    f"板块指数 {index_code}（{board}）可用日线不足 21 根（当前 {len(bars)} 根）："
                    "大盘门按保守关门处理"
                )

    def _load_index_series(self, code: str, index_start: str, index_end: str) -> list[Bar]:
        """加载指定指数日线：优先 store（universe.db / quan parquet），空时回退 market。

        若 ``self.store.load_index`` 返回空且 ``self.market`` 具备
        ``fetch_index_daily_by_code``（内部先试 quan 缓存→baostock→tencent），
        用其兜底；任何异常都降级为空列表（三基准缺数据时占位 0.0，不抛错）。
        """
        with self.perf.record("load_index_series", detail={"code": code}):
            bars = self.store.load_index(code, max_rows=4000, start=index_start, end=index_end)
            if not bars and self.market is not None and hasattr(self.market, "fetch_index_daily_by_code"):
                try:
                    fetched, _ = self.market.fetch_index_daily_by_code(code, index_start, index_end)
                    bars = list(fetched or [])
                except Exception:
                    bars = []
            return bars

    def _compute_buy_hold_benchmarks(self) -> list[dict[str, Any]]:
        """三基准买入持有收益（供年化收益率对比）；空时间线返回空列表。"""
        return compute_buy_hold_benchmarks(
            getattr(self, "_benchmark_bars", {}), self.timeline,
        )

    def _load_bars(self, code: str) -> list[Bar]:
        """单标的日线：覆盖「回测区间 + 起点前推缓冲」的窗口（按需单只加载）。

        长区间回测的关键：不能只取「截至最新交易日的最近 260 根」——那样回测前半段
        的一天在 tail 窗口之外，持仓回放拿不到 bar、信号/撮合直接静默停摆。
        这里显式按 [timeline[0]-缓冲, timeline[-1]] 取窗口，回测任意一天都有历史。

        做 T 准入需要日线换手率，而 quan 源日线无换手字段（turnover_rate 恒 None），
        这里从 turnover_daily.parquet（BaoStock 日线 turn，见 gen_turnover_parquet.py）
        按日期填充——与模拟盘实时快照换手同口径（架构原则 1）。
        """
        # 手工模式的数据准备阶段已按同一窗口预载过日线，直接复用（避免同一只标的重读）。
        manual_bars = getattr(self, "_manual_bars", None)
        if manual_bars and code in manual_bars:
            return manual_bars[code]
        with self.perf.record("load_bars", detail={"code": code}):
            start = end = None
            if self.timeline:
                start = (
                    datetime.fromisoformat(self.timeline[0]).date()
                    - timedelta(days=_DAILY_LOOKBACK_BUFFER_DAYS)
                ).isoformat()
                end = self.timeline[-1]
            bars = self.store.load_history(
                [code], max_rows=_DAILY_WINDOW_MAX_ROWS, start=start, end=end,
            ).get(code, [])
            turn_map = self._daily_turnover(code)
            if turn_map:
                for bar in bars:
                    if bar.turnover_rate is None:
                        bar.turnover_rate = turn_map.get(bar.date)
            return bars

    def _daily_turnover(self, code: str) -> dict[str, float]:
        """某标的的 {date: 当日日线换手率}，来自同目录 turnover_daily.parquet（懒加载）。

        parquet 的 code 是 BaoStock 前缀码（sz.301366），入缓存前归一化为纯码，
        与 quan 全链路 6 位纯码对齐（否则整表 miss、做 T 准入换手全降级）。
        """
        if self._turnover_cache is None:
            self._turnover_cache = {}
            turn_path = self.store.turnover_path if hasattr(self.store, "turnover_path") else None
            if turn_path and Path(turn_path).exists():
                pl = self.store._pl
                df = pl.read_parquet(turn_path)
                for row in df.iter_rows(named=True):
                    raw = str(row["code"])
                    key = raw.split(".")[-1] if "." in raw else raw
                    self._turnover_cache.setdefault(key, {})[
                        str(row["date"])[:10]
                    ] = float(row["turnover"])
        lookup = str(code)
        return self._turnover_cache.get(
            lookup.split(".")[-1] if "." in lookup else lookup, {}
        )

    def _bars_for(self, code: str | None) -> list[Bar]:
        """当前持仓标的的日线，带单条目缓存（换票时自然替换）。

        同时维护两个平行加速结构（换票时一起重建）：
        - ``_held_dates``：升序 date 数组，供 run 循环用 bisect 切「截至某日」历史，
          替代每根 5 分钟 bar 对全量 bars 的线性重过滤；
        - ``_held_bar_by_date``：{date: bar}，供 O(1) 取当日日线，
          替代 run 循环里 ``next((i for i in bars if i.date==date), None)`` 的全量扫描。
        """
        if not code:
            return []
        if self._held_code == code:
            return self._held_bars
        bars = self._load_bars(code)
        self._held_code = code
        self._held_bars = bars
        # bars 由 load_history 返回即按日期升序（每日一根），直接建平行索引。
        self._held_dates = [item.date for item in bars]
        self._held_bar_by_date = {item.date: item for item in bars}
        return bars

    def _intraday_for(self, code: str | None) -> list[Bar]:
        """当前持仓标的的 5 分钟 bar，带单条目缓存（换票时自然替换）。

        只取回测区间内的分钟数据（start/end 下推），**不设 max_rows 上限**：长区间
        回测里持仓可能发生在区间任意位置，若按「最近 2400 根」截断，中段持仓会拿不到
        当日分钟 bar → 做 T 静默降级。单只标的全区间约 2 万根 Bar，内存可接受。
        """
        if not code or self.quan is None:
            return []
        if self._held_m5_code == code:
            return self._held_m5_bars
        # 只对 cache-miss（真去读 5 分钟数据）计时，命中单条目缓存不计。
        with self.perf.record("load_intraday_m5", detail={"code": code}):
            start = self.start_date.isoformat() if self.start_date else None
            end = self.end_date.isoformat() if self.end_date else None
            bars = self.quan.load_minute5(code, max_rows=None, start=start, end=end)
            self._held_m5_code = code
            self._held_m5_bars = bars
            return bars

    def _intraday_by_date(self, code: str) -> dict[str, list[Bar]]:
        """某标的的 {date: [5分钟bar]}，供 run() 按日取当日分钟序列。"""
        by_date: dict[str, list[Bar]] = defaultdict(list)
        for bar in self._intraday_for(code):
            by_date[bar.date].append(bar)
        return by_date

    # -- 与 BacktestEngine 一致的轮次记账 --------------------------------

    def _note_entry_requests(self, requests: list[OrderRequest], intraday_available: bool) -> None:
        """记录待建仓首仓的执行口径（发单时点归因），首笔成交时由 _new_round 消费。

        只认两条首仓路径的稳定 reason：尾盘首笔（盘中发单，必有 5 分钟数据）与
        换票日首笔（日线收盘信号，是否降级取决于发单当日有无 5 分钟数据）。
        加仓 / 做T / 风控单的 reason 不匹配，天然跳过；同日去重保证最多记一笔。
        """
        for request in requests:
            if request.side != "BUY":
                continue
            if request.reason == "尾盘首笔":
                self._pending_entry_no_intraday = False
                return
            if request.reason == "换票日首笔":
                self._pending_entry_no_intraday = not intraday_available
                return

    def _new_round(self, fill: Fill, session_index: int) -> None:
        screen_snapshot = self._screen_by_symbol.get(fill.symbol) or {}
        # 首仓执行口径（前端在轮次行打「日线执行」徽标）：
        # - intraday：尾盘首笔（14:30–14:50 盘中发单、下一 5 分钟 bar 成交）；
        # - daily：换票日首笔（日线收盘信号、次一交易日开盘成交）；
        # - manual：回测起始日手工开盘价强制建仓（不过大盘门）；
        # - None：未知 reason 兜底（前端不渲染徽标）。reason 是策略侧稳定常量。
        reason = fill.reason or ""
        if reason == "尾盘首笔":
            entry_path = "intraday"
        elif reason == "换票日首笔":
            entry_path = "daily"
        elif "手工" in reason:
            entry_path = "manual"
        else:
            entry_path = None
        self.current_round = {
            "id": f"R{len(self.rounds) + 1:03d}", "symbol": fill.symbol,
            "name": self.name_by_code.get(fill.symbol, ""),
            "board": self.board_by_code.get(fill.symbol, ""),
            "chg20d_at_select": self._chg20d_at_select.get(fill.symbol),
            "screen": screen_snapshot,
            # 本轮选中的名次（请求名次 / 实际名次，eligible 不足时回退第一名）；
            # 前端在轮次卡片与换票轨迹里展示「第 N 名」。
            "pick_index": screen_snapshot.get("pick_index"),
            "pick_rank": screen_snapshot.get("pick_rank"),
            "start_date": fill.timestamp[:10], "end_date": None, "status": "OPEN",
            "start_equity": money(self.account.equity + fill.total_fee),
            "installment_count": 0, "invested": 0.0, "max_invested": 0.0,
            # ETF beta 腿峰值占用资金：轮次收益率分母的第二腿（_decompose_round 闭合时写入，
            # round_return_rate 用）。ETF 关闭 / 无 ETF 腿时保持 0.0（向后兼容单腿口径）。
            "max_beta_invested": 0.0,
            "max_float_loss": 0.0, "float_loss_at_2_4m": None,
            "float_loss_pct_at_2_4m": None, "float_loss_over_6_23pct": False,
            "deep_loss_start_date": None, "deep_loss_recovery_days": None,
            "deep_loss_threshold": self.config.deep_loss_threshold,
            "t_net_profit_start": self.account.t_net_profit,
            "t_net_profit": 0.0, "pnl": 0.0, "close_reason": None,
            # 首仓执行口径与降级归因：entry_no_intraday 仅对 daily 路径有意义
            # （True=发单当日无 5 分钟数据 → 整轮无盘中做T、加仓全走次日开盘）。
            "entry_path": entry_path,
            "entry_no_intraday": (
                self._pending_entry_no_intraday if entry_path == "daily" else None
            ),
            # 轮内闲置资金逆回购利息（逐日计提累计，口径见 _decompose_round /
            # decompose_round_pnl）：个股腿残差已剔除，前端单独列示。
            "repo_in_round": 0.0,
            "_deep_loss_start_session": None,
        }
        self.strategy.round_t_start = self.account.t_net_profit
        self.events.append({"date": fill.timestamp, "type": "ROUND_START", "round_id": self.current_round["id"]})

    def _update_round(self, bar: Bar, session_index: int) -> None:
        position = self.account.position(bar.symbol)
        invested = position.permanent_cost
        floating = position.permanent_qty * bar.close - invested
        self.max_invested = max(self.max_invested, invested)
        self.max_float_loss = max(self.max_float_loss, -floating)
        if not self.current_round:
            return
        item = self.current_round
        item["installment_count"] = self.account.sequence_index
        item["invested"] = money(invested)
        item["max_invested"] = money(max(item["max_invested"], invested))
        item["max_float_loss"] = money(max(item["max_float_loss"], -floating))
        item["t_net_profit"] = money(self.account.t_net_profit - item["t_net_profit_start"])
        if invested > 0:
            loss_pct = floating / invested
            if invested >= 2_400_000 and item["float_loss_at_2_4m"] is None:
                item["float_loss_at_2_4m"] = money(floating)
                item["float_loss_pct_at_2_4m"] = loss_pct
                self.events.append({
                    "date": bar.date, "type": "INVESTED_2_4M", "float_loss": money(floating),
                    "float_loss_pct": loss_pct, "round_id": item["id"],
                })
            if loss_pct <= self.config.deep_loss_threshold and item["deep_loss_start_date"] is None:
                item["deep_loss_start_date"] = bar.date
                item["_deep_loss_start_session"] = session_index
            if (
                item["deep_loss_start_date"] is not None and item["deep_loss_recovery_days"] is None
                and floating >= 0 and session_index > item["_deep_loss_start_session"]
            ):
                item["deep_loss_recovery_days"] = session_index - item["_deep_loss_start_session"]

    # -- 轮次盈亏分腿（个股 / ETF beta / 轮内提现）------------------------

    def _previous_trading_day(self, day: str) -> str | None:
        """轮次建仓日的前一交易日（beta 市值基准取该日收盘）。"""
        position = self._timeline_index.get(day)
        if position is None or position <= 0:
            return None
        return self.timeline[position - 1]

    def _current_beta_value(self) -> float:
        """当前**全部** ETF beta 腿市值合计（各腿按最近一次收盘价盯市）。

        口径与写入 ``equity_curve[].beta_value`` 完全一致：遍历 ``account.positions``
        里所有 ``beta_qty > 0`` 的持仓求和 ``beta_qty * last_price``。cash_parking
        模式可同时持有多只补位 ETF，若只取「活跃腿」，闭合日其余腿的市值会被当成
        ETF 亏损、个股腿作为残差被同等放大（报告 1bd2419b 的 R003/R004/R005）。
        无 beta 持仓返回 0.0。
        """
        return money(sum(
            position.beta_qty * position.last_price
            for position in self.account.positions.values()
            if position.beta_qty > 0
        ))

    def _decompose_round(self, item: dict[str, Any], end_date: str | None) -> None:
        """轮次闭合 / 收尾时写入分腿字段（口径见 ``decompose_round_pnl``）。

        与读时离线重算同一套恒等式：``stock_pnl = pnl + 轮内提现 - ETF腿 - 轮内逆回购``，
        ETF 腿 = 末日市值 - 建仓日市值 - 买入现金流 + 卖出现金流；起点取建仓日当日
        （与 ``start_equity`` 时点对齐），建仓日当天成交不计入现金流。
        """
        start = str(item.get("start_date") or "")
        end = str(end_date or item.get("end_date") or "")
        if not start or not end or item.get("pnl") is None:
            return
        previous = self._previous_trading_day(start)
        # ETF beta 腿峰值占用资金：轮次收益率分母要含这一腿（round_return_rate），
        # 否则 ETF 腿利润被个股腿-only 的 max_invested 放大（R006 虚高到 401%）。
        item["max_beta_invested"] = beta_peak_capital(
            self._beta_fills, start, end, previous_day=previous,
        )
        # 起点对齐 start_equity（首笔个股买入成交后的权益，已含建仓日 ETF 市值）：
        # 取建仓日当日收盘 beta 市值，而非前一交易日；建仓日当天的 ETF 成交也已含在
        # start_equity 里，不再计入现金流，否则重复扣减、把 ETF 日内盈亏记到个股腿。
        # （beta_peak_capital 仍用前一交易日 previous，那是资金占用峰值口径，不改。）
        beta_start = money(self._beta_value_by_date.get(start, 0.0))
        if end in self._beta_value_by_date:
            beta_end = money(self._beta_value_by_date[end])
        else:
            # 轮次在当天盘中闭合：当日净值点尚未追加，用当前**全部 beta 腿**市值合计
            # （各腿按 ETF 当日收盘价盯市，与随后写入 equity_curve 的 beta_value 同口径）。
            # 只看活跃腿会把多补位 ETF 同持时其余腿的市值误记成 ETF 亏损（v3 修复）。
            beta_end = self._current_beta_value()
        buy, sell = _beta_fill_cash_flows(self._beta_fills, start, end, include_start=False)
        beta_pnl = money(beta_end - beta_start - buy + sell)
        withdraw = _round_withdraw_total(self.account.withdrawals, start, end)
        repo_in_round = money(item.get("repo_in_round", 0.0))
        item["repo_in_round"] = repo_in_round
        item["withdraw_in_round"] = withdraw
        item["beta_pnl"] = beta_pnl
        # 个股腿残差剔除轮内逆回购利息：权益变化里混入了闲置资金利息，
        # 那不属于个股（也非 ETF 腿），单独列 repo_in_round，个股腿只留真实个股盈亏。
        item["stock_pnl"] = money(float(item["pnl"]) + withdraw - beta_pnl - repo_in_round)
        item["pnl_split_version"] = PNL_SPLIT_VERSION

    def _build_close_diagnostic(self, close_fill: Fill | None, bar: Bar) -> dict[str, Any]:
        """轮次闭合时的「止盈执行诊断」：拆出信号价 → 成交价 的落差。

        用户困惑「价格轨收益达到 15%，实际只落袋 8.81%」的根因是：15% 是**决策 K 线
        收盘价**相对持仓成本的浮盈（``strategy._returns``），而成交走下一根 bar 的
        开盘价（含滑点），再扣掉双边费用。这里把三个口径都记下来，报告页直接展示：
        - ``signal_price`` / ``signal_return``：判定清仓那根 K 线的 close 与当时的价格轨收益；
        - ``fill_price`` / ``fill_time``：实际成交价与时间（出场 bar）；
        - ``execution_gap``：signal_price → fill_price 的落差（负 = 出场比信号价低）；
        - ``return_gap``：信号收益 → 轮次账户收益（pnl / 峰值投入）的总落差。

        缺信号（旧状态续跑 / 日线路径未触发 ``_set_close_signal``）时优雅降级，
        只返回成交侧能算的字段，不抛错。
        """
        signal = self.strategy._close_signal
        diagnostic: dict[str, Any] = {}
        if close_fill is not None:
            diagnostic["fill_price"] = close_fill.price
            diagnostic["fill_time"] = close_fill.timestamp
        if signal:
            diagnostic.update(signal)
            if close_fill is not None and signal.get("signal_price"):
                # 执行落差：成交价相对信号价的偏移（负 = 出场比信号价低，收益被吃掉）。
                diagnostic["execution_gap"] = close_fill.price / signal["signal_price"] - 1
        item = self.current_round
        if item:
            # 轮次收益率分母含两腿（个股腿 max_invested + ETF 腿 max_beta_invested，
            # 由 _decompose_round 先行写入），与轮次行 return_rate / 模拟盘同口径。
            round_return = round_return_rate(
                item.get("pnl"), item.get("max_invested"),
                item.get("max_beta_invested"),
            )
            diagnostic["round_return"] = round_return
            if signal and signal.get("price_return") is not None and round_return is not None:
                diagnostic["return_gap"] = round_return - signal["price_return"]
        return diagnostic

    def _handle_fills(self, fills: list[Fill], session_index: int, bar: Bar) -> None:
        close_fill: Fill | None = None
        for fill in fills:
            _normalize_fill_timestamp(fill, bar)
            if fill.side == "BUY" and fill.purpose == "PERMANENT" and self.current_round is None:
                self._new_round(fill, session_index)
            # 给该笔成交打上所属轮次 id：首笔永久仓 BUY 先建 current_round 再打标；
            # 同一 bar 内 current_round 在循环结束前不会清空（轮次闭合在循环外），
            # 故该 bar 所有成交都归属当前轮，符合日线口径。
            if self.current_round is not None:
                fill.round_id = self.current_round["id"]
            self.strategy.on_fill(fill, session_index)
            self.events.append({
                "date": fill.timestamp, "type": "FILL", "fill_id": fill.id,
                "side": fill.side, "purpose": fill.purpose, "quantity": fill.quantity,
                "price": fill.price, "fee": fill.total_fee,
            })
            if fill.side == "SELL" and fill.purpose in ("PERMANENT", "T"):
                # 记最后一笔卖出成交：轮次闭合时它就是「实际出场价」，用于止盈执行诊断。
                close_fill = fill
            self._update_round(bar, session_index)
        position = self.account.position(bar.symbol)
        if self.current_round and position.total_qty == 0:
            item = self.current_round
            item["status"] = "CLOSED"
            item["end_date"] = bar.date
            item["pnl"] = money(self.account.equity - item["start_equity"])
            item["close_reason"] = self.strategy.close_reason or "整体止盈/事件熔断"
            item["t_net_profit"] = money(self.account.t_net_profit - item["t_net_profit_start"])
            # 先分腿（写入 max_beta_invested / beta_pnl / stock_pnl 等），再构建止盈执行
            # 诊断——诊断里的 round_return 分母要含 ETF 腿峰值占用资金（round_return_rate）。
            self._decompose_round(item, bar.date)
            item["close_diagnostic"] = self._build_close_diagnostic(close_fill, bar)
            item.pop("_deep_loss_start_session", None)
            self.events.append({
                "date": bar.date, "type": "ROUND_CLOSED", "round_id": item["id"],
                "pnl": item["pnl"], "reason": item["close_reason"],
            })
            self.rounds.append(item)
            self.current_round = None
            self.strategy.reset_round(self.account)
            # 轮次闭合：清掉当前持有标的，让收盘重筛（对齐 rotation v2「清仓后重新选股」）。
            self._round_just_closed = True

    def _submit(self, requests, timestamp: datetime) -> None:
        submit_split_requests(self.account, requests, timestamp, self.events, self.warnings)

    # -- 选股 ------------------------------------------------------------

    def _manual_gate_for_board(
        self, board: str, as_of: str,
    ) -> tuple[bool, str | None, dict[str, Any]]:
        """手工模式复刻 strategy.on_daily 的大盘门判定（单一真相源：同一口径）。

        与 ``LayeredTStrategy.on_daily`` 首仓判定逐字对齐：
        - 指数历史为空 → 开门（降级，不阻断建仓）；
        - 非空但不足 21 根 → 关门（保守）；
        - ≥21 根 → 20 日收益 ``last / [-21] - 1 < 0`` 才开门。

        ``index_gate="off"`` 时不看指数直接开门（但 ret20 仍算出来供报告展示）。
        返回 ``(gate_open, wait_reason, gate_detail)``。
        """
        index_code = BOARD_INDEX.get(board) or ""
        bars = self.index_history.get(board) or []
        dates = self._index_dates.get(board) or []
        upto = bars[: bisect_right(dates, as_of)]
        ret20: float | None = None
        if upto:
            if len(upto) >= 21 and upto[-21].close > 0:
                ret20 = upto[-1].close / upto[-21].close - 1
            elif len(upto) >= 21:
                ret20 = None
        policy_off = self.index_gate_policy == "off"
        if policy_off:
            return True, None, {"ret20": ret20, "open": True, "bypass": False, "policy": "off"}
        if not upto:
            return True, None, {"ret20": None, "open": True, "bypass": False}
        if len(upto) < 21:
            reason = (
                f"板块指数 {index_code}（{board}）日线不足 21 根（当前 {len(upto)} 根），"
                "大盘门保守关门"
            )
            return False, reason, {"ret20": None, "open": False, "bypass": False}
        if ret20 is not None and ret20 < 0:
            return True, None, {"ret20": ret20, "open": True, "bypass": False}
        reason = (
            f"板块指数 {index_code}（{board}）20 日收益 "
            f"{ret20 * 100:.2f}% ≥ 0，大盘门关闭" if ret20 is not None
            else f"板块指数 {index_code}（{board}）20 日收益无法计算，大盘门关闭"
        )
        return False, reason, {"ret20": ret20, "open": False, "bypass": False}

    def _manual_available_codes(self, as_of: str) -> list[str]:
        """随机池里「as_of 当天真实有日线」的标的（已上市、未停牌），保持输入顺序。

        随机选股的轻量 as-of 过滤：默认静态池是「当前有日线的全部标的」，跑到早期年份
        会抽中「当天还没上市/停牌」的票（如 301580 在 2020-01-02 无日线），触发
        「无日线跳过建仓」warning 并回落。这里把候选收窄到**当天真实有日线**的子集，
        使抽样符合历史真实、那条 warning 自然消失。

        性能（随机池上千只，绝不做「逐只全历史」的昂贵查询/加载）：
        - **一次**批量查询只取 as_of **当天**的日线（``_load_bars_window`` 传
          start=end=as_of），返回「当天有数据的 code 集合」——只碰 ~池大小 根单日 Bar
          （约 MB 级、用完即弃），**不**把全池多年历史请回内存（那是随机模式 lazy-load
          刻意避免的 OOM）。
        - 已被持仓/chg20d 按需载入缓存的 code 仍优先走内存（``_manual_bar_by_date``），
          批量查询覆盖剩下的，避免重复加载已驻留的标的。
        - 结果按 as_of 日期 memoize（``_asof_pool_cache``），同一天重入直接命中；
          只在「首仓日 / 每轮平仓后的选股日」调用（随机模式每天最多一次），非逐日调用。
        - 输入顺序严格等于 ``manual_symbols``：同参数同 as_of 结果确定，续传对齐依赖它。
        """
        as_of_text = str(as_of)[:10]
        cache = self._asof_pool_cache
        cached = cache.get(as_of_text)
        if cached is not None:
            return cached
        # 已驻留缓存（持仓/chg20d 之前按需载入过）的 code：纯内存判断。
        available_set: set[str] = {
            code for code, by_date in self._manual_bar_by_date.items()
            if as_of_text in by_date
        }
        # 剩下的 code 一次性批量取「as_of 当天」的单日日线（start=end=as_of → 每只最多
        # 1 根），只碰单日 Bar、不加载多年历史。_load_bars_window 返回 {code: [Bar]}，
        # 空列表 = 当天无数据（未上市/停牌）→ 排除。
        rest = [code for code in self.manual_symbols if code not in available_set]
        if rest:
            day_bars = self._load_bars_window(rest, as_of_text, as_of_text)
            available_set.update(
                code for code, bars in day_bars.items() if bars
            )
        # 严格按 manual_symbols 顺序输出（确定性，供续传对齐）。
        available = [code for code in self.manual_symbols if code in available_set]
        cache[as_of_text] = available
        return available

    def _load_bars_window(
        self, codes: list[str], start: str, end: str,
    ) -> dict[str, list[Bar]]:
        """批量取这批标的 [start, end] 窗口的日线（随机模式 as-of 当天可用池专用）。

        与 ``_load_bars``（单标的、回测全窗口、填换手、驻留缓存）不同：这里是一次轻量
        批量查询、**不**填换手（as-of 只判当天有无数据，不用换手）、**不**驻留全池缓存
        （否则上千只多年历史 = 把 lazy-load 避免的 OOM 请回来）。窗口内无数据的 code
        不出现在返回里。
        """
        if not codes:
            return {}
        with self.perf.record("load_bars_window", detail={"codes": len(codes), "end": end}):
            return self.store.load_history(
                codes, max_rows=max(1, len(codes)), start=start, end=end,
            )

    def _manual_bar_on(self, code: str, date_str: str) -> Bar | None:
        """取手工/随机标的「某日」日线，按需加载并缓存（随机模式不预载全池日线）。

        固定模式 ``_manual_bar_by_date`` 在数据准备阶段已预载，直接查；随机模式池可能
        上千只，改为**首次触到某只时**单只加载（``_load_bars`` 同窗口口径）并缓存，供
        首仓/持仓分支 O(1) 取当日 bar。无日线返回 None（调用方按停牌/未上市降级）。
        """
        by_date = self._manual_bar_by_date.get(code)
        if by_date is None:
            bars = self._load_bars(code)
            by_date = {bar.date: bar for bar in bars}
            self._manual_bar_by_date[code] = by_date
            self._manual_dates[code] = [bar.date for bar in bars]
            if bars:
                self._manual_bars[code] = bars
        return by_date.get(date_str)

    def _manual_chg20d_asof(self, code: str, as_of: str) -> float | None:
        """手工/随机标的截至 as_of 的 20 日收益（不足 21 根返回 None）。

        随机模式不预载日线，这里按需加载（``_manual_bar_on`` 只缓存按 date 索引，
        chg20d 需要升序数组，故单独用 bisect 在 ``_manual_dates`` 上切）。
        """
        if self._manual_dates.get(code) is None:
            bars = self._load_bars(code)
            self._manual_bar_by_date[code] = {bar.date: bar for bar in bars}
            self._manual_dates[code] = [bar.date for bar in bars]
            if bars:
                self._manual_bars[code] = bars
        bars = self._manual_bars.get(code) or []
        dates = self._manual_dates.get(code) or []
        index = bisect_right(dates, as_of) - 1
        if index < 20:
            return None
        base = bars[index - 20].close
        if base <= 0:
            return None
        return bars[index].close / base - 1

    def _manual_candidate_snapshot(
        self, codes: list[str], as_of: str,
    ) -> list[dict[str, Any]]:
        """轨迹里的候选快照：手工标的不跑 L1-L4，字段与漏斗候选保持同构（前端兼容）。"""
        return [
            {
                "code": code,
                "name": self.name_by_code.get(code, ""),
                "board": self.board_by_code.get(code, ""),
                "chg20d": self._manual_chg20d_asof(code, as_of),
                "score": None,
                "deep_checked": False,
            }
            for code in codes
        ]

    def _screen_manual(self, as_of: str) -> dict[str, Any]:
        """手工模式「选股」：不跑 L0→L4，只做大盘门放行判定 + 取第 pick_index 只标的。

        返回键与 ``_screen`` 完全一致（``as_of/gate_open/gate/funnel/first_*/
        candidates/pick_index/pick_rank/screen_warnings``），额外 ``mode`` /
        ``wait_reason``：前者供轨迹标注来源，后者供 run() 的 WAIT 事件说明原因。
        """
        as_of_text = str(as_of)[:10]
        boards = sorted({
            self.board_by_code.get(code, "") for code in self.manual_symbols
            if self.board_by_code.get(code, "")
        })
        gate_boards: dict[str, dict[str, Any]] = {}
        gate_reasons: list[str] = []
        for board in boards:
            gate_open, reason, detail = self._manual_gate_for_board(board, as_of_text)
            gate_boards[board] = detail
            if not gate_open and reason:
                gate_reasons.append(reason)
        gate_is_open = any(entry.get("open") for entry in gate_boards.values()) if gate_boards else True
        # eligible = 大盘门放行的板块里的手工标的（保持用户输入顺序）；pick_index 在
        # eligible 内取名次，不足回退第 1 只（与漏斗的 pick_rank 语义一致）。
        # 随机模式：eligible = 「大盘门放行板块 ∩ 随机池 ∩ as-of 当天有日线」，从里头
        # **随机抽一只**（不取名次）。每轮平仓后重新进到这里 → 天然「每轮随机一只」，
        # 且不缓存上次结果。as-of 过滤把「当天还没上市/停牌」的票排除在抽样外（固定模式
        # 不动：它的池是用户手选的少数几只、已在数据准备阶段逐只预载并要求全程有日线）。
        candidate_pool = (
            self._manual_available_codes(as_of_text) if self.random_pick else self.manual_symbols
        )
        eligible = [
            code for code in candidate_pool
            if (gate_boards.get(self.board_by_code.get(code, "")) or {}).get("open", False)
        ]
        picked_rank: int | None = None
        if self.random_pick:
            first_code = self._random_choice(eligible) if eligible else ""
        else:
            if eligible:
                picked_rank = self.pick_index if len(eligible) >= self.pick_index else 1
            first_code = eligible[picked_rank - 1] if picked_rank else ""
        first_chg20d = self._manual_chg20d_asof(first_code, as_of_text) if first_code else None
        wait_reason: str | None = None
        if not eligible:
            wait_reason = (
                "大盘门关闭：" + "；".join(gate_reasons)
                if gate_reasons else "大盘门关闭，手工标的暂不建仓"
            )
        funnel = {
            "universe": len(self.manual_symbols),
            "after_l0": len(eligible),
            "after_l1": len(eligible),
            "after_l2": len(eligible),
            "after_l3": len(eligible),
            "eligible": len(eligible),
            "deep_checked": 0,
            "manual": True,
        }
        # 候选快照：固定模式列前三名次候选；随机模式只快照被抽中的那只（随机池没有
        # 「名次」概念，且逐只算 chg20d 会触发按需加载，只算被选中的那一只最省）。
        snapshot_codes = [first_code] if (self.random_pick and first_code) else eligible[: max(3, picked_rank or 0)]
        candidates = self._manual_candidate_snapshot(snapshot_codes, as_of_text)
        snapshot: dict[str, Any] = {
            "as_of": as_of_text,
            "gate_open": bool(gate_is_open),
            "gate": {"open": bool(gate_is_open), "boards": gate_boards},
            "funnel": funnel,
            "first_code": first_code,
            "first_name": self.name_by_code.get(first_code, "") if first_code else "",
            "first_chg20d": first_chg20d,
            # 随机模式不适用名次：pick_index/pick_rank 标 None（前端按「随机」展示）。
            "pick_index": None if self.random_pick else self.pick_index,
            "pick_rank": picked_rank,
            "candidates": candidates,
            "screen_warnings": list(gate_reasons),
            "mode": "random_pick" if self.random_pick else "manual_symbols",
            "wait_reason": wait_reason,
        }
        self.events.append({
            "date": as_of_text, "type": "SCREEN", "as_of": as_of_text,
            "mode": snapshot["mode"],
            "gate_open": snapshot["gate_open"], "first_code": snapshot["first_code"],
            "first_name": snapshot["first_name"], "funnel": dict(funnel),
            "eligible_count": len(eligible),
            "pick_index": snapshot["pick_index"], "pick_rank": picked_rank,
            "screen_warnings": list(gate_reasons),
        })
        return snapshot

    def _screen(self, as_of: str) -> dict[str, Any]:
        """在 as_of 时点跑一次 L0→L4（不联网），返回轻量快照。"""
        if self.manual:
            return self._screen_manual(as_of)
        # 选股名次：eligible 是 L0→L4 通过者按 (Chg20D, code) 升序的列表，
        # 取第 pick_index 名；eligible 不足该名次时回退第一名（记录实际名次 pick_rank）。
        def _compute() -> Any:
            # 计时只包真正的筛选计算：多账户共享缓存命中时 _compute 不会被调用，
            # 因此 screen_daily 只累计 cache-miss（真算），hit 不计入（口径见 perf_timing）。
            # screen_daily 是高频操作，慢样本阈值单独降到 1s。
            with self.perf.record("screen_daily", threshold=1.0, detail={"as_of": as_of}):
                return run_screener(
                    self.store, self.market, self.screener_config,
                    as_of=as_of, include_realtime=False,
                    index_history=self.index_history,
                    daily_panel=getattr(self, "_daily_panel", None),
                    # 向量化 L1 指标表：非 None 时 run_screener 走 L1 快路径；None 时
                    # （UniverseStore 单测桩 / 无 parquet 数据源）走原逐 Bar 路径。
                    metrics_frame=getattr(self, "_l1_metrics", None),
                )
        # 多账户共享缓存：同一交易日的筛选只算一次，其余账户直接复用 eligible 切片。
        result = self.screen_cache.get(as_of, _compute) if self.screen_cache is not None else _compute()
        eligible = list(result.eligible or [])
        picked_rank: int | None = None
        if eligible:
            picked_rank = self.pick_index if len(eligible) >= self.pick_index else 1
        first = eligible[picked_rank - 1] if picked_rank else None
        # 拆分本轮 warnings：全局口径声明去重进 self.warnings；逐轮决策日志留在本轮，
        # 由调用方挂到该选股日的轨迹项（否则平铺成无时间戳的一长串，无法对应轮次）。
        round_warnings = [
            warning for warning in result.warnings
            if not any(marker in warning for marker in _GLOBAL_WARNING_MARKERS)
        ]
        for warning in result.warnings:
            if any(marker in warning for marker in _GLOBAL_WARNING_MARKERS):
                if warning not in self.warnings:
                    self.warnings.append(warning)
        # 大盘门与候选前三：写入轨迹便于复盘「为什么关门 / 为什么选它」。
        # gate 只保留决策相关信息（板块 / ret20 / 是否开门 / 是否走超跌旁路），
        # 去掉 index/date 等冗余字段，避免逐日轨迹与断点检查点膨胀。
        gate_detail = {
            "open": bool(result.gate.get("open")),
            "boards": {
                str(board): {
                    "ret20": entry.get("ret20"),
                    "open": bool(entry.get("open")),
                    "bypass": bool(entry.get("bypass")),
                }
                for board, entry in (result.gate.get("boards") or {}).items()
            },
        }
        candidates = [
            {
                "code": candidate.code, "name": candidate.name, "board": candidate.board,
                "chg20d": candidate.chg20d, "score": candidate.score,
                "deep_checked": bool(candidate.deep_checked),
            }
            for candidate in (result.eligible or [])[: max(3, picked_rank or 0)]
        ]
        snapshot = {
            "as_of": result.as_of,
            "gate_open": bool(result.gate.get("open")),
            "gate": gate_detail,
            "funnel": dict(result.funnel),
            "first_code": first.code if first else "",
            "first_name": first.name if first else "",
            "first_chg20d": (first.chg20d if first else None),
            # 本轮请求的名次与实际选到的名次（eligible 不足时回退第一名）。
            # 前端在换票轨迹/轮次里展示「第 N 名」，candidates 按此高亮被选中的候选。
            "pick_index": self.pick_index,
            "pick_rank": picked_rank,
            "candidates": candidates,
            "screen_warnings": round_warnings,
        }
        self.events.append({
            "date": as_of, "type": "SCREEN", "as_of": result.as_of,
            "gate_open": snapshot["gate_open"], "first_code": snapshot["first_code"],
            "first_name": snapshot["first_name"], "funnel": dict(result.funnel),
            "eligible_count": len(eligible),
            "pick_index": self.pick_index, "pick_rank": picked_rank,
            "screen_warnings": round_warnings,
        })
        return snapshot

    def run(self, resume_state: dict[str, Any] | None = None) -> dict[str, Any]:
        has_quan = self.quan is not None
        # 口径声明按模式命名：手工回测复用同一引擎，不能沿用「漏斗轮动回测」文案。
        mode_prefix = "手工回测" if self.manual else "漏斗轮动回测"
        if has_quan:
            self.warnings.append(f"{mode_prefix}启用5分钟做T：持仓期逐根处理5分钟bar，准入换手/盘口用日线turn+代理盘口")
        else:
            self.warnings.append(f"{mode_prefix}为日线口径（无5分钟数据源），T交易与tick级风控降级")
        self.warnings.append("财务深筛已强制关闭（enable_fundamental_veto=False）：避免联网财务与未来数据")
        # 断点续传：还原引擎可变状态 + 已跑完的进度边界，跳到 cursor 之后继续。
        resume_state = resume_state or {}
        start_after = int(resume_state.get("cursor_index", -1))
        # 断点续传：检查点里带着上一段（含更早各段）的累计耗时聚合，收尾时与本段
        # collector 合并 —— 否则报告里的 screen_daily 只统计「续传后那一段」的选股计算。
        self._resume_perf_timings = dict(resume_state.get("perf_timings") or {})
        self._chg20d_at_select = dict(resume_state.get("chg20d_at_select", {}))
        self._screen_by_symbol = dict(resume_state.get("screen_by_symbol", {}))
        self._trail = list(resume_state.get("trail", []))
        self._round_just_closed = bool(resume_state.get("round_just_closed", False))
        self._beta_fills = list(resume_state.get("beta_fills", []))
        self._beta_entry_date = resume_state.get("beta_entry_date")
        self._beta_last_exit_reason = resume_state.get("beta_last_exit_reason")
        self.rounds = list(resume_state.get("rounds", []))
        self.current_round = resume_state.get("current_round")
        self.events = list(resume_state.get("events", []))
        self.warnings = list(resume_state.get("warnings", self.warnings))
        # 待建仓首仓口径归因：旧检查点无此键 → None（视为未知，不伪造标记）。
        self._pending_entry_no_intraday = resume_state.get("entry_no_intraday_pending")
        # 内存门控提示在 __init__（数据准备）时产生，续传会用检查点的 warnings 覆盖
        # self.warnings；这里单独补回，避免续传后报告丢失「已跳过 L1 向量化缓存」提示。
        if self._l1_gate_note and self._l1_gate_note not in self.warnings:
            self.warnings.append(self._l1_gate_note)
        self.max_invested = float(resume_state.get("max_invested", 0.0))
        self.max_float_loss = float(resume_state.get("max_float_loss", 0.0))
        current_symbol: str | None = resume_state.get("current_symbol")
        flat_wait_days = int(resume_state.get("flat_wait_days", 0))
        session_index = int(resume_state.get("session_index", -1))
        # 持仓标的的 5 分钟序列（按日分组），换票时重新加载
        intraday_by_date: dict[str, list[Bar]] = {}
        t_trade_count = int(resume_state.get("t_trade_count", 0))

        equity_curve: list[dict[str, Any]] = list(resume_state.get("equity_curve", []))
        used_dates: list[str] = list(resume_state.get("used_dates", []))
        # 轮次分腿基准：续传时从已跑完的净值曲线重建，保证闭合轮次的
        # beta_value_start（轮次前一日）在恢复后仍可查。
        self._beta_value_by_date = {
            str(point.get("date")): float(point.get("beta_value") or 0.0)
            for point in equity_curve if point.get("date")
        }
        total = len(self.timeline)
        for date_str in self.timeline:
            session_index += 1
            # 随机选股：每个交易日**开头固定消耗一次随机数**（含 cursor 之前的重放段）。
            # 必须放在 `session_index <= start_after: continue` 之前，否则续传重放段不
            # 消耗、随机状态与全量跑错位（详见 _advance_daily_random 的说明）。
            if self.random_pick:
                self._advance_daily_random()
            if session_index <= start_after:
                continue
            if self.hooks.get("should_cancel") and self.hooks["should_cancel"]():
                session_index -= 1
                return self._finalize(equity_curve, used_dates, status="CANCELLED")
            used_dates.append(date_str)
            # cancel_previous=False：隔夜 NEXT_OPEN 挂单要保留到次日开盘撮合（与 BacktestEngine 一致）。
            self.account.new_day(date_str, cancel_previous=False)
            # ETF beta 腿：先撮合 ETF 的隔夜单（卖出回款优先到账，再给个股建仓用）。
            # 双 ETF 时逐条腿撮合：切换日的防御腿卖单必须用自己的 bar，不能用 159915 的价格。
            if self.etf_enabled:
                for symbol in self._etf_symbols:
                    etf_bar = self._etf_bar_for(date_str, symbol)
                    if etf_bar is not None:
                        beta_fills = self.account.process_bar(etf_bar, modes={"NEXT_OPEN"})
                        self._handle_beta_fills(beta_fills, etf_bar)
                        self.account.mark(symbol, etf_bar.close)
            # 手工模式首日强制建仓：起始日提交首仓委托，随后本日 process_bar(NEXT_OPEN)
            # 以起始日开盘价成交（该笔不过大盘门）。必须在 ETF 隔夜撮合之后、持仓分支之前。
            if self.manual and self.first_day_entry and current_symbol is None:
                forced = self._manual_first_entry(date_str, intraday_by_date)
                if forced is not None:
                    current_symbol = forced
            self._current_symbol = current_symbol
            submitted_signal = False
            # 当日日线收盘门快照：仅持仓日内的 on_daily 之后被赋值；停牌日（无日线 bar）
            # 保持 None → flat-wait 分支不发门事件（无法归因时不编造）。
            daily_gate_open: bool | None = None
            if self._round_just_closed:
                # 前一交易日轮次闭合：清掉持有标的，今日收盘重新选股（rotation v2 语义）。
                current_symbol = None
                flat_wait_days = 0
                self._round_just_closed = False
            if current_symbol is not None:
                self.strategy.start_day(False)
                bars = self._bars_for(current_symbol)
                # O(1) 取当日日线（_bars_for 已建 {date: bar}），替代逐元素线性查找。
                bar = self._held_bar_by_date.get(date_str)
                if bar is not None:
                    # 跨基准一致性闸门：日线开盘价须与当日首个 5 分钟开盘价同基准。
                    # 偏差超阈说明某套数据复权/尺度坏了（如 adj_factor 倒挂），若照单
                    # 成交会跨基准撮合、凭空造出假盈亏。命中则拒单记异常，不建仓/不清仓。
                    m5_today = intraday_by_date.get(date_str) or []
                    dev = detect_cross_basis_mismatch(bar, m5_today)
                    if dev is not None and dev > CROSS_BASIS_MAX_DEV:
                        # 跨基准数据异常：放行卖出（让持仓能退出，不困住资金），
                        # 撤销买入（不让新资金建仓/加仓进幻影仓）。5 分钟做 T 仍照常，
                        # 但因买入被撤、无持仓时 on_intraday 的 T 买入也不会成交。
                        buys = self.account.cancel_open_orders(
                            "跨基准数据异常拒买", modes={"NEXT_OPEN"}, sides={"BUY"})
                        sells = self.account.process_bar(bar, modes={"NEXT_OPEN"}, sides={"SELL"})
                        self._handle_fills(sells, session_index, bar)
                        entry = {
                            "date": date_str, "symbol": current_symbol,
                            "name": self.name_by_code.get(current_symbol, ""),
                            "daily_open": price(bar.open),
                            "m5_open": price(m5_today[0].open),
                            "deviation": round(dev, 4),
                            "rejected_buys": buys,
                            "action": "日线开盘价与5分钟价跨基准异常：拒买（放行卖出）",
                        }
                        self.data_anomalies.append(entry)
                        self.events.append({
                            "date": date_str, "type": "DATA_ANOMALY",
                            "symbol": current_symbol, "deviation": round(dev, 4),
                            "daily_open": price(bar.open),
                            "m5_open": price(m5_today[0].open),
                            "rejected_buys": buys,
                        })
                    else:
                        # 日线 bar 只负责隔夜 NEXT_OPEN 撮合（漏斗建仓/加仓/清仓信号次开执行，
                        # 保留漏斗原有建仓语义）；随后 5 分钟 bar 走 NEXT_BAR 做日内 T。
                        fills = self.account.process_bar(bar, modes={"NEXT_OPEN"})
                        self._handle_fills(fills, session_index, bar)
                        self.account.cancel_open_orders("T+1开盘未成交取消", modes={"NEXT_OPEN"})
                    # 「截至当日」的日线历史：bars 升序，用 bisect 一次切到当日（含），
                    # 替代每根 5 分钟 bar 都对全量 bars 的线性重过滤。切片含当日日线，
                    # 与旧 `item.date <= date_str` 完全一致（on_daily 用 history[-1]=当日）。
                    history = bars[: bisect_right(self._held_dates, date_str)]
                    board = self.board_by_code.get(current_symbol, "")
                    # 指数历史同样一次切片到当日（含）：用预计算的升序 date 数组 bisect，
                    # 替代旧逐元素 .timestamp.date().isoformat() <= date_str 过滤（等价，
                    # 因 Bar.date 即 timestamp.date().isoformat() 的缓存值）。
                    index_dates = self._index_dates.get(board, [])
                    index_bars = self.index_history.get(board, [])
                    # 手工模式 index_gate=off：策略大盘门完全关闭 → 传空指数历史给
                    # strategy（on_daily 的「无指数数据即开门」分支），日线与 5 分钟
                    # 两条路径同口径。ETF beta 腿走 _beta_index_bars，不受此影响。
                    if self.manual and self.index_gate_policy == "off":
                        index_history: list[Bar] = []
                    else:
                        index_history = index_bars[: bisect_right(index_dates, date_str)]
                    # 5 分钟做 T：逐根喂 on_intraday（信号下一 5 分钟 bar 开盘撮合）。
                    if m5_today:
                        # 做 T 准入的振幅/换手：用「当日至今累计」而非当日全天值，避免未来函数。
                        # 盘中逐根决策时点只能看到已收盘 5 分钟 bar，全天振幅/全天换手在盘中
                        # 不可得（属未来数据）。因此随每根已收盘 m5 累积：
                        #   累计振幅 cum_amp = (当日至今 running_high - running_low) / prev_close；
                        #   累计换手 cum_turnover = 当日至今累计成交量 / 流通股本，
                        # 流通股本由当日日线反推（shares_out ≈ bar.volume / daily_turn，日线
                        # 收盘后可得口径），当天固定、只让分子（累计量）随盘中推进长大。
                        # ⚠️ daily_amplitude/daily_turnover_rate 两个入参名沿用旧名（on_daily
                        # 日线路径传的是真正的当日全天值，收盘后合法），此处盘中传的是累计值，
                        # 语义见 strategy._t_eligible 注释。
                        prev_close = bar.prev_close or bar.open
                        daily_turn = bar.turnover_rate
                        shares_out = (bar.volume / daily_turn) if daily_turn else None
                        running_high = running_low = None
                        cum_volume = 0.0
                        recent: list[Bar] = []
                        # 逐日包块计时（不是逐 bar）：一天的所有 5 分钟撮合/做 T 决策
                        # 记一次 run_intraday_loop，避免在内层 bar 循环里 record 拖慢热路径。
                        with self.perf.record("run_intraday_loop", detail={
                            "date": date_str, "symbol": current_symbol, "bars": len(m5_today),
                        }):
                            for m5_index, m5 in enumerate(m5_today):
                                m5_fills = self.account.process_bar(m5, modes={"NEXT_BAR"})
                                self._handle_fills(m5_fills, session_index, m5)
                                if self._round_just_closed:
                                    # 清仓当日不再建仓：轮动语义是「清仓→次日收盘重筛」，
                                    # 否则同日剩余 5 分钟 bar 会让策略立刻重新建仓，
                                    # 与次日清空 current_symbol 的换票逻辑冲突（持仓失去管理）。
                                    self.events.append({
                                        "date": m5.date, "type": "ENTRY_DEFERRED",
                                        "symbol": current_symbol,
                                        "reason": "清仓当日不再建仓，次日收盘重新选股",
                                    })
                                    break
                                self.account.mark(current_symbol, m5.close)
                                recent.append(m5)
                                # 随已收盘 m5 累积当日至今的 running_high/low 与累计成交量。
                                running_high = m5.high if running_high is None else max(running_high, m5.high)
                                running_low = m5.low if running_low is None else min(running_low, m5.low)
                                cum_volume += m5.volume
                                cum_amp = ((running_high - running_low) / prev_close) if prev_close else None
                                # 流通股本可反推时用「累计量/流通股本」；否则降级为 None，
                                # 让 _t_eligible 走「turnover is None → 不做T」路径（绝不退回全天值）。
                                cum_turnover = (cum_volume / shares_out) if shares_out else None
                                m5_requests = self.strategy.on_intraday(
                                    history[:-1], recent, m5, self.account,
                                    index_history=index_history, session_index=session_index,
                                    daily_amplitude=cum_amp, daily_turnover_rate=cum_turnover,
                                )
                                self._submit(m5_requests, m5.timestamp)
                                # 尾盘首笔归因：盘中发单必有 5 分钟数据，非降级路径。
                                self._note_entry_requests(m5_requests, True)
                        # 日终撤未成交的日内单（下一 5 分钟 bar 开盘模式），与 BacktestEngine 一致。
                        self.account.cancel_open_orders("日内订单日终取消", modes={"NEXT_BAR"})
                        t_trade_count += len(recent)
                    self.account.mark(current_symbol, bar.close)
                    self._update_round(bar, session_index)
                    if not self._round_just_closed:
                        requests = self.strategy.on_daily(
                            history, index_history, self.account, session_index, bool(m5_today),
                        )
                        self._submit(requests, bar.timestamp)
                        self._note_entry_requests(requests, bool(m5_today))
                        # 当日日线收盘门的判定快照：待建仓且当晚无首笔信号时，
                        # flat-wait 分支用它归因「为什么没发首仓单」（ENTRY_GATE_BLOCKED）。
                        daily_gate_open = self.strategy.daily_entry_gate_open(index_history)
                        submitted_signal = bool(requests)
                # 首笔成交后把轨迹项关联到新开的轮次（供结尾回填 entry/exit/pnl）
                if self.current_round is not None:
                    round_id = self.current_round["id"]
                    for entry in reversed(self._trail):
                        if entry["symbol"] == current_symbol and entry["round"] is None:
                            entry["round"] = round_id
                            break
            # 手工首日强制建仓的成交校验：委托已提交但开盘价涨跌停/跨基准异常等导致
            # 未成交时，写一条 warning（随后回落正常建仓流程，逐日重试）。
            if self._manual_first_entry_check:
                self._manual_first_entry_check = False
                target = self._manual_first_entry_target or ""
                filled = any(
                    trade.side == "BUY" and trade.purpose == "PERMANENT"
                    and trade.symbol == target and str(trade.timestamp)[:10] == date_str
                    for trade in self.account.trades
                )
                if not filled:
                    self.warnings.append(
                        f"手工首日建仓：{date_str} {target} 开盘价触及涨跌停/跨基准异常/"
                        "成交量不足，首仓未成交，已回落正常建仓流程"
                    )
            # 清仓后（无持仓）重新选股；与 rotation v2「清仓后重新选股」一致
            # 个股空仓（不含 ETF beta 腿）：ETF 持有期间仍要每天跑筛选，选到个股后换仓。
            flat = not self.account.has_stock_position
            has_live_order = any(order.status in {"PENDING", "PARTIALLY_FILLED"} for order in self.account.orders)
            if current_symbol is not None and flat and self.current_round is None:
                if has_live_order or submitted_signal:
                    # 首笔挂单还在（次日开盘成交）或当晚刚出首笔信号：给成交机会，不放弃。
                    flat_wait_days = 0
                else:
                    flat_wait_days += 1
                    # 待建仓且当晚无首笔信号：日线路径下通常是收盘门关闭（此前是静默
                    # 等待，排障时完全不可见）。门快照为 False 时显式落事件。
                    # 停牌日快照为 None、5 分钟尾盘路径当日已发单的情况走 has_live_order
                    # 分支，都不会到这里。
                    if daily_gate_open is False:
                        self.events.append({
                            "date": date_str, "type": "ENTRY_GATE_BLOCKED",
                            "symbol": current_symbol,
                            "note": "待建仓：日线收盘大盘门关闭，当晚未发首仓单",
                        })
                    if flat_wait_days > 3:
                        # 迟迟建不起仓（建仓日指数门关闭 / 首笔被撤 / 长期停牌）：
                        # 视为本次选股作废，置空 current_symbol 让下一交易日重新选股，避免卡死。
                        self.events.append({
                            "date": date_str, "type": "ENTRY_ABANDON", "symbol": current_symbol,
                            "reason": "选中标的连续多日未能建仓，放弃并重新选股",
                        })
                        current_symbol = None
                        flat_wait_days = 0
                        self._pending_entry_no_intraday = None
            else:
                flat_wait_days = 0
            if flat and current_symbol is None:
                # ETF beta 腿持仓期间不算空仓：个股空仓但 beta 被持有 → 轨迹记
                # BETA（「ETF持仓」覆盖），不记 WAITING。筛选照跑（选到个股仍记 ROUND）。
                beta_held = self.etf_enabled and self._beta_qty() > 0
                snapshot = self._screen(date_str)
                first_code = snapshot["first_code"]
                # 复用本次选股结果里 first 的 Chg20D（与漏斗口径一致）
                chg20d_at_select = snapshot["first_chg20d"]
                trail_item = {
                    "round": None, "symbol": first_code or None,
                    "name": snapshot["first_name"], "board": (
                        self.board_by_code.get(first_code, "") if first_code else ""
                    ),
                    "select_date": snapshot["as_of"], "entry_date": None,
                    "exit_date": None, "pnl": None,
                    "chg20d_at_select": chg20d_at_select,
                    "gate_open": snapshot["gate_open"], "status": "WAITING",
                    # 本轮请求的名次与实际选中的名次（空仓日为 None）。
                    "pick_index": snapshot["pick_index"],
                    "pick_rank": snapshot["pick_rank"],
                    # 逐轮决策日志：本轮为什么开门/关门/空仓/旁路几只，挂在对应选股日。
                    "screen_warnings": snapshot["screen_warnings"],
                    # 漏斗计数（universe→L0→L1→L2→L3→eligible），供展开行显示 narrowing。
                    "funnel": snapshot["funnel"],
                    # 各板块 ret20 / 开门状态，解释「为什么空仓」；空仓日同样保留。
                    "gate": snapshot["gate"],
                }
                if beta_held:
                    trail_item["beta_symbol"] = self._beta_active_symbol() or self.etf_symbol
                if first_code:
                    # 候选前三（按 Chg20D 升序）只在真正选中标的时记录，空仓日不存。
                    trail_item["candidates"] = snapshot["candidates"]
                self._trail.append(trail_item)
                if first_code:
                    current_symbol = first_code
                    flat_wait_days = 0
                    # 新标的待建仓窗口开始：清空上一标的的首仓口径归因。
                    self._pending_entry_no_intraday = None
                    # 换票：重载新标的的 5 分钟序列（按日分组），供做 T 逐根处理
                    intraday_by_date = self._intraday_by_date(first_code)
                    self._chg20d_at_select[first_code] = self._trail[-1]["chg20d_at_select"]
                    self._screen_by_symbol[first_code] = snapshot
                    self._trail[-1]["status"] = "OPEN"
                    self.events.append({
                        "date": date_str, "type": "SELECT", "symbol": first_code,
                        "pick_rank": snapshot["pick_rank"],
                        "note": "选中标的，次一交易日开盘建仓",
                    })
                elif beta_held:
                    # 个股空仓但 ETF beta 腿被持有：覆盖日，不算空仓。
                    self._trail[-1]["status"] = "BETA"
                    self.events.append({
                        "date": date_str, "type": "BETA_HOLD",
                        "reason": "个股空仓、ETF beta 腿持有（不算空仓）",
                    })
                else:
                    wait_reason = snapshot.get("wait_reason") or (
                        "L0 大盘门关闭" if not snapshot["gate_open"]
                        else "L0–L4 后无候选，空仓等待"
                    )
                    self.events.append({
                        "date": date_str, "type": "WAIT", "reason": wait_reason,
                    })
            # ETF beta 腿收盘决策：指数趋势向上→持有/建仓；互斥模式下选到个股→卖 ETF 换股，
            # 并存模式（etf_beta_coexist）下 ETF 与个股同存，只按可用现金封顶建仓额度。
            self._current_symbol = current_symbol
            self._manage_beta(date_str)
            # 闲置资金逆回购：盘后结算，收益进现金（自然流入每月盈亏 / 总收益）。
            # 按资金实际占用自然日计息（贴合真实国债逆回购）：T 日收盘下单 1 天期，
            # 首次交收日 = T 的下一个交易日（含），到期交收日 = 再下一个交易日（不含），
            # 占款天数 = 到期交收日 − 首次交收日。周四下单 → 首次交收周五、到期下周一，
            # 占款 3 天（跨周末）；周五下单 → 首次交收/到期都在下周一，占款 1 天。
            _ti = bisect_right(self.timeline, date_str)
            _t1 = self.timeline[_ti] if _ti < len(self.timeline) else None       # 首次交收日
            _t2 = self.timeline[_ti + 1] if _ti + 1 < len(self.timeline) else None  # 到期交收日
            repo_calendar_days = 1
            if _t1 and _t2:
                try:
                    repo_calendar_days = max(1, (
                        datetime.fromisoformat(_t2) - datetime.fromisoformat(_t1)
                    ).days)
                except ValueError:
                    repo_calendar_days = 1
            repo_idle = float(self.account.equity) - float(self.account.market_value)  # 计提前闲置
            repo_income, repo_idle = apply_repo_income(
                self.account, self.config, date_str, calendar_days=repo_calendar_days,
                notional=repo_idle)
            repo_rate = repo_rate_for_date(date_str, self.config) if repo_income else 0.0
            # 轮内逆回购利息单列：当日计提时本轮仍在持仓 → 计入本轮 repo_in_round。
            # 平仓当日在 _handle_fills 已把 current_round 置空（轮次 pnl 先于当日
            # 计提定格），所以平仓当日利息不进本轮，与 _decompose_round 口径一致。
            if repo_income and self.current_round is not None:
                self.current_round["repo_in_round"] = money(
                    self.current_round.get("repo_in_round", 0.0) + repo_income
                )
            # 净值曲线点
            held = current_symbol if current_symbol else None
            position = self.account.position(held) if held else None
            beta_position = self._beta_position()
            # 多腿合计：主腿 + 所有补位腿（cash_parking 可同时持多只）。
            beta_value = money(sum(
                position.beta_qty * position.last_price
                for position in self.account.positions.values() if position.beta_qty > 0
            ))
            primary_position_now = self.account.positions.get(self.etf_symbol)
            beta_primary_value = money(
                primary_position_now.beta_qty * primary_position_now.last_price
                if primary_position_now and primary_position_now.beta_qty > 0 else 0.0
            )
            beta_defensive_value = money(max(0.0, beta_value - beta_primary_value))
            equity_curve.append({
                "date": date_str, "equity": self.account.equity, "cash": self.account.cash,
                "market_value": self.account.market_value,
                "invested": position.permanent_cost if position else 0.0,
                "drawdown": 0.0,
                "position_qty": position.total_qty if position else 0,
                "symbol": held,
                "beta_qty": self._beta_qty(),
                "beta_value": beta_value,
                "beta_primary_value": beta_primary_value,
                "beta_defensive_value": beta_defensive_value,
                "beta_symbol": (
                    (self._beta_active_symbol() or self.etf_symbol)
                    if (beta_position and beta_position.beta_qty) else None
                ),
                # 闲置资金逆回购（盘后结算）：有计提才带字段，旧报告 / 关闭时无此键，
                # 明细端点靠「repo_income 是否有值」过滤出真正的计提日。
                "repo_income": repo_income,
                "repo_rate": repo_rate,
                "repo_idle": repo_idle,
            })
            # 供后续轮次闭合时查「轮次前一日」的 beta 市值基准（O(1)，不扫曲线）。
            self._beta_value_by_date[date_str] = beta_value
            if self.hooks.get("on_progress"):
                self.hooks["on_progress"](len(used_dates), total, date_str, self._engine_snapshot(
                    session_index, date_str, equity_curve, used_dates,
                    current_symbol=current_symbol, flat_wait_days=flat_wait_days,
                    intraday_by_date_keys=list(intraday_by_date.keys()),
                    t_trade_count=t_trade_count,
                ))

        return self._finalize(equity_curve, used_dates, status="COMPLETED")

    def _manual_first_entry(
        self, date_str: str, intraday_by_date: dict[str, list[Bar]],
    ) -> str | None:
        """手工模式首日强制建仓：起始日收盘后提交首仓委托（该笔不过大盘门）。

        时序：本日 ``account.new_day`` + ETF 隔夜撮合之后调用；提交的 NEXT_OPEN 市价单
        随后由本日持仓分支的 ``process_bar(bar, NEXT_OPEN)`` 以起始日开盘价成交
        （broker 的 NEXT_OPEN 不校验委托时间戳，只按 bar 撮合）。

        幂等：检查 ``events`` 里是否已有 ``MANUAL_FIRST_ENTRY``（断点续传时事件随
        engine_state 恢复），保证续跑不会重复建首仓。只在「回测时间线第一个交易日」
        尝试一次；首日无 bar（停牌/未上市）则写 warning 并回落正常选股流程。

        返回今日持仓标的（成功提交 = 目标代码；跳过 = None）。
        """
        if not self.manual or not self.first_day_entry:
            return None
        if not self.timeline or date_str != self.timeline[0]:
            return None
        if any(event.get("type") == "MANUAL_FIRST_ENTRY" for event in self.events):
            return None
        # 首仓目标：固定模式取第 pick_index 只；随机模式从随机池抽一只（该笔不过大盘门，
        # 与后续每轮随机一只同语义）。两者都用「当天已消耗的那一次随机值」（随机模式），
        # 不额外消耗 rng（续传等价性，见 _advance_daily_random）。
        # 随机模式只在「当天真实有日线」的标的里抽（as-of 池）：起始日就抽不到未上市/停牌
        # 的票 → 不再触发「无日线跳过建仓」回落。as-of 池为空（全池当天都无数据，极罕见）
        # 时仍用 `_random_choice(self.manual_symbols)` 抽一只，**保证每天恰好消耗一次随机值**
        # （续传等价性的硬约束，见 _advance_daily_random），随后照旧因无日线跳过建仓回落。
        # 固定模式行为不变（用户手选少数几只，数据准备已预载并要求全程有日线）。
        if self.random_pick:
            pick_rank = None
            asof_pool = self._manual_available_codes(date_str)
            target = self._random_choice(asof_pool or self.manual_symbols)
        else:
            pick_rank = self.pick_index if len(self.manual_symbols) >= self.pick_index else 1
            target = self.manual_symbols[pick_rank - 1]
        bar = self._manual_bar_on(target, date_str)
        if bar is None:
            self.warnings.append(
                f"手工首日建仓：{date_str} {target} 无日线（停牌/未上市？），"
                "跳过强制建仓，回落正常选股流程"
            )
            return None
        board = self.board_by_code.get(target, "")
        gate_open, _, gate_detail = self._manual_gate_for_board(board, date_str)
        chg20d = self._manual_chg20d_asof(target, date_str)
        snapshot: dict[str, Any] = {
            "as_of": date_str,
            "gate_open": True,
            "gate": {
                "open": True,
                "boards": {board: {**gate_detail, "bypass": True}},
            },
            "funnel": {
                "universe": len(self.manual_symbols), "after_l0": len(self.manual_symbols),
                "after_l1": len(self.manual_symbols), "after_l2": len(self.manual_symbols),
                "after_l3": len(self.manual_symbols), "eligible": len(self.manual_symbols),
                "deep_checked": 0, "manual": True,
            },
            "first_code": target,
            "first_name": self.name_by_code.get(target, ""),
            "first_chg20d": chg20d,
            "pick_index": None if self.random_pick else self.pick_index,
            "pick_rank": pick_rank,
            "candidates": self._manual_candidate_snapshot([target], date_str),
            "screen_warnings": [],
            "mode": "random_pick" if self.random_pick else "manual_symbols",
            "wait_reason": None,
            "first_day_entry": True,
        }
        self._screen_by_symbol[target] = snapshot
        self._chg20d_at_select[target] = chg20d
        self._trail.append({
            "round": None, "symbol": target, "name": self.name_by_code.get(target, ""),
            "board": board, "select_date": date_str, "entry_date": None,
            "exit_date": None, "pnl": None, "chg20d_at_select": chg20d,
            "gate_open": True, "status": "OPEN",
            "pick_index": None if self.random_pick else self.pick_index,
            "pick_rank": pick_rank,
            "screen_warnings": [], "funnel": snapshot["funnel"],
            "gate": snapshot["gate"], "candidates": snapshot["candidates"],
            "first_day_entry": True,
        })
        self.events.append({
            "date": date_str, "type": "MANUAL_FIRST_ENTRY", "symbol": target,
            # price_mode="open"：成交口径 = 起始日开盘价（NEXT_OPEN 市价单按 bar.open 成交）。
            "price_mode": "open", "gate_bypassed": True,
            "gate_open": bool(gate_open),
            "note": "回测起始日开盘价建首仓（该笔不过大盘门）",
        })
        amount = self.strategy._installment_amount(self.account, 0)
        # 数量按「起始日开盘价」定量：成交价也是开盘价。若沿用 _buy_request 的
        # bar.close 定量（策略日线口径），等于用当日收盘价（未来信息）决定仓位规模，
        # 属回测前视偏差；这里显式用 open 定量。
        quantity = board_buy_quantity(target, amount, bar.open)
        self._submit(
            [OrderRequest(
                symbol=target, side="BUY", quantity=max(0, quantity),
                execution_mode="NEXT_OPEN", reason="回测起始日建首仓（手工）",
            )],
            bar.timestamp,
        )
        # 成交校验标记：本日持仓分支撮合后检查是否真的成交（涨跌停/数据异常会失败）。
        self._manual_first_entry_check = True
        self._manual_first_entry_target = target
        # 首日建仓同样要载入 5 分钟序列，否则建仓当日做 T 无法逐根处理。
        intraday_by_date.update(self._intraday_by_date(target))
        return target

    def _collect_perf_timings(self) -> dict[str, Any]:
        """报告用耗时聚合：本段 collector + 续传前各段已落检查点的累计聚合。

        【screen_daily 漏记根因】断点续传会新建引擎与 PerfTimingsCollector，
        而报告里的 equity_curve / rotation_trail / events 都从 resume_state 恢复、
        是全程累计口径；旧实现却只 ``self.perf.drain()`` 本段 collector。于是
        中断后续传跑完的回测，报告 ``data_info.screening_count`` = 702（全程选股日），
        而 ``backtest_perf_logs.screen_daily.count`` 只有 376（续传后那一段）= 少记。
        实测证据：同一 report 的 equity_curve 有 1674 个交易日点，save_checkpoint
        count 只有 1054，差 620 天 = 从检查点续跑的天数，证明该 run 是「取消/重启后续传」
        而非 cache 命中（单账户 ScreenCache 每个交易日只会被请求一次，不可能自命中）。
        修复：检查点每交易日已带累计 perf_timings（见 _engine_snapshot），续传时
        在 run() 里从 resume_state 取回，这里与本次 drain() 合并，保证 count / total
        / 慢样本都是「整个回测作业」口径，且不会重复计时。
        """
        current = self.perf.drain()
        previous = getattr(self, "_resume_perf_timings", None)
        if not previous:
            return current
        # 局部导入：backtest_jobs 只依赖 perf_timing/domain，运行时导入避免模块级循环依赖。
        from .backtest_jobs import merge_perf_timings

        return merge_perf_timings(previous, current)

    def _engine_snapshot(self, cursor_index: int, cursor_date: str,
                         equity_curve: list[dict[str, Any]], used_dates: list[str], *,
                         current_symbol: str | None, flat_wait_days: int,
                         intraday_by_date_keys: list[str], t_trade_count: int) -> dict[str, Any]:
        """引擎可变状态快照（账户/策略状态由任务层另存）。供断点续传写检查点。

        ⚠️ ``_l1_metrics``（向量化 L1 指标表）**不进快照**：它驻留全池逐选股日指标行
        （百 MB 级），逻辑上也可由数据源重建；写进检查点会逐日序列化撑爆 SQLite。
        ``perf_timings`` 则是轻量聚合（各 operation 的 count/total/max + 封顶 20 条慢样本，
        约 KB 级），写进快照是为了续传后耗时口径仍是全程（见 _collect_perf_timings）。
        """
        return {
            "cursor_index": cursor_index, "cursor_date": cursor_date,
            "equity_curve": list(equity_curve), "used_dates": list(used_dates),
            "chg20d_at_select": self._chg20d_at_select,
            "screen_by_symbol": self._screen_by_symbol, "trail": self._trail,
            "round_just_closed": self._round_just_closed,
            "rounds": self.rounds, "current_round": self.current_round,
            "events": self.events, "warnings": self.warnings,
            # 待建仓首仓的执行口径归因：跨日状态，断点续传必须带回，
            # 否则续传后首笔成交的轮次会丢 entry_no_intraday 标记。
            "entry_no_intraday_pending": self._pending_entry_no_intraday,
            "max_invested": self.max_invested, "max_float_loss": self.max_float_loss,
            "current_symbol": current_symbol, "flat_wait_days": flat_wait_days,
            "intraday_by_date_keys": intraday_by_date_keys,
            "t_trade_count": t_trade_count,
            "beta_fills": self._beta_fills, "beta_entry_date": self._beta_entry_date,
            "beta_last_exit_reason": self._beta_last_exit_reason,
            # 累计耗时聚合（不含 _l1_metrics）：续传后 _collect_perf_timings 据此合并，
            # 保证报告里的 screen_daily.count == 全程选股日数。
            "perf_timings": self._collect_perf_timings(),
        }

    def _summarize_data_anomalies(self) -> None:
        """把 data_anomalies 汇总成 warnings 顶部一条总提示（去重、就地修改 warnings）。

        独立成方法便于单测：无需构造完整引擎/净值曲线，只看「异常列表 → warnings 汇总」。
        """
        if not self.data_anomalies:
            return
        n_codes = len({a["symbol"] for a in self.data_anomalies})
        summary = (
            f"数据异常：{len(self.data_anomalies)} 笔成交因「日线价与 5 分钟价跨基准偏差>"
            f"{CROSS_BASIS_MAX_DEV:.0%}」被拒绝（涉及 {n_codes} 只标的），"
            f"详见 data_anomalies 列表——建议核查这些标的的复权/日线数据"
        )
        if summary not in self.warnings:
            self.warnings.insert(0, summary)

    # -- 报告 data_info 新字段（手工模式的「数据血缘」） --------------------

    def _first_entry_info(self) -> dict[str, Any]:
        """首日强制建仓的最终结果（有事件即 forced=True；无则全 None/false）。

        ``forced`` 表示「发起过强制首仓」，``filled`` 才表示「真的成交了」：
        起始日开盘涨跌停 / 跨基准拒单 / 资金不足等会导致 forced=True 但 filled=False，
        run() 另外写一条「首仓未成交」warning。成交反推自 ``account.trades``，而账户
        状态随断点续传恢复，所以续跑后的报告同样准确。
        """
        event = next(
            (item for item in self.events if item.get("type") == "MANUAL_FIRST_ENTRY"),
            None,
        )
        filled = False
        fill_date: str | None = None
        fill_price: float | None = None
        if event is not None:
            for trade in self.account.trades:
                if (
                    trade.side == "BUY" and trade.purpose == "PERMANENT"
                    and trade.symbol == event.get("symbol")
                    and str(trade.timestamp)[:10] == str(event.get("date"))[:10]
                ):
                    filled = True
                    fill_date = str(trade.timestamp)[:10]
                    fill_price = price(trade.price)
                    break
        return {
            "forced": event is not None,
            "filled": filled,
            "symbol": event.get("symbol") if event else None,
            "date": event.get("date") if event else None,
            "price_mode": event.get("price_mode") if event else None,
            "fill_date": fill_date,
            "fill_price": fill_price,
            "gate_bypassed": bool(event.get("gate_bypassed")) if event else False,
        }

    def _index_gate_info(self) -> dict[str, Any]:
        """大盘门策略与各板块指数覆盖（data_info.index_gate）。"""
        boards = self.boards_in_scope()
        index_codes: dict[str, str] = {}
        index_last_dates: dict[str, str | None] = {}
        for board in boards:
            index_code = BOARD_INDEX.get(board)
            if index_code:
                index_codes[board] = index_code
            bars = self.index_history.get(board) or []
            index_last_dates[board] = bars[-1].date if bars else None
        return {
            "policy": self.index_gate_policy,
            "enabled": self.index_gate_policy != "off",
            "index_codes": index_codes,
            "index_last_dates": index_last_dates,
            "source": "board_index",
        }

    def boards_in_scope(self) -> list[str]:
        """本报告涉及的板块：手工模式=候选标的的板块；漏斗模式=选股配置板块。"""
        if self.manual:
            return sorted({board for board in self.board_by_code.values() if board})
        return list(self.screener_config.boards)

    def _data_coverage_info(self) -> dict[str, Any]:
        """换手率 / 指数数据覆盖（data_info.data_coverage）。

        手工模式按候选逐只查 turnover 摘要；漏斗模式候选可能上千只，只按数据源
        是否具备换手 parquet 判断（避免 2000 次聚合查询拖慢收尾）。
        """
        index_last_dates = {
            board: (bars[-1].date if bars else None)
            for board, bars in self.index_history.items()
        }
        has_turnover = False
        turnover_last_date: str | None = None
        if self.manual and not self.random_pick:
            for code in self.manual_symbols:
                summary = self.store.turnover_summary(code) or {}
                last = str(summary.get("last_date") or "")[:10]
                if last:
                    has_turnover = True
                    turnover_last_date = max(turnover_last_date or "", last)
        elif self.random_pick:
            # 随机池上千只：不逐只扫（性能），按数据源是否具备换手 parquet 判断，
            # 与漏斗模式同口径（换手缺失由逐标的做 T 准入降级体现，不在收尾全池扫）。
            turn_path = getattr(self.store, "turnover_path", None)
            has_turnover = bool(turn_path and Path(turn_path).exists())
        elif getattr(self.store, "provider", "") == "quan_parquet":
            turn_path = getattr(self.store, "turnover_path", None)
            has_turnover = bool(turn_path and Path(turn_path).exists())
        else:
            # UniverseStore（baostock 旧链路）的日线自带 turnover 列。
            has_turnover = True
        return {
            "has_turnover": has_turnover,
            "turnover_last_date": turnover_last_date,
            "index_last_dates": index_last_dates,
        }

    def _selection_info(self) -> dict[str, Any]:
        """候选来源 / 名次策略（data_info.selection）。"""
        if self.random_pick:
            return {
                "policy": "random",
                "screener": "skipped",
                "pick_index": None,
                "random_pool_size": self.random_pool_size,
                # as-of 当日可用标的数：起始日「真实有日线（已上市/未停牌）」的池子大小，
                # 与 random_pool_size（静态全池）对比可看出早期年份有多少新股尚未上市。
                "as_of_pool_size": self._asof_start_pool_size,
                "seed": self._seed_used,
                "pick_rank_rule": "每轮平仓后从板块随机池抽一只（seed 固定则可复现）",
            }
        if self.manual:
            return {
                "policy": "manual_symbols",
                "screener": "skipped",
                "pick_index": self.pick_index,
                "pick_rank_rule": "第 pick_index 只手工标的（不足时回退第 1 只）",
            }
        return {
            "policy": "funnel_rotation",
            "screener": "L0-L4",
            "pick_index": self.pick_index,
            "pick_rank_rule": "eligible 按 Chg20D 升序取第 pick_index 名（不足回退第 1 名）",
        }

    def _reentry_policy_text(self) -> str:
        """清仓后重建仓的规则文案（data_info.reentry_policy）。"""
        if not self.manual:
            return "清仓后次日收盘重跑 L0–L4 选股，选中标的次一交易日开盘建仓"
        if self.index_gate_policy == "off":
            return "清仓后次日收盘直接重建首仓（大盘门关闭，不校验板块指数）"
        return "清仓后次日收盘先校验板块指数大盘门，放行才重建首仓（首日强制建仓除外）"

    def _finalize(self, equity_curve: list[dict[str, Any]], used_dates: list[str],
                  status: str) -> dict[str, Any]:
        """收尾并生成报告。CANCELLED 保留未闭合轮次为 OPEN、不强行结束，用于断点续传。"""
        cancelled = status == "CANCELLED"
        if self.current_round:
            item = self.current_round
            item["pnl"] = money(self.account.equity - item["start_equity"])
            item["close_reason"] = None
            self._decompose_round(item, used_dates[-1] if used_dates else None)
            item.pop("_deep_loss_start_session", None)
            self.rounds.append(item)
            self.current_round = None
        if not cancelled:
            self.account.cancel_open_orders("回测结束")

        # 回填轨迹里的 entry/exit/pnl（按 round_id 关联）
        rounds_by_id = {item["id"]: item for item in self.rounds}
        for entry in self._trail:
            round_id = entry.get("round")
            if round_id and round_id in rounds_by_id:
                closed = rounds_by_id[round_id]
                entry["entry_date"] = closed["start_date"]
                entry["exit_date"] = closed["end_date"]
                entry["pnl"] = closed["pnl"]
                entry["status"] = "CLOSED" if closed["status"] == "CLOSED" else "OPEN"
        # 选股了但从未建仓（选中即回测结束）的轨迹补 status=OPEN
        for entry in self._trail:
            if entry["round"] is None and entry["symbol"] and entry["status"] == "OPEN":
                entry["status"] = "OPEN"

        # 业绩指标：buy_hold 用「第一只入选标的」全程持有作参照；从未建仓则回退板块指数
        reference = self.rounds[0]["symbol"] if self.rounds else None
        buy_hold_return = 0.0
        reference_symbol = None
        reference_bars = self._bars_for(reference) if reference else []
        if reference and reference_bars:
            bars = [
                item for item in reference_bars
                if self.timeline[0] <= item.date <= self.timeline[-1]
            ]
            if bars:
                reference_symbol = reference
                buy_hold_return = bars[-1].close / bars[0].close - 1
        elif self.rounds or (self.manual and self.manual_symbols):
            # 首轮标的日线缺失（罕见）/ 手工模式从未建仓：回退到其所属板块指数全程，
            # 仍给出可复核参照（板块→指数映射沿用 BOARD_INDEX）。
            source_symbol = (
                self.rounds[0]["symbol"] if self.rounds else self.manual_symbols[0]
            )
            board = self.board_by_code.get(source_symbol, "")
            index_bars = [
                item for item in self.index_history.get(board, [])
                if self.timeline[0] <= item.date <= self.timeline[-1]
            ]
            if len(index_bars) >= 2 and index_bars[0].close > 0:
                reference_symbol = BOARD_INDEX.get(board)
                buy_hold_return = index_bars[-1].close / index_bars[0].close - 1
        # 业绩指标计算单独计时（finalize_metrics），含 buy_hold 基准重算。
        with self.perf.record("finalize_metrics"):
            metrics = performance_metrics(
                equity_curve, self.account.initial_cash, self.rounds,
                [item.to_dict() for item in self.account.trades], self.account.total_fees,
                self.account.t_net_profit, self.max_invested, self.max_float_loss,
                buy_hold_return,
                total_withdrawn=self.account.total_withdrawn,
                withdrawn_count=len(self.account.withdrawals),
                withdrawals=[item.to_dict() for item in self.account.withdrawals],
                buy_hold_benchmarks=self._compute_buy_hold_benchmarks(),
                reverse_t_net_profit=self.account.reverse_t_net_profit,
            )
        screening_count = len(self._trail)
        beta = self._beta_summary()
        # 数据异常汇总：有跨基准异常时在 warnings 顶部加一条总提示（去重）。
        self._summarize_data_anomalies()
        # 手工模式 0 轮次（有过选股/首日尝试）：说明是「大盘门未放行首仓」而不是
        # 策略无声失效，给出可操作的重跑提示。
        if self.manual and not self.rounds and self._trail:
            no_round_note = (
                "手工回测未产生任何轮次：大盘门未放行首仓（可把大盘门切到"
                "「关闭」或检查标的行情后重跑对照）；首日强制建仓若未成交也会在此列明原因"
            )
            if no_round_note not in self.warnings:
                self.warnings.append(no_round_note)
        if beta["enabled"]:
            metrics["beta_pnl"] = beta["pnl"]
            metrics["beta_trade_count"] = beta["trade_count"]
            # ETF 交易回合胜率（按 beta 腿自己的每笔平仓 realized_pnl 判胜负）。
            # 与选股胜率（按轮次 stock_pnl）口径不同、分母不同，前端并列、各自标注。
            metrics["beta_win_rate"] = beta.get("win_rate")
            metrics["beta_sell_rounds"] = beta.get("sell_count")
            metrics["beta_sell_wins"] = beta.get("sell_wins")
        # 首仓执行口径汇总：无 5 分钟数据走日线路径的轮次在此点名（透明化降级），
        # 只加文案不改行为——降级本身由引擎既有路径承担。
        entry_path_counts: dict[str, int] = {"intraday": 0, "daily": 0, "manual": 0}
        for row in self.rounds:
            path = row.get("entry_path")
            if path in entry_path_counts:
                entry_path_counts[path] += 1
        daily_path_rounds = [row for row in self.rounds if row.get("entry_path") == "daily"]
        if daily_path_rounds:
            no_m5_rounds = [row for row in daily_path_rounds if row.get("entry_no_intraday")]
            summary = (
                f"首仓执行口径：{len(daily_path_rounds)}/{len(self.rounds)} 轮首仓走日线路径"
                "（日线收盘信号、次一交易日开盘成交，该轮无盘中做T、加仓为次日开盘）"
            )
            if no_m5_rounds:
                listed = "、".join(
                    f"{row['id']}({row['symbol']})" for row in no_m5_rounds[:8]
                )
                summary += (
                    f"；其中 {len(no_m5_rounds)} 轮因无5分钟数据降级：{listed}"
                    + ("…" if len(no_m5_rounds) > 8 else "")
                )
            if summary not in self.warnings:
                self.warnings.append(summary)
        # 手工/随机模式：候选来源/大盘门策略/首日建仓/数据覆盖等「数据血缘」字段。
        manual_mode = self.manual
        data_info = {
            "mode": (
                "random_pick" if self.random_pick
                else "manual_symbols" if manual_mode else "funnel_rotation"
            ),
            "boards": self.boards_in_scope(),
            # 随机模式不落全池 symbols（可能上千只，报告膨胀）：池大小走 selection.random_pool_size。
            "symbols": [] if self.random_pick else (list(self.manual_symbols) if manual_mode else []),
            "selection": self._selection_info(),
            "first_entry": self._first_entry_info(),
            "index_gate": self._index_gate_info(),
            "data_coverage": self._data_coverage_info(),
            "reentry_policy": self._reentry_policy_text(),
            "universe_codes": len(self.candidates), "codes_with_daily": self.codes_with_daily,
            "daily_timeframe": "daily", "intraday_rows": 0, "index_rows": sum(
                len(item) for item in self.index_history.values()
            ),
            # 首仓执行口径分布：{"intraday": n, "daily": n, "manual": n}（旧报告无此键）。
            "entry_paths": entry_path_counts,
            "execution": (
                "T日收盘选股/T+1开盘建仓；"
                + ("随机模式每轮平仓后从板块池随机抽一只；" if self.random_pick else "手工模式起始日开盘价强制建首仓（不过大盘门）；")
                + "T日收盘信号/T+1开盘；无未来价"
                if manual_mode else
                "T日收盘选股/T+1开盘建仓；T日收盘信号/T+1开盘；无未来价"
            ),
            # 选股名次：本账户每次重筛取 eligible（按 Chg20D 升序）的第几个；随机模式不适用（None）。
            # 放 data_info 而非 config：report.config 的键会被 StrategyConfig.from_dict 严格校验。
            "pick_index": None if self.random_pick else self.pick_index,
            # 随机选股血缘：是否随机、池大小、实际种子（同参数重跑可据此复现同一组抽样）。
            "random_pick": self.random_pick,
            "random_pool_size": self.random_pool_size if self.random_pick else None,
            "seed": self._seed_used if self.random_pick else None,
            "start": used_dates[0] if used_dates else None, "end": used_dates[-1] if used_dates else None,
            "date_range": [self.timeline[0], self.timeline[-1]],
            "screening_count": screening_count,
            "reference_symbol": reference_symbol,
            # 真实日线数据源标识（quan / ths / universe_db）：由数据层自身声明，
            # 不能用 provider（恒 quan_parquet，表示适配层）冒充。
            "daily_source": daily_source_of(self.store),
            "rotation_trail": self._trail,
            "beta": beta,
            # 回测耗时日志：收尾一次性跨线程合并各阶段计时，随报告回父进程落库
            # （引擎从不直接写主进程 sqlite）。作业层会把 save_checkpoint 计时并入此结构。
            # 断点续传时把检查点里上一段的累计聚合一并合并（screen_daily 口径 = 全程）。
            "perf_timings": self._collect_perf_timings(),
        }
        return {
            "id": str(uuid.uuid4()), "name": self.name, "status": status,
            "created_at": utc_now(), "config": {
                **self.config.to_dict(), "initial_cash": self.account.initial_cash,
                "screener": self.screener_config.to_dict(),
                "start_date": self.start_date.isoformat() if self.start_date else None,
                "end_date": self.end_date.isoformat() if self.end_date else None,
            },
            "metrics": metrics, "equity_curve": equity_curve,
            "trades": [item.to_dict() for item in self.account.trades],
            "orders": [item.to_dict() for item in self.account.orders],
            "withdrawals": [item.to_dict() for item in self.account.withdrawals],
            "rounds": self.rounds, "events": self.events,
            "warnings": list(dict.fromkeys(self.warnings)), "data_info": data_info,
            # 数据异常清单（独立告警）：跨基准一致性闸门命中的标的/日期/偏差，
            # 供前端单独面板展示「哪些成交因数据异常被拒」，与普通 warnings 分列。
            "data_anomalies": self.data_anomalies,
        }


def run_funnel_backtest(**kwargs) -> dict[str, Any]:
    resume_state = kwargs.pop("resume_state", None)
    return FunnelRotationBacktest(**kwargs).run(resume_state=resume_state)
