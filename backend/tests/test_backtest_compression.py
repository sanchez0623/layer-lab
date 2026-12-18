"""P0：回测报告 zlib 压缩存储回归测试。

验证 save_backtest / get_backtest / rename_backtest 在 payload 压缩后的行为：
- 落库为 zlib 字节流（首字节 0x78），体积显著小于明文；
- 读回等值；
- 存量未压缩明文行仍可读（兼容）；
- 重命名对压缩行生效且不破坏其余数据。
"""
import json

import pytest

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


def trace_statements(storage, monkeypatch) -> list[str]:
    """记录 storage 发出的全部 SQL（monkeypatch 在测试结束时自动还原）。"""
    statements: list[str] = []
    original_connect = SQLiteStorage._connect

    def traced_connect(self):
        connection = original_connect(self)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(SQLiteStorage, "_connect", traced_connect)
    return statements


def payload_reads(statements: list[str]) -> list[str]:
    """从 SQL 轨迹里筛出读 backtests.payload 的语句。"""
    return [
        sql for sql in statements
        if "backtests" in sql.lower() and "payload" in sql.lower()
    ]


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


# ---------------------------------------------------------------------------
# 列表性能：backtests 的物理列序把 payload 排在摘要列之前，一旦 SELECT payload
# 或回表读摘要列，就会把整份报告（解压后十几 MB）的溢出页拖进来。
# ---------------------------------------------------------------------------

def test_query_backtests_never_selects_payload(tmp_path, monkeypatch):
    """列表 SQL 不得出现 payload：线上 399 份报告全量读 payload 实测约 1.5s。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    for index in range(5):
        storage.save_backtest(make_report(report_id=f"bt{index}", size=400))
    # 摘要列已物化（等价于线上新报告），此时列表查询完全没有理由碰 payload。
    with storage._connect() as connection:
        connection.execute(
            "UPDATE backtests SET annualized_return=0.1,total_return=0.2,rolling_3y_return=0.05"
        )

    statements: list[str] = []
    original_connect = SQLiteStorage._connect

    def traced_connect(self):
        connection = original_connect(self)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(SQLiteStorage, "_connect", traced_connect)
    storage.query_backtests()

    payload_reads = [
        sql for sql in statements
        if "backtests" in sql.lower() and "payload" in sql.lower()
    ]
    assert payload_reads == [], f"列表扫描不应读 payload: {payload_reads}"

    # 真有缺值时，也只允许「按 id 取当前页」，不得退化成全表 SELECT payload。
    statements.clear()
    with storage._connect() as connection:
        connection.execute("UPDATE backtests SET total_return=NULL")
    storage.query_backtests()
    payload_reads = [
        sql for sql in statements
        if "backtests" in sql.lower() and "payload" in sql.lower()
    ]
    assert payload_reads, "缺值时应当回填"
    assert all("WHERE id IN" in sql for sql in payload_reads), payload_reads


def test_query_backtests_uses_covering_index(tmp_path):
    """列表 SQL 必须命中覆盖索引，避免回表把 payload 数据页带进来。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    storage.save_backtest(make_report(size=50))
    with storage._connect() as connection:
        plan = " ".join(
            str(row[3]) for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id,name,status,created_at,annualized_return,"
                "total_return,rolling_3y_return,daily_source FROM backtests"
                " ORDER BY created_at DESC,id"
            )
        )
    assert "COVERING INDEX idx_backtests_list_v2" in plan, plan
    # 旧索引已 DROP：新列 daily_source 不在旧索引里，留着只会误导查询计划。
    with storage._connect() as connection:
        indexes = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='backtests'"
            )
        }
    assert "idx_backtests_list" not in indexes
    assert "idx_backtests_list_v2" in indexes


def test_save_materializes_daily_source(tmp_path):
    """save_backtest 把 data_info.daily_source 物化到摘要列（ths / quan 两例）。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    for report_id, source in (("bt-ths", "ths"), ("bt-quan", "quan")):
        report = make_report(report_id=report_id)
        report["data_info"] = {"daily_source": source}
        storage.save_backtest(report)

    with storage._connect() as connection:
        rows = connection.execute(
            "SELECT id,daily_source FROM backtests ORDER BY id"
        ).fetchall()
    assert {row["id"]: row["daily_source"] for row in rows} == {
        "bt-ths": "ths", "bt-quan": "quan",
    }
    items = {item["id"]: item["daily_source"] for item in storage.query_backtests()["items"]}
    assert items == {"bt-ths": "ths", "bt-quan": "quan"}


def test_legacy_row_backfills_daily_source_from_payload(tmp_path, monkeypatch):
    """旧行 daily_source 为 NULL：从 payload 原样写回，二次访问不再读 payload。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=200)
    report["metrics"] = {"annualized_return": 0.11, "total_return": 0.22}
    report["data_info"] = {"daily_source": "ths"}
    storage.save_backtest(report)
    # 模拟升级前落库的旧行：其它摘要列早已物化（rolling_3y_return 显式给值，避免
    # 缺净值曲线时永远走回填路径），只有新增的 daily_source 还是 NULL。
    with storage._connect() as connection:
        connection.execute(
            "UPDATE backtests SET daily_source=NULL,rolling_3y_return=0.05 WHERE id=?",
            ("bt1",),
        )

    statements = trace_statements(storage, monkeypatch)
    first = storage.query_backtests()["items"][0]
    assert first["daily_source"] == "ths"
    assert payload_reads(statements), "旧行首次访问应当按 id 解压 payload 回填"
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT daily_source FROM backtests WHERE id=?", ("bt1",),
        ).fetchone()
    assert row["daily_source"] == "ths", "payload 里的值原样写回"

    statements.clear()
    again = storage.query_backtests()["items"][0]
    assert again["daily_source"] == "ths"
    assert payload_reads(statements) == [], "已回填的旧行二次访问不应再读 payload"


def test_legacy_row_without_daily_source_writes_empty_sentinel(tmp_path, monkeypatch):
    """payload 里没有 daily_source：写 '' 哨兵，接口返回 None，二次访问不再读 payload。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=200)
    report["metrics"] = {"annualized_return": 0.11, "total_return": 0.22}
    storage.save_backtest(report)  # 报告无 data_info → 物化空串哨兵
    # 模拟升级前落库的旧行：daily_source 列尚不存在（补列后为 NULL）。
    with storage._connect() as connection:
        connection.execute(
            "UPDATE backtests SET daily_source=NULL,rolling_3y_return=0.05 WHERE id=?",
            ("bt1",),
        )

    statements = trace_statements(storage, monkeypatch)
    first = storage.query_backtests()["items"][0]
    assert first["daily_source"] is None, "无记录 → 接口一律 None（前端显示「—」）"
    assert payload_reads(statements), "旧行首次访问应当按 id 解压 payload"
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT daily_source FROM backtests WHERE id=?", ("bt1",),
        ).fetchone()
    assert row["daily_source"] == "", "无记录写空串哨兵，避免每次列表都解压 payload"

    statements.clear()
    second = storage.query_backtests()["items"][0]
    assert second["daily_source"] is None
    assert payload_reads(statements) == [], "哨兵命中后二次访问不应再读 payload"


def test_query_backtests_backfills_legacy_rows_by_id(tmp_path):
    """旧报告摘要列为 NULL：按 id 单条取 payload 回填，并写回冗余列。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    report = make_report(size=200)
    report["metrics"] = {"annualized_return": 0.11, "total_return": 0.22}
    storage.save_backtest(report)
    with storage._connect() as connection:
        connection.execute(
            "UPDATE backtests SET annualized_return=NULL,total_return=NULL,rolling_3y_return=NULL"
            " WHERE id=?",
            ("bt1",),
        )

    item = storage.query_backtests()["items"][0]
    assert item["annualized_return"] == pytest.approx(0.11)
    assert item["total_return"] == pytest.approx(0.22)

    with storage._connect() as connection:
        row = connection.execute(
            "SELECT annualized_return,total_return FROM backtests WHERE id=?", ("bt1",),
        ).fetchone()
    assert row["annualized_return"] == pytest.approx(0.11)
    assert row["total_return"] == pytest.approx(0.22)


def test_query_backtests_backfills_only_current_page(tmp_path):
    """缺值回填只处理当前页：翻到别的页面的旧报告不应在本页被解压。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    for report_id, created_at in (
        ("bt-new", "2025-01-02T00:00:00"),
        ("bt-old", "2025-01-01T00:00:00"),
    ):
        report = make_report(report_id=report_id)
        report["created_at"] = created_at
        report["metrics"] = {"annualized_return": 0.05, "total_return": 0.1}
        storage.save_backtest(report)
    with storage._connect() as connection:
        connection.execute(
            "UPDATE backtests SET annualized_return=NULL,total_return=NULL,rolling_3y_return=NULL"
        )

    first = storage.query_backtests(page=1, page_size=1)["items"][0]
    assert first["id"] == "bt-new"
    assert first["annualized_return"] == pytest.approx(0.05)

    with storage._connect() as connection:
        untouched = connection.execute(
            "SELECT annualized_return FROM backtests WHERE id=?", ("bt-old",),
        ).fetchone()
    assert untouched["annualized_return"] is None, "第 2 页的旧报告不应在本页被回填"
