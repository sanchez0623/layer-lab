"""账户轨止盈独立判定的回归测试（规范：docs/agents/ui-param-sections.md §5）。

覆盖：
- ``_effective_take_profits`` 两轨各自取基准、``tp_override`` 超期两轨各自降阈；
- ``_effective_take_profit`` 兼容包装仍返回价格轨（既有调用点零改动）；
- ``_risk_requests`` 账户轨先到点清仓且 ``close_reason`` 含「账户轨」、价格轨优先、
  两轨都未达不清仓、trailing 开启时账户轨先到点只 arm 不清仓；
- 两阈值相等时与旧实现（账户轨复用 ``price_take_profit``）逐字等价；
- ``StrategyConfig.from_dict`` / ``from_snapshot`` 缺 ``account_take_profit`` 时回填。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, StrategyConfig
from app.strategy import LayeredTStrategy

START = datetime(2025, 1, 1)
SYMBOL = "TEST"
# 建仓成本：1000 股 × 10 元 = 10000 元；浮盈/收益按此分母计算（_returns 口径）。
PERMANENT_QTY = 1_000
PERMANENT_COST = 10_000.0


def _dbar(day: int, close: float) -> Bar:
    return Bar(
        timestamp=START + timedelta(days=day), symbol=SYMBOL,
        open=close, high=close * 1.02, low=close * 0.98, close=close,
        volume=1_000, amount=close * 1_000, timeframe="daily",
        turnover_rate=0.05, prev_close=close,
    )


def _history(days: int, close: float) -> list[Bar]:
    """升序日线，最后一根是决策 bar（close 决定浮盈）。"""
    bars = [_dbar(day, 10.0) for day in range(days - 1)]
    bars.append(_dbar(days - 1, close))
    return bars


def _positioned_account(config: StrategyConfig, *, t_net_profit: float = 0.0) -> BrokerAccount:
    account = BrokerAccount(4_000_000, config)
    account.new_day("2024-12-31")
    position = account.position(SYMBOL)
    position.permanent_qty = PERMANENT_QTY
    position.permanent_cost = PERMANENT_COST
    position.permanent_fee = 0.0
    account.t_net_profit = t_net_profit
    return account


def _run_risk(
    config: StrategyConfig, *, price: float, t_net_profit: float = 0.0,
    days: int = 1, entry_date: str | None = None,
    strategy_cls: type[LayeredTStrategy] = LayeredTStrategy,
) -> dict:
    """在给定配置/价格/做T净贡献下跑一次 _risk_requests，返回可比较的结果摘要。"""
    strategy = strategy_cls(config)
    strategy.round_entry_date = entry_date
    account = _positioned_account(config, t_net_profit=t_net_profit)
    history = _history(days, price)
    today = history[-1]
    requests = strategy._risk_requests(history, today, account, [today], "NEXT_OPEN")
    return {
        "requests": [(item.side, item.quantity, item.purpose, item.reason) for item in requests],
        "close_reason": strategy.close_reason,
        "liquidating": strategy.liquidating,
        "trailing_armed": strategy.trailing_armed,
        "trailing_peak_return": strategy.trailing_peak_return,
        "armed": strategy.armed,
    }


# ---------------------------------------------------------------------------
# 1) 账户轨先到点清仓：close_reason 含「账户轨」
# ---------------------------------------------------------------------------

def test_account_track_hits_first_closes_with_account_reason():
    """价格轨 15% 未到、账户轨 10% 已到（做T净贡献抬高账户收益）→ 账户轨清仓。"""
    config = StrategyConfig(price_take_profit=0.15, account_take_profit=0.10)
    # 浮盈 1000 元 / 成本 10000 = 10%；做T净贡献 +600 → 账户收益 16%。
    result = _run_risk(config, price=11.0, t_net_profit=600.0)

    assert result["liquidating"] is True
    assert result["close_reason"] == "账户轨收益达到10%"
    assert "账户轨" in result["close_reason"]
    # 清仓卖单：整笔永久仓（1000 股）一笔卖出，reason 带账户轨。
    assert result["requests"] == [("SELL", PERMANENT_QTY, "PERMANENT", "账户轨收益达到10%")]


def test_price_track_takes_priority_when_both_tracks_hit():
    """两轨都到点：价格轨先判定（顺序不变），close_reason 不得变成账户轨。"""
    config = StrategyConfig(price_take_profit=0.10, account_take_profit=0.05)
    result = _run_risk(config, price=11.0, t_net_profit=600.0)

    assert result["close_reason"] == "价格轨收益达到10%"
    assert "账户轨" not in result["close_reason"]
    assert result["requests"][0][3] == "价格轨收益达到10%"


def test_no_close_when_both_tracks_below_threshold():
    """价格轨 8%、账户轨 9%，均低于各自 15% → 不清仓（既不误清也不 arm）。"""
    config = StrategyConfig(price_take_profit=0.15, account_take_profit=0.15)
    result = _run_risk(config, price=10.8, t_net_profit=100.0)

    assert result["requests"] == []
    assert result["liquidating"] is False
    assert result["close_reason"] == ""


# ---------------------------------------------------------------------------
# 2) tp_override 超期降阈：两轨各自 min(自身基准, override)
# ---------------------------------------------------------------------------

def test_tp_override_lowers_account_track_independently():
    """超期后账户轨降到 3%（基准 12% 被 override 压低），价格轨 2% 未到 → 账户轨清仓。"""
    config = StrategyConfig(
        price_take_profit=0.12, account_take_profit=0.12,
        max_holding_days=5, max_holding_mode="tp_override", holding_tp_override=0.03,
    )
    # 价格收益 2%、账户收益 3.5%（做T净贡献 +150 元）→ 仅账户轨命中降阈后的 3%。
    result = _run_risk(config, price=10.2, t_net_profit=150.0,
                       days=10, entry_date="2024-12-01")

    assert result["close_reason"] == "超期持仓10日_账户轨止盈降至3%"
    assert "账户轨" in result["close_reason"]


def test_tp_override_lowers_price_track_independently():
    """超期后价格轨降到 3%（账户轨 1.5% 未到）→ 价格轨清仓，文案不含账户轨。"""
    config = StrategyConfig(
        price_take_profit=0.12, account_take_profit=0.12,
        max_holding_days=5, max_holding_mode="tp_override", holding_tp_override=0.03,
    )
    # 价格收益 3.5%；做T净贡献 -200 → 账户收益 1.5%，低于降阈后的 3%。
    result = _run_risk(config, price=10.35, t_net_profit=-200.0,
                       days=10, entry_date="2024-12-01")

    assert result["close_reason"] == "超期持仓10日_止盈降至3%"
    assert "账户轨" not in result["close_reason"]


# ---------------------------------------------------------------------------
# 3) trailing 交互：账户轨先到点只 arm，不清仓
# ---------------------------------------------------------------------------

def test_trailing_arms_on_account_track_instead_of_closing():
    """trailing 开启时账户轨先到点 → 只 arm trailing（不立即清仓）。"""
    config = StrategyConfig(
        price_take_profit=0.15, account_take_profit=0.10,
        trailing_take_profit_enabled=True, trailing_atr_adaptive=False,
        trailing_drawdown_pct=0.05,
    )
    result = _run_risk(config, price=11.0, t_net_profit=600.0)

    assert result["requests"] == []
    assert result["trailing_armed"] is True
    assert result["trailing_peak_return"] == pytest.approx(0.16)
    assert result["close_reason"] == ""


# ---------------------------------------------------------------------------
# 4) _effective_take_profits 本体 + _effective_take_profit 兼容包装
# ---------------------------------------------------------------------------

def test_effective_take_profits_defaults_are_independent_bases():
    strategy = LayeredTStrategy(StrategyConfig(price_take_profit=0.10, account_take_profit=0.20))
    assert strategy._effective_take_profits(0) == (0.10, 0.20, False)
    # 默认配置两值相等（15%/15%）。
    default = LayeredTStrategy(StrategyConfig())
    assert default._effective_take_profits(999) == (0.15, 0.15, False)


def test_effective_take_profits_override_clamps_each_track():
    """override 高于某轨基准时该轨不变（min 逐轨独立）。"""
    strategy = LayeredTStrategy(StrategyConfig(
        price_take_profit=0.02, account_take_profit=0.12,
        max_holding_days=5, max_holding_mode="tp_override", holding_tp_override=0.10,
    ))
    # 未超期：两轨都取基准。
    assert strategy._effective_take_profits(4) == (0.02, 0.12, False)
    # 超期：价格轨 min(0.02, 0.10)=0.02 不变；账户轨 min(0.12, 0.10)=0.10。
    assert strategy._effective_take_profits(5) == (0.02, 0.10, True)


@pytest.mark.parametrize(
    "config, holding_days, expected_price, expected_overridden",
    [
        (StrategyConfig(price_take_profit=0.08, account_take_profit=0.12), 0, 0.08, False),
        (StrategyConfig(
            price_take_profit=0.08, account_take_profit=0.12,
            max_holding_days=22, max_holding_mode="tp_override", holding_tp_override=0.03,
        ), 21, 0.08, False),
        (StrategyConfig(
            price_take_profit=0.08, account_take_profit=0.12,
            max_holding_days=22, max_holding_mode="tp_override", holding_tp_override=0.03,
        ), 22, 0.03, True),
        (StrategyConfig(
            price_take_profit=0.08, account_take_profit=0.12,
            max_holding_days=22, max_holding_mode="unarmed_clear", holding_tp_override=0.03,
        ), 30, 0.08, False),
        (StrategyConfig(
            price_take_profit=0.08, account_take_profit=0.12,
            max_holding_mode="tp_override", holding_tp_override=0.03,
        ), 30, 0.08, False),
        (StrategyConfig(
            price_take_profit=0.08, account_take_profit=0.12,
            max_holding_days=22, max_holding_mode="tp_override",
        ), 30, 0.08, False),
    ],
)
def test_effective_take_profit_wrapper_returns_price_track(
    config, holding_days, expected_price, expected_overridden,
):
    """兼容包装 = (价格轨生效阈值, 是否降阈)，既有调用点语义不变。"""
    strategy = LayeredTStrategy(config)
    assert strategy._effective_take_profit(holding_days) == (
        expected_price, expected_overridden,
    )


# ---------------------------------------------------------------------------
# 5) 两阈值相等时与旧实现（账户轨复用 price_take_profit）逐字等价
# ---------------------------------------------------------------------------

class _LegacyThresholdStrategy(LayeredTStrategy):
    """旧实现阈值口径的参考实现：账户轨复用 price_take_profit。"""

    def _legacy_effective_take_profit(self, holding_days: int) -> tuple[float, bool]:
        base = self.config.price_take_profit
        if self.config.max_holding_mode != "tp_override":
            return base, False
        max_days = self.config.max_holding_days
        override = self.config.holding_tp_override
        if max_days is None or override is None:
            return base, False
        if holding_days < int(max_days):
            return base, False
        return min(base, float(override)), True

    def _effective_take_profits(self, holding_days: int) -> tuple[float, float, bool]:
        tp, overridden = self._legacy_effective_take_profit(holding_days)
        return tp, tp, overridden


@pytest.mark.parametrize(
    "config_kwargs, price, t_net_profit, days, entry_date",
    [
        # 账户轨先到点（两阈值相等 15%）。
        ({"price_take_profit": 0.15, "account_take_profit": 0.15}, 11.0, 600.0, 1, None),
        # 价格轨先到点（两阈值相等 10%）。
        ({"price_take_profit": 0.10, "account_take_profit": 0.10}, 11.0, 600.0, 1, None),
        # 两轨都未达。
        ({"price_take_profit": 0.15, "account_take_profit": 0.15}, 10.8, 100.0, 1, None),
        # tp_override 超期降阈（两阈值相等 12%）。
        ({
            "price_take_profit": 0.12, "account_take_profit": 0.12,
            "max_holding_days": 5, "max_holding_mode": "tp_override",
            "holding_tp_override": 0.03,
        }, 10.2, 150.0, 10, "2024-12-01"),
        # trailing 开启时账户轨先到点只 arm。
        ({
            "price_take_profit": 0.15, "account_take_profit": 0.15,
            "trailing_take_profit_enabled": True, "trailing_atr_adaptive": False,
            "trailing_drawdown_pct": 0.05,
        }, 11.0, 600.0, 1, None),
    ],
)
def test_equal_thresholds_match_legacy_behavior(config_kwargs, price, t_net_profit,
                                                days, entry_date):
    """两阈值相等（默认/显式相等）时，新旧实现结果逐字一致（零回归）。"""
    config = StrategyConfig(**config_kwargs)
    new_result = _run_risk(config, price=price, t_net_profit=t_net_profit,
                           days=days, entry_date=entry_date)
    legacy_result = _run_risk(config, price=price, t_net_profit=t_net_profit,
                              days=days, entry_date=entry_date,
                              strategy_cls=_LegacyThresholdStrategy)
    assert new_result == legacy_result


# ---------------------------------------------------------------------------
# 6) 迁移兜底：from_dict / from_snapshot 缺 account_take_profit 时回填
# ---------------------------------------------------------------------------

def test_from_dict_backfills_missing_account_take_profit():
    cfg = StrategyConfig.from_dict({"price_take_profit": 0.10})
    assert cfg.price_take_profit == 0.10
    assert cfg.account_take_profit == 0.10


def test_from_dict_keeps_explicit_account_take_profit():
    cfg = StrategyConfig.from_dict({"price_take_profit": 0.10, "account_take_profit": 0.12})
    assert (cfg.price_take_profit, cfg.account_take_profit) == (0.10, 0.12)


def test_from_dict_does_not_backfill_price_take_profit():
    """方向单向：只传 account_take_profit 时价格轨保持默认 15%。"""
    cfg = StrategyConfig.from_dict({"account_take_profit": 0.12})
    assert cfg.price_take_profit == 0.15
    assert cfg.account_take_profit == 0.12


def test_from_snapshot_backfills_after_dropping_unknown_keys():
    cfg = StrategyConfig.from_snapshot({
        "price_take_profit": 0.08,
        "unknown_legacy_field": 1,
    })
    assert cfg.price_take_profit == 0.08
    assert cfg.account_take_profit == 0.08


def test_from_snapshot_keeps_explicit_account_take_profit():
    cfg = StrategyConfig.from_snapshot({
        "price_take_profit": 0.08,
        "account_take_profit": 0.09,
    })
    assert (cfg.price_take_profit, cfg.account_take_profit) == (0.08, 0.09)


@pytest.mark.parametrize("value", [None, {}])
def test_empty_input_keeps_defaults_without_backfill(value):
    for cfg in (StrategyConfig.from_dict(value), StrategyConfig.from_snapshot(value)):
        assert (cfg.price_take_profit, cfg.account_take_profit) == (0.15, 0.15)


def test_backfill_does_not_bypass_validation():
    """非法值仍由 __post_init__ 抛 ValueError（旧校验路径不变）。"""
    with pytest.raises(ValueError, match="price_take_profit"):
        StrategyConfig.from_dict({"price_take_profit": 1.5})
    with pytest.raises(ValueError, match="account_take_profit"):
        StrategyConfig.from_dict({"account_take_profit": 0})
    with pytest.raises(ValueError, match="account_take_profit"):
        StrategyConfig.from_snapshot({"account_take_profit": 0})
