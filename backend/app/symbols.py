"""单标的「数据档案」：手工选股回测的输入校验与数据可用性回显。

用法（API 层）::

    from .symbols import build_symbol_profile
    profile = build_symbol_profile(
        store, market, raw,
        start_date=..., end_date=..., include_quote=False,
    )

异常语义（与 API 层 400/404 一一对应）：

- 非法代码 / 无法识别交易所 / **非双创**（``board ∉ SUPPORTED_BOARDS``，含 ETF、主板、
  B 股、北交所）→ ``raise ValueError``（中文原因，API 层 400）。
- 是双创、但本地数据源完全无该代码的任何记录（代码表、日线、5 分钟均无）→
  ``raise LookupError``（API 层 404）。
- 有记录但不可回测（无日线 / 区间 0 根 / 不足 21 根）→ **正常返回 dict**：
  ``backtestable=false`` + ``reasons``（原因枚举文案），由前端提示，不抛异常。

``include_quote=False``（默认）时**绝不**发起任何网络请求（T4 用 monkeypatch 断言
``fetch_quote`` 零调用）；只有 ``include_quote=True`` 才联腾讯实时行情，失败仅追加
``realtime_unavailable`` warning，不抛错。

数据来源约定（架构原则 1 单一真相源）：名称/代码表来自 ``store``（quan stock_basic →
universe.db），板块用 ``trading_rules.board_of``（不要用 ``SymbolInfo.board``，它对
ETF/北交所的判定与撮合口径不同），板块指数用 ``BOARD_INDEX``。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Sequence

from .market import normalize_symbol
from .trading_rules import board_of
from .universe import BOARD_INDEX, SUPPORTED_BOARDS

# 可回测所需的最少日线根数：20 日收益 / 大盘门都要 21 根（as_of + 前 20 根）。
MIN_BACKTEST_BARS = 21
# 数据新鲜度阈值（自然日）：标的最后一根日线落后全库最新交易日超过该天数视为 stale。
STALE_LAG_DAYS = 10


def _warning(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _normalize(market: Any, raw: str) -> Any:
    """代码规范化：优先用注入的 market 的同名方法，必要时回落模块级函数。

    ``MarketDataService`` 目前把 ``normalize_symbol`` 暴露在模块级，而非实例方法；
    API 层可能注入任一形态（含测试替身），两种都兼容，产出 ``SymbolInfo``。
    """
    normalizer = getattr(market, "normalize_symbol", None) if market is not None else None
    if callable(normalizer):
        return normalizer(raw)
    return normalize_symbol(raw)


def _as_text(value: Any) -> str | None:
    text = str(value)[:10] if value else ""
    return text or None


def _convert_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _reasons(code: str, has_daily: bool, range_bars: int) -> list[str]:
    """不可回测原因（中文，按优先级）。"""
    if not has_daily:
        return [f"本地数据源没有 {code} 的日线数据，无法回测"]
    if range_bars <= 0:
        return ["所选日期区间内没有该标的的日线数据，请调整起止日期"]
    if range_bars < MIN_BACKTEST_BARS:
        return [
            f"所选日期区间内日线仅 {range_bars} 根，不足 {MIN_BACKTEST_BARS} 根"
            f"（20 日收益 / 大盘门需要至少 {MIN_BACKTEST_BARS} 根历史）"
        ]
    return []


def build_symbol_profile(
    store: Any,
    market: Any,
    raw: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_quote: bool = False,
) -> dict[str, Any]:
    """构造单标的档案（手工选股回测的「输入代码 → 名称/板块/数据可用性」回显）。

    返回字段（与前端 ``SymbolProfile`` 契约逐字对齐）::

        {symbol, code, exchange, board, name, name_source,
         first_date, last_date, bar_count, is_st,
         has_daily, has_minute5, has_adj, adjustment, turnover_last_date,
         index_code, has_index, index_first_date, index_last_date, index_stale_days,
         range: {start_date, end_date, bar_count},
         backtestable, reasons[], warnings[],
         data_freshness: {last_date, latest_trade_date, lag_days, is_stale},
         quote: dict | None}

    见模块 docstring 的异常语义。
    """
    info = _normalize(market, raw)
    standard = info.standard
    board = board_of(standard)
    if board not in SUPPORTED_BOARDS:
        raise ValueError(
            f"手工选股回测仅支持创业板/科创板标的：{standard} 属于{board or '未知板块'}"
        )

    # -- 代码表 / 名称 ---------------------------------------------------
    row = store.get_code(standard)
    daily = store.daily_summary(standard)
    minute5 = store.minute5_summary(standard)
    if row is None and daily is None and minute5 is None:
        # 口径：本地数据源「完全无该代码的任何记录」才视为 404；只有日线/只有代码表都算
        # 「有记录但不可回测」（返回 backtestable=false，由前端提示）。
        raise LookupError(f"本地数据源没有 {standard} 的任何记录（未收录该代码的行情数据）")

    name = (row.name if row is not None else "") or ""
    # 名称来源：quan parquet / universe.db（代码表）→ 实时行情 → 兜底用 6 位代码。
    store_provider = str(getattr(store, "provider", "") or "") or "universe_db"
    name_source = store_provider if name else "code"
    is_st = bool(getattr(row, "is_st", False)) if row is not None else False

    # -- 日线 / 区间 ------------------------------------------------------
    first_date = _as_text(daily.get("first_date") if daily else None)
    last_date = _as_text(daily.get("last_date") if daily else None)
    bar_count = int(daily.get("bar_count") or 0) if daily else 0
    has_daily = bar_count > 0
    start_text = _as_text(start_date)
    end_text = _as_text(end_date)
    if start_text or end_text:
        ranged = store.daily_summary_in_range(standard, start_text, end_text)
    else:
        ranged = daily
    range_first = _as_text(ranged.get("first_date") if ranged else None)
    range_last = _as_text(ranged.get("last_date") if ranged else None)
    range_bars = int(ranged.get("bar_count") or 0) if ranged else 0

    # -- 5 分钟 / 换手 / 复权 --------------------------------------------
    minute5_bars = int(minute5.get("bar_count") or 0) if minute5 else 0
    has_minute5 = minute5_bars > 0
    turnover = store.turnover_summary(standard)
    turnover_last_date = _as_text(turnover.get("last_date") if turnover else None)
    has_adj = bool(store.has_adj_factor(standard))
    adjustment = str(store.adjustment_for(standard) or "")

    # -- 板块指数（大盘门） ----------------------------------------------
    index_code = BOARD_INDEX.get(board)
    index_summary = store.index_summary(index_code) if index_code else None
    index_first_date = _as_text(index_summary.get("first_date") if index_summary else None)
    index_last_date = _as_text(index_summary.get("last_date") if index_summary else None)
    has_index = bool(index_summary and int(index_summary.get("bar_count") or 0) > 0)
    # 指数滞后：以「区间末日（不超过标的最新日线）」为基准算自然日差。
    ref_end = _convert_date(range_last or last_date or end_text)
    index_stale_days = 0
    if has_index and ref_end is not None:
        index_day = _convert_date(index_last_date)
        if index_day is not None and index_day < ref_end:
            index_stale_days = max(0, (ref_end - index_day).days)

    # -- 可回测性 / warnings ---------------------------------------------
    reasons = _reasons(standard, has_daily, range_bars)
    backtestable = not reasons
    warnings: list[dict[str, str]] = []
    if not has_minute5:
        warnings.append(_warning(
            "minute5_missing",
            "无 5 分钟数据，做 T 与盘中风控降级为日线口径（回测仍可运行）",
        ))
    if turnover_last_date is None:
        warnings.append(_warning(
            "t_unavailable_no_turnover",
            "无日线换手率数据，做 T 准入的换手条件无法满足（T 交易不会触发）",
        ))
    if not has_index:
        warnings.append(_warning(
            "index_stale",
            f"板块指数 {index_code or '（无映射）'} 无日线数据，大盘门降级为开门",
        ))
    elif index_stale_days > 0:
        warnings.append(_warning(
            "index_stale",
            f"板块指数 {index_code} 日线仅到 {index_last_date}，落后标的 {index_stale_days} 天"
            "（大盘门沿用截至该日的指数数据）",
        ))
    if has_daily and (daily or {}).get("last_date") and start_text and range_bars == 0:
        warnings.append(_warning(
            "range_empty",
            f"所选日期区间（{start_text} ~ {end_text or '最新'}）内没有该标的的日线数据",
        ))

    # -- 数据新鲜度 -------------------------------------------------------
    latest_trade_date = _as_text(store.latest_trade_date())
    lag_days: int | None = None
    latest_day = _convert_date(latest_trade_date)
    last_day = _convert_date(last_date)
    if latest_day is not None and last_day is not None:
        lag_days = max(0, (latest_day - last_day).days)
    data_freshness = {
        "last_date": last_date,
        "latest_trade_date": latest_trade_date,
        "lag_days": lag_days,
        "is_stale": bool(lag_days is not None and lag_days > STALE_LAG_DAYS),
    }

    # -- 实时行情（可选，默认零网络请求） --------------------------------
    quote: dict[str, Any] | None = None
    if include_quote:
        try:
            fetched = market.fetch_quote(raw)
            if isinstance(fetched, tuple):
                fetched = fetched[0]
            if isinstance(fetched, dict) and fetched:
                quote = fetched
                quote_name = str(quote.get("name") or "").strip()
                if quote_name and not name:
                    name, name_source = quote_name, "tencent_quote"
        except Exception as exc:  # noqa: BLE001 - 实时行情失败只降级提示，不阻断档案
            warnings.append(_warning(
                "realtime_unavailable",
                f"实时行情获取失败（{exc}），已跳过实时报价",
            ))

    return {
        "symbol": standard,
        "code": info.code,
        "exchange": info.exchange,
        "board": board,
        "name": name or info.code,
        "name_source": name_source,
        "first_date": first_date,
        "last_date": last_date,
        "bar_count": bar_count,
        "is_st": is_st,
        "has_daily": has_daily,
        "has_minute5": has_minute5,
        "has_adj": has_adj,
        "adjustment": adjustment,
        "turnover_last_date": turnover_last_date,
        "index_code": index_code,
        "has_index": has_index,
        "index_first_date": index_first_date,
        "index_last_date": index_last_date,
        "index_stale_days": index_stale_days,
        "range": {
            "start_date": range_first,
            "end_date": range_last,
            "bar_count": range_bars,
        },
        "backtestable": backtestable,
        "reasons": reasons,
        "warnings": warnings,
        "data_freshness": data_freshness,
        "quote": quote,
    }


def resolve_random_universe(store: Any, boards: Sequence[str]) -> list[str]:
    """随机选股模式：解析「板块池 → 可参与随机的标准代码列表」（纯函数，不联网）。

    随机选股（task-9）的候选来源是板块（创业板 / 科创板，支持多选），而不是用户手填的
    固定代码。这里把「板块多选」翻译成引擎可直接当随机池用的标准代码列表：

    - 取这些板块的代码表（``store.list_codes(boards)``，单一真相源 = universe 代码表）；
    - 只保留**在日线库中至少有一根 K**的代码（``store.count_codes_with_daily``），
      剔除从未上市 / 已退市且无任何日线的壳代码，避免随机抽到一只根本无法成交的票；
    - 去重保序后按代码排序（确定性输出：同参数重跑 / 断点续传两侧拿到同一份池）。

    性能口径（conventions.md 教训）：候选可能上千只，**绝不**逐只 ``count_codes_with_daily(
    [code])``（= 几千次单查）。这里按 500 一批批量计数，把「几千次查询」压到个位数批次。

    非法板块名（不在 ``SUPPORTED_BOARDS``）或板块池为空 → ``raise ValueError``（中文），
    由 API 层映射 400。返回空列表（板块合法但全都无日线）不在此处报错 —— 交由引擎按
    「随机池为空」口径统一 ``raise ValueError``（与「手工标的无日线」同一条失败路径）。
    """
    requested = [str(board or "").strip() for board in (boards or [])]
    requested = [board for board in dict.fromkeys(requested) if board]
    invalid = [board for board in requested if board not in SUPPORTED_BOARDS]
    if invalid:
        raise ValueError(
            "随机选股仅支持创业板/科创板板块："
            f"{ '、'.join(invalid) } 不在支持范围（可选：{'、'.join(SUPPORTED_BOARDS)}）"
        )
    if not requested:
        raise ValueError("随机选股至少要选择一个板块（创业板 / 科创板）")
    rows = store.list_codes(requested)
    codes = sorted({str(row.code) for row in rows if getattr(row, "code", "")})
    # 批量过滤「在日线库中至少有一根 K」：每批 500 只调一次 count_codes_with_daily，
    # 命中数 == 批内去重数 → 整批都有日线，直接全收（常见情形，省掉逐批细分）。
    with_daily: list[str] = []
    for begin in range(0, len(codes), 500):
        chunk = codes[begin : begin + 500]
        if not chunk:
            continue
        if store.count_codes_with_daily(chunk) >= len(dict.fromkeys(chunk)):
            with_daily.extend(chunk)
            continue
        # 该批里有缺日线的壳代码：退化为逐只判定（仅这一批，通常极少发生）。
        with_daily.extend(
            code for code in chunk if store.count_codes_with_daily([code]) > 0
        )
    return sorted(dict.fromkeys(with_daily))
