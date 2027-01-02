export type PageKey = 'backtest' | 'paper' | 'data' | 'strategy' | 'screener' | 'optimize';
export type Timeframe = 'daily' | 'tick' | '1m' | '5m';
export type OrderSide = 'buy' | 'sell';
export type OrderType = 'market' | 'limit';
/** 委托用途：PERMANENT 计入 16 笔金额序列（买入），T 为做T仓（正T，不占笔位），RT 为逆T仓（先卖后买，不占笔位）。 */
export type OrderPurpose = 'PERMANENT' | 'T' | 'RT';

export interface Dataset {
  id: string;
  name: string;
  symbol: string;
  timeframe: Timeframe | string;
  start: string;
  end: string;
  rows: number;
  source: string;
  is_synthetic: boolean;
  created_at: string;
}

/** 界面层费用配置：费率单位一律「万分之」，最低佣金单位为元。 */
export interface FeeConfig {
  commission_rate: number;
  min_commission: number;
  stamp_tax_rate: number;
  handling_fee_rate: number;
  regulatory_fee_rate: number;
  transfer_fee_rate: number;
}

export interface FeeConfigResponse {
  version: string;
  fees: FeeConfig;
  defaults: FeeConfig;
  strategy_patch: Record<string, number>;
  note: string;
  updated_at?: string | null;
}

export interface StrategyConfig {
  enable_t: boolean;
  commission_rate: number;
  min_commission: number;
  stamp_tax_rate: number;
  handling_fee_rate?: number;
  regulatory_fee_rate?: number;
  transfer_fee_rate: number;
  slippage_bps: number;
  volume_participation: number;
  /** 滑点模型：fixed=固定 slippage（bps，旧行为）/ impact=平方根冲击成本模型（随成交量变化） */
  slippage_model?: 'fixed' | 'impact';
  /** 冲击成本系数 k（>=0，默认 1.0）：impact 模式下 rate = k × √(本笔量/当日成交量) */
  impact_coefficient?: number;
  /** 做T净利止盈阈值（小数，0.03 = 扣完成本后净赚 3% 平T）；可在模拟盘账户配置里改，下一根K线起生效 */
  t_target_net_spread?: number;
  /** 做T的尾盘硬截止时间（HH:MM，默认 14:50），到点仍未止盈则无条件强平；截止日见 t_exit_cutoff_day */
  t_exit_cutoff?: string;
  /** 做T硬截止的截止日：T+0 = 建仓当日到点即强平 / T+1 = 次日尾盘截止（默认，T0 当日不强平） */
  t_exit_cutoff_day?: 'T+0' | 'T+1';
  /** 已废弃：做T金额现跟随当前加仓档 installment_amounts[sequence_index]（满仓后取最大档），本字段不再参与做T计算，仅为兼容后端 config 保留 */
  t_order_amount?: number;
  /** 价格轨止盈阈值（小数，0.15 = 15%）：持仓浮盈达到该幅度即触发价格轨清仓；也是超期降阈的基准值 */
  price_take_profit?: number;
  /** 账户轨止盈阈值（小数，0.15 = 15%）：账户口径浮盈达到该幅度触发清仓（当前实际清仓判定沿用价格轨阈值） */
  account_take_profit?: number;
  /** 超期处理的天数阈值（交易日）：持有 ≥N 个交易日后触发「超期规则」；留空/None = 关闭 */
  max_holding_days?: number | null;
  /** 超期处理模式：unarmed_clear = 持有 ≥N 日未 arm 即清（默认，硬二元）；tp_override = 超期降阈止盈（持有 ≥N 日后止盈阈值降为 holding_tp_override） */
  max_holding_mode?: 'unarmed_clear' | 'tp_override';
  /** 超期降阈后的止盈阈值（小数，0.03 = 3%）；仅 max_holding_mode='tp_override' 时生效 */
  holding_tp_override?: number | null;
  /** 硬性最大持仓天数：持有 ≥ 该交易日数后无条件强平（0 = 不限/关闭）；独立于 max_holding_days（超期降阈） */
  force_exit_holding_days?: number;
  /** 硬止损（小数，0 = 关闭，-0.10 = -10% 止损）：持仓价格收益 ≤ 该线即立即清仓，不等最大持仓天数强平 */
  stop_loss_pct?: number;
  /** 止损模式：fixed=固定 stop_loss_pct（默认）/ atr=ATR 自适应（高波动股给更宽止损） */
  stop_loss_mode?: 'fixed' | 'atr';
  /** ATR 自适应止损的 ATR 倍数（幅度 = mult × ATR / 价格，默认 2.0）；仅 stop_loss_mode='atr' 生效 */
  stop_loss_atr_mult?: number;
  /** ATR 自适应止损幅度下限（小数，0.10 = 10%）：低波动股收紧到此 */
  stop_loss_atr_floor?: number;
  /** ATR 自适应止损幅度上限（小数，0.25 = 25%）：高波动股最宽到此 */
  stop_loss_atr_cap?: number;
  /** 加仓按档位先松后紧：A3 浮亏信号随 16 笔序列档位逐级加严（false = 全档统一原始 A3） */
  add_tier_strict?: boolean;
  /** 16 笔加仓模式（v3.19）：金额曲线 + A3 严格度一次设定。
   *  tier_increasing=少到多（10/20/30/40 万各 4 笔，默认历史口径）；
   *  tier_decreasing=多到少（40/30/20/10 万各 4 笔）；tier_flat=平均（25 万 ×16）；
   *  uniform=全档统一旧版 A3。None/缺省 = 老配置，沿用后端已有金额序列。 */
  installment_pattern?: 'tier_increasing' | 'tier_decreasing' | 'tier_flat' | 'uniform' | null;
  /** 浮盈右侧回撤加仓单轮次数上限（默认 3）；仅回撤信号，A3 浮亏加仓不受限 */
  right_drawdown_max_adds?: number;
  /** 两次浮盈右侧回撤加仓的最小交易日间隔（默认 2 = 相邻交易日不能连加） */
  right_drawdown_gap_days?: number;
  /** A3 档3 是否要求「此前破过新低」前置（默认 true = 要求，让档3 真正区别于档2；false 时档3 与档2 相同） */
  a3_require_new_low?: boolean;
  /** 深跌幅当日做T：日内跌幅 ≥ 该值（小数，0.10 = 10%）绕过底仓笔数门槛；null/0 = 关闭 */
  t_deep_drop_pct?: number | null;
  /** 做T准入：近5根平均振幅下限（小数，0.04 = 4%） */
  t_min_amplitude?: number;
  /** 做T准入：换手率下限（小数，0.03 = 3%） */
  t_min_turnover?: number;
  /** 做T准入：换手率上限（小数，0.12 = 12%） */
  t_max_turnover?: number;
  /** 做T准入：期望净利下限（振幅扣掉一次往返成本后仍需 ≥ 该值，小数，0.03 = 3%） */
  t_min_expected_net_spread?: number;
  /** 做T底仓笔数门槛：累计底仓（sequence_index）达到该笔数才允许做T准入（1~16 笔，默认 1 = 首笔建仓后即可）；深跌幅当日可绕过 */
  t_min_base_entries?: number;
  /** 做T每日次数上限：一个交易日内最多允许的做T完整回合数（1~20，默认 1 = 旧行为每日一次） */
  t_daily_count?: number;
  /** 逆T总开关：先卖后买（高位高抛一笔、价格回补到位再买回）；默认关闭 */
  enable_reverse_t?: boolean;
  /** 逆T净利回补阈值（小数，0.012 = 高抛后价格回落 1.2% 即买回）；校验 0 < x < 1（严格） */
  reverse_t_target_net_spread?: number;
  /** 逆T缺口腿止损（小数，0 = 关闭，-0.015 = -1.5% 止损）；校验 -1 <= x <= 0 */
  reverse_t_stop_loss_pct?: number;
  /** 逆T尾盘硬截止时刻（HH:MM，默认 14:50），到点仍未买回则无条件买回 */
  reverse_t_exit_cutoff?: string;
  /** 逆T高抛入场窗口下限（HH:MM；null = 不限制）；上界硬编码 14:00 */
  reverse_t_entry_start?: string | null;
  /** 逆T高位触发涨幅阈值（小数，0.02 = 当日涨 2% 触发高抛；0 = 关闭该项）；校验 0 <= x <= 1 */
  reverse_t_rally_pct?: number;
  /** 逆T每日回合上限（整数，1~20，默认 1） */
  reverse_t_daily_count?: number;
  /** 单次缺口上限：缺口 ≤ 可卖底仓 × 该比例（小数，0.5 = 50%）；校验 0 < x <= 1 */
  reverse_t_max_gap_ratio?: number;
  /** 当日逆T亏损熔断线（小数；null = 关闭，负值如 -0.02 = -2%）；校验 null 或 -1 <= x < 0 */
  reverse_t_daily_loss_cap?: number | null;
  /** 指数 beta 腿：空仓期间持有创业板 ETF，选到个股后卖出换股 */
  etf_beta_enabled?: boolean;
  etf_symbol?: string;
  /** 补位 ETF（cash_parking）：默认 false；个股与 159915 双空仓且 T 日未选股时，T+1 开盘等权买入 */
  etf_defensive_enabled?: boolean;
  /** 补位 ETF 自身出场均线（按补位 ETF 自身收盘价，跌破即卖） */
  etf_defensive_exit_ma_days?: number;
  /** 补位出场均线开关（默认 true）；false = 不按自身均线出场，只保留硬止损与让位 */
  etf_defensive_exit_ma_enabled?: boolean;
  /** 补位 ETF 独立硬止损（0~1），不复用主腿 etf_hard_stop_pct */
  etf_defensive_hard_stop_pct?: number;
  /** 补位独立硬止损开关（默认 true）；false = 不按自身回撤止损，只保留均线出场与让位 */
  etf_defensive_hard_stop_enabled?: boolean;
  /** 勾选的补位 ETF 列表（可多选、等权分摊） */
  etf_defensive_symbols?: string[];
  /** 补位总预算占可用现金比例（0~0.70），在未持仓候选间等权分摊 */
  etf_defensive_budget_pct?: number;
  /** ETF 仓位占账户权益比例（小数，0.2 = 20%，上限 1.0；并存模式下仍受可用现金封顶） */
  etf_position_pct?: number;
  /** 持仓期再平衡补仓（默认 false）：持有主腿期间用可用现金把敞口补回 etf_position_pct 目标 */
  etf_rebalance_enabled?: boolean;
  /** 再平衡触发的最小缺口（占权益比例，小数；默认 0.05 = 5%） */
  etf_rebalance_tolerance_pct?: number;
  /** 个股买入现金不足时是否允许卖 159915 主腿补流动性（默认 true，保持旧行为） */
  etf_funding_sell_enabled?: boolean;
  /** 入场趋势过滤：指数收盘站上 N 日均线才买 */
  etf_entry_ma_days?: number;
  /** 出场：指数收盘跌破 N 日均线清仓 */
  etf_exit_ma_days?: number;
  /** ETF 硬止损：较建仓成本回撤达到该比例清仓（小数，0.06 = 6%） */
  etf_hard_stop_pct?: number;
  /** 入场不追高：指数相对入场均线的偏离上限（小数，0.08 = 8%）；0 表示关闭 */
  etf_entry_max_deviation?: number;
  /** 清仓后冷却：至少 N 个交易日内不再建仓；0 表示关闭 */
  etf_reentry_cooldown_days?: number;
  /** 入场是否额外要求「同时站上出场均线」：True=要（防 T+1 隔日空转，入场更晚）；False=只看入场均线 */
  etf_entry_require_exit_ma?: boolean;
  /** beta 腿是否与个股并存：False=互斥（个股空仓才建、选到个股清仓）；True=同持，建仓额度按可用现金封顶 */
  etf_beta_coexist?: boolean;
  /** 盈利提现模式：none=关闭 / monthly=每月提现 / per_trade=每笔提现 */
  withdraw_mode?: 'none' | 'monthly' | 'per_trade';
  /** 盈利提现提取方式：ratio=按盈利比例 / fixed=按固定金额 */
  withdraw_method?: 'ratio' | 'fixed';
  /** 按盈利比例提取的比例（小数，0.2 = 20%） */
  withdraw_ratio?: number;
  /** 按固定金额提取的金额（元，>=0） */
  withdraw_fixed_amount?: number;
  /** 每月提现开关：当月不盈利（已实现盈亏 <= 0）则不提取；仅 monthly 模式生效 */
  withdraw_skip_when_no_profit?: boolean;
  /** Armed 量价背离缩量项口径：annualized=线性年化（默认）/debiased=实测去偏/cumulative=旧口径（回滚） */
  risk_volume_caliber?: string;
  /** 缩量阈值：折算后的当日量能低于「前 5 日全天均量 × 本比例」即视为缩量（小数，0.8 = 80%） */
  risk_volume_ratio?: number;
  /** A3 档4 缩量收紧阈值：当日量 < 前 5 日均量 × 本比例（小数，默认 0.80） */
  oversold_volume_ratio?: number;
  /** 16 笔金额的规模口径：fixed=绝对金额（默认，向后兼容）/
   *  equity=按「当前权益/初始本金」等比缩放（不含已提现），账户增长后同步放大仓位、回撤时同步缩小 */
  installment_scale_mode?: 'fixed' | 'equity';
  /** equity 口径下的放大倍数下限（小数，0.5 = 权益跌到初始本金一半以下也至少按半仓规模下注） */
  installment_scale_floor?: number;
  /** equity 口径下单只个股累计永久投入上限（元；0 = 不限），仅 equity 模式生效 */
  max_stock_position_amount?: number;
  /** 闲置资金逆回购（每日盘后结算）：空仓/未占用现金每日模拟国债逆回购收益 */
  idle_cash_repo_enabled?: boolean;
  /** 逆回购年化收益率下限（小数，0.010 = 1.00%）；校验 0 <= min <= max <= 0.1 */
  repo_yield_min?: number;
  /** 逆回购年化收益率上限（小数，0.015 = 1.50%）；上限最多 10% 防误填 */
  repo_yield_max?: number;
  /** 方案A 两段式止盈：浮盈达到价格轨止盈（price_take_profit，默认15%）后转 trailing；false=旧的到点即清仓 */
  trailing_take_profit_enabled?: boolean;
  /** trailing 激活后，从浮盈峰值回撤该比例即清仓（小数，0.06 = 6%）；仅在 trailing_take_profit_enabled 时生效 */
  trailing_drawdown_pct?: number;
  /** trailing 回撤阈值是否用 ATR 自适应（实验 M5）：true=每根bar用 clamp(回撤下限,2×ATR/价格,上限) 作生效阈值；false=固定 trailing_drawdown_pct */
  trailing_atr_adaptive?: boolean;
  /** ATR 自适应回撤阈值的 clamp 上限（小数，0.15 = 15%）；须大于 trailing_drawdown_pct */
  trailing_atr_cap?: number;
  /** 实时重筛：清仓后重新选股时叠加实时快照（默认 true）；false = 回退纯日线口径 */
  realtime_rescreen?: boolean;
  /** 止损/时间止损当日不重入（默认 true）：同一标的当日止损平仓后，不在同一交易日重选回来（次一交易日允许） */
  block_same_day_stop_reentry?: boolean;
  /** 盘中 L3 当日成交额口径：avg_only=只判 20 日均额；prorate_after_tail=14:30 后折算当日额（默认，仅影响模拟盘实时路径） */
  l3_intraday_mode?: 'avg_only' | 'prorate_after_tail';

  // ---- 以下字段前端不暴露 UI，但「带入回测 / 应用预设」必须原样带回 ----
  // 它们与后端 StrategyConfig 对齐；漏声明会让 mergeKnown 白名单丢弃报告快照里的值。
  /** 16 笔加仓金额序列（元）；installment_pattern 显式指定时由 __post_init__ 覆盖，None 时沿用此序列 */
  installment_amounts?: number[];
  /** 涨跌停幅度（小数，0.2 = 20%） */
  limit_pct?: number;
  /** 浮盈右侧回撤触发线（小数，0.05 = 5%） */
  right_drawdown?: number;
  /** 相邻两次加仓的最小交易日间隔（默认 1） */
  min_add_gap_days?: number;
  /** arm 的价格涨幅阈值（小数，0.1 = 10%） */
  price_armed?: number;
  /** disarm 的价格回落阈值（小数，0.095 = 9.5%） */
  price_disarm?: number;
  /** ATR 指标周期（默认 14） */
  atr_period?: number;
  /** 量价背离确认的 tick 数（默认 3） */
  divergence_ticks?: number;
  /** VWAP 回撤阈值（小数，0.04 = 4%） */
  vwap_drawdown?: number;
  /** 止损锚点：avg_cost=平均成本 / first_entry=首仓成本 */
  stop_loss_anchor?: 'avg_cost' | 'first_entry';
  /** 做T入场窗口起点（HH:MM；null=不限制） */
  t_entry_start?: string | null;
  /** 深亏阈值（小数，-0.08 = -8%）：浮亏深于此触发深亏处理分支 */
  deep_loss_threshold?: number;
  /** 做T止损（小数，-0.015 = -1.5%） */
  t_stop_loss_pct?: number;
  /** 最大仓位占权益比例（小数，1.0 = 满仓） */
  max_invested_pct?: number;
}

export type StrategyDefaults = Partial<StrategyConfig> & {
  config?: Partial<StrategyConfig>;
  fees?: FeeConfig;
  initial_cash?: number;
};

/** 回测模式：funnel=自动选股（漏斗轮动）；manual=手工选股（固定双创标的）；
 *  random=手工选股内的随机取票（每一轮平仓后从所选双创板块随机选一只）。 */
export type BacktestMode = 'single' | 'funnel' | 'manual' | 'random';

/** 手工回测的大盘门：auto=按板块指数 ret20 自动开门；off=关闭（任何交易日都可建仓）。 */
export type BacktestIndexGate = 'auto' | 'off';

/** 回测页表单草稿：服务端持久化，进入回测页时优先恢复（而不是重置为默认值）。 */
export interface BacktestConfigDraft {
  mode?: BacktestMode | null;
  name?: string;
  initial_cash?: number;
  start_date?: string | null;
  end_date?: string | null;
  dataset_id?: string | null;
  intraday_dataset_id?: string | null;
  index_dataset_id?: string | null;
  config?: Partial<StrategyConfig>;
  fees?: FeeConfig;
  screener?: Partial<ScreenerConfig>;
  accounts?: BacktestAccountConfig[];
  /** 手工选股模式：后端标准代码（如 sz.300001）。 */
  symbols?: string[];
  /** 随机选股：板块池（创业板 / 科创板，至少一个）。 */
  boards?: string[] | null;
  /** 随机选股：随机种子（固定后可复现；null/缺省 = 后端自动派生种子，同参数重跑可复现）。 */
  random_seed?: number | null;
  index_gate?: BacktestIndexGate | null;
  first_day_entry?: boolean | null;
  /** 当前选中的回测配置预设 id（仅回显，不影响草稿自动保存）。 */
  preset_id?: string | null;
}

export interface BacktestConfigDraftResponse {
  draft: BacktestConfigDraft | null;
  updated_at: string | null;
}

export interface BacktestRequest {
  name: string;
  dataset_id: string;
  intraday_dataset_id?: string;
  index_dataset_id?: string;
  initial_cash: number;
  start_date?: string;
  end_date?: string;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig;
}

/** 漏斗轮动回测请求：不选单标的，改为每次清仓后按选股漏斗重新选票。 */
export interface FunnelBacktestRequest {
  name: string;
  initial_cash: number;
  start_date?: string;
  end_date?: string;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig;
  screener?: Partial<ScreenerConfig>;
}

/** 多账户并行回测里的单个账户（1–5 个）。initial_cash 可各自修改，默认 400 万。 */
export interface BacktestAccountConfig {
  name: string;
  initial_cash: number;
  /** 选重筛后 eligible（按 Chg20D 升序）里的第几个，1 即默认取第一名。 */
  pick_index: number;
}

/** 后台回测作业请求：single 模式必须带 dataset_id，funnel 模式必须带非空 screener.boards。
 * manual 模式用 symbols 指定双创标的（accounts 提交空数组）。
 * random 模式用 boards 指定随机池板块（不带 symbols），每轮平仓后从池内随机选一只。
 * accounts 非空时逐账户并行跑（1–5 个），每账户一份独立报告。 */
export interface BacktestJobRequest {
  mode: BacktestMode;
  name: string;
  dataset_id?: string;
  intraday_dataset_id?: string;
  index_dataset_id?: string;
  initial_cash: number;
  start_date?: string;
  end_date?: string;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig;
  screener?: Partial<ScreenerConfig>;
  accounts?: BacktestAccountConfig[];
  /** 手工选股：后端标准代码列表（当前 UI 只放 1 只，契约允许 string[]）。 */
  symbols?: string[];
  /** 随机选股：板块池（创业板 / 科创板，至少一个；random 模式必填，不带 symbols）。 */
  boards?: string[];
  /** 随机选股：随机种子（可选；省略 = 后端自动派生种子，同参数重跑可复现）。 */
  random_seed?: number;
  /** 手工选股 / 随机选股：大盘门（默认 auto）。 */
  index_gate?: BacktestIndexGate;
  /** 手工选股 / 随机选股：起始日按开盘价建首仓（该笔不过大盘门）。 */
  first_day_entry?: boolean;
}

/* ==========================================================================
 * 手工选股（仅创业板 / 科创板）
 * ========================================================================== */

/** 个股资料里的「所选区间」统计（GET /symbols/{symbol}/profile?start_date&end_date）。 */
export interface SymbolProfileRange {
  start_date?: string | null;
  end_date?: string | null;
  bar_count?: number | null;
  [key: string]: unknown;
}

/** 个股资料里的行情（include_quote=true 时才返回，默认 null）。 */
export interface SymbolProfileQuote {
  price?: number | null;
  change_pct?: number | null;
  turnover_rate?: number | null;
  amount?: number | null;
  date?: string | null;
  [key: string]: unknown;
}

/** 数据提醒：后端下发 {code, message}（code 用于前端二次加工文案）。 */
export interface SymbolProfileWarning {
  code?: string;
  message: string;
  [key: string]: unknown;
}

/** 个股数据概况：手工选股输入代码后自动带出名称 / 板块 / 数据区间 / 可回测性。 */
export interface SymbolProfile {
  /** 后端标准代码，如 sz.300001（提交回测用的就是这个）。 */
  symbol: string;
  /** 6 位代码，如 300001。 */
  code: string;
  exchange: string;
  /** 板块：创业板 / 科创板。 */
  board: string;
  name: string;
  /** 名称来源（如 universe_db / baostock）。 */
  name_source?: string | null;
  first_date: string | null;
  last_date: string | null;
  bar_count: number;
  is_st?: boolean;
  has_daily: boolean;
  has_minute5: boolean;
  has_adj?: boolean;
  adjustment?: string | null;
  /** 最近一根带换手率的日线日期；缺失 = 换手率门槛不可用。 */
  turnover_last_date?: string | null;
  index_code?: string | null;
  has_index?: boolean;
  index_first_date?: string | null;
  index_last_date?: string | null;
  index_stale_days?: number | null;
  range?: SymbolProfileRange | null;
  backtestable: boolean;
  /** 不可回测原因（后端下发中文，直接展示）。 */
  reasons?: string[];
  /** 数据提醒：{code, message}（code: t_unavailable_no_turnover / index_stale / minute5_missing 等）。 */
  warnings?: Array<SymbolProfileWarning | string>;
  data_freshness?: Record<string, unknown> | null;
  quote?: SymbolProfileQuote | null;
}

/** 代码联想搜索结果项（GET /symbols/search）。 */
export interface SymbolSearchItem {
  symbol: string;
  code: string;
  name: string;
  board: string;
  exchange: string;
}

/** 回测配置预设：config（策略参数）+ fees（费率）+ screener（选股阈值）三件套。 */
export interface BacktestConfigPreset {
  id: string;
  name: string;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig | null;
  screener?: Partial<ScreenerConfig> | null;
  source_report_id?: string | null;
  schema_version?: number | string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

/** GET /backtest/config-presets 列表信封。 */
export interface BacktestConfigPresetList {
  items: BacktestConfigPreset[];
  total: number;
  max_presets: number;
}

/** 新建 / 整体更新预设的请求体（PUT /{id} 用同一形状）。 */
export interface BacktestConfigPresetPayload {
  name: string;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig;
  screener?: Partial<ScreenerConfig>;
  source_report_id?: string | null;
}

/** POST /backtest/config-presets/from-report：从已有报告快照生成预设。 */
export interface BacktestConfigPresetFromReportRequest {
  report_id: string;
  name?: string;
}

/** 批次里单个账户的关键指标（作业行 result 摘要，供批次结果页横评）。 */
export interface BacktestBatchAccount {
  id: string;
  index: number;
  name: string;
  initial_cash: number;
  pick_index: number;
  status?: string;
  total_return?: number | null;
  annualized_return?: number | null;
  max_drawdown?: number | null;
  final_equity?: number | null;
  net_profit?: number | null;
  win_rate?: number | null;
  total_rounds?: number | null;
}

/** 多账户作业完成后落在作业行的批次摘要（单账户作业为 null）。 */
export interface BacktestBatchSummary {
  batch: true;
  name?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  accounts: BacktestBatchAccount[];
}

/** 后台回测作业视图（GET /backtests/jobs/{id}）。progress 为 0–100 浮点，cursor_date 为最近完成的交易日。 */
export type BacktestJobStatus = 'RUNNING' | 'COMPLETED' | 'CANCELLED' | 'INTERRUPTED' | 'FAILED';

export interface BacktestJobView {
  id: string;
  name: string;
  status: BacktestJobStatus;
  progress: number;
  cursor_date: string | null;
  total_days: number | null;
  error: string | null;
  created_at: string;
  updated_at: string;
  /** 多账户作业的批次摘要；单账户作业为 null（前端据 job_id 取报告）。 */
  result?: BacktestBatchSummary | null;
  /** 账户数（>=2 即并行回测，1 = 单个回测），用于进度面板标注并行/单个。 */
  num_accounts?: number;
}

/** 选股日 L4 候选前三（仅新报告写入；旧报告为 undefined）。 */
export interface RotationCandidate {
  code: string;
  name: string;
  board: string;
  chg20d: number;
  score: number;
  deep_checked: boolean;
}

/** 板块大盘门快照（L0）：ret20 < 开门阈值才开门。 */
export interface RotationGateBoard {
  ret20?: number | null;
  open?: boolean;
  bypass?: boolean;
}

export interface RotationGate {
  open?: boolean;
  boards?: Record<string, RotationGateBoard>;
}

/** 单轮换票轨迹（漏斗轮动回测 data_info.rotation_trail 元素；读取端点会补派生字段）。 */
export interface RotationTrailItem {
  round: string | null;
  symbol: string | null;
  name: string;
  board: string;
  select_date: string;
  entry_date: string | null;
  exit_date: string | null;
  pnl: number | null;
  chg20d_at_select: number | null;
  gate_open: boolean;
  status: 'CLOSED' | 'OPEN' | 'WAITING' | 'BETA' | string;
  /** 该账户设置的名次：取 eligible 里第几个（1 为默认）。 */
  pick_index?: number;
  /** 本轮实际选中的名次（eligible 不足时回退 1，pick_index 保留请求值）。 */
  pick_rank?: number;
  /** 本轮逐股决策日志（为什么开门/关门/空仓/深度超跌旁路几只），挂在对应选股日。 */
  screen_warnings?: string[];
  /** 本轮漏斗计数 universe→L0→L1→L2→L3→eligible。 */
  funnel?: Record<string, number>;
  /* ---------- 读取端点派生 / 新报告增强（旧报告可能缺省） ---------- */
  /** ROUND = 轮次行；WAITING = 原始逐日空仓；WAITING_SPAN = 合并后的空仓区间；BETA = ETF beta 腿持仓日；BETA_SPAN = 合并后的 ETF 持仓区间。 */
  kind?: 'ROUND' | 'WAITING' | 'WAITING_SPAN' | 'BETA' | 'BETA_SPAN' | string;
  /** 本轮收益率 = 净盈亏 / 峰值投入（资金效率口径）。 */
  return_rate?: number | null;
  /** 持仓交易日数（含首尾）。 */
  holding_days?: number | null;
  /** 选股日 → 建仓日相差的交易日数。 */
  entry_delay_days?: number | null;
  close_reason?: string | null;
  max_invested?: number | null;
  t_net_profit?: number | null;
  /** 轮次盈亏分腿（读时派生，旧报告可能缺省）：个股腿 / ETF 腿 / 轮内提现 / 轮内逆回购。 */
  stock_pnl?: number | null;
  beta_pnl?: number | null;
  withdraw_in_round?: number | null;
  repo_in_round?: number | null;
  /** 首仓执行口径（读时派生，旧报告可能缺省）：intraday=尾盘首笔 / daily=日线收盘信号次开成交 / manual=手工首仓。 */
  entry_path?: 'intraday' | 'daily' | 'manual' | null;
  /** daily 路径的降级归因：true=发单当日无 5 分钟数据（整轮无盘中做T）。 */
  entry_no_intraday?: boolean | null;
  /** 选股日候选前三（按 Chg20D 升序），仅选中标的的轮次行有。 */
  candidates?: RotationCandidate[];
  /** 各板块 ret20 / 开门状态，解释「为什么空仓」。 */
  gate?: RotationGate | null;
  /* ---------- 空仓区间行（kind=WAITING_SPAN） ---------- */
  start_date?: string;
  end_date?: string;
  days?: number;
  reason?: 'gate_closed' | 'no_candidate' | string;
  /** 空仓时漏斗卡在哪一层：L1 / L2 / L3 / L4。 */
  bottleneck?: string | null;
  /* ---------- ETF beta 腿持仓行（kind=BETA / BETA_SPAN） ---------- */
  /** 持仓的 ETF 标的（如 sz.159915）；个股空仓期间 beta 腿持有不算空仓。 */
  beta_symbol?: string | null;
  /* ---------- ETF beta 持仓区间行（kind=BETA_SPAN）读时派生 ---------- */
  /** 区间内 beta 买入成本（含费），作收益率分母；旧报告无逐笔 fills 时为 null。 */
  beta_invested?: number | null;
  /** 区间内 beta 买入笔数。 */
  beta_buy_count?: number | null;
  /** 区间内 beta 卖出笔数。 */
  beta_sell_count?: number | null;
  /* ---------- 轮次行（kind=ROUND）止盈执行诊断 ---------- */
  /** 清仓信号触发类型（价格轨止盈/账户轨止盈/量价背离/VWAP回撤/超期强平/事件熔断）。 */
  close_signal_trigger?: string | null;
  /** 清仓信号价 = 判定清仓那根 K 线的 close。 */
  close_signal_price?: number | null;
  /** 清仓信号时间（决策 K 线时间戳）。 */
  close_signal_time?: string | null;
  /** 信号价对应的价格轨收益（信号时点浮盈）。 */
  close_signal_return?: number | null;
  /** 实际成交价 = 出场 bar 的成交均价。 */
  close_fill_price?: number | null;
  /** 实际成交时间。 */
  close_fill_time?: string | null;
  /** 执行落差 = 成交价 / 信号价 - 1（负 = 出场比信号价低）。 */
  close_execution_gap?: number | null;
  /** 轮次账户收益 = pnl / max_invested。 */
  close_round_return?: number | null;
  /** 总落差 = 轮次收益 - 信号收益（负 = 落袋比信号少）。 */
  close_return_gap?: number | null;
}

/** 轮次摘要（汇总里的最佳/最差轮）。 */
export interface RotationRoundDigest {
  round: string | null;
  symbol: string | null;
  name: string;
  pnl: number | null;
  return_rate: number | null;
  entry_date: string | null;
  exit_date: string | null;
  holding_days: number | null;
  close_reason: string | null;
}

/** 单个退出原因的盈亏分解（rotation-trail summary / 模拟盘 strategy_metrics 读时聚合）。 */
export interface ExitReasonBreakdown {
  total: number;
  wins: number;
  losses: number;
  flat: number;
  win_pnl: number;
  loss_pnl: number;
  net_pnl: number;
  avg_return: number | null;
}

/** 换票轨迹汇总（GET /backtests/{id}/rotation-trail 的 summary）。 */
export interface RotationTrailSummary {
  screens: number;
  rounds: number;
  closed_rounds: number;
  open_rounds: number;
  waiting_days: number;
  gate_closed_days: number;
  no_candidate_days: number;
  no_candidate_by_stage: Record<string, number>;
  waiting_ratio: number;
  trading_days: number;
  holding_days: number;
  holding_ratio: number;
  /** ETF beta 腿持仓天数（个股空仓期间 beta 持有，不算空仓）。 */
  beta_holding_days?: number;
  /** ETF beta 腿已实现盈亏。 */
  beta_pnl?: number | null;
  /** 被覆盖（个股或 ETF）总交易日。 */
  covered_days?: number;
  /** 被覆盖（个股或 ETF）交易日 / 回测交易日数。 */
  covered_ratio?: number;
  win_rate: number;
  avg_return: number | null;
  avg_pnl: number | null;
  total_pnl: number;
  avg_holding_days: number | null;
  avg_entry_delay_days: number | null;
  best: RotationRoundDigest | null;
  worst: RotationRoundDigest | null;
  longest_wait: {
    start_date: string | null;
    end_date: string | null;
    days: number;
    gate_open: boolean;
    reason: string | null;
    bottleneck: string | null;
  } | null;
  exit_reasons: Record<string, number>;
  /** 逐退出原因盈亏分解；旧后端不返回时为 undefined（回退纯计数展示）。 */
  exit_reason_detail?: Record<string, ExitReasonBreakdown>;
}

/** 换票轨迹分页响应：统一分页信封 + 汇总块。 */
export interface RotationTrailPage extends Paginated<RotationTrailItem> {
  summary: RotationTrailSummary;
}

/**
 * 后台分页统一信封（与 backend/app/pagination.py 的 paginate() 对齐）。
 * 任何「可能变长」的列表一律走这套结构，前端配套组件见 components/PaginationBar.tsx。
 */
export interface Paginated<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  has_prev: boolean;
  has_next: boolean;
}

/** 成交明细分面计数：purpose/side 键为原始枚举（大写），reason 键为原因文案；仅 trades 明细端点返回。 */
export interface RecordFacets {
  purpose?: Record<string, number>;
  side?: Record<string, number>;
  reason?: Record<string, number>;
}

/** 明细分页响应：统一信封 + 可选 facets（筛选下拉展示条数用）。 */
export interface RecordsPage<T> extends Paginated<T> {
  facets?: RecordFacets;
}

/** 闲置资金逆回购逐日计提明细一行（GET /backtests/{id}/repo-daily 的 items 元素）。 */
export interface RepoDaily {
  /** 计提日（YYYY-MM-DD）。 */
  date: string;
  /** 当日计提的闲置资金（元）。 */
  idle_cash: number;
  /** 年化收益率（小数，如 0.0123 = 1.23%）。 */
  rate: number;
  /** 当日收益（元）。 */
  income: number;
}

export interface EquityPoint {
  date: string;
  equity: number;
  cash: number;
  market_value: number;
  invested: number;
  drawdown: number;
  position_qty: number;
  /** ETF beta 腿合计数量 / 市值（主腿 + 补位）；旧报告无此字段。 */
  beta_qty?: number;
  beta_value?: number;
  /** 当日持有的 beta 标的（主腿或补位）；旧报告无此字段。 */
  beta_symbol?: string | null;
  /** beta 市值拆分：主腿 / 补位；旧报告无此字段，后端读取时会按 beta_symbol 近似回填指标。 */
  beta_primary_value?: number;
  beta_defensive_value?: number;
  /** 含出金权益 = equity + 截至当日的累计提现（TWR 口径同源）。旧报告无此字段。 */
  equity_incl_withdrawal?: number;
}

/** 回测报告「每月盈亏」：按自然月汇总的账户权益变动（后端 monthly_breakdown 口径）。 */
export interface MonthlyPnl {
  /** 自然月，格式 YYYY-MM。 */
  month: string;
  /** 基期权益（首月为初始资金，其余为上月末权益）。 */
  start_equity: number;
  /** 当月末权益。 */
  end_equity: number;
  /** 当月盈亏（含未实现盈亏与手续费）。 */
  pnl: number;
  /** 当月收益率 = pnl / start_equity。 */
  return_rate: number;
  /** 当月实际回测交易日数。 */
  trading_days: number;
  /** 月内最大回撤（正数，0 表示无回撤）。 */
  max_drawdown: number;
  /** 当月末累计收益率（相对初始资金）。 */
  cumulative_return: number;
  /** 当月闲置资金逆回购收益合计（元）；仅开启逆回购的新报告有值，旧报告为 undefined。 */
  repo_income?: number;
}

/** 回撤深度分桶：某深度区间的水下交易日数，及其占水下日 / 占全部交易日的比例。 */
export interface DepthBucket {
  /** 落在该深度区间的水下交易日数。 */
  days: number;
  /** 占全部水下交易日的比例（0–1，四档合计 ≈ 1）。 */
  pct_of_underwater: number;
  /** 占全部交易日的比例（0–1，四档合计 ≈ 水下占比 underwater_ratio）。 */
  pct_of_trading: number;
}

export interface ReportMetrics {
  initial_cash: number;
  final_equity: number;
  net_profit: number;
  total_return: number;
  annualized_return: number;
  max_drawdown: number;
  sharpe_ratio: number;
  volatility: number;
  calmar_ratio: number;
  win_rate: number;
  /**
   * 选股胜率：用轮次「个股腿」盈亏（stock_pnl，已剔除 ETF beta 腿）判胜负。
   * 顶层 win_rate 用 pnl（含 ETF），ETF 跨轮盯市盈亏会污染胜负判定——本字段剥掉该干扰。
   * 旧报告轮次缺 stock_pnl 时为 null，前端降级隐藏。
   */
  stock_win_rate?: number | null;
  /**
   * ETF 交易回合胜率：ETF beta 腿自己的每一笔平仓（sell）按已实现盈亏判胜负的占比。
   * 仅启用 ETF 的新报告有值；与选股胜率分母/口径不同（按 ETF 回合 vs 按个股轮次）。
   */
  beta_win_rate?: number | null;
  beta_sell_rounds?: number | null;
  beta_sell_wins?: number | null;
  profit_factor: number;
  total_rounds: number;
  closed_rounds: number;
  total_trades: number;
  total_fees: number;
  t_net_profit: number;
  t_trade_count: number;
  /** 逆T（先卖后买）净贡献；旧报告/未开逆T时可能缺省，前端降级隐藏。 */
  reverse_t_net_profit?: number;
  /** 逆T成交笔数；旧报告/未开逆T时可能缺省，前端降级隐藏。 */
  reverse_t_trade_count?: number;
  max_invested: number;
  exposure: number;
  /** 敞口拆分（占权益均值）：总 / 个股 / ETF beta 合计 / 完全空仓占比。旧报告可能缺省。 */
  exposure_total?: number;
  exposure_stock?: number;
  exposure_beta?: number;
  /** ETF beta 主腿 / 补位各自占权益均值；无分腿数据时为 null。 */
  exposure_beta_primary?: number | null;
  exposure_beta_defensive?: number | null;
  idle_ratio?: number;
  /** ETF beta 腿持有天数占比（beta_qty>0 或 beta_value>0 的交易日占比）。 */
  beta_holding_ratio?: number | null;
  /** ETF beta 主腿（etf_symbol）持有天数占比。 */
  beta_primary_holding_ratio?: number | null;
  max_float_loss: number;
  buy_hold_return: number;
  /** 年化收益率「买入持有」三基准对比（沪深300 / 中证500 / 半仓双创）；旧报告缺省时前端回退 buy_hold_return。 */
  buy_hold_benchmarks?: { label: string; symbol: string; return: number }[];
  /** 盈利提现：累计已提现金额（真实离开账户的资金）与提现笔数。 */
  total_withdrawn?: number;
  withdrawn_count?: number;
  /** 盈利出金金额：提现里以盈利为基准（period_profit > 0）的提取额；已计入净利/总收益口径 */
  profit_withdrawn?: number;
  /** 每月盈亏。旧报告由后端读取时按权益曲线补算；极端情况下缺失则前端隐藏该面板。 */
  monthly?: MonthlyPnl[];
  /** 资金加权年化（XIRR）：把盈利出金当成回流现金流；无符号变化现金流时为 null，前端隐藏。 */
  xirr_annualized?: number | null;
  /** 闲置资金逆回购总收益（元，Σ equity_curve.repo_income）；仅开启逆回购的新报告有值，旧报告为 undefined。 */
  repo_income_total?: number;
  /** 稳健性版本：同时剔除「最大 3 笔盈利」+「最大 3 笔亏损」轮次后重算，
   *  判断收益是否靠少数极端项（暴赚或巨亏）撑起/拖累。 */
  robustness?: {
    excluded_top3_win_pnl: number;
    excluded_top3_loss_pnl: number;
    net_profit: number;
    total_return: number;
    annualized_return: number;
  } | null;
  /** 净值曲线水下时长：最长连续低于此前峰值的区间 + 水下交易日占比 + 当前是否仍处水下。 */
  underwater?: {
    longest_underwater_days: number;
    longest_underwater_calendar_days: number;
    longest_underwater_start: string | null;
    longest_underwater_end: string | null;
    underwater_days: number;
    underwater_ratio: number;
    currently_underwater: boolean;
    current_drawdown_days: number;
    /**
     * 回撤深度分布：把水下日按回撤深度（≤2% / 2–5% / 5–10% / >10%）拆开的天数与占比。
     * 「水下占比高」可能只是长期在峰值附近浅晃，也可能是深度回撤——这组分布把两者区分开。
     * 旧报告缺失时前端降级隐藏。
     */
    drawdown_depth_distribution?: {
      lte_2pct: DepthBucket;
      '2_to_5pct': DepthBucket;
      '5_to_10pct': DepthBucket;
      gt_10pct: DepthBucket;
    } | null;
  } | null;
  /**
   * 现金流调整（TWR，时间加权收益率）口径的收益/风险指标。
   * 顶层旧口径把「盈利提现」当成亏损，会压低夏普/Calmar、夸大回撤；
   * 本块按 TWR 修正后重算，旧报告缺失时前端回退顶层字段。
   */
  cashflow_adjusted?: {
    annualized_return: number;
    total_return: number;
    volatility: number;
    sharpe_ratio: number;
    max_drawdown: number;
    calmar_ratio: number;
    underwater?: ReportMetrics['underwater'];
  };
}

export interface Trade {
  id?: string | number;
  order_id?: string | number;
  side: OrderSide | string;
  quantity: number;
  price: number;
  amount?: number;
  total_fee?: number;
  notional?: number;
  fee?: number;
  commission?: number;
  stamp_tax?: number;
  handling_fee?: number;
  regulatory_fee?: number;
  transfer_fee?: number;
  slippage?: number;
  cash_flow?: number;
  timestamp: string;
  symbol: string;
  purpose?: string;
  realized_pnl?: number;
  /** 所属轮次编号（形如 R001）；旧报告成交行无此字段。 */
  round_id?: string;
  /** 操作原因：成交对应委托的 reason（建仓 / 整体止盈 / 止损X% / T止盈 / 最大持仓N日强平 …）。旧报告成交行无此字段。 */
  reason?: string;
}

export interface Order {
  id: string | number;
  symbol: string;
  side: OrderSide | string;
  order_type?: OrderType | string;
  type?: OrderType | string;
  quantity: number;
  limit_price?: number | null;
  price?: number | null;
  status: string;
  created_at?: string;
  timestamp?: string;
  filled_quantity?: number;
  filled_qty?: number;
  purpose?: string;
}

export interface Round {
  id?: string | number;
  round?: number;
  index?: number;
  status?: string;
  start_date?: string;
  end_date?: string;
  invested?: number;
  max_invested?: number;
  pnl?: number;
  net_profit?: number;
  /** 轮次盈亏分腿：个股腿真实盈亏 = pnl + 轮内提现 - ETF 腿 - 轮内逆回购（新报告 / 读时派生）。 */
  stock_pnl?: number;
  /** 轮内 ETF beta 腿盈亏（含未实现）。 */
  beta_pnl?: number;
  /** 轮次区间 (start_date, end_date] 内的提现合计。 */
  withdraw_in_round?: number;
  /** 轮内闲置资金逆回购利息（已从个股腿残差中剔除）。 */
  repo_in_round?: number;
  return_rate?: number;
  total_return?: number;
  trade_count?: number;
  /** 本轮实际选中的名次（eligible 里第几个）；请求名次 pick_index 一并记录。 */
  pick_rank?: number;
  pick_index?: number;
  [key: string]: unknown;
}

export interface BacktestEvent {
  timestamp?: string;
  date?: string;
  type?: string;
  message?: string;
  [key: string]: unknown;
}

/** 报告快照里的配置：策略字段 + 回测边界与数据集选择（供「带入回测」恢复表单）。 */
export interface ReportConfig extends StrategyConfig {
  initial_cash?: number;
  start_date?: string | null;
  end_date?: string | null;
  dataset_id?: string | null;
  intraday_dataset_id?: string | null;
  index_dataset_id?: string | null;
  screener?: ScreenerConfig;
}

export interface Report {
  id: string;
  name: string;
  status: string;
  created_at: string;
  config: ReportConfig;
  metrics: ReportMetrics;
  equity_curve: EquityPoint[];
  /**
   * 成交 / 委托 / 轮次 / 事件 明细已改为后台分页下发：主报告只带 `*_total` 条数，
   * 全量数组走 GET /backtests/{id}/records/{kind}。字段保留为可选以兼容旧缓存报告。
   * events 前端当前不渲染，但同样可能上万条，主报告一并瘦身只留 events_total。
   */
  trades?: Trade[];
  orders?: Order[];
  rounds?: Round[];
  trades_total?: number;
  orders_total?: number;
  rounds_total?: number;
  events?: BacktestEvent[];
  events_total?: number;
  /** 盈利提现明细（后台分页下发，主报告只带 withdrawals_total）。 */
  withdrawals?: Withdrawal[];
  withdrawals_total?: number;
  warnings: string[];
  data_info: Record<string, unknown>;
}

/** 手工选股报告 data_info 的新增块（旧报告没有，读时按可选处理）。
 *  字段形状与 T1 引擎契约对齐：first_entry{forced,symbol,date,price_mode,gate_bypassed}、
 *  index_gate{policy,enabled,index_codes,index_last_dates,source}、
 *  data_coverage{has_turnover,turnover_last_date,index_last_dates}。 */
export interface ManualFirstEntry {
  /** 是否由「起始日建首仓」强制建立（非策略信号）。 */
  forced?: boolean | null;
  /** 起始日强制首仓是否真的成交（涨跌停/跨基准拒单/资金不足时为 false）。 */
  filled?: boolean | null;
  symbol?: string | null;
  date?: string | null;
  /** 成交价口径，如 open（起始日开盘价）。 */
  price_mode?: string | null;
  /** 实际成交日与成交价（filled=true 时由成交记录反推）。 */
  fill_date?: string | null;
  fill_price?: number | null;
  /** 该笔首仓是否跳过了大盘门。 */
  gate_bypassed?: boolean | null;
  [key: string]: unknown;
}

export interface ManualIndexGate {
  policy?: string | null;
  enabled?: boolean | null;
  /** 板块 → 板块指数代码（如 创业板 → sz.399006）。 */
  index_codes?: Record<string, string | null> | null;
  /** 板块 → 指数最后交易日。 */
  index_last_dates?: Record<string, string | null> | null;
  source?: string | null;
  [key: string]: unknown;
}

export interface ManualDataCoverage {
  has_turnover?: boolean | null;
  turnover_last_date?: string | null;
  index_last_dates?: Record<string, string | null> | null;
  [key: string]: unknown;
}

/** 报告 data_info.selection：候选来源策略。
 *  固定标的：policy=manual_symbols；随机选股：policy=random + random_pool_size + seed；
 *  漏斗轮动：policy=funnel_rotation。字段按可选处理以兼容各版本报告。 */
export interface ManualSelectionInfo {
  policy?: string | null;
  /** 随机选股池大小（可参与随机的双创标的数量）。 */
  random_pool_size?: number | null;
  /** 随机种子（随机模式运行时写入，便于复现同一组抽样）。 */
  seed?: number | null;
  /** 固定标的模式的选股名次（随机模式不适用）。 */
  pick_index?: number | null;
  screener?: string | null;
  pick_rank_rule?: string | null;
  [key: string]: unknown;
}

export interface ManualReportDataInfo {
  mode?: string;
  /** 本次回测的标的（后端标准代码；随机模式通常为空数组，逐轮标的见轨迹）。 */
  symbols?: string[];
  /** 选股快照 / 随机池信息（policy / random_pool_size / seed）。 */
  selection?: ManualSelectionInfo | null;
  /** 首仓信息：起始日按开盘价建首仓（该笔不过大盘门）。 */
  first_entry?: ManualFirstEntry | null;
  /** 大盘门策略：auto=自动 / off=关闭；enabled 为实际是否生效。 */
  index_gate?: ManualIndexGate | string | null;
  /** 实际数据覆盖（换手率 / 指数最后日期等）。 */
  data_coverage?: ManualDataCoverage | null;
  /** 清仓后的再入场策略说明（手工模式通常为「不换票」）。 */
  reentry_policy?: string | null;
  /** 板块列表（手工模式为标的所属双创板块）。 */
  boards?: string[];
}

/** 滚动 N 年收益率的单个窗口（TWR 口径，由后端 rolling_3y_returns 派生）。 */
export interface Rolling3yPoint {
  /** 窗口结束交易日（YYYY-MM-DD）。 */
  date: string;
  /** 窗口起点交易日：结束日前推 N 个自然年的最近交易日。 */
  start_date: string;
  /** 窗口收益率（小数，0.45 = +45%），TWR 口径已加回提现。 */
  return_rate: number;
}

/** GET /backtests/{id}/rolling-3y 的响应：完整滚动序列 + 元信息。 */
export interface Rolling3yResponse {
  /** 滚动窗口年数（默认 3，API 支持 1~20）。 */
  years: number;
  /** 收益口径，固定 'TWR'。 */
  caliber: string;
  items: Rolling3yPoint[];
  /** 序列末点的收益率（即列表「当前滚动3年」列），无有效窗口时为 null。 */
  current_return: number | null;
}

export interface BacktestSummary {
  id: string;
  name: string;
  status: string;
  created_at: string;
  dataset_id?: string;
  /** 列表摘要：年化收益率（TWR 口径）；旧报告 / 缺指标为 null，展示「—」。 */
  annualized_return?: number | null;
  /** 列表摘要：总收益率（顶层口径，与报告详情一致）；旧报告为 null。 */
  total_return?: number | null;
  /** 列表摘要：当前滚动 3 年收益率（TWR 口径）；窗口不足 3 年 / 旧报告为 null。 */
  rolling_3y_return?: number | null;
  /** 列表摘要：报告实际日线源（quan/ths/universe_db）；旧报告 provider 误标已按快照修正，无法判定为 null（显示 —）。 */
  daily_source?: string | null;
  /** 列表摘要：埋点累计耗时（毫秒）；旧报告未埋点为 null。 */
  perf_total_ms?: number | null;
  metrics?: Partial<ReportMetrics>;
  [key: string]: unknown;
}

export interface Position {
  symbol: string;
  total_qty: number;
  sellable_qty: number;
  permanent_qty: number;
  permanent_cost: number;
  /** ETF beta 腿持仓（份）；旧后端不返回时为 undefined。 */
  beta_qty?: number;
  /** ETF beta 腿成本（含买入费用）。 */
  beta_cost?: number;
  total_cost: number;
  average_cost: number;
  /** 当前持仓成本中包含的买入手续费（卖出费用计入已实现盈亏）。 */
  buy_fee: number;
  t_active_qty: number;
  /** 逆T缺口腿股数（高抛后待回补的缺口）；旧后端不返回时为 undefined。 */
  reverse_t_qty?: number;
  last_price: number;
  market_value: number;
  float_pnl: number;
}

export interface PositionQuote {
  symbol: string;
  last_price: number;
}

/** 一笔盈利提现记录：从账户现金中取出已实现盈利（真实资金离场）。 */
export interface Withdrawal {
  id: string;
  /** 扣款所在交易日（YYYY-MM-DD）。 */
  date: string;
  /** 实际提取金额（已按可提现金封顶，永不为负）。 */
  amount: number;
  /** monthly / per_trade。 */
  mode: 'monthly' | 'per_trade' | string;
  /** ratio / fixed。 */
  method: 'ratio' | 'fixed' | string;
  /** 当期已实现盈亏基准（提取比例的基数）。 */
  period_profit: number;
  /** per_trade=来源成交 id；monthly=基准月份（如 2026-01）。 */
  trigger: string;
  /** 提现后账户现金余额。 */
  cash_after: number;
}

export interface AccountState {
  id: string;
  name: string;
  /** 账户创建时间（读时派生指标的时间起点）。 */
  created_at?: string;
  /** created_at 是否为「旧账户回填的推定值」（旧 payload 没有创建时间）。 */
  created_at_estimated?: boolean;
  /** 当前轮入口日（来自 strategy_state 的只读投影）；空仓/未开始一轮时为 null。 */
  round_entry_date?: string | null;
  initial_cash: number;
  cash: number;
  available_cash: number;
  equity: number;
  market_value: number;
  realized_pnl: number;
  total_fees: number;
  /** 盈利提现：累计已提现金额（真实离开账户的资金）。 */
  total_withdrawn: number;
  /** 盈利提现明细（日期/金额/方式/触发来源）。后台分页后主状态只带 *_total，明细分页端点拉取。 */
  withdrawals?: Withdrawal[];
  /** 提现记录总笔数（主状态瘦身后替代 withdrawals.length）。 */
  withdrawals_total?: number;
  positions: Position[];
  /** 后端行情缓存（含未持仓标的的最新价）；旧后端未返回该字段时前端回退到 positions。 */
  quotes?: PositionQuote[];
  /** 委托明细（后台分页，GET /paper/accounts/{id}/orders）；主状态不再内联。 */
  orders?: Order[];
  trades?: Trade[];
  /** 委托记录总数（主状态瘦身后替代 orders.length；旧后端缺省按 0 处理）。 */
  orders_total?: number;
  /** 成交记录总数（主状态瘦身后替代 trades.length；旧后端缺省按 0 处理）。 */
  trades_total?: number;
  t_net_profit: number;
  sequence_index: number;
  armed_state: 'Idle' | 'Armed' | 'Exit' | string;
  status: string;
  auto_strategy?: boolean;
  config: StrategyConfig;
  dataset_id?: string;
  cursor: number;
  /** 池内轮动状态；旧后端未返回该字段时为 undefined（契约 §5.2 / §6.3）。 */
  rotation?: RotationState | null;
}

export interface CreateAccountRequest {
  name: string;
  initial_cash: number;
  dataset_id?: string;
  auto_strategy?: boolean;
  config?: Partial<StrategyConfig>;
  fees?: FeeConfig;
}

/**
 * 模拟盘读时派生指标（`GET /api/paper/accounts/{id}/metrics`）。
 *
 * 只含**不依赖逐日净值序列**的字段；回撤 / 夏普 / 波动 / Calmar / 水下 / 敞口 /
 * 空仓占比 / 每月盈亏等要等逐日净值落库后再补。
 */
export interface PaperMetrics {
  initial_cash: number;
  final_equity: number;
  total_fees: number;
  t_net_profit: number;
  total_withdrawn: number;
  withdrawn_count: number;
  /** 盈利出金：提现明细里 period_profit > 0 的金额之和（已加回净利/总收益）。 */
  profit_withdrawn: number;
  /** 净利 = equity + profit_withdrawn − initial_cash（与回测同口径）。 */
  net_profit: number;
  total_return: number;
  total_trades: number;
  t_trade_count: number;
  /** 逆T（先卖后买）已实现盈亏与成交笔数；旧后端不返回时为 undefined。 */
  reverse_t_net_profit?: number;
  reverse_t_trade_count?: number;
  /** ETF beta 腿已实现盈亏（BETA 卖出 realized_pnl 求和）。 */
  beta_pnl: number;
  beta_trade_count: number;
  /** 永久仓成本峰值（按成交流水重放成本账本）。 */
  max_invested: number;
  /**
   * 闲置资金逆回购累计收益（元，Σ paper_equity.repo_income，已计入账户现金/权益）。
   * 旧后端不返回该字段时为 undefined。
   */
  repo_income_total?: number;
}

export interface PaperMetricsResponse {
  metrics: PaperMetrics;
  /** 数据来源口径标记：当前为 cashflow（只吃成交/委托/提现流水）。 */
  derived_from: string;
  note?: string;
}

/** 一笔 ETF beta 腿成交（与回测 data_info.beta.fills 同键）。 */
export interface PaperBetaFill {
  date: string;
  side: OrderSide | string;
  quantity: number;
  price: number;
  fee: number;
  realized_pnl: number;
}

/** ETF beta 腿摘要（`GET /api/paper/accounts/{id}/beta`）：与回测 data_info.beta 同键同口径。 */
export interface PaperBetaSummary {
  enabled: boolean;
  symbol: string;
  trade_count: number;
  buy_count: number;
  sell_count: number;
  entry_date: string | null;
  last_exit_date: string | null;
  exit_reason: string | null;
  pnl: number;
  position_qty: number;
  fills: PaperBetaFill[];
}

export interface PaperBetaResponse {
  beta: PaperBetaSummary;
  derived_from: string;
}

/**
 * 模拟盘轮次明细（`GET /api/paper/accounts/{id}/rounds`）：与回测 `rounds` 同构。
 *
 * 轮次按「净个股持仓（PERMANENT+T，不含 BETA）0→正→0」读时重建；pnl 用逐日
 * 净值差（无净值快照时为 null，不近似硬算）；四腿口径与回测 `decompose_round_pnl`
 * 同一份实现（pnl = stock_pnl + beta_pnl - withdraw_in_round + repo_in_round）。
 */
export interface PaperRoundCloseDiagnostic {
  trigger?: string | null;
  trigger_label?: string | null;
  signal_price?: number | null;
  signal_time?: string | null;
  price_return?: number | null;
  fill_price?: number | null;
  fill_time?: string | null;
  execution_gap?: number | null;
  round_return?: number | null;
  return_gap?: number | null;
}

export interface PaperRound {
  id: string;
  symbol: string;
  name: string;
  start_date: string;
  end_date: string | null;
  entry_date: string;
  exit_date: string | null;
  status: 'CLOSED' | 'OPEN' | string;
  /** PERMANENT 买入笔数（含首笔建仓；真实加仓次数 = 本值 − 1）。 */
  installment_count: number;
  invested: number;
  max_invested: number;
  t_net_profit: number;
  pnl: number | null;
  /** pnl 是否近似（净值序列未覆盖轮次起点 / 盘中清仓当日无快照时为 true）。 */
  approx: boolean;
  stock_pnl: number | null;
  beta_pnl: number | null;
  withdraw_in_round: number;
  /** 轮内闲置资金逆回购利息（模拟盘无 repo_income 列，恒为 0）。 */
  repo_in_round: number;
  round_return: number | null;
  holding_days: number | null;
  /** 原始退出原因（策略 / 委托 reason）。 */
  close_reason: string | null;
  /** 退出原因中文标签（与回测报告文案对齐）。 */
  close_reason_label: string | null;
  close_signal_trigger?: string | null;
  close_signal_trigger_label?: string | null;
  close_signal_price?: number | null;
  close_signal_time?: string | null;
  close_signal_return?: number | null;
  close_fill_price?: number | null;
  close_fill_time?: string | null;
  close_execution_gap?: number | null;
  close_round_return?: number | null;
  close_return_gap?: number | null;
  close_diagnostic?: PaperRoundCloseDiagnostic | null;
}

/** 模拟盘策略指标汇总（`GET /api/paper/accounts/{id}/rounds/summary`）。 */
export interface PaperStrategyMetrics {
  total_rounds: number;
  closed_rounds: number;
  win_rate: number;
  profit_factor: number | null;
  avg_round_return: number | null;
  avg_holding_days: number | null;
  t_net_profit: number;
  t_trade_count: number;
  /** 逆T（先卖后买）净贡献与成交笔数；旧后端不返回时为 undefined。 */
  reverse_t_net_profit?: number;
  reverse_t_trade_count?: number;
  beta_pnl: number;
  beta_trade_count: number;
  max_invested: number;
  avg_max_invested: number | null;
  installment_avg: number | null;
  installment_max: number;
  installment_histogram: Record<string, number>;
  close_reason_distribution: Record<string, number>;
  /** 逐退出原因盈亏分解（与回测 exit_reason_detail 同结构）；旧后端不返回时为 undefined。 */
  close_reason_detail?: Record<string, ExitReasonBreakdown>;
}

export interface PaperStrategyMetricsResponse {
  strategy_metrics: PaperStrategyMetrics;
  derived_from: string;
}

/** 单个策略开关（来自账户 config 快照，不回读全局配置）。 */
export interface PaperSwitchItem {
  key: string;
  label: string;
  enabled: boolean;
  /** 已格式化的展示值（百分比 / 笔数 / 时间 / 金额 / 文本）。 */
  value: string;
  group: string;
  hint: string;
}

export interface PaperSwitchesResponse {
  switches: Record<string, PaperSwitchItem[]>;
  /** 配置快照时间（账户创建时间）；后端旧版本可能为 null。 */
  config_snapshot_at: string | null;
}

export interface CreateOrderRequest {
  symbol: string;
  side: OrderSide;
  order_type: OrderType;
  quantity: number;
  limit_price?: number;
  purpose?: OrderPurpose;
}

export interface DemoDatasets {
  daily: Dataset | string;
  intraday: Dataset | string;
  index: Dataset | string;
}

export interface MarketSourceStatus {
  baostock?: { role?: string; status?: string };
  tencent?: { role?: string; status?: string };
  realtime_interval_seconds?: number;
  note?: string;
  [key: string]: unknown;
}

export interface MarketQuote {
  symbol: string;
  code?: string;
  standard?: string;
  exchange?: string;
  board?: string;
  name?: string;
  price: number;
  prev_close?: number;
  change?: number;
  change_pct?: number;
  volume?: number;
  amount?: number;
  turnover_rate?: number | null;
  bid?: number | null;
  ask?: number | null;
  timestamp?: string;
  source?: string;
  [key: string]: unknown;
}

export interface MarketFetchRequest {
  symbol: string;
  start_date?: string;
  end_date?: string;
  include_intraday?: boolean;
}

export interface MarketFetchResponse {
  symbol: string;
  code?: string;
  exchange?: string;
  board?: string;
  name?: string;
  index_symbol?: string;
  daily: Dataset;
  index: Dataset;
  intraday?: Dataset | null;
  quote?: MarketQuote;
  source_info?: Record<string, unknown>;
}

export interface HealthResponse {
  status?: string;
  [key: string]: unknown;
}

/* ==========================================================================
 * 分板块 A 股交易规则（trading_rules.py 单一来源）
 * ========================================================================== */

/** 单个板块的交易规则快照；数量单位为股，金额单位为元。 */
export interface BoardRules {
  board: string;
  min_qty: number;
  step: number;
  limit_order_cap: number;
  market_order_cap: number;
  odd_lot_threshold: number;
  odd_lot_label: string;
  limit_pct: number;
  cage_pct: number;
  cage_abs_floor: number;
  cage_label: string;
  rule_basis: string;
}

/** GET /trading-rules/{symbol}：按标的返回板块规则 + 价格笼子 + 未建模清单。 */
export interface TradingRulesResponse {
  symbol: string;
  board: string;
  is_modeled_board: boolean;
  rules: BoardRules;
  price_cage: { lower: number; upper: number; reference_price: number } | null;
  not_modeled: string[];
}

/** GET /trading-rules：六板块规则全表。 */
export interface TradingRulesAllResponse {
  boards: BoardRules[];
  not_modeled: string[];
}

/* ==========================================================================
 * 选股漏斗（五层 L0–L4）类型，对应契约 §6.1
 * ========================================================================== */

/** 选股参数，与后端 ScreenerConfig 一一对应（比率字段为小数，例如 -0.15 = -15%）。 */
export interface ScreenerConfig {
  boards: string[];
  chg20_max: number;
  week52_drawdown: number;
  /** L1 企稳：要求收盘 > 20日均线（站上均线 = 企稳；默认关闭） */
  l1_above_ma20: boolean;
  /** L1 企稳：要求收盘 > 近 N 日最低（止跌；0 = 关闭） */
  l1_stabilize_days: number;
  /** L1 企稳：要求 20日涨跌幅 > 该值（防自由落体；null = 关闭） */
  l1_min_rebound: number | null;
  day_change_max: number;
  min_amount: number;
  min_avg_amount_20d: number;
  min_listing_sessions: number;
  exclude_st: boolean;
  exclude_delisting: boolean;
  exclude_unprofitable_u: boolean;
  enable_fundamental_veto: boolean;
  max_deep_checks: number;
  blacklist: string[];
}

/** 全市场日线缓存覆盖情况（UniverseStore.coverage）。 */
export interface ScreenerCoverage {
  codes: number;
  rows: number;
  start: string | null;
  end: string | null;
  boards: Record<string, number>;
  fundamentals: number;
  updated_at: string | null;
  /** 有代码但无日线的票。 */
  missing_codes: number;
  /** 最新日线落后于全局最新交易日的票。 */
  stale_codes: number;
}

/** 后台回补任务快照（RefreshJob.to_dict）。 */
export interface RefreshJob {
  running: boolean;
  started_at: string | null;
  finished_at: string | null;
  done: number;
  total: number;
  current: string;
  message: string;
  fetched_rows: number;
  errors: string[];
  skipped: number;
}

/** GET /screener/refresh 与 coverage 内嵌的刷新状态（UniverseRefresher.status）。 */
export interface RefreshStatus {
  running: boolean;
  job: RefreshJob;
  coverage: ScreenerCoverage;
}

/** GET /screener/coverage 返回体。 */
export interface ScreenerCoverageResponse {
  coverage: ScreenerCoverage;
  refresh: RefreshStatus;
}

/** 单个板块的 L0 大盘门状态。 */
export interface ScreenerGateBoard {
  index: string;
  ret20: number;
  open: boolean;
  date: string;
}

/** L0 大盘同步门：ret20 < 0 视为开门。 */
export interface ScreenerGate {
  boards: Record<string, ScreenerGateBoard>;
  open: boolean;
}

/** 六段漏斗计数（eligible 之后另有 deep_checked）。 */
export interface ScreenerFunnel {
  universe: number;
  after_l0: number;
  after_l1: number;
  after_l2: number;
  after_l3: number;
  eligible: number;
  deep_checked: number;
}

/** 候选票逐条检查记录：status 为 pass / veto / unknown。 */
export interface ScreenerCheck {
  layer: string;
  rule: string;
  status: 'pass' | 'veto' | 'unknown' | string;
  detail: string;
}

/** 候选池中的股票。 */
export interface ScreenerCandidate {
  code: string;
  name: string;
  board: string;
  close: number;
  prev_close: number;
  as_of: string;
  chg20d: number;
  week52_high: number;
  drawdown_52w: number;
  day_change: number;
  amount: number;
  avg_amount_20d: number;
  turnover: number | null;
  sessions: number;
  score: number;
  checks: ScreenerCheck[];
  vetoed_by: string | null;
  deep_checked: boolean;
}

export interface ScreenerDataInfo {
  universe_db?: string;
  coverage?: ScreenerCoverage;
  realtime?: boolean;
  realtime_quotes?: number;
  /** 选股口径：daily_close+realtime = 日线收盘 + 实时快照；缺省 = 纯日线口径（旧后端不返回） */
  as_of_basis?: string | null;
  /** 实时快照时间（HH:MM） */
  snapshot_time?: string | null;
  /** 交易日进度（0~1，09:30–11:30 + 13:00–15:00 共 240 分钟） */
  session_progress?: number;
  /** 盘中 L3 当日成交额口径：avg_only / prorate_after_tail */
  l3_mode?: string | null;
  fundamental?: string;
  elapsed_seconds?: number;
  [key: string]: unknown;
}

/** 一次完整选股结果（GET /screener/runs/{id}）。 */
export interface ScreeningRun {
  id: string;
  created_at: string;
  as_of: string;
  config: ScreenerConfig;
  gate: ScreenerGate;
  funnel: ScreenerFunnel;
  pool: ScreenerCandidate[];
  eligible: ScreenerCandidate[];
  first: ScreenerCandidate | null;
  warnings: string[];
  data_info: ScreenerDataInfo;
  elapsed_seconds: number;
}

/** 历史运行摘要（GET /screener/runs）。 */
export interface ScreenerRunSummary {
  id: string;
  created_at: string;
  as_of: string;
  gate_open: boolean;
  eligible_count: number;
  first: { code: string; name: string; chg20d: number } | null;
}

/** GET /screener/defaults。 */
export interface ScreenerDefaults {
  config: ScreenerConfig;
  boards: string[];
  coverage: ScreenerCoverage;
  sources?: Record<string, unknown>;
  notes?: string[];
}

export interface ScreenerRefreshRequest {
  boards?: string[];
  codes?: string[];
  lookback_days?: number;
  force?: boolean;
}

export interface ScreenerRefreshResponse {
  status: string;
  job: RefreshJob;
}

export interface ScreenerRunRequest {
  as_of?: string | null;
  include_realtime?: boolean;
  config?: Partial<ScreenerConfig>;
}

export interface ScreenerPrepareRequest {
  target: 'paper' | 'backtest';
  candidate_code?: string;
  account_id?: string;
  auto_strategy?: boolean;
  rotation?: boolean;
}

/** prepare 保存并返回的三个数据集（分钟/指数可能缺失）。 */
export interface ScreenerPrepareDatasets {
  daily: Dataset;
  intraday?: Dataset | null;
  index?: Dataset | null;
}

/** prepare 返回的候选摘要（后端只回传 code / name / board / chg20d）。 */
export interface ScreenerPreparedCandidate {
  code: string;
  name: string;
  board: string;
  chg20d: number | null;
}

/** POST /screener/runs/{id}/prepare 返回体。 */
export interface PrepareResponse {
  target: 'paper' | 'backtest' | string;
  candidate: ScreenerPreparedCandidate;
  datasets: ScreenerPrepareDatasets;
  account: AccountState | null;
}

/** 轮动池条目（BrokerAccount.rotation_pool）。 */
export interface RotationPoolItem {
  symbol: string;
  name: string;
  chg20d?: number;
  board?: string;
  [key: string]: unknown;
}

/** 最近一次重筛的第一名摘要。 */
export interface RotationScreenFirst {
  code: string;
  name: string;
  chg20d: number | null;
}

/** 重筛快照里的 data_info 摘要（实时重筛设计 §2.4 / §2.7）：旧后端不返回这些键，一律按可选处理。 */
export interface RotationScreenDataInfo {
  /** 选股口径：daily_close+realtime = 日线收盘 + 实时快照；缺省 = 纯日线口径 */
  as_of_basis?: string | null;
  /** 实时快照时间（HH:MM） */
  snapshot_time?: string | null;
  /** 本次重筛是否叠加实时快照 */
  realtime?: boolean;
  /** 交易日进度（0~1） */
  session_progress?: number;
  /** 盘中 L3 当日成交额口径：avg_only / prorate_after_tail */
  l3_mode?: string | null;
  /** 实时重判 L1 被剔除的候选数 */
  l1_realtime_dropped?: number;
  [key: string]: unknown;
}

/** 轮动 v2：清仓后重新跑五层选股的结果摘要（契约 rotation.last_screen）。 */
export interface RotationLastScreen {
  run_id?: string | null;
  as_of?: string | null;
  first?: RotationScreenFirst | null;
  eligible_count?: number;
  gate_open?: boolean;
  warnings?: string[];
  /** 本次重筛是否叠加实时快照（实时口径）；旧后端不返回时按 false 处理。 */
  realtime?: boolean;
  /** 实时快照时间（HH:MM）；与 data_info.snapshot_time 同源，二选一兜底。 */
  snapshot_time?: string | null;
  /** 盘中 L3 当日成交额口径：avg_only / prorate_after_tail。 */
  l3_mode?: string | null;
  /** 实时重判 L1 被剔除的候选数（实时口径特有）。 */
  l1_realtime_dropped?: number;
  /** 重筛时刻的交易日进度（0~1）。 */
  session_progress?: number;
  /** 选股 data_info 摘要（as_of_basis / snapshot_time 等）；旧后端不返回时为 null。 */
  data_info?: RotationScreenDataInfo | null;
}

/** 账户池内轮动状态（契约 §5.2 rotation，v2 语义：清仓后重新选股取第一名）。 */
export interface RotationState {
  enabled: boolean;
  /** rescreen = 每次清仓后重新运行五层选股并取当时第一名。 */
  mode?: 'rescreen' | string;
  pool: RotationPoolItem[];
  /** 旧版固定池语义保留字段；v2 不再按池序号推进。 */
  index: number;
  current_symbol: string | null;
  waiting: boolean;
  note: string;
  run_id: string | null;
  /** 最近一次触发重筛的日期（YYYY-MM-DD）。 */
  last_attempt_date?: string | null;
  /** 最近一次成功重筛的 run id。 */
  last_run_id?: string | null;
  /** 最近一次重筛摘要；尚未成功重筛时为 null。 */
  last_screen?: RotationLastScreen | null;
}

export interface RotationRequest {
  enabled: boolean;
  run_id?: string;
  pool?: RotationPoolItem[];
}

/** GET /paper/scheduler：后端定时器状态（成交由它推进，前端只做展示与轮询同步）。 */
export interface SchedulerStatus {
  enabled: boolean;
  running: boolean;
  interval_seconds: number;
  /** 最近一次触发的 5 分钟槽位（ISO）。 */
  last_slot: string | null;
  /** 最近一次实际 tick 完成时间（ISO）。 */
  last_tick_at: string | null;
  last_error: string | null;
  ticks: number;
  failures: number;
  last_result: { ticked?: string[]; skipped?: string[]; errors?: string[] };
  /** 交易日历判定（quan 日历优先，缺失回落工作日）。 */
  trading?: TradingSession;
}

/** GET /trading/session：交易日 / 交易时段判定，用于决定前端是否自动轮询。 */
export interface TradingSession {
  today: string;
  is_trading_day: boolean;
  next_trading_day: string | null;
  /** quan_calendar = 真实交易日历（能识别节假日）；weekday_fallback = 仅工作日启发式。 */
  source: 'quan_calendar' | 'weekday_fallback' | string;
  in_session?: boolean;
  session_windows?: string[];
}

/* ---------- 飞书群机器人通知（模拟盘成交推送） ---------- */

/** GET /api/feishu：飞书通知配置。webhook_url / sign_secret 均为后端脱敏值，只用于展示。 */
export interface FeishuConfig {
  version: string;
  enabled: boolean;
  /** 是否有可用 webhook（页面配置或环境变量）。 */
  configured: boolean;
  webhook_url: string;
  /** 生效地址来源：settings = 页面配置 / env = 环境变量 / none = 未配置。 */
  source: 'settings' | 'env' | 'none' | string;
  signed: boolean;
  sign_secret: string;
  sign_note: string;
  updated_at: string | null;
  note: string;
}

/** PUT /api/feishu 局部更新：只给需要改的字段（未给字段保留原值）；sign_secret 传空串 = 清空密钥。 */
export interface FeishuConfigPatch {
  enabled?: boolean;
  webhook_url?: string | null;
  sign_secret?: string | null;
}

/** POST /api/feishu/test：ok=true 表示飞书已收到测试卡片。 */
export interface FeishuTestResponse {
  ok: boolean;
  status: number | null;
  code: number | null;
  error: string;
}

/* ---------- 应用级登录（替代 nginx HTTP Basic 认证） ---------- */

/** POST /api/auth/login 请求体；remember_me=true 签发 7 天令牌，否则 12 小时。 */
export interface AuthLoginRequest {
  username: string;
  password: string;
  remember_me: boolean;
}

/** POST /api/auth/login 响应：令牌 + 用户名 + 过期时间（ISO 字符串）。 */
export interface AuthLoginResponse {
  token: string;
  username: string;
  expires_at: string;
}

/** GET /api/auth/me 响应：当前令牌归属用户名。 */
export interface AuthMeResponse {
  username: string;
}

/* ---------- 回测耗时日志（perf-logs，独立界面 #/backtest/<id>/perf） ---------- */

/** 单次慢样本明细：seconds 为该次调用耗时（秒），detail 为埋点附带的上下文（日期 / 标的等，结构不固定）。 */
export interface PerfSlowSample {
  seconds: number;
  detail?: unknown;
}

/** 单个 operation 的耗时聚合行。聚合累计（count/total/max）无条件记录，slow_samples 仅存 ≥ 阈值的单次样本。 */
export interface PerfLog {
  operation: string;
  count: number;
  total_ms: number;
  max_ms: number;
  /** 后端落库为 JSON 串、查询端点可能已解析为数组，前端统一在页面内归一化。 */
  slow_samples?: PerfSlowSample[] | string | null;
}

/** GET /api/backtests/{id}/perf-logs 响应：按 total_ms 降序的各 operation 聚合 + 全部累计总耗时。 */
export interface PerfLogsResponse {
  logs: PerfLog[];
  total_ms: number;
}

/* ==========================================================================
 * 参数优化与过拟合防护（/api/optimizations）
 * ========================================================================== */

/** 优化方法：grid=网格穷举 / random=随机采样 / holdout=留出验证 / walk_forward=滚动前向验证。 */
export type OptimizationMethod = 'grid' | 'random' | 'holdout' | 'walk_forward';
/** 优化目标得分口径。 */
export type OptimizationScore = 'sharpe_ratio' | 'calmar_ratio' | 'annualized_return' | 'total_return';
/** 优化任务状态（后端可能返回大写枚举，前端比较前统一 lower）。 */
export type OptimizationJobStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'CANCELLED' | 'FAILED' | 'INTERRUPTED' | string;

/** 可优化参数元数据（GET /optimizations/param-schema 的 fields 元素）。 */
export interface OptimizationParamField {
  name: string;
  label: string;
  group: string;
  type: 'float' | 'int' | 'bool' | 'choice';
  default: unknown;
  options?: string[];
  min?: number;
  max?: number;
}

/** GET /optimizations/param-schema 响应。 */
export interface OptimizationParamSchema {
  fields: OptimizationParamField[];
  groups: string[];
}

/** 单个参数的搜索空间：values 枚举值 或 range+step 等距网格。 */
export interface ParamSpaceSpec {
  values?: unknown[];
  range?: [number, number];
  step?: number;
}

export type ParamSpace = Record<string, ParamSpaceSpec>;

/** 方法配置（不同方法用其中不同字段）。 */
export interface MethodConfig {
  max_trials?: number;
  seed?: number;
  train_days?: number;
  test_days?: number;
  window?: 'rolling' | 'expanding';
  folds?: number;
  split_date?: string | null;
}

/** 优化基准配置（与回测作业 base 对齐）。 */
export interface OptimizationBaseConfig {
  mode: 'funnel' | 'manual' | 'random';
  initial_cash: number;
  start_date?: string | null;
  end_date?: string | null;
  config: Partial<StrategyConfig>;
  fees?: FeeConfig;
  screener?: Partial<ScreenerConfig>;
  symbols?: string[];
  boards?: string[];
  index_gate?: BacktestIndexGate;
  first_day_entry?: boolean;
}

/** POST /optimizations 请求体。 */
export interface OptimizationCreateRequest {
  name: string;
  method: OptimizationMethod;
  score: OptimizationScore;
  base: OptimizationBaseConfig;
  param_space: ParamSpace;
  method_config: MethodConfig;
}

/** 单次试验的关键指标（后端 metrics 对象，字段按可选处理）。 */
export interface OptimizationMetrics {
  sharpe_ratio?: number | null;
  calmar_ratio?: number | null;
  annualized_return?: number | null;
  total_return?: number | null;
  max_drawdown?: number | null;
  win_rate?: number | null;
  final_equity?: number | null;
  [key: string]: number | null | undefined;
}

/** 最佳试验摘要。 */
export interface OptimizationBest {
  trial_index: number;
  params: Record<string, unknown>;
  score: number | null;
  metrics: OptimizationMetrics;
}

/** 样本内 / 样本外对比。 */
export interface OptimizationIsOos {
  is_sharpe?: number | null;
  oos_sharpe?: number | null;
  /** 衰减 = (IS − OOS) / |IS|，小数。 */
  decay?: number | null;
  [key: string]: unknown;
}

/** 参数邻域稳定性。 */
export interface OptimizationStability {
  neighbor_mean_ratio?: number | null;
  plateau?: number | null;
  marginal?: Record<string, Record<string, number>> | null;
  [key: string]: unknown;
}

/** 稳健性判定阈值（后端下发，仅用于展示）。 */
export interface OptimizationThresholds {
  [key: string]: unknown;
}

/** OOS 净值曲线点（后端可能给 {date,equity} / [date,equity] / {date,value} 多种形状，前端归一化）。 */
export type OptimizationEquityPoint = { date?: string | null; equity?: number | null; value?: number | null } | [string, number] | [number, number];

/** walk-forward 单个 fold 的结果。 */
export interface OptimizationFold {
  fold: number;
  train: [string, string];
  test: [string, string];
  best_params: Record<string, unknown>;
  is_score: number | null;
  oos_score: number | null;
  /** 可选：该 fold 测试段的净值曲线。 */
  oos_equity?: OptimizationEquityPoint[] | null;
  /** 可选：该 fold 测试段净值（别名）。 */
  test_equity?: OptimizationEquityPoint[] | null;
  [key: string]: unknown;
}

/** 优化任务汇总（summary 为对象）。 */
export interface OptimizationSummary {
  method: OptimizationMethod | string;
  score: OptimizationScore | string;
  n_trials: number;
  best: OptimizationBest;
  verdict: 'robust' | 'fragile' | 'overfit' | 'unknown' | string;
  verdict_reasons: string[];
  is_oos: OptimizationIsOos;
  dsr?: number | null;
  pbo?: number | null;
  stability?: OptimizationStability | null;
  thresholds?: OptimizationThresholds | null;
  folds?: OptimizationFold[] | null;
  /** 可选：整体 OOS 净值曲线。 */
  oos_equity?: OptimizationEquityPoint[] | null;
}

/** 优化任务视图（列表 / 详情 / 创建 / 取消 统一返回此形状）。 */
export interface OptimizationJob {
  id: string;
  name: string;
  status: OptimizationJobStatus;
  method: OptimizationMethod | string;
  progress: number;
  cursor: number | string | null;
  created_at: string;
  updated_at: string;
  error: string | null;
  summary: OptimizationSummary | null;
}

/** 单条试验记录（GET /optimizations/{id}/trials 的 items 元素）。 */
export interface OptimizationTrial {
  id: string | number;
  fold_index: number;
  trial_index: number;
  params: Record<string, unknown>;
  metrics: OptimizationMetrics;
  score: number | null;
  created_at?: string;
}
