from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from typing import Any, ClassVar, Literal


Side = Literal["BUY", "SELL"]
OrderType = Literal["MARKET", "LIMIT"]
# PERMANENT=永久仓（轮动个股），T=做T仓（正T：先买后卖），BETA=指数 beta 腿（ETF，独立于个股轮动），
# RT=逆T仓（Reverse-T：先卖后买——高位高抛底仓建缺口，低位/尾盘回补还原底仓）
Purpose = Literal["PERMANENT", "T", "BETA", "RT"]


def daily_close_timestamp(value: str | datetime) -> datetime:
    """日线 bar 的统一时间戳口径：交易日收盘 15:00:00。

    所有日线数据源（quan parquet / baostock / CSV 上传）都必须走这里，
    保证成交/委托时间不是 0 点，也与 ETF 日线数据源（etf_data 15:00）一致。
    日期部分不变，只把时刻定格到 15:00；date 属性与排序不受影响。
    """
    if isinstance(value, datetime):
        return value.replace(hour=15, minute=0, second=0, microsecond=0)
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").replace(
        hour=15, minute=0, second=0, microsecond=0
    )


def money(value: float) -> float:
    return round(float(value) + 1e-10, 2)


def price(value: float) -> float:
    return round(float(value) + 1e-10, 4)


def utc_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# A 股连续竞价时段（分钟数）：09:30–11:30 + 13:00–15:00 = 240 分钟。
_SESSION_SEGMENTS: tuple[tuple[int, int], ...] = (
    (9 * 60 + 30, 11 * 60 + 30),
    (13 * 60, 15 * 60),
)
_SESSION_MINUTES = sum(end - start for start, end in _SESSION_SEGMENTS)


def _clock_minutes(moment: "datetime | time | str | None") -> int | None:
    """把 datetime/time/HH:MM/ISO 时间串统一成「当日分钟数」；无法解析返回 None。"""
    if isinstance(moment, datetime):
        return moment.hour * 60 + moment.minute
    if isinstance(moment, time):
        return moment.hour * 60 + moment.minute
    text = str(moment or "").strip()
    if not text:
        return None
    if ":" in text and "T" not in text and " " not in text:
        parts = text.split(":")
        try:
            return int(parts[0]) * 60 + int(parts[1])
        except (IndexError, ValueError):
            return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.hour * 60 + parsed.minute


def session_progress(moment: "datetime | time | str | None") -> float:
    """交易时段进度 0~1（09:30–11:30 + 13:00–15:00，共 240 分钟）。

    纯函数，盘中口径折算与复盘标注共用（单一真相源）：
    09:30 → 0.0；11:30 / 13:00（午休）→ 0.5；14:30 → 0.875；15:00 及之后 → 1.0。
    早于开盘夹到 0.0、晚于收盘夹到 1.0；入参无法解析返回 0.0（保守：按开盘计）。
    """
    clock = _clock_minutes(moment)
    if clock is None:
        return 0.0
    elapsed = 0
    for start, end in _SESSION_SEGMENTS:
        if clock <= start:
            break
        elapsed += min(clock, end) - start
    return round(min(elapsed, _SESSION_MINUTES) / float(_SESSION_MINUTES), 6)


FEE_RATE_FIELDS = (
    "commission_rate", "min_commission", "stamp_tax_rate",
    "handling_fee_rate", "regulatory_fee_rate", "transfer_fee_rate",
)

# 16 笔加仓模式（v3.19）：金额曲线与 A3 信号严格度合并为一个可枚举选项。
# tier_increasing=少到多（现行默认，10/20/30/40 万各 4 笔，A3 逐档加严）
# tier_decreasing=多到少（40/30/20/10 万各 4 笔，A3 逐档加严）
# tier_flat=平均（25 万 ×16 笔，A3 逐档加严）
# uniform=全档统一（旧 add_tier_strict=False 行为；金额沿用少到多）
# None = 老账户/旧报告未设置，完全沿用 config 里已有的 amounts/strict（向后兼容）。
INSTALLMENT_PATTERNS = ("tier_increasing", "tier_decreasing", "tier_flat", "uniform")


def installment_pattern_presets() -> dict[str, dict]:
    """四种模式的金额序列与信号严格度（单一真相源，UI 预览与后端派生共用）。"""
    return {
        "tier_increasing": {
            "amounts": [100000.0] * 4 + [200000.0] * 4 + [300000.0] * 4 + [400000.0] * 4,
            "add_tier_strict": True,
        },
        "tier_decreasing": {
            "amounts": [400000.0] * 4 + [300000.0] * 4 + [200000.0] * 4 + [100000.0] * 4,
            "add_tier_strict": True,
        },
        "tier_flat": {
            "amounts": [250000.0] * 16,
            "add_tier_strict": True,
        },
        "uniform": {
            "amounts": [100000.0] * 4 + [200000.0] * 4 + [300000.0] * 4 + [400000.0] * 4,
            "add_tier_strict": False,
        },
    }


@dataclass(slots=True)
class FeeConfig:
    """界面/API 层的费用配置，费率单位统一为「万分之」。

    结算时按分项分别计算并相加；最低佣金只兜底佣金项，不影响其他四项。
    """

    commission_rate: float = 0.5        # 万分之，双边
    min_commission: float = 5.0         # 元/笔，仅作用于佣金项
    stamp_tax_rate: float = 5.0         # 万分之，仅卖出
    handling_fee_rate: float = 0.341    # 万分之，经手费，双边
    regulatory_fee_rate: float = 0.2    # 万分之，证管费，双边
    transfer_fee_rate: float = 0.1      # 万分之，过户费，双边

    def __post_init__(self) -> None:
        for name in FEE_RATE_FIELDS:
            value = float(getattr(self, name))
            if not 0 <= value <= (10_000 if name == "min_commission" else 100):
                raise ValueError(f"费用配置 {name} 必须在合理区间内且非负")
            setattr(self, name, value)

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> "FeeConfig":
        if not value:
            return cls()
        unknown = set(value) - set(FEE_RATE_FIELDS)
        if unknown:
            raise ValueError(f"未知费用配置: {', '.join(sorted(unknown))}")
        return cls(**value)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_strategy_patch(self) -> dict[str, float]:
        """万分之 → 结算用的小数比例。"""
        return {
            "commission_rate": self.commission_rate / 10_000,
            "min_commission": self.min_commission,
            "stamp_tax_rate": self.stamp_tax_rate / 10_000,
            "handling_fee_rate": self.handling_fee_rate / 10_000,
            "regulatory_fee_rate": self.regulatory_fee_rate / 10_000,
            "transfer_fee_rate": self.transfer_fee_rate / 10_000,
        }

    @classmethod
    def from_strategy(cls, config: "StrategyConfig") -> "FeeConfig":
        return cls(
            commission_rate=round(config.commission_rate * 10_000, 6),
            min_commission=config.min_commission,
            stamp_tax_rate=round(config.stamp_tax_rate * 10_000, 6),
            handling_fee_rate=round(config.handling_fee_rate * 10_000, 6),
            regulatory_fee_rate=round(config.regulatory_fee_rate * 10_000, 6),
            transfer_fee_rate=round(config.transfer_fee_rate * 10_000, 6),
        )


@dataclass(slots=True)
class FeeBreakdown:
    commission: float
    stamp_tax: float
    handling_fee: float
    regulatory_fee: float
    transfer_fee: float
    total_fee: float


@dataclass(slots=True)
class StrategyConfig:
    # 废弃字段 → 现役字段的映射。旧账户/旧报告快照的 config 里可能还带着这些键，
    # from_dict 在「未知键校验」之前先把它们归一到现役字段，避免硬拒绝导致 400
    # （如模拟交易加载旧账户报「未知策略配置: t_target_spread」）。
    # 值语义：t_target_spread（旧做T目标价差）已由 t_target_net_spread（扣成本净利止盈）取代。
    # 注：必须用 ClassVar，否则会被 dataclass 当作实例字段（slots 下也会挤占槽位）。
    _LEGACY_FIELD_ALIASES: ClassVar[dict[str, str]] = {
        "t_target_spread": "t_target_net_spread",
    }
    # 已整体废弃的字段（weak_trend 弱势补位模式）：加载老账户/老回测快照时直接丢弃，
    # 不进入未知键校验。老配置若开了 enabled 但没有新的 symbols，则在 from_dict /
    # from_snapshot 里强制关掉——避免旧账户在新语义下意外自动交易（架构原则 3）。
    _RETIRED_FIELD_KEYS: ClassVar[frozenset[str]] = frozenset({
        "etf_defensive_symbol", "etf_defensive_entry_ma_days", "etf_defensive_weak_ma_days",
    })
    installment_amounts: list[float] = field(
        default_factory=lambda: [100000.0] * 4 + [200000.0] * 4
        + [300000.0] * 4 + [400000.0] * 4
    )
    # 16 笔加仓模式（v3.19）：None=老配置（沿用已有 amounts/strict，不回填）；
    # 显式指定则从 installment_pattern_presets 派生金额序列与 A3 严格度（单一真相源）。
    # 切换只影响新轮次：strategy_state.round_installment_snapshot 在首仓时定格本配置。
    installment_pattern: str | None = None
    # 16 笔金额的规模口径：
    #   fixed（默认，向后兼容）——绝对金额，不随账户权益变化。
    #     问题：账户盈利/提现后相对敞口被稀释（4M 阶梯在权益 6.5M 时只覆盖 ~62%）。
    #   equity——按「(当前权益 + 已提现)/初始本金」等比缩放（回撤时同步缩小，
    #     盈利时放大，避免相对仓位被账户增长自动稀释）。回测复盘显示该口径
    #     能同时提升平均资金敞口与 TWR 年化（代价：maxDD 同步放大，见研究报告）。
    # 校验：__post_init__ 只允许 fixed/equity；scale_floor 为放大倍数下限
    #   （默认 0.5 = 权益跌到初始本金一半以下也至少按半仓规模下注，防止尘粒单）。
    installment_scale_mode: str = "fixed"
    installment_scale_floor: float = 0.5
    # 单只个股累计永久投入上限（元；0 = 不限，v4.1.0）：仅 equity 口径生效。
    # 非空 float、默认 0.0；老配置/显式 null 在 __post_init__ 映射为 0.0。
    # 达上限后先到先停、不再加仓；成本口径 = account.permanent_cost（含买入费用），
    # 做T/逆T/ETF 腿不计入；首仓时定格进 round_installment_snapshot。
    max_stock_position_amount: float = 0.0
    enable_t: bool = True
    # 已废弃：做T金额现跟随当前加仓档 installment_amounts[sequence_index]
    # （满仓后取最大档），不再使用本字段。保留字段仅为兼容老账户已快照的 config，
    # 避免 from_dict 因「未知字段」报错；新逻辑请勿再读取。
    t_order_amount: float = 100000.0
    commission_rate: float = 0.00005       # 万0.5，双边
    min_commission: float = 5.0             # 元/笔，仅作用于佣金项
    stamp_tax_rate: float = 0.0005          # 万5，仅卖出
    handling_fee_rate: float = 0.0000341    # 万0.341，经手费，双边
    regulatory_fee_rate: float = 0.00002    # 万0.2，证管费，双边
    transfer_fee_rate: float = 0.00001      # 万0.1，过户费，双边
    slippage_bps: float = 1.0
    volume_participation: float = 0.20
    # 滑点模型（回测与模拟盘共用 broker 同一份成交逻辑，架构原则 1）：
    #   fixed（默认，向后兼容）——固定 slippage_bps，买卖对称，旧行为不变。
    #   impact——平方根冲击成本模型：单边滑点率 = impact_coefficient * sqrt(本笔量 / bar.volume)，
    #     单量越大成交价越差（买卖对称：BUY 加价、SELL 减价），bar.volume<=0 时按 0 滑点兜底。
    slippage_model: str = "fixed"
    # 冲击系数 k（>=0）：impact 模式下 rate = k * sqrt(本笔量 / bar.volume)。0 = impact 模式无滑点。
    impact_coefficient: float = 1.0
    # 仅用于合成标的（TEST/SYNTH001 等无板块代码）的涨跌幅回退口径；
    # 真实板块（科创板/创业板/沪深主板/B股）的涨跌幅一律取 trading_rules 的板块值，忽略本字段。
    limit_pct: float = 0.20
    right_drawdown: float = 0.05
    min_add_gap_days: int = 1
    # 浮盈右侧回撤加仓节流（仅作用于 ADD_SIGNAL_RIGHT_DRAWDOWN，A3 浮亏加仓不受限）：
    #   right_drawdown_max_adds：单轮（一次轮动持仓）回撤加仓次数上限，达上限即不再发回撤加仓单。
    #   right_drawdown_gap_days：两次回撤加仓的最小间隔（交易日）。默认 2 = 相邻交易日不能连加
    #     （隔 1 个完整交易日才放行）。与全局 min_add_gap_days 独立——后者挡「距任意永久仓成交」，
    #     本节流只数回撤加仓之间的间隔。
    #   两者都从本轮成交记录推导（strategy._right_drawdown_blocked），不新增 strategy state 字段。
    #   校验见 __post_init__（须 >=1）。
    right_drawdown_max_adds: int = 3
    right_drawdown_gap_days: int = 2
    # 浮亏超跌A3 加仓信号放宽（见 strategy._add_signal）：
    # - oversold_volume_ratio：当日量 < 5日均量 × 此值才算「缩量」。原 0.50 太严
    #   （要求砍半），放宽到 0.80 让阴跌标的更容易触发加仓。
    # - a3_require_new_low：是否要求「先破新低」作为 A3 档3 前置。默认 True = 档3 要求
    #   此前破过新低（had_new_low），真正区别于档2；设 False 时不再要求，此时档3 与档2 条件相同。
    oversold_volume_ratio: float = 0.80
    a3_require_new_low: bool = True
    price_armed: float = 0.10
    price_disarm: float = 0.095
    price_take_profit: float = 0.15
    account_take_profit: float = 0.15
    atr_period: int = 14
    divergence_ticks: int = 3
    vwap_drawdown: float = 0.04
    # 方案A 两段式止盈（达标转 trailing）：浮盈达到激活点（price_take_profit，默认 15%）后
    # 不立即清仓，转移动止盈；从激活后的账户浮盈峰值回撤 trailing_drawdown_pct 才清仓。
    # False = 完全旧行为（到 price_take_profit 即一次性全清）。
    trailing_take_profit_enabled: bool = False
    # trailing 激活后允许的浮盈回撤幅度（0~1 小数），默认 6%。仅 enabled=True 时生效。
    # 激活点复用 price_take_profit，不额外设阈值。
    # 在 trailing_atr_adaptive=True 时，本字段同时充当 ATR 自适应阈值的 **clamp 下限**：
    #   生效阈值 = clamp(trailing_drawdown_pct, 2×ATR/价格, trailing_atr_cap)。
    trailing_drawdown_pct: float = 0.06
    # trailing 回撤阈值是否用 ATR 自适应（实验 M5）：True（默认）时每根 bar 用
    #   clamp(trailing_drawdown_pct, 2×ATR/价格, trailing_atr_cap) 作为回撤清仓阈值，
    #   低波动取下限（抗磨损）、高波动取上限（不封顶）。False = 回退固定
    #   trailing_drawdown_pct（旧行为），供对照实验。
    trailing_atr_adaptive: bool = True
    # ATR 自适应阈值的 clamp 上限（0~1 小数，默认 0.15）。下限复用 trailing_drawdown_pct。
    trailing_atr_cap: float = 0.15
    # 止损/止盈/trailing/加仓共用的「价格收益」分母锚（实验 S2/S2b）：
    #   first_entry（默认）= 分母用本轮首仓成本（建仓时快照，不随加仓移动）→ 越加越快离场；
    #   avg_cost = 分母用移动均价 permanent_cost（旧行为）→ 越加越扛跌。
    # 首仓成本快照见 strategy.round_first_entry_cost（on_fill 建首仓时快照，架构原则 3）；
    # 老账户无该快照时 _returns 自动回落 permanent_cost（自愈，不崩）。
    stop_loss_anchor: str = "avg_cost"
    # 做T准入四阈值（可视化可调，见模拟盘「做 T 准入门槛」面板与回测页）：
    # 近 5 根平均振幅下限（0.035 = 3.5%）、换手率区间 [0.03, 0.12]、
    # 期望净利下限（振幅扣掉一次往返成本后仍需 ≥ 0.03）。
    # B3 调优：振幅门槛 0.04 → 0.035（波动门槛略降，配合更紧的止损/更早截止控风险）。
    t_min_amplitude: float = 0.035
    t_min_turnover: float = 0.03
    t_max_turnover: float = 0.12
    t_min_expected_net_spread: float = 0.03
    # 做T净利止盈阈值：扣掉双边佣金/经手费/证管费/过户费/印花税/滑点后净赚该比例即平T（0~1 小数）。
    # 目标价 = T仓均价 ×(1 + t_target_net_spread + 往返成本估算)，成本估算见 strategy._t_roundtrip_cost。
    # B3 调优：0.03 → 0.012（1.2%），更现实的目标净价差，避免目标过高长期挂不住、T 腿拖累组合。
    t_target_net_spread: float = 0.012
    # 做T资金硬截止：截止日到达该时刻（HH:MM，24小时制）仍未止盈则无条件尾盘强平。
    # 截止日由 t_exit_cutoff_day 指定（T+0 = 建仓当日，T+1 = 次日，默认）。
    # 默认 T+1 即「T0 当日不强平（可持有到 T1）」，保证做T资金最迟在 T+1 收盘前了结。
    t_exit_cutoff: str = "14:50"
    # 做T硬截止的截止日口径：T+0 = 建仓当日到点即强平（做T资金当日必须了结）；
    # T+1（默认）= 次日尾盘截止，T0 当日不强平。校验见 __post_init__。
    # B3 调优：默认 T+1 保持不变（不强撑到 T+2+，做T资金最迟 T+1 收盘前了结）。
    t_exit_cutoff_day: str = "T+1"
    # 做T入场窗口下限（HH:MM，24小时制）：当日该时刻之前不做T，避开开盘高波动。
    # 校验见 __post_init__。上界仍是 14:00（on_intraday 硬编码）。
    # 默认 None = 不限制入场时间（向后兼容旧行为）；设为 "11:00" 等可启用窗口。
    t_entry_start: str | None = None
    deep_loss_threshold: float = -0.10
    # 硬止损（开关：0 = 关闭，负值 = 启用）。持仓价格收益 ≤ stop_loss_pct 时立即清仓，
    # 不等 force_exit_holding_days 强平。与 deep_loss_threshold（只记录深亏日期不触发）
    # 不同——这是真正触发平仓的止损线。默认 0 = 关闭（向后兼容）。
    stop_loss_pct: float = 0.0
    # 止损模式：fixed=固定 stop_loss_pct（旧行为）/ atr=ATR 自适应（高波动股给更宽止损）。
    # atr 模式下生效止损 = -clamp(stop_loss_atr_floor, stop_loss_atr_mult×ATR/价格,
    # stop_loss_atr_cap)，照搬 trailing 的 ATR 自适应 clamp 模式（strategy._atr /
    # _effective_trailing_drawdown）。回测与模拟盘共用本字段（架构原则 1），随账户/回测
    # 快照生效（架构原则 3）。校验见 __post_init__（非法值 400）。
    stop_loss_mode: str = "fixed"
    # ATR 自适应止损的 ATR 倍数（幅度 = mult × ATR / 价格）。默认 2.0，与 trailing 一致。
    stop_loss_atr_mult: float = 2.0
    # ATR 自适应止损幅度下限（0.10 = 10%）：低波动股收紧到该幅度，避免止损过窄被震荡扫掉。
    stop_loss_atr_floor: float = 0.10
    # ATR 自适应止损幅度上限（0.25 = 25%）：高波动股最宽到此，避免止损过宽、单笔亏损失控。
    stop_loss_atr_cap: float = 0.25
    # 做T腿专属硬止损（开关：0 = 关闭，负值 = 启用）。T 仓价格收益 ≤ t_stop_loss_pct 时
    # 立即平掉 T 腿（不等净利止盈/尾盘截止），砍断亏损做T。校验见 __post_init__（[-1,0]，仿 stop_loss_pct）。
    # B3 调优：默认 -0.015 = -1.5%，比底仓止损更紧，做T是超短交易，浮亏到线即走。
    t_stop_loss_pct: float = -0.015
    # 超期未 arm 处理的天数阈值：持有 ≥N 个交易日触发「超期规则」（配合 max_holding_mode
    # 决定触发后怎么处理）。None = 关闭（向后兼容，旧行为）；定稿默认 22 由调用方传入，
    # 不在 dataclass 默认里写死。校验见 __post_init__（1~250）。
    max_holding_days: int | None = None
    # 超期未 arm 处理模式（与 max_holding_days 配套）：
    #   unarmed_clear = 持有 ≥N 个交易日后若 trailing 尚未 arm（未到 15% 激活点）→ 立即清仓，
    #                  不论浮盈/浮亏/横盘（+8% 也清）——硬二元「未 arm 即清」（实验 M1，默认），
    #                  消除旧「超期降阈 arm trailing」制造的低位锚亏损 bug。已 arm 的赢家
    #                  不受此规则限制（trailing 接管，不被强平打断）。
    #   tp_override   = 持有 ≥N 个交易日后价格轨/账户轨止盈阈值降为 holding_tp_override
    #                  （旧「超期降阈止盈」行为：超期后不硬清，等回落/继续持有到降阈后止盈）。
    # 定稿默认 unarmed_clear（实验 M1 已取代旧降阈行为，作为默认口径向后兼容）。
    max_holding_mode: str = "unarmed_clear"
    # 降阈后止盈阈值：仅在 max_holding_mode == "tp_override" 时读取——持有 ≥max_holding_days
    # 个交易日后，价格轨/账户轨止盈阈值降为该值（0.03 = 3%）。默认 None = 不降阈（维持原止盈）。
    # 校验见 __post_init__（(0,1]）。
    holding_tp_override: float | None = None
    # 硬性最大持仓天数：持有 ≥N 个交易日后无条件强平（0 = 不限/关闭）。
    # 独立于 max_holding_days（超期降阈止盈）——那个只是降阈，这个是到期强制清仓兜底。
    force_exit_holding_days: int = 0
    # 加仓按档位「先松后紧」：16 笔序列分 4 档（每档 4 笔，档1=10万…档4=40万）。
    # 开启后 A3 加仓信号按档位分级——档1 最松（仅浮亏+缩量<5日均量）、
    # 档2 +收盘站回前3日低点、档3 +此前破过新低（a3_require_new_low 默认 True，档3 要求此前破过新低）、
    # 档4 +缩量收紧到 oversold_volume_ratio（默认 0.80，最严）。目的：早期仓位易加让
    # 资金打满，后段高门槛封顶暴露，避免无差别摊进输家。False = 全档统一用原始 A3 条件
    # （含「必须破过新低」，向后兼容）。
    add_tier_strict: bool = True
    # 单轮个股腿敞口上限（占当前账户权益比例，(0,1]，默认 0.60 = 60%）。
    # 语义：本轮（一次轮动持仓）累计永久投入 ``permanent_cost`` 达到
    # ``equity × max_invested_pct`` 后，**不再发新的加仓单**（硬顶、先到先停，
    # 剩余档位不补）。既划出个股腿预算，也钉住单轮最大亏≈敞口×止损比例。
    # 做T 占用（t_cost）不计入个股腿预算（见 strategy._add_cap_blocked）。
    max_invested_pct: float = 1.0
    # 做T底仓笔数门槛：累计底仓（sequence_index）达到该笔数才允许做T准入（1~16 笔）。
    # 之前硬编码为 4（「第5笔起正T」），现改为可配置。
    # B3 调优：默认 1 → 3，当日已有 ≥3 笔底仓买入才允许做T，防止刚建仓就T。
    # 深跌幅当日做T旁路见 t_deep_drop_pct（B3 默认已禁用）。
    t_min_base_entries: int = 3
    # 深跌幅当日做T：当日盘中跌幅（相对前收盘）≥ 此阈值时，绕过底仓笔数门槛
    # 允许做T。默认 0.10 = 启用（对齐 d3deea07 高年化配置的深跌加仓逻辑）。
    # 开启时须 (0,1]；设为 None 可关闭该旁路。
    t_deep_drop_pct: float | None = 0.10
    # 做T每日次数上限：一个交易日内最多允许的做T完整回合数（一次 T 建仓→平仓 = 1 回合）。
    # 默认 1 = 旧行为（日内只做 1 次），可配置放大到每天多次（1~20）。校验见 __post_init__。
    # 计数用 strategy.t_traded_today_count（T BUY 成交时 +1，start_day 清零），
    # _t_eligible 以「当日已达上限」拦截；每回合需先平掉上一回合 T 仓才能再开（position.t_qty 天然互斥）。
    t_daily_count: int = 1
    # ---- 指数 beta 腿（ETF）------------------------------------------------
    # 个股轮动空仓期间，用创业板 ETF 承接 beta，避免「大门关闭 → 整段上涨 0 收益」。
    # 与个股互斥：选到股票时先卖 ETF 再建个股仓；ETF 期间不占用轮动序列。
    # 默认开启：回测页 / 新建模拟账户均直接带 beta 腿（仍可显式关闭）。
    # 老账户在创建时已快照 config，不受本默认值变化影响（架构原则 3）。
    etf_beta_enabled: bool = True
    etf_symbol: str = "sz.159915"           # 创业板 ETF（易方达）
    # 仓位占「当前账户权益」的比例（0~1）。0.2 = 20%。
    etf_position_pct: float = 0.20
    # 入场趋势过滤：指数收盘 > N 日均线才买 ETF。
    etf_entry_ma_days: int = 60
    # 出场：指数收盘 < N 日均线清仓。
    etf_exit_ma_days: int = 20
    # 硬止损：ETF 收盘较建仓成本回撤达到该比例即清仓（0~1）。
    etf_hard_stop_pct: float = 0.06
    # 入场「不追高」保护：指数收盘相对入场均线的偏离上限（0~1 小数，0.08 = 8%）。
    # 超过则本次不建仓，等回踩到均线附近再确认；0 表示关闭（旧行为）。
    # 依据：回测复盘里偏离 MA60 >8% 的追高入场几乎全是亏损单。
    etf_entry_max_deviation: float = 0.0
    # 入场是否额外要求「同时站上出场均线」（etf_exit_ma_days）。
    # True（默认）= 除站上 etf_entry_ma_days 外，还须站上 etf_exit_ma_days 才建仓。
    #   目的：堵「刚跌破出场均线清仓、次日因仍在入场均线上方又立刻买回」的 T+1 隔日空转。
    #   代价：V 型反弹时入场系统性变晚（指数常先收复入场均线上方、出场均线还压在上方）。
    # False = 入场只看 etf_entry_ma_days（+ 不追高/冷却），不被出场均线额外卡住。
    # 显式开关而非隐式耦合 etf_exit_ma_days：让「入场要不要看出场均线」可单独关，
    # 避免 etf_exit_ma_days 一个参数同时背「何时走」「何时能进」两个职责。
    # 回测与模拟盘共用本开关（架构原则 1），随账户/回测快照生效（架构原则 3）。
    etf_entry_require_exit_ma: bool = True
    # 再入场冷却：ETF 清仓后至少 N 个交易日内不再建仓（0 表示关闭）。
    # 目的：抑制指数在均线附近来回摆动导致的连续「买-卖-买」磨损。
    etf_reentry_cooldown_days: int = 0
    # beta 腿是否与个股「并存」：
    #   False（默认，互斥）—— 个股有持仓或刚选出个股时不建 beta 腿；ETF 持仓期间一旦选到
    #     个股就清仓让位。适合「ETF 只是空仓期的替补」的口径。
    #   True（并存）—— beta 腿只由指数均线/硬止损决定进出，个股在不在都不影响；建仓额度
    #     另受可用现金封顶（equity×仓位 与 available_cash 取小），自然与个股分摊同一笔现金。
    #     代价：同一时点可能同时持有个股 + ETF，风格上更偏 beta 暴露。
    # 回测与模拟盘共用本开关（架构原则 1），随账户/回测快照生效（架构原则 3）。
    etf_beta_coexist: bool = False
    # 持仓期再平衡补仓（默认关闭，保持旧行为）：持有主腿期间若敞口明显低于
    # ``etf_position_pct`` 目标，用可用现金在次日开盘补足到目标（只补不减、不卖个股）。
    # ``etf_rebalance_tolerance_pct`` 是触发补仓的最小缺口（占当前权益比例），
    # 低于该缺口不交易，避免每日小额补仓磨损。
    etf_rebalance_enabled: bool = False
    etf_rebalance_tolerance_pct: float = 0.05
    # 个股买入现金不足时，是否允许卖出 159915 主腿补流动性（默认开启，保持旧行为）。
    # 设为 False 时个股买单只能使用手头可用现金（不足由 broker 降档/拒单）；
    # 补位 ETF（cash_parking）的让位卖出不受此开关影响。
    etf_funding_sell_enabled: bool = True
    # ---- 补位 ETF（cash_parking 模式）：闲置资金停车场 -----------------------
    # 默认关闭（False）。与已废弃的 weak_trend 模式无关，不再看创业板指弱势、
    # 也不要求补位 ETF 自身站上均线。语义是资金管理而非择时：
    #   入场：收盘时个股与 159915 均无持仓、且当日未选出个股 → T+1 开盘买入；
    #   出场：159915 恢复入场 / 个股买入现金不足 → 整体让位卖出；
    #         或自身硬止损 / 自身跌破 etf_defensive_exit_ma_days 日线。
    # 补位 ETF 可与个股并存（独立于 etf_beta_coexist），资金让位由
    # strategy._beta_funding_request 保证（个股买单排在补位卖单之后）。
    etf_defensive_enabled: bool = False
    # 补位 ETF 自身出场均线（用补位 ETF 自己的收盘价，不混用板块指数）。
    etf_defensive_exit_ma_days: int = 20
    # 补位出场均线开关（默认开）：关闭后不再按补位 ETF 自身均线出场，
    # 只保留独立硬止损与让位卖出。显式开关而非把天数置 0：数值保持可见，
    # 随时可重新打开，不会丢失已调好的天数。
    etf_defensive_exit_ma_enabled: bool = True
    # 补位 ETF 独立硬止损（0~1）；不复用主腿 etf_hard_stop_pct，避免调一个参数连带两条腿。
    etf_defensive_hard_stop_pct: float = 0.06
    # 补位独立硬止损开关（默认开）：关闭后不再按补位 ETF 自身回撤止损出场，
    # 只保留均线出场与让位卖出。理由同 etf_defensive_exit_ma_enabled。
    etf_defensive_hard_stop_enabled: bool = True
    # 可勾选多只、相关系数不同的标的；总预算 = 可用现金 × budget_pct，等权分摊。
    etf_defensive_symbols: list[str] = field(default_factory=list)
    etf_defensive_budget_pct: float = 0.0
    # ---- 盈利提现 ----------------------------------------------------------
    # 把已落袋盈利从账户现金中取出（模拟真实提现，减少可买资金与权益）。
    # 模拟盘与回测共用同一套逻辑（BrokerAccount 统一执行），配置随账户快照。
    # 模式：none=关闭 / monthly=每月提现 / per_trade=每笔提现。
    withdraw_mode: str = "none"
    # 提取方式：ratio=按当期盈利比例提取 / fixed=按固定金额提取。
    withdraw_method: str = "ratio"
    # 按盈利比例提取时的比例（0~1 小数，0.20 = 提取当期盈利的 20%）。
    withdraw_ratio: float = 0.20
    # 按固定金额提取时的金额（元，>=0；当期盈利不足该金额时仍提取该金额，仅以现金余额封顶）。
    withdraw_fixed_amount: float = 5000.0
    # 每月提现开关：当月不盈利（已实现盈亏 <= 0）则不提取。仅 monthly 模式生效。
    withdraw_skip_when_no_profit: bool = True
    # ---- Armed 量价背离（缩量项）口径 ----
    # 盘中「缩量」项的量能口径：annualized=当日累计量按 48/已过5分钟根数 线性年化成日量
    # 当量（只会高估早盘量→缩量项偏保守，本次修复默认）；debiased=用实测累计分布去偏；
    # cumulative=旧口径（累计量直比全天均量，系统性偏松，C3 已知），仅留作回滚。
    risk_volume_caliber: str = "annualized"
    # 缩量阈值：折算后的当日量能低于「前 5 日全天均量 × 本比例」即视为缩量（0~1 小数）。
    risk_volume_ratio: float = 0.8
    # ---- 闲置资金逆回购（每日盘后结算）------------------------------------
    # 空仓/未占用现金每日模拟真实国债逆回购收益：收益率每天在 [repo_yield_min,
    # repo_yield_max]（年化）之间按「以日期为种子」的确定性随机取值，当日收益
    # income = idle × rate / 365 盘后计入现金。只体现在「每月收益」与「总收益」，
    # 不单独从权益里扣减。回测与模拟盘共用同一套算法（架构原则 1），配置随账户快照。
    idle_cash_repo_enabled: bool = False
    # 年化收益率下限/上限（0.010 = 1.00%，0.015 = 1.50%）。校验：两者都在 [0, 0.1]
    # （年化最多 10%，防误填成 1% 之类的小数口径错误），且 min <= max。
    repo_yield_min: float = 0.010
    repo_yield_max: float = 0.015
    # ---- 逆T（Reverse-T，先卖后买）-----------------------------------------
    # 与正T（先买后卖）方向相反：高位高抛部分底仓建「缺口」，低位/尾盘回补还原底仓，
    # 赚「高抛低吸」的价差。独立账本（Position.reverse_t_qty/cost），不复用 t_qty。
    # 准入复用正T的四阈值（t_min_amplitude/t_min_turnover/t_max_turnover/
    # t_min_expected_net_spread）、底仓笔数 t_min_base_entries、_t_roundtrip_cost()、
    # _t_order_amount()，不另设独立阈值（v1 口径）。
    # 逆T净利同时累加进统一 t_net_profit（一个「做T净贡献」）与 broker.reverse_t_net_profit
    # （单独归因），注意不要双重计入权益。
    # 总开关：False = 关闭逆T（向后兼容旧行为）。
    enable_reverse_t: bool = False
    # 逆T净利回补阈值：扣掉往返成本后净赚该比例即回补还原底仓（(0,1) 小数）。
    # 回补目标价 = 卖出净价 ×(1 − reverse_t_target_net_spread − _t_roundtrip_cost())。
    reverse_t_target_net_spread: float = 0.012
    # 逆T缺口腿专属止损（开关：0 = 关闭，负值 = 启用）。高抛后价格继续涨、浮亏达此比例
    # 即强制回补（砍断「卖飞」亏损）。校验见 __post_init__（[-1,0]，仿 t_stop_loss_pct）。
    reverse_t_stop_loss_pct: float = -0.015
    # 逆T尾盘硬截止时刻（HH:MM，24小时制）：到点仍有缺口则无条件回补还原底仓，
    # 不留隔夜裸缺口。校验见 __post_init__（合法 HH:MM）。
    reverse_t_exit_cutoff: str = "14:50"
    # 逆T高抛入场窗口下限（HH:MM 或 None）：该时刻之前不建缺口，避开开盘高波动。
    # 上界硬编码 14:00（on_intraday）。None = 不限制入场时间（向后兼容）。
    reverse_t_entry_start: str | None = None
    # 高位触发阈值（(0,1] 小数，0 = 关闭）：当日涨幅 bar.close/bar.prev_close − 1 ≥ 此值时
    # 高抛建缺口（v1 只做「当日涨幅触发」，VWAP 偏离触发留 v2）。校验见 __post_init__。
    reverse_t_rally_pct: float = 0.02
    # 逆T每日次数上限：一个交易日内最多允许的逆T完整回合数（一次高抛→回补 = 1 回合）。
    # 默认 1；可配置放大到每天多次（1~20）。校验见 __post_init__。
    reverse_t_daily_count: int = 1
    # 单次逆T缺口体量封顶比例（(0,1] 小数）：缺口股数 ≤ permanent_sellable_qty × 此比例。
    # 默认 0.5 = 单次最多高抛一半可卖底仓，留一半缓冲防卖飞。校验见 __post_init__。
    reverse_t_max_gap_ratio: float = 0.5
    # 逆T当日已实现亏损熔断线（None/0 = 关闭；负值 = 启用，如 -0.02）：当日逆T已实现亏损
    # 累计达此负值即停止新开逆T（_t_eligible_reverse 熔断闸）。校验见 __post_init__（[-1,0)）。
    reverse_t_daily_loss_cap: float | None = None
    # ---- 实时重筛（换轮次口径修复，见 docs/agents/realtime-rescreen-design.md）----
    # 模拟盘「清仓→重筛」是否叠加实时快照（腾讯批量）并按实时价重判 L1：
    # True（默认）= 重筛用实时价，当日反弹出超跌带的票会被剔除（修「总是选出同一只」）；
    # False = 回退旧行为（纯 T-1 日线重筛，一键回滚路径）。仅影响模拟盘实时路径，
    # 回测始终 include_realtime=False，不受本开关影响（架构原则 1 的显式例外：回测无盘中价）。
    realtime_rescreen: bool = True
    # 止损/时间止损当日不重入：同一标的当日止损（或超期强平）平仓后，不在同一交易日
    # 重选回来（次一交易日允许）。兜底 reset（无 close_reason，如手动卖/外部清仓）按 other
    # 处理 → 不拦，避免误伤。判定数据见账户 last_exit_* 四字段（broker 持久化，无 SQL 变更）。
    block_same_day_stop_reentry: bool = True
    # 盘中 L3「当日成交额」口径（仅模拟盘实时路径）：
    #   prorate_after_tail（默认）= 09:30–14:30 只判 20 日均额；14:30 后加判
    #     amount/session_progress >= min_amount（尾盘折算误差小，建仓时点集中在此）。
    #   avg_only = 盘中全天只判 20 日均额（完全忽略当日额，与回测口径差得最多）。
    l3_intraday_mode: str = "prorate_after_tail"

    def __post_init__(self) -> None:
        # 16 笔加仓模式派生（v3.19）：显式指定 pattern 时，金额序列与 A3 严格度
        # 一律从预设派生（pattern 是真相源，覆盖同时传入的 amounts/strict）；
        # None（旧账户/旧报告/旧预设）保持原字段不动，零行为变化。
        if self.installment_pattern is not None:
            if self.installment_pattern not in INSTALLMENT_PATTERNS:
                raise ValueError(
                    f"installment_pattern 必须是 {('/'.join(INSTALLMENT_PATTERNS))} 之一或 None"
                )
            preset = installment_pattern_presets()[self.installment_pattern]
            self.installment_amounts = [float(x) for x in preset["amounts"]]
            self.add_tier_strict = bool(preset["add_tier_strict"])
        if len(self.installment_amounts) != 16:
            raise ValueError("installment_amounts 必须恰好包含16笔")
        if any(float(x) <= 0 for x in self.installment_amounts):
            raise ValueError("每笔金额必须为正数")
        # 16 笔规模口径：fixed（绝对金额）或 equity（按账户权益等比缩放）。
        if self.installment_scale_mode not in ("fixed", "equity"):
            raise ValueError("installment_scale_mode 必须是 fixed/equity 之一")
        if not 0 < float(self.installment_scale_floor) <= 1:
            raise ValueError("installment_scale_floor 必须在 (0,1] 内（放大倍数下限）")
        self.installment_scale_floor = float(self.installment_scale_floor)
        # 单只个股累计投入上限（v4.1.0）：0 = 不限；None（老配置/显式 null）映射为 0.0；
        # 负数在源头拦下（400）。字段非空，存储/接口/UI 统一以 0 表示不限。
        if self.max_stock_position_amount is None:
            self.max_stock_position_amount = 0.0
        self.max_stock_position_amount = float(self.max_stock_position_amount)
        if self.max_stock_position_amount < 0:
            raise ValueError("max_stock_position_amount 必须 >= 0（元，0 = 不限）")
        if not 0 < self.volume_participation <= 1:
            raise ValueError("volume_participation 必须在(0,1]内")
        # 方案A 两段式止盈：trailing 回撤幅度须在 (0,1] 内（浮盈回撤比例，不含 0）。
        if not 0 < float(self.trailing_drawdown_pct) <= 1:
            raise ValueError("trailing_drawdown_pct 必须在 (0,1] 内（trailing 浮盈回撤清仓比例）")
        self.trailing_drawdown_pct = float(self.trailing_drawdown_pct)
        # trailing ATR 自适应（实验 M5）：cap 须在 (0,1]，且下限(trailing_drawdown_pct) < cap，
        # 否则 clamp(下限, 2×ATR/价, cap) 区间为空、自适应失效，在源头拦下。
        if not 0 < float(self.trailing_atr_cap) <= 1:
            raise ValueError("trailing_atr_cap 必须在 (0,1] 内（ATR 自适应回撤阈值上限）")
        self.trailing_atr_cap = float(self.trailing_atr_cap)
        if not self.trailing_drawdown_pct < self.trailing_atr_cap:
            raise ValueError(
                "trailing_drawdown_pct（ATR 自适应下限）必须小于 trailing_atr_cap"
                f"（当前 {self.trailing_drawdown_pct} >= {self.trailing_atr_cap}）"
            )
        # 止损锚（实验 S2/S2b）：只允许 first_entry / avg_cost，拼错在源头拦下。
        if self.stop_loss_anchor not in ("first_entry", "avg_cost"):
            raise ValueError("stop_loss_anchor 必须是 first_entry/avg_cost 之一")
        # 单轮个股腿敞口上限：须在 (0,1] 内（占账户权益比例，0.60 = 60%）。
        if not 0 < float(self.max_invested_pct) <= 1:
            raise ValueError("max_invested_pct 必须在 (0,1] 内（单轮个股腿敞口上限，占账户权益比例）")
        self.max_invested_pct = float(self.max_invested_pct)
        if self.divergence_ticks < 1:
            raise ValueError("divergence_ticks 必须至少为1")
        for name in ("commission_rate", "stamp_tax_rate", "handling_fee_rate", "regulatory_fee_rate", "transfer_fee_rate"):
            if not 0 <= getattr(self, name) < 0.1:
                raise ValueError(f"{name} 必须是非负且小于 10% 的小数比例")
        if self.min_commission < 0 or self.slippage_bps < 0:
            raise ValueError("min_commission 与 slippage_bps 不能为负")
        # 滑点模型：fixed/impact 二选一；impact 系数 k 非负。
        if self.slippage_model not in ("fixed", "impact"):
            raise ValueError("slippage_model 必须是 fixed/impact 之一")
        if self.impact_coefficient < 0:
            raise ValueError("impact_coefficient 不能为负")
        if not 0 < self.t_target_net_spread < 1:
            raise ValueError("t_target_net_spread 必须是大于0且小于1的小数（做T净利止盈阈值）")
        # 价格轨/账户轨止盈阈值：必须为 (0,1] 小数。价格轨阈值是超期降阈的基准
        # （strategy._effective_take_profit），填 0/负数会让止盈永不触发或立即触发，在源头拦下。
        for name in ("price_take_profit", "account_take_profit"):
            if not 0 < float(getattr(self, name)) <= 1:
                raise ValueError(f"{name} 必须是大于0且不超过1的小数（止盈阈值，0.15 = 15%）")
        try:
            datetime.strptime(self.t_exit_cutoff, "%H:%M")
        except (TypeError, ValueError):
            raise ValueError("t_exit_cutoff 必须是合法的 HH:MM 时间（做T尾盘强平截止点）")
        # 做T入场窗口下限：合法 HH:MM。须早于上界 14:00（on_intraday 硬编码）。
        # None = 不限制入场时间（向后兼容旧行为），跳过校验。
        if self.t_entry_start is not None:
            try:
                datetime.strptime(self.t_entry_start, "%H:%M")
            except (TypeError, ValueError):
                raise ValueError("t_entry_start 必须是合法的 HH:MM 时间（做T入场窗口下限）")
        # 做T硬截止的截止日：只允许 T+0（建仓当日）/ T+1（次日，默认）两档。
        # 在源头拦下拼写错误（如 "T0"/"t+1"），避免面板选了却悄悄退回默认口径。
        if self.t_exit_cutoff_day not in ("T+0", "T+1"):
            raise ValueError("t_exit_cutoff_day 必须是 T+0 或 T+1（做T硬截止的截止日）")
        # 深跌幅当日做T阈值：当日盘中跌幅（相对前收盘）≥ 此值时绕过底仓笔数门槛。
        # 0 视为关闭（归一化为 None，便于前端开关传值）；开启时只要 > 0 即可，
        # 不再强制 ≥ 10%——用户可自由设置 10% 以下的低门槛做T回测。
        if self.t_deep_drop_pct is not None:
            value = float(self.t_deep_drop_pct)
            if value == 0:
                self.t_deep_drop_pct = None
            elif not 0 < value <= 1:
                raise ValueError("t_deep_drop_pct 必须是大于0且不超过1的小数（深跌幅当日做T阈值，0 = 关闭）")
        # 做T准入四阈值：已可视化可调，须在源头拦下自相矛盾或无意义的值
        # （如换手上限低于下限、振幅门槛为 0），避免改完阈值后做T准入悄悄恒 False。
        if not 0 < float(self.t_min_amplitude) <= 1:
            raise ValueError("t_min_amplitude 必须在 (0,1] 内（做T准入的最小平均振幅）")
        if not 0 < float(self.t_min_expected_net_spread) <= 1:
            raise ValueError("t_min_expected_net_spread 必须在 (0,1] 内（做T准入的最小期望净利）")
        if not 0 <= float(self.t_min_turnover) <= float(self.t_max_turnover) <= 1:
            raise ValueError("做T换手率门槛需满足 0 <= t_min_turnover <= t_max_turnover <= 1")
        if not 1 <= int(self.t_min_base_entries) <= 16:
            raise ValueError("t_min_base_entries 必须在 1~16 笔之间（做T的底仓笔数门槛）")
        self.t_min_base_entries = int(self.t_min_base_entries)
        # 做T每日次数上限：1~20 次/天。0 或负值无意义（默认 1 = 旧行为，允许 1 次）；
        # 过大上限让「每日最多 x 次」形同虚设，在源头拦下自相矛盾/误填值。
        if not 1 <= int(self.t_daily_count) <= 20:
            raise ValueError("t_daily_count 必须在 1~20 次之间（做T每日次数上限，1 = 旧行为）")
        self.t_daily_count = int(self.t_daily_count)
        # 浮盈右侧回撤加仓节流：次数上限与最小间隔天数都须 >=1（0/负值无意义，源头拦下）。
        # 默认 (3, 2) = 单轮最多 3 次回撤加仓、相邻交易日不能连加。
        for _rd_name in ("right_drawdown_max_adds", "right_drawdown_gap_days"):
            if int(getattr(self, _rd_name)) < 1:
                raise ValueError(f"{_rd_name} 必须 >= 1（回撤加仓次数上限 / 最小间隔交易日）")
            setattr(self, _rd_name, int(getattr(self, _rd_name)))
        forced = int(self.force_exit_holding_days or 0)
        if not 0 <= forced <= 250:
            raise ValueError("force_exit_holding_days 必须在 0~250 个交易日之间（0 = 不限）")
        self.force_exit_holding_days = forced
        # 超期未 arm 处理模式：unarmed_clear（持有N日未arm即清，默认）/ tp_override（超期降阈止盈）
        # 二选一，拼错在源头拦下，避免面板选了却悄悄退回默认口径。
        if self.max_holding_mode not in ("unarmed_clear", "tp_override"):
            raise ValueError("max_holding_mode 必须是 unarmed_clear/tp_override 之一")
        # 超期天数阈值：None = 关闭；配置时须为 1~250 个交易日之间的整数（前端同口径预校验）。
        if self.max_holding_days is not None:
            days = int(self.max_holding_days)
            if not 1 <= days <= 250:
                raise ValueError("max_holding_days 必须在 1~250 个交易日之间（None = 关闭）")
            self.max_holding_days = days
        # 降阈后止盈阈值：仅在 tp_override 模式读取，须为 (0,1] 小数（0.03 = 3%）。
        # 0 会让 min(base, 0)=0 触发「任意微利即清」，无意义，在源头拦下。
        if self.holding_tp_override is not None:
            tp = float(self.holding_tp_override)
            if not 0 < tp <= 1:
                raise ValueError("holding_tp_override 必须在 (0,1] 内（降阈后止盈比例，0.03 = 3%）")
            self.holding_tp_override = tp
        # 硬止损：0 = 关闭；负值必须是 [-1, 0) 内的止损比例（如 -0.10 = -10%）。
        if not -1 <= float(self.stop_loss_pct) <= 0:
            raise ValueError("stop_loss_pct 必须在 [-1, 0] 内（0 = 关闭，负值 = 止损比例）")
        self.stop_loss_pct = float(self.stop_loss_pct)
        # 止损模式：fixed/atr 二选一（atr = ATR 自适应幅度，见 strategy._effective_stop_loss）。
        if self.stop_loss_mode not in ("fixed", "atr"):
            raise ValueError("stop_loss_mode 必须是 fixed/atr 之一")
        # ATR 自适应止损的 ATR 倍数：正数（幅度 = mult × ATR / 价格）。
        if float(self.stop_loss_atr_mult) <= 0:
            raise ValueError("stop_loss_atr_mult 必须为正数（ATR 倍数）")
        self.stop_loss_atr_mult = float(self.stop_loss_atr_mult)
        # ATR 自适应幅度上下限：均在 (0,1]，且 floor <= cap（否则 clamp 区间为空、自适应失效）。
        for name in ("stop_loss_atr_floor", "stop_loss_atr_cap"):
            value = float(getattr(self, name))
            if not 0 < value <= 1:
                raise ValueError(f"{name} 必须在 (0,1] 内（ATR 自适应止损幅度上下限）")
            setattr(self, name, value)
        if self.stop_loss_atr_floor > self.stop_loss_atr_cap:
            raise ValueError(
                "stop_loss_atr_floor（自适应止损幅度下限）必须小于等于 stop_loss_atr_cap"
                f"（当前 {self.stop_loss_atr_floor} > {self.stop_loss_atr_cap}）"
            )
        # 做T腿专属止损：0 = 关闭；负值须在 [-1, 0) 内（如 -0.015 = -1.5%）。
        if not -1 <= float(self.t_stop_loss_pct) <= 0:
            raise ValueError("t_stop_loss_pct 必须在 [-1, 0] 内（0 = 关闭，负值 = T腿止损比例）")
        self.t_stop_loss_pct = float(self.t_stop_loss_pct)
        self.installment_amounts = [float(x) for x in self.installment_amounts]
        # ---- ETF beta 腿校验 -------------------------------------------------
        symbol = str(self.etf_symbol or "").strip().lower()
        if not re.fullmatch(r"(sh|sz)\.\d{6}", symbol):
            raise ValueError("etf_symbol 必须是 sh/sz 前缀的 6 位代码（如 sz.159915）")
        self.etf_symbol = symbol
        if not 0 < float(self.etf_position_pct) <= 1.0:
            raise ValueError("etf_position_pct 必须在 (0, 1.0] 内（ETF 底仓占账户权益比例，上限 100%）")
        self.etf_position_pct = float(self.etf_position_pct)
        if self.etf_rebalance_enabled:
            tolerance = float(self.etf_rebalance_tolerance_pct or 0.0)
            if not 0 <= tolerance < 1:
                raise ValueError("etf_rebalance_tolerance_pct 必须在 [0, 1) 内（补仓缺口容差占权益比例）")
            self.etf_rebalance_tolerance_pct = tolerance
        # 双腿预算（新语义，个股优先 / ETF 让位）：
        #   个股腿 max_invested_pct 可占满 100%（满仓优先，1.0 合法）；
        #   ETF 底仓 etf_position_pct 单腿封顶 100%（上面已校验；共存模式仍受可用现金封顶）。
        # 不再要求并存模式「两腿相加 ≤ 1.0」——因为个股腿可满仓，两腿相加可 >1.0
        # （如 1.0 + 0.5）。个股买入现金不足时由 strategy 层卖 ETF 套钱补缺口
        # （ETF 是个股的资金储备池，被个股挤占时让位），见 strategy._beta_funding_request。
        # 旧「相加 >1.0 自动夹取 etf 腿」的静态约束已移除（会破坏「个股满仓 + ETF 底仓」）。
        if not 0 < float(self.etf_hard_stop_pct) < 1:
            raise ValueError("etf_hard_stop_pct 必须在 (0,1) 内")
        if not 0 <= float(self.etf_entry_max_deviation or 0.0) < 1:
            raise ValueError("etf_entry_max_deviation 必须在 [0,1) 内（0 表示关闭不追高保护）")
        self.etf_entry_max_deviation = float(self.etf_entry_max_deviation or 0.0)
        cooldown = int(self.etf_reentry_cooldown_days or 0)
        if not 0 <= cooldown <= 60:
            raise ValueError("etf_reentry_cooldown_days 必须在 0~60 个交易日之间（0 表示关闭冷却）")
        self.etf_reentry_cooldown_days = cooldown
        for name in ("etf_entry_ma_days", "etf_exit_ma_days"):
            value = int(getattr(self, name))
            if not 2 <= value <= 250:
                raise ValueError(f"{name} 必须在 2~250 个交易日之间")
            setattr(self, name, value)
        # ---- 补位 ETF（cash_parking）校验：仅在开启时生效，老配置零行为变化 -----
        self.etf_defensive_enabled = bool(self.etf_defensive_enabled)
        self.etf_defensive_exit_ma_enabled = bool(self.etf_defensive_exit_ma_enabled)
        self.etf_defensive_hard_stop_enabled = bool(self.etf_defensive_hard_stop_enabled)
        if self.etf_defensive_enabled:
            # 两个显式开关关闭时对应数值不生效（UI 也隐藏输入框），因此只在
            # 开启时校验/归一化，避免「关掉开关后被隐藏字段的非法旧值卡住提交」。
            if self.etf_defensive_exit_ma_enabled:
                exit_ma = int(self.etf_defensive_exit_ma_days)
                if not 2 <= exit_ma <= 250:
                    raise ValueError("etf_defensive_exit_ma_days 必须在 2~250 个交易日之间")
                self.etf_defensive_exit_ma_days = exit_ma
            if self.etf_defensive_hard_stop_enabled:
                hard_stop = float(self.etf_defensive_hard_stop_pct)
                if not 0 < hard_stop < 1:
                    raise ValueError("etf_defensive_hard_stop_pct 必须在 (0,1) 内")
                self.etf_defensive_hard_stop_pct = hard_stop
            symbols: list[str] = []
            for raw in self.etf_defensive_symbols or []:
                item = str(raw or "").strip().lower()
                if not re.fullmatch(r"(sh|sz)\.\d{6}", item):
                    raise ValueError(f"etf_defensive_symbols 含非法代码: {raw!r}")
                if item == symbol or item in symbols:
                    raise ValueError(f"etf_defensive_symbols 含重复或与主 ETF 相同的代码: {item}")
                symbols.append(item)
            if not symbols:
                raise ValueError("cash_parking 模式必须至少勾选一只补位 ETF（etf_defensive_symbols）")
            if len(symbols) > 8:
                raise ValueError("etf_defensive_symbols 最多 8 只（预算等权分摊，过多会摊薄到无意义）")
            self.etf_defensive_symbols = symbols
            budget_pct = float(self.etf_defensive_budget_pct or 0.0)
            if not 0 < budget_pct <= 0.70:
                raise ValueError("etf_defensive_budget_pct 必须在 (0,0.70] 之间（占可用现金比例）")
            self.etf_defensive_budget_pct = budget_pct
        # ---- 盈利提现校验 ----------------------------------------------------
        if self.withdraw_mode not in {"none", "monthly", "per_trade"}:
            raise ValueError("withdraw_mode 必须是 none/monthly/per_trade 之一")
        if self.withdraw_method not in {"ratio", "fixed"}:
            raise ValueError("withdraw_method 必须是 ratio/fixed 之一")
        if not 0 < float(self.withdraw_ratio) <= 1:
            raise ValueError("withdraw_ratio 必须在 (0,1] 内（提取当期盈利的比例）")
        if float(self.withdraw_fixed_amount) < 0:
            raise ValueError("withdraw_fixed_amount 不能为负")
        self.withdraw_ratio = float(self.withdraw_ratio)
        self.withdraw_fixed_amount = float(self.withdraw_fixed_amount)
        # Armed 缩量口径：非法值必须在源头 400，而不是让该项悄悄失效。
        if self.risk_volume_caliber not in ("annualized", "debiased", "cumulative"):
            raise ValueError(
                "risk_volume_caliber 必须是 annualized/debiased/cumulative 之一，"
                f"实际 {self.risk_volume_caliber}"
            )
        if not 0 < float(self.risk_volume_ratio) <= 1:
            raise ValueError("risk_volume_ratio 必须在 (0, 1]（缩量阈值占前 5 日均量的比例）")
        # ---- 闲置资金逆回购校验 ----------------------------------------------
        # 收益率是「年化小数」口径：上限卡 10%，防止把 1% 误填成 1（=100%）之类。
        self.repo_yield_min = float(self.repo_yield_min)
        self.repo_yield_max = float(self.repo_yield_max)
        if not 0 <= self.repo_yield_min <= self.repo_yield_max:
            raise ValueError("repo_yield_min 必须满足 0 <= repo_yield_min <= repo_yield_max（逆回购年化下限/上限）")
        if not 0 <= self.repo_yield_max <= 0.1:
            raise ValueError("repo_yield_max 必须在 [0, 0.1] 内（逆回购年化上限最多 10%，防误填）")
        # ---- 逆T（Reverse-T）校验 -------------------------------------------
        # 逆T净利回补阈值：须为 (0,1) 小数（严格大于0且小于1），0/1 无意义，源头拦下。
        if not 0 < float(self.reverse_t_target_net_spread) < 1:
            raise ValueError("reverse_t_target_net_spread 必须是大于0且小于1的小数（逆T净利回补阈值）")
        self.reverse_t_target_net_spread = float(self.reverse_t_target_net_spread)
        # 逆T止损：0 = 关闭；负值须在 [-1, 0) 内（如 -0.015 = -1.5%），仿 t_stop_loss_pct。
        if not -1 <= float(self.reverse_t_stop_loss_pct) <= 0:
            raise ValueError("reverse_t_stop_loss_pct 必须在 [-1, 0] 内（0 = 关闭，负值 = 逆T缺口腿止损比例）")
        self.reverse_t_stop_loss_pct = float(self.reverse_t_stop_loss_pct)
        # 逆T尾盘硬截止：合法 HH:MM。非法值在源头 400，而不是让尾盘回补悄悄失效。
        try:
            datetime.strptime(self.reverse_t_exit_cutoff, "%H:%M")
        except (TypeError, ValueError):
            raise ValueError("reverse_t_exit_cutoff 必须是合法的 HH:MM 时间（逆T尾盘强制回补截止点）")
        # 逆T入场窗口下限：合法 HH:MM 或 None（=不限制，向后兼容）。
        if self.reverse_t_entry_start is not None:
            try:
                datetime.strptime(self.reverse_t_entry_start, "%H:%M")
            except (TypeError, ValueError):
                raise ValueError("reverse_t_entry_start 必须是合法的 HH:MM 时间或 null（逆T高抛入场窗口下限）")
        # 高位触发阈值：0 = 关闭（归一化），开启时须 (0,1]。
        rally = float(self.reverse_t_rally_pct)
        if rally == 0:
            self.reverse_t_rally_pct = 0.0
        elif not 0 < rally <= 1:
            raise ValueError("reverse_t_rally_pct 必须在 (0,1] 内或为 0（逆T当日涨幅触发阈值，0 = 关闭）")
        else:
            self.reverse_t_rally_pct = rally
        # 逆T每日次数上限：1~20 次/天。0/负值/过大值无意义，源头拦下。
        if not 1 <= int(self.reverse_t_daily_count) <= 20:
            raise ValueError("reverse_t_daily_count 必须在 1~20 次之间（逆T每日次数上限）")
        self.reverse_t_daily_count = int(self.reverse_t_daily_count)
        # 单次缺口体量封顶：须为 (0,1] 小数（占可卖底仓比例）。
        if not 0 < float(self.reverse_t_max_gap_ratio) <= 1:
            raise ValueError("reverse_t_max_gap_ratio 必须在 (0,1] 内（单次逆T缺口占可卖底仓比例上限）")
        self.reverse_t_max_gap_ratio = float(self.reverse_t_max_gap_ratio)
        # ---- 实时重筛校验 ----------------------------------------------------
        self.realtime_rescreen = bool(self.realtime_rescreen)
        self.block_same_day_stop_reentry = bool(self.block_same_day_stop_reentry)
        # 盘中 L3 当日额口径：两档枚举，拼错在源头 400（避免面板选了却悄悄退回默认）。
        if self.l3_intraday_mode not in ("avg_only", "prorate_after_tail"):
            raise ValueError(
                "l3_intraday_mode 必须是 avg_only/prorate_after_tail 之一"
                f"（实际 {self.l3_intraday_mode!r}）"
            )
        # 当日已实现亏损熔断线：None/0 = 关闭；负值须在 [-1, 0) 内。
        if self.reverse_t_daily_loss_cap is not None:
            cap = float(self.reverse_t_daily_loss_cap)
            if cap == 0:
                self.reverse_t_daily_loss_cap = None
            elif not -1 <= cap < 0:
                raise ValueError("reverse_t_daily_loss_cap 必须是 [-1, 0) 内的负数或 null/0（逆T当日亏损熔断线，null = 关闭）")
            else:
                self.reverse_t_daily_loss_cap = cap

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> "StrategyConfig":
        if not value:
            return cls()
        # 先把废弃键归一到现役键（向后兼容）：仅当现役键不存在时才用旧键值补上，
        # 现役键已存在则以现役值为准、丢弃旧键（旧值不得覆盖新值）。归一后旧键
        # 既不进入下面的未知键校验，也不会作为 cls(**value) 的入参。
        value = dict(value)
        for old, new in cls._LEGACY_FIELD_ALIASES.items():
            if old in value:
                value.setdefault(new, value[old])
                value.pop(old)
        for old in cls._RETIRED_FIELD_KEYS:
            value.pop(old, None)
        # 老 weak_trend 快照只有单只字段、没有 symbols；丢弃后若 enabled 仍为 True，
        # 必须关掉，否则会以「无标的的 cash_parking」抛错或意外改变旧账户行为。
        if value.get("etf_defensive_enabled") and not value.get("etf_defensive_symbols"):
            value["etf_defensive_enabled"] = False
        names = cls.__dataclass_fields__.keys()
        unknown = set(value) - set(names)
        if unknown:
            raise ValueError(f"未知策略配置: {', '.join(sorted(unknown))}")
        # 迁移兜底（未知键校验之后、__post_init__ 之前）：老账户/旧预设只带
        # price_take_profit，若直接回落 dataclass 默认 0.15 会把「曾经 price_tp=10%」
        # 的老账户悄悄放宽到 15%。缺 account_take_profit 且有 price_take_profit 时回填，
        # 与旧实现（账户轨复用价格轨阈值）逐字等价。
        cls._backfill_account_take_profit(value)
        return cls(**value)

    @classmethod
    def from_snapshot(cls, value: dict[str, Any] | None) -> "StrategyConfig":
        """宽松合并一份历史配置快照（回测报告 / 配置预设）。

        与 :meth:`from_dict` 的严格校验相对：这里用于读取旧报告 / 旧预设，
        未知键（被删字段、未来新增字段）直接丢弃、缺字段取默认值、废弃键按
        ``_LEGACY_FIELD_ALIASES`` 归一，避免一次字段改动就让历史数据炸掉。
        已知字段的非法值仍会由 ``__post_init__`` 抛 ValueError（保留范围校验）。
        """
        if not value:
            return cls()
        merged = dict(value)
        for old, new in cls._LEGACY_FIELD_ALIASES.items():
            if old in merged:
                merged.setdefault(new, merged[old])
                merged.pop(old)
        for old in cls._RETIRED_FIELD_KEYS:
            merged.pop(old, None)
        # 同 from_dict：旧 weak_trend 快照丢弃废弃字段后不得自动启用 cash_parking。
        if merged.get("etf_defensive_enabled") and not merged.get("etf_defensive_symbols"):
            merged["etf_defensive_enabled"] = False
        names = cls.__dataclass_fields__.keys()
        known = {key: item for key, item in merged.items() if key in names}
        # 同 from_dict：先丢弃未知键、再做缺失回填（老报告/旧预设迁移兜底）。
        cls._backfill_account_take_profit(known)
        return cls(**known)

    @classmethod
    def _backfill_account_take_profit(cls, value: dict[str, Any]) -> None:
        """缺 ``account_take_profit`` 且存在 ``price_take_profit`` 时回填为后者。

        方向单向（只回填账户轨，不回填价格轨），显式传了 ``account_take_profit``
        则不动（即使与价格轨不等）；空入参已在调用方提前返回，不触发回填。
        """
        if "account_take_profit" not in value and "price_take_profit" in value:
            value["account_take_profit"] = value["price_take_profit"]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Bar:
    timestamp: datetime
    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float
    timeframe: str = "daily"
    turnover_rate: float | None = None
    prev_close: float | None = None
    bid: float | None = None
    ask: float | None = None
    # date 计算结果缓存（timestamp 构造后不变）。compare/repr/init 均关闭，
    # 不影响相等性、repr 与既有构造点。slots=True 下用 object.__setattr__ 写入。
    _date_cache: str | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def date(self) -> str:
        cached = self._date_cache
        if cached is None:
            cached = self.timestamp.date().isoformat()
            object.__setattr__(self, "_date_cache", cached)
        return cached

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("_date_cache", None)
        result["timestamp"] = self.timestamp.isoformat()
        result["date"] = self.date
        return result


@dataclass(slots=True)
class OrderRequest:
    symbol: str
    side: Side
    quantity: int
    order_type: OrderType = "MARKET"
    limit_price: float | None = None
    purpose: Purpose = "PERMANENT"
    execution_mode: str = "NEXT_OPEN"
    reason: str = ""


@dataclass(slots=True)
class Order:
    id: str
    symbol: str
    side: Side
    order_type: OrderType
    quantity: int
    remaining: int
    limit_price: float | None
    purpose: Purpose
    execution_mode: str
    reason: str
    created_at: str
    status: str = "PENDING"
    filled_quantity: int = 0
    avg_fill_price: float = 0.0
    commission: float = 0.0
    stamp_tax: float = 0.0
    handling_fee: float = 0.0
    regulatory_fee: float = 0.0
    transfer_fee: float = 0.0
    total_fee: float = 0.0
    sequence_counted: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Fill:
    id: str
    order_id: str
    symbol: str
    side: Side
    quantity: int
    price: float
    amount: float
    commission: float
    stamp_tax: float
    transfer_fee: float
    total_fee: float
    slippage: float
    timestamp: str
    purpose: Purpose
    cash_flow: float
    realized_pnl: float = 0.0
    # 新增分项放在末尾并带默认值，兼容旧账户/旧报告里的成交记录反序列化。
    handling_fee: float = 0.0
    regulatory_fee: float = 0.0
    # 所属回测轮次 id（如 R001）；None = 非轮内成交（如 ETF beta 腿或轮外成交）。
    # 新增字段放末尾并带默认值，兼容旧账户/旧报告里的成交记录反序列化。
    round_id: str | None = None
    # 操作原因：成交对应委托的 reason（建仓 / 整体止盈 / 止损X% / T止盈 / 最大持仓N日强平 …）。
    # 放末尾并带默认空串，兼容旧账户/旧报告里没有该字段的成交记录反序列化。
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Withdrawal:
    """一笔盈利提现记录：从账户现金中取出已实现盈利，模拟真实资金离场。

    提现会真实扣减 ``cash``（进而降低 ``equity`` 与可买资金），并单独记账，
    不改动 ``realized_pnl``（仍为毛口径已实现盈亏）。``amount`` 已按
    ``min(原始金额, 当时可提现金)`` 封顶，永不为负。
    """

    id: str
    date: str                          # 扣款所在交易日（YYYY-MM-DD）
    amount: float                      # 实际提取金额（已封顶）
    mode: str                          # monthly / per_trade
    method: str                        # ratio / fixed
    period_profit: float               # 当期已实现盈亏基准（提取比例的基数）
    trigger: str                       # per_trade=来源成交 id；monthly=基准月份如 2026-10
    cash_after: float = 0.0            # 提现后账户现金余额

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Position:
    symbol: str
    permanent_qty: int = 0
    permanent_cost: float = 0.0
    t_qty: int = 0
    t_cost: float = 0.0
    today_permanent_buy_qty: int = 0
    today_t_buy_qty: int = 0
    last_price: float = 0.0
    # 当前持仓成本中仍包含的买入手续费（按成本分配口径随卖出递减）。
    # 新增字段放末尾并带默认值，兼容旧账户的 _positions_internal 反序列化。
    permanent_fee: float = 0.0
    t_fee: float = 0.0
    # 指数 beta 腿（ETF）独立账本：与永久仓/做T仓互不影响，卖出时按 beta 成本结算。
    beta_qty: int = 0
    beta_cost: float = 0.0
    beta_fee: float = 0.0
    today_beta_buy_qty: int = 0
    # 逆T（先卖后买）独立账本：高位高抛底仓时 permanent_qty 减少、reverse_t_qty 记「缺口」股数，
    # reverse_t_cost 快照卖出净所得（作为回补的成本基数，开仓即定格，架构原则 3）。
    # 回补时 permanent_qty 还原、reverse_t_qty 减少，realized = reverse_t_cost − 回补成本。
    # 新增字段放末尾并带默认值，兼容旧账户 _positions_internal 反序列化。
    # 注意：reverse_t_qty 是「待回补缺口」，不是实际持有股数，故不计入 total_qty / stock_qty /
    # today_buy_qty / sellable_qty；today_reverse_t_buy_qty 也不加进 today_permanent_buy_qty
    # （回补不占用 T+1 锁定，保证次日底仓可卖数量完全恢复）。
    reverse_t_qty: int = 0
    reverse_t_cost: float = 0.0
    today_reverse_t_buy_qty: int = 0
    # 逆T高抛时被冲减的 permanent_cost/permanent_fee（按缺口股数分摊，开仓即定格）。
    # BUY RT 回补时必须原样加回，否则成本账本永久丢失 → 后续卖出 realized_pnl 虚高、
    # price_return 分母腰斩误触发止盈。新增字段放末尾并带默认值，兼容旧账户反序列化。
    reverse_t_cost_basis: float = 0.0
    reverse_t_fee_basis: float = 0.0

    @property
    def total_qty(self) -> int:
        return self.permanent_qty + self.t_qty + self.beta_qty

    @property
    def stock_qty(self) -> int:
        """个股持仓（永久仓 + 做T仓），不含 ETF beta 腿。轮动/策略只看这一项。"""
        return self.permanent_qty + self.t_qty

    @property
    def today_buy_qty(self) -> int:
        return self.today_permanent_buy_qty + self.today_t_buy_qty + self.today_beta_buy_qty

    @property
    def sellable_qty(self) -> int:
        return max(0, self.total_qty - self.today_buy_qty)

    @property
    def permanent_sellable_qty(self) -> int:
        return max(0, self.permanent_qty - self.today_permanent_buy_qty)

    @property
    def beta_sellable_qty(self) -> int:
        return max(0, self.beta_qty - self.today_beta_buy_qty)

    @property
    def average_cost(self) -> float:
        if not self.total_qty:
            return 0.0
        return money((self.permanent_cost + self.t_cost + self.beta_cost) / self.total_qty)

    @property
    def buy_fee_in_cost(self) -> float:
        """当前持仓成本中包含的买入手续费（卖出费用不在此列）。"""
        return money(self.permanent_fee + self.t_fee + self.beta_fee)

    def public_dict(self) -> dict[str, Any]:
        # 平均成本已按「分」四舍五入，用它反算市值/浮盈会产生系统性误差
        # （如 400 股 × 0.0036 元 = 1.44 元），因此单独给出未除股数的精确成本。
        total_cost = money(self.permanent_cost + self.t_cost + self.beta_cost)
        market_value = money(self.last_price * self.total_qty)
        return {
            "symbol": self.symbol,
            "total_qty": self.total_qty,
            "sellable_qty": self.sellable_qty,
            "permanent_qty": self.permanent_qty,
            "permanent_cost": money(self.permanent_cost),
            "beta_qty": self.beta_qty,
            "beta_cost": money(self.beta_cost),
            "total_cost": total_cost,
            "average_cost": self.average_cost,
            "buy_fee": self.buy_fee_in_cost,
            "t_active_qty": self.t_qty,
            # 逆T缺口股数（待回补）：>0 表示当前有未回补的高抛缺口（先卖后买在途）。
            "reverse_t_qty": self.reverse_t_qty,
            "last_price": price(self.last_price),
            "market_value": market_value,
            "float_pnl": money(market_value - total_cost),
        }


@dataclass(slots=True)
class Dataset:
    id: str
    name: str
    symbol: str
    timeframe: str
    start: str
    end: str
    rows: int
    source: str
    is_synthetic: bool
    created_at: str
    file_path: str = ""

    def to_dict(self, include_path: bool = False) -> dict[str, Any]:
        result = asdict(self)
        if not include_path:
            result.pop("file_path", None)
        return result


STRATEGY_RULES = [
    "初始资金400万元；16笔资金基准依次为10万×4、20万×4、30万×4、40万×4（fixed 口径为绝对金额；equity 口径按当前权益/初始本金缩放，下限 0.5）。equity 口径可另设『最大个股持仓金额』封顶单只个股累计投入（0 = 不限）。",
    "永久仓只进不出，直至双轨整体止盈或事件熔断；T仓独立且不占加仓序列。",
    "做T底仓笔数门槛可配置（默认 1 笔 = 首笔建仓后即可做T；深跌幅当日可绕过）；每日最多 t_daily_count 次（默认 1 = 旧行为，可配置放大到每天多次），Armed暂停，14:50后用旧仓轧平。",
    "浮盈右侧加仓：近期小高点回撤≥5%、不破前三天低点；单轮最多 right_drawdown_max_adds（默认 3）次、两次回撤加仓至少隔 right_drawdown_gap_days（默认 2 = 相邻交易日不能连加）个交易日。",
    "浮亏超跌加仓（A3）按档位先松后紧：档1 仅浮亏+缩量，档2 +收盘站回前3日低点，档3 +此前破过新低（a3_require_new_low 默认 True = 要求；设 False 时不要求，此时档3 与档2 条件相同），档4 +缩量收紧到 oversold_volume_ratio（默认 0.80）。执行：有5分钟数据时 T 日 14:30–14:50 决策、下一根5分钟K开盘执行；无盘中数据时按日线收盘信号次日开盘执行；每日最多一笔。",
    "换票日检查指数20日收益；20日跌幅<0时不建立新永久仓。",
    "首仓：有5分钟数据时在尾盘14:30–14:50发NEXT_BAR市价单（下一根5分钟K撮合，当日仅一笔）；无盘中数据或非尾盘时按收盘信号次日开盘执行。",
    "永久仓价格轨收益≥15%立即清；10%-15%进入Armed，<9.5%解除。",
    "账户轨：(永久仓浮盈+本轮T净价差)按 account_take_profit 独立判定，≥永久投入成本×该阈值（默认15%）立即清。",
    "Armed内20日新高且量价背离三选二，连续3根5分钟K线确认后清仓。",
    "VWAP下方且窗口账户收益回撤4%，连续3根5分钟K线确认后兜底清仓。",
    "止损默认不启用；事件熔断接口保留。",
    "日线无intraday时仅用上一收盘及更早信号，次日开盘执行并明确降级。",
    "行情接入：quan_quant历史日线（前复权）+腾讯实时快照/5分钟K线；模拟撮合只读行情，不连接券商。",
]


# 模拟盘新建账户 / 回测页回落默认策略参数（v4.0.1）。
# 来源：E75 基线回测作业 76d48313 的 config + 实跑 patch（withdraw_mode=none、
# price_take_profit/account_take_profit=0.1、deep_loss_threshold=-0.08、
# right_drawdown_max_adds=2），归一到 StrategyConfig 全字段后，仅保留与
# StrategyConfig 默认值不同的字段（未列字段仍取各自默认，便于后续新增字段自动兼容）。
# 目的：让模拟盘与回测用同一套经过回测验证的策略口径，避免两边默认值漂移导致
# 回测结论无法映射到模拟盘。费率字段不在此列（由全局 fee_config 单独管理）。
# 只影响「新建默认」（/api/strategy/defaults）；已有账户按架构原则 3 定格，不回填。
PAPER_DEFAULT_CONFIG_PATCH: dict = {
    "installment_scale_mode": "equity",
    "enable_t": False,
    "slippage_model": "impact",
    "impact_coefficient": 0.01,
    "right_drawdown_max_adds": 2,
    "price_take_profit": 0.1,
    "account_take_profit": 0.1,
    "trailing_take_profit_enabled": True,
    "trailing_drawdown_pct": 0.05,
    "trailing_atr_adaptive": False,
    "trailing_atr_cap": 0.08,
    "t_min_amplitude": 0.02,
    "t_min_turnover": 0.02,
    "t_max_turnover": 0.2,
    "t_min_expected_net_spread": 0.015,
    "t_target_net_spread": 0.02,
    "t_exit_cutoff": "14:45",
    "deep_loss_threshold": -0.08,
    "max_holding_days": 22,
    "max_holding_mode": "tp_override",
    "holding_tp_override": 0.03,
    "force_exit_holding_days": 30,
    "t_min_base_entries": 1,
    "t_deep_drop_pct": 0.06,
    "t_daily_count": 3,
    "etf_position_pct": 0.5,
    "etf_entry_max_deviation": 0.06,
    "etf_entry_require_exit_ma": False,
    "etf_reentry_cooldown_days": 1,
    "etf_beta_coexist": True,
    "withdraw_ratio": 0.25,
    "idle_cash_repo_enabled": True,
    "reverse_t_target_net_spread": 0.02,
    "reverse_t_stop_loss_pct": -0.02,
    "reverse_t_exit_cutoff": "14:45",
    "reverse_t_rally_pct": 0.06,
    "reverse_t_daily_loss_cap": -0.03,
}
