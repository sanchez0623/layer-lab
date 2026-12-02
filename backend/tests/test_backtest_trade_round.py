"""成交明细带轮次 + records 端点按轮次过滤 单测。

覆盖：
- 一次漏斗回测后，报告 ``trades`` 中个股成交（purpose=PERMANENT 或 T）的
  ``round_id`` 非空、与对应轮次 id 一致、落在轮次 ``[start_date, end_date]``
  区间内；同轮成交 ``round_id`` 相同、不同轮不同。
- ETF beta 腿成交（purpose=BETA）不打轮次（``round_id`` 为 None）：beta 腿走
  ``_handle_beta_fills`` 独立路径，是组合级趋势对冲，不归属单一轮次。
- ``GET /api/backtests/{id}/records/trades?round=R001`` 只返回该轮成交；
  不存在的轮次返回空；不带 round 返回全部。
- 旧报告成交行缺 ``round_id`` 键时按 round 过滤不命中（兼容），
  不带 round 时仍能取到全部成交。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from test_backtest_funnel import _build_store, _coexist_scenario, _run


def _run_report(tmp_path):
    store = _build_store(tmp_path / "u.db")
    return _run(store)


def _stock_trades(report: dict) -> list[dict]:
    return [t for t in report["trades"] if t.get("purpose") in ("PERMANENT", "T")]


def test_trade_round_id_matches_round(tmp_path):
    """漏斗回测后，个股成交 round_id 非空、对应真实轮次、日期落在轮内。"""
    report = _run_report(tmp_path)
    rounds = report["rounds"]
    stock = _stock_trades(report)
    assert stock, "fixture 应有个股（永久仓/T）成交"
    round_by_id = {r["id"]: r for r in rounds}
    for t in stock:
        rid = t.get("round_id")
        assert rid, f"个股成交缺少 round_id: {t}"
        assert rid in round_by_id, f"round_id={rid} 未对应任何轮次"
    # 至少覆盖两个不同轮次（fixture 造出 R001 CLOSED + R002 OPEN），
    # 不同轮的 round_id 必不同（轮次 id 唯一）。
    distinct = {t["round_id"] for t in stock}
    assert len(distinct) >= 2, f"fixture 应至少覆盖两个不同轮次，实际 {sorted(distinct)}"
    assert distinct <= set(round_by_id)
    # 每笔成交日期落在其所属轮次 [start_date, end_date]（OPEN 轮 end_date=None）。
    for t in stock:
        r = round_by_id[t["round_id"]]
        date = t["timestamp"][:10]
        assert date >= r["start_date"], f"{date} 早于轮次 {r['id']} 起点"
        if r.get("end_date"):
            assert date <= r["end_date"], f"{date} 晚于轮次 {r['id']} 终点"


def test_beta_fills_not_tagged_with_round(tmp_path, monkeypatch):
    """ETF beta 腿成交不打轮次：个股成交标轮次，BETA 成交 round_id 为 None。

    beta 腿走 ``_handle_beta_fills`` 独立路径（与 ``_handle_fills`` 分离），是
    组合级趋势对冲，不归属单一轮次，故不打轮次。
    """
    report = _coexist_scenario(tmp_path, monkeypatch, coexist=True)
    stock = _stock_trades(report)
    beta = [t for t in report["trades"] if t.get("purpose") == "BETA"]
    assert stock, "该场景应有个股成交"
    assert beta, "该场景应有 ETF beta 腿成交"
    for t in stock:
        assert t.get("round_id"), f"个股成交应标轮次: {t}"
    for t in beta:
        assert t.get("round_id") is None, f"beta 腿不应标轮次: {t}"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


def test_records_endpoint_filters_by_round(tmp_path, api):
    """records/trades?round=R001 只返回该轮成交；不存在的轮次返回空。"""
    application, client = api
    report = _run_report(tmp_path)
    bid = report["id"]
    application.state.storage.save_backtest(report)

    r1 = client.get(f"/api/backtests/{bid}/records/trades", params={"round": "R001"})
    assert r1.status_code == 200, r1.text
    body = r1.json()
    expected1 = [t for t in report["trades"] if t.get("round_id") == "R001"]
    assert expected1, "fixture 的 R001 应有成交"
    assert body["total"] == len(expected1)
    assert all(t["round_id"] == "R001" for t in body["items"])

    r2 = client.get(f"/api/backtests/{bid}/records/trades", params={"round": "R002"})
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    expected2 = [t for t in report["trades"] if t.get("round_id") == "R002"]
    assert expected2, "fixture 的 R002 应有成交"
    assert body2["total"] == len(expected2)
    assert all(t["round_id"] == "R002" for t in body2["items"])
    # R001 与 R002 的成交互斥（不同轮不同 round_id）。
    assert body["total"] + body2["total"] == len(report["trades"])

    r3 = client.get(f"/api/backtests/{bid}/records/trades", params={"round": "R999"})
    assert r3.status_code == 200, r3.text
    assert r3.json()["total"] == 0

    # 不带 round → 返回全部成交（round 条件不生效）。
    r_all = client.get(f"/api/backtests/{bid}/records/trades")
    assert r_all.status_code == 200, r_all.text
    assert r_all.json()["total"] == len(report["trades"])


def test_records_endpoint_round_filter_ignores_legacy_trades(tmp_path, api):
    """旧报告成交行缺 round_id 键：按 round 过滤不命中，不带 round 仍全量返回。"""
    application, client = api
    report = _run_report(tmp_path)
    # 模拟旧报告：成交行没有 round_id 键（get 默认 None）。
    for t in report["trades"]:
        t.pop("round_id", None)
    bid = report["id"]
    application.state.storage.save_backtest(report)

    resp = client.get(f"/api/backtests/{bid}/records/trades", params={"round": "R001"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0

    resp_all = client.get(f"/api/backtests/{bid}/records/trades")
    assert resp_all.status_code == 200, resp_all.text
    assert resp_all.json()["total"] == len(report["trades"])
