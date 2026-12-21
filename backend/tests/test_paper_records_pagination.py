"""模拟盘主状态瘦身 + 订单/成交/提现后台分页（规范：docs/agents/ui-param-sections.md §6）。

覆盖：
- 主状态响应不再包含 orders/trades/withdrawals 数组，只留 *_total（三个数组都验）；
- 落库路径不变：storage 里仍保留全量明细；
- 三个分页端点：统一信封、时间倒序（同时间戳按落库顺序逆序）、切片正确；
- 边界：page_size=99999 / page_size=0 / page=0 → 422；页码越界收敛到最后一页且
  has_next=false；账户不存在 → 404；空集合 → total=0、items=[]；
- 所有返回账户状态的端点统一走 _paper_state_response（出站瘦身）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.broker import BrokerAccount
from app.domain import Fill, Order, Withdrawal
from app.main import create_app

ORDER_IDS_DESC = ["O00000004", "O00000005", "O00000003", "O00000002", "O00000001"]
WITHDRAWAL_IDS_DESC = [
    "W00000004", "W00000003", "W00000002", "W00000001", "W00000005",
]
TRADES_TOTAL = 45
ENVELOPE_KEYS = {
    "items", "total", "page", "page_size", "total_pages", "has_prev", "has_next",
}


def _assert_slim(body: dict) -> None:
    """主状态响应：三个明细数组都消失，三个 *_total 都在。"""
    for field in ("orders", "trades", "withdrawals"):
        assert field not in body, f"主状态响应不应再下发 {field} 数组"
        assert isinstance(body[f"{field}_total"], int), f"缺少 {field}_total"


def _order(order_id: str, created_at: str) -> Order:
    return Order(
        id=order_id, symbol="sh.688200", side="BUY", order_type="MARKET",
        quantity=200, remaining=200, limit_price=None, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="分页测试", created_at=created_at,
    )


def _fill(index: int) -> Fill:
    """45 笔成交：每两笔共享一个时间戳（同日），时间戳随序号递增。

    时间倒序 + 同时间戳落库逆序 → 期望顺序恰好是 F45, F44, ..., F1。
    """
    day = (index - 1) // 2 + 1
    return Fill(
        id=f"F{index:08d}", order_id="O00000001", symbol="sh.688200", side="BUY",
        quantity=100, price=10.0, amount=1000.0, commission=0.0, stamp_tax=0.0,
        transfer_fee=0.0, total_fee=0.0, slippage=0.0,
        timestamp=f"2026-02-{day:02d}T10:00:00", purpose="PERMANENT",
        cash_flow=-1000.0,
    )


def _seed_records(application, account_id: str) -> None:
    """把 5 笔委托 / 45 笔成交 / 5 笔提现直接落库（模拟历史账户）。"""
    storage = application.state.storage
    account = BrokerAccount.from_dict(storage.get_paper(account_id))
    account.orders = [
        _order("O00000001", "2026-01-01T09:30:00"),
        _order("O00000002", "2026-01-02T09:30:00"),
        _order("O00000003", "2026-01-02T09:30:00"),
        _order("O00000004", "2026-01-03T09:30:00"),
        _order("O00000005", "2026-01-02T10:00:00"),
    ]
    account.trades = [_fill(index) for index in range(1, TRADES_TOTAL + 1)]
    account.withdrawals = [
        Withdrawal(id=f"W0000000{index}", date=date, amount=100.0 * index,
                   mode="monthly", method="ratio", period_profit=1000.0,
                   trigger="2026-01")
        for index, date in enumerate(
            ["2026-01-10", "2026-01-11", "2026-01-11", "2026-01-12", "2026-01-09"],
            start=1,
        )
    ]
    account._next_order_number = 6
    account._next_fill_number = TRADES_TOTAL + 1
    account._next_withdrawal_number = 6
    storage.save_paper(account.to_dict(include_internal=True))


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return create_app()


@pytest.fixture
def client(application):
    return TestClient(application)


@pytest.fixture
def account_id(client) -> str:
    account = client.post("/api/paper/accounts", json={
        "name": "分页账户", "initial_cash": 4_000_000,
    }).json()
    return account["id"]


@pytest.fixture
def seeded(application, client, account_id) -> str:
    _seed_records(application, account_id)
    return account_id


# ---------------------------------------------------------------------------
# 主状态响应瘦身
# ---------------------------------------------------------------------------

def test_main_state_drops_arrays_and_reports_totals(client, seeded):
    body = client.get(f"/api/paper/accounts/{seeded}").json()
    _assert_slim(body)
    assert body["orders_total"] == 5
    assert body["trades_total"] == TRADES_TOTAL
    assert body["withdrawals_total"] == 5


def test_storage_still_keeps_full_records(application, seeded):
    """落库路径不变：存储仍保留全量明细（只在出站响应抽字段）。"""
    stored = application.state.storage.get_paper(seeded)
    assert len(stored["orders"]) == 5
    assert len(stored["trades"]) == TRADES_TOTAL
    assert len(stored["withdrawals"]) == 5


def test_account_state_endpoints_all_use_slim_response(client):
    """所有返回账户状态的端点统一走 _paper_state_response。"""
    created = client.post("/api/paper/accounts", json={
        "name": "瘦身端点", "initial_cash": 4_000_000,
    })
    assert created.status_code == 200, created.text
    body = created.json()
    _assert_slim(body)
    assert (body["orders_total"], body["trades_total"], body["withdrawals_total"]) == (0, 0, 0)
    account_id = body["id"]

    current = client.get("/api/paper/accounts/current")
    assert current.status_code == 200
    _assert_slim(current.json())

    placed = client.post(f"/api/paper/accounts/{account_id}/orders", json={
        "symbol": "688200", "side": "BUY", "order_type": "MARKET", "quantity": 200,
    })
    assert placed.status_code == 200, placed.text
    placed_body = placed.json()
    assert placed_body["order"]["status"] == "PENDING"
    _assert_slim(placed_body["account"])
    assert placed_body["account"]["orders_total"] == 1

    endpoints = [
        ("post", f"/api/paper/accounts/{account_id}/config",
         {"price_take_profit": 0.12}),
        ("post", f"/api/paper/accounts/{account_id}/fees",
         {"fees": {"commission_rate": 0.5}}),
        ("post", f"/api/paper/accounts/{account_id}/apply-config",
         {"config": {"price_take_profit": 0.12}, "fees": {"commission_rate": 0.5}}),
        ("post", f"/api/paper/accounts/{account_id}/auto-strategy",
         {"enabled": False}),
        ("post", f"/api/paper/accounts/{account_id}/rotation",
         {"enabled": False}),
        ("post", f"/api/paper/accounts/{account_id}/reset", None),
    ]
    for method, url, payload in endpoints:
        response = getattr(client, method)(url, json=payload)
        assert response.status_code == 200, f"{url}: {response.text}"
        _assert_slim(response.json())


# ---------------------------------------------------------------------------
# 三个分页端点：信封 + 时间倒序 + 同时间戳落库逆序
# ---------------------------------------------------------------------------

def test_orders_endpoint_envelope_desc_order(client, seeded):
    body = client.get(f"/api/paper/accounts/{seeded}/orders").json()
    assert set(body) == ENVELOPE_KEYS
    assert body["total"] == 5
    assert body["page"] == 1
    assert body["page_size"] == 20
    assert body["total_pages"] == 1
    assert body["has_prev"] is False
    assert body["has_next"] is False
    # created_at 倒序；O2/O3 同时间戳 → 落库在后的 O3 在前；O4 最新在首位。
    assert [item["id"] for item in body["items"]] == ORDER_IDS_DESC


def test_trades_endpoint_envelope_desc_order_and_ties(client, seeded):
    body = client.get(f"/api/paper/accounts/{seeded}/trades").json()
    assert set(body) == ENVELOPE_KEYS
    assert body["total"] == TRADES_TOTAL
    assert body["page"] == 1 and body["page_size"] == 20
    assert body["total_pages"] == 3
    assert body["has_prev"] is False and body["has_next"] is True
    ids = [item["id"] for item in body["items"]]
    assert ids == [f"F{index:08d}" for index in range(TRADES_TOTAL, TRADES_TOTAL - 20, -1)]
    # 同时间戳（F44/F43）落库逆序：F44 在前。
    assert ids[1:3] == ["F00000044", "F00000043"]


def test_withdrawals_endpoint_envelope_desc_order_and_ties(client, seeded):
    body = client.get(f"/api/paper/accounts/{seeded}/withdrawals").json()
    assert set(body) == ENVELOPE_KEYS
    assert body["total"] == 5
    assert body["total_pages"] == 1
    # date 倒序；同日 W2/W3（01-11）按落库逆序 → W3 在 W2 前。
    assert [item["id"] for item in body["items"]] == WITHDRAWAL_IDS_DESC


# ---------------------------------------------------------------------------
# 切片正确
# ---------------------------------------------------------------------------

def test_orders_pagination_slices(client, seeded):
    url = f"/api/paper/accounts/{seeded}/orders"
    page1 = client.get(url, params={"page": 1, "page_size": 2}).json()
    assert [item["id"] for item in page1["items"]] == ["O00000004", "O00000005"]
    assert (page1["page"], page1["total_pages"]) == (1, 3)
    assert page1["has_prev"] is False and page1["has_next"] is True

    page2 = client.get(url, params={"page": 2, "page_size": 2}).json()
    assert [item["id"] for item in page2["items"]] == ["O00000003", "O00000002"]
    assert page2["has_prev"] is True and page2["has_next"] is True

    page3 = client.get(url, params={"page": 3, "page_size": 2}).json()
    assert [item["id"] for item in page3["items"]] == ["O00000001"]
    assert page3["has_prev"] is True and page3["has_next"] is False


def test_trades_pagination_slices_and_no_overlap(client, seeded):
    url = f"/api/paper/accounts/{seeded}/trades"
    page1 = client.get(url).json()
    page2 = client.get(url, params={"page": 2}).json()
    page3 = client.get(url, params={"page": 3}).json()
    assert len(page1["items"]) == 20
    assert len(page2["items"]) == 20
    assert len(page3["items"]) == 5
    all_ids = [item["id"] for page in (page1, page2, page3) for item in page["items"]]
    assert all_ids == [f"F{index:08d}" for index in range(TRADES_TOTAL, 0, -1)]
    assert page2["items"][0]["id"] == "F00000025"
    assert page2["items"][-1]["id"] == "F00000006"
    assert [item["id"] for item in page3["items"]] == [
        "F00000005", "F00000004", "F00000003", "F00000002", "F00000001",
    ]
    custom = client.get(url, params={"page": 2, "page_size": 10}).json()
    assert (custom["page"], custom["page_size"], custom["total_pages"]) == (2, 10, 5)
    assert [item["id"] for item in custom["items"]] == [
        f"F{index:08d}" for index in range(35, 25, -1)
    ]


def test_withdrawals_pagination_slices(client, seeded):
    url = f"/api/paper/accounts/{seeded}/withdrawals"
    page1 = client.get(url, params={"page": 1, "page_size": 2}).json()
    assert [item["id"] for item in page1["items"]] == ["W00000004", "W00000003"]
    assert page1["total_pages"] == 3 and page1["has_next"] is True
    page3 = client.get(url, params={"page": 3, "page_size": 2}).json()
    assert [item["id"] for item in page3["items"]] == ["W00000005"]
    assert page3["has_prev"] is True and page3["has_next"] is False


# ---------------------------------------------------------------------------
# 越界收敛到最后一页、空集合、404、422
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "kind, page_size, expected_page, expected_ids",
    [
        ("orders", 2, 3, ["O00000001"]),
        ("trades", 20, 3, [f"F{index:08d}" for index in range(5, 0, -1)]),
        ("withdrawals", 2, 3, ["W00000005"]),
    ],
)
def test_out_of_range_page_converges_to_last_page(
    client, seeded, kind, page_size, expected_page, expected_ids,
):
    response = client.get(
        f"/api/paper/accounts/{seeded}/{kind}",
        params={"page": 999, "page_size": page_size},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["page"] == expected_page
    assert body["page"] == body["total_pages"]
    assert body["has_next"] is False
    assert body["has_prev"] is (expected_page > 1)
    assert [item["id"] for item in body["items"]] == expected_ids


@pytest.mark.parametrize("kind", ["orders", "trades", "withdrawals"])
def test_empty_collection_returns_zero_contract(client, account_id, kind):
    response = client.get(f"/api/paper/accounts/{account_id}/{kind}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == ENVELOPE_KEYS
    assert body == {
        "items": [], "total": 0, "page": 1, "page_size": 20,
        "total_pages": 0, "has_prev": False, "has_next": False,
    }


@pytest.mark.parametrize("kind", ["orders", "trades", "withdrawals"])
def test_unknown_account_returns_404(client, kind):
    response = client.get(f"/api/paper/accounts/not-exist/{kind}")
    assert response.status_code == 404
    assert response.json()["detail"] == "模拟账户不存在"


@pytest.mark.parametrize("kind", ["orders", "trades", "withdrawals"])
@pytest.mark.parametrize(
    "params",
    [
        {"page_size": 99999},
        {"page_size": 0},
        {"page_size": 201},
        {"page": 0},
        {"page": -1},
    ],
)
def test_invalid_pagination_params_return_422(client, seeded, kind, params):
    response = client.get(f"/api/paper/accounts/{seeded}/{kind}", params=params)
    assert response.status_code == 422, response.text
