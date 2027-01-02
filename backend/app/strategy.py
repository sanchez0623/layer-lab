from __future__ import annotations

from abc import ABC, abstractmethod
from bisect import bisect_left, bisect_right
from datetime import datetime, time as dtime
import math
from statistics import mean

from .broker import BrokerAccount
from .domain import Bar, Fill, OrderRequest, Position, StrategyConfig
from .trading_rules import rules_for


class _ChainedBars:
    """只读序列视图：把 ``base + extra`` 拼成一根「逻辑日线序列」，不复制 base。

    盘中（on_intraday / _tail_add_requests）需要把「截至当前的合成日线」追加到
    全量 history 尾部再喂给 _risk_requests / _add_signal。旧实现用
    ``list(history) + [today_bar]`` 每根 5 分钟 bar 都完整复制一份（~1500-2000 个
    Bar 引用），是 6 年回测的主要热点之一。这里用一个 O(1) 的视图替代复制：
    仅当被索引到时才取元素，且 _risk_requests / _add_signal 只读有界尾部
    （[-20:] / [-6:-1] / _atr 窗口）与 ``len``，故整段读取成本恒定。

    仅实现调用方用到的协议：``__len__`` / ``__getitem__``（int 与 slice）。
    bisect（_holding_days）只依赖这两者，可直接作用于本视图。
    """

    __slots__ = ("_base", "_extra", "_base_len", "_total")

    def __init__(self, base: list[Bar], extra: tuple[Bar, ...]) -> None:
        self._base = base
        self._extra = extra
        self._base_len = len(base)
        self._total = self._base_len + len(extra)

    def __len__(self) -> int:
        return self._total

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(self._total))]
        if index < 0:
            index += self._total
        if index < self._base_len:
            return self._base[index]
        return self._extra[index - self._base_len]


def board_buy_quantity(symbol: str, amount: float, price: float) -> int:
    """按标的所属板块口径，把「金额 + 参考价」折算成合法买入申报股数。

    各板块最小申报与递增单位不同（科创板 min_qty=200/step=1，创业板/主板
    min_qty=100/step=100），写死 100 股整手会让科创板高价股算出低于 200 股的
    申报而被拒，进而卡住 16 笔序列。此处统一按板块规则取整：
    - 常规情况按 step 向下取整；
    - 结果低于板块最小申报时抬到最小申报（方案 2：略微透支该笔预算也要建仓，
      避免 16 笔序列因「买不起最小申报」而空转、资金闲置）；
    - 仅当价格非法或该笔金额非正时返回 0，由调用方跳过。
    """
    if price <= 0 or amount <= 0:
        return 0
    rules = rules_for(symbol)
    step = max(1, rules.step)
    raw = int(amount / price / step) * step
    return max(raw, rules.min_qty)


def board_sell_threshold(symbol: str) -> int:
    """卖出申报的最小有效股数：低于板块最小申报的零头不单独发卖单。

    科创板最小 200 股、可 1 股递增；创业板/主板 100 股整手。清仓走 broker
    的「零股整笔卖出」通道，不受此阈值约束。
    """
    rules = rules_for(symbol)
    return max(rules.min_qty, rules.step)

# 尾盘首仓窗口：只在这段时间内允许盘中建立第一笔永久仓。
# 起点含、终点不含（14:50 及之后不再发首仓），保证信号 bar 最晚是 14:45，
# 由下一根已收盘 5 分钟 K 线（≤14:50）撮合，不会拖到收盘后才发单。
TAIL_ENTRY_START = dtime(14, 30)
TAIL_ENTRY_END = dtime(14, 50)

# ---------------------------------------------------------------------------
# Armed「量价背离」量能口径：盘中把「当日至今累计量」折算成日量当量的当量单位。
# 一个 A 股交易日的盘中当量 = 9:30-11:30 + 13:00-15:00 = 240 分钟 = 48 根 5 分钟 K。
# 只有折算到日量当量，才能和日线口径的「前 5 日全天均量」同尺度比较（C2 修复）。
# ---------------------------------------------------------------------------
TRADING_MINUTES_PER_DAY = 240
INTRADAY_BARS_PER_DAY = 48

_RISK_VOLUME_CALIBERS = ("annualized", "debiased", "cumulative")

# 「debiased」口径用的实测累计分布：_VOLUME_CUM_FRACTION[k-1] = 第 k 根 5 分钟 K 收盘时，
# 当日已完成量占全天的比例（均值）。60 只 × 806 个交易日 = 48385 个完整交易日实测
# （2026-11-17，quan_quant 本地 minute5 parquet 只读统计）。
# 线性年化（annualized）等价于假设该比例 = k/48，实测早盘严重偏离：
#   09:35 实测 0.0923 vs k/48=0.0208；10:00 0.2925 vs 0.125；11:30 0.6075 vs 0.500；
#   14:00 0.7824 vs 0.750；15:00 1.0000 vs 1.000。
_VOLUME_CUM_FRACTION: tuple[float, ...] = (
    0.0923, 0.1456, 0.1896, 0.2282, 0.2623, 0.2925, 0.3228, 0.3482,
    0.3718, 0.3937, 0.4140, 0.4328, 0.4520, 0.4692, 0.4853, 0.5010,
    0.5159, 0.5298, 0.5444, 0.5576, 0.5704, 0.5832, 0.5956, 0.6075,
    0.6293, 0.6442, 0.6587, 0.6732, 0.6871, 0.7006, 0.7152, 0.7289,
    0.7424, 0.7559, 0.7693, 0.7824, 0.7975, 0.8115, 0.8255, 0.8394,
    0.8535, 0.8678, 0.8854, 0.9025, 0.9222, 0.9449, 0.9736, 1.0000,
)

# ------------------------------------------------------------------
# 策略状态单一来源：字段清单只写这一份，state_dict / load_state 由它生成。
# （属性名, 类型, 缺省值）。新增状态字段必须同步登记这张表——
# test_strategy_state.py 校验「实例属性 ⇆ 字段表」双向完备，漏加即测试失败。
# ------------------------------------------------------------------
STATE_VERSION = 1

STRATEGY_STATE_FIELDS: list[tuple[str, str, object]] = [
    ("last_add_price", "float", None),
    ("last_add_session", "int", None),
    ("had_new_low", "bool", False),
    ("armed", "bool", False),
    ("liquidating", "bool", False),
    ("close_reason", "str", ""),
    ("divergence_count", "int", 0),
    ("vwap_count", "int", 0),
    ("account_return_peak", "float", 0.0),
    ("round_t_start", "float", 0.0),
    ("t_order_submitted", "bool", False),
    ("t_exit_submitted", "bool", False),
    # 当日已成交的做T BUY 回合计数（int）：_t_eligible 以「已达 t_daily_count 上限」拦截，
    # 取代旧 bool t_traded_today（仅能表达 0/1 次/天）。start_day 清零；T BUY 成交时 +1。
    ("t_traded_today_count", "int", 0),
    # ---- 逆T（先卖后买）运行态：与正T独立，互不复用 t_* 字段。----
    # reverse_t_order_submitted：逆T高抛（SELL RT）委托已提交/成交，正在一轮逆T中（防重复建缺口）。
    # reverse_t_exit_submitted：逆T回补（BUY RT）委托已提交，防重复回补。
    # reverse_t_traded_today_count：当日已成交逆T完整回合数（_t_eligible_reverse 每日次数闸）。
    # reverse_t_realized_today：当日逆T已实现盈亏累计（BUY RT 成交时累加，亏损熔断闸用）。
    ("reverse_t_order_submitted", "bool", False),
    ("reverse_t_exit_submitted", "bool", False),
    ("reverse_t_traded_today_count", "int", 0),
    ("reverse_t_realized_today", "float", 0.0),
    ("recent_long_upper", "bool", False),
    ("event_halt", "bool", False),
    # 方案A 两段式止盈（达标转 trailing）运行态：浮盈达到激活点（price_take_profit）后
    # 不立即清仓，转移动止盈。trailing_armed=已激活；trailing_peak_return=激活后账户浮盈峰值。
    # 独立于 account_return_peak（那个被 _set_armed 在 Armed 区间重置，会破坏 trailing 基准）。
    ("trailing_armed", "bool", False),
    ("trailing_peak_return", "float", 0.0),
    ("entry_submitted_date", "date", None),
    ("add_submitted_date", "date", None),
    ("round_entry_date", "date", None),
    # 本轮首仓成本快照（首仓成交价 × 数量，架构原则 3）：stop_loss_anchor=first_entry 时
    # 作为 _returns 的固定分母，不随加仓移动。on_fill 建首仓时快照；reset_round 清零；
    # 老账户无此字段时 _returns 回落 permanent_cost（自愈，不崩、不回填在途交易）。
    ("round_first_entry_cost", "float", None),
    ("last_intraday_timestamp", "ts", None),
    # 轮次闭合时的清仓信号快照（trigger/signal_price/signal_time/price_return）：
    # 模拟盘没有独立的收尾事件，轮次明细是读时从成交流水重建的，所以必须把「决策
    # 瞬间」的信号落进账户状态，下一次轮次开始时才清空（见 on_fill 首笔建仓分支）。
    ("last_close_signal", "json", None),
    # 本轮加仓配置快照（架构原则 3，v3.19）：首仓成交时把 installment_pattern /
    # installment_amounts / add_tier_strict / 规模口径 定格，轮次内改配置不回填在途交易，
    # 下一轮首仓重新取当前 config。老账户无此字段 → 回落 config，不崩、不回填。
    ("round_installment_snapshot", "json", None),
]


def _coerce(kind: str, raw: object, default: object) -> object:
    """把落库的原始值收敛成字段类型；显式 null / 非法值一律回落缺省（防御式边界）。

    与旧手写 load_state 的口径逐字段对齐；差异只有一处改进：旧实现遇到
    「显式 null 的 int 字段」会 int(None) 直接抛 TypeError，这里回落缺省。
    """
    if raw is None:
        return default
    try:
        if kind == "bool":
            return bool(raw)
        if kind == "int":
            return int(raw)
        if kind == "float":
            return float(raw)
        if kind == "str":
            return str(raw)
        if kind == "date":
            return str(raw) if raw else default
        if kind == "ts":
            return datetime.fromisoformat(str(raw)) if raw else default
        if kind == "json":
            # 嵌套 dict 状态（如 last_close_signal）：落库后是 JSON 对象；显式 null /
            # 非对象脏数据回落缺省，避免下游 .get() 炸在非 dict 上。
            return dict(raw) if isinstance(raw, dict) else default
    except (TypeError, ValueError):
        pass
    return default


# 加仓信号 reason 的单一真相源。既作 _add_signal 返回值，也作下单 reason / 落库 /
# 前端与飞书展示文案。控制流不得用这些字符串做 == 比对（如需区分信号类型，扩成
# 枚举/常量身份再映射 label，见 docs/agents/domain-trading.md「加仓」）。
ADD_SIGNAL_RIGHT_DRAWDOWN = "浮盈右侧回撤5%"
ADD_SIGNAL_A3 = "浮亏超跌A3"


def a3_label(tier: int) -> str:
    """A3 浮亏加仓的展示 reason，带档位（tier 0-based → 档1~档4）。

    档位「先松后紧」是 A3 的核心可观测信息，拼进 reason 让成交明细 / 飞书 / 回测
    报告能直接看出是哪一档触发（档1 最松 → 档4 最严）。浮盈右侧回撤不受档位约束，
    故不带档位后缀。tier 越界时收敛到档4，不抛错。
    """
    return f"{ADD_SIGNAL_A3}_档{min(max(tier, 0), 3) + 1}"


def ensure_round_state(
    strategy: "LayeredTStrategy", account: "BrokerAccount", daily_history: list[Bar] | None,
) -> str:
    """载入策略状态后的一致性校验与自愈（64f692bb 卡死事故防线）。

    不变式：本轮序列号 sequence_index>0 时，加仓基准价 / 加仓会话 / 建仓日期
    必须非空——否则加仓永远不发、A3 超跌永不触发、超期降阈止盈失效。
    违反时从账户成交记录自愈：本轮的永久仓买入 = 最近 sequence_index 笔；
    last_add_session 取最后一笔成交日所在日线会话序号（与 on_fill 同口径）。
    无法自愈（找不到永久仓成交）时返回告警文案，由调用方落日志。

    返回："" 表示状态一致；非空表示已自愈或需人工关注的原因说明。
    """
    if account.sequence_index <= 0:
        return ""
    missing = [
        name for name in ("last_add_price", "last_add_session", "round_entry_date")
        if getattr(strategy, name) is None
    ]
    if not missing:
        return ""
    buys = [
        fill for fill in (account.trades or [])
        if fill.side == "BUY" and fill.purpose == "PERMANENT"
    ]
    if not buys:
        return f"round-state missing {missing} 且无永久仓成交记录，无法自愈，请人工核对"
    round_fills = buys[-int(account.sequence_index):]
    last = round_fills[-1]
    if strategy.last_add_price is None:
        strategy.last_add_price = last.price
    if strategy.last_add_session is None:
        fill_date = str(last.timestamp)[:10]
        strategy.last_add_session = max(
            0, len([bar for bar in (daily_history or []) if bar.date <= fill_date]) - 1
        )
    if strategy.round_entry_date is None:
        strategy.round_entry_date = str(round_fills[0].timestamp)[:10]
    return (
        f"round-state 自愈：{missing} <- price={strategy.last_add_price} "
        f"session={strategy.last_add_session} entry={strategy.round_entry_date}"
    )


class Strategy(ABC):
    @abstractmethod
    def on_daily(
        self, history: list[Bar], index_history: list[Bar], account: BrokerAccount,
        session_index: int, has_intraday: bool,
    ) -> list[OrderRequest]:
        raise NotImplementedError

    @abstractmethod
    def on_intraday(
        self, history: list[Bar], recent_bars: list[Bar], bar: Bar,
        account: BrokerAccount, index_history: list[Bar] | None = None,
        session_index: int | None = None,
    ) -> list[OrderRequest]:
        raise NotImplementedError

    @abstractmethod
    def on_fill(self, fill: Fill, session_index: int) -> None:
        raise NotImplementedError


class LayeredTStrategy(Strategy):
    def __init__(self, config: StrategyConfig | None = None) -> None:
        self.config = config or StrategyConfig()
        self.last_add_price: float | None = None
        self.last_add_session: int | None = None
        self.had_new_low = False
        self.armed = False
        self.liquidating = False
        self.close_reason = ""
        self.divergence_count = 0
        self.vwap_count = 0
        self.account_return_peak = 0.0
        self.round_t_start = 0.0
        self.t_order_submitted = False
        self.t_exit_submitted = False
        self.t_traded_today_count = 0
        # 逆T（先卖后买）运行态，见 STRATEGY_STATE_FIELDS 注释。与正T独立账本/状态。
        self.reverse_t_order_submitted = False
        self.reverse_t_exit_submitted = False
        self.reverse_t_traded_today_count = 0
        self.reverse_t_realized_today = 0.0
        self.recent_long_upper = False
        self.event_halt = False
        # 方案A 两段式止盈（达标转 trailing）运行态，见 STRATEGY_STATE_FIELDS 注释。
        self.trailing_armed = False
        self.trailing_peak_return = 0.0
        # 尾盘首仓已在本交易日提交（防同日 15:00 日终信号重复建仓）。
        self.entry_submitted_date: str | None = None
        # 尾盘加仓已在本交易日提交（防同日 15:00 日终信号重复加仓）。
        self.add_submitted_date: str | None = None
        # 本轮首个永久仓建仓日期（YYYY-MM-DD）：用于计算持有交易日数（超期降阈止盈）。
        self.round_entry_date: str | None = None
        # 本轮首仓成本快照（首仓成交价 × 数量）：stop_loss_anchor=first_entry 的固定分母。
        # 建首仓时快照（见 on_fill），reset_round 清零，老账户无此字段时回落 permanent_cost。
        self.round_first_entry_cost: float | None = None
        # live-tick 可能在同一根已收盘 5 分钟 K 线上重复触发；按 bar 时间去重，
        # 避免背离/VWAP 确认计数被同一根 bar 叠加。
        self.last_intraday_timestamp: datetime | None = None
        # 大盘门当日 memo：门只依赖「严格早于当日」的指数日线，全天不随 5 分钟 bar 变化。
        # 按 (当日日期, 指数序列长度) 记一笔，避免每根 5 分钟 bar 重扫 ~4000 根指数 bar。
        self._index_gate_memo_key: tuple[str, int] | None = None
        self._index_gate_memo_value: bool = False
        # 清仓信号诊断（见 _set_close_signal）：本轮首次判定清仓的 K 线快照。
        self._close_signal: dict | None = None
        # 已落库的清仓信号（跨 tick 保留）：回测在轮次闭合时直接读 _close_signal；
        # 模拟盘轮次是事后从成交流水重建的，只能把信号留在账户状态里，等 paper_rounds
        # 读走后再由下一轮首笔建仓清空（见 on_fill）。
        self.last_close_signal: dict | None = None
        # 本轮加仓配置快照：见 STRATEGY_STATE_FIELDS；首仓成交时定格，reset_round 清零。
        self.round_installment_snapshot: dict | None = None

    def _round_config(self, name: str, default: object = None) -> object:
        """读取本轮定格的加仓配置；无快照（老账户/空仓）时回落当前 config。"""
        snapshot = self.round_installment_snapshot
        return snapshot.get(name, default) if isinstance(snapshot, dict) else default

    def _installment_amount(
        self, account: BrokerAccount, index: int, *, apply_position_cap: bool = True,
    ) -> float:
        """取第 ``index`` 笔的实际下注金额（应用 16 笔规模口径）。

        - ``fixed``（默认）：直接取配置的绝对金额，行为与历史完全一致。
        - ``equity``：按「当前权益 / 初始本金」等比缩放。
          分母只用当前在场权益（cash + 持仓市值），**不含已提现金额**：
          提现已经离场，不再承担波动、也不参与后续加仓的规模口径，
          若把它加回会虚高 scale、在权益并未真正增长时放大加仓敞口
          （如 equity 5.5M + 已提现 3.5M、initial 4M 时，加回提现得 scale 2.25，
          剔除后为 1.375，后者才反映真实的在场资金规模）；
          再套 ``installment_scale_floor`` 下限（默认 0.5），防止权益大幅回撤时
          把下单金额压到尘粒（``board_buy_quantity`` 仍保证 ≥ 板块最小申报）。

        四处读 ``installment_amounts``（首仓/加仓/尾盘首笔/做T）统一走这里，
        单一真相源（架构原则 1）；新增口径时只改这一处。

        v3.19：轮次进行中优先读 ``round_installment_snapshot``（首仓时定格），
        中途切换加仓模式不影响在途轮次（架构原则 3）；老账户无快照则回落 config。

        v4.1.0 单只个股累计持仓金额上限（``max_stock_position_amount``，元）：
        - 只对 ``equity`` 口径生效（fixed 模式零行为变化）；``0`` = 不限
          （老配置/显式 null 在 ``__post_init__`` 映射为 0.0，0 不再归一为 None）。
        - 封顶口径：``min(等比缩放金额, 上限 − account.permanent_cost)``。
          成本口径是 ``permanent_cost``（含买入费用），不是当前市值；
          做T/逆T/ETF 腿（t_cost/beta_cost）**不计入**上限，做T 独立账本。
        - 达上限先到先停：剩余额度为 0 时返回 0，调用方据此不再发新的永久仓买单。
        - ``apply_position_cap=False``（做T ``_t_order_amount``）跳过封顶——做T
          不占累计投入额度，也不因底仓已满额而缩量。
        - 轮次内上限值定格：首仓时写入 ``round_installment_snapshot``，中途改 config
          不影响在途轮次。
        - 允许最后一手按板块最小申报略微透支上限（``board_buy_quantity`` 保证
          ≥ 最小申报，最多透支 1 手），不因「剩余额度买不起最小申报」而跳过该笔。
        """
        amounts = self._round_config("installment_amounts", self.config.installment_amounts)
        index = max(0, min(int(index), len(amounts) - 1))
        base = float(amounts[index])
        scale_mode = self._round_config("installment_scale_mode", self.config.installment_scale_mode)
        if scale_mode != "equity":
            return base
        # 缩放基数只用当前在场权益（cash + 持仓市值），不含已提现金额：
        # 提现已离场，不再承担波动，也不应作为加仓规模的依据；加回它会虚高 scale。
        base_equity = float(account.equity)
        initial = float(getattr(account, "initial_cash", 0.0) or 0.0)
        if initial <= 0 or base_equity <= 0:
            return base
        scale = base_equity / initial
        scale_floor = self._round_config("installment_scale_floor", self.config.installment_scale_floor)
        scaled = base * max(scale, float(scale_floor))
        # 单只个股累计投入上限（v4.1.0，仅 equity）：先到先停，剩余额度不足即封顶。
        # 0/None 一律视为不限、不封顶（字段非空 float，默认 0.0）。
        cap = self._round_config("max_stock_position_amount", self.config.max_stock_position_amount)
        if apply_position_cap and cap is not None and float(cap) > 0:
            scaled = min(scaled, max(0.0, float(cap) - float(account.permanent_cost)))
        return max(0.0, scaled)

    def state_dict(self) -> dict:
        dump: dict = {"state_version": STATE_VERSION}
        for name, kind, _default in STRATEGY_STATE_FIELDS:
            value = getattr(self, name)
            dump[name] = value.isoformat() if kind == "ts" and value is not None else value
        return dump

    def load_state(self, state: dict) -> None:
        # 字段迁移按 version 分支：当前 1 代内所有落库结构同构，直接收敛。
        # 未来改字段语义时在这里按 _coerce("int", state.get("state_version"), 1) 分支迁移。
        for name, kind, default in STRATEGY_STATE_FIELDS:
            setattr(self, name, _coerce(kind, state.get(name), default))
        # 迁移：旧结构用 t_traded_today(bool) 记录「当日是否已做T」，新结构改为
        # t_traded_today_count(int) 计数（支持每日多次）。老账户当日已做T且无计数时，
        # 回填 count=1，防止盘中重载状态后把「已做的那次」漏计、当天又多做一次。
        if self.t_traded_today_count <= 0 and bool(state.get("t_traded_today")):
            self.t_traded_today_count = 1

    def start_day(self, has_intraday: bool) -> None:
        self.t_order_submitted = False
        self.t_exit_submitted = False
        self.t_traded_today_count = 0
        # 逆T每日运行态清零（缺口 position.reverse_t_qty 由尾盘硬截止回补，正常不留隔夜；
        # 若因故残留，次日退出分支仍会看到 reverse_t_qty>0 并继续回补）。
        self.reverse_t_order_submitted = False
        self.reverse_t_exit_submitted = False
        self.reverse_t_traded_today_count = 0
        self.reverse_t_realized_today = 0.0
        self.recent_long_upper = False
        # 新交易日：昨日未成交的首仓委托已在日切取消，允许今天重新发尾盘首仓。
        self.entry_submitted_date = None
        self.add_submitted_date = None
        if has_intraday:
            self.divergence_count = 0
            self.vwap_count = 0

    def reset_round(self, account: BrokerAccount) -> None:
        self.last_add_price = None
        self.last_add_session = None
        self.had_new_low = False
        self.armed = False
        self.liquidating = False
        self.close_reason = ""
        self._close_signal = None
        self.divergence_count = 0
        self.vwap_count = 0
        self.account_return_peak = 0.0
        # 轮次闭合：清掉 trailing 运行态（新一轮重新从 0 判定两段式止盈）。
        self.trailing_armed = False
        self.trailing_peak_return = 0.0
        self.round_t_start = account.t_net_profit
        self.t_order_submitted = False
        self.t_exit_submitted = False
        # 轮次闭合：清逆T运行态（清仓守卫已确保清仓前回补缺口，position.reverse_t_qty 归 0）。
        self.reverse_t_order_submitted = False
        self.reverse_t_exit_submitted = False
        self.reverse_t_traded_today_count = 0
        self.reverse_t_realized_today = 0.0
        self.event_halt = False
        self.entry_submitted_date = None
        self.add_submitted_date = None
        self.round_entry_date = None
        self.round_first_entry_cost = None
        self.round_installment_snapshot = None
        account.sequence_index = 0
        account.armed_state = "OFF"

    def trigger_event_halt(self, reason: str = "事件熔断") -> None:
        self.event_halt = True
        self.liquidating = True
        self.close_reason = reason

    def _set_close_signal(self, trigger: str, bar: Bar, account: BrokerAccount, **extra: object) -> None:
        """记录清仓信号诊断：本轮首次判定清仓那一根 K 线的收盘价与触发类型。

        信号价 = 决策 K 线的 close；成交价 = 下一根 bar 开盘（含滑点）。两者之差
        就是「信号 +15%、落袋 +8.8%」里执行落差的来源，报告据此做止盈执行诊断。
        只记录首次触发（``_close_signal`` 已存在则不覆盖），保证拿到的是最初信号价。
        ``_close_signal`` 只活在内存、轮次闭合时由回测读走；另写一份
        ``last_close_signal`` 进 ``STRATEGY_STATE_FIELDS``（并同步到
        ``account.strategy_state``），让模拟盘的读时轮次重建也能拿到「决策瞬间」的
        信号价——这是历史无法回补、只能从现在开始落库的字段。
        """
        if self._close_signal is not None:
            return
        price_return, _ = self._returns(account, bar.symbol, bar.close, self.round_t_start)
        timestamp = bar.timestamp
        signal = {
            "trigger": trigger,
            "signal_price": bar.close,
            "signal_time": timestamp.isoformat() if hasattr(timestamp, "isoformat") else str(timestamp),
            "price_return": price_return,
        }
        # 附加诊断字段（如 trailing 的峰值/回撤阈值）：透出到 close_diagnostic，
        # 便于报告页归因「激活点 → 峰值 → 回撤出场」全过程。
        if extra:
            signal.update(extra)
        self._close_signal = signal
        self.last_close_signal = dict(signal)
        # 立即写一份到账户状态（本 tick 结束还会由 state_dict() 整体覆盖，双写保证
        # 即使本轮 tick 后续提前返回也不会丢信号）。
        account.strategy_state["last_close_signal"] = dict(signal)

    def on_fill(self, fill: Fill, session_index: int) -> None:
        if fill.side == "BUY" and fill.purpose == "PERMANENT":
            if self.round_entry_date is None and self.last_close_signal is not None:
                # 新一轮首笔建仓：上一轮的清仓信号已完成使命，清空避免被 paper_rounds
                # 误挂到新轮（轮次是读时重建的，只能保留最近一次闭合的信号）。
                self.last_close_signal = None
            self.last_add_price = fill.price
            self.last_add_session = session_index
            self.had_new_low = False
            # 记录本轮首个永久仓建仓日期：超期持仓降阈止盈按此计算持有交易日数。
            # 同时快照首仓成本基数（首仓成交价 × 数量，架构原则 3）：stop_loss_anchor=
            # first_entry 时 _returns 用它做固定分母，不随后续加仓移动。只在建首仓那一笔
            # （round_entry_date 尚为 None）快照一次，整轮持仓期固定。
            if self.round_entry_date is None:
                self.round_entry_date = fill.timestamp[:10]
                self.round_first_entry_cost = float(fill.price) * float(fill.quantity)
                # 加仓配置随本轮定格（v3.19，架构原则 3）：轮次中途改模式/金额口径
                # 不影响在途交易，下一轮首仓重新取当时的 config。
                self.round_installment_snapshot = {
                    "installment_pattern": self.config.installment_pattern,
                    "installment_amounts": [float(x) for x in self.config.installment_amounts],
                    "installment_scale_mode": self.config.installment_scale_mode,
                    "installment_scale_floor": float(self.config.installment_scale_floor),
                    "max_stock_position_amount": float(
                        self.config.max_stock_position_amount or 0.0
                    ),
                    "add_tier_strict": bool(self.config.add_tier_strict),
                }
        if fill.purpose == "T":
            if fill.side == "BUY":
                # 一个新做T回合开始：当日已成交回合 +1（_t_eligible 以「已达 t_daily_count
                # 上限」拦截后续入场）；复位退出提交标记，避免上一回合的 t_exit_submitted
                # 卡住本回合的退出判定（on_intraday 在 t_qty>0 且 t_exit_submitted 时直接 return）。
                self.t_traded_today_count += 1
                self.t_order_submitted = True
                self.t_exit_submitted = False
            else:
                # 回合平仓完成：释放「入场提交」闩锁，允许当日再次入场（若 t_daily_count > 1）。
                # t_qty 已归零（position.t_qty 在 _t_eligible 里天然互斥），下一根 bar 即可再评估。
                self.t_exit_submitted = True
                self.t_order_submitted = False
        if fill.purpose == "RT":
            if fill.side == "SELL":
                # 逆T高抛建缺口成交：标记一轮逆T进行中（防重复建缺口），复位回补标记。
                self.reverse_t_order_submitted = True
                self.reverse_t_exit_submitted = False
            else:
                # 逆T回补完成：当日完整回合 +1、复位入场标记、累加当日已实现盈亏（熔断闸用）。
                # realized 由 broker 记在 fill.realized_pnl（= 卖出净所得基数 − 回补成本）。
                self.reverse_t_traded_today_count += 1
                self.reverse_t_exit_submitted = True
                self.reverse_t_order_submitted = False
                self.reverse_t_realized_today += float(fill.realized_pnl or 0.0)

    def _returns(self, account: BrokerAccount, symbol: str, current_price: float,
                 round_t_start: float) -> tuple[float, float]:
        """价格/账户收益（全口径单一真相源）：驱动止损/止盈/trailing/加仓信号。

        分母按 ``config.stop_loss_anchor`` 切换（实验 S2/S2b）：
        - ``first_entry``（默认）= 本轮首仓成本快照 ``round_first_entry_cost``（固定，
          不随加仓移动）→ 加仓摊低均价后收益相对固定小分母更快到止损/止盈线，「越加越快离场」。
        - ``avg_cost`` = 移动均价 ``permanent_cost``（旧行为）→ 「越加越扛跌」。
        老账户无首仓快照（round_first_entry_cost 缺失/≤0）时自动回落 permanent_cost，
        自愈且行为退化为 avg_cost，不崩、不回填在途交易。
        """
        position = account.position(symbol)
        if position.permanent_cost <= 0:
            return 0.0, 0.0
        floating = position.permanent_qty * current_price - position.permanent_cost
        denom = position.permanent_cost
        if self.config.stop_loss_anchor == "first_entry":
            snapshot = self.round_first_entry_cost
            if snapshot is not None and float(snapshot) > 0:
                denom = float(snapshot)
        price_return = floating / denom
        account_return = (floating + account.t_net_profit - round_t_start) / denom
        return price_return, account_return

    def _take_profit_hit(self, trigger: str, ret: float, effective_tp: float, holding_days: int,
                         tp_overridden: bool, bar: Bar, account: BrokerAccount, mode: str) -> list[OrderRequest] | None:
        """价格轨/账户轨止盈共用的「激活 trailing or 旧清仓」分支（单一真相源）。

        方案A 开关开且未超期降阈：首次达到激活点不立即清仓，转 trailing（置
        trailing_armed/峰值/liquidating 闩锁），返回 None（调用方继续走到 trailing 判定块）。
        开关关：完全旧行为，到点即一次性清仓，返回清仓委托。
        超期降阈（tp_overridden=True）且尚未 arm：**直接清仓，不再叠加移动止盈**——用户本意是
        「超期后把止盈降到 holding_tp_override（如3%），到点即清」，而不是降阈后仍转移动止盈去追踪。
        已 arm 的赢家不受降阈影响（trailing_armed=True → 继续 trailing，不被强平打断）。
        价格轨与账户轨任一先到激活点都走这里——账户轨（含做T净利）常先于价格轨到点，
        两者都必须挂 trailing，否则账户轨会抢在 trailing 激活前用旧逻辑清仓。
        """
        if (self.config.trailing_take_profit_enabled and not self.trailing_armed
                and not tp_overridden):
            self.trailing_armed = True
            price_return, account_return = self._returns(account, bar.symbol, bar.close, self.round_t_start)
            self.trailing_peak_return = max(price_return, account_return)
            self.liquidating = True
            return None
        if not self.config.trailing_take_profit_enabled or (tp_overridden and not self.trailing_armed):
            # 开关关 = 完全旧行为；或超期降阈且尚未 arm = 直接清仓（不叠加移动止盈）。
            self.liquidating = True
            self.close_reason = (
                f"超期持仓{holding_days}日_{'账户轨' if '账户' in trigger else ''}止盈降至{effective_tp * 100:.0f}%"
                if tp_overridden else f"{trigger}收益达到{effective_tp * 100:.0f}%"
            )
            self._set_close_signal(trigger + "止盈", bar, account)
            return self._liquidation_requests(account.position(bar.symbol), mode)
        # trailing_armed 已 True（激活后的后续 bar 仍 ≥ 激活点，即使超期降阈也继续 trailing）：
        # 返回 None，调用方落到 trailing 判定块统一处理（更新峰值 / 判回撤）。
        return None

    def _set_armed(self, account: BrokerAccount, armed: bool, account_return: float) -> None:
        if armed and not self.armed:
            self.account_return_peak = account_return
            self.divergence_count = 0
            self.vwap_count = 0
        self.armed = armed
        account.armed_state = "ARMED" if armed else "OFF"

    def _liquidation_requests(self, position: Position, mode: str) -> list[OrderRequest]:
        requests: list[OrderRequest] = []
        # 买入申报阈值按板块口径：科创板最小申报 200 股，创业板/主板 100 股整手。
        # 只用于逆T回补（BUY）——买入没有「零股整笔」通道，低于阈值的回补单必被拒。
        # 卖出**不再**用该阈值卡：清仓卖单走 broker 的零股整笔卖出通道（见下）。
        min_declare = board_sell_threshold(position.symbol)
        # 清仓守卫：有未回补逆T缺口时，**先**发 BUY RT 回补还原底仓，再清仓——否则永久仓
        # 卖出后会留下永久裸缺口（卖飞的份额再也无法通过轮动买回）。回补单排在清仓卖单之前，
        # 撮合时先成交 BUY RT 还原 permanent_qty（回补不占 T+1 锁定，可卖数量即时恢复），
        # 随后 PERMANENT 清仓卖单即可卖还原后的底仓（还原出来的份额下一根 bar 的清仓单覆盖）。
        rt_quantity = position.reverse_t_qty
        if rt_quantity > 0 and rt_quantity >= min_declare:
            requests.append(OrderRequest(
                symbol=position.symbol, side="BUY", quantity=rt_quantity,
                purpose="RT", execution_mode=mode, reason="清仓前回补逆T缺口",
            ))
        # 清仓只发**一笔** SELL：数量覆盖整笔持仓（永久仓 + 做T仓；total_qty 已含 T 仓），
        # 按 T+1 可卖数量裁剪（sellable_qty 已扣掉当日买入的锁定份额，剩余部分次日再清）。
        # 旧口径把 T 仓与永久仓拆成两笔、且各自卡板块最小申报阈值（科创板 200 股），
        # 于是「持仓只剩 1 股零头」时两笔都不发 → position.total_qty 永远 > 0 →
        # 轮次永不闭合 → 轮动停摆（REPORT 死锁：T 仓留 1 股、永久仓留 1 股各一例）。
        # broker 侧 PERMANENT 卖出已支持跨账本（先扣可卖永久仓账本、溢出部分由 T 账本承接），
        # 因此一笔卖单即可把整笔持仓（含 T 仓零头）卖光，不留尾巴。
        # 另注：ETF beta 腿走 BETA 账本独立平仓，不计入股票腿清仓，故再与 stock_qty 取小。
        quantity = min(position.total_qty, position.sellable_qty, position.stock_qty)
        if quantity > 0:
            requests.append(OrderRequest(
                symbol=position.symbol, side="SELL", quantity=quantity,
                purpose="PERMANENT", execution_mode=mode,
                reason=self.close_reason or "整体止盈_永久仓",
            ))
        return requests

    @staticmethod
    def _atr(history: list[Bar], period: int) -> float:
        if len(history) < 2:
            return 0.0
        values = []
        for previous, current in zip(history[-period - 1:-1], history[-period:]):
            values.append(max(
                current.high - current.low,
                abs(current.high - (previous.close or current.close)),
                abs(current.low - (previous.close or current.close)),
            ))
        return mean(values) if values else 0.0

    def _effective_trailing_drawdown(self, history: list[Bar], bar: Bar) -> float:
        """trailing 回撤清仓阈值（实验 M5 ATR 自适应，决策时点口径）。

        trailing_atr_adaptive=True：``clamp(trailing_drawdown_pct, 2×ATR/价格, trailing_atr_cap)``。
        低波动（小 ATR）取下限 trailing_drawdown_pct（抗震荡磨损），高波动（大 ATR）取上限
        trailing_atr_cap（不封顶，让大趋势奔跑）。ATR 复用 ``_atr``（atr_period），
        每根 bar 重算（决策时点，非持仓期固定值）。价格 ≤0 或 ATR=0 → 回落下限。
        False：固定 trailing_drawdown_pct（旧行为，供对照实验）。
        """
        floor = self.config.trailing_drawdown_pct
        if not self.config.trailing_atr_adaptive:
            return floor
        cap = self.config.trailing_atr_cap
        price = float(bar.close) if bar.close else 0.0
        if price <= 0:
            return floor
        atr = self._atr(history, self.config.atr_period)
        if atr <= 0:
            return floor
        return min(cap, max(floor, 2.0 * atr / price))

    def _effective_stop_loss(self, history: list[Bar], bar: Bar) -> float:
        """硬止损生效阈值（负数，如 -0.10 = -10%），照搬 trailing 的 ATR 自适应 clamp 模式。

        - ``stop_loss_mode == "fixed"``：固定返回 ``stop_loss_pct``（旧行为，如 -0.10）。
        - ``stop_loss_mode == "atr"``：``-clamp(stop_loss_atr_floor,
          stop_loss_atr_mult × ATR / 价格, stop_loss_atr_cap)``——高波动股（大 ATR）给更宽
          止损（幅度大→更负，不误杀），低波动股收紧到 floor（抗震荡磨损）。ATR 复用
          ``_atr``（atr_period），每根 bar 重算（决策时点口径）。价格 ≤0 或 ATR=0 →
          回落 floor 幅度（取负）。

        注意符号：止损是负数（触发条件 ``price_return <= 生效阈值``），ATR 自适应算出的
        是幅度（正数），取负后返回。默认 ``stop_loss_mode="fixed"`` 且 ``stop_loss_pct=0``
        时返回 0（= 关闭），与旧行为逐字一致（调用方还以 ``stop_loss_pct < 0`` 作启用开关）。
        """
        fixed = self.config.stop_loss_pct
        if self.config.stop_loss_mode != "atr":
            return fixed
        floor = self.config.stop_loss_atr_floor
        cap = self.config.stop_loss_atr_cap
        price = float(bar.close) if bar.close else 0.0
        if price <= 0:
            return -floor
        atr = self._atr(history, self.config.atr_period)
        if atr <= 0:
            return -floor
        magnitude = min(cap, max(floor, self.config.stop_loss_atr_mult * atr / price))
        return -magnitude

    def _holding_days(self, history: list[Bar]) -> int:
        """本轮持有交易日数：history 里严格晚于建仓日的 bar 数量。

        history 是升序日线，建仓次日起算第 1 天；未记录入口日期返回 0。

        性能：原实现 ``sum(1 for item in history if item.date > entry)`` 是每根
        5 分钟 bar 一次 O(n) 全量扫描（~7 万 bar × ~1500 = ~2 亿次比较）。这里改用
        ``bisect_right``（按 Bar.date 升序）定位建仓日的插入点，晚于建仓日的 bar 数
        即 ``len(history) - 插入点``，O(log n)，结果与原 sum 逐字一致（含建仓日不在
        history / 早于 history 起点 / 晚于 history 终点的边界）。
        """
        if not self.round_entry_date:
            return 0
        entry = self.round_entry_date
        # bisect_right 按 date 升序找「最后一个 <= entry 的位置」：其右侧全部 > entry。
        index = bisect_right(history, entry, key=lambda item: item.date)
        return len(history) - index

    def _effective_take_profits(self, holding_days: int) -> tuple[float, float, bool]:
        """返回 (价格轨生效阈值, 账户轨生效阈值, 是否因超期降阈)。

        两轨各用自身基准（单一真相源）：
        - 价格轨基准 ``price_take_profit``；
        - 账户轨基准 ``account_take_profit``（旧实现账户轨复用价格轨阈值，已废弃）。
        两值相等时（默认配置）行为与旧实现逐字等价，零回归。

        超期处理模式 ``max_holding_mode`` 决定：
        - ``tp_override``（旧「超期降阈止盈」）：持有 ≥max_holding_days 个交易日后，
          两轨**各自**取 ``min(自身基准, holding_tp_override)``（若两者均配置）。
        - ``unarmed_clear``（默认，实验 M1 硬二元）：不降阈，两轨各取基准；
          超期未 arm 的弱家由 _risk_requests 的「未 arm 即清」分支直接清仓。
        """
        base_price = self.config.price_take_profit
        base_account = self.config.account_take_profit
        if self.config.max_holding_mode != "tp_override":
            return base_price, base_account, False
        max_days = self.config.max_holding_days
        override = self.config.holding_tp_override
        if max_days is None or override is None:
            return base_price, base_account, False
        if holding_days < int(max_days):
            return base_price, base_account, False
        floor = float(override)
        return min(base_price, floor), min(base_account, floor), True

    def _effective_take_profit(self, holding_days: int) -> tuple[float, bool]:
        """兼容包装：返回 (价格轨生效阈值, 是否因超期降阈)。

        既有调用点（报告/诊断/旧测试）只关心价格轨，语义保持不变；新代码请用
        ``_effective_take_profits`` 取两轨阈值。
        """
        price_tp, _account_tp, overridden = self._effective_take_profits(holding_days)
        return price_tp, overridden

    def _risk_requests(
        self, history: list[Bar], bar: Bar, account: BrokerAccount,
        recent_bars: list[Bar], mode: str,
    ) -> list[OrderRequest]:
        position = account.position(bar.symbol)
        price_return, account_return = self._returns(account, bar.symbol, bar.close, self.round_t_start)
        holding_days = self._holding_days(history)
        # 两轨各用自己的生效阈值（价格轨/账户轨独立判定；tp_override 超期时两轨各自降阈）。
        price_tp, account_tp, tp_overridden = self._effective_take_profits(holding_days)
        if self.event_halt:
            self.close_reason = self.close_reason or "事件熔断"
            self._set_close_signal("事件熔断", bar, account)
            return self._liquidation_requests(position, mode)
        # 判定顺序保持：价格轨先、账户轨后（改的只是每处用的阈值，不是顺序）。
        if price_return >= price_tp:
            # 方案A 两段式止盈：见 _take_profit_hit。返回非 None = 旧清仓（开关关）；
            # 返回 None = 已激活 trailing 或 trailing_armed 已 True，落到下方 trailing 判定块。
            result = self._take_profit_hit("价格轨", price_return, price_tp, holding_days,
                                           tp_overridden, bar, account, mode)
            if result is not None:
                return result
        if account_return >= account_tp:
            result = self._take_profit_hit("账户轨", account_return, account_tp, holding_days,
                                           tp_overridden, bar, account, mode)
            if result is not None:
                return result
        # 硬止损（开关：fixed 模式 stop_loss_pct < 0 才启用、0 = 关闭；atr 模式恒启用）。
        # 生效阈值走 _effective_stop_loss（fixed=固定 / atr=ATR 自适应幅度，负数）。
        # 持仓价格收益 ≤ 生效阈值即立即清仓，不等 force_exit_holding_days 强平。放在止盈
        # 检查之后（止盈优先）、强平之前（止损先于超期兜底）——浮亏到线即离场。
        effective_stop = self._effective_stop_loss(history, bar)
        stop_enabled = self.config.stop_loss_mode == "atr" or self.config.stop_loss_pct < 0
        if stop_enabled and price_return <= effective_stop:
            self.liquidating = True
            self.close_reason = f"止损{abs(effective_stop) * 100:.0f}%"
            self._set_close_signal("止损", bar, account)
            return self._liquidation_requests(position, mode)
        # 超期未 arm 处理（实验 M1 硬二元「未 arm 即清」）：持有 ≥max_holding_days 交易日且
        # trailing 尚未 arm（没到 15% 激活点）→ 立即清仓（不论浮盈/浮亏/横盘，+8% 也清）——
        # 「弱家」路径，取代旧「超期降阈 arm trailing」（那会在低位 arm trailing 制造亏损锚）。
        # 已 arm 的赢家不受此规则限制（trailing_armed 已 True → 跳过本分支，继续走下方
        # trailing，赢家不被强平打断）。放在 take-profit/止损之后（赢家先 arm / 止损优先）、
        # trailing_armed 判定之前（否则未 arm 分支不可达）。max_holding_days=None 关闭（向后兼容）。
        # 仅 max_holding_mode == "unarmed_clear" 生效；"tp_override" 模式走
        # _effective_take_profits 的降阈路径（超期后两轨各自降阈等回落，不硬清）。
        deadline = self.config.max_holding_days
        if (self.config.max_holding_mode == "unarmed_clear" and deadline
                and holding_days >= int(deadline) and not self.trailing_armed):
            self.liquidating = True
            self.close_reason = f"持有{holding_days}日未arm即清(阈值{int(deadline)}日)"
            self._set_close_signal("超期未arm清仓", bar, account)
            return self._liquidation_requests(position, mode)
        # 硬性最大持仓天数：持有 ≥N 个交易日后无条件强平（0 = 不限/关闭）。
        # 放在止盈检查之后（价/账户轨止盈优先，触发即走上面），但先于 Armed 背离
        # 辅助清仓——超期是硬兜底，不再等背离/回撤信号。
        # 与上面「未 arm 即清」的优先级：22 天规则更早清（弱家路径，未 arm 才触发），
        # 本 force_exit（默认 30）是双保险。已 arm 的赢家不受强平打断（trailing 激活即接管，
        # 强平让位）→ 加 not trailing_armed 豁免，让 trailing 把大趋势赢家带到位。
        if self.config.force_exit_holding_days and int(self.config.force_exit_holding_days) > 0 \
                and holding_days >= int(self.config.force_exit_holding_days) \
                and not self.trailing_armed:
            self.liquidating = True
            self.close_reason = f"最大持仓{int(self.config.force_exit_holding_days)}日强平"
            self._set_close_signal("超期强平", bar, account)
            return self._liquidation_requests(position, mode)
        # 方案A 两段式止盈：trailing 已激活 → 追踪激活后账户浮盈峰值，从峰值回撤
        # ≥ 生效回撤阈值才清仓。放在 liquidating 闩锁（下方 :530）之前，
        # 这样激活后每根 bar 都能更新峰值/判回撤，不被闩锁短路。
        # 已激活即 return，使 Armed 背离/VWAP 分支（15% 以下的顶部保护）彻底不可达
        # —— 15% 以上只听 trailing 的，避免 VWAP 抢在 trailing 之前把大趋势仓位踢出局。
        if self.trailing_armed:
            self.trailing_peak_return = max(self.trailing_peak_return, account_return)
            drawdown = self.trailing_peak_return - account_return
            effective_dd = self._effective_trailing_drawdown(history, bar)
            if drawdown >= effective_dd:
                self.liquidating = True
                self.close_reason = (
                    f"移动止盈回撤{effective_dd * 100:.0f}%"
                    f"_峰值{self.trailing_peak_return * 100:.0f}%"
                )
                self._set_close_signal(
                    "移动止盈", bar, account,
                    trailing_peak_return=self.trailing_peak_return,
                    trailing_drawdown_pct=effective_dd,
                )
                return self._liquidation_requests(position, mode)
            # 已激活但未回撤到位 → 不清仓，也不进 Armed 背离分支。
            return []
        if self.liquidating:
            return self._liquidation_requests(position, mode)
        if price_return >= self.config.price_armed:
            self._set_armed(account, True, account_return)
        elif price_return < self.config.price_disarm:
            self._set_armed(account, False, account_return)
        if not self.armed:
            self.divergence_count = 0
            self.vwap_count = 0
            return []

        self.account_return_peak = max(self.account_return_peak, account_return)
        if len(history) >= 20:
            is_20d_high = bar.high >= max(item.high for item in history[-20:])
            previous_five = history[-6:-1] if len(history) >= 6 else history[:-1]
            # 0.8 → 配置项（架构原则 2：可调参数可视化可编辑）
            volume_average = mean(item.volume for item in previous_five) if previous_five else bar.volume
            volume_not_supporting = bar.volume < volume_average * self.config.risk_volume_ratio
            upper_shadow = False
            for item in recent_bars[-5:]:
                body = abs(item.close - item.open)
                upper = item.high - max(item.open, item.close)
                full_range = max(item.high - item.low, 1e-9)
                if upper >= 2 * max(body, 0.01) and upper / full_range >= 0.45:
                    upper_shadow = True
                    break
            # 上影线证据源去重，不再当日 latched。
            # 旧写法 `self.recent_long_upper or upper_shadow` 让「当日出现过一次长上影」后
            # 该项全天恒 True（白送一票），与「上影回撤」在同一根 bar 上重复计数 → 三选二
            # 退化成「上影线 OR 上影回撤」。按最近 5 根窗口重算后，三项都需要当前时点的新鲜证据。
            self.recent_long_upper = upper_shadow
            atr = self._atr(history, self.config.atr_period)
            threshold = min(0.03, max(0.008, 0.4 * atr / bar.close)) if bar.close else 0.03
            high_drawdown = (bar.high - bar.close) / bar.close >= threshold
            if is_20d_high and sum((volume_not_supporting, self.recent_long_upper, high_drawdown)) >= 2:
                self.divergence_count += 1
            else:
                self.divergence_count = 0
        total_volume = sum(item.volume for item in recent_bars if item.volume > 0)
        total_amount = sum(item.amount for item in recent_bars if item.volume > 0)
        vwap = total_amount / total_volume if total_volume else bar.close
        if bar.close < vwap and self.account_return_peak - account_return >= self.config.vwap_drawdown:
            self.vwap_count += 1
        else:
            self.vwap_count = 0
        if self.divergence_count >= self.config.divergence_ticks:
            self.liquidating = True
            self.close_reason = "Armed量价背离三选二_3根5分钟K线"
            self._set_close_signal("量价背离", bar, account)
        elif self.vwap_count >= self.config.divergence_ticks:
            self.liquidating = True
            self.close_reason = "VWAP账户回撤4%_3根5分钟K线"
            self._set_close_signal("VWAP回撤", bar, account)
        return self._liquidation_requests(position, mode) if self.liquidating else []

    def on_daily(
        self, history: list[Bar], index_history: list[Bar], account: BrokerAccount,
        session_index: int, has_intraday: bool,
    ) -> list[OrderRequest]:
        if not history:
            return []
        bar = history[-1]
        position = account.position(bar.symbol)
        risk = self._risk_requests(history, bar, account, [bar], "NEXT_OPEN")
        if risk:
            return risk
        if position.total_qty == 0 and account.sequence_index == 0:
            # 同日尾盘已发首仓、或已有未结束的首仓委托时，日终不再重复申报。
            if self.entry_submitted_date == bar.date or self._has_pending_entry(account, bar.symbol):
                return []
            if not self.daily_entry_gate_open(index_history):
                return []
            amount = self._installment_amount(account, 0)
            # v4.1.0：累计投入达上限（剩余额度 0）→ 不再发首仓，避免 quantity=0 废单。
            if amount <= 0:
                return []
            # 首仓也要让位：现金不足时先整体卖补位 ETF，回款优先到账再建个股。
            funding = self._beta_funding_requests(account, amount)
            return [*funding, self._buy_request(bar, amount, "换票日首笔")]
        if (
            position.permanent_qty <= 0 or self.last_add_price is None
            or self.last_add_session is None or account.sequence_index >= 16
        ):
            return []
        if self._add_gap_blocked(history, bar, account, session_index):
            return []
        # 同日尾盘已发加仓、或已有未结束的永久仓买入委托时，日终不再重复申报。
        if self.add_submitted_date == bar.date or self._has_pending_entry(account, bar.symbol):
            return []
        signal = self._add_signal(history, account)
        if signal and not self._add_cap_blocked(account):
            amount = self._installment_amount(account, account.sequence_index)
            # v4.1.0：累计投入达上限 → 先到先停，不再发加仓单（也不触发 ETF 让位）。
            if amount <= 0:
                return []
            # 个股优先：现金不足时先整体卖补位 ETF 套钱（排在 BUY 前，回款先到账）。
            funding = self._beta_funding_requests(account, amount)
            return [*funding, self._buy_request(bar, amount, signal)]
        return []

    def _add_cap_blocked(self, account: BrokerAccount) -> bool:
        """单轮个股腿敞口封顶（先到先停）：本轮累计永久投入已达预算即不再加仓。

        - 本轮累计投入 = ``account.permanent_cost``（当前轮动持仓的永久成本，
          现成字段，不造新状态；轮动清仓换票时 positions 重建，天然归零）。
        - 预算 = ``config.max_invested_pct × account.equity``（决策时点权益，
          与 _installment_amount 的 equity 规模口径一致）。
        - 做T 占用（t_cost）不计入个股腿预算——做T 是受约束的小增强器，
          独立账本，不摊薄个股腿的加仓额度。

        返回 True 表示已达上限、本轮应停止发新的加仓单（硬顶，剩余档位不补）。
        """
        budget = float(self.config.max_invested_pct) * float(account.equity)
        return float(account.permanent_cost) >= budget

    def _beta_funding_requests(self, account: BrokerAccount, needed_amount: float) -> list[OrderRequest]:
        """个股优先：买入现金不足时，先让位卖出 ETF 腾现金（返回排在个股 BUY 之前的卖单）。

        资金让位顺序：
        1. cash_parking（补位 ETF）开启时，先整体卖出全部补位腿；停车场是临时资金位，
           个股要用钱就必须全部退出，不留零碎尾巴。
        2. 若补位腿预计回款仍不足以覆盖缺口，且 ``etf_beta_coexist=True``，再按剩余缺口
           部分卖出 159915 主腿——恢复「beta 腿给个股让位」的旧兼容行为。
        3. 补位关闭时保持旧并存模式：按完整缺口部分卖主腿。

        两笔单都是 NEXT_OPEN；回测主循环先撮合 ETF 隔夜单（卖出回款到账），再撮合
        个股 NEXT_OPEN 买单（backtest.py「卖出回款优先到账」），因此个股买单能拿到回款。
        """
        # 1.002 预留费用，与 broker/_beta_target_quantity 的「留 0.2% 给费用」口径一致。
        gap = needed_amount * 1.002 - float(account.available_cash)
        if gap <= 0:
            return []

        orders: list[OrderRequest] = []
        residual = gap

        # ---- cash_parking：整体卖出全部补位腿 ----
        if self.config.etf_defensive_enabled:
            for symbol in (self.config.etf_defensive_symbols or []):
                held = account.positions.get(symbol)
                count = held.beta_sellable_qty if held else 0
                if count <= 0:
                    continue
                orders.append(OrderRequest(
                    symbol=symbol, side="SELL", quantity=count, purpose="BETA",
                    execution_mode="NEXT_OPEN", reason="个股买入现金不足，补位ETF整体让位",
                ))
                price = float(held.last_price or 0.0)
                if price > 0:
                    # gap 已预留 1.002 费用，这里按同口径保守估计回款。
                    residual -= count * price / 1.002

            # 补位回款已覆盖缺口，或互斥模式下不允许主腿并存：不再动主腿。
            if residual <= 0 or not self.config.etf_beta_coexist:
                return orders

        # ---- 主腿 fallback：补位不足 / 未开启补位时，按缺口部分卖 159915 ----
        # ``etf_funding_sell_enabled=False`` 时不再卖主腿补个股现金缺口
        # （补位 ETF 让位不受影响；个股买单只能用手头可用现金）。
        if not self.config.etf_beta_coexist or not self.config.etf_funding_sell_enabled:
            return orders
        held = account.positions.get(self.config.etf_symbol)
        sellable = held.beta_sellable_qty if held else 0
        if sellable <= 0:
            return orders
        price = float(held.last_price or 0.0)
        if price <= 0:
            return orders
        rules = rules_for(self.config.etf_symbol)
        step = rules.step or 100
        min_qty = rules.min_qty or step
        quantity = min(int(math.ceil(residual / price / step) * step), sellable)
        if quantity >= min_qty:
            orders.append(OrderRequest(
                symbol=self.config.etf_symbol, side="SELL", quantity=quantity, purpose="BETA",
                execution_mode="NEXT_OPEN", reason="个股买入现金不足，beta主腿补流动性",
            ))
        return orders

    def _add_signal(self, history: list[Bar], account: BrokerAccount) -> str:
        """加仓信号：浮盈右侧回撤 / 浮亏超跌A3（日线与盘中合成日线共用同一口径）。"""
        if not history:
            return ""
        bar = history[-1]
        price_return, _ = self._returns(account, bar.symbol, bar.close, self.round_t_start)
        if price_return > 0 and len(history) >= 4:
            recent_high = max(item.high for item in history[-10:])
            prior_three_low = min(item.low for item in history[-4:-1])
            # 回撤加仓节流（仅此分支，A3 浮亏分支不受影响）：命中价格条件后还要过
            # _right_drawdown_blocked——单轮次数达上限 / 距最近一笔回撤加仓间隔未到，则落空。
            if (
                bar.close <= recent_high * (1 - self.config.right_drawdown)
                and bar.low >= prior_three_low
                and not self._right_drawdown_blocked(account, bar, history)
            ):
                return ADD_SIGNAL_RIGHT_DRAWDOWN
        elif price_return < 0 and len(history) >= 6:
            had_low_before = self.had_new_low
            previous_three_low = min(item.low for item in history[-4:-1])
            previous_five_volume = mean(item.volume for item in history[-6:-1])
            # 按档位「先松后紧」：sequence_index // 4 → 档1(0-3)/档2(4-7)/档3(8-11)/档4(12-15)。
            # 逐档叠加条件：档1 最松（仅浮亏+缩量<5日均量），档2 +收盘站回前3日低点，
            # 档3 +此前破过新低（a3_require_new_low 默认 True = 要求），档4 +缩量收紧到
            # oversold_volume_ratio（默认 0.80，最严）。
            # add_tier_strict=False 时全档统一用原始 A3（含破新低前置，向后兼容）。
            # v3.19：轮次进行中读首仓定格的严格度（架构原则 3），中途切换模式不回填。
            tier_strict = bool(self._round_config("add_tier_strict", self.config.add_tier_strict))
            if tier_strict:
                tier = min(account.sequence_index // 4, 3)  # 0..3
            else:
                tier = 3
            # 「先破新低」前置：仅档位路径（tier_strict=True）受 a3_require_new_low 控制，
            # 默认 True 时要求 had_new_low（档3 真正区别于档2）；设 False 时不再要求；
            # 全档统一路径保持原始 A3 的严格口径（必须 had_low_before），向后兼容。
            new_low_ok = had_low_before or (
                tier_strict and not self.config.a3_require_new_low
            )
            a3 = (
                bar.volume < previous_five_volume
                and (tier == 0 or bar.close > previous_three_low)
                and (tier <= 1 or new_low_ok)
                and (
                    tier <= 2
                    or bar.volume < previous_five_volume * self.config.oversold_volume_ratio
                )
            )
            if bar.low < self.last_add_price and bar.low < previous_three_low:
                self.had_new_low = True
            if a3:
                return a3_label(tier)
        return ""

    @staticmethod
    def _buy_request(bar: Bar, amount: float, reason: str) -> OrderRequest:
        quantity = board_buy_quantity(bar.symbol, amount, bar.close)
        return OrderRequest(
            symbol=bar.symbol, side="BUY", quantity=max(0, quantity),
            execution_mode="NEXT_OPEN", reason=reason,
        )

    @staticmethod
    def _has_pending_entry(account: BrokerAccount, symbol: str) -> bool:
        """是否已有未结束的永久仓买入委托（防止同一笔首仓重复申报）。"""
        return any(
            order.symbol == symbol and order.side == "BUY"
            and order.purpose == "PERMANENT"
            and order.status in {"PENDING", "PARTIALLY_FILLED"}
            for order in account.orders
        )

    @staticmethod
    def _last_add_date(account: BrokerAccount) -> str | None:
        """最近一笔永久仓买入的成交日（YYYY-MM-DD）；无成交记录返回 None。

        以成交记录为单一真相源（手动买入同样刷新间隔时钟），数据集刷新导致的
        行数变化不会影响本值——2026-11-16 联特科技「间隔门槛误拦」事故的根因修复。
        """
        buys = [
            fill for fill in (account.trades or [])
            if fill.side == "BUY" and fill.purpose == "PERMANENT"
        ]
        return str(buys[-1].timestamp)[:10] if buys else None

    def _add_gap_blocked(
        self, history: list[Bar], bar: Bar, account: BrokerAccount,
        session_index: int | None,
    ) -> bool:
        """加仓间隔是否未到：距最近一笔永久仓成交的交易日数 < min_add_gap_days。

        交易日数 = history ∪ {bar} 中 (成交日, bar.date] 的交易日数，按成交日期
        动态换算，天然免疫数据集刷新导致的行数漂移；无成交记录的老账户回退
        旧行序号口径（last_add_session）。

        性能：history 升序且每日一根（date 去重），(last_date, bar.date] 区间内的
        交易日数 = ``bisect_right(bar.date) - bisect_right(last_date)``；再补上当且仅当
        bar.date 未落在 history 里时的那 1 天（盘中路径 history 不含当日日线）。
        与旧的全量 set 推导逐字一致，但 O(log n) 而非 O(n)。
        """
        last_date = self._last_add_date(account)
        if last_date is not None:
            history = history or []
            # 升序日线中 (last_date, bar.date] 的根数 = 右端插入点 - 左端插入点。
            count = (
                bisect_right(history, bar.date, key=lambda item: item.date)
                - bisect_right(history, last_date, key=lambda item: item.date)
            )
            # bar.date 本身是否已在 history 里：在（日线 on_daily 路径，history 含当日）
            # 则已被上面区间计入；不在（盘中路径，history=history[:-1] 不含当日）则补 1 天。
            pos = bisect_left(history, bar.date, key=lambda item: item.date)
            bar_in_history = pos < len(history) and history[pos].date == bar.date
            if bar.date > last_date and not bar_in_history:
                count += 1
            return count < self.config.min_add_gap_days
        if session_index is None or self.last_add_session is None:
            return False
        return session_index - self.last_add_session < self.config.min_add_gap_days

    @staticmethod
    def _round_permanent_buys(account: BrokerAccount) -> list[Fill]:
        """本轮永久仓 BUY 成交列表 = 最近 ``sequence_index`` 笔永久仓买入成交。

        与 ``ensure_round_state`` 的 ``buys[-sequence_index:]`` 口径完全一致（单一真相源）：
        从成交记录推导本轮，不新增 strategy state 字段。``sequence_index <= 0``（空轮/轮动换票）
        时返回空列表——``buys[-0:]`` 会返回整条历史，故显式守卫。
        """
        sequence = int(account.sequence_index)
        if sequence <= 0:
            return []
        buys = [
            fill for fill in (account.trades or [])
            if fill.side == "BUY" and fill.purpose == "PERMANENT"
        ]
        return buys[-sequence:]

    def _right_drawdown_blocked(
        self, account: BrokerAccount, bar: Bar, history: list[Bar],
    ) -> bool:
        """浮盈右侧回撤加仓是否被节流（仅回撤信号，A3 浮亏加仓不受此闸）。

        两条闸，任一命中即拦：
        - 次数闸：本轮回撤加仓次数已达 ``right_drawdown_max_adds`` → 不再加。
        - 间隔闸：距最近一笔回撤加仓成交日的交易日数 < ``right_drawdown_gap_days``
          （默认 2 = 相邻交易日不能连加，隔 1 个完整交易日才放行）。

        间隔算法与 ``_add_gap_blocked`` **完全一致**（history ∪ {bar} 中
        ``(成交日, bar.date]`` 的交易日数 + 盘中路径 bar 不在 history 时补 1 天）。
        从本轮成交记录推导（``_round_permanent_buys``，reason == ADD_SIGNAL_RIGHT_DRAWDOWN），
        无回撤加仓记录时返回 False（不拦）。
        """
        round_drawdown_adds = [
            fill for fill in self._round_permanent_buys(account)
            if fill.reason == ADD_SIGNAL_RIGHT_DRAWDOWN
        ]
        if not round_drawdown_adds:
            return False
        if len(round_drawdown_adds) >= self.config.right_drawdown_max_adds:
            return True
        last_rd_date = str(round_drawdown_adds[-1].timestamp)[:10]
        history = history or []
        # 升序日线中 (last_rd_date, bar.date] 的根数 = 右端插入点 - 左端插入点；
        # bar.date 不在 history（盘中路径 history 不含当日日线）时补 1 天，同 _add_gap_blocked。
        count = (
            bisect_right(history, bar.date, key=lambda item: item.date)
            - bisect_right(history, last_rd_date, key=lambda item: item.date)
        )
        pos = bisect_left(history, bar.date, key=lambda item: item.date)
        bar_in_history = pos < len(history) and history[pos].date == bar.date
        if bar.date > last_rd_date and not bar_in_history:
            count += 1
        return count < self.config.right_drawdown_gap_days

    def _index_gate_open(self, index_history: list[Bar] | None, bar: Bar) -> bool:
        """盘中大盘门：只用**严格早于当日**的指数日线，避免盘中读到当日未收盘的指数价。

        与 ``on_daily`` 同一口径：21 根以上按 20 日收益 < 0 开门；数据存在但不足
        21 根保守关门；完全没有指数数据时降级开门（与日线降级路径一致）。

        性能：门只随「日」变化（prior = 严格早于当日的指数日线，全天不变），旧实现
        每根 5 分钟 bar 都重扫整个 index_history（~4000 根）。这里按
        ``(当日日期, 指数序列长度)`` memo 当日结果，全天只算一次；长度入 key 是为了
        在指数序列当日被替换/补齐时自动失效，结果仍与逐 bar 重算逐字一致。
        """
        index_history = index_history or []
        memo_key = (bar.date, len(index_history))
        if self._index_gate_memo_key == memo_key:
            return self._index_gate_memo_value
        prior = [item for item in index_history if item.date < bar.date]
        if len(prior) >= 21:
            base = prior[-21].close
            if base <= 0:
                result = True
            else:
                result = prior[-1].close / base - 1 < 0
        else:
            result = not prior
        self._index_gate_memo_key = memo_key
        self._index_gate_memo_value = result
        return result

    def daily_entry_gate_open(self, index_history: list[Bar] | None) -> bool:
        """日线首仓大盘门（on_daily 收盘口径）：与盘中门的关键差异是**含当日指数收盘**。

        - 21 根以上：20 日收益 ``index_history[-1] / index_history[-21] - 1`` ≥ 0 关门；
        - 有数据但不足 21 根：保守关门；
        - 完全没有指数数据：降级开门（不阻断建仓）。

        on_daily 与引擎事件归因（ENTRY_GATE_BLOCKED）共用此方法，保证单一真相源。
        与 ``_index_gate_open``（盘中口径，只用严格早于当日的指数日线）刻意不同：
        日线信号在收盘后决策，读当日收盘不属未来函数；尾盘首笔在盘中决策，
        只能看已收盘的指数日线——同一交易日两条路径的门判定因此可能不同。
        """
        index_history = index_history or []
        if len(index_history) >= 21:
            index_return = index_history[-1].close / index_history[-21].close - 1
            if index_return >= 0:
                return False
            return True
        if index_history:
            return False
        return True

    def _tail_entry_requests(
        self, bar: Bar, account: BrokerAccount, index_history: list[Bar] | None,
    ) -> list[OrderRequest]:
        """尾盘首仓：空仓、序列未开、14:30–14:50 且大盘门开门时发一笔 NEXT_BAR 市价买单。

        只影响「首笔永久仓」：做 T 要求 ``sequence_index ≥ 4``、加仓要求已有持仓，
        都与这里的空仓前提不重叠；风控/止盈在调用方更早执行，优先级更高。
        当日只发一笔（``entry_submitted_date`` 去重），且已有未结束首仓委托时不再重复。
        """
        if self.armed or self.liquidating or self.event_halt:
            return []
        position = account.position(bar.symbol)
        if position.total_qty != 0 or account.sequence_index != 0:
            return []
        if self.entry_submitted_date == bar.date:
            return []
        if self._has_pending_entry(account, bar.symbol):
            return []
        clock = bar.timestamp.time()
        if not (TAIL_ENTRY_START <= clock < TAIL_ENTRY_END):
            return []
        if not self._index_gate_open(index_history, bar):
            return []
        amount = self._installment_amount(account, 0)
        # v4.1.0：累计投入达上限（剩余额度 0）→ 不发首仓，避免 quantity=0 废单。
        if amount <= 0:
            return []
        # 首仓也要让位（与 on_daily 首仓同一口径）：现金不足时先整体卖补位 ETF，
        # 回款优先到账再建个股；个股买单随之降级为 NEXT_OPEN，理由同 _tail_add_requests。
        funding = self._beta_funding_requests(account, amount)
        # board_buy_quantity 已保证 ≥ 板块最小申报（方案 2：金额不足最小申报也按最小申报建仓）
        quantity = board_buy_quantity(bar.symbol, amount, bar.close)
        self.entry_submitted_date = bar.date
        return [*funding, OrderRequest(
            symbol=bar.symbol, side="BUY", quantity=quantity,
            execution_mode="NEXT_OPEN" if funding else "NEXT_BAR", reason="尾盘首笔",
        )]

    @staticmethod
    def _intraday_bars_elapsed(bar: Bar, recent_bars: list[Bar]) -> int:
        """当日已知已收盘 5 分钟 K 的根数（含决策 bar 自身）。

        只数 recent_bars 里当日的已收盘 bar，**不读墙钟**：回测（backtest.py:941
        在决策前 append(m5)）与 live-tick（main.py:1170 只保留 ``timestamp <= now``
        的当日 bar）两条路径由此得到同一个数，满足架构原则 1（单一真相源）。
        """
        today = [item for item in (recent_bars or []) if item.date == bar.date]
        if not today:
            return 0
        return len(today) + (0 if today[-1].timestamp == bar.timestamp else 1)

    @staticmethod
    def _daily_volume_equivalent(
        cum_volume: float, elapsed_bars: int, caliber: str,
    ) -> float:
        """把「当日至今累计量」折算成日量当量。

        - ``annualized``：线性年化 ``cum × 48/已过根数``。早盘只会**高估**今日量
          （09:35 +343%、10:00 +134%、11:30 +21.5%、14:00 +4.3%），因此缩量项
          偏保守、**绝不会误判**；代价是早盘缩量项基本失效（见方案报告 §七）。
        - ``debiased``  ：用 _VOLUME_CUM_FRACTION 去偏，全天近似无偏。
        - ``cumulative``：不折算（旧口径，系统性偏松，C3 已记录），仅留作回滚。
        已过根数 < 2 时调用方直接判「无法判定」（缩量项 False），不走这里。
        """
        if caliber == "cumulative":
            return cum_volume
        if caliber == "debiased":
            index = min(max(elapsed_bars, 1), INTRADAY_BARS_PER_DAY) - 1
            fraction = _VOLUME_CUM_FRACTION[index]
            return cum_volume / max(fraction, 1e-9)
        return cum_volume * INTRADAY_BARS_PER_DAY / max(2, elapsed_bars)

    @staticmethod
    def _today_daily_bar(
        history: list[Bar], bar: Bar, recent_bars: list[Bar] | None = None,
        volume_caliber: str = "cumulative",
    ) -> Bar:
        """用当日已有的 5 分钟 K 合成一根「截至当前」的日线，供盘中加仓判定。

        尾盘时段当日成交量已基本走完，用累计量近似日量，避免拿单根 5 分钟量
        与日均量比较（会把 A3 的缩量条件放大成假信号）。

        ``volume_caliber``：volume 的折算口径。默认 ``cumulative`` 不折算（旧行为，
        系统性偏松）；传 ``config.risk_volume_caliber``（默认 annualized、可切 debiased）
        则把累计量折回全天量当量——尾盘加仓路径（_tail_add_requests）与 Armed 背离路径
        现统一用 ``config.risk_volume_caliber`` 这一条可配置折算口径。
        """
        today = [item for item in (recent_bars or []) if item.date == bar.date] or [bar]
        volume = sum(item.volume for item in today)
        if volume_caliber != "cumulative":
            elapsed = LayeredTStrategy._intraday_bars_elapsed(bar, recent_bars or [bar])
            if elapsed >= 2:
                volume = LayeredTStrategy._daily_volume_equivalent(volume, elapsed, volume_caliber)
        prev_close = history[-1].close if history else bar.prev_close
        return Bar(
            timestamp=bar.timestamp, symbol=bar.symbol,
            open=today[0].open,
            high=max(item.high for item in today),
            low=min(item.low for item in today),
            close=bar.close,
            volume=volume,
            amount=sum(item.amount for item in today),
            timeframe="daily", turnover_rate=bar.turnover_rate, prev_close=prev_close,
        )

    def _tail_add_requests(
        self, history: list[Bar], recent_bars: list[Bar], bar: Bar,
        account: BrokerAccount, session_index: int | None,
    ) -> list[OrderRequest]:
        """尾盘加仓：14:30–14:50 用当日合成日线判定，NEXT_BAR 市价单下一根 5 分钟 K 成交。

        与日线加仓共用 ``_add_signal`` 口径；仅在「已有永久仓、间隔≥1交易日、
        序列<16」时生效，``session_index`` 缺失（无法判定交易日间隔）时不发单。
        当日只发一笔，且已有未结束买入委托时不再重复。
        现金不足时与 ``on_daily`` 同口径：先整体卖补位 ETF 让位（返回的卖单排在
        个股买单之前），个股买单降级为 NEXT_OPEN 等回款到账再成交。
        """
        if session_index is None or self.liquidating or self.event_halt:
            return []
        position = account.position(bar.symbol)
        if (
            position.permanent_qty <= 0 or self.last_add_price is None
            or self.last_add_session is None or account.sequence_index >= 16
        ):
            return []
        if self._add_gap_blocked(history, bar, account, session_index):
            return []
        if self.add_submitted_date == bar.date or self._has_pending_entry(account, bar.symbol):
            return []
        clock = bar.timestamp.time()
        if not (TAIL_ENTRY_START <= clock < TAIL_ENTRY_END):
            return []
        # 同 on_intraday：用 O(1) 视图拼接 history+当日合成日线，避免每根 5 分钟 bar
        # 复制整条 history。_add_signal 仅读 history[-1]/[-10:]/[-4:-1]/[-6:-1]。
        # 14:30 当日量用 risk_volume_caliber 折回全天量当量再与前 5 日全天均量比——
        # 旧口径直用 cumulative（≈全天 88%）系统性偏松，现与 Armed 背离同一条可配置折算口径。
        full_history = _ChainedBars(
            history,
            (self._today_daily_bar(
                history, bar, recent_bars,
                volume_caliber=self.config.risk_volume_caliber,
            ),),
        )
        signal = self._add_signal(full_history, account)
        # 单轮个股腿敞口封顶（先到先停）：已达 max_invested_pct 预算即不再加仓，
        # 与日线加仓（on_daily）同一道闸，剩余档位不补。
        if not signal or self._add_cap_blocked(account):
            return []
        # 下注额统一走 _installment_amount（单一真相源）：与 on_daily 日线加仓、
        # _tail_entry_requests 首仓、做T 同一口径，应用 16 笔规模口径
        # （fixed=裸档位；equity=按在场权益等比缩放）。此前这里直接读
        # installment_amounts[seq]，equity 模式下尾盘加仓会系统性偏小（漏乘
        # 权益缩放系数），与其它三条路径口径分裂——违反架构原则 1。
        amount = self._installment_amount(account, account.sequence_index)
        # v4.1.0：累计投入达上限 → 先到先停，不再发加仓单（也不触发 ETF 让位）。
        if amount <= 0:
            return []
        # 个股优先：现金不足时先整体卖补位 ETF 腾现金——与 on_daily 日线加仓同一口径
        # （架构原则 1，单一真相源）。此前这条让位逻辑只接在日线加仓上，而 5 分钟
        # 数据回测里所有加仓都走 14:30 尾盘路径（日线分支被 add_submitted_date 挡住），
        # 导致 cash_parking 的「个股优先」在盘中路径上从未生效：补位 ETF 拿满 70%
        # 现金不放，个股买单被 broker 按可用现金缩量成交（2020-03-26 实测 7832 股
        # 只成交 252 股），现金被抽干后做T只剩零头，最终卡死整轮轮动。
        funding = self._beta_funding_requests(account, amount)
        # 同上：board_buy_quantity 保证 ≥ 板块最小申报，方案 2 下不再因买不起整手而跳过
        quantity = board_buy_quantity(bar.symbol, amount, bar.close)
        self.add_submitted_date = bar.date
        # 有让位卖单时个股买单必须同步降级为 NEXT_OPEN：ETF 腿只走次日开盘撮合，
        # NEXT_BAR（下一根 5 分钟 bar）赶不上回款，仍会被按旧现金缩量成交。
        return [*funding, OrderRequest(
            symbol=bar.symbol, side="BUY", quantity=quantity,
            execution_mode="NEXT_OPEN" if funding else "NEXT_BAR", reason=signal,
        )]

    def _t_order_amount(self, account: BrokerAccount) -> float:
        """做T单笔金额跟随当前加仓档：取「下一次要加仓」的那笔金额。

        做T在 ``sequence_index >= 4`` 才启用，此时加仓档位与做T金额同源，
        让做T的资金体量与当前加仓阶段匹配（如下一次加仓 20 万，做T也用 20 万）。
        序列建满（``sequence_index >= 16``，已无「下一次加仓」）后取最大档
        （最后一笔金额），保证满仓阶段做T体量与最大加仓档一致。
        """
        index = min(account.sequence_index, len(self.config.installment_amounts) - 1)
        # 做T 独立账本：不占「最大个股持仓金额」额度，也不因底仓已满额而缩量。
        return self._installment_amount(account, index, apply_position_cap=False)

    def _t_roundtrip_cost(self) -> float:
        """一次完整做T往返的成本率估算（占投入金额的比例，小数）。

        四项双边费率各计两次、印花税仅卖出计一次、滑点买卖各一次。用于：
        ①做T准入的净价差门槛（_t_eligible）；②净利止盈的目标价换算
        （毛目标价差 = 净目标 + 本成本率）。百分比近似，忽略 min_commission
        固定佣金（做T金额 10 万~40 万时占比 <0.005%）。
        """
        # 滑点项按模型分支：fixed 用 2*slippage_bps（旧行为不变）；impact 用代表性
        # 参与率 volume_participation 做单边滑点估算 one_way = k*sqrt(volume_participation)。
        if self.config.slippage_model == "impact":
            slippage = 2 * self.config.impact_coefficient * math.sqrt(self.config.volume_participation)
        else:
            slippage = 2 * self.config.slippage_bps / 10000
        return (
            2 * (
                self.config.commission_rate + self.config.handling_fee_rate
                + self.config.regulatory_fee_rate + self.config.transfer_fee_rate
            )
            + self.config.stamp_tax_rate + slippage
        )

    def _t_eligible(self, history: list[Bar], bar: Bar, account: BrokerAccount,
                    live_turnover: float | None = None,
                    live_bid: float | None = None, live_ask: float | None = None,
                    daily_amplitude: float | None = None,
                    daily_turnover_rate: float | None = None) -> bool:
        # 与永久仓加仓同日互斥（永久仓优先、做T让位）：当日已发永久仓加仓
        # （add_submitted_date == bar.date）则不做T。反向不锁（已做T 不阻止后续加仓）。
        # 说明阻挡机制：做T新开窗口 09:35–14:00，尾盘加仓窗口 14:30–14:50，两者不重叠。
        # 在当前窗口布局下，"当日已加仓→同日再做T" 主要由 on_intraday 的结构挡住——
        # ①加仓 bar 上 _tail_add_requests 命中即 return，早于做T块；②加仓只在 14:30+ 发生，
        # 此时做T窗口已关（on_intraday 对 ≥14:00 直接 return）。本闸是把"永久仓优先"写成
        # 显式不变式的 defense-in-depth：一旦当日发过加仓，_t_eligible 恒 False，即使将来
        # 做T/加仓窗口调整到重叠、或有同日更晚的做T决策，也不会再发做T单。
        if self.add_submitted_date == bar.date:
            return False
        position = account.position(bar.symbol)
        # 深跌幅当日做T旁路：当日盘中跌幅（相对前收盘）≥ t_deep_drop_pct 时，
        # 绕过底仓笔数门槛（sequence_index ≥ t_min_base_entries）。20cm 板日内 -10% 是
        # 极端恐慌事件，抢反弹做T，退出仍走净利止盈 + T+1 尾盘强平，风险有界。
        deep_drop = False
        if self.config.t_deep_drop_pct is not None and bar.prev_close and bar.prev_close > 0:
            intraday_drop = bar.close / bar.prev_close - 1
            deep_drop = intraday_drop <= -float(self.config.t_deep_drop_pct)
        if (
            not self.config.enable_t
            or (account.sequence_index < self.config.t_min_base_entries and not deep_drop)
            or self.armed
            or self.liquidating
            # 当日做T回合已达上限（t_daily_count 可配置，默认 1 = 旧行为每日一次）。
            or self.t_traded_today_count >= self.config.t_daily_count
            or self.t_order_submitted
            # 正逆T同日互斥：当日已有未回补逆T缺口（reverse_t_qty>0）时不再做正T
            # （做了逆T当天不再做正T，反之亦然）。
            or position.reverse_t_qty > 0
            or position.t_qty or len(history) < 5
        ):
            return False
        recent = history[-5:]
        # 振幅/换手口径：调用方经 daily_amplitude/daily_turnover_rate 显式传入（参数名沿用
        # 旧名，语义随调用路径不同）：
        #   • on_daily 日线路径：传当日「全天」振幅/换手——收盘后决策，全天值合法；
        #   • on_intraday 盘中路径（回测）：传「当日至今累计」振幅/换手——逐根已收盘 5 分钟
        #     bar 累积，决策时点完全可得，无未来数据（回测曾误传全天值 → look-ahead bias）；
        #   • 模拟盘 live-tick：不传这两个（振幅走 recent 回退、换手走 live_turnover 快照）。
        # 未传时振幅回退到 recent 局部均值（避免单根 5 分钟局部振幅 ~0.3% 直接卡门槛）。
        if daily_amplitude is not None:
            average_amplitude = daily_amplitude
        else:
            average_amplitude = mean(
                (item.high - item.low) / (item.prev_close or item.open) for item in recent
            )
        # 换手率取值优先级：① 调用方显式传入的 daily_turnover_rate（回测盘中=当日至今累计，
        # 日线=全天；模拟盘不传）；② recent[-1].turnover_rate 回退（历史 bar 无换手字段时为
        # None）；③ live_turnover 实时快照兜底（腾讯快照字段[38]，做T是当日盘中决策）。
        turnover = daily_turnover_rate if daily_turnover_rate is not None else recent[-1].turnover_rate
        if turnover is None and live_turnover is not None:
            turnover = live_turnover
        if average_amplitude < self.config.t_min_amplitude or turnover is None:
            return False
        if not self.config.t_min_turnover <= turnover <= self.config.t_max_turnover:
            return False
        # 盘口同理：历史 5 分钟 bar 无盘口（腾讯只挂在当前快照 bar），缺失时用实时快照兜底。
        bid = bar.bid if bar.bid is not None else live_bid
        ask = bar.ask if bar.ask is not None else live_ask
        if bid is None or ask is None or ask <= bid or bar.volume < 100:
            return False
        # 一次完整 T 往返成本率（四项双边费率各计两次、印花税仅卖出一次、滑点买卖各一次）。
        estimated_cost = self._t_roundtrip_cost()
        if average_amplitude - estimated_cost < self.config.t_min_expected_net_spread:
            return False
        closes = [item.close for item in recent]
        one_sided_down = (
            closes[-1] < closes[-2] < closes[-3]
            and (closes[-1] < closes[-3] * 0.97 or closes[-1] < closes[0] * 0.95)
        )
        return not one_sided_down

    def _t_eligible_reverse(self, history: list[Bar], bar: Bar, account: BrokerAccount,
                            live_turnover: float | None = None,
                            live_bid: float | None = None, live_ask: float | None = None,
                            daily_amplitude: float | None = None,
                            daily_turnover_rate: float | None = None) -> bool:
        """逆T（先卖后买）准入：复用正T四阈值/往返成本/振幅/换手/盘口口径 + 逆T专属闸。

        ⚠️ 振幅/换手/盘口必须从 ``apply_bar`` 同样接线（与 ``_t_eligible`` 逐字一致），
        否则会重蹈「准入恒 False」事故（40f24d6 教训，见 docs/agents/domain-trading.md）。
        只判「准入」，不判「触发」——高位涨幅触发在 ``_reverse_t_entry_requests``。
        """
        if not self.config.enable_reverse_t:
            return False
        position = account.position(bar.symbol)
        if (
            # 与正T互斥：正T仓在途 / 逆T缺口在途 / 逆T高抛委托在途时不再新开逆T。
            position.t_qty > 0
            or position.reverse_t_qty > 0
            or self.reverse_t_order_submitted
            # 永久仓优先：当日已发永久仓加仓/首仓则不做逆T（与 _t_eligible 同一道 defense-in-depth）。
            or self.add_submitted_date == bar.date
            # Armed/清仓中、当日逆T回合已达上限、正T委托在途、历史不足——均不做逆T。
            or self.armed
            or self.liquidating
            or self.reverse_t_traded_today_count >= self.config.reverse_t_daily_count
            or self.t_order_submitted
            or len(history) < 5
        ):
            return False
        # 当日逆T已实现亏损熔断：累计达 reverse_t_daily_loss_cap（负值）即停止新开逆T。
        cap = self.config.reverse_t_daily_loss_cap
        if cap is not None and float(cap) < 0 and self.reverse_t_realized_today <= float(cap):
            return False
        # 硬前置：底仓可卖数量须达板块最小申报（逆T卖的是底仓，卖不出无从建缺口）。
        if position.permanent_sellable_qty < board_sell_threshold(bar.symbol):
            return False
        recent = history[-5:]
        # 振幅/换手/盘口：与 _t_eligible 逐字一致（调用方经 apply_bar 同样接线，防恒 False）。
        if daily_amplitude is not None:
            average_amplitude = daily_amplitude
        else:
            average_amplitude = mean(
                (item.high - item.low) / (item.prev_close or item.open) for item in recent
            )
        turnover = daily_turnover_rate if daily_turnover_rate is not None else recent[-1].turnover_rate
        if turnover is None and live_turnover is not None:
            turnover = live_turnover
        if average_amplitude < self.config.t_min_amplitude or turnover is None:
            return False
        if not self.config.t_min_turnover <= turnover <= self.config.t_max_turnover:
            return False
        bid = bar.bid if bar.bid is not None else live_bid
        ask = bar.ask if bar.ask is not None else live_ask
        if bid is None or ask is None or ask <= bid or bar.volume < 100:
            return False
        estimated_cost = self._t_roundtrip_cost()
        if average_amplitude - estimated_cost < self.config.t_min_expected_net_spread:
            return False
        # one_sided_up 过滤：连续 3 根收涨且涨幅达标时不做逆T（防在单边上涨里卖飞踏空）。
        closes = [item.close for item in recent]
        one_sided_up = (
            closes[-1] > closes[-2] > closes[-3]
            and (closes[-1] > closes[-3] * 1.03 or closes[-1] > closes[0] * 1.05)
        )
        return not one_sided_up

    def _reverse_t_exit_requests(self, bar: Bar, account: BrokerAccount, position: Position,
                                 current_time: dtime) -> list[OrderRequest]:
        """逆T缺口退出：尾盘硬截止（无条件回补）> 止损（卖飞强制回补）> 净利回补。

        优先级与正T退出一致（硬截止最优先，保证不留隔夜裸缺口）。每股净卖价基准
        ``sell_net = reverse_t_cost / reverse_t_qty``（reverse_t_cost 是高抛净所得总额，
        开仓即定格，改配置不回填在途缺口，架构原则 3）。
        """
        if self.reverse_t_exit_submitted:
            return []
        quantity = position.reverse_t_qty
        if quantity < board_sell_threshold(bar.symbol):
            # 缺口低于板块最小申报（极端零头），无法单独回补，交由清仓守卫兜底。
            return []
        sell_net = position.reverse_t_cost / quantity if quantity > 0 else 0.0
        # 1) 尾盘硬截止：到 reverse_t_exit_cutoff 无条件回补还原底仓，不留隔夜裸缺口。
        cutoff = datetime.strptime(self.config.reverse_t_exit_cutoff, "%H:%M").time()
        if current_time >= cutoff:
            self.reverse_t_exit_submitted = True
            return [OrderRequest(
                symbol=bar.symbol, side="BUY", quantity=quantity, purpose="RT",
                execution_mode="NEXT_BAR", reason="逆T尾盘截止回补",
            )]
        # 2) 止损（卖飞）：当前价 ≥ 每股净卖价 ×(1 + |stop_loss|) 即回补（买贵 = 亏），砍断卖飞。
        #    0 = 关闭。
        if self.config.reverse_t_stop_loss_pct < 0:
            stop_price = sell_net * (1 + abs(self.config.reverse_t_stop_loss_pct))
            if bar.close >= stop_price:
                self.reverse_t_exit_submitted = True
                return [OrderRequest(
                    symbol=bar.symbol, side="BUY", quantity=quantity, purpose="RT",
                    execution_mode="NEXT_BAR",
                    reason=f"逆T止损卖飞{abs(self.config.reverse_t_stop_loss_pct) * 100:.1f}%",
                )]
        # 3) 净利回补：当前价 ≤ 每股净卖价 ×(1 − 净目标 − 往返成本) 即回补锁定利润。
        target = sell_net * (1 - self.config.reverse_t_target_net_spread - self._t_roundtrip_cost())
        if bar.close <= target:
            self.reverse_t_exit_submitted = True
            return [OrderRequest(
                symbol=bar.symbol, side="BUY", quantity=quantity, purpose="RT",
                execution_mode="NEXT_BAR", reason="逆T净利回补",
            )]
        return []

    def _reverse_t_entry_requests(self, history: list[Bar], bar: Bar, account: BrokerAccount,
                                  position: Position, current_time: dtime,
                                  live_turnover: float | None, live_bid: float | None,
                                  live_ask: float | None, daily_amplitude: float | None,
                                  daily_turnover_rate: float | None) -> list[OrderRequest]:
        """逆T高抛入场：涨幅触发 + 时间窗 [entry_start,14:00) + 体量封顶（max_gap_ratio）。

        股数 = min(目标金额折股, permanent_sellable_qty × max_gap_ratio)，且 ≥ 板块最小申报。
        """
        # 时间窗：下限 reverse_t_entry_start（None = 不限制），上界硬编码 14:00（同正T）。
        if self.config.reverse_t_entry_start is not None:
            entry_start = datetime.strptime(self.config.reverse_t_entry_start, "%H:%M").time()
            if current_time < entry_start:
                return []
        if current_time >= datetime.strptime("14:00", "%H:%M").time():
            return []
        # 高位触发（v1 只做当日涨幅触发，VWAP 偏离触发留 v2）：0 = 关闭。
        rally = self.config.reverse_t_rally_pct
        if rally <= 0 or not bar.prev_close or bar.prev_close <= 0:
            return []
        if bar.close / bar.prev_close - 1 < rally:
            return []
        # 准入各闸（复用正T四阈值/盘口/振幅/换手 + 逆T专属闸 + one_sided_up 过滤）。
        if not self._t_eligible_reverse(history, bar, account, live_turnover=live_turnover,
                                        live_bid=live_bid, live_ask=live_ask,
                                        daily_amplitude=daily_amplitude,
                                        daily_turnover_rate=daily_turnover_rate):
            return []
        # 体量：目标金额折股 与 可卖底仓×max_gap_ratio 取小（缺口封顶防卖飞），≥ 板块最小申报。
        rules = rules_for(bar.symbol)
        step = max(1, rules.step)
        gap_cap = (int(position.permanent_sellable_qty * self.config.reverse_t_max_gap_ratio) // step) * step
        quantity = min(
            board_buy_quantity(bar.symbol, self._t_order_amount(account), bar.close),
            gap_cap,
            position.permanent_sellable_qty,
        )
        if quantity < board_sell_threshold(bar.symbol):
            return []
        self.reverse_t_order_submitted = True
        return [OrderRequest(
            symbol=bar.symbol, side="SELL", quantity=quantity, purpose="RT",
            execution_mode="NEXT_BAR", reason="逆T高抛_涨幅触发",
        )]

    def on_intraday(
        self, history: list[Bar], recent_bars: list[Bar], bar: Bar,
        account: BrokerAccount, index_history: list[Bar] | None = None,
        session_index: int | None = None,
        live_turnover: float | None = None,
        live_bid: float | None = None, live_ask: float | None = None,
        daily_amplitude: float | None = None,
        daily_turnover_rate: float | None = None,
    ) -> list[OrderRequest]:
        # 同一根已收盘 5 分钟 K 线只评估一次：live-tick 重试/同一 5 分钟窗口内多次
        # 轮询时，不能把「连续 3 根 5 分钟 K 线」的确认计数重复累加。
        if self.last_intraday_timestamp == bar.timestamp:
            return []
        self.last_intraday_timestamp = bar.timestamp
        # 【C2 口径修复】Armed 背离/VWAP 判定不再把「当前 5 分钟 bar」与「日线序列」混喂。
        # 先把当日已收盘数据合成一根日线（量按 caliber 折算成日量当量、high/low 用
        # running 极值、close 用当前价），再和 history 拼成**纯日线**序列：
        # 「前 5 日均量 / 日线 ATR / 20 日新高 / 上影回撤」四项全部落到日线口径，与
        # on_daily 逐字同构。_risk_requests 本体与 on_daily 均不改动，日线路径行为零变化。
        # VWAP 仍用 recent（5 分钟）与 bar.close（当前价），口径不变。
        today_bar = self._today_daily_bar(
            history, bar, recent_bars, volume_caliber=self.config.risk_volume_caliber,
        )
        # 只读有界尾部的合成日线序列：用 O(1) 视图拼接 history+today_bar，不再每根
        # 5 分钟 bar 复制整条 history（~1500-2000 引用）。_risk_requests 仅读
        # history[-20:]/[-6:-1]/_atr 窗口与 len，视图语义与完整 list 逐字一致。
        risk_history = _ChainedBars(history, (today_bar,))
        risk = self._risk_requests(risk_history, today_bar, account, recent_bars, "NEXT_BAR")
        if risk:
            return risk
        # 尾盘首仓：只在空仓时生效，且优先级低于风控/止盈（上面已处理）。
        entry = self._tail_entry_requests(bar, account, index_history)
        if entry:
            return entry
        # 尾盘加仓：已有永久仓时，按与日线相同的加仓信号在盘中成交。
        add = self._tail_add_requests(history, recent_bars, bar, account, session_index)
        if add:
            return add
        position = account.position(bar.symbol)
        current_time = bar.timestamp.time()
        if position.t_qty > 0:
            if self.t_exit_submitted:
                return []
            average_t_price = position.t_cost / position.t_qty
            # 净利止盈：目标价 = 均价 ×(1 + 净目标 + 往返成本率)。扣掉双边佣金/经手费/
            # 证管费/过户费/印花税/滑点后净赚 t_target_net_spread（默认 3%）。
            target = average_t_price * (1 + self.config.t_target_net_spread + self._t_roundtrip_cost())
            quantity = min(position.t_qty, position.permanent_sellable_qty)
            can_sell = quantity >= board_sell_threshold(bar.symbol)
            # 尾盘硬截止：按 t_exit_cutoff_day 指定截止日（T+0 建仓当日 / T+1 次日，默认），
            # 到 t_exit_cutoff（默认 14:50）仍未止盈则无条件平掉。T+1 口径下 T0 当日新建仓
            # is_overnight=False 不强平，可持有到 T1，兑现「资金 T0 或 T1 做完」；
            # T+0 口径则不看隔夜与否，当日到点必平（做T资金当日了结）。
            cutoff = datetime.strptime(self.config.t_exit_cutoff, "%H:%M").time()
            cutoff_day = self.config.t_exit_cutoff_day
            is_overnight = position.t_qty > position.today_t_buy_qty
            reached_cutoff = current_time >= cutoff and (cutoff_day == "T+0" or is_overnight)
            if reached_cutoff:
                if can_sell:
                    self.t_exit_submitted = True
                    return [OrderRequest(
                        symbol=bar.symbol, side="SELL", quantity=quantity, purpose="T",
                        execution_mode="NEXT_BAR",
                        reason="T日尾盘截止平T" if cutoff_day == "T+0" else "T+1尾盘截止平T",
                    )]
                return []
            # 做T腿专属止损：T 仓价格收益 ≤ t_stop_loss_pct（默认 -1.5%）时立即平T，
            # 砍断亏损做T。放在尾盘硬截止之后、净利止盈之前——止损优先于继续持有。
            # 0 = 关闭（向后兼容旧行为）。
            if self.config.t_stop_loss_pct < 0 and can_sell:
                t_price_return = bar.close / average_t_price - 1
                if t_price_return <= self.config.t_stop_loss_pct:
                    self.t_exit_submitted = True
                    return [OrderRequest(
                        symbol=bar.symbol, side="SELL", quantity=quantity, purpose="T",
                        execution_mode="NEXT_BAR",
                        reason=f"T止损{abs(self.config.t_stop_loss_pct)*100:.1f}%",
                    )]
            # 净利止盈：达到目标价即平T（T0 当天满足就当天做完，无需等到 T1）。
            # 整体止盈/风控清仓时 _liquidation_requests 会一并平掉T仓，作为兜底退出路径。
            if bar.close >= target and can_sell:
                self.t_exit_submitted = True
                return [OrderRequest(
                    symbol=bar.symbol, side="SELL", quantity=quantity, purpose="T",
                    execution_mode="NEXT_BAR", reason="T净利止盈",
                )]
            return []
        # ---- 逆T（先卖后买）：与正T互斥，t_qty==0 时才评估 ----
        # 有未回补缺口：优先处理退出（尾盘硬截止 > 止损卖飞 > 净利回补）。
        if position.reverse_t_qty > 0:
            exit_req = self._reverse_t_exit_requests(bar, account, position, current_time)
            if exit_req:
                return exit_req
            # 缺口仍在（回补委托已提交未成交，或尚未到回补条件）→ 本根不再走入场逻辑。
            return []
        # 无缺口且开启逆T：涨幅触发高抛建缺口；未触发则回落到下方正T入场。
        if self.config.enable_reverse_t:
            entry_req = self._reverse_t_entry_requests(
                history, bar, account, position, current_time,
                live_turnover, live_bid, live_ask, daily_amplitude, daily_turnover_rate,
            )
            if entry_req:
                return entry_req
        # 做T入场窗口：下限 t_entry_start（默认 None = 不限制入场时间，向后兼容旧行为）、
        # 上界 14:00。t_entry_start 可配置（设 "11:00" 可启用入场窗口下限）。
        if self.config.t_entry_start is not None:
            entry_start = datetime.strptime(self.config.t_entry_start, "%H:%M").time()
            if current_time < entry_start:
                return []
        if current_time >= datetime.strptime("14:00", "%H:%M").time():
            return []
        if not self._t_eligible(history, bar, account, live_turnover=live_turnover,
                                live_bid=live_bid, live_ask=live_ask,
                                daily_amplitude=daily_amplitude,
                                daily_turnover_rate=daily_turnover_rate):
            return []
        # T 仓按板块口径取股数：目标金额与可用资金分别折算后取小，
        # 再用可卖永久仓数量封顶（做T不超过底仓，避免裸卖）。
        # 做T金额跟随当前加仓档（_t_order_amount），与下一次加仓体量匹配。
        min_sell = board_sell_threshold(bar.symbol)
        quantity = min(
            board_buy_quantity(bar.symbol, self._t_order_amount(account), bar.close),
            board_buy_quantity(bar.symbol, account.available_cash, bar.close),
        )
        quantity = min(quantity, position.permanent_sellable_qty)
        if quantity < min_sell:
            return []
        self.t_order_submitted = True
        return [OrderRequest(
            symbol=bar.symbol, side="BUY", quantity=quantity, purpose="T",
            execution_mode="NEXT_BAR",
            reason=f"底仓{self.config.t_min_base_entries}笔起正T_准入通过",
        )]
