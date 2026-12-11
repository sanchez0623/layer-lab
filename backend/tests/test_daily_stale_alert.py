# -*- coding: utf-8 -*-
"""日线数据集陈旧告警（`_daily_stale_note`）单测。

背景（线上事故）：本地 parquet 源里 sh.688220 日线只到 12-03，live-tick 每天刷新虽跑，
但刷出来的数据集 ``end`` 永远停在 12-03。加仓判定 ``_add_signal`` 用的 ``daily_history``
因此冻结，尾盘加仓窗口每天静默落空，账户 7 个交易日无法加仓。本告警把这类
「刷新在跑但源数据不推进」显式打成 ``[daily-stale]`` 日志。

覆盖：陈旧（落后 >2 交易日）打、新鲜 / 相邻交易日 / 节假日不打、无日历回落自然日、
日历异常回落、告警路径抛异常被吞（旁路降级，返回 None）。
"""

import app.main as main_module
from app.main import _daily_stale_note


class MockStore:
    """最小 QuanStore 替身：只暴露 trade_days(start, end)。"""

    def __init__(self, trade_days=None, raise_on_trade_days=False):
        self._trade_days = trade_days
        self._raise = raise_on_trade_days

    def trade_days(self, start, end):
        if self._raise:
            raise RuntimeError("calendar boom")
        if self._trade_days is None:
            return None
        return self._trade_days(start, end)


def _weekdays(start: str, end: str) -> list[str]:
    """[start, end] 内的工作日（忽略节假日，够测「落后多个交易日」用）。"""
    from datetime import date, timedelta

    cursor = date.fromisoformat(start)
    stop = date.fromisoformat(end)
    days = []
    while cursor <= stop:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


# -- 陈旧：落后 >2 个交易日 → 打 ------------------------------------------

def test_stale_many_trading_days_behind_prints():
    # end=12-03，bar=12-11：区间内工作日远超 2 个交易日 → 告警。
    store = MockStore(trade_days=lambda s, e: _weekdays(s, e))
    note = _daily_stale_note("2026-12-03", "2026-12-11", "sh.688220", store=store)
    assert note is not None
    assert "sh.688220" in note
    assert "2026-12-03" in note
    assert "2026-12-11" in note
    assert "交易日" in note


def test_stale_three_trading_days_behind_prints():
    # (end, bar] 内正好 3 个交易日 > 2 → 告警（阈值边界之外）。
    store = MockStore(trade_days=lambda s, e: ["2026-12-04", "2026-12-07", "2026-12-08"])
    note = _daily_stale_note("2026-12-03", "2026-12-08", "sh.688220", store=store)
    assert note is not None
    assert "落后3个交易日" in note


# -- 新鲜：≤2 个交易日滞后 / 同日 / 未开盘 → 不打 -------------------------

def test_fresh_same_day_no_print():
    store = MockStore(trade_days=lambda s, e: ["2026-12-11"])
    assert _daily_stale_note("2026-12-11", "2026-12-11", "sh.688220", store=store) is None


def test_fresh_end_after_bar_no_print():
    # end 比 bar 还新（异常但无害）→ 不打。
    store = MockStore(trade_days=lambda s, e: [])
    assert _daily_stale_note("2026-12-11", "2026-12-10", "sh.688220", store=store) is None


def test_fresh_one_trading_day_behind_no_print():
    # (end, bar] 内 1 个交易日 ≤ 2 → 正常未开盘滞后，不打。
    store = MockStore(trade_days=lambda s, e: ["2026-12-10", "2026-12-11"])
    assert _daily_stale_note("2026-12-10", "2026-12-11", "sh.688220", store=store) is None


def test_fresh_two_trading_days_behind_no_print():
    # (end, bar] 内正好 2 个交易日 = 阈值 → 不打（"落后超过 2 个交易日"才告警）。
    # end=12-09, bar=12-11：区间内 >end 的交易日 = {12-10, 12-11} = 2 → 不打。
    store = MockStore(trade_days=lambda s, e: ["2026-12-09", "2026-12-10", "2026-12-11"])
    assert _daily_stale_note("2026-12-09", "2026-12-11", "sh.688220", store=store) is None


def test_stale_three_trading_days_behind_boundary_prints():
    # 阈值边界之外：end=12-08, bar=12-11 → (end, bar] 内 {12-09,12-10,12-11} = 3 > 2 → 打。
    store = MockStore(trade_days=lambda s, e: ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"])
    note = _daily_stale_note("2026-12-08", "2026-12-11", "sh.688220", store=store)
    assert note is not None
    assert "落后3个交易日" in note


def test_holiday_gap_no_print():
    # end=12-03(四)，bar=12-07(一)，中间 12-04(五) 一个交易日；若日历只标 12-04、12-07
    # 开市 → 落后 2 个交易日 ≤ 2，节假日/周末不刷屏。
    store = MockStore(trade_days=lambda s, e: ["2026-12-04", "2026-12-07"])
    assert _daily_stale_note("2026-12-03", "2026-12-07", "sh.688220", store=store) is None


def test_empty_dataset_end_no_print():
    store = MockStore(trade_days=lambda s, e: _weekdays(s, e))
    assert _daily_stale_note(None, "2026-12-11", "sh.688220", store=store) is None
    assert _daily_stale_note("", "2026-12-11", "sh.688220", store=store) is None


# -- 无日历 → 回落自然日粗判 ----------------------------------------------

def test_no_calendar_fresh_within_five_natural_days_no_print():
    # 无日历（trade_days 返回 None）：落后 4 自然日 ≤ 5 → 不打。
    store = MockStore(trade_days=None)
    assert _daily_stale_note("2026-12-07", "2026-12-11", "sh.688220", store=store) is None


def test_no_calendar_stale_beyond_five_natural_days_prints():
    # 无日历：落后 8 自然日 > 5 → 告警（自然日粗判）。
    store = MockStore(trade_days=None)
    note = _daily_stale_note("2026-12-03", "2026-12-11", "sh.688220", store=store)
    assert note is not None
    assert "自然日" in note


def test_no_store_falls_back_to_natural_days():
    # store=None（quan_store 未就绪）：回落自然日，陈旧仍能告警。
    note = _daily_stale_note("2026-12-01", "2026-12-11", "sh.688220", store=None)
    assert note is not None
    assert "自然日" in note


# -- 旁路降级：日历异常被吞，绝不抛 ---------------------------------------

def test_store_raises_falls_back_to_natural_days():
    # 日历抛异常 → 回落自然日（仍能告警），不向上抛。
    store = MockStore(raise_on_trade_days=True)
    note = _daily_stale_note("2026-12-01", "2026-12-11", "sh.688220", store=store)
    assert note is not None
    assert "自然日" in note


def test_store_raises_fresh_within_five_natural_days_no_print():
    store = MockStore(raise_on_trade_days=True)
    assert _daily_stale_note("2026-12-07", "2026-12-11", "sh.688220", store=store) is None


def test_alert_path_never_raises():
    """告警是旁路：任何输入异常都吞成 None，绝不打断 perform_live_tick。"""

    class BoomStore:
        def trade_days(self, start, end):
            raise RuntimeError("boom")

    # 各种畸形输入都不抛（陈旧则给文案，无法判定则 None，但绝无异常冒出）。
    result = _daily_stale_note("not-a-date", "2026-12-11", "sh.688220", store=BoomStore())
    assert result is None or isinstance(result, str)


def test_bad_date_parsing_returns_none():
    # end 无法解析成日期 → 自然日分支也失败 → 吞成 None（旁路降级）。
    store = MockStore(trade_days=None)
    assert _daily_stale_note("garbage", "2026-12-11", "sh.688220", store=store) is None


# -- 接线：perform_live_tick 的告警前缀可 grep ----------------------------

def test_log_prefix_greppable():
    """告警走 print(f"[daily-stale] ...")，能在 docker logs 里被 grep 到。"""
    import io
    from contextlib import redirect_stdout

    store = MockStore(trade_days=lambda s, e: _weekdays(s, e))
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        # 模拟 perform_live_tick 里的调用形态：print 前缀 + 账户 id 前 8 位。
        note = _daily_stale_note("2026-12-03", "2026-12-11", "sh.688220", store=store)
        if note:
            print(f"[daily-stale] abcd1234: {note}")
    out = buffer.getvalue()
    assert "[daily-stale]" in out
    assert "abcd1234" in out
    assert "sh.688220" in out


def test_function_is_importable_from_main():
    # 守住接线：perform_live_tick 调用的是 main 模块里的这个纯函数。
    assert main_module._daily_stale_note is _daily_stale_note
