"""选股 API + 轮动 v2（清仓后重新选股）API 测试。

外部行情与选股引擎全部用替身：不联网；数据库与数据目录通过 tmp_path +
WB_DATA_DIR/WB_DB_PATH 隔离。
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.broker import BrokerAccount
from app.data import dataset_from_bars, write_bars_csv
from app.domain import Bar, Dataset, Position
from app.main import create_app
from app.rotation import set_from_run as set_rotation_from_run


def make_bars(symbol: str, closes: list[float]) -> list[Bar]:
    start = datetime(2026, 10, 1)
    bars: list[Bar] = []
    previous: float | None = None
    for offset, close in enumerate(closes):
        bars.append(Bar(
            timestamp=start + timedelta(days=offset), symbol=symbol,
            open=close, high=close, low=close, close=close,
            volume=1_000_000.0, amount=close * 1_000_000.0,
            timeframe="daily", prev_close=previous,
        ))
        previous = close
    return bars


def candidate(code: str, name: str, board: str, chg20d: float) -> dict:
    return {
        "code": code, "name": name, "board": board, "close": 245.58,
        "prev_close": 231.2, "as_of": "2026-11-11", "chg20d": chg20d,
        "week52_high": 420.0, "drawdown_52w": 0.415, "day_change": 0.02,
        "amount": 1.46e9, "avg_amount_20d": 9.8e8, "turnover": 0.0295,
        "sessions": 250, "score": chg20d, "checks": [], "vetoed_by": None,
        "deep_checked": True,
    }


HUA_FENG = candidate("sh.688200", "华峰测控", "科创板", -0.3153)
TU_NAN = candidate("sz.300855", "图南股份", "创业板", -0.2812)


def run_payload(run_id: str = "run_0001", gate_open: bool = True) -> dict:
    eligible = [HUA_FENG, TU_NAN] if gate_open else []
    return {
        "id": run_id, "created_at": "2026-11-12T10:00:00", "as_of": "2026-11-11",
        "config": {"chg20_max": -0.15},
        "gate": {
            "boards": {
                "创业板": {"index": "sz.399006", "ret20": -0.1028, "open": True, "date": "2026-11-11"},
                "科创板": {"index": "sh.000688", "ret20": -0.0579, "open": True, "date": "2026-11-11"},
            },
            "open": gate_open,
        },
        "funnel": {"universe": 1900, "after_l0": 1800, "after_l1": 191,
                   "after_l2": 180, "after_l3": 20, "eligible": len(eligible), "deep_checked": 2},
        "pool": [HUA_FENG, TU_NAN], "eligible": eligible,
        "first": HUA_FENG if gate_open else None,
        "warnings": [], "data_info": {"realtime": False}, "elapsed_seconds": 1.25,
    }


def rescreen_payload(
    *, run_id: str, first: dict | None, eligible: list[dict],
    gate_open: bool = True, warnings: list[str] | None = None,
) -> dict:
    payload = run_payload(run_id=run_id, gate_open=gate_open)
    payload.update({
        "eligible": eligible, "pool": eligible, "first": first,
        "warnings": list(warnings or []),
        "gate": {"boards": payload["gate"]["boards"], "open": gate_open},
    })
    return payload


class FakeResult:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def to_dict(self) -> dict:
        return self.payload


class _FakeStore:
    """替身 QuanStore：供数据新鲜度门槛读取。默认最新日期远大于测试 tick 日期（新鲜）。"""

    def __init__(self, latest: str = "2026-11-30", trade_days=None):
        self._latest = latest
        self._trade_days = trade_days

    def latest_trade_date(self):
        return self._latest

    def trade_days(self, start, end):
        if self._trade_days is None:
            return [start, end]
        return self._trade_days(start, end)


class _FakeCalendar:
    """替身 fuyao 交易日历：enabled=False 时门槛跳过日历判定，回落 store/启发式。"""

    def __init__(self, enabled: bool = True, next_day=None):
        self.enabled = enabled
        self._next_day = next_day

    def next_trading_day(self, day):
        return self._next_day(day) if callable(self._next_day) else self._next_day


class FakeScreenerService:
    """只实现 main.py 用到的服务接口，行情/引擎均为替身。"""

    def __init__(self) -> None:
        self.refresh_calls: list[dict] = []
        self.run_calls: list[dict] = []
        self.refresh_error: str | None = None
        self.run_error: Exception | None = None
        self.run_payload: dict = run_payload()
        self.store = _FakeStore()

    def defaults(self) -> dict:
        return {
            "config": {"boards": ["创业板", "科创板"], "chg20_max": -0.15},
            "boards": ["创业板", "科创板"],
            "coverage": {"codes": 0, "rows": 0, "boards": {}},
            "sources": {"baostock": "installed"},
            "notes": ["测试替身"],
        }

    def coverage(self) -> dict:
        return {
            "coverage": {"codes": 12, "rows": 2400, "missing_codes": 0},
            "refresh": {"running": False, "job": {"done": 12, "total": 12}},
        }

    def refresh(self, **kwargs) -> dict:
        if self.refresh_error:
            raise ValueError(self.refresh_error)
        self.refresh_calls.append(kwargs)
        return {"status": "started", "job": {"running": True, "done": 0, "total": 12}}

    def refresh_status(self) -> dict:
        return {
            "running": False, "job": {"done": 12, "total": 12, "errors": []},
            "coverage": {"codes": 12},
        }

    def run(self, *, config=None, as_of=None, include_realtime=False, **kwargs):
        self.run_calls.append({
            "config": config, "as_of": as_of, "include_realtime": include_realtime,
            **kwargs,
        })
        if self.run_error is not None:
            raise self.run_error
        return FakeResult(self.run_payload)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    service = FakeScreenerService()
    application.state.screener_service = service
    return application, TestClient(application), service


def fake_bundle(tmp_path) -> dict:
    """prepare 用替身数据集：只消费元数据，不需要真实 CSV 文件。"""

    def dataset(dataset_id: str, symbol: str, timeframe: str, created_at: str) -> Dataset:
        return Dataset(
            id=dataset_id, name=f"{symbol} 测试数据", symbol=symbol,
            timeframe=timeframe, start="2026-10-01T00:00:00", end="2026-11-11T00:00:00",
            rows=40, source="baostock", is_synthetic=False, created_at=created_at,
            file_path=str(tmp_path / "cache" / f"{dataset_id}.csv"),
        )

    return {
        "daily": dataset("ds_fake_daily", "SYNTH001", "daily", "2099-11-12T09:00:00"),
        "index": dataset("ds_fake_index", "sh.000688", "daily", "2099-11-12T09:00:01"),
        "intraday": None,
    }


def seed_daily(application, tmp_path, symbol: str, closes: list[float]) -> Dataset:
    bars = make_bars(symbol, closes)
    path = tmp_path / "cache" / f"{symbol.replace('.', '_')}_daily.csv"
    write_bars_csv(path, bars)
    dataset = dataset_from_bars(
        bars, f"{symbol} 测试日线", symbol, "daily", "baostock", False, str(path),
    )
    application.state.storage.save_dataset(dataset)
    return dataset


def snapshot_bar(
    symbol: str = "sh.688200", minute: int = 0, close: float = 245.58, hour: int = 10,
) -> Bar:
    return Bar(
        timestamp=datetime(2026, 11, 12, hour, minute), symbol=symbol,
        open=close, high=close, low=close, close=close,
        volume=1_000_000.0, amount=close * 1_000_000.0, timeframe="5m",
        prev_close=240.0, bid=close - 0.05, ask=close,
    )


def patch_quotes(monkeypatch, application, *bars: Bar) -> None:
    """依次返回给定的实时快照 bar。"""
    sequence = list(bars)

    def fake_fetch_quote(symbol):
        bar = sequence.pop(0) if len(sequence) > 1 else sequence[0]
        return {}, bar

    monkeypatch.setattr(application.state.market_service, "fetch_quote", fake_fetch_quote)
    monkeypatch.setattr(
        application.state.market_service, "fetch_tencent_intraday",
        lambda symbol, count=320: ([], {}),
    )


def seed_live_tick_inputs(application, tmp_path, *symbols: str) -> dict[str, Dataset]:
    """live-tick 自动策略分支需要日线 + 指数数据集，全部用本地 CSV 避免联网。"""
    datasets = {
        symbol: seed_daily(application, tmp_path, symbol, [245.0] * 30)
        for symbol in symbols
    }
    seed_daily(application, tmp_path, "sz.399006", [100.0] * 5 + [100.0 - index for index in range(25)])
    return datasets


def prepare_account_with_pending_rotation(application, account_id: str, *, pending: bool = True) -> None:
    """把一个模拟账户落成「轮动已启用、本轮刚清仓」的状态。"""
    stored = application.state.storage.get_paper(account_id)
    account = BrokerAccount.from_dict(stored)
    account.auto_strategy = True
    set_rotation_from_run(account, run_payload(), enabled=True, current_symbol="sh.688200")
    account.rotation_pending_advance = pending
    application.state.storage.save_paper(account.to_dict(include_internal=True))


# ---------------------------------------------------------------------------
# 选股端点
# ---------------------------------------------------------------------------


def test_screener_defaults_and_coverage(api):
    _, client, _ = api
    defaults = client.get("/api/screener/defaults")
    assert defaults.status_code == 200
    assert defaults.json()["boards"] == ["创业板", "科创板"]
    assert defaults.json()["config"]["chg20_max"] == -0.15

    coverage = client.get("/api/screener/coverage")
    assert coverage.status_code == 200
    payload = coverage.json()
    assert payload["coverage"]["codes"] == 12
    assert payload["refresh"]["running"] is False


def test_screener_refresh_starts_conflicts_and_validation(api):
    _, client, service = api
    started = client.post("/api/screener/refresh", json={
        "boards": ["创业板"], "lookback_days": 120, "force": True,
    })
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "started"
    assert service.refresh_calls == [{
        "boards": ["创业板"], "codes": None, "lookback_days": 120, "force": True,
    }]
    status = client.get("/api/screener/refresh")
    assert status.status_code == 200
    assert status.json()["job"]["done"] == 12

    service.refresh_error = "刷新任务已在运行"
    conflict = client.post("/api/screener/refresh", json={})
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "刷新任务已在运行"

    service.refresh_error = "非法代码: XYZ"
    invalid = client.post("/api/screener/refresh", json={"codes": ["XYZ"]})
    assert invalid.status_code == 400
    assert "非法代码" in invalid.json()["detail"]

    assert client.post("/api/screener/refresh", json={"lookback_days": 10}).status_code == 422
    assert client.post("/api/screener/refresh", json={"lookback_days": 2001}).status_code == 422


def test_screener_run_persists_and_lists_runs(api):
    application, client, service = api
    payload = run_payload()
    service.run_payload = payload

    response = client.post("/api/screener/run", json={"as_of": "2026-11-11"})
    assert response.status_code == 200, response.text
    assert response.json()["id"] == "run_0001"
    assert service.run_calls == [{
        "config": None, "as_of": "2026-11-11", "include_realtime": False,
    }]
    storage = application.state.storage
    assert storage.get_screener_run("run_0001") == payload

    runs = client.get("/api/screener/runs").json()
    assert len(runs) == 1
    assert runs[0] == {
        "id": "run_0001", "created_at": "2026-11-12T10:00:00", "as_of": "2026-11-11",
        "gate_open": True, "eligible_count": 2,
        "first": {"code": "sh.688200", "name": "华峰测控", "chg20d": -0.3153},
    }

    detail = client.get("/api/screener/runs/run_0001")
    assert detail.status_code == 200
    assert detail.json()["first"]["code"] == "sh.688200"
    assert client.get("/api/screener/runs/not-exist").status_code == 404

    assert client.delete("/api/screener/runs/run_0001").json() == {"deleted": True}
    assert client.get("/api/screener/runs/run_0001").status_code == 404
    assert client.delete("/api/screener/runs/run_0001").json() == {"deleted": False}


def test_screener_run_passes_config_and_realtime_flags(api):
    _, client, service = api
    response = client.post("/api/screener/run", json={
        "config": {"chg20_max": -0.20, "min_amount": 1e9}, "include_realtime": True,
    })
    assert response.status_code == 200, response.text
    passed = service.run_calls[-1]
    assert passed["config"].to_dict()["chg20_max"] == -0.20
    assert passed["include_realtime"] is True


def test_screener_run_rejects_unknown_config_fields(api):
    _, client, _ = api
    response = client.post("/api/screener/run", json={"config": {"unknown_flag": 1}})
    assert response.status_code == 400
    assert "未知选股参数" in response.json()["detail"]


def test_prepare_requires_existing_run_and_candidate(api):
    application, client, _ = api
    storage = application.state.storage
    assert client.post(
        "/api/screener/runs/missing/prepare", json={"target": "backtest"},
    ).status_code == 404

    storage.save_screener_run(run_payload(gate_open=False))
    no_candidate = client.post(
        "/api/screener/runs/run_0001/prepare", json={"target": "backtest"},
    )
    assert no_candidate.status_code == 400
    assert "没有可用候选标的" in no_candidate.json()["detail"]

    storage.save_screener_run(run_payload())
    unknown = client.post("/api/screener/runs/run_0001/prepare", json={
        "target": "backtest", "candidate_code": "sh.600000",
    })
    assert unknown.status_code == 400
    assert "不在本次选股结果中" in unknown.json()["detail"]


def test_prepare_backtest_saves_datasets_without_account(api, tmp_path, monkeypatch):
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    bundle = fake_bundle(tmp_path)
    monkeypatch.setattr(
        application.state.market_service, "fetch_history_bundle",
        lambda symbol, **kwargs: bundle,
    )

    response = client.post("/api/screener/runs/run_0001/prepare", json={"target": "backtest"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["target"] == "backtest"
    assert payload["candidate"]["code"] == "sh.688200"
    assert payload["datasets"]["daily"]["id"] == "ds_fake_daily"
    assert payload["datasets"]["intraday"] is None
    assert payload["account"] is None
    assert application.state.storage.get_dataset("ds_fake_daily") is not None


def test_prepare_paper_builds_rescreen_rotation_account(api, tmp_path, monkeypatch):
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    bundle = fake_bundle(tmp_path)
    monkeypatch.setattr(
        application.state.market_service, "fetch_history_bundle",
        lambda symbol, **kwargs: bundle,
    )

    created = client.post("/api/screener/runs/run_0001/prepare", json={
        "target": "paper", "auto_strategy": True,
    })
    assert created.status_code == 200, created.text
    payload = created.json()
    account = payload["account"]
    assert payload["target"] == "paper"
    assert account["dataset_id"] == "ds_fake_daily"
    assert account["auto_strategy"] is True
    rotation = account["rotation"]
    assert rotation["mode"] == "rescreen"
    assert rotation["enabled"] is True
    assert rotation["run_id"] == "run_0001"
    assert rotation["last_run_id"] == "run_0001"
    assert rotation["last_attempt_date"] is None
    assert rotation["index"] == 0
    assert rotation["current_symbol"] == "sh.688200"
    assert rotation["note"] == "换票→sh.688200"
    assert [item["symbol"] for item in rotation["pool"]] == ["sh.688200", "sz.300855"]
    assert rotation["last_screen"]["first"]["code"] == "sh.688200"
    assert rotation["last_screen"]["eligible_count"] == 2
    assert rotation["last_screen"]["gate_open"] is True
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_config"] == {"chg20_max": -0.15}

    # 指定候选时序号指向该候选，但配置/快照仍来自同一个 run。
    # 单账户收敛：未传 account_id 时复用已有模拟账户，不再新建第二个同名账户。
    other = client.post("/api/screener/runs/run_0001/prepare", json={
        "target": "paper", "candidate_code": "sz.300855",
    })
    assert other.status_code == 200, other.text
    assert other.json()["account"]["id"] == account["id"]
    assert len(application.state.storage.list_paper()) == 1
    other_rotation = other.json()["account"]["rotation"]
    assert other_rotation["index"] == 1
    assert other_rotation["current_symbol"] == "sz.300855"
    assert other_rotation["note"] == "换票→sz.300855"

    # 显式传入已存在账户时复用其初始资金/名称与账户 id（直接落库模拟存量账户场景）。
    existing_obj = BrokerAccount(initial_cash=123_456, name="旧账户")
    application.state.storage.save_paper(existing_obj.to_dict(include_internal=True))
    existing = {"id": existing_obj.id}
    reused = client.post("/api/screener/runs/run_0001/prepare", json={
        "target": "paper", "account_id": existing["id"], "rotation": False,
    })
    assert reused.status_code == 200, reused.text
    reused_account = reused.json()["account"]
    assert reused_account["id"] == existing["id"]
    assert reused_account["initial_cash"] == 123_456
    assert reused_account["rotation"]["enabled"] is False
    assert reused_account["rotation"]["pool"] == []
    assert reused_account["rotation"]["last_screen"] == {}


# ---------------------------------------------------------------------------
# 轮动端点（v2：记录配置 + 最近筛选快照）
# ---------------------------------------------------------------------------


def test_prepare_new_paper_account_uses_global_fee_config(api, tmp_path, monkeypatch):
    """一键带入新建（无旧账户）时，账户默认费率来自全局费率，而非 StrategyConfig 硬编码默认。

    回归：旧实现 `config=None` → StrategyConfig() 默认（万0.5 / 5元），和全局费率（万0.313 / 1元）
    不一致；修复为 `resolve_config({}, None)` 打底。
    """
    application, client, _ = api
    updated = client.put("/api/fees", json={"commission_rate": 0.313, "min_commission": 1.0})
    assert updated.status_code == 200, updated.text
    assert updated.json()["fees"]["commission_rate"] == pytest.approx(0.313)

    application.state.storage.save_screener_run(run_payload())
    bundle = fake_bundle(tmp_path)
    monkeypatch.setattr(
        application.state.market_service, "fetch_history_bundle",
        lambda symbol, **kwargs: bundle,
    )
    created = client.post("/api/screener/runs/run_0001/prepare", json={
        "target": "paper", "auto_strategy": True,
    })
    assert created.status_code == 200, created.text
    config = created.json()["account"]["config"]
    assert config["commission_rate"] == pytest.approx(0.0000313)
    assert config["min_commission"] == 1.0


def test_set_rotation_from_run_records_config_snapshot_and_toggle(api):
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    account = client.post("/api/paper/accounts", json={
        "name": "轮动账户", "initial_cash": 100_000,
    }).json()

    enabled = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True, "run_id": "run_0001",
    })
    assert enabled.status_code == 200, enabled.text
    rotation = enabled.json()["rotation"]
    assert rotation["mode"] == "rescreen"
    assert rotation["enabled"] is True
    assert rotation["run_id"] == "run_0001"
    assert rotation["last_run_id"] == "run_0001"
    assert rotation["last_attempt_date"] is None
    assert rotation["index"] == 0
    assert rotation["current_symbol"] == "sh.688200"
    assert [item["symbol"] for item in rotation["pool"]] == ["sh.688200", "sz.300855"]
    assert rotation["last_screen"]["run_id"] == "run_0001"
    assert rotation["last_screen"]["first"]["code"] == "sh.688200"
    assert rotation["last_screen"]["as_of"] == "2026-11-11"
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_config"] == {"chg20_max": -0.15}
    assert stored["rotation_pending_advance"] is False

    # 仅关闭开关：保留配置和最近一次筛选快照。
    disabled = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={"enabled": False})
    assert disabled.status_code == 200
    disabled_rotation = disabled.json()["rotation"]
    assert disabled_rotation["enabled"] is False
    assert disabled_rotation["last_run_id"] == "run_0001"
    assert disabled_rotation["last_screen"]["first"]["code"] == "sh.688200"
    assert disabled_rotation["index"] == 0

    # 重新开启（不带 run）：快照仍在。
    reenabled = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={"enabled": True})
    assert reenabled.json()["rotation"]["enabled"] is True
    assert reenabled.json()["rotation"]["last_run_id"] == "run_0001"


def test_reset_keeps_rotation_config_and_snapshot_but_resets_state(api):
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    account = client.post("/api/paper/accounts", json={
        "name": "重置轮动", "initial_cash": 100_000,
    }).json()
    client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True, "run_id": "run_0001",
    })

    reset = client.post(f"/api/paper/accounts/{account['id']}/reset")
    assert reset.status_code == 200
    rotation = reset.json()["rotation"]
    assert rotation["enabled"] is True
    assert rotation["run_id"] == "run_0001"
    assert [item["symbol"] for item in rotation["pool"]] == ["sh.688200", "sz.300855"]
    assert rotation["last_run_id"] == "run_0001"
    assert rotation["last_screen"]["first"]["code"] == "sh.688200"
    assert rotation["index"] == -1
    assert rotation["current_symbol"] is None
    assert rotation["waiting"] is False
    assert rotation["note"] == ""
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_config"] == {"chg20_max": -0.15}
    assert stored["rotation_pending_advance"] is False


def test_set_rotation_manual_pool_and_error_paths(api):
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    account = client.post("/api/paper/accounts", json={
        "name": "手工池", "initial_cash": 100_000,
    }).json()

    manual = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True,
        "pool": [{"code": "688200", "name": "华峰测控", "board": "科创板"}],
    })
    assert manual.status_code == 200, manual.text
    manual_rotation = manual.json()["rotation"]
    assert manual_rotation["pool"][0]["symbol"] == "sh.688200"
    assert manual_rotation["index"] == -1
    assert manual_rotation["current_symbol"] is None

    missing = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True, "run_id": "missing-run",
    })
    assert missing.status_code == 404

    bad_pool = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True, "pool": [{"name": "缺代码"}],
    })
    assert bad_pool.status_code == 400


# ---------------------------------------------------------------------------
# live-tick 轮动 v2 接线
# ---------------------------------------------------------------------------


def test_live_tick_rescreens_and_switches_to_new_first(api, tmp_path, monkeypatch):
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "轮动实盘", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    datasets = seed_live_tick_inputs(application, tmp_path, "sh.688200", "sz.300855")
    # 清仓后重筛：最新第一名换成 sz.300855。
    service.run_payload = rescreen_payload(
        run_id="run_rescreen_switch", first=TU_NAN, eligible=[TU_NAN, HUA_FENG],
    )
    patch_quotes(monkeypatch, application, snapshot_bar())

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    assert len(service.run_calls) == 1
    call = service.run_calls[0]
    assert call["include_realtime"] is True  # PR1：重筛改实时口径（受 config.realtime_rescreen 控制）
    assert call["config"].to_dict()["chg20_max"] == -0.15

    state = response.json()
    rotation = state["rotation"]
    assert rotation["mode"] == "rescreen"
    assert rotation["current_symbol"] == "sz.300855"
    assert rotation["index"] == 0
    assert rotation["waiting"] is False
    assert rotation["note"] == "换票→sz.300855（重新选股）"
    assert rotation["last_run_id"] == "run_rescreen_switch"
    assert rotation["last_attempt_date"] == "2026-11-12"
    assert rotation["last_screen"]["first"]["code"] == "sz.300855"
    assert rotation["last_screen"]["eligible_count"] == 2
    assert state["dataset_id"] == datasets["sz.300855"].id
    stored = application.state.storage.get_paper(account["id"])
    assert stored["strategy_state"] == {}
    assert stored["sequence_index"] == 0
    assert stored["last_daily_signal_date"] is None
    assert stored["armed_state"] == "OFF"
    assert stored["rotation_pending_advance"] is False
    # 重筛结果已落库，可被 /api/screener/runs 回看。
    assert application.state.storage.get_screener_run("run_rescreen_switch") is not None


def test_live_tick_rescreen_same_first_does_not_switch(api, tmp_path, monkeypatch):
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "同标的重筛", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    service.run_payload = rescreen_payload(
        run_id="run_rescreen_same", first=HUA_FENG, eligible=[HUA_FENG, TU_NAN],
    )
    patch_quotes(monkeypatch, application, snapshot_bar())

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    state = response.json()
    rotation = state["rotation"]
    assert rotation["current_symbol"] == "sh.688200"
    assert rotation["waiting"] is False
    assert rotation["note"] == "重新建仓→sh.688200（清仓后重新选股仍为该标的）"
    assert rotation["last_run_id"] == "run_rescreen_same"
    assert state["dataset_id"] is None  # 不换票，账户数据集保持原样（本来未绑定）
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_pending_advance"] is False


def test_live_tick_l0_closed_waits_and_rescreens_once_per_day(api, tmp_path, monkeypatch):
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "L0关门", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    service.run_payload = rescreen_payload(
        run_id="run_l0_closed", first=None, eligible=[], gate_open=False,
    )
    patch_quotes(monkeypatch, application, snapshot_bar(minute=0), snapshot_bar(minute=5))

    first = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert first.status_code == 200, first.text
    rotation = first.json()["rotation"]
    assert rotation["waiting"] is True
    assert rotation["note"] == "L0 大盘门关闭，空仓等待"
    assert rotation["last_run_id"] == "run_l0_closed"
    assert rotation["last_attempt_date"] == "2026-11-12"

    # 同一交易日第二次 tick：不再重筛，pending 保留等次日。
    second = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert second.status_code == 200, second.text
    assert len(service.run_calls) == 1
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_pending_advance"] is True
    assert stored["rotation"]["waiting"] is True


def test_live_tick_stale_data_waits_and_keeps_pending(api, tmp_path, monkeypatch):
    """行情数据陈旧（落后 ≥2 个交易日）时：不选股、保留 pending、返回「等待」、
    且不计入当天已尝试（数据更新后同一天可重试）。"""
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "数据陈旧", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    # 最新行情 2026-11-01，tick 日期 2026-11-12 → 落后远超 1 个交易日。
    service.store = _FakeStore(latest="2026-11-01", trade_days=lambda start, end: None)
    monkeypatch.setattr(
        application.state, "fuyao_calendar", _FakeCalendar(enabled=False),
    )
    patch_quotes(monkeypatch, application, snapshot_bar())

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    assert service.run_calls == []  # 不选股
    rotation = response.json()["rotation"]
    assert rotation["waiting"] is True
    assert "未更新" in rotation["note"]
    assert rotation["last_attempt_date"] is None  # 不计入当天已尝试
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_pending_advance"] is True  # 保留，数据更新后重试


def test_live_tick_non_current_symbol_does_not_rescreen(api, tmp_path, monkeypatch):
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "非当前标的", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    seed_live_tick_inputs(application, tmp_path, "sh.688200", "sz.300855")
    patch_quotes(monkeypatch, application, snapshot_bar(symbol="sz.300855", close=40.0))

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "300855"})
    assert response.status_code == 200, response.text
    assert service.run_calls == []
    rotation = response.json()["rotation"]
    assert rotation["current_symbol"] == "sh.688200"
    assert rotation["last_attempt_date"] is None


def test_live_tick_tail_entry_fills_first_position(api, tmp_path, monkeypatch):
    """尾盘首仓接线：14:30–14:50 的已收盘 5 分钟 K 发 NEXT_BAR 市价单，下一 tick 成交。"""
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "尾盘首仓", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    intraday = [
        Bar(timestamp=datetime(2026, 11, 12, 14, 35), symbol="sh.688200",
            open=245.5, high=245.6, low=245.4, close=245.5,
            volume=10_000.0, amount=2_455_000.0, timeframe="5m", prev_close=240.0),
        Bar(timestamp=datetime(2026, 11, 12, 14, 40), symbol="sh.688200",
            open=245.5, high=245.7, low=245.5, close=245.6,
            volume=10_000.0, amount=2_456_000.0, timeframe="5m", prev_close=240.0),
    ]
    patch_quotes(
        monkeypatch, application,
        snapshot_bar(hour=14, minute=40), snapshot_bar(hour=14, minute=45),
    )
    monkeypatch.setattr(
        application.state.market_service, "fetch_tencent_intraday",
        lambda symbol, count=320: (list(intraday), {}),
    )

    first = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert first.status_code == 200, first.text
    state = first.json()
    assert "orders" not in state and state["orders_total"] == 1
    orders = client.get(f"/api/paper/accounts/{account['id']}/orders").json()["items"]
    entries = [order for order in orders if order["reason"] == "尾盘首笔"]
    assert len(entries) == 1
    assert entries[0]["execution_mode"] == "NEXT_BAR"
    assert entries[0]["status"] == "PENDING"
    assert not [position for position in state["positions"] if position["total_qty"] > 0]

    second = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert second.status_code == 200, second.text
    filled = second.json()
    assert "trades" not in filled and filled["trades_total"] == 1
    trades = client.get(f"/api/paper/accounts/{account['id']}/trades").json()["items"]
    assert len(trades) == 1
    assert trades[0]["side"] == "BUY"
    position = next(item for item in filled["positions"] if item["total_qty"] > 0)
    # 科创板 step=1：10万 / 245.58 = 407 股（板块感知取整，非旧版 100 股整手）
    assert position["permanent_qty"] == 407
    stored = application.state.storage.get_paper(account["id"])
    assert stored["strategy_state"]["entry_submitted_date"] == "2026-11-12"
    assert stored["sequence_index"] == 1


# ---------------------------------------------------------------------------
# 后端定时器（替代前端 5 分钟定时器）
# ---------------------------------------------------------------------------


def _today_quote(
    minute: int = 35, hour: int = 14, close: float = 245.58, symbol: str = "sh.688200",
) -> Bar:
    now = datetime.now()
    return Bar(
        timestamp=now.replace(hour=hour, minute=minute, second=0, microsecond=0),
        symbol=symbol, open=close, high=close, low=close, close=close,
        volume=1_000_000.0, amount=close * 1_000_000.0, timeframe="5m",
        prev_close=240.0, bid=close - 0.05, ask=close,
    )


def test_paper_scheduler_disabled_in_tests(api):
    _, client, _ = api
    payload = client.get("/api/paper/scheduler").json()
    assert payload["enabled"] is False
    assert payload["running"] is False
    assert payload["interval_seconds"] == 300
    assert payload["trading"]["today"] == datetime.now().date().isoformat()


def test_trading_session_prefers_fuyao_calendar(api, monkeypatch):
    """配置了 fuyao 日历时，交易日判定优先走它（含未来交易日/节假日）。"""
    application, client, _ = api
    provider = application.state.fuyao_calendar
    monkeypatch.setattr(provider, "api_key", "sk-test")
    monkeypatch.setattr(provider, "_days", None)
    monkeypatch.setattr(provider, "_day_set", None)
    today = datetime.now().date().isoformat()
    next_day = (datetime.now().date() + timedelta(days=3)).isoformat()
    monkeypatch.setattr(provider, "_fetch", lambda: [today, next_day])

    payload = client.get("/api/trading/session").json()
    assert payload["source"] == "fuyao_calendar"
    assert payload["is_trading_day"] is True
    assert payload["next_trading_day"] == next_day


def test_trading_session_endpoint_weekday_fallback(api):
    """未接入 quan 日历时回落工作日启发式，并给出下一个交易日。"""
    _, client, _ = api
    payload = client.get("/api/trading/session").json()
    today = datetime.now().date()
    assert payload["today"] == today.isoformat()
    assert payload["source"] == "weekday_fallback"
    assert payload["is_trading_day"] == (today.weekday() < 5)
    next_day = datetime.strptime(payload["next_trading_day"], "%Y-%m-%d").date()
    assert next_day > today
    assert next_day.weekday() < 5
    assert "in_session" in payload


def test_scheduler_run_once_drives_auto_account(api, tmp_path, monkeypatch):
    application, client, service = api
    datasets = seed_live_tick_inputs(application, tmp_path, "sh.688200")
    account = client.post("/api/paper/accounts", json={
        "name": "定时账户", "initial_cash": 4_000_000, "auto_strategy": True,
        "dataset_id": datasets["sh.688200"].id,
    }).json()
    quote = _today_quote()
    intraday = [_today_quote(minute=30)]
    monkeypatch.setattr(application.state.market_service, "fetch_quote", lambda symbol: ({}, quote))
    monkeypatch.setattr(
        application.state.market_service, "fetch_tencent_intraday",
        lambda symbol, count=320: (intraday, {}),
    )
    # 日线落后于当日的刷新走网络；用异常让它静默降级，保证测试不联网。
    monkeypatch.setattr(
        application.state.market_service, "fetch_history_bundle",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("offline")),
    )

    result = client.post("/api/paper/scheduler/run").json()
    assert any(account["id"] in item for item in result["ticked"]), result
    stored = application.state.storage.get_paper(account["id"])
    assert stored["strategy_state"]["entry_submitted_date"] == datetime.now().date().isoformat()

    # 休市/节假日腾讯返回上一交易日快照 → 定时器必须跳过，不推进账户。
    stale = _today_quote()
    stale.timestamp = stale.timestamp.replace(year=2026, month=11, day=12)
    monkeypatch.setattr(application.state.market_service, "fetch_quote", lambda symbol: ({}, stale))
    result = client.post("/api/paper/scheduler/run").json()
    assert any(item.endswith("not-today") for item in result["skipped"]), result
    assert "ticked" in result and result["ticked"] == []


def test_stale_daily_dataset_refreshed_once_per_day(api, tmp_path, monkeypatch):
    """日线数据集落后于当日时，每个标的每天只刷新一次（session_index 依赖它推进）。"""
    application, client, service = api
    datasets = seed_live_tick_inputs(application, tmp_path, "sh.688200")
    stored = {item.symbol: item for item in application.state.storage.list_datasets()}
    account = client.post("/api/paper/accounts", json={
        "name": "刷新账户", "initial_cash": 4_000_000, "auto_strategy": True,
        "dataset_id": datasets["sh.688200"].id,
    }).json()
    calls: list[str] = []

    def fake_bundle(symbol, start_date=None, end_date=None, include_intraday=True):
        calls.append(symbol)
        return {"daily": stored["sh.688200"], "index": stored["sz.399006"]}

    monkeypatch.setattr(application.state.market_service, "fetch_history_bundle", fake_bundle)
    monkeypatch.setattr(
        application.state.market_service, "fetch_quote",
        lambda symbol: ({}, _today_quote()),
    )
    monkeypatch.setattr(
        application.state.market_service, "fetch_tencent_intraday",
        lambda symbol, count=320: ([], {}),
    )

    client.post("/api/paper/scheduler/run")
    client.post("/api/paper/scheduler/run")
    assert calls == ["sh.688200"], calls


def test_fresh_rotation_account_does_not_rescreen_before_first_round(api, tmp_path, monkeypatch):
    """新带入的轮动账户虽然空仓，但 pending=False，不能还没建仓就重新选股。"""
    application, client, service = api
    application.state.storage.save_screener_run(run_payload())
    account = client.post("/api/paper/accounts", json={
        "name": "新轮动账户", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    stored = application.state.storage.get_paper(account["id"])
    broker_account = BrokerAccount.from_dict(stored)
    broker_account.auto_strategy = True
    set_rotation_from_run(broker_account, run_payload(), enabled=True)
    application.state.storage.save_paper(broker_account.to_dict(include_internal=True))
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    patch_quotes(monkeypatch, application, snapshot_bar())

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    assert service.run_calls == []
    rotation = response.json()["rotation"]
    assert rotation["index"] == 0
    assert rotation["current_symbol"] == "sh.688200"
    assert rotation["waiting"] is False


def test_live_tick_rescreen_failure_keeps_account_usable(api, tmp_path, monkeypatch):
    application, client, service = api
    account = client.post("/api/paper/accounts", json={
        "name": "重筛失败", "initial_cash": 4_000_000, "auto_strategy": True,
    }).json()
    prepare_account_with_pending_rotation(application, account["id"])
    seed_live_tick_inputs(application, tmp_path, "sh.688200")
    service.run_error = RuntimeError("选股引擎暂不可用")
    patch_quotes(monkeypatch, application, snapshot_bar())

    response = client.post(f"/api/paper/accounts/{account['id']}/live-tick", json={"symbol": "688200"})
    assert response.status_code == 200, response.text
    rotation = response.json()["rotation"]
    assert rotation["waiting"] is True
    assert "重新选股失败" in rotation["note"]
    assert rotation["current_symbol"] == "sh.688200"
    stored = application.state.storage.get_paper(account["id"])
    assert stored["rotation_pending_advance"] is True
    assert stored["rotation_last_attempt_date"] == "2026-11-12"


def test_rotation_targets_held_symbol_when_enabled_from_run(api):
    """账户已持有标的（≠ 选股 first）时启用轮动，当前轮动标的需要指向持仓，
    否则该持仓清仓后的 tick 永远不会触发重筛。"""
    application, client, _ = api
    application.state.storage.save_screener_run(run_payload())
    account = client.post("/api/paper/accounts", json={
        "name": "持仓中启用轮动", "initial_cash": 4_000_000,
    }).json()

    # 直接落一个 sz.300855 持仓（run_payload 的 first 是 sh.688200）。
    stored = application.state.storage.get_paper(account["id"])
    broker_account = BrokerAccount.from_dict(stored)
    broker_account.positions["sz.300855"] = Position(
        symbol="sz.300855", permanent_qty=100, permanent_cost=40.0 * 100,
        last_price=40.0,
    )
    application.state.storage.save_paper(broker_account.to_dict(include_internal=True))

    response = client.post(f"/api/paper/accounts/{account['id']}/rotation", json={
        "enabled": True, "run_id": "run_0001",
    })
    assert response.status_code == 200, response.text
    rotation = response.json()["rotation"]
    assert rotation["current_symbol"] == "sz.300855"
    assert rotation["pool"][rotation["index"]]["symbol"] == "sz.300855"
    assert rotation["last_run_id"] == "run_0001"
    assert rotation["last_screen"]["first"]["code"] == "sh.688200"
