"""池内轮动 v2：清仓后重新运行五层选股，取当时第一名。

语义（用户确认）：不是按预生成候选池的固定顺序换票，而是**每次清仓完成后重新
按 L0→L4 规则选出当时的第一名**：

1. ``apply_bar`` 检测到清仓归零时置 ``rotation_pending_advance=True``；
2. live-tick 在「auto_strategy + rotation_enabled + pending + 空仓 +
   本次 tick 标的是当前轮动标的」时处理，每个交易日最多重筛一次
   （``rotation_last_attempt_date`` 去重）；
3. 重筛结果 first 为空 → 空仓等待（L0 关门 / 无候选两种 note），pending 保留、
   次日再试；first 与当前标的相同 → 不换票，清 pending；first 不同 → 换票并
   重置策略状态；
4. 本模块只做状态机与结果解释，不碰网络：重筛由调用方以 ``runner`` 闭包注入
   （main.py 里负责调用 ScreenerService 并把结果落库）。
"""

from __future__ import annotations

from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from .broker import BrokerAccount


MODE_RESCREEN = "rescreen"
NOTE_L0_CLOSED = "L0 大盘门关闭，空仓等待"
NOTE_NO_CANDIDATE = "本轮无符合条件的标的，空仓等待"
NOTE_SAME_SYMBOL = "重新建仓→{symbol}（清仓后重新选股仍为该标的）"
# 实时口径下的「同一只」：必须写明实时理由，区分「合理重复」与「数据滞后假重复」。
NOTE_SAME_SYMBOL_RT = "重选仍为该标的：实时 chg20d={chg}，仍在超跌带且排名第 {rank}"
NOTE_SWITCH = "换票→{symbol}（重新选股）"
NOTE_FAILED = "重新选股失败，空仓等待：{error}"
NOTE_STALE_DATA = "行情数据未更新至最新交易日（最新={latest}，当前={as_of}），等待数据刷新后重试"
NOTE_EMPTY_POOL = "轮动池为空，空仓等待"
# 实时快照过期（非今天 / 距 now > 10 分钟）：不重筛、保留 pending，等下一次刷新。
NOTE_STALE_QUOTE = "实时快照过期（{time}），等待下一次刷新"
# 止损/时间止损当日不重入：同一标的当日止损平仓后不在同一交易日重选回来。
NOTE_BLOCKED_STOP_REENTRY = "止损当日不重入，次一交易日重新选股"

# 拦截「当日重入」的离场类型（设计 §2.6）：止损 / 超期未 arm 即清 / 强制平仓。
STOP_REENTRY_KINDS = ("stop", "time_stop")


def classify_exit_kind(close_reason: str | None) -> str:
    """按清仓原因文本归类离场类型（纯函数，供「止损当日不重入」判定）。

    - ``stop``：以「止损」开头（如 ``止损8%``）；
    - ``time_stop``：含「未arm即清」或「强平」（超期未 arm 即清 / 最大持仓强平 / 尾盘强平）；
    - ``take_profit``：含「止盈」（如 ``整体止盈_永久仓``）；
    - ``other``：其余（兜底 reset / 手动卖 / 外部清仓，reason 为空）。
    """
    reason = str(close_reason or "")
    if reason.startswith("止损"):
        return "stop"
    if "未arm即清" in reason or "强平" in reason:
        return "time_stop"
    if "止盈" in reason:
        return "take_profit"
    return "other"


def blocked_by_stop_reentry(
    account: "BrokerAccount", *, today: str, current_symbol: str | None = None,
    enabled: bool = True,
) -> bool:
    """同一标的当日止损/时间止损平仓后，当日是否禁止重筛回来（次一交易日允许）。

    判定：``last_exit_kind ∈ STOP_REENTRY_KINDS`` 且 ``last_exit_symbol`` 等于当前
    轮动标的 且 ``last_exit_date`` 等于 ``today``。兜底 reset（kind=other）不拦，
    避免误伤手动平仓 / 外部清仓。
    """
    if not enabled:
        return False
    kind = str(getattr(account, "last_exit_kind", "") or "")
    if kind not in STOP_REENTRY_KINDS:
        return False
    exit_symbol = str(getattr(account, "last_exit_symbol", "") or "")
    if not exit_symbol:
        return False
    target = current_symbol if current_symbol is not None else _current_symbol(account)
    if not target or str(target) != exit_symbol:
        return False
    return str(getattr(account, "last_exit_date", "") or "") == str(today or "")


def _candidate_summary(item: dict) -> dict:
    symbol = str(item.get("code") or item.get("symbol") or "").strip()
    return {
        "symbol": symbol,
        "name": item.get("name") or "",
        "chg20d": item.get("chg20d"),
        "board": item.get("board") or "",
        "deep_checked": bool(item.get("deep_checked", False)),
    }


def _pool_item(item: dict, position: int) -> dict:
    if not isinstance(item, dict):
        raise ValueError(f"轮动池第 {position} 项不是对象")
    symbol = str(item.get("symbol") or item.get("code") or "").strip()
    if not symbol:
        raise ValueError(f"轮动池第 {position} 项缺少 symbol")
    normalized = _candidate_summary(item)
    normalized["symbol"] = symbol
    return normalized


def candidate_pool(run: dict | None) -> list[dict]:
    """选股结果里的候选摘要列表（L4 顺序，eligible 优先）。"""
    run = run or {}
    source = run.get("eligible") or run.get("pool") or []
    entries: list[dict] = []
    for item in source:
        if not isinstance(item, dict):
            continue
        summary = _candidate_summary(item)
        if summary["symbol"]:
            entries.append(summary)
    return entries


def screen_snapshot(run: dict | None) -> dict:
    """最近一次重筛的轻量快照（保存进账户，供前端展示）。"""
    run = run or {}
    first = run.get("first") if isinstance(run.get("first"), dict) else None
    first_summary = None
    if first is not None:
        code = str(first.get("code") or first.get("symbol") or "").strip()
        if code:
            first_summary = {
                "code": code,
                "name": first.get("name") or "",
                "chg20d": first.get("chg20d"),
            }
    gate = run.get("gate") if isinstance(run.get("gate"), dict) else {}
    gate_open = gate.get("open")
    warnings = [str(item) for item in (run.get("warnings") or [])][:3]
    info = run.get("data_info") if isinstance(run.get("data_info"), dict) else {}
    funnel = run.get("funnel") if isinstance(run.get("funnel"), dict) else {}
    return {
        "run_id": run.get("id"),
        "as_of": run.get("as_of"),
        "first": first_summary,
        "eligible_count": len(run.get("eligible") or []),
        "gate_open": bool(gate_open) if gate_open is not None else None,
        "warnings": warnings,
        # 实时重筛口径标注（设计 §2.7）：供轮动卡片显示「实时」徽标 / 快照时间 / L3 模式。
        "realtime": bool(info.get("realtime")),
        "snapshot_time": info.get("snapshot_time"),
        "l3_mode": info.get("l3_mode"),
        "l1_realtime_dropped": int(funnel.get("l1_realtime_dropped") or 0),
    }


def rotation_summary(account: "BrokerAccount") -> dict:
    """账户对外暴露的 rotation 结构（契约 §5.2 + v2 字段）。"""
    pool = [dict(item) for item in account.rotation_pool]
    index = int(account.rotation_index)
    current_symbol = pool[index].get("symbol") if 0 <= index < len(pool) else None
    return {
        "mode": MODE_RESCREEN,
        "enabled": bool(account.rotation_enabled),
        "pool": pool,
        "index": index,
        "current_symbol": current_symbol,
        "waiting": bool(account.rotation_waiting),
        "note": account.rotation_note or "",
        "run_id": account.rotation_run_id,
        "last_attempt_date": account.rotation_last_attempt_date,
        "last_run_id": account.rotation_last_run_id,
        "last_screen": dict(account.rotation_last_screen),
        "pending_advance": bool(account.rotation_pending_advance),
        "pending_date": str(getattr(account, "rotation_pending_date", "") or ""),
    }


def _current_symbol(account: "BrokerAccount") -> str | None:
    index = int(account.rotation_index)
    if 0 <= index < len(account.rotation_pool):
        return account.rotation_pool[index].get("symbol")
    return None


def _is_flat(account: "BrokerAccount") -> bool:
    """个股是否空仓（ETF beta 腿不算个股持仓，不算「非空仓」）。"""
    return not any(position.stock_qty > 0 for position in account.positions.values())


def should_rescreen(
    account: "BrokerAccount", *, today: str, current_symbol: str,
    is_close: bool = True,
) -> bool:
    """轮动 v2 触发条件：已开轮动、本轮刚清仓、空仓、当天未筛过、tick 的是当前标的。

    §6.1 口径统一：清仓→次日收盘重筛（与回测 backtest.py:3205 一致）。
    ``rotation_pending_date`` 记录清仓日：当日不重筛，次日 15:00 收盘后才放行；
    旧账户该字段为空时保持原行为，兼容历史状态。
    """
    if not account.rotation_enabled or not account.rotation_pending_advance:
        return False
    if not _is_flat(account):
        return False
    if str(account.rotation_last_attempt_date or "") == str(today or ""):
        return False
    pending_date = str(getattr(account, "rotation_pending_date", "") or "")
    if pending_date:
        if str(today or "") <= pending_date or not is_close:
            return False
    target = _current_symbol(account)
    return bool(target) and str(current_symbol or "") == str(target)


def _reset_strategy(account: "BrokerAccount") -> None:
    """换票后新标的从零开始：策略状态、加仓序列、日线信号日期全部重置。"""
    account.strategy_state = {}
    account.sequence_index = 0
    account.last_daily_signal_date = None
    account.armed_state = "OFF"


def _same_symbol_note(run: dict, symbol: str) -> str:
    """重选仍为同一只时的 note：实时口径带实时 chg20d / 排名，否则沿用旧文案。"""
    info = run.get("data_info") if isinstance(run.get("data_info"), dict) else {}
    first = run.get("first") if isinstance(run.get("first"), dict) else {}
    chg = first.get("chg20d")
    if info.get("realtime") and isinstance(chg, (int, float)) and not isinstance(chg, bool):
        eligible = run.get("eligible") or []
        rank = next(
            (
                position + 1 for position, item in enumerate(eligible)
                if isinstance(item, dict)
                and str(item.get("code") or item.get("symbol") or "").strip() == symbol
            ),
            1,
        )
        return NOTE_SAME_SYMBOL_RT.format(chg=f"{float(chg) * 100:.1f}%", rank=rank)
    return NOTE_SAME_SYMBOL.format(symbol=symbol)


def apply_rescreen(account: "BrokerAccount", run: dict, *, today: str | None = None) -> dict:
    """把一次选股结果应用到账户：更新快照/池，再决定「重新建仓、换票或空仓等待」。"""
    run = run or {}
    if today:
        account.rotation_last_attempt_date = today
    account.rotation_last_run_id = run.get("id")
    account.rotation_last_screen = screen_snapshot(run)
    # 先记录旧池的当前标的，再替换成最新候选池（否则序号会指向新池的同位置标的）。
    previous_symbol = _current_symbol(account)
    pool = candidate_pool(run)
    if pool:
        account.rotation_pool = pool
    first = run.get("first") if isinstance(run.get("first"), dict) else None
    first_code = str(first.get("code") or first.get("symbol") or "").strip() if first else ""
    gate = run.get("gate") if isinstance(run.get("gate"), dict) else {}
    gate_open = gate.get("open")
    if not first_code:
        account.rotation_waiting = True
        account.rotation_note = NOTE_L0_CLOSED if gate_open is False else NOTE_NO_CANDIDATE
        return {
            "rescreened": True, "advanced": False, "waiting": True,
            "symbol": None, "previous_symbol": previous_symbol,
            "run_id": run.get("id"), "gate_open": gate_open,
            "pool_size": len(account.rotation_pool), "note": account.rotation_note,
        }

    new_index = next(
        (position for position, item in enumerate(account.rotation_pool)
         if item.get("symbol") == first_code),
        -1,
    )
    if new_index < 0:
        account.rotation_pool.append(_candidate_summary({**first, "symbol": first_code}))
        new_index = len(account.rotation_pool) - 1

    if previous_symbol is not None and first_code == previous_symbol:
        # 重新选股仍是当前标的：不换票，只清掉「待换票」状态让策略重新建仓。
        # 实时口径下 note 写明实时 chg20d / 排名（区分合理重复与数据滞后假重复）。
        account.rotation_index = new_index
        account.rotation_pending_advance = False
        account.rotation_pending_date = ""
        account.rotation_waiting = False
        account.rotation_note = _same_symbol_note(run, first_code)
        return {
            "rescreened": True, "advanced": False, "same_symbol": True,
            "symbol": first_code, "previous_symbol": previous_symbol,
            "run_id": run.get("id"), "index": new_index, "gate_open": gate_open,
            "pool_size": len(account.rotation_pool), "note": account.rotation_note,
        }

    account.rotation_index = new_index
    account.rotation_pending_advance = False
    account.rotation_pending_date = ""
    account.rotation_waiting = False
    _reset_strategy(account)
    account.rotation_note = NOTE_SWITCH.format(symbol=first_code)
    return {
        "rescreened": True, "advanced": True, "same_symbol": False,
        "symbol": first_code, "previous_symbol": previous_symbol,
        "dataset_symbol_hint": first_code, "board": (first.get("board") or ""),
        "run_id": run.get("id"), "index": new_index, "gate_open": gate_open,
        "pool_size": len(account.rotation_pool), "note": account.rotation_note,
    }


def rescreen_and_advance(
    account: "BrokerAccount", runner: Callable[[], dict], *,
    today: str, current_symbol: str, is_close: bool = True,
    accept: Callable[[dict], str | None] | None = None,
) -> dict | None:
    """满足触发条件时重筛一次并处理结果；返回事件字典，未触发返回 None。

    ``runner`` 是调用方注入的闭包：调用选股服务并返回 run payload（调用方负责
    落库）。本函数保证每个交易日最多调用一次 runner，失败也计入当天已尝试。

    ``accept``（可选）：runner 返回后的闸门，返回非空 note 表示「本次结果不采用」
    （如实时快照过期）——保留 ``rotation_pending_advance``、note 置为该文案，
    并**回滚** ``rotation_last_attempt_date``（不计入当天已尝试，快照刷新后当日可重试）。
    """
    if not should_rescreen(account, today=today, current_symbol=current_symbol, is_close=is_close):
        return None
    previous_attempt = account.rotation_last_attempt_date
    account.rotation_last_attempt_date = today
    try:
        run = runner() or {}
    except Exception as exc:  # noqa: BLE001 - 行情/数据源异常时保持账户可用，次日再试
        account.rotation_waiting = True
        account.rotation_note = NOTE_FAILED.format(error=str(exc) or exc.__class__.__name__)
        return {
            "rescreened": False, "advanced": False, "waiting": True,
            "error": str(exc), "run_id": None, "note": account.rotation_note,
        }
    if accept is not None:
        note = accept(run)
        if note:
            account.rotation_last_attempt_date = previous_attempt
            account.rotation_waiting = True
            account.rotation_note = note
            return {
                "rescreened": False, "advanced": False, "waiting": True,
                "stale_quote": True, "run_id": run.get("id"),
                "symbol": _current_symbol(account), "note": note,
            }
    return apply_rescreen(account, run, today=today)


def set_pool(
    account: "BrokerAccount", pool: list[dict], *,
    run_id: str | None = None, enabled: bool = True,
) -> None:
    """直接指定候选池（手工建池，不携带选股配置/快照）。"""
    items = [_pool_item(item, position) for position, item in enumerate(pool or [])]
    account.rotation_pool = items
    account.rotation_enabled = bool(enabled)
    if run_id is not None:
        account.rotation_run_id = run_id
    account.rotation_index = -1
    account.rotation_waiting = False
    account.rotation_pending_advance = False
    account.rotation_note = NOTE_EMPTY_POOL if not items else ""
    held = {symbol for symbol, position in account.positions.items() if position.stock_qty > 0}
    if held:
        for position, item in enumerate(items):
            if item["symbol"] in held:
                account.rotation_index = position
                account.rotation_note = f"换票→{item['symbol']}"
                break


def set_from_run(
    account: "BrokerAccount", run: dict, *, enabled: bool = True,
    note: str | None = None, current_symbol: str | None = None,
) -> None:
    """启用轮动：记录该次选股的配置与快照，池=最新候选，序号指向 first 或指定标的。"""
    run = run or {}
    config = run.get("config")
    account.rotation_config = dict(config) if isinstance(config, dict) else {}
    account.rotation_enabled = bool(enabled)
    account.rotation_run_id = run.get("id")
    account.rotation_last_run_id = run.get("id")
    account.rotation_last_attempt_date = None
    account.rotation_last_screen = screen_snapshot(run)
    pool = candidate_pool(run)
    account.rotation_pool = pool
    account.rotation_pending_advance = False
    account.rotation_waiting = False

    first = run.get("first") if isinstance(run.get("first"), dict) else None
    first_code = str(first.get("code") or first.get("symbol") or "").strip() if first else ""
    target = str(current_symbol or first_code or "").strip()
    index = next(
        (position for position, item in enumerate(pool) if item.get("symbol") == target),
        -1,
    )
    if index < 0 and target:
        account.rotation_pool.append(_candidate_summary({**(first or {}), "symbol": target}))
        index = len(account.rotation_pool) - 1
    account.rotation_index = index
    if not enabled:
        account.rotation_note = note if note is not None else ""
    elif target:
        account.rotation_note = note if note is not None else f"换票→{target}"
    else:
        gate = run.get("gate") if isinstance(run.get("gate"), dict) else {}
        account.rotation_waiting = True
        account.rotation_note = (
            NOTE_L0_CLOSED if gate.get("open") is False else NOTE_NO_CANDIDATE
        )
