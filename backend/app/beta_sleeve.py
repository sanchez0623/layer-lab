"""指数 beta 腿（ETF）的纯决策逻辑：入场、出场、仓位。

设计约束（见 AGENTS.md 架构原则 1）：回测与模拟盘共用这里的同一份判定，
不在两边各写一套阈值。本模块不碰网络、不碰账户，只吃「指数收盘序列 + 配置」，
方便单测。

语义（用户确认）：
- 触发不是「L0 大门关闭」，而是「个股轮动当前空仓」——即使大门开着，只要
  L3/L4 选不出股票，也继续持有 ETF。
- 一旦选出个股，ETF 让位（卖出换股）；ETF 与个股互斥。
- ETF 自己的退出只由两条决定：指数收盘跌破出场均线，或 ETF 价格触及硬止损。
- 入场保护（可选，默认关闭）：指数相对入场均线偏离过大时不追高；清仓后冷却
  N 个交易日内不再入场。两项都是为了压掉「均线附近反复打脸」的高频磨损。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .domain import Bar, money


def sma(values: Sequence[float], window: int) -> float | None:
    """简单移动平均；样本不足返回 None。"""
    if window <= 0 or len(values) < window:
        return None
    total = sum(float(item) for item in values[-window:])
    return total / window


def index_closes(bars: Sequence[Bar]) -> list[float]:
    return [float(item.close) for item in bars]


def entry_allowed(
    index_bars: Sequence[Bar], entry_ma_days: int, exit_ma_days: int | None = None,
    *, max_deviation: float = 0.0, require_exit_ma: bool = True,
) -> bool:
    """入场：指数收盘站上 N 日均线（趋势向上才吃 beta）。

    ``require_exit_ma``（默认开）：额外要求同时站上出场均线，否则「刚因跌破 20 日线清仓、
    次日又因仍在 60 日线上方买回」会在 T+1 限制下反复空转（买了当天卖不掉，只能白扛一天）。
    关闭时入场只看入场均线（+ 不追高 / 冷却），不被出场均线额外卡住——V 型反弹可更早入场，
    代价是均线粘合期的隔日翻多磨损重新放开。

    ``max_deviation``：不追高保护（0~1 小数，0 表示关闭）。指数收盘高于入场均线的
    幅度超过该比例时不建仓——避免在「反弹确认」的末段追买。回测复盘显示，偏离
    入场均线 >8% 的入场几乎全是亏损单（追高），而趋势启动初期的入场偏离度较小。
    """
    closes = index_closes(index_bars)
    average = sma(closes, entry_ma_days)
    if average is None or average <= 0 or closes[-1] <= average:
        return False
    if max_deviation and max_deviation > 0:
        if closes[-1] > average * (1 + float(max_deviation)):
            return False
    if require_exit_ma and exit_ma_days:
        exit_average = sma(closes, exit_ma_days)
        if exit_average is None or closes[-1] <= exit_average:
            return False
    return True


def cash_parking_entry_allowed(
    *, stock_held: bool, primary_held: bool, stock_target_selected: bool,
) -> bool:
    """cash_parking 入场（纯函数）：两只主力都空仓、且次日没有个股建仓计划才买。

    - ``stock_held``：收盘时个股仍有持仓；
    - ``primary_held``：收盘时 159915 仍有 BETA 持仓；
    - ``stock_target_selected``：当日已选出个股，T+1 开盘就要建仓——必须拦截，
      否则补位买单与个股买单在同一天开盘抢同一笔现金（用户确认口径）。

    不读指数均线、不读补位 ETF 自身均线：这是「闲置资金停车场」，不是择时防守。
    """
    return not (stock_held or primary_held or stock_target_selected)


def cash_parking_exit_reason(
    defensive_closes: Sequence[float], entry_cost: float, last_price: float,
    *, exit_ma_days: int | None, hard_stop_pct: float | None, primary_entry_ok: bool,
    stock_funding_needed: bool,
) -> str | None:
    """cash_parking 出场：让位优先，其次自身硬止损 / 跌破自身 MA。

    让位是「停车场」语义的核心：159915 要买、或个股买入现金不足时，补位 ETF
    必须整体卖出腾现金——比自身技术信号优先。硬止损与 MA 出场用补位 ETF 自己的
    收盘价，与主腿的指数信号无关。

    ``exit_ma_days`` / ``hard_stop_pct`` 传 0 或 None 表示该条技术出场关闭
    （回测页两个开关），此时只剩让位与另一条技术出场；让位始终优先。
    """
    if primary_entry_ok:
        return "腾现金买159915"
    if stock_funding_needed:
        return "个股资金不足，补位ETF整体让位"
    return exit_reason_from_closes(
        defensive_closes, entry_cost, last_price,
        exit_ma_days=exit_ma_days, hard_stop_pct=hard_stop_pct,
    )


def reentry_cooldown_ready(
    exit_date: str | None, today: str, cooldown_days: int,
    trade_days: Sequence[str] | None,
) -> bool:
    """清仓后的再入场冷却是否已满足（按交易日计）。

    ``trade_days`` 为覆盖 [exit_date, today] 的升序交易日列表；``None`` 表示日历
    不可用——此时放行（宁可恢复交易，也不因数据缺失永久空仓）。
    """
    if not exit_date or not cooldown_days or int(cooldown_days) <= 0:
        return True
    if trade_days is None:
        return True
    exit_text, today_text = str(exit_date)[:10], str(today)[:10]
    if today_text <= exit_text:
        return False
    elapsed = sum(1 for day in trade_days if exit_text < str(day)[:10] <= today_text)
    return elapsed >= int(cooldown_days)


def exit_reason_from_closes(
    closes: Sequence[float], entry_cost: float, last_price: float,
    *, exit_ma_days: int | None, hard_stop_pct: float | None,
) -> str | None:
    """出场判定的收盘序列版：硬止损优先，其次跌破 exit_ma_days 日均线。

    防御 ETF 的均线信号用**自身收盘价**，因此不能直接复用只吃指数 Bar 的
    ``exit_reason``；把公共判定抽到这里，两种标的共用同一份口径（架构原则 1）。

    ``exit_ma_days`` / ``hard_stop_pct`` 传 0 或 None 表示关闭该项出场判定。
    """
    if hard_stop_pct and hard_stop_pct > 0 and entry_cost > 0 and last_price > 0:
        if last_price <= entry_cost * (1 - hard_stop_pct):
            return f"ETF硬止损{hard_stop_pct * 100:.1f}%"
    if exit_ma_days and exit_ma_days > 0:
        average = sma(closes, exit_ma_days)
        if average is not None and closes:
            if float(closes[-1]) < average:
                return f"指数跌破{exit_ma_days}日线"
    return None


def exit_reason(
    index_bars: Sequence[Bar], entry_cost: float, last_price: float,
    *, exit_ma_days: int | None, hard_stop_pct: float | None,
) -> str | None:
    """出场判定，返回可读原因；继续持有返回 None。

    - 硬止损优先：ETF 价格较建仓成本回撤 ≥ hard_stop_pct。
    - 趋势出场：指数收盘跌破 exit_ma_days 日均线。
    - 任一项传 0/None 即关闭该项（主腿不使用，保留给补位腿开关）。
    """
    return exit_reason_from_closes(
        index_closes(index_bars), entry_cost, last_price,
        exit_ma_days=exit_ma_days, hard_stop_pct=hard_stop_pct,
    )


def target_quantity(
    equity: float, position_pct: float, price: float, *, min_qty: int = 100, step: int = 100,
) -> int:
    """按「账户权益 × 仓位比例」计算可买份数，向下取整到申报单位。"""
    if equity <= 0 or position_pct <= 0 or price <= 0:
        return 0
    budget = equity * position_pct
    raw = int(budget / price)
    step = max(1, int(step))
    qty = (raw // step) * step
    if qty < min_qty:
        return 0
    return qty


def rebalance_buy_quantity(
    equity: float, position_pct: float, current_beta_value: float, price: float,
    *, tolerance_pct: float = 0.0, available_cash: float | None = None,
    min_qty: int = 100, step: int = 100,
) -> int:
    """持仓期再平衡补仓份数（只补不减、不卖个股）。

    ``target = equity × position_pct``，缺口 = ``target − current_beta_value``：
    - 缺口 ≤ ``tolerance_pct × equity`` → 0（避免每日小额补仓磨损）；
    - 预算 = ``min(缺口, available_cash / 1.002)``（留 0.2% 给费用）；
    - 向下取整到申报单位，低于 ``min_qty`` → 0。
    """
    if equity <= 0 or position_pct <= 0 or price <= 0:
        return 0
    deficit = float(equity) * float(position_pct) - max(0.0, float(current_beta_value))
    if deficit <= 0 or deficit <= float(tolerance_pct or 0.0) * float(equity):
        return 0
    budget = deficit
    if available_cash is not None:
        budget = min(budget, max(0.0, float(available_cash)) / 1.002)
    raw = int(budget / price)
    step = max(1, int(step))
    qty = (raw // step) * step
    if qty < min_qty:
        return 0
    return qty


@dataclass(slots=True)
class BetaSnapshot:
    """报告/前端展示用的 beta 腿摘要。"""

    symbol: str
    enabled: bool
    entry_date: str | None = None
    exit_date: str | None = None
    entry_cost: float = 0.0
    exit_price: float = 0.0
    pnl: float = 0.0
    holding_days: int = 0
    exit_reason: str | None = None
    trade_count: int = 0

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol, "enabled": self.enabled,
            "entry_date": self.entry_date, "exit_date": self.exit_date,
            "entry_cost": money(self.entry_cost), "exit_price": self.exit_price,
            "pnl": money(self.pnl), "holding_days": self.holding_days,
            "exit_reason": self.exit_reason, "trade_count": self.trade_count,
        }
