# -*- coding: utf-8 -*-
"""单账户模式（v4.4.0）契约测试。

背景：此前模拟盘页只显示 ``latest_paper()``（updated_at 最新）一个账户，但选股页「一键带入」
每次不传 ``account_id`` 都会新建一个同名隐藏账户，后端定时器并发驱动它们并往同一个飞书群推卡片，
造成「飞书推 A 标的、页面显示 B 持仓」。

本文件守住四件事：
1. ``POST /api/paper/accounts`` 在已有账户时返回 409，拒绝创建第二个模拟账户；
2. ``prepare(target='paper')`` 未传 ``account_id`` 也复用已有唯一账户，保留其名称/初始资金/配置快照；
3. 复用重建前必须清空旧委托/成交账本与净值快照：旧 ``O00000001``/``F00000001`` 不被
   ``INSERT OR IGNORE`` 吞掉，旧净值/轮次/持仓全部归零；
4. 飞书卡片「账户」字段包含名称与账户 id 前 8 位短码。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app.notifier as notifier_module
from app.broker import BrokerAccount
from app.data import dataset_from_bars, write_bars_csv
from app.domain import Bar, OrderRequest, StrategyConfig
from app.main import create_app
from app.notifier import FeishuNotifier
from app.storage import SQLiteStorage

SYMBOL_A = "sh.688200"
SYMBOL_B = "sz.300855"


def _bars(symbol: str, closes: list[float]) -> list[Bar]:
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


def _candidate(code: str, name: str, board: str) -> dict:
    return {
        "code": code, "name": name, "board": board, "close": 245.58,
        "prev_close": 231.2, "as_of": "2026-11-11", "chg20d": -0.31,
        "checks": [], "vetoed_by": None, "deep_checked": True,
    }


def _run_payload(run_id: str = "run_single_1") -> dict:
    a = _candidate(SYMBOL_A, "华峰测控", "科创板")
    b = _candidate(SYMBOL_B, "图南股份", "创业板")
    return {
        "id": run_id, "created_at": "2026-11-12T10:00:00", "as_of": "2026-11-11",
        "config": {"chg20_max": -0.15},
        "gate": {"boards": {}, "open": True},
        "funnel": {"universe": 1900, "after_l0": 1800, "after_l1": 191,
                   "after_l2": 180, "after_l3": 20, "eligible": 2, "deep_checked": 2},
        "pool": [a, b], "eligible": [a, b], "first": a,
        "warnings": [], "data_info": {"realtime": False}, "elapsed_seconds": 0.1,
    }


def _fake_bundle(tmp_path) -> dict:
    def dataset(dataset_id: str, symbol: str) -> object:
        return dataset_from_bars(
            _bars(symbol, [100.0] * 40), f"{symbol} 日线", symbol, "daily",
            "baostock", False, str(tmp_path / "cache" / f"{dataset_id}.csv"),
        )

    return {
        "daily": dataset("ds_single_daily", SYMBOL_B),
        "index": dataset("ds_single_index", "sz.399006"),
        "intraday": None,
    }


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("WB_SCHEDULER", "0")  # 关掉后台定时线程，测试手动推进
    app = create_app()
    app.state.storage.save_screener_run(_run_payload())
    bundle = _fake_bundle(tmp_path)
    monkeypatch.setattr(
        app.state.market_service, "fetch_history_bundle", lambda symbol, **kwargs: bundle,
    )
    return app


@pytest.fixture
def client(application) -> TestClient:
    return TestClient(application)


def _count_rows(storage: SQLiteStorage, table: str, account_id: str) -> int:
    with storage._connect() as connection:
        row = connection.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE account_id=?", (account_id,),
        ).fetchone()
    return int(row["n"])


def _fill_once(account: BrokerAccount, *, date: str, symbol: str, side: str,
               quantity: int, price: float):
    account.new_day(date)
    order = account.submit(OrderRequest(
        symbol=symbol, side=side, quantity=quantity, purpose="PERMANENT",
        execution_mode="NEXT_BAR", order_type="MARKET", reason="单账户测试委托",
    ), f"{date}T14:00:00")
    assert order.status == "PENDING", order.message
    bar = Bar(
        timestamp=datetime.fromisoformat(f"{date}T15:00:00"), symbol=symbol,
        open=price, high=price, low=price, close=price,
        volume=10_000_000.0, amount=price * 10_000_000.0, prev_close=price,
    )
    fills = account.process_bar(bar)
    assert len(fills) == 1, [f.to_dict() for f in fills]
    return order, fills[0]


# ---------------------------------------------------------------------------
# 1. 创建账户守卫
# ---------------------------------------------------------------------------


def test_post_accounts_rejects_second_account_with_409(application, client):
    first = client.post("/api/paper/accounts", json={
        "name": "唯一主账户", "initial_cash": 4_000_000,
    })
    assert first.status_code == 200, first.text
    first_id = first.json()["id"]

    second = client.post("/api/paper/accounts", json={
        "name": "第二个账户", "initial_cash": 1_000_000,
    })
    assert second.status_code == 409
    assert "单账户模式" in second.json()["detail"]
    assert "唯一主账户" in second.json()["detail"]

    states = application.state.storage.list_paper()
    assert len(states) == 1
    assert states[0]["id"] == first_id
    assert states[0]["initial_cash"] == 4_000_000


def test_current_account_auto_create_also_triggers_guard(client, application):
    current = client.get("/api/paper/accounts/current")
    assert current.status_code == 200
    # current 在空库时会自动建默认账户；随后手动 POST 建第二个应被拒。
    response = client.post("/api/paper/accounts", json={"name": "后建", "initial_cash": 100_000})
    assert response.status_code == 409
    assert len(application.state.storage.list_paper()) == 1


# ---------------------------------------------------------------------------
# 2. 一键带入复用账户 + 清干净旧账本/净值（核心回归）
# ---------------------------------------------------------------------------


def test_prepare_without_account_id_reuses_and_clears_history(application, client):
    storage = application.state.storage
    created = client.post("/api/paper/accounts", json={
        "name": "现有模拟账户", "initial_cash": 1_234_567, "config": {"t_target_net_spread": 0.0234},
    })
    assert created.status_code == 200, created.text
    account_id = created.json()["id"]

    # 造旧历史：两轮一闭一开（3 单 3 成交）+ 2 条净值快照，单号占住 O00000001..3 / F00000001..3。
    account = BrokerAccount.from_dict(storage.get_paper(account_id))
    _fill_once(account, date="2026-11-09", symbol=SYMBOL_A, side="BUY", quantity=1000, price=10.0)
    _fill_once(account, date="2026-11-10", symbol=SYMBOL_A, side="SELL", quantity=1000, price=12.0)
    _fill_once(account, date="2026-11-11", symbol=SYMBOL_A, side="BUY", quantity=800, price=20.0)
    account.mark(SYMBOL_A, 20.0)
    storage.save_paper(account.to_dict(include_internal=True))
    for day in ("2026-11-09", "2026-11-10", "2026-11-11"):
        storage.save_paper_equity(
            account_id, {"date": day, "ts": f"{day}T15:00:00", "equity": 1_240_000.0},
            source="live",
        )

    assert _count_rows(storage, "paper_orders", account_id) == 3
    assert _count_rows(storage, "paper_trades", account_id) == 3
    assert _count_rows(storage, "paper_equity", account_id) == 3

    # 不传 account_id（与修复前的旧前端调用完全一致）：必须复用现有账户而不是新建。
    response = client.post("/api/screener/runs/run_single_1/prepare", json={
        "target": "paper", "candidate_code": SYMBOL_B, "auto_strategy": True, "rotation": True,
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    new_state = payload["account"]
    assert new_state["id"] == account_id
    assert new_state["name"] == "现有模拟账户"
    assert new_state["initial_cash"] == 1_234_567
    assert len(storage.list_paper()) == 1

    # 保留配置快照（含策略参数与费率），开启轮动指向新候选。
    stored = storage.get_paper(account_id)
    assert stored["config"]["t_target_net_spread"] == pytest.approx(0.0234)
    assert new_state["auto_strategy"] is True
    assert new_state["rotation"]["enabled"] is True
    assert new_state["rotation"]["current_symbol"] == SYMBOL_B
    assert new_state["dataset_id"] is not None

    # 旧持仓、委托、成交、轮次、净值全部清空。
    assert _count_rows(storage, "paper_orders", account_id) == 0
    assert _count_rows(storage, "paper_trades", account_id) == 0
    assert _count_rows(storage, "paper_equity", account_id) == 0
    assert client.get(f"/api/paper/accounts/{account_id}/orders").json()["total"] == 0
    assert client.get(f"/api/paper/accounts/{account_id}/trades").json()["total"] == 0
    assert client.get(f"/api/paper/accounts/{account_id}/rounds").json()["total"] == 0
    equity_resp = client.get(f"/api/paper/accounts/{account_id}/equity").json()
    assert equity_resp["items"] == [] and equity_resp["count"] == 0
    assert sum(p["total_qty"] for p in new_state["positions"]) == 0
    assert new_state["cash"] == pytest.approx(1_234_567)

    # 关键回归：重建后首单/首成交（同号 O00000001 / F00000001）必须能正常落库查到。
    rebuilt = BrokerAccount.from_dict(storage.get_paper(account_id))
    order, fill = _fill_once(
        rebuilt, date="2026-11-12", symbol=SYMBOL_B, side="BUY", quantity=500, price=30.0,
    )
    assert order.id == "O00000001" and fill.id == "F00000001"
    storage.save_paper(rebuilt.to_dict(include_internal=True))

    orders_page = client.get(f"/api/paper/accounts/{account_id}/orders").json()
    trades_page = client.get(f"/api/paper/accounts/{account_id}/trades").json()
    assert orders_page["total"] == 1
    assert orders_page["items"][0]["id"] == "O00000001"
    assert orders_page["items"][0]["symbol"] == SYMBOL_B
    assert trades_page["total"] == 1
    assert trades_page["items"][0]["id"] == "F00000001"


def test_prepare_explicit_account_id_and_backtest_target(application, client):
    storage = application.state.storage
    created = client.post("/api/paper/accounts", json={
        "name": "目标账户", "initial_cash": 2_000_000,
    }).json()
    account_id = created["id"]
    account = BrokerAccount.from_dict(storage.get_paper(account_id))
    _fill_once(account, date="2026-11-10", symbol=SYMBOL_A, side="BUY", quantity=500, price=10.0)
    storage.save_paper(account.to_dict(include_internal=True))
    assert _count_rows(storage, "paper_trades", account_id) == 1

    # target='backtest' 只准备数据集，绝不碰已有模拟账户。
    bt = client.post("/api/screener/runs/run_single_1/prepare", json={
        "target": "backtest", "candidate_code": SYMBOL_A,
    })
    assert bt.status_code == 200, bt.text
    assert bt.json()["account"] is None
    assert _count_rows(storage, "paper_trades", account_id) == 1

    # 显式 account_id + rotation=False：复用并清账本、关闭轮动。
    reused = client.post("/api/screener/runs/run_single_1/prepare", json={
        "target": "paper", "account_id": account_id, "candidate_code": SYMBOL_B,
        "rotation": False, "auto_strategy": False,
    })
    assert reused.status_code == 200, reused.text
    state = reused.json()["account"]
    assert state["id"] == account_id
    assert state["auto_strategy"] is False
    assert state["rotation"]["enabled"] is False
    assert _count_rows(storage, "paper_trades", account_id) == 0

    # 传入不存在的 account_id 仍报 404，且不清任何现有账户数据。
    missing = client.post("/api/screener/runs/run_single_1/prepare", json={
        "target": "paper", "account_id": "no-such-account",
    })
    assert missing.status_code == 404
    assert len(storage.list_paper()) == 1


# ---------------------------------------------------------------------------
# 3. 飞书卡片带账户短码
# ---------------------------------------------------------------------------


def test_feishu_cards_show_account_name_and_short_id(tmp_path, monkeypatch):
    storage = SQLiteStorage(tmp_path / "feishu.db")
    posted = []

    class _Resp:
        ok = True
        status_code = 200

        def json(self):
            return {"code": 0, "msg": "success"}

    monkeypatch.setattr(
        notifier_module.requests, "post",
        lambda url, json=None, timeout=None: posted.append({"json": json}) or _Resp(),
    )
    notifier = FeishuNotifier(storage, default_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test-id")
    account = BrokerAccount(
        initial_cash=4_000_000, name="选股带入模拟盘",
        account_id="aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb",
    )
    _, fill = _fill_once(account, date="2026-11-12", symbol=SYMBOL_A, side="BUY", quantity=200, price=200.0)
    order, _ = _fill_once(account, date="2026-11-13", symbol=SYMBOL_B, side="BUY", quantity=100, price=30.0)

    assert notifier.notify_fill(account, fill, "测试成交").get("ok") is True
    assert notifier.notify_signal(account, order, "测试信号").get("ok") is True
    assert len(posted) == 2
    for item in posted:
        text = json.dumps(item["json"], ensure_ascii=False)
        assert "选股带入模拟盘" in text
        assert "aaaaaaaa" in text  # account_id 前 8 位
