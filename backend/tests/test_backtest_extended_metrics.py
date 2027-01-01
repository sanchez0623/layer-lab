"""回测报告扩展指标单测：资金加权年化（XIRR）/ 净值水下时长 / 稳健性版本。

覆盖：
- ``xirr_annualized``：单笔投入 + 期末回流（与时间加权年化一致）、中途出金回流
  （出金抬高 XIRR）、无符号变化现金流返回 None、日期不足两条返回 None；
- ``underwater_stats``：峰→谷→收复的最长水下区间（交易日 + 自然日）、全程水下、
  从未水下、期末仍处水下、空曲线兜底；
- ``performance_metrics`` 三个新键一并返回：``xirr_annualized`` / ``robustness`` /
  ``underwater``，稳健性版本同时剔除「最大 3 笔盈利」+「最大 3 笔亏损」轮次后重算；
- XIRR 提现口径回归：有逐笔提现明细时期末现金流用剩余权益 final_equity（提现只按
  提现日计一次）；无逐笔明细但 total_withdrawn>0 时用 adjusted_final 兜底；无提现不变；
- 旧报告（metrics 缺三键）GET 详情时按权益曲线补算；xirr_annualized 与 robustness
  一律按当前口径重算刷新。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.backtest import performance_metrics, underwater_stats, xirr_annualized
from app.main import create_app


def _point(date: str, equity: float) -> dict:
    return {
        "date": date, "equity": equity, "cash": 0.0, "market_value": 0.0,
        "invested": 0.0, "drawdown": 0.0, "position_qty": 0,
    }


def _round(rid: str, pnl: float, status: str = "CLOSED") -> dict:
    return {"id": rid, "status": status, "pnl": pnl}


# ------------------------------------------------------------- XIRR ----

def test_xirr_single_inflow_matches_time_weighted_annualized():
    """单笔期初投入 + 期末一次回流：XIRR 与两点时间加权年化完全一致。"""
    # 100 万 → 一年后 110 万：年化 10%。
    flows = [("2025-01-01", -1_000_000.0), ("2026-01-01", 1_100_000.0)]
    assert xirr_annualized(flows) == pytest.approx(0.10, abs=1e-6)


def test_xirr_with_interim_withdrawal_exceeds_time_weighted():
    """中途盈利出金回流：XIRR 高于只看期初期末的时间加权口径。

    期初投 100 万，半年后出金 20 万（盈利落袋），年末权益 90 万（另有 20 万已离场）。
    时间加权只看 (90+? ) 会低估；XIRR 把 20 万按半年折现，资金实际回报更高。
    """
    flows = [
        ("2025-01-01", -1_000_000.0),
        ("2025-07-01", 200_000.0),
        ("2026-01-01", 900_000.0),
    ]
    xirr = xirr_annualized(flows)
    time_weighted = 900_000.0 / 1_000_000.0 - 1  # 只看期末权益会误判为亏损
    assert xirr is not None
    assert xirr > time_weighted
    # 总回流 110 万 > 投入 100 万，XIRR 必为正。
    assert xirr > 0


def test_xirr_returns_none_without_sign_change():
    """现金流无符号变化（全正或全负）：无根，返回 None 让前端降级隐藏。"""
    assert xirr_annualized([("2025-01-01", 100.0), ("2025-06-01", 200.0)]) is None
    assert xirr_annualized([("2025-01-01", -100.0), ("2025-06-01", -50.0)]) is None


def test_xirr_returns_none_for_fewer_than_two_points():
    assert xirr_annualized([("2025-01-01", -100.0)]) is None
    assert xirr_annualized([]) is None


def test_xirr_negative_return_is_negative():
    """亏损账户：期末回流低于投入，XIRR 为负。"""
    flows = [("2025-01-01", -1_000_000.0), ("2026-01-01", 800_000.0)]
    assert xirr_annualized(flows) == pytest.approx(-0.20, abs=1e-6)


# ------------------------------------------- XIRR 提现口径回归 ----

def test_performance_metrics_xirr_with_withdrawals_uses_final_equity():
    """有逐笔提现明细：XIRR 期末用剩余权益 final_equity，提现只按提现日计一次。

    期初 100 万，半年后提现 20 万（盈利出金），年末剩余权益 90 万。
    新口径现金流 = [(-100 万, 期初), (+20 万, 提现日), (+90 万, 期末)]；
    旧口径期末误用 adjusted_final=110 万（已把提现加回），同一笔 20 万被计两次。
    """
    curve = [
        _point("2025-01-01", 1_000_000.0),
        _point("2025-07-01", 1_000_000.0),
        _point("2026-01-01", 900_000.0),
    ]
    withdrawals = [{"date": "2025-07-01", "amount": 200_000.0, "period_profit": 200_000.0}]
    metrics = performance_metrics(
        curve, 1_000_000.0, [], [], total_fees=0.0, t_net_profit=0.0,
        max_invested=1_000_000.0, max_float_loss=0.0, buy_hold_return=0.0,
        total_withdrawn=200_000.0, withdrawn_count=1, withdrawals=withdrawals,
    )
    expected_new = xirr_annualized([
        ("2025-01-01", -1_000_000.0),
        ("2025-07-01", 200_000.0),
        ("2026-01-01", 900_000.0),
    ])
    old_double_counted = xirr_annualized([
        ("2025-01-01", -1_000_000.0),
        ("2025-07-01", 200_000.0),
        ("2026-01-01", 1_100_000.0),
    ])
    assert metrics["xirr_annualized"] == pytest.approx(expected_new)
    assert metrics["xirr_annualized"] != pytest.approx(old_double_counted)
    # 提现被计两次会把 XIRR 抬高，新口径必须严格低于旧口径。
    assert metrics["xirr_annualized"] < old_double_counted
    # 顶层收益口径仍把盈利出金加回（钱已落袋），不受 XIRR 口径影响。
    assert metrics["profit_withdrawn"] == pytest.approx(200_000.0)
    assert metrics["net_profit"] == pytest.approx(100_000.0)


@pytest.mark.parametrize("withdrawals", [None, []])
def test_performance_metrics_xirr_falls_back_to_adjusted_final_without_details(withdrawals):
    """无逐笔提现明细但 total_withdrawn>0：期末用 adjusted_final 兜底，提现不丢失。

    期初 100 万，年末剩余权益 90 万，另有 20 万提现无日期可入流。
    只能并入期末：[-100 万, +110 万] → 年化 10%；若误用 final_equity 会变成 -10%。
    """
    curve = [_point("2025-01-01", 1_000_000.0), _point("2026-01-01", 900_000.0)]
    metrics = performance_metrics(
        curve, 1_000_000.0, [], [], total_fees=0.0, t_net_profit=0.0,
        max_invested=1_000_000.0, max_float_loss=0.0, buy_hold_return=0.0,
        total_withdrawn=200_000.0, withdrawn_count=1, withdrawals=withdrawals,
    )
    assert metrics["xirr_annualized"] == pytest.approx(
        xirr_annualized([("2025-01-01", -1_000_000.0), ("2026-01-01", 1_100_000.0)])
    )
    assert metrics["xirr_annualized"] == pytest.approx(0.10, abs=1e-6)
    # 若兜底误用 final_equity（90 万），XIRR 会变成 -10%，提现就被丢了。
    assert metrics["xirr_annualized"] != pytest.approx(-0.10, abs=1e-6)


def test_performance_metrics_xirr_unchanged_without_withdrawals():
    """无提现：XIRR 仍为期初 -initial_cash 与期末 +final_equity 两点年化，与修复前一致。"""
    curve = [
        _point("2025-01-01", 1_000_000.0),
        _point("2025-07-01", 1_050_000.0),
        _point("2026-01-01", 1_100_000.0),
    ]
    metrics = _metrics(curve, [])
    assert metrics["xirr_annualized"] == pytest.approx(
        xirr_annualized([("2025-01-01", -1_000_000.0), ("2026-01-01", 1_100_000.0)])
    )
    assert metrics["xirr_annualized"] == pytest.approx(0.10, abs=1e-6)
    # 无出金时 XIRR 与时间加权两点年化相同。
    assert metrics["xirr_annualized"] == pytest.approx(metrics["annualized_return"], abs=1e-9)


# -------------------------------------------------------- underwater ----

def test_underwater_stats_measures_longest_peak_to_recovery():
    """经典水下区间：涨→跌破峰值→持续水下→收复，统计最长那一段。"""
    curve = [
        _point("2025-01-02", 100.0),  # 峰值起点
        _point("2025-01-03", 110.0),  # 新高
        _point("2025-01-06", 99.0),   # 跌破峰值 → 水下第 1 天
        _point("2025-01-07", 95.0),   # 水下第 2 天
        _point("2025-01-08", 105.0),  # 收复 110? 没有 → 仍水下
        _point("2025-01-09", 111.0),  # 创新高 → 水下结束
        _point("2025-01-10", 112.0),
    ]
    stats = underwater_stats(curve)
    # 01-06/07/08 三天水下（01-09 收复）。
    assert stats["longest_underwater_days"] == 3
    assert stats["longest_underwater_start"] == "2025-01-06"
    assert stats["longest_underwater_end"] == "2025-01-09"
    assert stats["longest_underwater_calendar_days"] == 3
    assert stats["underwater_days"] == 3
    assert stats["underwater_ratio"] == pytest.approx(3 / 7)
    assert stats["currently_underwater"] is False
    assert stats["current_drawdown_days"] == 0


def test_underwater_stats_still_underwater_at_end():
    """期末仍处水下：currently_underwater=True，末段计为当前回撤天数。"""
    curve = [
        _point("2025-01-02", 100.0),
        _point("2025-01-03", 120.0),  # 峰值
        _point("2025-01-06", 110.0),  # 水下
        _point("2025-01-07", 105.0),  # 水下
    ]
    stats = underwater_stats(curve)
    assert stats["currently_underwater"] is True
    assert stats["current_drawdown_days"] == 2
    assert stats["longest_underwater_days"] == 2
    assert stats["longest_underwater_end"] == "2025-01-07"


def test_underwater_stats_never_underwater():
    """全程创新高：从未水下，所有计数为 0。"""
    curve = [_point("2025-01-02", 100.0), _point("2025-01-03", 110.0), _point("2025-01-06", 120.0)]
    stats = underwater_stats(curve)
    assert stats["longest_underwater_days"] == 0
    assert stats["underwater_days"] == 0
    assert stats["currently_underwater"] is False
    assert stats["underwater_ratio"] == 0.0


def test_underwater_stats_empty_curve():
    stats = underwater_stats([])
    assert stats["longest_underwater_days"] == 0
    assert stats["currently_underwater"] is False


# ------------------------------------------------------ robustness ----

def _metrics(curve: list[dict], rounds: list[dict], *, initial: float = 1_000_000.0) -> dict:
    return performance_metrics(
        curve, initial, rounds, [], total_fees=0.0, t_net_profit=0.0,
        max_invested=initial, max_float_loss=0.0, buy_hold_return=0.0,
    )


def test_performance_metrics_returns_extended_keys():
    curve = [_point("2025-01-02", 1_000_000.0), _point("2025-06-30", 1_100_000.0), _point("2025-12-31", 1_200_000.0)]
    rounds = [_round("R001", 60_000.0), _round("R002", 40_000.0), _round("R003", -10_000.0)]
    metrics = _metrics(curve, rounds)

    assert "xirr_annualized" in metrics
    assert metrics["xirr_annualized"] is not None
    assert "robustness" in metrics and "underwater" in metrics
    robustness = metrics["robustness"]
    assert robustness["excluded_top3_win_pnl"] == pytest.approx(100_000.0)  # 60k + 40k
    assert robustness["excluded_top3_loss_pnl"] == pytest.approx(-10_000.0)
    # 净利 20 万 - 最大3笔盈利(10 万) - 最大3笔亏损(-1 万) = 11 万 → 稳健版净利被削减。
    assert robustness["net_profit"] == pytest.approx(110_000.0)
    assert robustness["net_profit"] < metrics["net_profit"]


def test_robustness_excludes_top3_wins_and_top3_losses():
    """稳健性口径：同时剔最大 3 笔盈利与最大 3 笔亏损，双向看收益成色。

    净利 = 8 万 + 3 万 - 2 万 = 9 万；
    最大 3 笔盈利 = 8 万 + 3 万 = 11 万；最大 3 笔亏损 = -2 万（只有一笔）；
    稳健版净利 = 9 万 - 11 万 - (-2 万) = 0 → 收益完全靠少数极端项撑起。
    """
    curve = [_point("2025-01-02", 1_000_000.0), _point("2025-12-31", 1_090_000.0)]
    rounds = [_round("R001", 80_000.0), _round("R002", 30_000.0), _round("R003", -20_000.0)]
    metrics = _metrics(curve, rounds)

    assert metrics["net_profit"] == pytest.approx(90_000.0)
    robustness = metrics["robustness"]
    assert robustness["excluded_top3_win_pnl"] == pytest.approx(110_000.0)
    assert robustness["excluded_top3_loss_pnl"] == pytest.approx(-20_000.0)
    assert robustness["net_profit"] == pytest.approx(0.0)
    assert robustness["total_return"] == pytest.approx(0.0)  # 剔完归零 → 靠极端项撑起


def test_robustness_with_no_wins_only_excludes_losses():
    """无盈利轮次：只有亏损端参与剔除，剔完等于完整口径（亏损全被加回）。"""
    curve = [_point("2025-01-02", 1_000_000.0), _point("2025-12-31", 950_000.0)]
    rounds = [_round("R001", -30_000.0), _round("R002", -20_000.0)]
    metrics = _metrics(curve, rounds)

    assert metrics["net_profit"] == pytest.approx(-50_000.0)
    robustness = metrics["robustness"]
    assert robustness["excluded_top3_win_pnl"] == 0.0
    assert robustness["excluded_top3_loss_pnl"] == pytest.approx(-50_000.0)
    # 净利 -5 万 - 0 - (-5 万) = 0。
    assert robustness["net_profit"] == pytest.approx(0.0)


def test_robustness_combines_top3_wins_and_losses():
    """双向剔除合并在同一口径里：净利同时减 top3 盈利、减（负的）top3 亏损。

    净利 = 8 万 + 6 万 - 5 万 - 3 万 - 1 万 - 0.5 万 = 4.5 万；
    最大 3 笔盈利 = 8 万 + 6 万 = 14 万；最大 3 笔亏损 = -5 万 + -3 万 + -1 万 = -9 万；
    稳健版净利 = 4.5 万 - 14 万 - (-9 万) = -0.5 万 → 剔掉极端盈利后转负。
    """
    curve = [_point("2025-01-02", 1_000_000.0), _point("2025-12-31", 1_045_000.0)]
    rounds = [
        _round("R001", 80_000.0), _round("R002", 60_000.0),
        _round("R003", -50_000.0), _round("R004", -30_000.0),
        _round("R005", -10_000.0), _round("R006", -5_000.0),
    ]
    metrics = _metrics(curve, rounds)

    assert metrics["net_profit"] == pytest.approx(45_000.0)
    robustness = metrics["robustness"]
    assert robustness["excluded_top3_win_pnl"] == pytest.approx(140_000.0)  # 8 万 + 6 万
    assert robustness["excluded_top3_loss_pnl"] == pytest.approx(-90_000.0)  # -5 万 + -3 万 + -1 万
    assert robustness["net_profit"] == pytest.approx(-5_000.0)  # 4.5 万 - 14 万 + 9 万


def test_robustness_with_no_losses_equals_full():
    """无亏损轮次：剔亏损项为 0，稳健版只减 top3 盈利。"""
    curve = [_point("2025-01-02", 1_000_000.0), _point("2025-12-31", 1_120_000.0)]
    rounds = [_round("R001", 80_000.0), _round("R002", 40_000.0)]
    metrics = _metrics(curve, rounds)

    robustness = metrics["robustness"]
    assert robustness["excluded_top3_loss_pnl"] == 0.0
    assert robustness["excluded_top3_win_pnl"] == pytest.approx(120_000.0)
    assert robustness["net_profit"] == pytest.approx(metrics["net_profit"] - 120_000.0)


# ------------------------------------------------- read-time backfill ----

@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


def test_old_report_backfills_extended_metrics_on_read(api):
    """旧报告 payload 缺三键：GET 详情时按权益曲线补算，历史报告同样可见。"""
    application, client = api
    curve = [
        _point("2025-01-02", 1_000_000.0),
        _point("2025-06-30", 1_100_000.0),
        _point("2025-12-31", 1_050_000.0),
    ]
    report = {
        "id": "bt-old", "name": "旧报告", "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00", "config": {"initial_cash": 1_000_000.0},
        "metrics": {"initial_cash": 1_000_000.0, "monthly": [{"month": "2025-01"}]},
        "equity_curve": curve, "trades": [], "orders": [], "rounds": [],
        "events": [], "warnings": [], "withdrawals": [],
        "data_info": {"mode": "funnel_rotation"},
    }
    application.state.storage.save_backtest(report)

    body = client.get("/api/backtests/bt-old").json()
    assert body["metrics"]["xirr_annualized"] is not None
    assert "robustness" in body["metrics"]
    assert "underwater" in body["metrics"]
    # 期末 105 万 < 峰值 110 万 → 期末仍处水下。
    assert body["metrics"]["underwater"]["currently_underwater"] is True


def test_new_report_refreshes_stale_xirr_and_robustness_on_read(api):
    """读取端点：xirr / robustness 一律按当前口径重算整体替换；underwater 等仍 setdefault。"""
    application, client = api
    report = {
        "id": "bt-new", "name": "新报告", "status": "COMPLETED",
        "created_at": "2026-06-01T00:00:00", "config": {"initial_cash": 1_000_000.0},
        "metrics": {
            "initial_cash": 1_000_000.0, "total_fees": 0.0, "t_net_profit": 0.0,
            "max_invested": 1_000_000.0, "max_float_loss": 0.0, "buy_hold_return": 0.0,
            # 存一个「旧口径」的 xirr（随便写的陈旧值），读取时应被当前口径重算刷新，
            # 而不是原样保留。
            "xirr_annualized": 0.42,
            # 存一个「陈旧口径」的 robustness（缺 excluded_top3_loss_pnl），读取时
            # 应被当前口径（剔 top3 盈利+亏损）重算刷新，而不是原样保留。
            "robustness": {"excluded_top3_win_pnl": 0.0, "net_profit": 1.0},
            "underwater": {"longest_underwater_days": 7},
        },
        "equity_curve": [_point("2025-01-02", 1_000_000.0), _point("2025-12-31", 1_200_000.0)],
        "trades": [], "orders": [], "rounds": [], "events": [], "warnings": [],
        "data_info": {"mode": "funnel_rotation"},
    }
    application.state.storage.save_backtest(report)

    body = client.get("/api/backtests/bt-new").json()
    # xirr 一律重算：无提现 → 期初 -100 万、期末 +120 万两点年化，覆盖陈旧的 0.42。
    expected_xirr = xirr_annualized([("2025-01-02", -1_000_000.0), ("2025-12-31", 1_200_000.0)])
    assert body["metrics"]["xirr_annualized"] == pytest.approx(expected_xirr)
    assert body["metrics"]["xirr_annualized"] != pytest.approx(0.42)
    assert body["metrics"]["underwater"] == {"longest_underwater_days": 7}  # setdefault
    # robustness 一律重算：无轮次 → 无盈利/亏损可剔 → 净利 = 完整净利 20 万。
    rb = body["metrics"]["robustness"]
    assert rb["excluded_top3_win_pnl"] == 0.0
    assert rb["excluded_top3_loss_pnl"] == 0.0
    assert rb["net_profit"] == pytest.approx(200_000.0)


def test_old_report_with_withdrawals_refreshes_xirr_to_new_caliber(api):
    """存量报告带逐笔提现、metrics 存着旧口径 XIRR：读取时刷新为「期末用剩余权益」的新值。"""
    application, client = api
    curve = [
        _point("2025-01-01", 1_000_000.0),
        _point("2025-07-01", 1_000_000.0),
        _point("2026-01-01", 900_000.0),
    ]
    withdrawals = [{"date": "2025-07-01", "amount": 200_000.0, "period_profit": 200_000.0}]
    old_xirr = xirr_annualized([
        ("2025-01-01", -1_000_000.0),
        ("2025-07-01", 200_000.0),
        ("2026-01-01", 1_100_000.0),  # 旧口径：期末误用 adjusted_final
    ])
    new_xirr = xirr_annualized([
        ("2025-01-01", -1_000_000.0),
        ("2025-07-01", 200_000.0),
        ("2026-01-01", 900_000.0),  # 新口径：期末用剩余权益 final_equity
    ])
    assert old_xirr is not None and new_xirr is not None
    report = {
        "id": "bt-old-xirr", "name": "旧口径 XIRR", "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00", "config": {"initial_cash": 1_000_000.0},
        "metrics": {
            "initial_cash": 1_000_000.0, "total_fees": 0.0, "t_net_profit": 0.0,
            "max_invested": 1_000_000.0, "max_float_loss": 0.0, "buy_hold_return": 0.0,
            "total_withdrawn": 200_000.0, "withdrawn_count": 1,
            "xirr_annualized": old_xirr,
            "robustness": {}, "underwater": {},
        },
        "equity_curve": curve, "trades": [], "orders": [], "rounds": [],
        "events": [], "warnings": [], "withdrawals": withdrawals,
        "data_info": {"mode": "funnel_rotation"},
    }
    application.state.storage.save_backtest(report)

    body = client.get("/api/backtests/bt-old-xirr").json()
    assert body["metrics"]["xirr_annualized"] == pytest.approx(new_xirr)
    assert body["metrics"]["xirr_annualized"] != pytest.approx(old_xirr)
    assert body["metrics"]["xirr_annualized"] < old_xirr


def test_old_report_robustness_recomputed_to_current(api):
    """旧报告 robustness 是老口径（剔最佳月+top3盈利）：读取时按当前口径重算刷新。"""
    application, client = api
    curve = [
        _point("2025-01-02", 1_000_000.0),
        _point("2025-12-31", 1_120_000.0),
    ]
    report = {
        "id": "bt-pre-311", "name": "旧报告", "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00", "config": {"initial_cash": 1_000_000.0},
        "metrics": {
            "initial_cash": 1_000_000.0, "total_fees": 0.0, "t_net_profit": 0.0,
            "max_invested": 1_000_000.0, "max_float_loss": 0.0, "buy_hold_return": 0.0,
            # 老 robustness：还带 excluded_best_month_pnl（已废弃字段）。
            "robustness": {
                "excluded_best_month_pnl": 0.0, "excluded_top3_win_pnl": 0.0,
                "net_profit": 1.0, "total_return": 0.2, "annualized_return": 0.2,
            },
        },
        "equity_curve": curve, "trades": [], "orders": [],
        # 一个盈利轮 + 一个亏损轮：重算后应同时剔 top3 盈利与 top3 亏损。
        "rounds": [_round("R001", 150_000.0), _round("R002", -30_000.0)],
        "events": [], "warnings": [], "withdrawals": [],
        "data_info": {"mode": "funnel_rotation"},
    }
    application.state.storage.save_backtest(report)

    body = client.get("/api/backtests/bt-pre-311").json()
    rb = body["metrics"]["robustness"]
    # 新口径字段到位，废弃的 excluded_best_month_pnl 已不在。
    assert "excluded_best_month_pnl" not in rb
    assert rb["excluded_top3_win_pnl"] == pytest.approx(150_000.0)
    assert rb["excluded_top3_loss_pnl"] == pytest.approx(-30_000.0)
    # 净利 12 万 - 15 万 - (-3 万) = 0。
    assert rb["net_profit"] == pytest.approx(0.0)
