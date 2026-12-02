"""P0：回测报告 zlib 压缩存储回归测试。

验证 save_backtest / get_backtest / rename_backtest 在 payload 压缩后的行为：
- 落库为 zlib 字节流（首字节 0x78），体积显著小于明文；
- 读回等值；
- 存量未压缩明文行仍可读（兼容）；
- 重命名对压缩行生效且不破坏其余数据。
"""
import json

from app.storage import SQLiteStorage


def make_report(report_id="bt1", name="测试", size=2000):
    return {
        "id": report_id, "name": name, "status": "done",
        "created_at": "2025-01-01T00:00:00",
        "records": [{"ts": i, "equity": 1000 + i, "cash": 500.0} for i in range(size)],
    }


def raw_payload(storage, report_id: str):
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT payload FROM backtests WHERE id=?", (report_id,),
        ).fetchone()
    return row["payload"]


def test_backtest_round_trip(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=500)
    storage.save_backtest(report)
    assert storage.get_backtest("bt1") == report


def test_payload_stored_as_zlib_blob(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=2000)
    storage.save_backtest(report)
    raw = raw_payload(storage, "bt1")
    assert isinstance(raw, bytes)
    assert raw[0] == 0x78  # zlib 魔数
    # 压缩后应显著小于明文（大 payload 场景）
    plain = len(json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    assert len(raw) < plain


def test_legacy_uncompressed_row_still_readable(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    legacy = make_report(name="legacy", size=30)
    with storage._connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO backtests(id,name,status,created_at,payload) VALUES(?,?,?,?,?)",
            ("bt1", "legacy", "done", "2025-01-01T00:00:00",
             json.dumps(legacy, ensure_ascii=False)),
        )
    assert storage.get_backtest("bt1") == legacy


def test_rename_compressed_row(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=800)
    storage.save_backtest(report)
    assert storage.rename_backtest("bt1", "改名后") is True
    loaded = storage.get_backtest("bt1")
    assert loaded["name"] == "改名后"
    assert loaded["records"] == report["records"]
    # 改名后 payload 仍为压缩字节流
    assert isinstance(raw_payload(storage, "bt1"), bytes)


def test_query_backtests_does_not_parse_payload(tmp_path):
    """列表查询只出摘要列，不因压缩 payload 而报错。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    storage.save_backtest(make_report(size=100))
    page = storage.query_backtests()
    assert page["items"][0]["id"] == "bt1"
    assert page["items"][0]["name"] == "测试"
