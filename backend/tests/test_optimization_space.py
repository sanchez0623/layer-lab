"""参数空间 / 网格展开 / 随机采样 / walk-forward 切分的单测（纯计算，无 IO）。

覆盖：
- 字段白名单与禁止字段；
- 候选值必须能构造合法 StrategyConfig（非法 400）；
- 组合数上限；
- grid/random 数量与 seed 可复现；
- walk-forward 折边界无重叠（rolling / expanding）。
"""

from __future__ import annotations

import pytest

from app.optimization import (
    DEFAULT_MAX_TRIALS,
    OPTIMIZABLE_FIELD_NAMES,
    ParamSpace,
    expand_grid,
    make_walk_forward_folds,
    parse_param_space,
    sample_random,
    validate_param_space,
)

SPACE = {
    "price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]},
    "max_holding_days": {"type": "int", "values": [10, 20]},
}


def test_parse_param_space_accepts_whitelist_fields():
    space = parse_param_space(SPACE)
    assert isinstance(space, ParamSpace)
    assert space.names == ["price_take_profit", "max_holding_days"]
    assert space.size() == 6
    assert space.fields["price_take_profit"].values == (0.1, 0.15, 0.2)
    assert space.fields["max_holding_days"].values == (10, 20)


def test_parse_param_space_rejects_forbidden_fields():
    for field in ("commission_rate", "slippage_bps", "limit_pct", "installment_amounts",
                  "etf_symbol", "etf_defensive_symbols", "atr_period", "vwap_drawdown"):
        with pytest.raises(ValueError):
            parse_param_space({field: {"type": "float", "values": [0.1]}})


def test_parse_param_space_rejects_unknown_fields():
    with pytest.raises(ValueError, match="白名单"):
        parse_param_space({"not_a_real_field": {"type": "int", "values": [1]}})


def test_parse_param_space_requires_values_or_range():
    with pytest.raises(ValueError):
        parse_param_space({"price_take_profit": {"type": "float"}})
    with pytest.raises(ValueError):
        parse_param_space({})


def test_range_form_expands_inclusive():
    space = parse_param_space({
        "max_holding_days": {"range": [10, 30], "step": 10},
        "price_take_profit": {"range": [0.1, 0.3], "step": 0.1},
    })
    assert space.fields["max_holding_days"].values == (10, 20, 30)
    assert space.fields["max_holding_days"].type == "int"
    assert space.fields["price_take_profit"].values == (0.1, 0.2, 0.3)
    assert space.fields["price_take_profit"].type == "float"
    with pytest.raises(ValueError):
        parse_param_space({"max_holding_days": {"range": [30, 10], "step": 1}})
    with pytest.raises(ValueError):
        parse_param_space({"max_holding_days": {"range": [1, 5], "step": 0}})


def test_validate_rejects_illegal_candidate_value():
    # price_take_profit 必须 (0,1]：5.0 非法 → 源头 400
    bad = parse_param_space({"price_take_profit": {"type": "float", "values": [0.15, 5.0]}})
    with pytest.raises(ValueError, match="price_take_profit"):
        validate_param_space(bad, {})
    # max_holding_days 必须 1~250
    bad_days = parse_param_space({"max_holding_days": {"type": "int", "values": [0, 500]}})
    with pytest.raises(ValueError, match="max_holding_days"):
        validate_param_space(bad_days, {})


def test_validate_rejects_combination_over_limit():
    big = {
        "price_take_profit": {"type": "float", "values": [0.1, 0.12, 0.15, 0.18, 0.2]},
        "max_holding_days": {"type": "int", "values": [10, 20, 30, 40, 50]},
        "force_exit_holding_days": {"type": "int", "values": [0, 5, 10, 20, 30]},
    }
    space = parse_param_space(big)
    assert space.size() == 125
    with pytest.raises(ValueError, match="超过上限"):
        validate_param_space(space, {}, max_trials=100)
    # 上限内通过
    assert validate_param_space(space, {}, max_trials=125).size() == 125
    assert DEFAULT_MAX_TRIALS == 2000


def test_validate_accepts_valid_space():
    space = validate_param_space(parse_param_space(SPACE), {}, 2000)
    assert space.size() == 6


def test_expand_grid_is_cartesian_and_ordered():
    combos = expand_grid(parse_param_space(SPACE))
    assert len(combos) == 6
    assert combos[0] == {"price_take_profit": 0.1, "max_holding_days": 10}
    assert combos[1] == {"price_take_profit": 0.1, "max_holding_days": 20}
    assert combos[-1] == {"price_take_profit": 0.2, "max_holding_days": 20}
    # 不重复
    assert len({tuple(sorted(item.items())) for item in combos}) == 6


def test_sample_random_is_reproducible_and_distinct():
    space = parse_param_space({
        "price_take_profit": {"type": "float", "values": [0.1, 0.12, 0.15, 0.18, 0.2]},
        "max_holding_days": {"type": "int", "values": [10, 20, 30, 40]},
        "force_exit_holding_days": {"type": "int", "values": [0, 5, 10]},
    })
    first = sample_random(space, 5, seed=42)
    second = sample_random(space, 5, seed=42)
    assert first == second
    assert len(first) == 5
    assert len({tuple(sorted(item.items())) for item in first}) == 5
    assert sample_random(space, 5, seed=7) != first
    # n 超过组合总数 → 返回完整网格（顺序确定）
    assert len(sample_random(space, 999, seed=1)) == space.size() == 60


def test_param_schema_exposes_whitelist_grouped():
    from app.domain import StrategyConfig
    from app.optimization import OPTIMIZABLE_FIELDS, param_schema

    schema = param_schema()
    assert schema["groups"] == list(OPTIMIZABLE_FIELDS.keys())
    names = [item["name"] for item in schema["fields"]]
    assert names == list(OPTIMIZABLE_FIELD_NAMES)
    by_name = {item["name"]: item for item in schema["fields"]}
    defaults = StrategyConfig()
    for name in OPTIMIZABLE_FIELD_NAMES:
        assert by_name[name]["default"] == getattr(defaults, name)
    assert by_name["price_take_profit"]["type"] == "float"
    assert by_name["max_holding_days"]["group"] == "止盈止损"
    assert by_name["installment_pattern"]["options"][0] == "tier_increasing"


# ---------------------------------------------------------------------------
# walk-forward 折
# ---------------------------------------------------------------------------


def test_walk_forward_rolling_folds_do_not_overlap():
    folds = make_walk_forward_folds("2024-01-01", "2024-12-31", 120, 60, "rolling")
    assert len(folds) >= 2
    for fold in folds:
        assert fold["train_end"] < fold["test_start"]
    for previous, current in zip(folds, folds[1:]):
        # 测试段首尾相接、训练窗整体前移，既不重叠也不留空档
        assert current["test_start"] > previous["test_end"]
        assert current["train_end"] > previous["train_end"]
    # 滚动窗口长度固定
    from datetime import date

    lengths = {
        (date.fromisoformat(f["train_end"]) - date.fromisoformat(f["train_start"])).days
        for f in folds
    }
    assert lengths == {119}  # 120 个自然日（含首尾）


def test_walk_forward_expanding_keeps_train_start():
    folds = make_walk_forward_folds("2024-01-01", "2024-12-31", 120, 60, "expanding")
    assert folds[0]["train_start"] == "2024-01-01"
    assert all(fold["train_start"] == "2024-01-01" for fold in folds)
    assert folds[0]["train_end"] < folds[1]["train_end"]
    assert all(fold["train_end"] < fold["test_start"] for fold in folds)
    # 展开窗口：训练区间随每折增长
    from datetime import date

    spans = [
        (date.fromisoformat(f["train_end"]) - date.fromisoformat(f["train_start"])).days
        for f in folds
    ]
    assert spans == sorted(spans) and spans[-1] > spans[0]


def test_walk_forward_folds_limit_and_validation():
    folds = make_walk_forward_folds("2024-01-01", "2024-12-31", 60, 30, "rolling", folds=2)
    assert len(folds) == 2
    with pytest.raises(ValueError):
        make_walk_forward_folds("2024-01-01", "2024-12-31", 0, 30)
    with pytest.raises(ValueError):
        make_walk_forward_folds("2024-01-01", "2024-12-31", 60, 30, "sliding")
    # 区间太短，切不出任何折
    with pytest.raises(ValueError):
        make_walk_forward_folds("2024-01-01", "2024-02-01", 120, 60)
