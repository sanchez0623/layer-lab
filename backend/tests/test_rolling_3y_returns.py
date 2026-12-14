"""滚动 3 年收益率：rolling_3y_returns 口径 + 列表列 / 详情序列端点。

覆盖：
- TWR 口径：提现加回，不能用原始 equity（提现日 fake 亏损会压低滚动收益）；
- 自然年窗口：t−3 年取最近交易日（bisect），非固定 252×3 根；
- 窗口不足 3 年不产出点；起点净值 ≤0 跳过；乱序输入防御；
- 空曲线 / 闰日 02-29 / 非法日期兜底；
- 列表摘要 rolling_3y_return（保存物化 + 旧报告惰性回填）；
- GET /api/backtests/{id}/rolling-3y 端点返回完整序列 + 元信息。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.backtest import rolling_3y_returns
from app.main import create_app
from app.storage import SQLiteStorage



def _point(date: str, equity: float, **extra: object) -> dict:
    return {
        "date": date, "equity": equity, "cash": 0.0, "market_value": 0.0,
        "invested": 0.0, "drawdown": 0.0, "position_qty": 0, **extra,
    }


def _curve() -> list[dict]:
    """2020-01-02 起，每年首个工作日一根，共 7 根（2026 末），便于按自然年验证。"""
    return [
        _point("2020-01-02", 100.0),
        _point("2021-01-04", 120.0),
        _point("2022-01-04", 150.0),
        _point("2023-01-03", 180.0),
        _point("2024-01-02", 200.0),
        _point("2025-01-02", 240.0),
        _point("2026-01-05", 300.0),
    ]


def test_rolling_3y_basic_calendar_window():
    seq = rolling_3y_returns(_curve(), years=3)
    # 2020/2021/2022 不足 3 年起点；从 2023-01-03 起有窗口。
    assert [p["date"] for p in seq] == [
        "2023-01-03", "2024-01-02", "2025-01-02", "2026-01-05",
    ]
    assert seq[0]["start_date"] == "2020-01-02"
    assert seq[0]["return_rate"] == pytest.approx(0.8)   # 180/100 - 1
    # 2026-01-05 目标 2023-01-05 → 最近交易日 2023-01-03（180）：300/180 - 1
    assert seq[-1]["start_date"] == "2023-01-03"
    assert seq[-1]["return_rate"] == pytest.approx(300 / 180 - 1)


def test_rolling_3y_uses_twr_not_raw_equity():
    # 期末提现 50：账面权益 130（提现前 180），TWR 加回后期末 nav=180。
    curve = [_point("2020-01-02", 100.0), _point("2023-01-03", 130.0)]
    withdrawals = [{"date": "2023-01-03", "amount": 50.0}]
    seq = rolling_3y_returns(curve, withdrawals, years=3)
    assert len(seq) == 1
    # TWR: 180/100 - 1 = +80%；原始 equity 口径只有 130/100 - 1 = +30%。
    assert seq[0]["return_rate"] == pytest.approx(0.8)
    assert rolling_3y_returns(curve, years=3)[0]["return_rate"] == pytest.approx(0.3)


def test_rolling_3y_insufficient_history_and_zeros():
    assert rolling_3y_returns([], years=3) == []
    short = [_point("2025-01-02", 100.0), _point("2026-01-05", 120.0)]
    assert rolling_3y_returns(short, years=3) == []
    # 起点净值 ≤0 的交易日跳过（防除零）。
    zero = [_point("2020-01-02", 0.0), _point("2023-01-03", 100.0)]
    assert rolling_3y_returns(zero, years=3) == []


def test_rolling_3y_sorts_unsorted_input():
    curve = list(reversed(_curve()))
    seq = rolling_3y_returns(curve, years=3)
    assert [p["date"] for p in seq] == sorted(p["date"] for p in seq)


def test_rolling_3y_leap_day_and_bad_date():
    curve = [
        _point("2020-02-29", 100.0),
        _point("2023-02-28", 150.0),   # 目标 2020-02-29 → 非闰年无该日，bisect 取 2020-02-28 无 → 无窗口
        _point("not-a-date", 999.0),
        _point("2024-02-29", 200.0),   # 目标 2021-02-28 → 起点 2020-02-29，窗口成立
    ]
    seq = rolling_3y_returns(curve, years=3)
    assert {p["date"] for p in seq} == {"2024-02-29"}
    assert seq[0]["start_date"] == "2020-02-29"
    assert seq[0]["return_rate"] == pytest.approx(1.0)  # 200/100 - 1


def test_rolling_3y_custom_years():
    seq = rolling_3y_returns(_curve(), years=1)
    assert [p["date"] for p in seq][0] == "2021-01-04"
    assert seq[0]["return_rate"] == pytest.approx(0.2)


def _make_report(name: str, curve: list[dict], *, withdrawals=None) -> dict:
    return {
        "id": f"r-{name}", "name": name, "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00",
        "config": {"initial_cash": 100.0},
        "metrics": {"total_return": 1.0, "annualized_return": 0.2},
        "equity_curve": curve, "withdrawals": withdrawals or [],
        "trades": [], "orders": [], "rounds": [], "events": [],
    }


def test_list_column_current_rolling_3y(tmp_path):
    storage = SQLiteStorage(tmp_path / "app.db")
    storage.save_backtest(_make_report("full", _curve()))
    storage.save_backtest(_make_report("short", [_point("2025-01-02", 100.0)]))
    body = storage.query_backtests(page=1, page_size=20)
    by_name = {item["name"]: item for item in body["items"]}
    assert by_name["full"]["rolling_3y_return"] == pytest.approx(300 / 180 - 1)
    assert by_name["short"]["rolling_3y_return"] is None


def test_list_column_lazy_backfill_old_report(tmp_path):
    storage = SQLiteStorage(tmp_path / "app.db")
    storage.save_backtest(_make_report("old", _curve()))
    con = sqlite3.connect(tmp_path / "app.db")
    con.execute("UPDATE backtests SET rolling_3y_return=NULL WHERE id=?", ("r-old",))
    con.commit()
    con.close()
    first = storage.query_backtests(page=1, page_size=20)["items"][0]
    assert first["rolling_3y_return"] == pytest.approx(300 / 180 - 1)
    con = sqlite3.connect(tmp_path / "app.db")
    cached = con.execute("SELECT rolling_3y_return FROM backtests WHERE id=?", ("r-old",)).fetchone()[0]
    con.close()
    assert cached == pytest.approx(300 / 180 - 1)  # 回写，翻页不再解压


def test_rolling_3y_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    application.state.storage.save_backtest(_make_report("full", _curve()))
    client = TestClient(application)
    resp = client.get("/api/backtests/r-full/rolling-3y")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["years"] == 3
    assert body["caliber"] == "TWR"
    assert len(body["items"]) == 4
    assert body["items"][0]["date"] == "2023-01-03"
    assert body["current_return"] == pytest.approx(300 / 180 - 1)
    assert client.get("/api/backtests/nope/rolling-3y").status_code == 404
