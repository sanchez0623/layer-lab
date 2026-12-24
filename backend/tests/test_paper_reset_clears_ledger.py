"""P0 回归：模拟盘「重置虚拟账户」必须清空追加式交易账本（订单/成交/轮次）。

背景（reset 语义，用户已确认口径）：
- reset = 该账户重开：订单、成交、轮次（含 R001/R002 这类已结束轮次）、逐日净值全部
  清空，只保留账户名/配置/初始资金/自动策略开关/轮次选股配置等「设置类」字段；
- 订单/成交不在 ``paper_accounts.payload`` 里，而是追加式落在 ``paper_orders`` /
  ``paper_trades``（读取端 get_paper/list_paper/latest_paper 会 merge 回账户）；
- 轮次没有独立表，由成交流水读时重建（``paper_analytics.paper_rounds``），所以删账本
  + 删净值后轮次自然消失——不需要额外归档表。

历史 bug：reset 只删了 ``paper_equity``，两张账本表的行还在，导致：
1) GET /orders、/trades 仍返回旧行 → 明细不消失；/rounds 由旧成交重建 → 轮次不消失；
2) 新账户单号从 1 重新开始，旧行主键 ``f"{account_id}:{order_id}"`` 还在时
   ``save_paper`` 的 ``INSERT OR IGNORE`` 会静默吞掉重置后的同号新成交（账本丢数据）。

覆盖：
- storage.delete_paper_ledger 的删除范围与返回值（只删目标账户、可重复调用）；
- reset 后两张账本表行数为 0，/orders、/trades total=0 且 items=[]，/rounds total=0
  （已结束轮次同样不返回），/rounds/summary 不再有旧轮次，/equity 清空，cash 归位；
- 关键回归：reset 后再下单并成交，新订单/新成交（同号 O00000001/F00000001）能查到；
- 多账户隔离：另一账户的 orders/trades/rounds 数量不受影响。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.main import create_app
from app.storage import SQLiteStorage


def _zero_fee_config() -> StrategyConfig:
    """零滑点 + 高参与率：让手工撮合必然成交，不被费率/量能噪声干扰。"""
    return StrategyConfig(slippage_bps=0, volume_participation=1.0)


def _run_fill(
    account: BrokerAccount, *, date: str, symbol: str, side: str,
    quantity: int, price: float, reason: str | None = None,
):
    """提交一张 NEXT_BAR 委托并用同价位 bar 撮合，返回唯一一笔成交。"""
    account.new_day(date)
    order = account.submit(OrderRequest(
        symbol=symbol, side=side, quantity=quantity, purpose="PERMANENT",
        execution_mode="NEXT_BAR", order_type="MARKET",
        reason=reason or "重置账本回归测试",
    ), f"{date}T15:00:00")
    assert order.status == "PENDING", order.message
    bar = Bar(
        timestamp=datetime.fromisoformat(f"{date}T15:00:00"), symbol=symbol,
        open=price, high=price, low=price, close=price,
        volume=10_000_000.0, amount=price * 10_000_000.0, prev_close=price,
    )
    fills = account.process_bar(bar)
    assert len(fills) == 1, [fill.to_dict() for fill in fills]
    return fills[0]


def _count_rows(storage, table: str, account_id: str) -> int:
    with storage._connect() as connection:
        row = connection.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE account_id=?", (account_id,),
        ).fetchone()
    return int(row["n"])


def _seed_two_rounds(application, account_id: str) -> None:
    """直接落库造「历史账户」：R001 已结束 + R002 未平 + 逐日净值快照。"""
    storage = application.state.storage
    account = BrokerAccount.from_dict(storage.get_paper(account_id))
    # R001：01-02 建仓 1000@10 → 01-03 清仓 1000@12（已结束轮次）。
    _run_fill(account, date="2025-01-02", symbol="TEST", side="BUY",
              quantity=1000, price=10.0)
    _run_fill(account, date="2025-01-03", symbol="TEST", side="SELL",
              quantity=1000, price=12.0, reason="价格轨收益达到15%")
    # R002：01-06 换票建仓 800@20，未平（OPEN 轮次）。
    _run_fill(account, date="2025-01-06", symbol="TEST2", side="BUY",
              quantity=800, price=20.0)
    account.mark("TEST2", 20.0)
    storage.save_paper(account.to_dict(include_internal=True))
    for day, equity in (
        ("2025-01-02", 1_000_000.0),
        ("2025-01-03", 1_002_000.0),
        ("2025-01-06", 1_002_000.0),
    ):
        storage.save_paper_equity(
            account_id,
            {"date": day, "ts": f"{day}T15:00:00", "equity": equity, "beta_value": 0.0},
            source="live",
        )


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return create_app()


@pytest.fixture
def client(application):
    return TestClient(application)


@pytest.fixture
def demo_intraday_id(client) -> str:
    """合成数据集（离线，不联网）：重置后走真实 /orders + /advance 下单成交。"""
    response = client.post("/api/datasets/demo")
    assert response.status_code == 200, response.text
    return response.json()["intraday"]["id"]


# ---------------------------------------------------------------------------
# 1. storage 层显式删除方法：范围 + 返回值 + 幂等
# ---------------------------------------------------------------------------


def test_delete_paper_ledger_removes_only_target_account(tmp_path):
    """只删目标账户的 paper_orders/paper_trades，另一账户账本原样保留；可重复调用。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    for account_id in ("acct1", "acct2"):
        account = BrokerAccount(
            100_000, _zero_fee_config(), name="账本", account_id=account_id,
        )
        _run_fill(account, date="2025-01-02", symbol="TEST", side="BUY",
                  quantity=100, price=10.0)
        storage.save_paper(account.to_dict(include_internal=True))

    assert _count_rows(storage, "paper_orders", "acct1") == 1
    assert _count_rows(storage, "paper_trades", "acct1") == 1

    assert storage.delete_paper_ledger("acct1") == {"orders": 1, "trades": 1}
    assert _count_rows(storage, "paper_orders", "acct1") == 0
    assert _count_rows(storage, "paper_trades", "acct1") == 0
    assert storage.get_paper("acct1")["orders"] == []
    assert storage.get_paper("acct1")["trades"] == []

    # 幂等：再次删除返回 0，不抛错。
    assert storage.delete_paper_ledger("acct1") == {"orders": 0, "trades": 0}

    # 多账户隔离：acct2 不受影响。
    assert _count_rows(storage, "paper_orders", "acct2") == 1
    assert _count_rows(storage, "paper_trades", "acct2") == 1
    assert len(storage.get_paper("acct2")["trades"]) == 1


# ---------------------------------------------------------------------------
# 2. reset 清空账本 + 净值 + 轮次；cash 归位
# ---------------------------------------------------------------------------


def test_reset_clears_orders_trades_rounds_and_equity(application, client, demo_intraday_id):
    account = client.post("/api/paper/accounts", json={
        "name": "重置账户", "initial_cash": 1_000_000, "dataset_id": demo_intraday_id,
    }).json()
    account_id = account["id"]
    _seed_two_rounds(application, account_id)
    storage = application.state.storage

    # 重置前：账本有旧行、轮次含已结束轮次、净值有历史。
    assert _count_rows(storage, "paper_orders", account_id) == 3
    assert _count_rows(storage, "paper_trades", account_id) == 3
    orders_before = client.get(f"/api/paper/accounts/{account_id}/orders").json()
    trades_before = client.get(f"/api/paper/accounts/{account_id}/trades").json()
    rounds_before = client.get(f"/api/paper/accounts/{account_id}/rounds").json()
    assert orders_before["total"] == 3
    assert trades_before["total"] == 3
    assert rounds_before["total"] == 2
    assert [item["id"] for item in rounds_before["items"]] == ["R001", "R002"]
    assert rounds_before["items"][0]["status"] == "CLOSED"  # 已结束轮次也必须被清
    assert {item["status"] for item in rounds_before["items"]} == {"CLOSED", "OPEN"}
    summary_before = client.get(
        f"/api/paper/accounts/{account_id}/rounds/summary",
    ).json()["strategy_metrics"]
    assert summary_before["total_rounds"] == 2 and summary_before["closed_rounds"] == 1

    reset = client.post(f"/api/paper/accounts/{account_id}/reset")
    assert reset.status_code == 200, reset.text
    state = reset.json()
    assert state["cash"] == pytest.approx(1_000_000)
    assert state["cursor"] == 0
    assert state["positions"] == []
    assert state["orders_total"] == 0
    assert state["trades_total"] == 0
    assert state["withdrawals_total"] == 0

    # 两张账本表行数为 0（直接查库，不只看 API 出站）。
    assert _count_rows(storage, "paper_orders", account_id) == 0
    assert _count_rows(storage, "paper_trades", account_id) == 0

    # 订单/成交明细清空。
    for kind in ("orders", "trades"):
        body = client.get(f"/api/paper/accounts/{account_id}/{kind}").json()
        assert body["total"] == 0, kind
        assert body["items"] == [], kind

    # 轮次明细（含已结束轮次）清空：轮次由成交流水读时重建，账本空了轮次自然消失。
    rounds_after = client.get(f"/api/paper/accounts/{account_id}/rounds").json()
    assert rounds_after["total"] == 0
    assert rounds_after["items"] == []
    summary_after = client.get(
        f"/api/paper/accounts/{account_id}/rounds/summary",
    ).json()["strategy_metrics"]
    assert summary_after["total_rounds"] == 0
    assert summary_after["closed_rounds"] == 0
    assert summary_after["win_rate"] == pytest.approx(0.0)
    assert summary_after["profit_factor"] is None

    # 逐日净值也清空。
    equity = client.get(f"/api/paper/accounts/{account_id}/equity").json()
    assert equity["count"] == 0 and equity["items"] == []


# ---------------------------------------------------------------------------
# 3. 关键回归：reset 后同号新单/新成交不被旧行 INSERT OR IGNORE 吞掉
# ---------------------------------------------------------------------------


def test_reset_then_new_order_and_fill_are_persisted(application, client, demo_intraday_id):
    """旧账本 O00000001/F00000001 被删后，重置后的同号新单/新成交必须能查到。

    旧 bug 下旧行还在：新成交 F00000001 走 ``INSERT OR IGNORE`` 被静默跳过
    （成交不可变、没有 upsert 兜底），/trades 永远看不到这笔成交。
    """
    account = client.post("/api/paper/accounts", json={
        "name": "重置后交易", "initial_cash": 1_000_000, "dataset_id": demo_intraday_id,
    }).json()
    account_id = account["id"]
    _seed_two_rounds(application, account_id)

    assert client.post(f"/api/paper/accounts/{account_id}/reset").status_code == 200

    placed = client.post(f"/api/paper/accounts/{account_id}/orders", json={
        "symbol": "SYNTH001", "side": "BUY", "order_type": "MARKET", "quantity": 100,
    })
    assert placed.status_code == 200, placed.text
    new_order_id = placed.json()["order"]["id"]
    assert new_order_id == "O00000001"  # 重置后单号确实从 1 重新开始

    advanced = client.post(f"/api/paper/accounts/{account_id}/advance", json={"bars": 1})
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["trades_total"] == 1

    orders = client.get(f"/api/paper/accounts/{account_id}/orders").json()
    assert orders["total"] == 1
    assert [item["id"] for item in orders["items"]] == ["O00000001"]
    assert orders["items"][0]["status"] == "FILLED"

    trades = client.get(f"/api/paper/accounts/{account_id}/trades").json()
    assert trades["total"] == 1
    assert [item["id"] for item in trades["items"]] == ["F00000001"]
    assert trades["items"][0]["order_id"] == "O00000001"

    # 新成交 → 新轮次（OPEN），与旧 R001/R002 无关。
    rounds = client.get(f"/api/paper/accounts/{account_id}/rounds").json()
    assert rounds["total"] == 1
    assert rounds["items"][0]["status"] == "OPEN"


# ---------------------------------------------------------------------------
# 4. 多账户隔离：另一账户的 orders/trades/rounds 数量不变
# ---------------------------------------------------------------------------


def test_reset_does_not_touch_other_account_ledger(application, client, demo_intraday_id):
    reset_account = client.post("/api/paper/accounts", json={
        "name": "被重置账户", "initial_cash": 1_000_000, "dataset_id": demo_intraday_id,
    }).json()
    # v4.4.0 起 API 层为单账户模式（已有账户时 POST /accounts 返回 409）；
    # 底层 storage 仍保留多账户隔离能力，这里直接落库造「旁观账户」验证 reset 不串改他人数据。
    other = BrokerAccount(initial_cash=500_000, name="旁观账户")
    application.state.storage.save_paper(other.to_dict(include_internal=True))
    other_account = {"id": other.id}
    _seed_two_rounds(application, reset_account["id"])
    _seed_two_rounds(application, other_account["id"])

    def totals(account_id: str) -> tuple[int, int, int]:
        orders = client.get(f"/api/paper/accounts/{account_id}/orders").json()["total"]
        trades = client.get(f"/api/paper/accounts/{account_id}/trades").json()["total"]
        rounds = client.get(f"/api/paper/accounts/{account_id}/rounds").json()["total"]
        return orders, trades, rounds

    before = totals(other_account["id"])
    assert before == (3, 3, 2)

    assert client.post(f"/api/paper/accounts/{reset_account['id']}/reset").status_code == 200

    assert totals(reset_account["id"]) == (0, 0, 0)
    assert totals(other_account["id"]) == before
