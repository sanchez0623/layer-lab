"""首仓执行口径透明化单测：entry_path / entry_no_intraday / ENTRY_GATE_BLOCKED。

覆盖（对应 2026-12-12 回测 92f36c68 排障结论）：
- 无 5 分钟数据 → 换票日首笔走日线路径（次一交易日开盘成交）：
  round.entry_path == "daily"、entry_no_intraday is True、data_info.entry_paths 计数、
  warnings 点名降级轮次、enrich_trail 把字段透传到轨迹行；
- 待建仓期间日线收盘门关闭 → 逐日 ENTRY_GATE_BLOCKED 事件（此前静默）→ 第 4 天 ENTRY_ABANDON；
- 有 5 分钟数据 → 尾盘首笔盘中成交：entry_path == "intraday"、无降级标记。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.backtest import FunnelRotationBacktest
from app.domain import Bar, StrategyConfig
from app.rotation_trail import enrich_trail
from app.screener import ScreenerConfig
from app.trading_rules import board_of
from app.universe import BOARD_GEM, BOARD_INDEX, BOARD_STAR, UniverseRow, UniverseStore

START = datetime(2025, 1, 1)
N_BARS = 300
AMOUNT = 6e8
DATES = [(START + timedelta(days=index)).date().isoformat() for index in range(N_BARS)]


class _DummyMarket:
    """不联网：include_realtime=False 且财务深筛强制关闭时不该触碰 market。"""


def _bars(
    code: str, closes: list[float], *, start: datetime = START,
) -> list[Bar]:
    result: list[Bar] = []
    previous: float | None = None
    for index, close in enumerate(closes):
        result.append(Bar(
            timestamp=start + timedelta(days=index), symbol=code,
            open=close, high=max(close, previous or close) * 1.01,
            low=min(close, previous or close) * 0.99, close=close,
            volume=1e6, amount=AMOUNT, timeframe="daily",
            turnover_rate=0.05,
            prev_close=previous if previous is not None else close,
        ))
        previous = close
    return result


def _gate_closes(*, count: int, bump_from: int | None = None) -> list[float]:
    """板块指数日线：默认单调缓跌（任意时点 ret20 < 0 → 门开）。

    bump_from 起（含）改为缓涨抬升，使 ret20 ≥ 0 → 日线收盘门关闭。
    抬升幅度只需盖过 20 日前的基准（缓跌段每日 -3）。
    """
    closes = [max(1.0, 9000.0 - 3.0 * index) for index in range(count)]
    if bump_from is not None:
        for index in range(bump_from, count):
            closes[index] = 9000.0 + 5.0 * (index - bump_from)
    return closes


def _build_store(path, *, index_closes: list[float]) -> UniverseStore:
    store = UniverseStore(path)
    for board in (BOARD_GEM, BOARD_STAR):
        store.upsert_index(BOARD_INDEX[board], _bars(BOARD_INDEX[board], index_closes))
    store.upsert_rows([UniverseRow(code="sz.300301", board=board_of("sz.300301"), name="标的一")])
    store.upsert_daily("sz.300301", _bars("sz.300301", [100.0] * N_BARS))
    return store


def _run_manual(store, **overrides) -> dict:
    options: dict = {
        "screener_config": ScreenerConfig(
            boards=[BOARD_GEM], enable_fundamental_veto=False,
        ),
        "initial_cash": 4_000_000.0,
        "config": StrategyConfig(etf_beta_enabled=False),
        "start_date": DATES[30],
        "end_date": DATES[199],
        "symbols": ["sz.300301"],
        "first_day_entry": False,  # 不走首日强制建仓，走「收盘门 → 次日建仓」常规流程
        "name": "首仓口径测试",
    }
    options.update(overrides)
    engine = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    return engine.run()


def _m5_bars(code: str, dates: list[str]) -> list[Bar]:
    """每交易日 48 根 5 分钟 bar（09:35–11:30 / 13:05–15:00），价格全平。"""
    result: list[Bar] = []
    for date in dates:
        day = datetime.fromisoformat(date)
        times = (
            [timedelta(hours=9, minutes=35 + 5 * i) for i in range(24)]
            + [timedelta(hours=13, minutes=5 + 5 * i) for i in range(24)]
        )
        for offset in times:
            ts = day + offset
            result.append(Bar(
                timestamp=ts, symbol=code, open=100.0, high=100.2, low=99.8,
                close=100.0, volume=1000.0, amount=1e5, timeframe="5m",
                prev_close=100.0,
            ))
    return result


class _StubQuan:
    """load_minute5 桩：按代码返回预置 5 分钟序列（引擎只用这一个入口）。"""

    def __init__(self, bars_by_code: dict[str, list[Bar]]):
        self._bars = bars_by_code

    def load_minute5(self, code, max_rows=None, start=None, end=None):  # noqa: ANN001
        return self._bars.get(code, [])


def test_entry_path_daily_no_intraday(tmp_path):
    """无 5 分钟数据：首仓走日线路径，轮次/汇总/轨迹行全链路带降级标记。"""
    store = _build_store(tmp_path / "universe.db", index_closes=_gate_closes(count=N_BARS + 60))
    report = _run_manual(store)
    rounds = report["rounds"]
    assert rounds, "门开 + 手工标的应选中并建仓"
    first = rounds[0]
    assert first["entry_path"] == "daily"
    assert first["entry_no_intraday"] is True
    # 成交明细口径自洽：reason=换票日首笔、NEXT_OPEN、首笔时间在选股次日的下一交易日开盘。
    entry_order = next(
        o for o in report["orders"] if o["id"] == report["trades"][0]["order_id"]
    )
    assert entry_order["reason"] == "换票日首笔"
    assert entry_order["execution_mode"] == "NEXT_OPEN"
    # data_info 计数与 warnings 点名。
    assert report["data_info"]["entry_paths"]["daily"] >= 1
    warning = next(w for w in report["warnings"] if "日线路径" in w)
    assert "无5分钟数据" in warning
    assert rounds[0]["id"] in warning and rounds[0]["symbol"] in warning
    # enrich_trail 把口径透传到轨迹行（前端徽标的数据来源）。
    trail = enrich_trail(
        report["data_info"]["rotation_trail"], rounds,
        [point["date"] for point in report["equity_curve"]],
    )
    round_rows = [row for row in trail if row.get("kind") == "ROUND"]
    assert round_rows and round_rows[0]["entry_path"] == "daily"
    assert round_rows[0]["entry_no_intraday"] is True


def test_entry_gate_blocked_events_then_abandon(tmp_path):
    """选中次日大盘门翻转关闭：逐日 ENTRY_GATE_BLOCKED（不再静默）→ 第 4 天放弃重选。"""
    # 选股日 = DATES[30]（门开，缓跌段）；其后日线门持续关闭（抬升段）。
    index_closes = _gate_closes(count=N_BARS + 60, bump_from=31)
    store = _build_store(tmp_path / "universe.db", index_closes=index_closes)
    report = _run_manual(store)
    events = report["events"]
    types = [event["type"] for event in events]
    assert "SELECT" in types, "选股日门开应选中标的"
    blocked = [e for e in events if e["type"] == "ENTRY_GATE_BLOCKED"]
    assert len(blocked) >= 3, "待建仓期间门关闭应逐日落事件"
    assert all(e["symbol"] == "sz.300301" for e in blocked)
    # 放弃事件在门事件之后，且带原 reason。
    abandon = next(e for e in events if e["type"] == "ENTRY_ABANDON")
    assert blocked[-1]["date"] <= abandon["date"]
    assert "连续多日未能建仓" in abandon["reason"]
    # 全程无轮次（从未成交）→ 无日线路径轮次、无降级 warning。
    assert report["rounds"] == []
    assert all("日线路径" not in w for w in report["warnings"])


def test_entry_path_intraday_with_m5(tmp_path):
    """有 5 分钟数据：首仓走尾盘首笔（T+1 14:30 发单、14:35 成交），非降级路径。"""
    store = _build_store(tmp_path / "universe.db", index_closes=_gate_closes(count=N_BARS + 60))
    window_dates = DATES[30:200]
    quan = _StubQuan({"sz.300301": _m5_bars("sz.300301", window_dates)})
    report = _run_manual(store, quan=quan)
    rounds = report["rounds"]
    assert rounds, "有 5m 数据应走尾盘首笔建仓"
    first = rounds[0]
    assert first["entry_path"] == "intraday"
    assert first["entry_no_intraday"] is None
    # 成交明细口径自洽：reason=尾盘首笔、NEXT_BAR、成交时间在选股次日 14:35。
    entry_order = next(
        o for o in report["orders"] if o["id"] == report["trades"][0]["order_id"]
    )
    assert entry_order["reason"] == "尾盘首笔"
    assert entry_order["execution_mode"] == "NEXT_BAR"
    assert report["trades"][0]["timestamp"].endswith("14:35:00")
    assert report["data_info"]["entry_paths"]["intraday"] >= 1
