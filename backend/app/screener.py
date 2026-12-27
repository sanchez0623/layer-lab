"""选股漏斗 L0–L4（契约见 .workbuddy/screener-contract.md §4）。

层次语义：
- L0 大盘同步门：对应板块指数近 20 日收益 < 0 才开门；两板块都关 → 空仓等待。
- L1 A1 超跌：``chg_window_days``（默认 63）日涨幅落在 ``(chg20_min, chg20_max)``（默认 -25%~-15%）
  且距 52 周高回撤 ≥ ``week52_drawdown``，并要求 ``l1_stabilize_days``（默认 3）日企稳。
- L2 一票否决：ST/退市/-U/上市不足/当日涨幅过高/黑名单 + 财务深筛。
- L3 容量：当日成交额与 20 日均额门槛。
- L4 排序取第一：按 Chg20D 升序逐只深筛，通过者进 ``eligible`` 供池内轮动。

数据来自 ``UniverseStore``（双创日线缓存，见 universe.py）；实时叠加用腾讯批量快照。
"""

from __future__ import annotations

import math
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

from .domain import Bar, session_progress as _session_progress, utc_now
from .market import BAOSTOCK_LOCK, MarketDataService, normalize_symbol
from .universe import (
    BOARD_GEM,
    BOARD_INDEX,
    BOARD_STAR,
    SUPPORTED_BOARDS,
    UniverseRefresher,
    UniverseRow,
    UniverseStore,
    is_delisting_name,
    is_st_name,
    is_unprofitable_u_name,
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _num(value: Any, digits: int = 6, default: float = 0.0) -> float:
    """JSON 安全数值：NaN/Infinity/None/非数字统一回落 default。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return round(number, digits)


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _check(layer: str, rule: str, status: str, detail: str = "") -> dict:
    return {"layer": layer, "rule": rule, "status": status, "detail": detail}


# 盘中 L3 当日成交额开始按进度折算的时刻（14:30）：session_progress = 210/240 = 0.875。
# 选此分界：真实建仓时点集中在 14:30–14:50 尾盘与次日开盘，14:30 后 progress≈0.83~0.875
# 折算误差小；早盘累计额天然偏低，直接折算会把几乎所有票杀掉（设计 §2.3 方案 B）。
L3_PRORATE_PROGRESS = 0.875


def _parse_snapshot_time(value: Any) -> datetime | None:
    """解析快照时间戳（datetime / ISO 串）；解析失败返回 None。"""
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _realtime_l1_metrics(
    bars: Sequence[Bar],
    price_now: float,
    *,
    snapshot_date: str | None,
    cfg: ScreenerConfig,
    week52_high: float,
) -> dict:
    """按实时价重算 L1 指标（纯函数，与逐 Bar L1 路径同口径）。

    - ``chg20d`` = ``price_now / bars[-chg_need].close - 1``（与 L1 原路径同一 base）；
    - ``drawdown_ok`` = ``price_now < week52_high * (1 - week52_drawdown)``（逐字同原判定式）；
    - ``ma20`` = 最近 19 根历史 close + 实时价合成（快照日 == 末根日线时取 bars[-20:-1]，
      否则 bars[-19:]；与逐 Bar 路径 ``sum(bars[-20:].close)/20`` 在「快照价=当日收盘价」时
      逐位一致：同一批浮点数、同一累加顺序）；
    - ``recent_low`` = 近 N 日最低（不含当日，与 L1 企稳口径同切片）。

    仅在配置要求时才计算 ma20 / recent_low（与 L1 原路径「只在开启时计算」一致，避免
    无谓开销）；但**独立于原路径**计算，不复用原 ma20（设计 §2.2 注）。
    """
    chg_need = int(cfg.chg_window_days) + 1
    out: dict[str, Any] = {
        "chg20d": None, "drawdown": None, "drawdown_ok": None,
        "ma20": None, "recent_low": None,
    }
    if not bars or len(bars) < chg_need:
        return out
    base_close = bars[-chg_need].close
    if base_close <= 0 or price_now <= 0:
        return out
    out["chg20d"] = price_now / base_close - 1
    if week52_high > 0:
        out["drawdown"] = 1 - price_now / week52_high
        out["drawdown_ok"] = bool(price_now < week52_high * (1 - cfg.week52_drawdown))
    if cfg.l1_above_ma20:
        if snapshot_date and bars[-1].date >= snapshot_date:
            # 日线已含快照日：用实时价替换末根，历史取前 19 根（逐 Bar 口径的同一批值）。
            window = [bar.close for bar in bars[-20:-1]]
        else:
            window = [bar.close for bar in bars[-19:]]
        if len(window) >= 19:
            values = window[-19:] + [price_now]
            out["ma20"] = sum(values) / len(values)
    if cfg.l1_stabilize_days > 0:
        hist = bars[-cfg.l1_stabilize_days - 1:-1]
        if hist:
            out["recent_low"] = min(bar.low for bar in hist)
    return out


def _realtime_l1_vetoes(metrics: dict, price_now: float, cfg: ScreenerConfig) -> list[str]:
    """实时重判 L1：返回不通过项（空列表 = 通过）。指标缺失时该项不否决（无法判定）。"""
    vetoes: list[str] = []
    chg20d = metrics.get("chg20d")
    if chg20d is None:
        return vetoes
    if chg20d >= float(cfg.chg20_max):
        vetoes.append("chg20d 出超跌带")
    elif cfg.chg20_min is not None and chg20d <= float(cfg.chg20_min):
        vetoes.append("chg20d 低于下限")
    if metrics.get("drawdown_ok") is False:
        vetoes.append("52周回撤不足")
    recent_low = metrics.get("recent_low")
    if cfg.l1_stabilize_days > 0 and recent_low is not None and price_now <= recent_low:
        vetoes.append("未企稳")
    ma20 = metrics.get("ma20")
    if cfg.l1_above_ma20 and ma20 is not None and price_now <= ma20:
        vetoes.append("未站上ma20")
    if cfg.l1_min_rebound is not None and chg20d <= float(cfg.l1_min_rebound):
        vetoes.append("反弹不足")
    return vetoes


def _realtime_l1_detail(metrics: dict) -> str:
    parts: list[str] = []
    if metrics.get("chg20d") is not None:
        parts.append(f"chg20d={metrics['chg20d']:.2%}")
    if metrics.get("drawdown") is not None:
        parts.append(f"回撤={metrics['drawdown']:.2%}")
    if metrics.get("ma20") is not None:
        parts.append(f"ma20={metrics['ma20']:.4f}")
    if metrics.get("recent_low") is not None:
        parts.append(f"recent_low={metrics['recent_low']:.3f}")
    return " ".join(parts)


def _bar_window(bars: Sequence[Bar], as_of: str) -> list[Bar]:
    """截至 as_of 的升序日线（历史回看场景）。"""
    if not bars:
        return []
    return [bar for bar in bars if bar.date <= as_of]


def _normalize_blacklist(values: Sequence[str]) -> set[str]:
    result: set[str] = set()
    for item in values or []:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            result.add(normalize_symbol(text).standard)
        except ValueError:
            result.add(text.lower())
    return result


# ---------------------------------------------------------------------------
# 配置 / 结果模型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ScreenerConfig:
    boards: list[str] = field(default_factory=lambda: ["创业板", "科创板"])
    chg20_max: float = -0.15            # L1: Chg20D < -15%
    # chg20_min（B1 收紧，可配置）：L1 超跌带的下限。默认 None = 关闭下限（旧行为，向后兼容）。
    # 设为 -0.25 等值可启用「只保留 -0.25 < Chg20D < -0.15 的深跌未崩盘甜区」。
    chg20_min: float | None = None
    week52_drawdown: float = 0.30       # L1: Close < High250 × (1-0.30)
    # chg_window_days（B1 收紧）：Chg20D 指标的回看窗口（交易日）。默认从 20 改为 63
    # （更长趋势窗口），过滤掉只是短期急跌、中期趋势并未走坏的标的。
    # 字段名保留 chg20_* 仅作历史沿用，实际窗口由本字段驱动（base = close[-(N+1)]）。
    chg_window_days: int = 20
    # ---- L1 企稳（B1 收紧：l1_stabilize_days 默认由 0 提高到 3）----------------
    # 深跌股均值回归最怕「价值陷阱」：跌了还继续跌。以下参数要求入选时已有企稳信号，
    # 避免选到仍在下杀、只跌不反弹的标的。
    # 注意：策略按 chg20d 选最深（最可能价值陷阱），企稳信号是收紧方向。
    l1_above_ma20: bool = False          # 要求 close > 20日均线（站上均线 = 企稳）
    l1_stabilize_days: int = 0           # 要求 close > 近 N 日最低（止跌；0 = 关闭）。默认 0 = 关闭（向后兼容旧行为）
    l1_min_rebound: float | None = None  # 要求 chg20d > 该值（防自由落体；None = 关闭）
    day_change_max: float = 0.05        # L2: 当日涨幅 > 5% 否决
    min_amount: float = 5e8             # L3: 当日成交额 ≥ 5亿（默认，向后兼容旧行为）
    min_avg_amount_20d: float = 5e8     # L3: 20日均成交额 ≥ 5亿
    min_listing_sessions: int = 6       # L2: 上市不足 6 个交易日否决
    exclude_st: bool = True
    exclude_delisting: bool = True
    exclude_unprofitable_u: bool = True
    enable_fundamental_veto: bool = True  # L2 深筛：亏损且营收<1亿 / 净资产为负
    max_deep_checks: int = 10           # L4 逐只深筛上限
    blacklist: list[str] = field(default_factory=list)
    # L0 大盘同步门放宽（激进方案）：
    # - l0_ret20_open: 指数近 20 日收益 < 此阈值即开门。B1 收紧定稿默认 -0.03：
    #   指数近 20 日跌超 3% 才开门（原 None = < 0 才开，现要求更深的大盘弱势）。
    # - l0_stock_bypass_chg20d: 即使 L0 关门，若该板块内存在 Chg20D < 此阈值的标的，
    #   也为这些标的单独开门（默认 None = 关闭该旁路）。
    # 目的：把「大盘弱势才做多超跌」放宽为「大盘弱势 **或** 个股深度超跌」，提高资金利用率。
    l0_ret20_open: float | None = None
    l0_stock_bypass_chg20d: float | None = None
    # 兜底过滤：候选票在 as_of 之前最近 N 个交易日内必须有有效日线（close>0）。
    # 用于挡住「退市整理期最后几天还有日线但注定退市」的边界票，以及长期停牌/已退市
    # （日线止于退市日、相对 as_of 已陈旧）的标的。
    # N=5（约一个自然周）的理由：正常交易的票每个交易日都有日线（落在最近 1 天），
    # 短期停牌 1~2 天后复牌属正常，应容忍；而退市/长期停牌票相对 as_of 的日线缺口
    # 远大于 5 个交易日。取 5 既能容忍正常短停牌，又能稳定剔除退市与冻结票。
    min_recent_trade_days: int = 5

    def __post_init__(self) -> None:
        if not self.boards:
            raise ValueError("boards 不能为空")
        normalized_boards: list[str] = []
        for board in self.boards:
            text = str(board).strip()
            if text not in SUPPORTED_BOARDS:
                raise ValueError(f"不支持的板块: {board}")
            if text not in normalized_boards:
                normalized_boards.append(text)
        self.boards = normalized_boards
        for name in ("chg20_max", "week52_drawdown", "day_change_max", "min_amount", "min_avg_amount_20d"):
            value = float(getattr(self, name))
            if not math.isfinite(value):
                raise ValueError(f"{name} 必须是有限数值")
            setattr(self, name, value)
        self.min_listing_sessions = max(0, int(self.min_listing_sessions))
        # L1 企稳校验：stabilize_days 非负整数；min_rebound 为 None 或在 [-1,0) 内。
        self.l1_stabilize_days = max(0, int(self.l1_stabilize_days))
        if self.l1_min_rebound is not None:
            value = float(self.l1_min_rebound)
            if not -1 <= value < 0:
                raise ValueError("l1_min_rebound 必须是 [-1,0) 内的小数（None = 关闭）")
            self.l1_min_rebound = value
        # B1: chg20_min 校验（仿 l1_min_rebound）：None = 关闭下限；非 None 须在 [-1,0) 内。
        if self.chg20_min is not None:
            value = float(self.chg20_min)
            if not -1 <= value < 0:
                raise ValueError("chg20_min 必须是 [-1,0) 内的小数（None = 关闭超跌下限）")
            self.chg20_min = value
        # B1: chg_window_days 校验：Chg20D 回看窗口（交易日），至少 2 根才能算收益。
        chg_window = int(self.chg_window_days)
        if chg_window < 2:
            raise ValueError("chg_window_days 必须至少为 2（Chg20D 回看窗口，交易日）")
        self.chg_window_days = chg_window
        self.max_deep_checks = max(0, int(self.max_deep_checks))
        self.blacklist = [str(item) for item in (self.blacklist or [])]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict | None) -> "ScreenerConfig":
        if not value:
            return cls()
        if not isinstance(value, dict):
            raise ValueError("config 必须是对象")
        unknown = set(value) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"未知选股参数: {', '.join(sorted(unknown))}")
        return cls(**value)


@dataclass
class Candidate:
    code: str
    name: str
    board: str
    close: float
    prev_close: float
    as_of: str
    chg20d: float
    week52_high: float
    drawdown_52w: float
    day_change: float
    amount: float
    avg_amount_20d: float
    turnover: float | None
    sessions: int
    score: float
    checks: list[dict]
    vetoed_by: str | None
    deep_checked: bool = False

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "board": self.board,
            "close": _num(self.close, 4),
            "prev_close": _num(self.prev_close, 4),
            "as_of": self.as_of,
            "chg20d": _num(self.chg20d),
            "week52_high": _num(self.week52_high, 4),
            "drawdown_52w": _num(self.drawdown_52w),
            "day_change": _num(self.day_change),
            "amount": _num(self.amount, 2),
            "avg_amount_20d": _num(self.avg_amount_20d, 2),
            "turnover": _num(self.turnover) if self.turnover is not None else None,
            "sessions": int(self.sessions),
            "score": _num(self.score),
            "checks": [dict(item) for item in self.checks],
            "vetoed_by": self.vetoed_by,
            "deep_checked": bool(self.deep_checked),
        }


@dataclass
class ScreeningResult:
    id: str
    created_at: str
    as_of: str
    config: dict
    gate: dict
    funnel: dict
    pool: list[Candidate]
    eligible: list[Candidate]
    first: Candidate | None
    warnings: list[str]
    data_info: dict
    elapsed_seconds: float
    # 实时重判 L1 被剔除的候选（含 _check("L1","实时重判","veto",...) 便于复盘）。
    # 仅实时路径可能有值；非实时路径为空且 to_dict 不输出该键（保证回测逐字节一致）。
    realtime_dropped: list[Candidate] = field(default_factory=list)

    def to_dict(self) -> dict:
        payload = {
            "id": self.id,
            "created_at": self.created_at,
            "as_of": self.as_of,
            "config": dict(self.config),
            "gate": self.gate,
            "funnel": dict(self.funnel),
            "pool": [item.to_dict() for item in self.pool],
            "eligible": [item.to_dict() for item in self.eligible],
            "first": self.first.to_dict() if self.first else None,
            "warnings": list(self.warnings),
            "data_info": dict(self.data_info),
            "elapsed_seconds": _num(self.elapsed_seconds, 3),
        }
        if self.realtime_dropped:
            payload["realtime_dropped"] = [item.to_dict() for item in self.realtime_dropped]
        return payload


# ---------------------------------------------------------------------------
# 财务深筛
# ---------------------------------------------------------------------------

FUNDAMENTAL_UNAVAILABLE = {
    "checked": False,
    "net_profit": None,
    "revenue": None,
    "negative_equity": None,
    "veto": None,
    "source": "unavailable",
}


def _recent_quarters(count: int = 4) -> list[tuple[int, int]]:
    """最近 count 个「已结束」季度（新→旧）。"""
    today = date.today()
    year, quarter = today.year, (today.month - 1) // 3 + 1
    result: list[tuple[int, int]] = []
    year, quarter = (year, quarter - 1) if quarter > 1 else (year - 1, 4)
    for _ in range(max(1, int(count))):
        result.append((year, quarter))
        quarter -= 1
        if quarter == 0:
            quarter = 4
            year -= 1
    return result


class FundamentalService:
    """baostock 季度财务：亏损且营收<1亿 / 净资产为负 的深筛否决。

    缓存优先（``universe_fundamentals``）；拉取失败 → ``checked=False``，不否决该票。
    一个实例内复用同一次 baostock login（多次 check 不重复 login/logout），
    用完调用 ``close()`` 释放会话。
    """

    def __init__(self, store: UniverseStore, *, sleep_seconds: float = 0.0) -> None:
        self.store = store
        self.sleep_seconds = max(0.0, float(sleep_seconds))
        self._bs: Any = None
        self._session_started: float | None = None
        self.session_max_age_seconds = 300.0

    def close(self) -> None:
        bs, self._bs = self._bs, None
        self._session_started = None
        if bs is not None:
            try:
                bs.logout()
            except Exception:  # noqa: BLE001
                pass

    def _ensure_session(self) -> None:
        if self._bs is None:
            import baostock as bs

            self._bs = bs
        if self._session_started is not None:
            if time.monotonic() - self._session_started < self.session_max_age_seconds:
                return
            try:
                self._bs.logout()
            except Exception:  # noqa: BLE001
                pass
        login = self._bs.login()
        if getattr(login, "error_code", "0") != "0":
            raise ValueError(f"baostock 登录失败: {getattr(login, 'error_msg', '')}")
        self._session_started = time.monotonic()

    def check(self, code: str) -> dict:
        cached = self.store.get_fundamentals(code)
        if cached is not None and "net_profit" in cached:
            payload = dict(cached)
            payload["source"] = "cached"
            return payload
        payload = self._fetch(code)
        if payload.get("checked"):
            saved = {key: value for key, value in payload.items() if key != "source"}
            try:
                self.store.save_fundamentals(code, saved)
            except (TypeError, ValueError):
                pass  # 个别非 JSON 安全字段不应影响选股
        return payload

    def _fetch(self, code: str) -> dict:
        for attempt in range(2):
            try:
                return self._fetch_once(code)
            except Exception:  # noqa: BLE001 - 会话/网络异常：重连后重试一次
                self.close()
                if attempt == 0:
                    time.sleep(0.2)
        return dict(FUNDAMENTAL_UNAVAILABLE)

    def _fetch_once(self, code: str) -> dict:
        payload = dict(FUNDAMENTAL_UNAVAILABLE)
        # baostock 禁止并发：会话管理 + 季度查询整体持锁，避免与 market 回落链路撞车被拉黑。
        with BAOSTOCK_LOCK:
            self._ensure_session()
            assert self._bs is not None
            profit_row = self._latest_profit_row(self._bs, code)
            balance_row = None
            if profit_row is not None:
                balance_row = self._balance_row(self._bs, code, str(profit_row[2]))
        if profit_row is None:
            return payload
        net_profit = _opt_float(profit_row[6] if len(profit_row) > 6 else None)
        revenue = _opt_float(profit_row[8] if len(profit_row) > 8 else None)
        if net_profit is None or revenue is None:
            return payload  # 字段缺失 → 本票不否决

        negative_equity: bool | None = None
        if balance_row is not None and len(balance_row) > 8:
            # baostock 资产负债表没有 totalAsset/totalLiability 字段，
            # 用 liabilityToAsset > 1（或 assetToEquity < 0）等价判定净资产为负。
            liability_to_asset = _opt_float(balance_row[7])
            asset_to_equity = _opt_float(balance_row[8])
            if liability_to_asset is not None:
                negative_equity = liability_to_asset > 1.0
            elif asset_to_equity is not None:
                negative_equity = asset_to_equity < 0

        veto: str | None = None
        if negative_equity:
            veto = "净资产为负"
        elif net_profit < 0 and revenue < 1e8:
            veto = "亏损且营收<1亿"

        return {
            "checked": True,
            "net_profit": _num(net_profit, 2),
            "revenue": _num(revenue, 2),
            "negative_equity": negative_equity,
            "veto": veto,
            "source": "baostock",
            "stat_date": str(profit_row[2]) if len(profit_row) > 2 else "",
        }

    @staticmethod
    def _latest_profit_row(bs: Any, code: str) -> list[str] | None:
        today = date.today().isoformat()
        for year, quarter in _recent_quarters(4):
            try:
                result_set = bs.query_profit_data(code, year, quarter)
            except Exception:  # noqa: BLE001
                continue
            if getattr(result_set, "error_code", "0") != "0":
                continue
            latest: list[str] | None = None
            while result_set.next():
                row = list(result_set.get_row_data())
                if len(row) <= 8 or not row[2] or str(row[2]) > today:
                    continue
                # 「最新有效一条」：净利润与营业收入都必须有值，否则回退到上一季度。
                if _opt_float(row[6]) is None or _opt_float(row[8]) is None:
                    continue
                latest = row
            if latest is not None:
                return latest
        return None

    @staticmethod
    def _balance_row(bs: Any, code: str, stat_date: str) -> list[str] | None:
        match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(stat_date or ""))
        if not match:
            return None
        year = int(match.group(1))
        month = int(match.group(2))
        quarter = (month - 1) // 3 + 1
        try:
            result_set = bs.query_balance_data(code, year, quarter)
        except Exception:  # noqa: BLE001
            return None
        if getattr(result_set, "error_code", "0") != "0":
            return None
        row: list[str] | None = None
        while result_set.next():
            current = list(result_set.get_row_data())
            if len(current) > 8 and str(current[2]) == str(stat_date):
                row = current
        return row


# ---------------------------------------------------------------------------
# 服务门面
# ---------------------------------------------------------------------------


class ScreenerService:
    def __init__(
        self,
        data_dir: str | Path,
        market: MarketDataService,
        *,
        store: Any | None = None,
        refresher: Any | None = None,
        sleep_seconds: float = 0.0,
    ) -> None:
        """``store``/``refresher`` 可由 create_app 注入（quan_parquet 只读源）；
        未注入时回落本地 universe.db + baostock 旧链路。"""
        self.data_dir = Path(data_dir)
        self.market = market
        self.sleep_seconds = max(0.0, float(sleep_seconds))
        if store is not None:
            self.store = store
            if refresher is not None:
                self.refresher = refresher
            elif getattr(store, "provider", "") == "quan_parquet":
                from .quan_data import QuanRefresher

                self.refresher = QuanRefresher(store)
            else:
                self.refresher = UniverseRefresher(store, market)
        else:
            override = os.environ.get("WB_UNIVERSE_DB")
            db_path = Path(override) if override else self.data_dir / "universe.db"
            self.store = UniverseStore(db_path)
            self.refresher = refresher or UniverseRefresher(self.store, market)

    def _is_quan(self) -> bool:
        return getattr(self.store, "provider", "") == "quan_parquet"

    def defaults(self) -> dict:
        if self._is_quan():
            sources = {
                "provider": "quan_parquet",
                "quan_data_dir": str(self.store.path),
                "daily": "quan_quant daily.parquet + adj_factor.parquet（前复权，不复权原始价 × 因子 ÷ 最新因子）",
                "index": "quan_quant index_daily.parquet（399006/000688 由 scripts/quan_migrate.py 增量回填）",
                "realtime": "腾讯 qt.gtimg.cn 批量快照（GBK，≤80/批）",
                "fundamental": "baostock query_profit_data / query_balance_data（本地缓存，quan 数据无财务字段）",
                "turnover": "quan 数据无换手率字段，turnover 显示为空",
            }
        else:
            sources = {
                "universe_db": str(self.store.path),
                "daily": "baostock query_history_k_data_plus（前复权 adjustflag=2）",
                "index": "baostock 指数日线；sh.000688 用腾讯兜底",
                "realtime": "腾讯 qt.gtimg.cn 批量快照（GBK，≤80/批）",
                "fundamental": "baostock query_profit_data / query_balance_data 季度财务",
            }
        return {
            "config": ScreenerConfig().to_dict(),
            "boards": list(SUPPORTED_BOARDS),
            "coverage": self.store.coverage(),
            "sources": sources,
            "notes": [
                "L0 大盘同步门：板块指数近20日收益 < l0_ret20_open（默认 -3%）才开门；指数缺失按开门降级处理。",
                "L1 A1 超跌：chg_window_days（默认63）日涨幅落在 (chg20_min, chg20_max)=(-25%,-15%) 且距52周高回撤 ≥ 30%，并要求 l1_stabilize_days（默认3）日企稳。",
                "L2 一票否决：ST/退市/-U/上市不足6个交易日/当日涨幅>5%/黑名单，外加财务深筛。",
                "L3 容量：当日成交额 ≥ min_amount（默认8亿）且20日均额 ≥ min_avg_amount_20d（默认5亿）。",
                "L4 排序：pool 按 Chg20D 升序逐只深筛，通过者进 eligible，first = eligible[0]。",
                "L2 部分否决项数据源未覆盖（非标审计/资金占用/立案调查/解禁洪峰），需人工复核。",
            ],
        }

    def coverage(self) -> dict:
        return {"coverage": self.store.coverage(), "refresh": self.refresher.status()}

    def refresh(self, **kwargs: Any) -> dict:
        return self.refresher.start(**kwargs)

    def refresh_status(self) -> dict:
        return self.refresher.status()

    def run(
        self,
        *,
        config: ScreenerConfig | None = None,
        as_of: str | None = None,
        include_realtime: bool = False,
        snapshot_time: datetime | str | None = None,
        session_progress: float | None = None,
        l3_intraday_mode: str = "prorate_after_tail",
    ) -> ScreeningResult:
        return run_screener(
            self.store,
            self.market,
            config,
            as_of=as_of,
            include_realtime=include_realtime,
            snapshot_time=snapshot_time,
            session_progress=session_progress,
            l3_intraday_mode=l3_intraday_mode,
        )


# ---------------------------------------------------------------------------
# 纯函数入口（便于测试）
# ---------------------------------------------------------------------------


def _l1_vectorized(
    metrics_frame: Any,
    target_rows: Sequence[UniverseRow],
    cfg: ScreenerConfig,
    as_of_text: str,
    recent_cutoff: str | None,
    *,
    store: UniverseStore,
) -> tuple[list[Candidate], dict[str, list[Bar]]]:
    """向量化 L1 快路径：一日全池指标表 → polars 阈值比较 → Candidate（与逐 Bar 同口径）。

    入参 ``metrics_frame`` 为 ``L1MetricsCache``（见 ``backend/app/l1_metrics.py``），
    ``metrics_asof(as_of)`` 返回当日全池指标行（列见 ``METRIC_COLUMNS``）。本函数只做
    「切一日 + 与旧路径逐条等价的阈值比较」，指标口径全部由指标表负责，绝不在 Python
    里重建 Bar / 重算指标。

    阈值逐条对齐 ``run_screener`` 逐 Bar 旧路径（判定顺序无关、比较语义相同）：
    - ``sessions >= chg_window_days + 1`` 等价旧 ``len(bars) < chg_need``；
    - ``close > 0``；``chg20d > -1`` 且有限（等价旧 close>0/base>0，base<=0 时旧路径 skip）；
    - ``date >= recent_cutoff``（等价旧 last_bar.date < recent_cutoff 时 skip）；
    - ``week52_high > 0``；超跌带 ``chg20_min < chg20d < chg20_max``；
    - ``close < week52_high * (1 - week52_drawdown)``；
    - ``l1_above_ma20``：``close > ma20``；
    - ``l1_stabilize_days > 0``：``close > recent_low``（近 N 日最低，不含当日）；
    - ``l1_min_rebound``：``chg20d > l1_min_rebound``。

    返回 ``(候选列表, 幸存者 bars)``：候选按 ``target_rows`` 原顺序构造（与旧路径一致）；
    只有 L1 幸存者才按需回取 bars（L2 ``listing_sessions`` 数 bar.date >= ipo_date、
    实时快照叠加仍需要），取数与旧路径同源（``end=as_of`` + ``max_rows=260`` +
    ``_bar_window``），避免为全池重建 Bar。
    """
    import polars as pl  # 局部导入：仅快路径需要 polars，旧逐 Bar 路径（实盘）依赖不变

    if not target_rows:
        return [], {}
    frame = metrics_frame.metrics_asof(as_of_text)
    if frame is None or frame.height == 0:
        # 非选股日 / 指标表未覆盖当日 → 与旧路径「窗口为空」一致，无候选。
        return [], {}

    # chg_need 与旧路径同口径：Chg20D 需 close 与往回 chg_window_days 根 base。
    chg_need = int(cfg.chg_window_days) + 1
    condition = (
        (pl.col("sessions") >= chg_need)
        & (pl.col("close") > 0)
        & pl.col("chg20d").is_not_null()
        & pl.col("chg20d").is_finite()
        # 旧路径另要求 base>0；在 close>0 前提下 base<=0 等价 chg20d<=-1，故等价于 chg20d>-1。
        & (pl.col("chg20d") > -1.0)
        & (pl.col("week52_high") > 0)
        & (pl.col("chg20d") < float(cfg.chg20_max))
        & (pl.col("close") < pl.col("week52_high") * (1.0 - float(cfg.week52_drawdown)))
    )
    if recent_cutoff is not None:
        condition = condition & (pl.col("date") >= str(recent_cutoff))
    if cfg.chg20_min is not None:
        condition = condition & (pl.col("chg20d") > float(cfg.chg20_min))
    if cfg.l1_above_ma20:
        condition = condition & pl.col("ma20").is_not_null() & (
            pl.col("close") > pl.col("ma20")
        )
    if cfg.l1_stabilize_days > 0:
        condition = condition & pl.col("recent_low").is_not_null() & (
            pl.col("close") > pl.col("recent_low")
        )
    if cfg.l1_min_rebound is not None:
        condition = condition & (pl.col("chg20d") > float(cfg.l1_min_rebound))

    # 只保留当日指标行里、属于本轮候选（含 L0 bypass 追加）的代码；一次向量化过滤。
    wanted = [row.code for row in target_rows]
    surviving_by_code = {
        str(item["code"]): item
        for item in frame.filter(pl.col("code").is_in(wanted))
        .filter(condition)
        .to_dicts()
    }

    candidates: list[Candidate] = []
    # 按 target_rows 原顺序构造 Candidate（旧路径即按该顺序 append，保证列表顺序一致）。
    for row in target_rows:
        item = surviving_by_code.get(row.code)
        if item is None:
            continue
        close = float(item["close"])
        chg20d = float(item["chg20d"])
        week52_high = float(item["week52_high"])
        # prev_close 兜底由指标表完成（无前一根时回退自身 close），与旧 Bar 链一致。
        prev_close_raw = item["prev_close"]
        prev_close = close if prev_close_raw is None else float(prev_close_raw)
        day_change_raw = item["day_change"]
        day_change = 0.0 if day_change_raw is None else float(day_change_raw)
        amount_raw = item["amount"]
        avg_amount_raw = item["avg_amount_20d"]
        turnover_raw = item["turnover_rate"]
        candidates.append(
            Candidate(
                code=row.code,
                name=row.name,
                board=row.board,
                close=close,
                prev_close=prev_close,
                as_of=as_of_text,
                chg20d=chg20d,
                week52_high=week52_high,
                drawdown_52w=float(item["drawdown_52w"]),
                day_change=day_change,
                amount=0.0 if amount_raw is None else float(amount_raw),
                avg_amount_20d=0.0 if avg_amount_raw is None else float(avg_amount_raw),
                turnover=None if turnover_raw is None else float(turnover_raw),
                sessions=int(item["sessions"]),
                score=chg20d,
                checks=[],
                vetoed_by=None,
            )
        )

    # L1 幸存者才回取 bars：L2 上市天数（listing_sessions）与实时快照叠加仍要用。
    # ⚠️ 这里**必须走 store.load_history（按幸存者 code 精确查）**，不能贪图「内存已
    # 驻留」去用 daily_panel.history —— 后者即使只查几十个幸存者 code，也要在**全池**
    # 驻留面板上 filter(date) + _adjust_frame(全池) + 重建全池 Bar，成本与旧逐 Bar 路径
    # 相当，会把 L1 向量化省下的时间全吃回去（实测开 DailyPanel 时向量化加速从 ~7×
    # 退化到 1.0×）。load_history 把 code.is_in(幸存者) 下推到 parquet 扫描，只处理
    # 几十个幸存者，才是真正的轻量按需取。两者取数同源同参（end=as_of、max_rows=260、
    # _recent_cutoff/_adjust_frame/_tail_frame/_bar_from_row 同一套），口径逐字节一致。
    bars_by_code: dict[str, list[Bar]] = {}
    if candidates:
        codes = [candidate.code for candidate in candidates]
        history = store.load_history(codes, max_rows=260, end=as_of_text)
        for candidate in candidates:
            bars_by_code[candidate.code] = _bar_window(
                history.get(candidate.code, []), as_of_text,
            )
    return candidates, bars_by_code


def run_screener(
    store: UniverseStore,
    market: MarketDataService,
    config: ScreenerConfig | None = None,
    *,
    as_of: str | None = None,
    include_realtime: bool = False,
    snapshot_time: datetime | str | None = None,
    session_progress: float | None = None,
    l3_intraday_mode: str = "prorate_after_tail",
    index_history: dict[str, list[Bar]] | None = None,
    daily_panel: Any | None = None,
    metrics_frame: Any | None = None,
) -> ScreeningResult:
    """``snapshot_time`` / ``session_progress`` / ``l3_intraday_mode``：实时口径入参。

    - ``snapshot_time``：本次实时快照的时点（datetime / ISO 串）。用于 L3 两段式判定
      「是否已过 14:30」与 ``data_info.snapshot_time`` 标注；缺省时取本批快照里最大的
      ``timestamp`` 字段。**仅影响 ``include_realtime=True`` 的路径**，非实时路径不读取。
    - ``session_progress``：显式指定交易时段进度 0~1（缺省由 ``snapshot_time`` 经
      ``domain.session_progress`` 现算）。测试可直接注入 09:40 / 14:35 等时点。
    - ``l3_intraday_mode``：盘中 L3 当日额口径（``avg_only`` / ``prorate_after_tail``，
      与 ``StrategyConfig.l3_intraday_mode`` 同枚举）。仅实时路径生效；非实时路径
      （回测 / 仅日线选股）仍按「当日额 + 20 日均额」双判，输出与旧版逐字节一致。

    ``index_history``：按板块名预加载的指数日线（升序，截至最新交易日）。

    回测时间旅行场景必须传入：store.load_index(max_rows=260) 只回「截至最新日」
    的最近 260 根，回测 early as_of 一切窗口就不足 21 根（误报 L0 降级）。
    传入后 L0 直接复用，_bar_window(as_of) 切出的是 as_of 往前 260 根。

    ``daily_panel``：可选的预加载日线面板（``QuanStore.load_daily_panel`` 产出）。
    回测逐日选股时传入可把「每天重扫 parquet + 重跑复权」收敛为一次加载 + 逐日内存
    切片，逐日窗口与 ``store.load_history(end=as_of)`` 逐字节一致。缺省（实盘 /
    其他调用方）为 ``None``，走原有 per-call 加载，行为完全不变。

    ``metrics_frame``：可选的 ``L1MetricsCache``（见 ``backend/app/l1_metrics.py``）。
    回测逐日选股时传入：L1 直接用预计算指标表 ``metrics_asof(as_of)`` 切一日做向量化
    阈值比较，不再为全池重建 Bar 指标（逐 Bar 路径的主要耗时）；L1 幸存者仍按需回取
    bars 供 L2/实时叠加。缺省 ``None``（实盘 / 其他调用方）走原有逐 Bar 路径，行为完全
    不变。快路径口径见 ``_l1_vectorized``。
    """
    started = time.perf_counter()
    cfg = config or ScreenerConfig()
    warnings: list[str] = []

    latest = store.latest_trade_date()
    if as_of is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(as_of)):
            raise ValueError("as_of 必须为 YYYY-MM-DD")
        as_of_text = str(as_of)
    else:
        as_of_text = latest or date.today().isoformat()
        if latest is None:
            warnings.append("universe 日线缓存为空，请先刷新数据后再运行选股")

    boards = list(cfg.boards)
    rows = store.list_codes(boards)
    rows_by_code = {row.code: row for row in rows}

    # -- L0 大盘同步门 ---------------------------------------------------
    gate_boards: dict[str, dict] = {}
    # 收集全部板块指数的交易日（A 股各板块共用同一交易日历），用于兜底过滤
    # 「as_of 前最近 N 个交易日必须有有效日线」。index_bars 已被 _bar_window 截到 <= as_of。
    trading_dates: set[str] = set()
    for board in boards:
        index_code = BOARD_INDEX[board]
        if index_history is not None and board in index_history:
            index_all = index_history[board]
        else:
            index_all = store.load_index(index_code, max_rows=260)
        index_bars = _bar_window(index_all, as_of_text)
        for _bar in index_bars:
            trading_dates.add(_bar.date)
        entry: dict[str, Any] = {
            "index": index_code,
            "ret20": None,
            "open": True,  # 指数缺失 → 降级按开门处理
            "date": None,
            "bypass": False,
            "bypass_deep_count": 0,
        }
        if len(index_bars) >= 21 and index_bars[-21].close > 0:
            ret20 = index_bars[-1].close / index_bars[-21].close - 1
            # l0_ret20_open：放宽开门阈值（默认 None = < 0 才开）
            open_threshold = (
                float(cfg.l0_ret20_open) if cfg.l0_ret20_open is not None else 0.0
            )
            entry = {
                "index": index_code,
                "ret20": _num(ret20),
                "open": bool(ret20 < open_threshold),
                "date": index_bars[-1].date,
                "bypass": False,
                "bypass_deep_count": 0,
            }
        else:
            warnings.append(
                f"{board}指数 {index_code} 日线不足21根（缺失或未回补），L0 按开门降级处理"
            )
        gate_boards[board] = entry
    gate_open = any(entry["open"] for entry in gate_boards.values())
    gate = {"boards": gate_boards, "open": bool(gate_open)}

    # -- 兜底过滤阈值：as_of 前最近 N 个交易日的起点（行情自然淘汰） ----------------
    # 退市票日线止于退市日，_bar_window(as_of) 会保留其全部历史（末根=退市日），
    # 窗口并不「不足」；因此仅靠 L1 的 21 根窗口无法剔除「已退市但历史够长」的票。
    # 这里以板块指数交易日历为基准，取 as_of 前第 N 个交易日作为 recent_cutoff，
    # 要求候选票末根日线日期 >= recent_cutoff 且 close>0，才能进入后续漏斗。
    recent_cutoff: str | None = None
    n_recent = max(int(cfg.min_recent_trade_days), 1)
    if trading_dates:
        ordered = sorted(trading_dates)
        if len(ordered) >= n_recent:
            recent_cutoff = ordered[-n_recent]
        else:  # 交易日不足 N（数据极端稀疏）→ 退化为要求「末根=as_of 前最后一个交易日」
            recent_cutoff = ordered[-1]

    funnel = {
        "universe": len(rows),
        "after_l0": 0,
        "after_l1": 0,
        "after_l2": 0,
        "after_l3": 0,
        "eligible": 0,
        "deep_checked": 0,
    }

    # -- L1 A1 超跌 ------------------------------------------------------
    open_boards = {board for board, entry in gate_boards.items() if entry["open"]}
    target_rows = [row for row in rows if row.board in open_boards]

    # L0 个股深度超跌旁路：即使 L0 关门，若板块内存在 Chg20D < l0_stock_bypass_chg20d
    # 的标的，把这些标的单独加入候选（其余 L0 关门板块的标的仍被排除）。
    # 内存关键：用 QuanStore.chg20d_asof 只扫 close 列（不构建 52 万根 Bar），
    # 否则 2G ECS 上全池 2000 只 × 260 根 ≈ 500MB 会 OOM。
    bypass_codes: set[str] = set()
    if cfg.l0_stock_bypass_chg20d is not None:
        closed_boards = {board for board, entry in gate_boards.items() if not entry["open"]}
        bypass_rows = [row for row in rows if row.board in closed_boards]
        if bypass_rows:
            chg20d_by_code: dict[str, float] = {}
            if hasattr(store, "chg20d_asof"):
                chg20d_by_code = store.chg20d_asof(
                    [row.code for row in bypass_rows], as_of=as_of_text,
                )
            else:  # 回落：UniverseStore 无 polars，退回 load_history（仅旧链路）
                bypass_history = store.load_history(
                    [row.code for row in bypass_rows], max_rows=260, end=as_of_text,
                )
                for row in bypass_rows:
                    bars = _bar_window(bypass_history.get(row.code, []), as_of_text)
                    if len(bars) >= 21 and bars[-21].close > 0 and bars[-1].close > 0:
                        chg20d_by_code[row.code] = bars[-1].close / bars[-21].close - 1
            threshold = float(cfg.l0_stock_bypass_chg20d)
            codes_by_board: dict[str, int] = {}
            for row in bypass_rows:
                chg20d = chg20d_by_code.get(row.code)
                if chg20d is not None and chg20d < threshold:
                    bypass_codes.add(row.code)
                    codes_by_board[row.board] = codes_by_board.get(row.board, 0) + 1
            for board, count in codes_by_board.items():
                gate_boards[board]["bypass"] = True
                gate_boards[board]["bypass_deep_count"] = count
        if bypass_codes:
            gate_open = True
            gate["open"] = True
            gate["bypass_codes_count"] = len(bypass_codes)
            warnings.append(
                f"L0 个股深度超跌旁路生效：{len(bypass_codes)} 只标的 Chg20D < "
                f"{cfg.l0_stock_bypass_chg20d * 100:.0f}%，已单独开门"
            )
        target_rows = target_rows + [row for row in bypass_rows if row.code in bypass_codes]
    funnel["after_l0"] = len(target_rows)

    candidates: list[Candidate] = []
    bars_by_code: dict[str, list[Bar]] = {}
    if target_rows and metrics_frame is not None:
        # 向量化 L1 快路径（回测逐日选股）：预计算指标表切一日 → polars 一次性套全部
        # L1 阈值，不再为全池重建 260 根 Bar（逐 Bar 路径的主要耗时）。口径见
        # _l1_vectorized；L1 幸存者才按需回取 bars 供 L2 上市天数与实时快照使用。
        candidates, bars_by_code = _l1_vectorized(
            metrics_frame,
            target_rows,
            cfg,
            as_of_text,
            recent_cutoff,
            store=store,
        )
    elif target_rows:
        # end=当次选股时点：历史回看（回测/指定 as_of）必须取「截至 as_of 的最近
        # 260 根」，否则 tail 会落在 as_of 之后 → 早期时点窗口为空、永远选不出票。
        # daily_panel（回测逐日选股）命中时走内存切片，逐日窗口与下面 load_history
        # 逐字节一致，但不再每天重扫 parquet + 重跑复权。
        if daily_panel is not None:
            history = daily_panel.history(
                [row.code for row in target_rows], as_of_text, max_rows=260,
            )
        else:
            history = store.load_history(
                [row.code for row in target_rows], max_rows=260, end=as_of_text,
            )
        for row in target_rows:
            bars = _bar_window(history.get(row.code, []), as_of_text)
            chg_need = cfg.chg_window_days + 1  # B1: Chg20D 窗口（默认 63 → 需 64 根）
            if len(bars) < chg_need:
                continue
            # 兜底过滤（行情自然淘汰）：as_of 前最近 N 个交易日内必须有有效日线。
            # 末根日线太陈旧（< recent_cutoff）说明该票已退市或长期停牌，不可选；
            # 末根 close<=0 同样视为无效。此判定只看 as_of 口径，不含任何未来信息。
            last_bar = bars[-1]
            if last_bar.close <= 0 or (
                recent_cutoff is not None and last_bar.date < recent_cutoff
            ):
                continue
            close = bars[-1].close
            base = bars[-chg_need].close
            if close <= 0 or base <= 0:
                continue
            chg20d = close / base - 1
            week52_high = max((bar.high for bar in bars[-250:] if bar.high > 0), default=close)
            if week52_high <= 0:
                continue
            drawdown = 1 - close / week52_high
            # B1: L1 超跌带 = chg20_min < chg20d < chg20_max（chg20_min 默认 -0.25，
            # 排除已自由落体的追高/接飞刀标的；None = 不设下限，向后兼容旧行为）。
            oversold_band = chg20d < cfg.chg20_max
            if cfg.chg20_min is not None:
                oversold_band = oversold_band and chg20d > float(cfg.chg20_min)
            if not (oversold_band and close < week52_high * (1 - cfg.week52_drawdown)):
                continue
            # L1 企稳（开关，默认全关 = 原行为）：深跌入选后要求已有止跌/企稳信号，
            # 避免选到仍在下杀的价值陷阱。bars 已保证 ≥21 根（上面 len(bars)<21 兜底）。
            if cfg.l1_above_ma20:
                window20 = bars[-20:]
                ma20 = sum(bar.close for bar in window20) / len(window20)
                if close <= ma20:
                    continue
            if cfg.l1_stabilize_days > 0:
                # 排除当日：close 必须站上前 N 日最低（止跌），否则视为仍在下杀。
                recent_low = min(bar.low for bar in bars[-cfg.l1_stabilize_days - 1:-1])
                if close <= recent_low:
                    continue
            if cfg.l1_min_rebound is not None and chg20d <= cfg.l1_min_rebound:
                continue
            prev_close = bars[-1].prev_close
            if prev_close is None or prev_close <= 0:
                prev_close = bars[-2].close if len(bars) >= 2 else close
            day_change = close / prev_close - 1 if prev_close > 0 else 0.0
            window20 = bars[-20:]
            avg_amount_20d = (
                sum(bar.amount for bar in window20) / len(window20) if window20 else 0.0
            )
            bars_by_code[row.code] = bars
            candidates.append(
                Candidate(
                    code=row.code,
                    name=row.name,
                    board=row.board,
                    close=close,
                    prev_close=prev_close,
                    as_of=as_of_text,
                    chg20d=chg20d,
                    week52_high=week52_high,
                    drawdown_52w=drawdown,
                    day_change=day_change,
                    amount=bars[-1].amount,
                    avg_amount_20d=avg_amount_20d,
                    turnover=bars[-1].turnover_rate,
                    sessions=len(bars),
                    score=chg20d,
                    checks=[],
                    vetoed_by=None,
                )
            )
        # 只保留通过 L1 的 Bar（bars_by_code），其余全量 Bar 立即释放，降低后续阶段峰值。
        history = None
    funnel["after_l1"] = len(candidates)

    # -- 实时快照叠加（仅对通过 L1 的票） --------------------------------
    realtime_applied = False
    realtime_quotes = 0
    realtime_dropped: list[Candidate] = []
    effective_snapshot = _parse_snapshot_time(snapshot_time)
    progress: float | None = session_progress
    # L3 实际使用的当日额口径："daily"（非实时）/ "avg_only" / "prorate_after_tail"
    l3_mode_used = "daily"
    if include_realtime and candidates and market is not None:
        try:
            quotes = market.fetch_quotes_batch([candidate.code for candidate in candidates])
        except Exception as exc:  # noqa: BLE001 - 快照失败整体降级
            quotes = {}
            warnings.append(f"实时快照拉取失败，已回落到日线口径: {exc}")
        # 快照时点：显式入参优先；否则取本批快照里最大的 timestamp（腾讯每只都带）。
        if effective_snapshot is None:
            quote_times = [
                parsed
                for parsed in (
                    _parse_snapshot_time((quote or {}).get("timestamp"))
                    for quote in quotes.values()
                )
                if parsed is not None
            ]
            if quote_times:
                effective_snapshot = max(quote_times)
        snapshot_date = effective_snapshot.date().isoformat() if effective_snapshot else None
        matched = 0
        overlaid: set[str] = set()
        for candidate in candidates:
            quote = quotes.get(candidate.code)
            if not quote:
                continue
            price_now = _opt_float(quote.get("price"))
            if price_now is None or price_now <= 0:
                continue
            bars = bars_by_code.get(candidate.code, [])
            chg_need = cfg.chg_window_days + 1
            if len(bars) < chg_need or bars[-chg_need].close <= 0:
                continue
            prev_close = _opt_float(quote.get("prev_close")) or candidate.prev_close
            candidate.close = price_now
            candidate.prev_close = prev_close
            candidate.chg20d = price_now / bars[-chg_need].close - 1
            candidate.day_change = price_now / prev_close - 1 if prev_close > 0 else candidate.day_change
            amount = _opt_float(quote.get("amount"))
            if amount is not None:
                candidate.amount = amount
            turnover = _opt_float(quote.get("turnover_rate"))
            if turnover is not None:
                candidate.turnover = turnover
            if candidate.week52_high > 0:
                candidate.drawdown_52w = 1 - price_now / candidate.week52_high
            candidate.score = candidate.chg20d
            candidate.checks.append(
                _check("L1", "实时快照", "pass", f"用腾讯快照 price={price_now:.3f} 重算")
            )
            overlaid.add(candidate.code)
            matched += 1
        if quotes:
            realtime_applied = True
            realtime_quotes = matched
            if matched == 0:
                warnings.append("实时快照无有效价格，已回落到日线口径")
        elif not any("实时快照拉取失败" in item for item in warnings):
            warnings.append("实时快照无返回，已回落到日线口径")

        # -- 实时重判 L1（设计 §2.2）-----------------------------------
        # 只改排序不改集合会让实时价永远踢不掉票；这里按实时值重跑 chg20d / 52 周回撤 /
        # 企稳 / ma20 / min_rebound，不通过者移出候选集，并在其 checks 留 veto 供复盘。
        if realtime_applied and overlaid:
            kept: list[Candidate] = []
            for candidate in candidates:
                if candidate.code not in overlaid:
                    kept.append(candidate)
                    continue
                metrics = _realtime_l1_metrics(
                    bars_by_code.get(candidate.code, []),
                    candidate.close,
                    snapshot_date=snapshot_date,
                    cfg=cfg,
                    week52_high=candidate.week52_high,
                )
                vetoes = _realtime_l1_vetoes(metrics, candidate.close, cfg)
                detail = _realtime_l1_detail(metrics)
                if vetoes:
                    candidate.checks.append(
                        _check("L1", "实时重判", "veto", f"{'、'.join(vetoes)}（{detail}）")
                    )
                    candidate.vetoed_by = f"L1 实时重判：{vetoes[0]}"
                    realtime_dropped.append(candidate)
                else:
                    candidate.checks.append(_check("L1", "实时重判", "pass", detail))
                    kept.append(candidate)
            candidates = kept
            if realtime_dropped:
                warnings.append(
                    f"实时重判剔除 {len(realtime_dropped)} 只"
                    "（实时价已不在超跌带 / 回撤不足 / 未企稳）"
                )
        if include_realtime:
            funnel["l1_realtime_dropped"] = len(realtime_dropped)
        # L3 当日额口径：14:30 后才按进度折算（早盘累计额天然偏低，直接折算会误杀）。
        if realtime_applied:
            if progress is None and effective_snapshot is not None:
                progress = _session_progress(effective_snapshot)
            mode = (
                l3_intraday_mode
                if l3_intraday_mode in ("avg_only", "prorate_after_tail")
                else "prorate_after_tail"
            )
            if mode == "prorate_after_tail" and progress is not None and progress >= L3_PRORATE_PROGRESS:
                l3_mode_used = "prorate_after_tail"
            else:
                l3_mode_used = "avg_only"
    if include_realtime:
        # 候选为空 / 未注入 market 时也保留该计数键（默认 0），便于前端/复盘统一读取。
        funnel.setdefault("l1_realtime_dropped", len(realtime_dropped))

    # -- L2 一票否决（快筛） --------------------------------------------
    blacklist = _normalize_blacklist(cfg.blacklist)
    warnings.append(
        "L2 部分否决项数据源未覆盖，需人工复核：非标审计/资金占用/立案调查/解禁洪峰"
    )
    l2_pass: list[Candidate] = []
    for candidate in candidates:
        row = rows_by_code.get(candidate.code)
        checks = candidate.checks
        vetoed_by: str | None = None

        def add_rule(rule: str, violated: bool, detail: str) -> None:
            nonlocal vetoed_by
            status = "veto" if violated else "pass"
            checks.append(_check("L2", rule, status, detail))
            if violated and vetoed_by is None:
                vetoed_by = rule

        add_rule(
            "ST/*ST",
            bool(cfg.exclude_st and is_st_name(candidate.name)),
            candidate.name,
        )
        add_rule(
            "退市风险",
            bool(cfg.exclude_delisting and is_delisting_name(candidate.name)),
            candidate.name,
        )
        add_rule(
            "科创板未盈利(-U)",
            bool(cfg.exclude_unprofitable_u and is_unprofitable_u_name(candidate.name)),
            candidate.name,
        )
        listing_sessions = candidate.sessions
        if row is not None and row.ipo_date:
            bars = bars_by_code.get(candidate.code, [])
            listing_sessions = sum(1 for bar in bars if bar.date >= row.ipo_date)
        add_rule(
            f"上市不足{cfg.min_listing_sessions}个交易日",
            bool(cfg.min_listing_sessions > 0 and listing_sessions < cfg.min_listing_sessions),
            f"上市{listing_sessions}个交易日" if row is not None and row.ipo_date else f"库内{listing_sessions}根",
        )
        add_rule(
            f"当日涨幅>{cfg.day_change_max:.0%}",
            bool(candidate.day_change > cfg.day_change_max),
            f"{candidate.day_change:.2%}",
        )
        add_rule(
            "黑名单",
            candidate.code in blacklist,
            "命中黑名单" if candidate.code in blacklist else "",
        )
        # 数据源未覆盖的否决项：明确标 unknown，人工复核。
        checks.append(
            _check(
                "L2",
                "非标审计/资金占用/立案调查/解禁洪峰",
                "unknown",
                "数据源未覆盖，需人工复核",
            )
        )
        candidate.vetoed_by = vetoed_by
        if vetoed_by is not None:
            continue
        l2_pass.append(candidate)
    funnel["after_l2"] = len(l2_pass)

    # -- L3 容量 ---------------------------------------------------------
    # 非实时路径（daily）：当日额 + 20 日均额双判（旧口径，逐字节不变）。
    # 实时路径（l3_mode_used）：avg_only 只判均额；prorate_after_tail 且已过 14:30 时
    # 加判 amount / session_progress >= min_amount（早盘/午盘不判当日额）。
    pool: list[Candidate] = []
    for candidate in l2_pass:
        checks = candidate.checks
        amount_rule = f"当日成交额≥{cfg.min_amount / 1e8:.1f}亿"
        if l3_mode_used == "prorate_after_tail" and progress:
            effective_amount = candidate.amount / max(float(progress), 1e-9)
            amount_ok = effective_amount >= cfg.min_amount
            checks.append(
                _check(
                    "L3",
                    amount_rule,
                    "pass" if amount_ok else "veto",
                    f"{effective_amount / 1e8:.2f}亿（按进度{progress:.0%}折算）",
                )
            )
        elif l3_mode_used == "avg_only":
            # 盘中不判当日额（累计额天然偏低）：只留痕，不否决。
            amount_ok = True
            checks.append(
                _check(
                    "L3",
                    amount_rule,
                    "unknown",
                    f"盘中仅判20日均额（l3_mode={l3_intraday_mode}）",
                )
            )
        else:
            amount_ok = candidate.amount >= cfg.min_amount
            checks.append(
                _check(
                    "L3",
                    amount_rule,
                    "pass" if amount_ok else "veto",
                    f"{candidate.amount / 1e8:.2f}亿",
                )
            )
        avg_ok = candidate.avg_amount_20d >= cfg.min_avg_amount_20d
        checks.append(
            _check(
                "L3",
                f"20日均额≥{cfg.min_avg_amount_20d / 1e8:.1f}亿",
                "pass" if avg_ok else "veto",
                f"{candidate.avg_amount_20d / 1e8:.2f}亿",
            )
        )
        if amount_ok and avg_ok:
            pool.append(candidate)
        else:
            candidate.vetoed_by = "L3 容量不足"
    pool.sort(key=lambda item: (item.chg20d, item.code))
    funnel["after_l3"] = len(pool)

    # -- L4 排序取第一 + 财务深筛 ---------------------------------------
    eligible: list[Candidate] = []
    fundamental_status = "disabled"
    if not cfg.enable_fundamental_veto:
        eligible = list(pool)
        warnings.append("财务深筛已关闭（enable_fundamental_veto=False），L4 不否决")
    else:
        fundamental = FundamentalService(store)
        deep_checked = 0
        applied = 0
        unavailable = 0
        try:
            for candidate in pool:
                if deep_checked >= cfg.max_deep_checks:
                    break
                candidate.deep_checked = True
                deep_checked += 1
                try:
                    info = fundamental.check(candidate.code)
                except Exception as exc:  # noqa: BLE001 - 深筛失败降级为未查
                    info = dict(FUNDAMENTAL_UNAVAILABLE)
                    warnings.append(f"财务深筛异常（{candidate.code}）: {exc}")
                if info.get("checked"):
                    applied += 1
                    veto = info.get("veto")
                    if veto:
                        candidate.vetoed_by = str(veto)
                        candidate.checks.append(_check("L2", "财务深筛", "veto", str(veto)))
                        continue
                    candidate.checks.append(
                        _check(
                            "L2",
                            "财务深筛",
                            "pass",
                            f"净利={info.get('net_profit')} 营收={info.get('revenue')}",
                        )
                    )
                else:
                    unavailable += 1
                    candidate.checks.append(
                        _check("L2", "财务深筛", "unknown", "财务数据不可用，未否决")
                    )
                eligible.append(candidate)
        finally:
            fundamental.close()
        # 超出深筛上限的候选没有被任何规则否决，保留为 eligible（deep_checked=false），
        # 避免池内轮动因上限截断而少票。
        unchecked = pool[deep_checked:]
        if unchecked:
            eligible.extend(unchecked)
            warnings.append(
                f"深度财务校验仅覆盖前 {cfg.max_deep_checks} 只，其余 {len(unchecked)} 只未深筛（deep_checked=false）"
            )
        funnel["deep_checked"] = deep_checked
        if unavailable and applied:
            fundamental_status = "partial"
        elif unavailable:
            fundamental_status = "unavailable"
        else:
            fundamental_status = "applied"
        if unavailable:
            warnings.append("财务数据不可用，L2 深筛降级（未覆盖的票不否决，需人工复核）")

    first = eligible[0] if eligible else None
    if not gate_open:
        warnings.append("L0 大盘门关闭，本轮空仓等待")
    elif not pool:
        warnings.append("L0–L3 后无候选，本轮空仓等待")
    elif first is None:
        warnings.append("候选池无通过财务深筛的标的，本轮无可用第一名")
    funnel["eligible"] = len(eligible)

    elapsed = round(time.perf_counter() - started, 3)
    data_info = {
        "universe_db": str(getattr(store, "path", "")),
        "coverage": store.coverage(),
        "realtime": bool(realtime_applied),
        "realtime_quotes": int(realtime_quotes),
        "fundamental": fundamental_status,
        "elapsed_seconds": elapsed,
    }
    if include_realtime:
        # 实时口径标注（设计 §2.4）：as_of 仍为日线最新交易日（窗口口径不变），
        # 另以 as_of_basis 显式区分「纯日线」与「日线收盘+实时快照」，不假装可复现。
        data_info.update({
            "as_of_basis": "daily_close+realtime" if realtime_applied else "daily_close",
            "snapshot_time": (
                effective_snapshot.isoformat(timespec="seconds")
                if realtime_applied and effective_snapshot is not None
                else None
            ),
            "session_progress": _num(progress, 4) if realtime_applied and progress is not None else None,
            "l3_mode": l3_mode_used if realtime_applied else "daily",
        })
    return ScreeningResult(
        id="run_" + uuid.uuid4().hex[:12],
        created_at=utc_now(),
        as_of=as_of_text,
        config=cfg.to_dict(),
        gate=gate,
        funnel=funnel,
        pool=pool,
        eligible=eligible,
        first=first,
        warnings=warnings,
        data_info=data_info,
        elapsed_seconds=elapsed,
        realtime_dropped=realtime_dropped,
    )
