"""DSR / PBO / 稳定性 / 结论判定的单测（纯计算，无 IO）。

覆盖：
- DSR 与独立实现（statistics.NormalDist）逐值一致；随 N 增大而下降；单 trial 中性；
- PBO 方向：过拟合矩阵 PBO 高、非过拟合矩阵 PBO 低；
- 稳定性：边际均值 / 邻域均值比 / plateau；
- summarize：robust / fragile / overfit 三种结论与 folds 明细。
"""

from __future__ import annotations

import math
import random
from statistics import NormalDist

import pytest

from app.optimization import (
    EULER_E,
    EULER_GAMMA,
    OVERFIT_THRESHOLDS,
    compute_dsr,
    compute_pbo,
    compute_stability,
    daily_returns_from_equity,
    extract_score,
    returns_stats,
    summarize,
)

# ---------------------------------------------------------------------------
# DSR
# ---------------------------------------------------------------------------


def test_dsr_matches_independent_formula():
    """与 Bailey & López de Prado 公式（statistics.NormalDist 独立实现）逐值一致。"""
    stats = {"n": 250, "mean": 0.001, "std": 0.01, "skew": 0.2, "kurt": 4.5}
    n_trials = 50
    normal = NormalDist()
    sharpe = stats["mean"] / stats["std"]
    sr0 = (
        (1 - EULER_GAMMA) * normal.inv_cdf(1 - 1 / n_trials)
        + EULER_GAMMA * normal.inv_cdf(1 - 1 / (n_trials * EULER_E))
    )
    denominator = 1 - stats["skew"] * sharpe + (stats["kurt"] - 1) / 4 * sharpe ** 2
    z = (sharpe - sr0) * math.sqrt(stats["n"] - 1) / math.sqrt(denominator)
    expected = normal.cdf(z)
    assert compute_dsr(stats, n_trials) == pytest.approx(expected, abs=1e-9)


def test_dsr_penalizes_more_trials():
    stats = {"n": 500, "mean": 0.0135, "std": 0.01, "skew": 0.0, "kurt": 3.0}
    few = compute_dsr(stats, 5)
    many = compute_dsr(stats, 500)
    assert 0.0 <= few <= 1.0 and 0.0 <= many <= 1.0
    assert many < few


def test_dsr_edge_cases():
    # 单 trial：不存在挑选偏差，返回 1.0（不构成过拟合证据）
    assert compute_dsr({"n": 100, "mean": 0.001, "std": 0.01}, 1) == 1.0
    # 无波动 / 样本不足：无法判定 → 0.0
    assert compute_dsr({"n": 100, "mean": 0.001, "std": 0.0}, 10) == 0.0
    assert compute_dsr({"n": 1, "mean": 0.001, "std": 0.01}, 10) == 0.0
    assert compute_dsr({}, 10) == 0.0


# ---------------------------------------------------------------------------
# PBO（CSCV）
# ---------------------------------------------------------------------------


def _overfit_matrix() -> list[list[float]]:
    """8 个策略：偶数组在偶数段赚钱、奇数组在奇数段赚钱（互相反相）。

    任一「一半 IS / 一半 OOS」划分里，IS 冠军必然来自占多数段的那一组，
    而它在 OOS 上恰是亏钱的那一组 → 排名靠后 → PBO 应很高。
    """
    rng = random.Random(20240101)
    days = 200
    matrix: list[list[float]] = []
    for strategy in range(8):
        row: list[float] = []
        for day in range(days):
            segment = day // 20
            sign = 1.0 if (strategy + segment) % 2 == 0 else -1.0
            row.append(sign * 0.004 + rng.gauss(0.0, 0.001))
        matrix.append(row)
    return matrix


def _clean_matrix() -> list[list[float]]:
    """8 个策略：漂移逐级递增 + 噪声。最优策略在 IS/OOS 都最优 → PBO 应很低。"""
    rng = random.Random(20240102)
    days = 200
    return [
        [0.0004 * strategy + rng.gauss(0.0, 0.002) for _ in range(days)]
        for strategy in range(8)
    ]


def test_pbo_high_for_overfit_matrix():
    result = compute_pbo(_overfit_matrix())
    assert result["n_strategies"] == 8
    assert result["n_combos"] == 252  # C(10, 5)
    assert len(result["logits"]) == 252
    assert result["pbo"] > 0.5


def test_pbo_low_for_clean_matrix():
    result = compute_pbo(_clean_matrix())
    assert result["pbo"] < 0.2
    assert all(isinstance(value, float) for value in result["logits"])


def test_pbo_validation():
    with pytest.raises(ValueError):
        compute_pbo([[0.01, 0.02, 0.03]])
    with pytest.raises(ValueError):
        compute_pbo([[0.01, 0.02], [0.01, 0.02]])


# ---------------------------------------------------------------------------
# 稳定性
# ---------------------------------------------------------------------------


def test_compute_stability_marginal_and_neighborhood():
    from app.optimization import parse_param_space

    space = parse_param_space({
        "price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]},
        "max_holding_days": {"type": "int", "values": [10, 20]},
    })
    scores = {
        (0.1, 10): 1.0, (0.1, 20): 0.9,
        (0.15, 10): 1.2, (0.15, 20): 1.1,
        (0.2, 10): 0.2, (0.2, 20): 0.1,
    }
    trials = [
        {"params": {"price_take_profit": tp, "max_holding_days": days}, "score": score}
        for (tp, days), score in scores.items()
    ]
    result = compute_stability(space, trials)
    marginal = result["marginal"]
    assert marginal["price_take_profit"]["0.1"] == pytest.approx(0.95)
    assert marginal["price_take_profit"]["0.15"] == pytest.approx(1.15)
    assert marginal["max_holding_days"]["10"] == pytest.approx(0.8)
    # 最优 (0.15, 10) 的邻域：(0.1,10)=0.95、(0.2,10)=0.15、(0.15,20)=0.7 → 均值 0.6 / 1.2
    assert result["neighbor_mean_ratio"] == pytest.approx(0.6 / 1.2, abs=1e-3)
    assert result["plateau"] is False


def test_compute_stability_flat_plateau():
    from app.optimization import parse_param_space

    space = parse_param_space({"price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]}})
    trials = [
        {"params": {"price_take_profit": 0.1}, "score": 1.0},
        {"params": {"price_take_profit": 0.15}, "score": 1.0},
        {"params": {"price_take_profit": 0.2}, "score": 1.0},
    ]
    result = compute_stability(space, trials)
    assert result["neighbor_mean_ratio"] == pytest.approx(1.0)
    assert result["plateau"] is True
    # 空输入不崩
    empty = compute_stability(space, [])
    assert empty["plateau"] is False and empty["marginal"] == {}


# ---------------------------------------------------------------------------
# 回测报告 → trial 载荷
# ---------------------------------------------------------------------------


def test_daily_returns_and_stats():
    curve = [{"equity": 100.0}, {"equity": 110.0}, {"equity": 99.0}, {"equity": 99.0}]
    returns = daily_returns_from_equity(curve)
    assert returns == [round(0.1, 6), round(-0.1, 6), 0.0]
    stats = returns_stats(returns)
    assert stats["n"] == 3
    assert stats["mean"] == pytest.approx(0.0, abs=1e-9)
    assert stats["kurt"] == pytest.approx(1.5, abs=1e-6)  # [-0.1,0,0.1] 的非超额峰度 = 1.5
    assert returns_stats([]) == {"n": 0, "mean": 0.0, "std": 0.0, "skew": 0.0, "kurt": 3.0}
    # 正态样本峰度接近 3
    rng = random.Random(7)
    normal_sample = [rng.gauss(0.0, 0.01) for _ in range(20000)]
    assert returns_stats(normal_sample)["kurt"] == pytest.approx(3.0, abs=0.15)


def test_extract_score_supported_keys():
    metrics = {"sharpe_ratio": 1.2, "calmar_ratio": 0.8, "annualized_return": 0.2,
               "total_return": 0.5}
    assert extract_score(metrics, "sharpe_ratio") == 1.2
    assert extract_score(metrics, "calmar_ratio") == 0.8
    assert extract_score(metrics, "annualized_return") == 0.2
    assert extract_score(metrics, "total_return") == 0.5
    assert extract_score({}, "sharpe_ratio") is None
    assert extract_score({"sharpe_ratio": float("nan")}, "sharpe_ratio") is None
    with pytest.raises(ValueError):
        extract_score(metrics, "win_rate")


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------

GOOD_STATS = {"n": 2000, "mean": 0.012, "std": 0.01, "skew": 0.0, "kurt": 3.0}


def _trial(trial_index, params, score, *, fold=0, is_oos=False, stats=None, daily=None):
    return {
        "fold_index": fold, "trial_index": trial_index, "params": params,
        "score": score, "metrics": {"sharpe_ratio": score},
        "returns_stats": dict(stats or GOOD_STATS),
        "daily_returns": list(daily or []), "is_oos": is_oos,
    }


def test_summarize_robust_grid():
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 0.50),
        _trial(1, {"price_take_profit": 0.15}, 0.49),
    ]
    summary = summarize("grid", "sharpe_ratio", trials, {})
    assert summary["method"] == "grid"
    assert summary["score"] == "sharpe_ratio"
    assert summary["n_trials"] == 2
    assert summary["best"]["params"] == {"price_take_profit": 0.1}
    assert summary["best"]["score"] == pytest.approx(0.50)
    assert summary["verdict"] == "robust"
    assert summary["verdict_reasons"] == []
    assert summary["dsr"] > 0.95
    assert summary["pbo"] is None  # 无日收益 → 不算 PBO
    assert summary["is_oos"] == {"is_sharpe": None, "oos_sharpe": None, "decay": None}
    assert summary["stability"]["plateau"] is True
    assert summary["thresholds"] == dict(OVERFIT_THRESHOLDS)
    assert summary["folds"] == []


def test_summarize_holdout_overfit_by_decay():
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 1.0),
        _trial(1, {"price_take_profit": 0.15}, 0.8),
        _trial(2, {"price_take_profit": 0.1}, 0.1, is_oos=True),
    ]
    summary = summarize(
        "holdout", "sharpe_ratio", trials,
        {"fold_windows": [{"fold": 0, "train": ["2024-01-01", "2024-06-30"],
                           "test": ["2024-07-01", "2024-12-31"]}]},
    )
    assert summary["is_oos"]["is_sharpe"] == pytest.approx(1.0)
    assert summary["is_oos"]["oos_sharpe"] == pytest.approx(0.1)
    assert summary["is_oos"]["decay"] == pytest.approx(0.1)
    assert summary["verdict"] == "overfit"
    assert any("decay" in reason for reason in summary["verdict_reasons"])
    assert summary["folds"] == [{
        "fold": 0, "train": ["2024-01-01", "2024-06-30"],
        "test": ["2024-07-01", "2024-12-31"],
        "best_params": {"price_take_profit": 0.1}, "is_score": 1.0, "oos_score": 0.1,
    }]


def test_summarize_holdout_fragile_by_decay():
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 1.0),
        _trial(1, {"price_take_profit": 0.1}, 0.4, is_oos=True),
    ]
    summary = summarize("holdout", "sharpe_ratio", trials, {})
    assert summary["is_oos"]["decay"] == pytest.approx(0.4)
    assert summary["verdict"] == "fragile"
    assert any("decay" in reason for reason in summary["verdict_reasons"])


def test_summarize_walk_forward_folds():
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 1.0, fold=0),
        _trial(1, {"price_take_profit": 0.15}, 0.6, fold=0),
        _trial(2, {"price_take_profit": 0.1}, 0.8, fold=0, is_oos=True),
        _trial(3, {"price_take_profit": 0.1}, 0.9, fold=1),
        _trial(4, {"price_take_profit": 0.15}, 1.1, fold=1),
        _trial(5, {"price_take_profit": 0.15}, 0.7, fold=1, is_oos=True),
    ]
    summary = summarize(
        "walk_forward", "sharpe_ratio", trials,
        {"fold_windows": [
            {"fold": 0, "train": ["2024-01-01", "2024-04-29"], "test": ["2024-04-30", "2024-06-28"]},
            {"fold": 1, "train": ["2024-04-30", "2024-08-27"], "test": ["2024-08-28", "2024-10-26"]},
        ]},
    )
    assert summary["n_trials"] == 4  # 只统计 IS 选择集
    assert len(summary["folds"]) == 2
    assert summary["folds"][0]["best_params"] == {"price_take_profit": 0.1}
    assert summary["folds"][1]["best_params"] == {"price_take_profit": 0.15}
    assert summary["folds"][1]["oos_score"] == pytest.approx(0.7)
    assert summary["is_oos"]["is_sharpe"] == pytest.approx(1.05)  # (1.0 + 1.1) / 2
    assert summary["is_oos"]["oos_sharpe"] == pytest.approx(0.75)  # (0.8 + 0.7) / 2
    assert summary["is_oos"]["decay"] == pytest.approx(0.75 / 1.05, abs=1e-6)


def test_summarize_overfit_by_dsr_and_pbo():
    weak = {"n": 200, "mean": 0.0005, "std": 0.01, "skew": 0.0, "kurt": 3.0}
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 0.05, stats=weak),
        _trial(1, {"price_take_profit": 0.15}, 0.01, stats=weak),
    ]
    summary = summarize("grid", "sharpe_ratio", trials, {})
    assert summary["dsr"] < OVERFIT_THRESHOLDS["dsr_overfit"]
    assert summary["verdict"] == "overfit"
    assert any("dsr" in reason for reason in summary["verdict_reasons"])

    # PBO：2 个反相策略，IS 冠军在 OOS 必垫底 → PBO = 1
    rng = random.Random(11)
    days = 100
    daily_a = [
        (0.004 if (day // 10) % 2 == 0 else -0.004) + rng.gauss(0, 0.0005)
        for day in range(days)
    ]
    daily_b = [-value for value in daily_a]
    trials_pbo = [
        _trial(0, {"price_take_profit": 0.1}, 1.0, daily=daily_a),
        _trial(1, {"price_take_profit": 0.15}, 0.9, daily=daily_b),
    ]
    summary_pbo = summarize("grid", "sharpe_ratio", trials_pbo, {})
    assert summary_pbo["pbo"]["pbo"] == pytest.approx(1.0)
    assert summary_pbo["verdict"] == "overfit"
    assert any("pbo" in reason for reason in summary_pbo["verdict_reasons"])


def test_summarize_fragile_by_stability():
    # 最优参数孤峰：邻域均值远低于最优 → fragile（DSR/PBO 全通过）
    trials = [
        _trial(0, {"price_take_profit": 0.1}, 0.2),
        _trial(1, {"price_take_profit": 0.15}, 1.0),
        _trial(2, {"price_take_profit": 0.2}, 0.2),
    ]
    summary = summarize("grid", "sharpe_ratio", trials, {})
    assert summary["stability"]["neighbor_mean_ratio"] < 0.8
    assert summary["verdict"] == "fragile"
    assert any("neighbor_mean_ratio" in reason for reason in summary["verdict_reasons"])


def test_summarize_requires_successful_trials():
    with pytest.raises(ValueError):
        summarize("grid", "sharpe_ratio", [], {})
    with pytest.raises(ValueError):
        summarize("grid", "sharpe_ratio", [_trial(0, {"price_take_profit": 0.1}, None)], {})
