"""P0：模拟盘增量持久化（紧凑快照 + 追加式账本）回归测试。

验证 storage.save_paper / get_paper / list_paper / latest_paper / find_paper_by_order
在拆分 orders/trades 到 paper_orders/paper_trades 后的行为：
- round-trip 等值（orders/trades/positions 逐字段一致）；
- 快照紧凑（payload 不含 orders/trades，含水印）；
- 已了结订单/成交不被后续 save 重写（增量，非全量 DELETE+重插）；
- 订单状态变化（撤单/成交/sequence_counted）幂等同步；
- 旧格式 payload（含全量历史、无水印）自动迁移回填；
- 多账户本地单号复用，find_paper_by_order 精确定位。
"""
import json
from datetime import datetime

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, OrderRequest, StrategyConfig
from app.storage import SQLiteStorage


def make_bar(day: int, price: float = 10.0) -> Bar:
    return Bar(
        timestamp=datetime(2025, 1, day, 9, 30), symbol="TEST",
        open=price, high=price * 1.02, low=price * 0.98, close=price,
        volume=100_000, amount=price * 100_000, prev_close=10.0,
    )


def make_request(side="BUY", quantity=100, purpose="PERMANENT"):
    return OrderRequest(
        symbol="TEST", side=side, quantity=quantity, purpose=purpose,
        order_type="MARKET", limit_price=None, execution_mode="NEXT_BAR",
    )


def make_account(account_id="acct1", initial=100_000):
    return BrokerAccount(
        initial, StrategyConfig(slippage_bps=0, volume_participation=1.0),
        name="测试", account_id=account_id,
    )


def snapshot_payload(storage, account_id: str) -> dict:
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT payload FROM paper_accounts WHERE id=?", (account_id,),
        ).fetchone()
    return json.loads(row["payload"])


def count_rows(storage, table: str, account_id: str) -> int:
    with storage._connect() as connection:
        row = connection.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE account_id=?", (account_id,),
        ).fetchone()
    return int(row["n"])


def rowid(storage, table: str, account_id: str) -> int:
    with storage._connect() as connection:
        row = connection.execute(
            f"SELECT rowid FROM {table} WHERE account_id=? ORDER BY id LIMIT 1", (account_id,),
        ).fetchone()
    return int(row["rowid"]) if row else None


def test_round_trip_equivalence(tmp_path):
    """save_paper -> get_paper 后 orders/trades/其余字段逐项与原始 to_dict 一致。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    account.process_bar(make_bar(1, 10))
    account.new_day("2025-01-02")
    account.submit(make_request("SELL", 50))
    account.process_bar(make_bar(2, 11))

    original = account.to_dict(include_internal=True)
    storage.save_paper(original)

    loaded = storage.get_paper("acct1")
    assert loaded is not None
    assert loaded["orders"] == original["orders"]
    assert loaded["trades"] == original["trades"]
    # 快照键（除 orders/trades 与新增水印）全部等值
    for key, value in original.items():
        if key in ("orders", "trades"):
            continue
        assert loaded.get(key) == value, f"字段 {key} 不一致"


def test_snapshot_is_compact_and_watermarked(tmp_path):
    """paper_accounts.payload 不含 orders/trades，只带水印与开单集合。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))  # PENDING，进入未结集合
    storage.save_paper(account.to_dict(include_internal=True))

    snap = snapshot_payload(storage, "acct1")
    assert "orders" not in snap
    assert "trades" not in snap
    assert "_persisted_order_seq" in snap
    assert "_persisted_fill_seq" in snap
    assert snap["_persisted_open_order_ids"] == ["O00000001"]
    assert snap["_persisted_order_seq"] == 2  # 1 单在册，下一单号 2


def test_terminal_order_and_fill_not_rewritten(tmp_path):
    """已了结订单/成交在后续 save 时不被 DELETE+重插（rowid 不变、行数不变）。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    account.process_bar(make_bar(1, 10))  # 成交 -> FILLED
    storage.save_paper(account.to_dict(include_internal=True))

    order_rowid1 = rowid(storage, "paper_orders", "acct1")
    trade_rowid1 = rowid(storage, "paper_trades", "acct1")
    assert order_rowid1 is not None and trade_rowid1 is not None

    # 无新增，再次 save：已了结行不得被触碰
    storage.save_paper(account.to_dict(include_internal=True))
    assert rowid(storage, "paper_orders", "acct1") == order_rowid1
    assert rowid(storage, "paper_trades", "acct1") == trade_rowid1
    assert count_rows(storage, "paper_orders", "acct1") == 1
    assert count_rows(storage, "paper_trades", "acct1") == 1


def test_new_orders_append_only(tmp_path):
    """新增一笔单只插入一行（不重写旧行、不重复）。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    account.process_bar(make_bar(1, 10))
    storage.save_paper(account.to_dict(include_internal=True))
    assert count_rows(storage, "paper_orders", "acct1") == 1

    account.new_day("2025-01-02")
    account.submit(make_request(quantity=200))
    account.process_bar(make_bar(2, 11))
    storage.save_paper(account.to_dict(include_internal=True))
    assert count_rows(storage, "paper_orders", "acct1") == 2
    assert count_rows(storage, "paper_trades", "acct1") == 2


def test_cancelled_order_status_synced(tmp_path):
    """撤单后重读，订单行状态同步为 CANCELLED。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    storage.save_paper(account.to_dict(include_internal=True))

    assert account.cancel("O00000001") is True
    storage.save_paper(account.to_dict(include_internal=True))

    loaded = storage.get_paper("acct1")
    assert loaded["orders"][0]["status"] == "CANCELLED"
    # 撤单后 _persisted_open_order_ids 应为空（未结集合已清）
    assert snapshot_payload(storage, "acct1")["_persisted_open_order_ids"] == []


def test_filled_order_status_and_fields_synced(tmp_path):
    """成交后重读，订单行同步 FILLED + filled_quantity/avg_fill_price/sequence_counted。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    storage.save_paper(account.to_dict(include_internal=True))

    fills = account.process_bar(make_bar(1, 10))
    assert fills, "应当成交"
    storage.save_paper(account.to_dict(include_internal=True))

    loaded = storage.get_paper("acct1")
    order = loaded["orders"][0]
    assert order["status"] == "FILLED"
    assert order["filled_quantity"] == 100
    assert order["avg_fill_price"] == pytest.approx(10.0)
    assert order["sequence_counted"] is True
    assert len(loaded["trades"]) == 1


def test_migration_legacy_payload_backfills(tmp_path):
    """旧格式 payload（含全量 orders/trades、无水印）：先原样读，首次 save 回填转增量。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    account.new_day("2025-01-01")
    account.submit(make_request(quantity=100))
    account.process_bar(make_bar(1, 10))
    legacy = account.to_dict(include_internal=True)  # 含 orders/trades，无 _persisted_*
    with storage._connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO paper_accounts(id,updated_at,payload) VALUES(?,?,?)",
            ("acct1", "2025-01-01T00:00:00", json.dumps(legacy, ensure_ascii=False)),
        )

    # 旧格式：get_paper 原样返回（不二次合并）
    asis = storage.get_paper("acct1")
    assert "orders" in asis and len(asis["orders"]) == 1

    # 首次 save（迁移路径）：全量回填 + 快照转紧凑
    account.new_day("2025-01-02")
    account.submit(make_request(quantity=200))
    account.process_bar(make_bar(2, 11))
    storage.save_paper(account.to_dict(include_internal=True))

    snap = snapshot_payload(storage, "acct1")
    assert "orders" not in snap and "trades" not in snap
    loaded = storage.get_paper("acct1")
    assert len(loaded["orders"]) == 2
    assert len(loaded["trades"]) == 2
    assert count_rows(storage, "paper_orders", "acct1") == 2
    assert count_rows(storage, "paper_trades", "acct1") == 2


def test_find_paper_by_order_multi_account(tmp_path):
    """两个账户各自有 O00000001，find_paper_by_order 精确定位到各自账户。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    acct1 = make_account("acct1")
    acct1.new_day("2025-01-01")
    acct1.submit(make_request(quantity=100))
    storage.save_paper(acct1.to_dict(include_internal=True))

    acct2 = make_account("acct2")
    acct2.new_day("2025-01-01")
    acct2.submit(make_request(quantity=200))
    storage.save_paper(acct2.to_dict(include_internal=True))

    found1 = storage.find_paper_by_order("O00000001", "acct1")
    found2 = storage.find_paper_by_order("O00000001", "acct2")
    assert found1 is not None and found1["id"] == "acct1"
    assert found2 is not None and found2["id"] == "acct2"
    assert found1["orders"][0]["quantity"] == 100
    assert found2["orders"][0]["quantity"] == 200


def test_list_and_latest_paper_merge(tmp_path):
    """list_paper / latest_paper 也走合并，返回完整 orders/trades。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    acct1 = make_account("acct1")
    acct1.new_day("2025-01-01")
    acct1.submit(make_request(quantity=100))
    storage.save_paper(acct1.to_dict(include_internal=True))

    expected_orders = acct1.to_dict(include_internal=True)["orders"]
    all_accounts = storage.list_paper()
    assert len(all_accounts) == 1
    assert all_accounts[0]["orders"] == expected_orders and len(all_accounts[0]["orders"]) == 1

    latest = storage.latest_paper()
    assert latest is not None and latest["id"] == "acct1"
    assert len(latest["trades"]) == 0  # 无成交


def test_fresh_account_no_orders(tmp_path):
    """空账户（未提交任何单）保存/重读为空 orders/trades。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    account = make_account("acct1")
    storage.save_paper(account.to_dict(include_internal=True))
    loaded = storage.get_paper("acct1")
    assert loaded["orders"] == []
    assert loaded["trades"] == []
    assert count_rows(storage, "paper_orders", "acct1") == 0
    assert count_rows(storage, "paper_trades", "acct1") == 0
