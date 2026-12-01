"""数据新鲜度门槛（A）单测：重筛前 store 最新交易日须落在 bar_date 的 1 个交易日内。

覆盖：新鲜（同日/上一交易日）、陈旧（落后 ≥2 个交易日）、无数据、数据源异常、
fuyao 日历禁用回落本地日历、无日历回落自然日启发式、日历无法判断回落。
"""

from app.main import _rotation_data_fresh
from app.rotation import NOTE_STALE_DATA


class MockStore:
    def __init__(self, latest=None, trade_days=None, raise_on_latest=False):
        self._latest = latest
        self._trade_days = trade_days
        self._raise = raise_on_latest

    def latest_trade_date(self):
        if self._raise:
            raise RuntimeError("data source boom")
        return self._latest

    def trade_days(self, start, end):
        if self._trade_days is None:
            return None
        return self._trade_days(start, end)


class MockCalendar:
    def __init__(self, enabled=True, next_day=None):
        self.enabled = enabled
        self._next_day = next_day

    def next_trading_day(self, day):
        return self._next_day(day) if callable(self._next_day) else self._next_day


# -- 新鲜 ----------------------------------------------------------------

def test_fresh_when_latest_equals_bar_date():
    store = MockStore(latest="2026-11-30")
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is True


def test_fresh_when_latest_is_previous_trading_day():
    # 11-27(五) 收盘数据，11-30(一) 重筛：fuyao 日历 next_trading_day(11-27)=11-30。
    store = MockStore(latest="2026-11-27")
    cal = MockCalendar(enabled=True, next_day=lambda day: "2026-11-30")
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=cal) is True


# -- 陈旧 / 异常 ----------------------------------------------------------

def test_stale_when_latest_two_trading_days_behind():
    # 11-20(五) 数据，11-30(一) 重筛：next_trading_day(11-20)=11-23 < 11-30 → 陈旧。
    store = MockStore(latest="2026-11-20")
    cal = MockCalendar(enabled=True, next_day=lambda day: "2026-11-23")
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=cal) is False


def test_stale_when_no_data():
    store = MockStore(latest=None)
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is False


def test_stale_when_store_raises():
    store = MockStore(latest="2026-11-30", raise_on_latest=True)
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is False


# -- fuyao 禁用回落本地日历 ------------------------------------------------

def test_fallback_to_store_calendar_fresh_when_fuyao_disabled():
    store = MockStore(
        latest="2026-11-27",
        trade_days=lambda start, end: ["2026-11-27", "2026-11-30"],
    )
    cal = MockCalendar(enabled=False)
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=cal) is True


def test_fallback_to_store_calendar_stale_when_fuyao_disabled():
    store = MockStore(
        latest="2026-11-20",
        trade_days=lambda start, end: [
            "2026-11-20", "2026-11-23", "2026-11-24",
            "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30",
        ],
    )
    cal = MockCalendar(enabled=False)
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=cal) is False


# -- 无日历回落自然日启发式 ------------------------------------------------

def test_heuristic_fresh_within_four_calendar_days():
    # 无日历：11-27(五) 数据，11-30(一) 重筛 → 3 自然日 → 新鲜。
    store = MockStore(latest="2026-11-27")
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is True


def test_heuristic_stale_beyond_four_calendar_days():
    store = MockStore(latest="2026-11-20")
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is False


# -- 日历无法判断回落 ------------------------------------------------------

def test_calendar_returns_none_falls_back_to_store():
    store = MockStore(
        latest="2026-11-27",
        trade_days=lambda start, end: ["2026-11-27", "2026-11-30"],
    )
    cal = MockCalendar(enabled=True, next_day=lambda day: None)
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=cal) is True


# -- 提示文案 -------------------------------------------------------------

def test_stale_note_format():
    note = NOTE_STALE_DATA.format(latest="2026-11-20", as_of="2026-11-30")
    assert "2026-11-20" in note and "2026-11-30" in note
    assert "未更新" in note
