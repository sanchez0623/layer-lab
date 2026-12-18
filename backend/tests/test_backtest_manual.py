"""手工选股回测（FunnelRotationBacktest symbols 模式）单测：tmp_path 造假 UniverseStore。

覆盖（task-5 验收清单）：
- 首日强制建仓：成交日 == 回测时间线首日、成交价 ≈ 起始日开盘价（含滑点）；
- 首仓不过大盘门，但清仓后重建仓受大盘门约束；
- index_gate="off" 与漏斗模式（L0 关门空仓）对照；gate=auto + 不强制首仓 → 0 轮次 + warning；
- pick_index 在手工标的间生效；
- 缺日线 / 非双创 / 非法格式在引擎侧 raise ValueError；
- 断点续传与一次性跑完逐字段一致，且不重复首日建仓；
- 首日涨跌停无法成交 → warning + 回落正常建仓流程；
- ETF beta 腿在 index_gate=off 时仍能交易（_beta_index_bars 回归）；
- 手工模式不触碰 run_screener / build_l1_metrics_cache；
- 起始日停牌（无日线）→ 跳过强制建仓 + WAIT；
- 无日线换手率 → T 交易 0 笔 + warning；
- 板块指数滞后 / 不足 21 根 → warning。
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

import pytest

from app.backtest import FunnelRotationBacktest
from app.domain import Bar, StrategyConfig
from app.etf_data import cache_path, save_etf_bars
from app.quan_data import daily_source_of
from app.screener import ScreenerConfig
from app.strategy import LayeredTStrategy
from app.trading_rules import board_of
from app.universe import BOARD_GEM, BOARD_INDEX, BOARD_STAR, UniverseRow, UniverseStore

START = datetime(2025, 1, 1)
N_BARS = 300
AMOUNT = 6e8
DATES = [(START + timedelta(days=index)).date().isoformat() for index in range(N_BARS)]


class _DummyMarket:
    """手工回测不联网：include_realtime=False、财务深筛强制关闭，不该触碰 market。"""


# ---------------------------------------------------------------------------
# 数据桩
# ---------------------------------------------------------------------------


def _bars(
    code: str, closes: list[float], *, opens: list[float] | None = None,
    turnover: float | None = 0.05, start: datetime = START,
) -> list[Bar]:
    result: list[Bar] = []
    previous: float | None = None
    for index, close in enumerate(closes):
        open_ = opens[index] if opens is not None else close
        result.append(Bar(
            timestamp=start + timedelta(days=index), symbol=code,
            open=open_, high=max(open_, close, previous or close) * 1.01,
            low=min(open_, close, previous or close) * 0.99, close=close,
            volume=1e6, amount=AMOUNT, timeframe="daily",
            turnover_rate=turnover,
            prev_close=previous if previous is not None else close,
        ))
        previous = close
    return result


def _index_closes(*, gate_up: bool, count: int) -> list[float]:
    """板块指数：单调涨（gate_up=True → 20 日收益 ≥0 → 大盘门关）或单调跌（门开）。"""
    drift = 30.0 if gate_up else -3.0
    base = 9000.0
    return [max(1.0, base + drift * index) for index in range(count)]


def _build_store(
    path, *, closes_by_code: dict, gate_up: bool = False,
    index_closes: list[float] | None = None, turnover: float | None = 0.05,
) -> UniverseStore:
    store = UniverseStore(path)
    closes = index_closes if index_closes is not None else _index_closes(
        gate_up=gate_up, count=N_BARS + 60,
    )
    for board in (BOARD_GEM, BOARD_STAR):
        store.upsert_index(BOARD_INDEX[board], _bars(BOARD_INDEX[board], closes))
    for code, spec in closes_by_code.items():
        extra: dict = {}
        if isinstance(spec, dict):
            extra = {k: v for k, v in spec.items() if k != "closes"}
            symbol_closes = spec["closes"]
        else:
            symbol_closes = spec
        name = extra.pop("name", code)
        extra.setdefault("turnover", turnover)
        store.upsert_rows([UniverseRow(code=code, board=board_of(code), name=name)])
        store.upsert_daily(code, _bars(code, symbol_closes, **extra))
    return store


def _flat_closes(count: int = N_BARS, price: float = 100.0) -> list[float]:
    return [price] * count


def _manual_options(**overrides) -> dict:
    options: dict = {
        "screener_config": ScreenerConfig(
            boards=[BOARD_GEM], enable_fundamental_veto=False,
        ),
        "initial_cash": 4_000_000.0,
        "config": StrategyConfig(etf_beta_enabled=False),
        "start_date": DATES[30],
        "end_date": DATES[199],
        "symbols": ["sz.300301"],
        "name": "手工回测测试",
    }
    options.update(overrides)
    return options


def _run_manual(store, **overrides) -> dict:
    options = _manual_options(**overrides)
    engine = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    return engine.run()


def _run_funnel(store, **overrides) -> dict:
    options: dict = {
        "screener_config": ScreenerConfig(
            boards=[BOARD_GEM], enable_fundamental_veto=False,
            chg20_min=None, chg_window_days=20, l1_stabilize_days=0,
            l0_ret20_open=None, min_amount=5e8,
        ),
        "initial_cash": 4_000_000.0,
        "config": StrategyConfig(etf_beta_enabled=False),
        "start_date": DATES[30],
        "end_date": DATES[199],
        "name": "漏斗对照",
    }
    options.update(overrides)
    engine = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    return engine.run()


# ---------------------------------------------------------------------------
# 1) 首日强制建仓 + data_info 契约字段
# ---------------------------------------------------------------------------


def test_manual_first_day_entry_fills_at_start_open(tmp_path):
    """起始日收盘提交首仓 → 同日开盘价成交（成交日=timeline[0]，价≈开盘价×滑点）。"""
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    report = _run_manual(store)

    assert report["status"] == "COMPLETED"
    data_info = report["data_info"]
    assert data_info["mode"] == "manual_symbols"
    assert data_info["symbols"] == ["sz.300301"]
    assert data_info["boards"] == [BOARD_GEM]
    assert data_info["pick_index"] == 1
    # 数据血缘：universe.db（旧 baostock 链路）回落的日线源标识，不能标成 quan_parquet；
    # 报告值与唯一解析入口 daily_source_of(store) 一致。
    assert data_info["daily_source"] == daily_source_of(store) == "universe_db"
    # 首日强制建仓的数据血缘
    assert data_info["first_entry"]["forced"] is True
    assert data_info["first_entry"]["symbol"] == "sz.300301"
    assert data_info["first_entry"]["date"] == DATES[30]
    assert data_info["first_entry"]["price_mode"] == "open"
    assert data_info["first_entry"]["gate_bypassed"] is True
    # 大盘门/覆盖/清仓后策略字段齐备
    index_gate = data_info["index_gate"]
    assert index_gate["policy"] == "auto" and index_gate["enabled"] is True
    assert index_gate["index_codes"][BOARD_GEM] == BOARD_INDEX[BOARD_GEM]
    assert index_gate["index_last_dates"][BOARD_GEM] is not None
    assert set(data_info["data_coverage"]) == {
        "has_turnover", "turnover_last_date", "index_last_dates",
    }
    assert data_info["data_coverage"]["has_turnover"] is True
    assert isinstance(data_info["reentry_policy"], str) and data_info["reentry_policy"]
    assert data_info["selection"]["policy"] == "manual_symbols"
    assert data_info["selection"]["screener"] == "skipped"

    # 首仓成交：时间线首个交易日 09:30，价格 = 起始日开盘价 ×(1+1bp 滑点)
    assert report["trades"], "首日强制建仓应产生成交"
    first = report["trades"][0]
    assert first["side"] == "BUY" and first["purpose"] == "PERMANENT"
    assert first["timestamp"] == f"{DATES[30]}T09:30:00"
    assert first["price"] == pytest.approx(100.0 * 1.0001, rel=1e-6)
    # 轮次从起始日开始
    assert report["rounds"], "应产生轮次"
    assert report["rounds"][0]["start_date"] == DATES[30]
    assert any(event["type"] == "MANUAL_FIRST_ENTRY" for event in report["events"])
    trail = data_info["rotation_trail"]
    assert trail and trail[0]["symbol"] == "sz.300301"
    assert trail[0].get("first_day_entry") is True
    session_index = None  # 仅为可读性占位，避免误用内部状态


# ---------------------------------------------------------------------------
# 2) 首仓不过门，但清仓后受大盘门约束
# ---------------------------------------------------------------------------


def test_manual_first_entry_bypasses_gate_but_reentry_respects_it(tmp_path):
    """指数全程上涨（大盘门关）：起始日仍强制建首仓；清仓后不再重建仓，逐日 WAIT。"""
    closes = _flat_closes(31) + [100.0 * (1.025 ** (index - 30)) for index in range(31, N_BARS)]
    store = _build_store(
        tmp_path / "u.db", closes_by_code={"sz.300301": closes}, gate_up=True,
    )
    report = _run_manual(store)

    assert report["metrics"]["total_rounds"] == 1, "只有首日强制建仓那一轮"
    first_round = report["rounds"][0]
    assert first_round["start_date"] == DATES[30], "首仓不过大盘门，起始日照常建仓"
    assert first_round["status"] == "CLOSED", "上涨触发的止盈应让首轮闭合"
    # 清仓后大盘门仍关闭 → 不再选中新标的建仓
    wait_events = [event for event in report["events"] if event["type"] == "WAIT"]
    assert wait_events, "清仓后应逐日 WAIT"
    assert all("大盘门" in event["reason"] for event in wait_events), wait_events[:3]
    select_dates = [
        event["date"] for event in report["events"] if event["type"] == "SELECT"
    ]
    assert not select_dates, "大盘门关闭期间不应再选中标的"
    assert data_info_first_entry(report)["forced"] is True


def data_info_first_entry(report: dict) -> dict:
    return report["data_info"]["first_entry"]


# ---------------------------------------------------------------------------
# 3) index_gate=off 与漏斗空仓对照
# ---------------------------------------------------------------------------


def test_index_gate_off_trades_while_funnel_stays_flat(tmp_path):
    """同一 L0 关门数据集：漏斗空仓 0 轮；手工 gate=off 正常建仓；手工 gate=auto 空仓 + warning。"""
    closes = _flat_closes()
    store = _build_store(
        tmp_path / "u.db", closes_by_code={"sz.300301": closes}, gate_up=True,
    )

    manual_off = _run_manual(
        store, index_gate="off", first_day_entry=False,
    )
    assert manual_off["metrics"]["total_rounds"] >= 1, "gate=off 应无视大盘门建仓"
    assert manual_off["data_info"]["index_gate"]["enabled"] is False

    manual_auto = _run_manual(store, index_gate="auto", first_day_entry=False)
    assert manual_auto["metrics"]["total_rounds"] == 0
    assert any("大盘门未放行首仓" in item for item in manual_auto["warnings"]), \
        manual_auto["warnings"]

    funnel = _run_funnel(store)
    assert funnel["metrics"]["total_rounds"] == 0, "L0 关门 → 漏斗空仓"
    assert funnel["data_info"]["mode"] == "funnel_rotation"
    assert funnel["data_info"]["symbols"] == []
    assert funnel["data_info"]["first_entry"]["forced"] is False


# ---------------------------------------------------------------------------
# 4) pick_index 在手工标的间生效
# ---------------------------------------------------------------------------


def test_manual_pick_index_selects_nth_symbol(tmp_path):
    symbols = ["sz.300301", "sz.300302", "sz.300303"]
    store = _build_store(
        tmp_path / "u.db",
        closes_by_code={code: _flat_closes() for code in symbols},
    )
    report = _run_manual(store, symbols=symbols, pick_index=2)

    assert report["rounds"][0]["symbol"] == "sz.300302"
    assert report["rounds"][0]["pick_index"] == 2
    assert report["rounds"][0]["pick_rank"] == 2
    assert report["data_info"]["first_entry"]["symbol"] == "sz.300302"
    trail_first = report["data_info"]["rotation_trail"][0]
    assert trail_first["symbol"] == "sz.300302" and trail_first["pick_rank"] == 2


# ---------------------------------------------------------------------------
# 5) 引擎侧输入校验：缺日线 / 非双创 / 非法格式
# ---------------------------------------------------------------------------


def test_manual_missing_daily_raises_value_error(tmp_path):
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    store.upsert_rows([UniverseRow(code="sz.300399", board=BOARD_GEM, name="无日线")])
    with pytest.raises(ValueError, match="没有日线"):
        _run_manual(store, symbols=["sz.300301", "sz.300399"])


@pytest.mark.parametrize("symbols", [
    ["sh.600519"], ["sz.159915"], ["830799"], ["abc"],
])
def test_manual_non_gem_star_or_bad_code_raises(tmp_path, symbols):
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    with pytest.raises(ValueError):
        _run_manual(store, symbols=symbols)


# ---------------------------------------------------------------------------
# 6) 断点续传：与一次性跑完等价，且不重复首日建仓
# ---------------------------------------------------------------------------


def test_manual_resume_equivalence_and_no_duplicate_first_entry(tmp_path):
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    options = _manual_options()
    k = 6
    captured: dict = {}

    def on_progress(done, total, cursor_date, engine_state):
        if done == k:
            captured["engine_state"] = copy.deepcopy(engine_state)

    def should_cancel():
        return "engine_state" in captured

    segment1 = FunnelRotationBacktest(
        store=store, market=_DummyMarket(), **{
            **options,
            "hooks": {"on_progress": on_progress, "should_cancel": should_cancel},
        },
    )
    cancelled = segment1.run()
    assert cancelled["status"] == "CANCELLED"
    engine_state = captured["engine_state"]
    account_state = copy.deepcopy(segment1.account.snapshot_state())
    strategy_state = copy.deepcopy(segment1.strategy.state_dict())

    segment2 = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    segment2.account.restore_state(account_state)
    segment2.strategy.load_state(strategy_state)
    resumed = segment2.run(resume_state=engine_state)

    full = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()

    assert resumed["status"] == "COMPLETED" and full["status"] == "COMPLETED"
    assert resumed["equity_curve"] == full["equity_curve"]
    assert resumed["rounds"] == full["rounds"]
    assert resumed["trades"] == full["trades"]
    assert resumed["metrics"] == full["metrics"]
    assert resumed["data_info"]["rotation_trail"] == full["data_info"]["rotation_trail"]
    assert resumed["data_info"]["first_entry"] == full["data_info"]["first_entry"]
    assert sum(
        1 for event in resumed["events"] if event["type"] == "MANUAL_FIRST_ENTRY"
    ) == 1, "续传不得重复建首仓"


# ---------------------------------------------------------------------------
# 7) 首日涨跌停：无法成交 → warning + 回落正常流程
# ---------------------------------------------------------------------------


def test_manual_first_day_limit_up_fails_with_warning(tmp_path):
    """起始日开盘价触及涨停（>+20%）：首仓无法成交，写 warning，次日起回落正常建仓。"""
    closes = [100.0] * 30 + [121.0] * (N_BARS - 30)
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": closes})
    report = _run_manual(store, end_date=DATES[80])

    assert any("首仓未成交" in item for item in report["warnings"]), report["warnings"]
    trades = [item for item in report["trades"]
              if item["side"] == "BUY" and item["purpose"] == "PERMANENT"]
    assert trades, "回落正常建仓流程后应最终成交"
    assert all(not item["timestamp"].startswith(DATES[30]) for item in trades), \
        "起始日涨停不应有成交"
    assert trades[0]["timestamp"].startswith(DATES[31])
    assert report["data_info"]["first_entry"]["forced"] is True


# ---------------------------------------------------------------------------
# 8) ETF beta 腿在 index_gate=off 时仍交易（_beta_index_bars 回归）
# ---------------------------------------------------------------------------


def test_manual_etf_beta_trades_when_index_gate_off(tmp_path, monkeypatch):
    """gate=off 只是关策略大盘门：ETF beta 腿的趋势信号仍需板块指数，不能静默失效。"""
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    store = _build_store(
        tmp_path / "u.db",
        closes_by_code={"sz.300301": _flat_closes()},
        gate_up=True,  # 指数上行 → beta 腿趋势向上
    )
    save_etf_bars(
        cache_path(tmp_path / "data", "sz.159915"),
        _bars("sz.159915", [3.0 + index * 0.01 for index in range(N_BARS)]),
    )
    report = _run_manual(
        store,
        index_gate="off",
        initial_cash=1_000_000.0,
        config=StrategyConfig(
            etf_beta_enabled=True, etf_position_pct=0.20,
            etf_entry_ma_days=5, etf_exit_ma_days=5,
            etf_beta_coexist=True, etf_reentry_cooldown_days=0,
        ),
    )
    beta = report["data_info"]["beta"]
    assert beta["enabled"] is True
    assert beta["trade_count"] >= 1, "gate=off 时 ETF beta 腿仍应能建仓"


# ---------------------------------------------------------------------------
# 9) 手工模式不触碰选股漏斗 / L1 向量化指标表
# ---------------------------------------------------------------------------


def test_manual_mode_never_calls_screener_or_l1_cache(tmp_path, monkeypatch):
    """手工模式的候选来源是用户代码：绝不跑 run_screener，也不建 L1 指标表。"""

    def _boom(*args, **kwargs):
        raise AssertionError("手工模式不应调用选股漏斗 / L1 指标表")

    monkeypatch.setattr("app.backtest.run_screener", _boom)
    monkeypatch.setattr("app.backtest.build_l1_metrics_cache", _boom)
    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    report = _run_manual(store)
    assert report["status"] == "COMPLETED"
    assert report["metrics"]["total_rounds"] >= 1


# ---------------------------------------------------------------------------
# 10) 起始日停牌（无日线）→ 跳过强制建仓 + 回落正常流程（WAIT）
# ---------------------------------------------------------------------------


def test_manual_first_day_suspension_skips_forced_entry_and_waits(tmp_path):
    """目标标的时间线首日无 bar：跳过强制建仓 + warning；大盘门关 → WAIT。"""
    closes = _flat_closes()
    suspended = [bar for bar in _bars("sz.300301", closes) if bar.date != DATES[30]]
    store = UniverseStore(tmp_path / "u.db")
    index_closes = _index_closes(gate_up=True, count=N_BARS + 60)
    for board in (BOARD_GEM, BOARD_STAR):
        store.upsert_index(BOARD_INDEX[board], _bars(BOARD_INDEX[board], index_closes))
    store.upsert_rows([
        UniverseRow(code="sz.300301", board=BOARD_GEM, name="停牌一"),
        UniverseRow(code="sz.300302", board=BOARD_GEM, name="正常二"),
    ])
    store.upsert_daily("sz.300301", suspended)
    store.upsert_daily("sz.300302", _bars("sz.300302", closes))

    report = _run_manual(
        store, symbols=["sz.300301", "sz.300302"], end_date=DATES[60],
    )
    assert any("跳过强制建仓" in item for item in report["warnings"]), report["warnings"]
    assert report["data_info"]["first_entry"]["forced"] is False
    assert any(event["type"] == "WAIT" for event in report["events"])
    assert report["metrics"]["total_rounds"] == 0


# ---------------------------------------------------------------------------
# 11) 无换手率：T 交易 0 笔 + warning（5 分钟数据仍被逐根处理）
# ---------------------------------------------------------------------------


class _FakeQuan:
    """假 QuanStore：为标的返回振荡 5 分钟 bar（只实现 load_minute5）。"""

    base_by_code: dict[str, float] = {}

    def __init__(self, codes_dates: dict[str, list[str]]) -> None:
        self._by_code: dict[str, dict[str, list[Bar]]] = {}
        for code, dates in codes_dates.items():
            self._by_code[code] = {date: self._bars(code, date) for date in dates}

    @staticmethod
    def _bars(code: str, date: str) -> list[Bar]:
        base = _FakeQuan.base_by_code.get(code, 100.0)
        bars: list[Bar] = []
        for index in range(48):
            minute = 35 + index * 5
            hour, mi = 9 + minute // 60, minute % 60
            if 12 <= hour < 13:
                hour, mi = 13, mi
            close = base + (0.3 if index % 2 == 0 else -0.3)
            bars.append(Bar(
                timestamp=datetime.fromisoformat(f"{date}T{hour:02d}:{mi:02d}:00"),
                symbol=code, open=close, high=close * 1.004, low=close * 0.996,
                close=close, volume=1e5, amount=2e6, timeframe="5m",
                turnover_rate=0.06, bid=close * 0.998, ask=close * 1.002,
                prev_close=base,
            ))
        return bars

    def load_minute5(self, code: str, *, max_rows: int | None = None,
                     start: str | None = None, end: str | None = None,
                     daily_turnover: dict[str, float] | None = None) -> list[Bar]:
        per_date = self._by_code.get(code, {})
        result: list[Bar] = []
        for date in sorted(per_date):
            if start and date < start:
                continue
            if end and date > end:
                continue
            result.extend(per_date[date])
        return result[-int(max_rows):] if max_rows else result


def test_manual_no_turnover_means_no_t_trades(tmp_path):
    """无日线换手率：写 warning，T 交易 0 笔（5 分钟 bar 仍逐根处理，只是准入不通过）。"""
    closes = _flat_closes()
    store = _build_store(
        tmp_path / "u.db",
        closes_by_code={"sz.300301": {"closes": closes, "turnover": None}},
        turnover=None,
    )
    quan = _FakeQuan({"sz.300301": DATES})
    orig = LayeredTStrategy.on_intraday
    calls: list[str] = []

    def tracked(self, history, recent, bar, account, **kwargs):
        calls.append(bar.date)
        return orig(self, history, recent, bar, account, **kwargs)

    LayeredTStrategy.on_intraday = tracked
    try:
        report = _run_manual(store, quan=quan, end_date=DATES[80])
    finally:
        LayeredTStrategy.on_intraday = orig

    assert any("无日线换手率" in item for item in report["warnings"]), report["warnings"]
    assert calls, "5 分钟 bar 应被逐根处理（做 T 机制在线，只是换手准入不通过）"
    t_trades = [item for item in report["trades"] if item["purpose"] == "T"]
    assert t_trades == [], f"无换手率不应有 T 成交，实际 {t_trades[:2]}"
    assert report["data_info"]["data_coverage"]["has_turnover"] is False


# ---------------------------------------------------------------------------
# 12) 板块指数滞后 / 不足 21 根 → warning
# ---------------------------------------------------------------------------


def test_manual_index_stale_and_short_history_warnings(tmp_path):
    """指数日线只到中途 → 滞后 warning；只有 10 根 → 不足 21 根 warning。"""
    stale_store = _build_store(
        tmp_path / "stale.db",
        closes_by_code={"sz.300301": _flat_closes()},
        index_closes=_index_closes(gate_up=False, count=100),
    )
    stale = _run_manual(stale_store, end_date=DATES[199])
    assert any(
        "日线仅到" in item and DATES[99] in item for item in stale["warnings"]
    ), stale["warnings"]
    assert stale["data_info"]["index_gate"]["index_last_dates"][BOARD_GEM] == DATES[99]

    short_store = _build_store(
        tmp_path / "short.db",
        closes_by_code={"sz.300301": _flat_closes()},
        index_closes=_index_closes(gate_up=False, count=10),
    )
    short = _run_manual(short_store, end_date=DATES[80])
    assert any("不足 21 根" in item for item in short["warnings"]), short["warnings"]
    # 指数数据不足 → 大盘门保守关门；首日强制建仓仍成立（唯一一轮），之后持仓到回测结束。
    assert short["metrics"]["total_rounds"] == 1
    assert short["rounds"][0]["start_date"] == DATES[30]
    assert short["data_info"]["index_gate"]["index_last_dates"][BOARD_GEM] == DATES[9]


# ---------------------------------------------------------------------------
# 13) 引擎工厂契约：build_funnel_engine 透传手工三参数（含 account 规格回退）
# ---------------------------------------------------------------------------


def test_build_funnel_engine_passes_manual_contract_args(tmp_path):
    """契约：build_funnel_engine(..., symbols/index_gate/first_day_entry) 透传给引擎。"""
    from app.backtest_process import build_funnel_engine

    store = _build_store(tmp_path / "u.db", closes_by_code={"sz.300301": _flat_closes()})
    account = {"initial_cash": 1_000_000.0, "name": "手工账户", "pick_index": 1}
    engine = build_funnel_engine(
        store, _DummyMarket(), ScreenerConfig(boards=[BOARD_GEM]), StrategyConfig(),
        {**account, "start_date": DATES[30], "end_date": DATES[60]}, None,
        symbols=["sz.300301"], index_gate="off", first_day_entry=False,
    )
    assert engine.manual is True
    assert engine.manual_symbols == ["sz.300301"]
    assert engine.index_gate_policy == "off"
    assert engine.first_day_entry is False

    # 未显式传时回落到 account 规格里的同名字段（兼容 main.py 两种注入形态）。
    engine2 = build_funnel_engine(
        store, _DummyMarket(), ScreenerConfig(boards=[BOARD_GEM]), StrategyConfig(),
        {
            **account, "start_date": DATES[30], "end_date": DATES[60],
            "symbols": ["sz.300301"], "index_gate": "off", "first_day_entry": False,
        }, None,
    )
    assert engine2.manual_symbols == ["sz.300301"]
    assert engine2.index_gate_policy == "off"
    assert engine2.first_day_entry is False
