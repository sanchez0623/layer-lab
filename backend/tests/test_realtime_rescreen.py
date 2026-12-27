"""实时重筛后端单测（PR1+PR2+PR3，设计见 docs/agents/realtime-rescreen-design.md §5）。

覆盖 8 条：
1. 实时重判：快照反弹出超跌带 → 剔除，first 换成下一只；
2. 实时重判：快照继续跌仍在带内 → 保留，same-symbol note 写明实时理由；
3. ma20 重算（19 根历史 + 实时价）与逐 Bar 路径在「快照价=收盘价」时逐位一致；
4. L3 两段式：09:40 只判均额 / 14:35 折算当日额 / avg_only 全天只判均额；
5. 快照过期（非今天 / 超 10 分钟）→ 不重筛、保留 pending、note 正确；
6. 快照失败 → 回落日线口径 + warning，不抛异常；
7. 止损当日不重入：stop/time_stop 拦截；take_profit/other 放行；次日放行；
8. 回测路径回归：include_realtime=False 时 run_screener 输出与改动前逐字节一致。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import rotation
from app.broker import BrokerAccount
from app.domain import Bar, StrategyConfig, session_progress
from app.main import _rotation_data_fresh, _rotation_data_lag, _snapshot_quote_fresh
from app.screener import ScreenerConfig, _realtime_l1_metrics, run_screener
from app.universe import BOARD_GEM, BOARD_INDEX, BOARD_STAR, UniverseRow, UniverseStore
# 复用 test_screener_api 的 app/API 夹具（pytest 会把 tests 目录放进 sys.path）。
from test_screener_api import api  # noqa: F401

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GOLDEN_FILE = FIXTURES / "realtime_rescreen_daily_golden.json"
AMOUNT = 6e8


# ---------------------------------------------------------------------------
# 合成数据 / 替身（与 test_screener.py 同口径，自包含避免跨文件耦合）
# ---------------------------------------------------------------------------


def make_bars(
    code: str, closes: list[float], *, amounts: list[float] | None = None,
    highs: list[float] | None = None, start: str = "2025-01-01",
) -> list[Bar]:
    dates = [
        (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=index)).strftime("%Y-%m-%d")
        for index in range(len(closes))
    ]
    bars: list[Bar] = []
    previous: float | None = None
    for index, close in enumerate(closes):
        high = highs[index] if highs is not None else close * 1.01
        amount = amounts[index] if amounts is not None else AMOUNT
        bars.append(
            Bar(
                timestamp=datetime.strptime(dates[index], "%Y-%m-%d"),
                symbol=code, open=close, high=high, low=close * 0.99, close=close,
                volume=1e6, amount=amount, timeframe="daily",
                turnover_rate=0.03, prev_close=previous if previous is not None else close,
            )
        )
        previous = close
    return bars


def add_stock(
    store: UniverseStore, code: str, name: str, board: str, *, last: float = 60.0,
    base: float = 100.0, count: int = 40, prev_tail: float | None = None,
    amounts: list[float] | None = None, highs: list[float] | None = None,
) -> None:
    closes = [base] * (count - 1) + [last]
    if prev_tail is not None:
        closes[-2] = prev_tail
    store.upsert_rows([UniverseRow(code=code, board=board, name=name, ipo_date="")])
    store.upsert_daily(code, make_bars(code, closes, amounts=amounts, highs=highs))


def open_indices(store: UniverseStore) -> None:
    for board in (BOARD_GEM, BOARD_STAR):
        store.upsert_index(
            BOARD_INDEX[board], make_bars(BOARD_INDEX[board], [100.0] * 20 + [90.0]),
        )


def cfg(**overrides) -> ScreenerConfig:
    base: dict = {
        "enable_fundamental_veto": False, "boards": [BOARD_GEM, BOARD_STAR],
        "chg20_min": None, "chg_window_days": 20, "l1_stabilize_days": 0,
        "l0_ret20_open": None, "min_amount": 5e8,
    }
    base.update(overrides)
    return ScreenerConfig(**base)


class FakeMarket:
    def __init__(self, quotes=None, error: Exception | None = None) -> None:
        self.quotes = quotes or {}
        self.error = error
        self.calls: list[list[str]] = []

    def fetch_quotes_batch(self, raw_symbols):
        self.calls.append(list(raw_symbols))
        if self.error is not None:
            raise self.error
        return self.quotes


def quote(price: float, prev_close: float, *, amount: float = AMOUNT,
          timestamp: str | None = None) -> dict:
    payload = {
        "price": price, "prev_close": prev_close, "amount": amount, "turnover_rate": 0.03,
    }
    if timestamp is not None:
        payload["timestamp"] = timestamp
    return payload


AS_OF = "2025-02-09"
SNAPSHOT_CLOSE = datetime(2025, 2, 9, 15, 0)  # progress = 1.0（收盘，折算=全额）


# ---------------------------------------------------------------------------
# 1 / 2. 实时重判 L1：剔除 vs 保留
# ---------------------------------------------------------------------------


def _two_stock_store(tmp_path) -> UniverseStore:
    """A（sz.300040）日线 chg20d=-20%（最深，排第一），B（sz.300041）=-16%。"""
    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    add_stock(store, "sz.300040", "反弹出带", BOARD_GEM, last=80.0, highs=[200.0] * 40)
    add_stock(store, "sz.300041", "继续深跌", BOARD_GEM, last=84.0, highs=[200.0] * 40)
    return store


def test_realtime_l1_drops_symbol_that_rebounds_out_of_band(tmp_path):
    store = _two_stock_store(tmp_path)
    # 日线口径：A（-20%）排在 B（-16%）前面 → first=A（旧行为：总是选同一只）。
    daily = run_screener(store, None, cfg())
    assert daily.first.code == "sz.300040"

    market = FakeMarket(quotes={
        # A 反弹到 -13%（出超跌带 -15%）→ 实时重判剔除
        "sz.300040": quote(87.0, 80.0),
        # B 继续跌到 -18%（仍在带内）→ 保留
        "sz.300041": quote(82.0, 84.0),
    })
    result = run_screener(
        store, market, cfg(), include_realtime=True, snapshot_time=SNAPSHOT_CLOSE,
    )

    assert result.first.code == "sz.300041"
    assert [item.code for item in result.pool] == ["sz.300041"]
    assert result.funnel["l1_realtime_dropped"] == 1
    assert [item.code for item in result.realtime_dropped] == ["sz.300040"]
    dropped = result.realtime_dropped[0]
    assert dropped.vetoed_by and "实时重判" in dropped.vetoed_by
    veto_checks = [
        item for item in dropped.checks
        if item["rule"] == "实时重判" and item["status"] == "veto"
    ]
    assert veto_checks and "chg20d 出超跌带" in veto_checks[0]["detail"]
    # data_info 标注实时口径（设计 §2.4）
    info = result.data_info
    assert info["realtime"] is True
    assert info["as_of_basis"] == "daily_close+realtime"
    assert info["snapshot_time"] == "2025-02-09T15:00:00"
    assert info["session_progress"] == pytest.approx(1.0)
    assert info["l3_mode"] == "prorate_after_tail"


def test_realtime_l1_keeps_still_falling_symbol_and_note_has_realtime_reason(tmp_path):
    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    add_stock(store, "sz.300040", "继续深跌", BOARD_GEM, last=84.5, highs=[200.0] * 40)
    market = FakeMarket(quotes={"sz.300040": quote(82.0, 84.5)})  # 实时 -18%，仍在带内
    result = run_screener(
        store, market, cfg(), include_realtime=True, snapshot_time=SNAPSHOT_CLOSE,
    )
    assert result.first.code == "sz.300040"
    assert result.funnel["l1_realtime_dropped"] == 0
    assert result.realtime_dropped == []
    pass_checks = [
        item for item in result.first.checks
        if item["rule"] == "实时重判" and item["status"] == "pass"
    ]
    assert pass_checks and "chg20d=-18.00%" in pass_checks[0]["detail"]

    account = BrokerAccount(initial_cash=4_000_000.0)
    rotation.set_pool(
        account, [{"symbol": "sz.300040", "code": "sz.300040", "name": "继续深跌"}],
        enabled=True,
    )
    account.rotation_index = 0
    account.rotation_pending_advance = True
    account.rotation_pending_date = "2025-02-08"
    event = rotation.apply_rescreen(account, result.to_dict(), today="2025-02-10")

    assert event["same_symbol"] is True
    assert account.rotation_note == rotation.NOTE_SAME_SYMBOL_RT.format(chg="-18.0%", rank=1)
    assert "实时 chg20d=-18.0%" in account.rotation_note
    assert "排名第 1" in account.rotation_note
    assert account.rotation_last_screen["realtime"] is True
    assert account.rotation_last_screen["snapshot_time"] == "2025-02-09T15:00:00"


# ---------------------------------------------------------------------------
# 3. ma20 重算：19 根历史 + 实时价，与逐 Bar 路径逐位一致
# ---------------------------------------------------------------------------


def test_realtime_ma20_matches_bar_by_bar_path_bit_for_bit(tmp_path):
    closes = [100.0] * 20 + [70.0] * 19 + [72.0]
    bars = make_bars("sz.300010", closes, highs=[200.0] * 40)
    daily_ma20 = sum(bar.close for bar in bars[-20:]) / 20
    realtime_cfg = cfg(l1_above_ma20=True)

    # 快照日 == 末根日线（日线已含当日）：用实时价替换末根，历史取前 19 根。
    metrics = _realtime_l1_metrics(
        bars, 72.0, snapshot_date=AS_OF, cfg=realtime_cfg, week52_high=200.0,
    )
    assert metrics["ma20"] == daily_ma20  # 逐位相等（同一批浮点数、同一累加顺序）

    # 快照日 > 末根日线（日线停在 T-1）：取最近 19 根 + 实时价。
    next_day = (datetime.strptime(AS_OF, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    metrics_next = _realtime_l1_metrics(
        bars, 72.0, snapshot_date=next_day, cfg=realtime_cfg, week52_high=200.0,
    )
    expected_next = (sum(bar.close for bar in bars[-19:]) + 72.0) / 20
    assert metrics_next["ma20"] == expected_next

    # 端到端：快照价=收盘价时实时路径与逐 Bar 路径结论一致（均通过），ma20 数值一致。
    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    store.upsert_rows([UniverseRow(code="sz.300010", board=BOARD_GEM, name="均线样本", ipo_date="")])
    store.upsert_daily("sz.300010", bars)  # 日线序列 = [100]*20 + [70]*19 + [72]
    daily = run_screener(store, None, realtime_cfg)
    assert daily.first.code == "sz.300010"
    market = FakeMarket(quotes={"sz.300010": quote(72.0, 70.0)})
    realtime = run_screener(
        store, market, realtime_cfg, include_realtime=True, snapshot_time=SNAPSHOT_CLOSE,
    )
    assert realtime.first.code == "sz.300010"
    detail = [
        item["detail"] for item in realtime.first.checks
        if item["rule"] == "实时重判" and item["status"] == "pass"
    ]
    assert detail and f"ma20={daily_ma20:.4f}" in detail[0]

    # 实时价跌破 ma20 → 被实时重判剔除。
    falling = FakeMarket(quotes={"sz.300010": quote(69.0, 70.0)})
    dropped = run_screener(
        store, falling, realtime_cfg, include_realtime=True, snapshot_time=SNAPSHOT_CLOSE,
    )
    assert dropped.first is None
    assert dropped.funnel["l1_realtime_dropped"] == 1
    assert "未站上ma20" in dropped.realtime_dropped[0].vetoed_by


# ---------------------------------------------------------------------------
# 4. L3 两段式
# ---------------------------------------------------------------------------


def _l3_store(tmp_path) -> UniverseStore:
    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    add_stock(store, "sz.300020", "容量样本", BOARD_GEM, last=80.0, highs=[200.0] * 40)
    return store


def test_l3_two_phase_intraday_amount(tmp_path):
    store = _l3_store(tmp_path)
    market = FakeMarket(quotes={"sz.300020": quote(80.0, 80.0, amount=1e8)})

    # 09:40（progress≈0.0417）→ 未到 14:30，只判 20 日均额 → 通过。
    early = run_screener(
        store, market, cfg(), include_realtime=True,
        snapshot_time=datetime(2025, 2, 9, 9, 40),
    )
    assert [item.code for item in early.pool] == ["sz.300020"]
    assert early.data_info["l3_mode"] == "avg_only"
    assert early.data_info["session_progress"] == round(session_progress("09:40"), 4)
    early_amount = [item for item in early.first.checks if item["layer"] == "L3"
                    and "当日成交额" in item["rule"]]
    assert early_amount and early_amount[0]["status"] == "unknown"

    # 14:35（progress≈0.8958）→ 折算当日额 1e8/0.8958≈1.12亿 < 5亿 → 否决。
    late = run_screener(
        store, market, cfg(), include_realtime=True,
        snapshot_time=datetime(2025, 2, 9, 14, 35),
    )
    assert late.pool == []
    assert late.funnel["after_l3"] == 0
    assert late.data_info["l3_mode"] == "prorate_after_tail"
    # 显式 session_progress 入参同样生效（0.9 >= 0.875 → 折算）。
    explicit = run_screener(
        store, market, cfg(), include_realtime=True, session_progress=0.9,
    )
    assert explicit.pool == []
    assert explicit.data_info["l3_mode"] == "prorate_after_tail"
    # 折算后足够大 → 通过（1e8/0.8958 不够，改用 5e8 折算后 5.58亿）。
    big = FakeMarket(quotes={"sz.300020": quote(80.0, 80.0, amount=5e8)})
    late_ok = run_screener(
        store, big, cfg(), include_realtime=True,
        snapshot_time=datetime(2025, 2, 9, 14, 35),
    )
    assert [item.code for item in late_ok.pool] == ["sz.300020"]

    # avg_only 模式：14:35 也只判均额 → 通过。
    avg_only = run_screener(
        store, market, cfg(), include_realtime=True,
        snapshot_time=datetime(2025, 2, 9, 14, 35), l3_intraday_mode="avg_only",
    )
    assert [item.code for item in avg_only.pool] == ["sz.300020"]
    assert avg_only.data_info["l3_mode"] == "avg_only"


def test_session_progress_pure_function():
    assert session_progress("09:30") == 0.0
    assert session_progress("10:30") == 0.25
    assert session_progress("11:30") == 0.5
    assert session_progress("13:00") == 0.5
    assert session_progress("14:30") == 0.875
    assert session_progress("15:00") == 1.0
    assert session_progress("09:00") == 0.0  # 早于开盘夹到 0
    assert session_progress("15:30") == 1.0  # 收盘后夹到 1
    assert session_progress(datetime(2025, 2, 9, 10, 30)) == 0.25
    assert session_progress("2025-02-09T14:35:00") == pytest.approx(215 / 240, abs=1e-6)
    assert session_progress("not-a-time") == 0.0


# ---------------------------------------------------------------------------
# 5. 快照过期：不重筛、保留 pending、note 正确
# ---------------------------------------------------------------------------


def test_snapshot_quote_fresh_thresholds():
    now = datetime(2025, 2, 9, 15, 0)
    assert _snapshot_quote_fresh(datetime(2025, 2, 9, 14, 59), now=now) is True
    assert _snapshot_quote_fresh(datetime(2025, 2, 9, 14, 50), now=now) is True  # 10 分钟整
    assert _snapshot_quote_fresh(datetime(2025, 2, 9, 14, 49), now=now) is False  # 11 分钟
    assert _snapshot_quote_fresh(datetime(2025, 2, 8, 15, 0), now=now) is False  # 非今天
    assert _snapshot_quote_fresh("2025-02-09T14:55:00", now=now) is True
    assert _snapshot_quote_fresh(None, now=now) is False


def test_stale_quote_blocks_rescreen_and_keeps_pending(api, tmp_path, monkeypatch):
    from test_screener_api import patch_quotes, seed_live_tick_inputs

    application, client, service = api
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    monkeypatch.setattr(
        application.state.market_service, "fetch_history_bundle",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("offline")),
    )
    today = datetime.now().date()
    yesterday = (today - timedelta(days=1)).isoformat()
    account_id = _pending_account(client, application, pending_date=yesterday)

    stale_bar = _daily_snapshot_bar(datetime.now() - timedelta(minutes=20))
    patch_quotes(monkeypatch, application, stale_bar)
    response = client.post(f"/api/paper/accounts/{account_id}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    rotation_state = response.json()["rotation"]
    assert service.run_calls == []  # 快照过期：不重筛
    assert rotation_state["waiting"] is True
    assert rotation_state["note"] == rotation.NOTE_STALE_QUOTE.format(
        time=stale_bar.timestamp.strftime("%H:%M")
    )
    assert rotation_state["last_attempt_date"] is None
    stored = application.state.storage.get_paper(account_id)
    assert stored["rotation_pending_advance"] is True  # 保留 pending

    # 同一账户快照刷新后（1 分钟前）→ 正常重筛。
    fresh_bar = _daily_snapshot_bar(datetime.now() - timedelta(minutes=1))
    patch_quotes(monkeypatch, application, fresh_bar)
    retry = client.post(f"/api/paper/accounts/{account_id}/live-tick", json={"symbol": "688200"})
    assert retry.status_code == 200, retry.text
    assert len(service.run_calls) == 1
    assert service.run_calls[0]["include_realtime"] is True


def _daily_snapshot_bar(timestamp: datetime):
    return Bar(
        timestamp=timestamp, symbol="sh.688200", open=245.5, high=245.6, low=245.4,
        close=245.5, volume=1_000_000.0, amount=245_500_000.0, timeframe="daily",
        prev_close=240.0, bid=245.45, ask=245.5,
    )


def _pending_account(client, application, *, pending_date: str, last_exit: dict | None = None) -> str:
    """把（单账户模式下唯一的）模拟账户重置为「轮动启用 + 本轮刚清仓」的空仓状态。"""
    from test_screener_api import run_payload

    created = client.post("/api/paper/accounts", json={
        "name": "实时重筛", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    account_id = created.get("id")
    if not account_id:  # 单账户模式：已存在账户 → 复用并整体重置
        account_id = application.state.storage.latest_paper()["id"]
    broker_account = BrokerAccount(
        initial_cash=4_000_000.0, name="实时重筛", account_id=account_id,
    )
    broker_account.auto_strategy = True
    rotation.set_from_run(broker_account, run_payload(), enabled=True, current_symbol="sh.688200")
    broker_account.rotation_pending_advance = True
    broker_account.rotation_pending_date = pending_date
    for key, value in (last_exit or {}).items():
        setattr(broker_account, key, value)
    application.state.storage.save_paper(broker_account.to_dict(include_internal=True))
    return account_id


# ---------------------------------------------------------------------------
# 6. 快照失败 → 回落日线口径 + warning，不抛异常
# ---------------------------------------------------------------------------


def test_realtime_failure_falls_back_to_daily_with_warning(tmp_path):
    import requests

    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    add_stock(store, "sz.300030", "快照失败", BOARD_GEM, last=60.0, amounts=[1e8] * 40)
    market = FakeMarket(error=requests.RequestException("boom"))

    result = run_screener(
        store, market, cfg(), include_realtime=True, snapshot_time=SNAPSHOT_CLOSE,
    )
    assert result.data_info["realtime"] is False
    assert result.data_info["as_of_basis"] == "daily_close"
    assert result.data_info["snapshot_time"] is None
    assert result.data_info["l3_mode"] == "daily"
    assert result.funnel["l1_realtime_dropped"] == 0
    assert any("实时快照拉取失败" in item for item in result.warnings)
    assert result.funnel["after_l3"] == 0  # 回落日线口径：当日/均额不足
    assert result.pool == []


# ---------------------------------------------------------------------------
# 7. 止损当日不重入
# ---------------------------------------------------------------------------


def test_classify_exit_kind_and_blocking_rules():
    assert rotation.classify_exit_kind("止损8%") == "stop"
    assert rotation.classify_exit_kind("持有30日未arm即清(阈值30日)") == "time_stop"
    assert rotation.classify_exit_kind("最大持仓30日强平") == "time_stop"
    assert rotation.classify_exit_kind("整体止盈_永久仓") == "take_profit"
    assert rotation.classify_exit_kind("") == "other"
    assert rotation.classify_exit_kind(None) == "other"

    account = BrokerAccount(initial_cash=4_000_000.0)
    account.last_exit_symbol = "sh.688200"
    account.last_exit_date = "2026-12-26"
    account.last_exit_reason = "止损8%"
    account.last_exit_kind = "stop"

    # stop：当日同标的 → 拦；次日 → 放行；换标的 → 放行。
    assert rotation.blocked_by_stop_reentry(account, today="2026-12-26", current_symbol="sh.688200")
    assert not rotation.blocked_by_stop_reentry(account, today="2026-12-27", current_symbol="sh.688200")
    assert not rotation.blocked_by_stop_reentry(account, today="2026-12-26", current_symbol="sz.300855")
    # 开关关闭 → 放行。
    assert not rotation.blocked_by_stop_reentry(
        account, today="2026-12-26", current_symbol="sh.688200", enabled=False,
    )
    # time_stop 同样拦；take_profit / other 放行。
    account.last_exit_kind = "time_stop"
    assert rotation.blocked_by_stop_reentry(account, today="2026-12-26", current_symbol="sh.688200")
    for kind in ("take_profit", "other"):
        account.last_exit_kind = kind
        assert not rotation.blocked_by_stop_reentry(
            account, today="2026-12-26", current_symbol="sh.688200",
        )


def test_last_exit_fields_serialization_roundtrip():
    account = BrokerAccount(initial_cash=4_000_000.0)
    account.last_exit_symbol = "sh.688200"
    account.last_exit_date = "2026-12-26"
    account.last_exit_reason = "止损8%"
    account.last_exit_kind = "stop"
    payload = account.to_dict(include_internal=True)
    for key in ("last_exit_symbol", "last_exit_date", "last_exit_reason", "last_exit_kind"):
        assert key in payload
    restored = BrokerAccount.from_dict(payload)
    assert restored.last_exit_symbol == "sh.688200"
    assert restored.last_exit_date == "2026-12-26"
    assert restored.last_exit_reason == "止损8%"
    assert restored.last_exit_kind == "stop"
    # 旧 payload 无这 4 个键 → 默认值，不崩。
    legacy = dict(payload)
    for key in ("last_exit_symbol", "last_exit_date", "last_exit_reason", "last_exit_kind"):
        legacy.pop(key)
    old = BrokerAccount.from_dict(legacy)
    assert old.last_exit_symbol is None and old.last_exit_kind == ""


def test_same_day_stop_reentry_blocked_on_live_tick(api, tmp_path, monkeypatch):
    from test_screener_api import patch_quotes, seed_live_tick_inputs, snapshot_bar

    application, client, service = api
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    patch_quotes(monkeypatch, application, snapshot_bar())  # bar.date = 2026-11-12

    # stop / time_stop 当日 → 不重筛、保留 pending、note 正确。
    for kind in ("stop", "time_stop"):
        account_id = _pending_account(
            client, application, pending_date="",
            last_exit={
                "last_exit_symbol": "sh.688200", "last_exit_date": "2026-11-12",
                "last_exit_reason": "止损8%" if kind == "stop" else "最大持仓30日强平",
                "last_exit_kind": kind,
            },
        )
        response = client.post(
            f"/api/paper/accounts/{account_id}/live-tick", json={"symbol": "688200"},
        )
        assert response.status_code == 200, response.text
        state = response.json()["rotation"]
        assert state["note"] == rotation.NOTE_BLOCKED_STOP_REENTRY
        assert state["waiting"] is True
        assert state["last_attempt_date"] is None
        assert application.state.storage.get_paper(account_id)["rotation_pending_advance"] is True
    assert service.run_calls == []

    # take_profit 当日 → 放行（重筛）。
    account_id = _pending_account(
        client, application, pending_date="",
        last_exit={
            "last_exit_symbol": "sh.688200", "last_exit_date": "2026-11-12",
            "last_exit_reason": "整体止盈_永久仓", "last_exit_kind": "take_profit",
        },
    )
    ok = client.post(f"/api/paper/accounts/{account_id}/live-tick", json={"symbol": "688200"})
    assert ok.status_code == 200, ok.text
    assert len(service.run_calls) == 1

    # 次日（last_exit_date = 前一日）→ 放行，同一只可重入（默认 run_payload 的 first 即 sh.688200）。
    next_day_id = _pending_account(
        client, application, pending_date="",
        last_exit={
            "last_exit_symbol": "sh.688200", "last_exit_date": "2026-11-11",
            "last_exit_reason": "止损8%", "last_exit_kind": "stop",
        },
    )
    nxt = client.post(f"/api/paper/accounts/{next_day_id}/live-tick", json={"symbol": "688200"})
    assert nxt.status_code == 200, nxt.text
    assert len(service.run_calls) == 2


def test_apply_bar_records_last_exit_before_reset_round(api):
    application, client, _ = api
    account = client.post("/api/paper/accounts", json={
        "name": "止损落盘", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    stored = application.state.storage.get_paper(account["id"])
    stored["strategy_state"] = {"liquidating": True, "close_reason": "止损8%"}
    application.state.storage.save_paper(stored)

    response = client.post(f"/api/paper/accounts/{account['id']}/ticks", json={
        "symbol": "688200", "timestamp": "2026-11-12T15:00:00",
        "open": 245.0, "high": 246.0, "low": 244.0, "close": 245.0,
        "volume": 100000, "amount": 24_500_000, "prev_close": 240.0,
    })
    assert response.status_code == 200, response.text
    saved = application.state.storage.get_paper(account["id"])
    assert saved["last_exit_symbol"] == "sh.688200"
    assert saved["last_exit_date"] == "2026-11-12"
    assert saved["last_exit_reason"] == "止损8%"
    assert saved["last_exit_kind"] == "stop"
    assert saved["rotation_pending_advance"] is True


# ---------------------------------------------------------------------------
# 8. 回测路径回归：include_realtime=False 输出与改动前逐字节一致
# ---------------------------------------------------------------------------


def _golden_store(tmp_path) -> UniverseStore:
    store = UniverseStore(tmp_path / "u.db")
    open_indices(store)
    add_stock(store, "sh.688200", "华峰测控", BOARD_STAR, last=60.0)
    add_stock(store, "sz.300001", "特锐德", BOARD_GEM, last=90.0)
    add_stock(store, "sz.300002", "退市测试", BOARD_GEM, last=60.0)
    add_stock(store, "sz.300003", "大涨测试", BOARD_GEM, last=60.0, prev_tail=50.0)
    add_stock(store, "sz.300004", "低量测试", BOARD_GEM, last=60.0, amounts=[1e8] * 40)
    add_stock(store, "sz.300005", "小均额", BOARD_GEM, last=60.0,
              amounts=[AMOUNT] * 39 + [1e8])
    return store


def _normalize_payload(payload: dict) -> dict:
    payload = dict(payload)
    payload["id"] = "run_x"
    payload["created_at"] = "ts"
    payload["elapsed_seconds"] = 0.0
    info = dict(payload.get("data_info") or {})
    info["elapsed_seconds"] = 0.0
    info["universe_db"] = "<path>"
    payload["data_info"] = info
    return payload


def test_backtest_path_output_is_byte_identical_to_baseline(tmp_path):
    store = _golden_store(tmp_path)
    result = run_screener(store, None, cfg())
    payload = _normalize_payload(result.to_dict())
    actual = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    expected = json.dumps(
        json.loads(GOLDEN_FILE.read_text(encoding="utf-8")), ensure_ascii=False, sort_keys=True,
    )
    assert actual == expected
    # 非实时路径不得出现任何实时字段（funnel / data_info / 顶层）。
    assert "l1_realtime_dropped" not in payload["funnel"]
    assert "realtime_dropped" not in payload
    for key in ("as_of_basis", "snapshot_time", "session_progress", "l3_mode"):
        assert key not in payload["data_info"]


# ---------------------------------------------------------------------------
# 附：日线陈旧降级为 warning（≤5 交易日仍可选，>5 才拦）
# ---------------------------------------------------------------------------


class _MockStore:
    def __init__(self, latest=None, trade_days=None, raise_on_latest=False):
        self._latest = latest
        self._trade_days = trade_days
        self._raise = raise_on_latest

    def latest_trade_date(self):
        if self._raise:
            raise RuntimeError("boom")
        return self._latest

    def trade_days(self, start, end):
        return self._trade_days(start, end) if self._trade_days else None


def test_daily_lag_tolerates_up_to_five_trading_days():
    # 11-20 → 11-30 区间共 7 个交易日（含端点）→ 落后 6 个交易日 > 5 → 拦。
    week = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25",
            "2026-11-26", "2026-11-27", "2026-11-30"]
    store = _MockStore(latest="2026-11-20", trade_days=lambda s, e: week)
    assert _rotation_data_lag("2026-11-30", store=store, calendar=None) == 6
    assert _rotation_data_fresh("2026-11-30", store=store, calendar=None) is False

    # 落后 3 个交易日 → 仍可选（降级为 warning），fresh=True。
    partial = ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30"]
    store2 = _MockStore(latest="2026-11-25", trade_days=lambda s, e: partial)
    assert _rotation_data_lag("2026-11-30", store=store2, calendar=None) == 3
    assert _rotation_data_fresh("2026-11-30", store=store2, calendar=None) is True
    assert _rotation_data_fresh("2026-11-30", store=_MockStore(latest=None), calendar=None) is False
    assert _rotation_data_fresh(
        "2026-11-30", store=_MockStore(raise_on_latest=True), calendar=None,
    ) is False


def test_strategy_config_new_fields_defaults_and_validation():
    config = StrategyConfig()
    assert config.realtime_rescreen is True
    assert config.block_same_day_stop_reentry is True
    assert config.l3_intraday_mode == "prorate_after_tail"
    with pytest.raises(ValueError):
        StrategyConfig(l3_intraday_mode="bogus")
    parsed = StrategyConfig.from_dict({
        "realtime_rescreen": False, "block_same_day_stop_reentry": False,
        "l3_intraday_mode": "avg_only",
    })
    assert parsed.realtime_rescreen is False
    assert parsed.block_same_day_stop_reentry is False
    assert parsed.l3_intraday_mode == "avg_only"
    assert "realtime_rescreen" in parsed.to_dict()
