"""旧账户 config 快照里废弃键的向后兼容测试。

commit 6355ef1 删除了 StrategyConfig 已废弃的 t_target_spread（做T平仓早已改用
t_target_net_spread），但旧模拟账户持久化的 config 快照仍带着该键。若 from_dict
不归一旧键，加载账户会撞「未知策略配置: t_target_spread」→ API 返回 400。
"""

import pytest

from app.broker import BrokerAccount
from app.domain import StrategyConfig


def test_legacy_t_target_spread_normalizes_to_net_spread():
    """只带旧键时：旧值归一到现役字段 t_target_net_spread，不报错也不丢值。"""
    cfg = StrategyConfig.from_dict({"t_target_spread": 0.02})
    assert cfg.t_target_net_spread == pytest.approx(0.02)


def test_current_field_takes_precedence_over_legacy():
    """现役键已存在时以现役值为准，旧键不得覆盖新值。"""
    cfg = StrategyConfig.from_dict(
        {"t_target_spread": 0.02, "t_target_net_spread": 0.03}
    )
    assert cfg.t_target_net_spread == pytest.approx(0.03)


def test_truly_unknown_key_still_raises():
    """归一只针对已登记的废弃键；其它未知键照旧抛 ValueError。"""
    with pytest.raises(ValueError, match="未知策略配置"):
        StrategyConfig.from_dict({"bogus_key": 1})


def test_broker_account_with_legacy_config_restores():
    """端到端（旧键独有）：旧账户 config 只有 t_target_spread、无现役键时，还原不报错且旧值归一到现役字段。

    序列化的 config 恒含现役键（默认 0.012），故先剔除它以复现「只有旧键」的老账户快照。
    """
    account = BrokerAccount(100_000, StrategyConfig())
    state = account.to_dict(include_internal=True)
    state["config"].pop("t_target_net_spread", None)
    state["config"]["t_target_spread"] = 0.015
    restored = BrokerAccount.from_dict(state)
    assert restored.config.t_target_net_spread == pytest.approx(0.015)


def test_broker_account_legacy_yields_to_current_config():
    """端到端：config 同时带旧键与新键时，还原结果以现役 t_target_net_spread 为准。"""
    account = BrokerAccount(100_000, StrategyConfig())
    state = account.to_dict(include_internal=True)
    state["config"]["t_target_spread"] = 0.015
    state["config"]["t_target_net_spread"] = 0.03
    restored = BrokerAccount.from_dict(state)
    assert restored.config.t_target_net_spread == pytest.approx(0.03)