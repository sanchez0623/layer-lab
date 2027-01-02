"""参数优化与过拟合防护：纯计算（无 IO、无数据库、无行情依赖）。

职责边界（对齐 AGENTS.md 架构原则）：
- **只做计算**：参数空间解析/展开、walk-forward 切分、DSR、PBO、稳定性、结论判定。
  任何数据库写入、任务线程、HTTP 都放在 ``optimization_jobs.py`` / ``main.py``。
- **单一真相源**：可优化字段白名单直接引用 ``StrategyConfig`` 的真实字段与默认值；
  候选值合法性一律用 ``StrategyConfig.from_dict`` 校验，不在本模块复刻校验规则。
- **复用回测引擎**：本模块不跑回测，只消费回测报告（``metrics`` / ``equity_curve``）。

主要入口：
- :data:`OPTIMIZABLE_FIELDS` / :data:`FORBIDDEN_FIELDS` / :data:`FIELD_META`
- :func:`parse_param_space` / :func:`validate_param_space`
- :func:`expand_grid` / :func:`sample_random`
- :func:`make_walk_forward_folds`
- :func:`compute_dsr` / :func:`compute_pbo` / :func:`compute_stability`
- :func:`summarize`
"""

from __future__ import annotations

import itertools
import json
import math
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import mean as _mean
from typing import Any, Iterable, Sequence

from .domain import FEE_RATE_FIELDS, INSTALLMENT_PATTERNS, StrategyConfig

# ---------------------------------------------------------------------------
# 1) 可优化字段白名单（按分组）与禁止优化字段
# ---------------------------------------------------------------------------

OPTIMIZABLE_FIELDS: dict[str, tuple[str, ...]] = {
    "做T": (
        "enable_t", "t_order_amount", "t_min_amplitude", "t_min_turnover",
        "t_max_turnover", "t_min_expected_net_spread", "t_target_net_spread",
        "t_exit_cutoff", "t_entry_start", "t_min_base_entries", "t_deep_drop_pct",
        "t_daily_count", "t_stop_loss_pct",
    ),
    "加仓": (
        "installment_pattern", "installment_scale_mode", "installment_scale_floor",
        "max_stock_position_amount", "right_drawdown", "min_add_gap_days",
        "right_drawdown_max_adds", "right_drawdown_gap_days", "add_tier_strict",
        "max_invested_pct",
    ),
    "止盈止损": (
        "price_armed", "price_disarm", "price_take_profit", "account_take_profit",
        "stop_loss_pct", "stop_loss_mode", "stop_loss_atr_mult", "stop_loss_atr_floor",
        "stop_loss_atr_cap", "trailing_take_profit_enabled", "trailing_drawdown_pct",
        "trailing_atr_adaptive", "trailing_atr_cap", "max_holding_days",
        "max_holding_mode", "holding_tp_override", "force_exit_holding_days",
        "stop_loss_anchor", "deep_loss_threshold",
    ),
    "ETF": (
        "etf_beta_enabled", "etf_position_pct", "etf_entry_ma_days", "etf_exit_ma_days",
        "etf_hard_stop_pct", "etf_entry_max_deviation", "etf_reentry_cooldown_days",
        "etf_beta_coexist", "etf_entry_require_exit_ma", "etf_defensive_enabled",
        "etf_defensive_exit_ma_days", "etf_defensive_hard_stop_pct",
        "etf_defensive_budget_pct",
    ),
}

OPTIMIZABLE_FIELD_NAMES: tuple[str, ...] = tuple(
    name for group in OPTIMIZABLE_FIELDS.values() for name in group
)

# 明确禁止优化的字段：费率/滑点/成交约束会改变「资金成本口径」而不是策略逻辑，
# 费率字段还与全局 fee_config 单一真相源冲突（优化后无法复现到模拟盘）。
FORBIDDEN_FIELDS: tuple[str, ...] = tuple(FEE_RATE_FIELDS) + (
    "slippage_bps", "volume_participation", "slippage_model", "impact_coefficient",
    "limit_pct", "atr_period", "divergence_ticks", "vwap_drawdown",
    "installment_amounts", "etf_symbol", "etf_defensive_symbols",
)

# 字段元信息（UI 参数面板用）：label / 类型 / 合理范围 / 枚举选项。
# 类型只作展示提示（bool/int/float/choice）；真正的合法性校验走 StrategyConfig。
FIELD_META: dict[str, dict[str, Any]] = {
    # -- 做T ----------------------------------------------------------------
    "enable_t": {"label": "启用做T", "type": "bool"},
    "t_order_amount": {"label": "做T金额（已废弃，仅兼容）", "type": "float", "min": 0, "max": 10_000_000},
    "t_min_amplitude": {"label": "做T最小振幅", "type": "float", "min": 0.001, "max": 0.5},
    "t_min_turnover": {"label": "做T最小换手", "type": "float", "min": 0.0, "max": 0.5},
    "t_max_turnover": {"label": "做T最大换手", "type": "float", "min": 0.0, "max": 1.0},
    "t_min_expected_net_spread": {"label": "做T最小期望净利", "type": "float", "min": 0.001, "max": 0.5},
    "t_target_net_spread": {"label": "做T净利止盈", "type": "float", "min": 0.001, "max": 0.5},
    "t_exit_cutoff": {"label": "做T尾盘截止", "type": "choice", "options": ["14:40", "14:45", "14:50", "14:55", "15:00"]},
    "t_entry_start": {"label": "做T入场起点", "type": "choice", "options": [None, "10:00", "10:30", "11:00", "13:00"]},
    "t_min_base_entries": {"label": "做T底仓笔数门槛", "type": "int", "min": 1, "max": 16},
    "t_deep_drop_pct": {"label": "深跌做T阈值", "type": "float", "min": 0.0, "max": 0.5},
    "t_daily_count": {"label": "做T每日次数上限", "type": "int", "min": 1, "max": 20},
    "t_stop_loss_pct": {"label": "做T止损", "type": "float", "min": -0.5, "max": 0.0},
    # -- 加仓 ----------------------------------------------------------------
    "installment_pattern": {"label": "加仓模式", "type": "choice", "options": list(INSTALLMENT_PATTERNS)},
    "installment_scale_mode": {"label": "规模口径", "type": "choice", "options": ["fixed", "equity"]},
    "installment_scale_floor": {"label": "规模下限倍数", "type": "float", "min": 0.1, "max": 1.0},
    "max_stock_position_amount": {"label": "单只持仓上限", "type": "float", "min": 0, "max": 100_000_000},
    "right_drawdown": {"label": "右侧回撤加仓阈值", "type": "float", "min": 0.005, "max": 0.5},
    "min_add_gap_days": {"label": "最小加仓间隔（交易日）", "type": "int", "min": 1, "max": 30},
    "right_drawdown_max_adds": {"label": "回撤加仓次数上限", "type": "int", "min": 1, "max": 10},
    "right_drawdown_gap_days": {"label": "回撤加仓间隔（交易日）", "type": "int", "min": 1, "max": 10},
    "add_tier_strict": {"label": "分档严格度", "type": "bool"},
    "max_invested_pct": {"label": "单轮个股敞口上限", "type": "float", "min": 0.05, "max": 1.0},
    # -- 止盈止损 ------------------------------------------------------------
    "price_armed": {"label": "价格轨 Armed 阈值", "type": "float", "min": 0.01, "max": 1.0},
    "price_disarm": {"label": "价格轨解除阈值", "type": "float", "min": 0.01, "max": 1.0},
    "price_take_profit": {"label": "价格轨止盈", "type": "float", "min": 0.01, "max": 1.0},
    "account_take_profit": {"label": "账户轨止盈", "type": "float", "min": 0.01, "max": 1.0},
    "stop_loss_pct": {"label": "硬止损", "type": "float", "min": -0.5, "max": 0.0},
    "stop_loss_mode": {"label": "止损模式", "type": "choice", "options": ["fixed", "atr"]},
    "stop_loss_atr_mult": {"label": "ATR 止损倍数", "type": "float", "min": 0.5, "max": 6.0},
    "stop_loss_atr_floor": {"label": "ATR 止损下限", "type": "float", "min": 0.01, "max": 1.0},
    "stop_loss_atr_cap": {"label": "ATR 止损上限", "type": "float", "min": 0.01, "max": 1.0},
    "trailing_take_profit_enabled": {"label": "两段式止盈", "type": "bool"},
    "trailing_drawdown_pct": {"label": "trailing 回撤阈值", "type": "float", "min": 0.005, "max": 0.9},
    "trailing_atr_adaptive": {"label": "trailing ATR 自适应", "type": "bool"},
    "trailing_atr_cap": {"label": "trailing ATR 上限", "type": "float", "min": 0.01, "max": 1.0},
    "max_holding_days": {"label": "超期天数阈值", "type": "int", "min": 1, "max": 250},
    "max_holding_mode": {"label": "超期处理模式", "type": "choice", "options": ["unarmed_clear", "tp_override"]},
    "holding_tp_override": {"label": "超期降阈止盈", "type": "float", "min": 0.01, "max": 1.0},
    "force_exit_holding_days": {"label": "强制持仓天数", "type": "int", "min": 0, "max": 250},
    "stop_loss_anchor": {"label": "止损锚", "type": "choice", "options": ["avg_cost", "first_entry"]},
    "deep_loss_threshold": {"label": "深亏记录阈值", "type": "float", "min": -0.9, "max": 0.0},
    # -- ETF -----------------------------------------------------------------
    "etf_beta_enabled": {"label": "启用 ETF beta 腿", "type": "bool"},
    "etf_position_pct": {"label": "ETF 仓位占比", "type": "float", "min": 0.02, "max": 1.0},
    "etf_entry_ma_days": {"label": "ETF 入场均线", "type": "int", "min": 2, "max": 250},
    "etf_exit_ma_days": {"label": "ETF 出场均线", "type": "int", "min": 2, "max": 250},
    "etf_hard_stop_pct": {"label": "ETF 硬止损", "type": "float", "min": 0.005, "max": 0.9},
    "etf_entry_max_deviation": {"label": "ETF 不追高偏离", "type": "float", "min": 0.0, "max": 0.9},
    "etf_reentry_cooldown_days": {"label": "ETF 再入场冷却（交易日）", "type": "int", "min": 0, "max": 60},
    "etf_beta_coexist": {"label": "ETF 与个股并存", "type": "bool"},
    "etf_entry_require_exit_ma": {"label": "入场要求站上出场均线", "type": "bool"},
    "etf_defensive_enabled": {"label": "启用补位 ETF", "type": "bool"},
    "etf_defensive_exit_ma_days": {"label": "补位 ETF 出场均线", "type": "int", "min": 2, "max": 250},
    "etf_defensive_hard_stop_pct": {"label": "补位 ETF 硬止损", "type": "float", "min": 0.005, "max": 0.9},
    "etf_defensive_budget_pct": {"label": "补位 ETF 预算占比", "type": "float", "min": 0.0, "max": 0.7},
}

# 评分键：一律取回测报告 ``metrics`` 里的同名键（单一真相源）。
SCORE_FIELDS: tuple[str, ...] = (
    "sharpe_ratio", "calmar_ratio", "annualized_return", "total_return",
)

# trial 落库的 metrics 摘要键（不落完整 metrics / equity_curve，避免单行过大）。
SUMMARY_METRIC_KEYS: tuple[str, ...] = (
    "initial_cash", "final_equity", "net_profit", "total_return", "annualized_return",
    "max_drawdown", "sharpe_ratio", "calmar_ratio", "volatility", "win_rate",
    "profit_factor", "total_rounds", "total_trades", "total_fees", "exposure",
    "max_invested",
)

# 判定阈值（单一真相源；前端展示与 summarize 共用）。
OVERFIT_THRESHOLDS: dict[str, float] = {
    "oos_score_floor": 0.0,       # OOS 评分 <= 0 → 过拟合
    "decay_overfit": 0.3,         # OOS/IS 衰减 < 0.3 → 过拟合
    "decay_fragile": 0.5,         # 0.3 <= 衰减 < 0.5 → 脆弱
    "dsr_overfit": 0.9,           # DSR < 0.9 → 过拟合
    "dsr_fragile": 0.95,          # 0.9 <= DSR < 0.95 → 脆弱
    "pbo_overfit": 0.5,           # PBO > 0.5 → 过拟合
    "pbo_fragile": 0.3,           # 0.3 < PBO <= 0.5 → 脆弱
    "neighbor_mean_floor": 0.8,   # 邻域均值 / 最优 < 0.8 → 脆弱（尖峰参数）
}

DEFAULT_MAX_TRIALS = 2000
MAX_EXPAND_COMBOS = 200_000  # expand_grid 的硬上限（防呆，正常被 max_trials 拦在前面）

# Bailey & López de Prado DSR 常数
EULER_GAMMA = 0.5772156649015329
EULER_E = 2.718281828


# ---------------------------------------------------------------------------
# 2) 小工具：数值/JSON 归一化
# ---------------------------------------------------------------------------


def finite_or_none(value: Any) -> float | None:
    """把数值归一成 JSON 安全值：None / NaN / inf / 非数值 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _json_key(value: Any) -> str:
    """边际均值字典的键（JSON 键必须是字符串）。"""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _parse_date(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"日期格式必须为 YYYY-MM-DD：{value!r}") from exc


def _iso(day: date) -> str:
    return day.isoformat()


# ---------------------------------------------------------------------------
# 3) 参数空间：解析 / 校验 / 展开 / 采样
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParamSpec:
    """单个可优化字段的候选值集合。"""

    name: str
    type: str
    values: tuple[Any, ...]


@dataclass(frozen=True)
class ParamSpace:
    """参数空间：有序的 ``字段 → 候选值`` 映射。"""

    fields: dict[str, ParamSpec]

    @property
    def names(self) -> list[str]:
        return list(self.fields)

    def size(self) -> int:
        total = 1
        for spec in self.fields.values():
            total *= max(1, len(spec.values))
        return total


def _coerce_value(name: str, value: Any, value_type: str) -> Any:
    """按字段类型把候选值归一（bool/int/float/choice），类型不合法直接抛错。"""
    if value_type == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
            return value.strip().lower() in ("true", "1")
        raise ValueError(f"字段 {name} 的候选值 {value!r} 不是布尔值")
    if value_type == "int":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"字段 {name} 的候选值 {value!r} 不是整数")
        if float(value) != int(value):
            raise ValueError(f"字段 {name} 的候选值 {value!r} 不是整数")
        return int(value)
    if value_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"字段 {name} 的候选值 {value!r} 不是数值")
        return float(value)
    # choice：保留原值（可为 str / None）
    return value


def _infer_type(values: Sequence[Any]) -> str:
    if not values:
        raise ValueError("候选值不能为空")
    if all(isinstance(v, bool) for v in values):
        return "bool"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        return "int"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return "float"
    return "choice"


def _range_values(name: str, raw_range: Any, raw_step: Any, raw_type: Any) -> tuple[str, list[Any]]:
    """解析 ``{'range': [a, b], 'step': s}`` 形式。"""
    if not isinstance(raw_range, (list, tuple)) or len(raw_range) != 2:
        raise ValueError(f"字段 {name} 的 range 必须是 [下限, 上限] 两个数")
    low, high = raw_range
    if isinstance(low, bool) or isinstance(high, bool) or not isinstance(low, (int, float)) \
            or not isinstance(high, (int, float)):
        raise ValueError(f"字段 {name} 的 range 上下限必须是数值")
    if float(low) > float(high):
        raise ValueError(f"字段 {name} 的 range 下限 {low} 不能大于上限 {high}")
    inferred = raw_type if raw_type in ("int", "float") else (
        "int" if isinstance(low, int) and isinstance(high, int) else "float"
    )
    if raw_step is None:
        step: Any = 1 if inferred == "int" else round(max((float(high) - float(low)) / 10.0, 1e-6), 10)
    else:
        if isinstance(raw_step, bool) or not isinstance(raw_step, (int, float)) or float(raw_step) <= 0:
            raise ValueError(f"字段 {name} 的 step 必须是正数")
        step = raw_step
    values: list[Any] = []
    if inferred == "int":
        if float(step) != int(step):
            raise ValueError(f"字段 {name} 是整数型，step 必须为整数")
        step_int = int(step)
        for item in range(int(low), int(high) + 1, step_int):
            values.append(item)
    else:
        step_float = float(step)
        count = int(math.floor((float(high) - float(low)) / step_float + 1e-9))
        for index in range(count + 1):
            values.append(round(float(low) + index * step_float, 10))
    return inferred, values


def parse_param_space(space: dict[str, Any] | None) -> ParamSpace:
    """解析参数空间（只做格式/白名单/类型校验，不做组合数上限与配置合法性校验）。

    字段格式（二选一）::

        {"type": "float|int|bool|choice", "values": [...]}
        {"range": [a, b], "step": s}

    字段必须在 :data:`OPTIMIZABLE_FIELDS` 白名单内，否则 ValueError（端点 → 400）。
    """
    if not isinstance(space, dict) or not space:
        raise ValueError("param_space 必须是非空对象（至少声明一个可优化字段）")
    fields: dict[str, ParamSpec] = {}
    allowed = set(OPTIMIZABLE_FIELD_NAMES)
    forbidden = set(FORBIDDEN_FIELDS)
    for name, raw in space.items():
        if name in forbidden:
            raise ValueError(f"字段 {name} 属于禁止优化项（费率/成交约束/标的代码），不能优化")
        if name not in allowed:
            raise ValueError(f"字段 {name} 不在可优化白名单内")
        if not isinstance(raw, dict):
            raise ValueError(f"字段 {name} 的参数空间必须是对象")
        if "values" in raw:
            raw_values = raw.get("values")
            if not isinstance(raw_values, (list, tuple)) or not raw_values:
                raise ValueError(f"字段 {name} 的 values 必须是非空数组")
            value_type = raw.get("type") or _infer_type(list(raw_values))
            if value_type not in ("float", "int", "bool", "choice"):
                raise ValueError(f"字段 {name} 的 type 必须是 float/int/bool/choice 之一")
            values = [_coerce_value(name, item, value_type) for item in raw_values]
        elif "range" in raw:
            value_type, values = _range_values(name, raw.get("range"), raw.get("step"), raw.get("type"))
        else:
            raise ValueError(f"字段 {name} 必须提供 values 或 range")
        if not values:
            raise ValueError(f"字段 {name} 展开后没有任何候选值")
        # 去重（保序）
        seen: list[Any] = []
        for item in values:
            if item not in seen:
                seen.append(item)
        fields[name] = ParamSpec(name=name, type=value_type, values=tuple(seen))
    return ParamSpace(fields=fields)


def validate_param_space(
    space: ParamSpace | dict[str, Any] | None,
    base_config: dict[str, Any] | StrategyConfig | None = None,
    max_trials: int = DEFAULT_MAX_TRIALS,
) -> ParamSpace:
    """完整校验：白名单 + 组合数上限 + 每个候选值都能构造合法 ``StrategyConfig``。

    任一候选值非法即抛 ValueError（端点 → 400），保证「非法配置不会进入队列」。
    """
    parsed = space if isinstance(space, ParamSpace) else parse_param_space(space)
    limit = max(1, int(max_trials or DEFAULT_MAX_TRIALS))
    size = parsed.size()
    if size > limit:
        raise ValueError(
            f"参数组合数 {size} 超过上限 {limit}（可减少候选值或调大 max_trials）"
        )
    base: dict[str, Any] = {}
    if isinstance(base_config, StrategyConfig):
        base = base_config.to_dict()
    elif isinstance(base_config, dict):
        base = dict(base_config)
    for spec in parsed.fields.values():
        for value in spec.values:
            candidate = {**base, spec.name: value}
            try:
                StrategyConfig.from_dict(candidate)
            except ValueError as exc:
                raise ValueError(
                    f"字段 {spec.name} 的候选值 {value!r} 非法：{exc}"
                ) from exc
    return parsed


def expand_grid(space: ParamSpace | dict[str, Any]) -> list[dict[str, Any]]:
    """笛卡尔积展开（字段/候选值都按声明顺序，结果确定）。"""
    parsed = space if isinstance(space, ParamSpace) else parse_param_space(space)
    names = parsed.names
    sizes = [len(parsed.fields[name].values) for name in names]
    total = 1
    for size in sizes:
        total *= max(1, size)
    if total > MAX_EXPAND_COMBOS:
        raise ValueError(f"参数组合数 {total} 过大（上限 {MAX_EXPAND_COMBOS}），请用 random 方法采样")
    combos = itertools.product(*(parsed.fields[name].values for name in names))
    return [dict(zip(names, combo)) for combo in combos]


def sample_random(
    space: ParamSpace | dict[str, Any], n: int, seed: int | None = None,
) -> list[dict[str, Any]]:
    """随机采样 ``n`` 个互不相同的组合；同一个 seed 结果可复现。

    ``n`` 不小于组合总数时直接返回完整网格（顺序确定，便于复现）。
    """
    parsed = space if isinstance(space, ParamSpace) else parse_param_space(space)
    combos = expand_grid(parsed)
    want = max(1, int(n or 1))
    if want >= len(combos):
        return combos
    rng = random.Random(0 if seed is None else int(seed))
    indices = sorted(rng.sample(range(len(combos)), want))
    return [combos[index] for index in indices]


# ---------------------------------------------------------------------------
# 4) walk-forward 切分
# ---------------------------------------------------------------------------


def make_walk_forward_folds(
    start: str | date,
    end: str | date,
    train_days: int,
    test_days: int,
    window: str = "rolling",
    folds: int | None = None,
) -> list[dict[str, str]]:
    """把 ``[start, end]`` 切成若干 walk-forward 折，保证 ``train_end < test_start``（无重叠）。

    - ``rolling``：训练窗长度固定为 ``train_days``，每次向前平移 ``test_days``；
    - ``expanding``：训练起点固定为 ``start``，训练窗随每折累加 ``test_days``。

    返回 ``[{train_start, train_end, test_start, test_end}]``（YYYY-MM-DD 字符串）。
    """
    start_day = _parse_date(start)
    end_day = _parse_date(end)
    if end_day < start_day:
        raise ValueError("结束日期不能早于开始日期")
    train_len = int(train_days or 0)
    test_len = int(test_days or 0)
    if train_len <= 0 or test_len <= 0:
        raise ValueError("train_days 与 test_days 必须为正整数")
    if window not in ("rolling", "expanding"):
        raise ValueError("window 必须是 rolling 或 expanding 之一")
    max_folds = int(folds) if folds else None
    if max_folds is not None and max_folds <= 0:
        raise ValueError("folds 必须为正整数（或留空表示不限）")

    result: list[dict[str, str]] = []
    train_start = start_day
    train_end = start_day + timedelta(days=train_len - 1)
    while True:
        test_start = train_end + timedelta(days=1)
        test_end = test_start + timedelta(days=test_len - 1)
        if test_end > end_day:
            break
        result.append({
            "train_start": _iso(train_start), "train_end": _iso(train_end),
            "test_start": _iso(test_start), "test_end": _iso(test_end),
        })
        if max_folds is not None and len(result) >= max_folds:
            break
        if window == "rolling":
            train_start = test_start
            train_end = train_start + timedelta(days=train_len - 1)
        else:  # expanding
            train_end = test_end
    if not result:
        raise ValueError(
            f"区间 {start}~{end} 长度不足，切不出任何 walk-forward 折"
            f"（train_days={train_len}, test_days={test_len}）"
        )
    return result


# ---------------------------------------------------------------------------
# 5) 回测报告 → trial 摘要（日收益 / 收益统计）
# ---------------------------------------------------------------------------


def daily_returns_from_equity(equity_curve: Iterable[dict[str, Any]]) -> list[float]:
    """由 ``equity_curve`` 相邻权益比值算日收益（保留 6 位小数）。"""
    equities = [finite_or_none(point.get("equity")) for point in (equity_curve or [])]
    returns: list[float] = []
    previous: float | None = None
    for value in equities:
        if value is None:
            continue
        if previous is not None and previous > 0:
            returns.append(round(value / previous - 1.0, 6))
        previous = value
    return returns


def returns_stats(returns: Sequence[float]) -> dict[str, Any]:
    """日收益的 n/mean/std/skew/kurt（kurt 为**非超额**峰度，正态 = 3）。"""
    values = [float(item) for item in (returns or []) if item is not None and math.isfinite(float(item))]
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": 0.0, "std": 0.0, "skew": 0.0, "kurt": 3.0}
    mean = _mean(values)
    if n < 2:
        return {"n": n, "mean": mean, "std": 0.0, "skew": 0.0, "kurt": 3.0}
    variance = sum((item - mean) ** 2 for item in values) / (n - 1)
    std = math.sqrt(variance) if variance > 0 else 0.0
    if std <= 0:
        return {"n": n, "mean": mean, "std": 0.0, "skew": 0.0, "kurt": 3.0}
    m2 = sum((item - mean) ** 2 for item in values) / n
    m3 = sum((item - mean) ** 3 for item in values) / n
    m4 = sum((item - mean) ** 4 for item in values) / n
    skew = m3 / (m2 ** 1.5) if m2 > 0 else 0.0
    kurt = m4 / (m2 ** 2) if m2 > 0 else 3.0
    return {
        "n": n, "mean": round(mean, 10), "std": round(std, 10),
        "skew": round(skew, 10), "kurt": round(kurt, 10),
    }


def metrics_summary(metrics: dict[str, Any] | None) -> dict[str, Any]:
    """回测 metrics → 落库摘要（只保留关键标量，且 JSON 安全）。"""
    source = metrics if isinstance(metrics, dict) else {}
    return {key: finite_or_none(source.get(key)) for key in SUMMARY_METRIC_KEYS if key in source}


def trial_payload(report: dict[str, Any]) -> dict[str, Any]:
    """回测报告 → 单 trial 落库载荷（metrics 摘要 + returns_stats + daily_returns）。"""
    metrics = report.get("metrics") if isinstance(report, dict) else {}
    returns = daily_returns_from_equity(report.get("equity_curve") or [])
    return {
        "metrics": metrics_summary(metrics),
        "returns_stats": returns_stats(returns),
        "daily_returns": returns,
    }


def extract_score(metrics: dict[str, Any] | None, score_key: str) -> float | None:
    """从 metrics 取评分（sharpe_ratio / calmar_ratio / annualized_return / total_return）。"""
    if score_key not in SCORE_FIELDS:
        raise ValueError(f"不支持的评分键：{score_key}（可选 {', '.join(SCORE_FIELDS)}）")
    return finite_or_none((metrics or {}).get(score_key))


# ---------------------------------------------------------------------------
# 6) DSR（Bailey & López de Prado, 2014）
# ---------------------------------------------------------------------------


def _norm_cdf(value: float) -> float:
    """标准正态分布 CDF（用 math.erf 实现，不依赖 scipy）。"""
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _norm_ppf(probability: float) -> float:
    """标准正态分布分位数（二分法求逆，精度 1e-15 量级）。"""
    if not 0.0 < probability < 1.0:
        raise ValueError("分位数概率必须在 (0,1) 内")
    low, high = -40.0, 40.0
    for _ in range(200):
        mid = (low + high) / 2.0
        if _norm_cdf(mid) < probability:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def compute_dsr(returns_stats_map: dict[str, Any], n_trials: int) -> float:
    """Deflated Sharpe Ratio：把「试了 N 次挑最好」的选择偏差扣掉。

    公式（Bailey & López de Prado 2014）：:

        SR̂  = mean / std                     （日频，逐期）
        SR0 = (1-γ)·Z⁻¹(1-1/N) + γ·Z⁻¹(1-1/(N·e))
        DSR = Z( (SR̂-SR0)·√(T-1) / √(1 - γ3·SR̂ + (γ4-1)/4·SR̂²) )

    其中 T = 样本天数，γ3 = 偏度，γ4 = 峰度（非超额，正态 = 3）。
    ``n_trials`` 为本次搜索尝试的配置总数（越大 SR0 越高，DSR 越低）。
    """
    stats = returns_stats_map or {}
    n = int(stats.get("n") or 0)
    mean = float(stats.get("mean") or 0.0)
    std = float(stats.get("std") or 0.0)
    trials = int(n_trials or 0)
    if n < 2 or std <= 0:
        return 0.0
    if trials < 2:
        # 只试了一次，不存在「挑选偏差」，DSR 不构成过拟合证据。
        return 1.0
    sharpe = mean / std
    skew = float(stats.get("skew") or 0.0)
    kurt = float(stats.get("kurt") if stats.get("kurt") is not None else 3.0)
    sr0 = (
        (1.0 - EULER_GAMMA) * _norm_ppf(1.0 - 1.0 / trials)
        + EULER_GAMMA * _norm_ppf(1.0 - 1.0 / (trials * EULER_E))
    )
    denominator = 1.0 - skew * sharpe + (kurt - 1.0) / 4.0 * sharpe * sharpe
    if denominator <= 1e-12:
        denominator = 1e-12
    z = (sharpe - sr0) * math.sqrt(n - 1) / math.sqrt(denominator)
    return _norm_cdf(z)


# ---------------------------------------------------------------------------
# 7) PBO（CSCV, Bailey et al. 2015）
# ---------------------------------------------------------------------------


def compute_pbo(daily_returns_matrix: Sequence[Sequence[float]], segments: int = 10) -> dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation 估计回测过拟合概率。

    ``daily_returns_matrix``：每行一个策略的日收益序列（长度取各行最短）。

    做法：把时间轴等分 ``S`` 段（默认 10），枚举全部 ``C(S, S/2)`` 种「一半作 IS、
    一半作 OOS」的划分；每种划分下在 IS 上挑 Sharpe 最高的策略，看它在 OOS 上的
    名次 ω = rank/(N+1)（rank 1 = OOS 最差），λ = ln(ω/(1-ω))。
    ``PBO = P(λ < 0)``：IS 冠军在 OOS 上落到后半区（劣于中位数）的比例。

    返回 ``{'pbo', 'n_combos', 'n_strategies', 'logits'}``。
    """
    rows = [[float(item) for item in row] for row in (daily_returns_matrix or []) if row]
    if len(rows) < 2:
        raise ValueError("PBO 至少需要 2 个策略的日收益序列")
    length = min(len(row) for row in rows)
    if length < 4:
        raise ValueError("PBO 需要至少 4 个交易日样本")
    seg = max(2, min(int(segments or 10), length))
    if seg % 2:
        seg -= 1  # 需要能对半切
    if seg < 2:
        raise ValueError("样本太短，无法切分 PBO 段")
    block = length // seg
    usable = block * seg
    # 每策略逐段 sum / sumsq（O(N·T) 预处理，之后每种划分 O(N·S) 即可算 Sharpe）。
    seg_sums: list[list[float]] = []
    seg_sqs: list[list[float]] = []
    for row in rows:
        trimmed = row[:usable]
        sums = [0.0] * seg
        sqs = [0.0] * seg
        for index, value in enumerate(trimmed):
            bucket = index // block
            sums[bucket] += value
            sqs[bucket] += value * value
        seg_sums.append(sums)
        seg_sqs.append(sqs)

    def _sharpe(total: float, total_sq: float, count: int) -> float:
        if count < 2:
            return float("-inf")
        mean = total / count
        variance = (total_sq - total * total / count) / (count - 1)
        if variance <= 0:
            return float("-inf")
        return mean / math.sqrt(variance)

    n_strategies = len(rows)
    half = seg // 2
    is_count = half * block
    oos_count = (seg - half) * block
    logits: list[float] = []
    for is_indices in itertools.combinations(range(seg), half):
        is_set = set(is_indices)
        oos_indices = [index for index in range(seg) if index not in is_set]
        is_scores: list[float] = []
        oos_scores: list[float] = []
        for row_index in range(n_strategies):
            sums = seg_sums[row_index]
            sqs = seg_sqs[row_index]
            is_sum = sum(sums[index] for index in is_indices)
            is_sq = sum(sqs[index] for index in is_indices)
            oos_sum = sum(sums[index] for index in oos_indices)
            oos_sq = sum(sqs[index] for index in oos_indices)
            is_scores.append(_sharpe(is_sum, is_sq, is_count))
            oos_scores.append(_sharpe(oos_sum, oos_sq, oos_count))
        best = max(range(n_strategies), key=lambda index: (is_scores[index], -index))
        best_oos = oos_scores[best]
        # rank 1 = OOS 最差（升序名次），ω 越小说明 IS 冠军在 OOS 越差。
        rank = 1 + sum(1 for score in oos_scores if score < best_oos)
        omega = rank / (n_strategies + 1)
        if omega <= 0 or omega >= 1:
            omega = min(max(omega, 1e-9), 1 - 1e-9)
        logits.append(math.log(omega / (1.0 - omega)))
    n_combos = len(logits)
    pbo = sum(1 for value in logits if value < 0) / n_combos if n_combos else 0.0
    return {
        "pbo": round(pbo, 6),
        "n_combos": n_combos,
        "n_strategies": n_strategies,
        "logits": [round(value, 6) for value in logits],
    }


# ---------------------------------------------------------------------------
# 8) 稳定性（边际均值 + 邻域均值比 + plateau）
# ---------------------------------------------------------------------------


def compute_stability(
    space: ParamSpace | dict[str, Any] | None,
    trials: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """参数稳定性：网格边际均值、最优参数邻域均值比、plateau 判定。

    - ``marginal``：每个字段按候选值分组的平均评分（其余字段取平均）；
    - ``neighbor_mean_ratio``：最优参数在各字段 ±1 步邻域的边际均值 / 最优评分；
    - ``plateau``：邻域均值比 ≥ :data:`OVERFIT_THRESHOLDS` 的 ``neighbor_mean_floor``。
    """
    scored = [trial for trial in (trials or []) if finite_or_none(trial.get("score")) is not None]
    if not scored:
        return {"neighbor_mean_ratio": 0.0, "plateau": False, "marginal": {}}
    best = max(scored, key=lambda trial: float(trial["score"]))
    best_params = dict(best.get("params") or {})
    best_score = float(best["score"])

    # 字段顺序与候选值：优先用 space，缺省时按 trials 里出现的值推导。
    field_values: dict[str, list[Any]] = {}
    if isinstance(space, ParamSpace):
        for name, spec in space.fields.items():
            field_values[name] = list(spec.values)
    else:
        parsed = parse_param_space(space) if isinstance(space, dict) and space else None
        if parsed is not None:
            for name, spec in parsed.fields.items():
                field_values[name] = list(spec.values)
    for trial in scored:
        for name, value in (trial.get("params") or {}).items():
            bucket = field_values.setdefault(name, [])
            if value not in bucket:
                bucket.append(value)

    marginal: dict[str, dict[str, float]] = {}
    for name in field_values:
        groups: dict[str, list[float]] = {}
        for trial in scored:
            params = trial.get("params") or {}
            if name not in params:
                continue
            groups.setdefault(_json_key(params[name]), []).append(float(trial["score"]))
        if groups:
            marginal[name] = {
                key: round(sum(values) / len(values), 10) for key, values in groups.items()
            }

    neighbor_scores: list[float] = []
    for name, values in field_values.items():
        if name not in best_params:
            continue
        best_value = best_params[name]
        try:
            position = values.index(best_value)
        except ValueError:
            continue
        for step in (-1, 1):
            index = position + step
            if 0 <= index < len(values):
                key = _json_key(values[index])
                value = (marginal.get(name) or {}).get(key)
                if value is not None:
                    neighbor_scores.append(float(value))
    if neighbor_scores:
        neighbor_mean = sum(neighbor_scores) / len(neighbor_scores)
        ratio = neighbor_mean / best_score if best_score > 0 else 0.0
    else:
        ratio = 1.0  # 没有邻域可比较（单点空间）：不构成「尖峰参数」证据
    ratio = round(max(0.0, ratio), 6) if math.isfinite(ratio) else 0.0
    return {
        "neighbor_mean_ratio": ratio,
        "plateau": bool(ratio >= OVERFIT_THRESHOLDS["neighbor_mean_floor"]),
        "marginal": marginal,
    }


# ---------------------------------------------------------------------------
# 9) 结论汇总（verdict / DSR / PBO / 稳定性 / 折明细）
# ---------------------------------------------------------------------------


def _fold_best(trials: Sequence[dict[str, Any]], fold_index: int) -> dict[str, Any] | None:
    candidates = [
        trial for trial in trials
        if int(trial.get("fold_index") or 0) == fold_index
        and not trial.get("is_oos")
        and finite_or_none(trial.get("score")) is not None
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda trial: float(trial["score"]))


def _fold_oos(trials: Sequence[dict[str, Any]], fold_index: int) -> dict[str, Any] | None:
    for trial in trials:
        if int(trial.get("fold_index") or 0) == fold_index and trial.get("is_oos"):
            return trial
    return None


def summarize(
    method: str,
    score: str,
    trials: Sequence[dict[str, Any]],
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一次优化任务的全部 trial 汇总成结论（前端/导出共用的单一结构）。

    ``trials`` 每条至少含：``fold_index / trial_index / params / score / metrics /
    returns_stats / daily_returns / is_oos``；``base`` 可带 ``fold_windows``（每折的
    train/test 区间）用于拼出 ``folds`` 明细。
    """
    base = base if isinstance(base, dict) else {}
    all_trials = list(trials or [])
    selection = [
        trial for trial in all_trials
        if not trial.get("is_oos") and finite_or_none(trial.get("score")) is not None
    ]
    if not selection:
        raise ValueError("没有任何成功的 trial，无法汇总结论")
    best = max(selection, key=lambda trial: float(trial["score"]))
    best_score = float(best["score"])
    n_trials = len(selection)

    # -- IS/OOS 衰减 ------------------------------------------------------
    is_score: float | None = None
    oos_score: float | None = None
    decay: float | None = None
    fold_windows = list(base.get("fold_windows") or [])
    folds: list[dict[str, Any]] = []
    if method in ("holdout", "walk_forward"):
        if method == "holdout":
            oos_trial = _fold_oos(all_trials, 0)
            is_score = best_score
            oos_score = finite_or_none((oos_trial or {}).get("score"))
            window = fold_windows[0] if fold_windows else {"train": None, "test": None}
            folds.append({
                "fold": 0, "train": window.get("train"), "test": window.get("test"),
                "best_params": best.get("params"), "is_score": is_score, "oos_score": oos_score,
            })
        else:
            is_values: list[float] = []
            oos_values: list[float] = []
            for fold in fold_windows:
                index = int(fold.get("fold") or 0)
                fold_best = _fold_best(all_trials, index)
                oos_trial = _fold_oos(all_trials, index)
                fold_is = finite_or_none((fold_best or {}).get("score"))
                fold_oos = finite_or_none((oos_trial or {}).get("score"))
                if fold_is is not None:
                    is_values.append(float(fold_is))
                if fold_oos is not None:
                    oos_values.append(float(fold_oos))
                folds.append({
                    "fold": index,
                    "train": fold.get("train"),
                    "test": fold.get("test"),
                    "best_params": (fold_best or {}).get("params"),
                    "is_score": fold_is,
                    "oos_score": fold_oos,
                })
            is_score = round(sum(is_values) / len(is_values), 6) if is_values else None
            oos_score = round(sum(oos_values) / len(oos_values), 6) if oos_values else None
        if is_score is not None and oos_score is not None:
            decay = round(oos_score / is_score, 6) if is_score > 0 else 0.0

    # -- DSR / PBO / 稳定性 ------------------------------------------------
    dsr = compute_dsr(best.get("returns_stats") or {}, max(2, n_trials))
    matrix = [
        trial.get("daily_returns") or []
        for trial in all_trials
        if trial.get("daily_returns")
    ]
    pbo_result: dict[str, Any] | None = None
    if len(matrix) >= 2:
        try:
            pbo_result = compute_pbo(matrix)
        except ValueError:
            pbo_result = None
    pbo = pbo_result.get("pbo") if pbo_result else None
    stability = compute_stability(None, selection)

    # -- 结论判定 ----------------------------------------------------------
    thresholds = OVERFIT_THRESHOLDS
    overfit_reasons: list[str] = []
    fragile_reasons: list[str] = []
    if oos_score is not None:
        if oos_score <= thresholds["oos_score_floor"]:
            overfit_reasons.append(f"oos_score={oos_score:.4f} <= {thresholds['oos_score_floor']}")
        if decay is not None:
            if decay < thresholds["decay_overfit"]:
                overfit_reasons.append(f"decay={decay:.4f} < {thresholds['decay_overfit']}")
            elif decay < thresholds["decay_fragile"]:
                fragile_reasons.append(
                    f"decay={decay:.4f} in [{thresholds['decay_overfit']}, {thresholds['decay_fragile']})"
                )
    if dsr < thresholds["dsr_overfit"]:
        overfit_reasons.append(f"dsr={dsr:.4f} < {thresholds['dsr_overfit']}")
    elif dsr < thresholds["dsr_fragile"]:
        fragile_reasons.append(f"dsr={dsr:.4f} in [{thresholds['dsr_overfit']}, {thresholds['dsr_fragile']})")
    if pbo is not None:
        if pbo > thresholds["pbo_overfit"]:
            overfit_reasons.append(f"pbo={pbo:.4f} > {thresholds['pbo_overfit']}")
        elif pbo > thresholds["pbo_fragile"]:
            fragile_reasons.append(f"pbo={pbo:.4f} in ({thresholds['pbo_fragile']}, {thresholds['pbo_overfit']}]")
    ratio = stability["neighbor_mean_ratio"]
    if ratio < thresholds["neighbor_mean_floor"]:
        fragile_reasons.append(f"neighbor_mean_ratio={ratio:.4f} < {thresholds['neighbor_mean_floor']}")
    if overfit_reasons:
        verdict = "overfit"
        reasons = overfit_reasons + fragile_reasons
    elif fragile_reasons:
        verdict = "fragile"
        reasons = fragile_reasons
    else:
        verdict = "robust"
        reasons = []

    return {
        "method": method,
        "score": score,
        "n_trials": n_trials,
        "best": {
            "trial_index": best.get("trial_index"),
            "params": best.get("params"),
            "score": round(best_score, 6),
            "metrics": best.get("metrics") or {},
        },
        "verdict": verdict,
        "verdict_reasons": reasons,
        "is_oos": {"is_sharpe": is_score, "oos_sharpe": oos_score, "decay": decay},
        "dsr": round(dsr, 6),
        "pbo": pbo,
        "pbo_detail": pbo_result,
        "stability": stability,
        "thresholds": dict(thresholds),
        "folds": folds,
    }


# ---------------------------------------------------------------------------
# 10) 参数面板 schema（GET /api/optimizations/param-schema）
# ---------------------------------------------------------------------------


def param_schema() -> dict[str, Any]:
    """可优化字段的 UI 描述：``{'fields': [...], 'groups': [...]}``。

    ``default`` 直接取 ``StrategyConfig`` 的当前默认值（单一真相源，字段默认值改了
    面板自动跟随，不需要在前端或本模块再抄一份）。
    """
    defaults = StrategyConfig()
    fields: list[dict[str, Any]] = []
    for group, names in OPTIMIZABLE_FIELDS.items():
        for name in names:
            meta = FIELD_META.get(name, {})
            field_type = meta.get("type")
            default = getattr(defaults, name, None)
            if field_type is None:
                if isinstance(default, bool):
                    field_type = "bool"
                elif isinstance(default, int):
                    field_type = "int"
                elif isinstance(default, float):
                    field_type = "float"
                else:
                    field_type = "choice"
            entry: dict[str, Any] = {
                "name": name,
                "label": meta.get("label") or name,
                "group": group,
                "type": field_type,
                "default": default,
            }
            if meta.get("options") is not None:
                entry["options"] = list(meta["options"])
            if meta.get("min") is not None:
                entry["min"] = meta["min"]
            if meta.get("max") is not None:
                entry["max"] = meta["max"]
            fields.append(entry)
    return {"fields": fields, "groups": list(OPTIMIZABLE_FIELDS.keys())}
