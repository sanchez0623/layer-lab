import type { StrategyConfig } from '../types';

/**
 * 策略配置的前端预校验：返回「字段 → 提示文案」，用于在输入框下方直接显示 tips。
 *
 * 为什么要这一层：
 * - 约束的唯一真相源仍是后端 `StrategyConfig.__post_init__`（domain.py）：直连 API / 导入老报告时
 *   照样 400，fail fast 不放松。
 * - 但回测页是「改动即自动保存」——用户在输入框里敲一个 5（%）就会触发一次 PUT 并收到 400，
 *   而页面上只在底部显示一行「配置保存失败」，用户根本看不到原因（本次问题的由来）。
 * - 所以把同一套约束在输入当下算出来，作为字段下方的红色提示；存在错误时暂停自动保存并阻止提交，
 *   既把规则说清楚，也避免无意义的 400 往返。
 *
 * ⚠️ 改规则时两处同步：`backend/app/domain.py::StrategyConfig.__post_init__` 与本文件；
 * 后端边界断言见 `backend/tests/test_strategy.py`。
 */
export type ConfigIssueMap = Partial<Record<keyof StrategyConfig, string>>;

/** 字段中文名：弹窗/汇总提示里用（字段下方红字已紧贴输入框，不必重复）。 */
export const CONFIG_FIELD_LABELS: Partial<Record<keyof StrategyConfig, string>> = {
  t_deep_drop_pct: '深跌幅当日做T',
  t_target_net_spread: '做 T 净利止盈',
  t_exit_cutoff: '做 T 截止时间',
  t_exit_cutoff_day: '做 T 截止日',
  t_min_amplitude: '做 T 最小振幅',
  t_min_turnover: '做 T 换手率下限',
  t_max_turnover: '做 T 换手率上限',
  t_min_expected_net_spread: '做 T 最小期望净利',
  t_min_base_entries: '做 T 底仓笔数门槛',
  t_daily_count: '做 T 每日次数',
  enable_reverse_t: '逆T开关',
  reverse_t_target_net_spread: '逆T净利回补阈值',
  reverse_t_stop_loss_pct: '逆T缺口腿止损',
  reverse_t_exit_cutoff: '逆T尾盘截止时间',
  reverse_t_entry_start: '逆T入场窗口下限',
  reverse_t_rally_pct: '逆T高位触发涨幅',
  reverse_t_daily_count: '逆T每日次数',
  reverse_t_max_gap_ratio: '逆T缺口比例上限',
  reverse_t_daily_loss_cap: '逆T当日亏损熔断',
  max_holding_days: '超期未 arm 天数',
  max_holding_mode: '超期未 arm 模式',
  holding_tp_override: '降阈后止盈',
  force_exit_holding_days: '最大持仓天数',
  stop_loss_pct: '硬止损',
  stop_loss_mode: '止损模式',
  stop_loss_atr_mult: 'ATR 止损倍数',
  stop_loss_atr_floor: 'ATR 止损幅度下限',
  stop_loss_atr_cap: 'ATR 止损幅度上限',
  price_take_profit: '价格轨止盈',
  account_take_profit: '账户轨止盈',
  volume_participation: '成交量参与上限',
  slippage_bps: '滑点',
  slippage_model: '滑点模型',
  impact_coefficient: '冲击系数',
  etf_symbol: 'ETF 代码',
  etf_defensive_enabled: '补位 ETF（双空仓停车场）',
  etf_defensive_exit_ma_days: '补位出场均线',
  etf_defensive_exit_ma_enabled: '补位出场均线开关',
  etf_defensive_hard_stop_pct: '补位硬止损',
  etf_defensive_hard_stop_enabled: '补位独立硬止损开关',
  etf_defensive_symbols: '补位 ETF 列表',
  etf_defensive_budget_pct: '补位总预算',
  etf_position_pct: 'ETF 仓位',
  etf_hard_stop_pct: 'ETF 硬止损',
  etf_entry_max_deviation: '不追高上限',
  etf_reentry_cooldown_days: '清仓后冷却',
  etf_rebalance_enabled: '持仓期再平衡补仓',
  etf_rebalance_tolerance_pct: '再平衡触发缺口',
  etf_funding_sell_enabled: '个股买入时卖主腿 ETF',
  etf_entry_ma_days: '入场均线',
  etf_exit_ma_days: '出场均线',
  withdraw_ratio: '提取比例',
  withdraw_fixed_amount: '固定金额',
  risk_volume_caliber: 'Armed 量价背离缩量口径',
  risk_volume_ratio: '缩量阈值',
  idle_cash_repo_enabled: '闲置资金逆回购',
  repo_yield_min: '逆回购年化下限',
  repo_yield_max: '逆回购年化上限',
  trailing_take_profit_enabled: '达标转 Trailing',
  trailing_drawdown_pct: 'Trailing 回撤清仓',
  trailing_atr_adaptive: 'Trailing ATR 自适应回撤',
  trailing_atr_cap: 'Trailing 回撤上限',
  right_drawdown_max_adds: '回撤加仓单轮上限',
  right_drawdown_gap_days: '回撤加仓最小间隔',
  a3_require_new_low: 'A3 档3 要求破新低',
  installment_pattern: '16 笔加仓模式',
  max_stock_position_amount: '最大个股持仓金额',
  realtime_rescreen: '实时重筛',
  block_same_day_stop_reentry: '止损当日不重入',
  l3_intraday_mode: '盘中 L3 成交额口径',
};

/** 把「字段 + 文案」拼成一句可读提示：`深跌幅当日做T：须为大于 0 且不超过 100% 的小数…`。 */
export const describeConfigIssue = (field: keyof StrategyConfig, message: string): string =>
  `${CONFIG_FIELD_LABELS[field] ?? String(field)}：${message}`;


const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/** HH:MM（24 小时制）合法性判定，与后端 strptime("%H:%M") 同口径。 */
const isTimeOfDay = (value: string): boolean => {
  const match = /^(\d{1,2}):(\d{2})$/.exec(value.trim());
  if (!match) return false;
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  return hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59;
};

export function validateStrategyConfig(config: StrategyConfig): ConfigIssueMap {
  const issues: ConfigIssueMap = {};
  const issue = <K extends keyof StrategyConfig>(field: K, message: string) => {
    issues[field] = message;
  };

  // ---- 做 T 相关 -----------------------------------------------------------
  // 深跌幅当日做T：None / 0 = 关闭；开启时须为大于 0 且不超过 100% 的小数（不再强制 ≥ 10%）。
  const deepDrop = config.t_deep_drop_pct;
  if (deepDrop !== null && deepDrop !== undefined && isNum(deepDrop) && deepDrop !== 0 && !(deepDrop > 0 && deepDrop <= 1)) {
    issue('t_deep_drop_pct', '须为大于 0 且不超过 100% 的小数（0 = 关闭）');
  }
  const netSpread = config.t_target_net_spread;
  if (isNum(netSpread) && !(netSpread > 0 && netSpread < 1)) {
    issue('t_target_net_spread', '须为大于 0 且小于 100% 的百分数');
  }
  const cutoff = config.t_exit_cutoff;
  if (cutoff !== undefined && !isTimeOfDay(cutoff)) {
    issue('t_exit_cutoff', '须为合法的 HH:MM 时间（如 14:50）');
  }
  // 硬截止的截止日：只允许 T+0（建仓当日）/ T+1（次日，默认）两档，与后端同口径。
  const cutoffDay = config.t_exit_cutoff_day;
  if (cutoffDay !== undefined && cutoffDay !== 'T+0' && cutoffDay !== 'T+1') {
    issue('t_exit_cutoff_day', '须为 T+0 或 T+1（截止时间落在建仓当日还是次日）');
  }
  const amplitude = config.t_min_amplitude;
  if (amplitude !== undefined && !(isNum(amplitude) && amplitude > 0 && amplitude <= 1)) {
    issue('t_min_amplitude', '须为 0~100%（不含 0）的百分数，否则做 T 准入恒为否');
  }
  const expectedNet = config.t_min_expected_net_spread;
  if (expectedNet !== undefined && !(isNum(expectedNet) && expectedNet > 0 && expectedNet <= 1)) {
    issue('t_min_expected_net_spread', '须为 0~100%（不含 0）的百分数，否则做 T 准入恒为否');
  }
  // 换手率区间：0 <= 下限 <= 上限 <= 100%，自相矛盾的值后端会 400。
  const minTurnover = config.t_min_turnover;
  const maxTurnover = config.t_max_turnover;
  if (isNum(minTurnover) && isNum(maxTurnover) && minTurnover > maxTurnover) {
    issue('t_min_turnover', '换手率下限不能高于上限');
    issue('t_max_turnover', '换手率上限不能低于下限');
  } else {
    if (isNum(minTurnover) && !(minTurnover >= 0 && minTurnover <= 1)) {
      issue('t_min_turnover', '须为 0~100% 的百分数');
    }
    if (isNum(maxTurnover) && !(maxTurnover > 0 && maxTurnover <= 1)) {
      issue('t_max_turnover', '须为 0~100%（不含 0）的百分数');
    }
  }
  // 做T底仓笔数门槛：1~16 笔整数（后端同口径 400）。
  const baseEntries = config.t_min_base_entries;
  if (baseEntries !== undefined && !(isNum(baseEntries) && Number.isInteger(baseEntries) && baseEntries >= 1 && baseEntries <= 16)) {
    issue('t_min_base_entries', '须为 1~16 笔之间的整数（做T的底仓笔数门槛）');
  }
  // 做T每日次数上限：1~20 整数（后端同口径 400，默认 1 = 旧行为每日一次）。
  const dailyCount = config.t_daily_count;
  if (dailyCount !== undefined && !(isNum(dailyCount) && Number.isInteger(dailyCount) && dailyCount >= 1 && dailyCount <= 20)) {
    issue('t_daily_count', '做T每日次数需为 1–20 的整数');
  }

  // ---- 逆 T（先卖后买）相关：与后端 __post_init__ 同口径 ----------------------
  // 净利回补阈值：严格 (0, 1)。
  const rtNetSpread = config.reverse_t_target_net_spread;
  if (isNum(rtNetSpread) && !(rtNetSpread > 0 && rtNetSpread < 1)) {
    issue('reverse_t_target_net_spread', '须为大于 0 且小于 100% 的百分数');
  }
  // 缺口腿止损：[-1, 0]（0 = 关闭，负值 = 止损比例）。
  const rtStop = config.reverse_t_stop_loss_pct;
  if (rtStop !== undefined && !(isNum(rtStop) && rtStop >= -1 && rtStop <= 0)) {
    issue('reverse_t_stop_loss_pct', '须为 -100%~0 之间（0 = 关闭，负值 = 止损比例）');
  }
  // 尾盘硬截止时刻：合法 HH:MM。
  const rtCutoff = config.reverse_t_exit_cutoff;
  if (rtCutoff !== undefined && !isTimeOfDay(rtCutoff)) {
    issue('reverse_t_exit_cutoff', '须为合法的 HH:MM 时间（如 14:50）');
  }
  // 高抛入场窗口下限：null（不限制）或合法 HH:MM。
  const rtEntryStart = config.reverse_t_entry_start;
  if (rtEntryStart !== null && rtEntryStart !== undefined && !isTimeOfDay(rtEntryStart)) {
    issue('reverse_t_entry_start', '须为合法的 HH:MM 时间（如 09:40），或留空表示不限制');
  }
  // 高位触发涨幅阈值：[0, 1]（0 = 关闭该项，开启须在 (0, 1]）。
  const rtRally = config.reverse_t_rally_pct;
  if (rtRally !== undefined && !(isNum(rtRally) && rtRally >= 0 && rtRally <= 1)) {
    issue('reverse_t_rally_pct', '须为 0~100% 的百分数（0 = 关闭该项）');
  }
  // 每日逆T回合上限：1~20 整数。
  const rtDailyCount = config.reverse_t_daily_count;
  if (rtDailyCount !== undefined && !(isNum(rtDailyCount) && Number.isInteger(rtDailyCount) && rtDailyCount >= 1 && rtDailyCount <= 20)) {
    issue('reverse_t_daily_count', '逆T每日次数需为 1–20 的整数');
  }
  // 单次缺口比例上限：(0, 1]。
  const rtGapRatio = config.reverse_t_max_gap_ratio;
  if (rtGapRatio !== undefined && !(isNum(rtGapRatio) && rtGapRatio > 0 && rtGapRatio <= 1)) {
    issue('reverse_t_max_gap_ratio', '须为 0~100%（不含 0）的百分数');
  }
  // 当日亏损熔断线：null（关闭）或 -1 <= x < 0（负值，不含 0）。
  const rtLossCap = config.reverse_t_daily_loss_cap;
  if (rtLossCap !== null && rtLossCap !== undefined && !(isNum(rtLossCap) && rtLossCap >= -1 && rtLossCap < 0)) {
    issue('reverse_t_daily_loss_cap', '须为 -100%~0 之间且不为 0 的负小数（留空 = 关闭熔断）');
  }
  // 硬性最大持仓天数：0~250 交易日整数（0 = 不限）。
  const forceDays = config.force_exit_holding_days;
  if (forceDays !== undefined && !(isNum(forceDays) && Number.isInteger(forceDays) && forceDays >= 0 && forceDays <= 250)) {
    issue('force_exit_holding_days', '须为 0~250 个交易日之间的整数（0 = 不限）');
  }
  // 硬止损：[-100%, 0] 内（0 = 关闭，负值 = 止损比例）。
  const stopLoss = config.stop_loss_pct;
  if (stopLoss !== undefined && !(isNum(stopLoss) && stopLoss >= -1 && stopLoss <= 0)) {
    issue('stop_loss_pct', '须为 -100%~0 之间（0 = 关闭，负值 = 止损比例）');
  }
  // 止损模式：fixed / atr 二选一；atr 模式下校验 ATR 三参数（mult>0；floor/cap 在 (0,100%] 且 floor<=cap）。
  const stopLossMode = config.stop_loss_mode;
  if (stopLossMode !== undefined && !['fixed', 'atr'].includes(stopLossMode)) {
    issue('stop_loss_mode', '须为 fixed / atr 之一');
  }
  if (config.stop_loss_mode === 'atr') {
    const mult = config.stop_loss_atr_mult;
    if (mult !== undefined && !(isNum(mult) && mult > 0)) {
      issue('stop_loss_atr_mult', '须为正数（ATR 倍数）');
    }
    for (const field of ['stop_loss_atr_floor', 'stop_loss_atr_cap'] as const) {
      const value = config[field];
      if (value !== undefined && !(isNum(value) && value > 0 && value <= 1)) {
        issue(field, '须为 0~100%（不含 0）的百分数');
      }
    }
    const floor = config.stop_loss_atr_floor;
    const cap = config.stop_loss_atr_cap;
    if (isNum(floor) && isNum(cap) && floor > cap) {
      issue('stop_loss_atr_floor', '须 ≤ ATR 止损幅度上限（cap）');
    }
  }

  // ---- 止盈阈值 --------------------------------------------------------------
  // 价格轨/账户轨止盈：必须为 (0, 100%] 的百分数；价格轨阈值是超期降阈的基准，
  // 填 0 或负数会让「价格轨止盈」永不触发（或立即触发），在源头提示。
  for (const field of ['price_take_profit', 'account_take_profit'] as const) {
    const value = config[field];
    if (value !== undefined && !(isNum(value) && value > 0 && value <= 1)) {
      issue(field, '须为 0~100%（不含 0）的百分数');
    }
  }

  // ---- 超期未 arm 处理（max_holding_days + max_holding_mode + holding_tp_override）------
  const maxDays = config.max_holding_days;
  if (maxDays !== undefined && maxDays !== null) {
    if (!(Number.isInteger(maxDays) && maxDays >= 1 && maxDays <= 250)) {
      issue('max_holding_days', '须为 1~250 个交易日之间的整数（留空 = 关闭）');
    }
  }
  const maxMode = config.max_holding_mode;
  if (maxMode !== undefined && !['unarmed_clear', 'tp_override'].includes(maxMode)) {
    issue('max_holding_mode', '须为 unarmed_clear / tp_override 之一');
  }
  const tpOverride = config.holding_tp_override;
  if (tpOverride !== undefined && tpOverride !== null) {
    if (!(isNum(tpOverride) && tpOverride > 0 && tpOverride <= 1)) {
      issue('holding_tp_override', '须为 0~100%（不含 0）的百分数');
    }
  }

  // ---- 交易摩擦 / 撮合 ------------------------------------------------------
  if (!(isNum(config.volume_participation) && config.volume_participation > 0 && config.volume_participation <= 1)) {
    issue('volume_participation', '须为 0~100%（不含 0）的百分数');
  }
  if (!(isNum(config.slippage_bps) && config.slippage_bps >= 0)) {
    issue('slippage_bps', '滑点不能为负');
  }
  // 滑点模型：fixed（固定 bps）/ impact（平方根冲击成本）二选一。
  const slipModel = config.slippage_model;
  if (slipModel !== undefined && !['fixed', 'impact'].includes(slipModel)) {
    issue('slippage_model', '须为 fixed / impact 之一');
  }
  // 冲击系数：impact 模式下的 k，不能为负（fixed 模式忽略，但填了负数仍提示）。
  const impactK = config.impact_coefficient;
  if (impactK !== undefined && !(isNum(impactK) && impactK >= 0)) {
    issue('impact_coefficient', '冲击系数不能为负');
  }

  // ---- 指数 beta 腿（ETF）：仅在开启时校验，和表单一并展示 --------------------
  if (config.etf_beta_enabled) {
    const symbol = (config.etf_symbol ?? '').trim().toLowerCase();
    if (!/^(sh|sz)\.\d{6}$/.test(symbol)) {
      issue('etf_symbol', '须为 sh/sz 前缀的 6 位代码（如 sz.159915）');
    }
    const position = config.etf_position_pct;
    if (!(isNum(position) && position > 0 && position <= 1.0)) {
      issue('etf_position_pct', '须为 0~100% 的百分数（ETF 底仓上限 100%，仍受可用现金封顶；个股腿可满仓）');
    }
    if (config.etf_rebalance_enabled) {
      const tolerance = config.etf_rebalance_tolerance_pct;
      if (tolerance !== undefined && !(isNum(tolerance) && tolerance >= 0 && tolerance < 1)) {
        issue('etf_rebalance_tolerance_pct', '须为 0~100%（不含 100）的百分数；低于容差不补仓');
      }
    }
    const stop = config.etf_hard_stop_pct;
    if (!(isNum(stop) && stop > 0 && stop < 1)) {
      issue('etf_hard_stop_pct', '须为 0~100%（不含 0 与 100）的百分数');
    }
    const deviation = config.etf_entry_max_deviation;
    if (deviation !== undefined && !(isNum(deviation) && deviation >= 0 && deviation < 1)) {
      issue('etf_entry_max_deviation', '须为 0~100%（不含 100）的百分数；0 = 关闭');
    }
    const cooldown = config.etf_reentry_cooldown_days;
    if (cooldown !== undefined && !(isNum(cooldown) && cooldown >= 0 && cooldown <= 60)) {
      issue('etf_reentry_cooldown_days', '须为 0~60 个交易日');
    }
    for (const field of ['etf_entry_ma_days', 'etf_exit_ma_days'] as const) {
      const value = config[field];
      if (value !== undefined && !(isNum(value) && value >= 2 && value <= 250)) {
        issue(field, '须为 2~250 个交易日');
      }
    }
    // 补位 ETF（cash_parking）：仅开启时校验，口径与后端 StrategyConfig.__post_init__ 一致
    if (config.etf_defensive_enabled) {
      // 开关关闭时输入框隐藏、该条出场不生效，不再校验其数值（避免隐藏字段卡住提交）。
      if (config.etf_defensive_exit_ma_enabled !== false) {
        const exitMa = config.etf_defensive_exit_ma_days;
        if (exitMa !== undefined && !(isNum(exitMa) && exitMa >= 2 && exitMa <= 250)) {
          issue('etf_defensive_exit_ma_days', '须为 2~250 个交易日');
        }
      }
      if (config.etf_defensive_hard_stop_enabled !== false) {
        const hardStop = config.etf_defensive_hard_stop_pct;
        if (hardStop !== undefined && !(isNum(hardStop) && hardStop > 0 && hardStop < 1)) {
          issue('etf_defensive_hard_stop_pct', '须为 0~1 的小数（如 0.06 = 6%）');
        }
      }
      const symbols = config.etf_defensive_symbols ?? [];
      if (symbols.length === 0) {
        issue('etf_defensive_symbols', '须至少勾选一只补位 ETF');
      } else if (symbols.some((item) => !/^(sh|sz)\.\d{6}$/.test(item.trim().toLowerCase()))) {
        issue('etf_defensive_symbols', '每项须为 sh/sz 前缀的 6 位代码');
      } else if (symbols.includes(symbol) || new Set(symbols).size !== symbols.length) {
        issue('etf_defensive_symbols', '不能与主 ETF 相同或重复勾选');
      }
      const budgetPct = config.etf_defensive_budget_pct;
      if (budgetPct !== undefined && !(isNum(budgetPct) && budgetPct > 0 && budgetPct <= 0.7)) {
        issue('etf_defensive_budget_pct', '须为大于 0 且不超过 70% 的百分数');
      }
    }
  }

  // ---- 盈利提现 ------------------------------------------------------------
  const withdrawRatio = config.withdraw_ratio;
  if (withdrawRatio !== undefined && !(isNum(withdrawRatio) && withdrawRatio > 0 && withdrawRatio <= 1)) {
    issue('withdraw_ratio', '须为 0~100%（不含 0）的百分数');
  }
  const withdrawFixed = config.withdraw_fixed_amount;
  if (withdrawFixed !== undefined && !(isNum(withdrawFixed) && withdrawFixed >= 0)) {
    issue('withdraw_fixed_amount', '固定金额不能为负');
  }

  // ---- Armed 量价背离缩量项口径 ---------------------------------------------
  const caliber = config.risk_volume_caliber;
  if (caliber !== undefined && !['annualized', 'debiased', 'cumulative'].includes(caliber)) {
    issue('risk_volume_caliber', '须为 annualized / debiased / cumulative 之一');
  }
  const volumeRatio = config.risk_volume_ratio;
  if (volumeRatio !== undefined && !(isNum(volumeRatio) && volumeRatio > 0 && volumeRatio <= 1)) {
    issue('risk_volume_ratio', '须为 0~100%（不含 0）的百分数');
  }

  // ---- 闲置资金逆回购（年化收益率区间）--------------------------------------
  // 收益率是「年化小数」口径：0 <= 下限 <= 上限 <= 10%，上限卡 10% 防止把 1% 误填成 1（=100%）。
  const repoMin = config.repo_yield_min;
  const repoMax = config.repo_yield_max;
  if (isNum(repoMin) && isNum(repoMax) && repoMin > repoMax) {
    issue('repo_yield_min', '年化下限不能高于上限');
    issue('repo_yield_max', '年化上限不能低于下限');
  } else {
    if (isNum(repoMin) && !(repoMin >= 0 && repoMin <= 0.1)) {
      issue('repo_yield_min', '须为 0~10% 的年化小数');
    }
    if (isNum(repoMax) && !(repoMax >= 0 && repoMax <= 0.1)) {
      issue('repo_yield_max', '须为 0~10% 的年化小数（上限最多 10%，防误填成 100%）');
    }
  }

  // ---- 16 笔加仓模式（v3.19）-------------------------------------------------
  if (
    config.installment_pattern !== undefined && config.installment_pattern !== null
    && !['tier_increasing', 'tier_decreasing', 'tier_flat', 'uniform'].includes(config.installment_pattern)
  ) {
    issue('installment_pattern', '须为少到多 / 多到少 / 平均 / 全档统一之一');
  }

  // ---- 16 笔金额的规模口径 --------------------------------------------------
  const scaleMode = config.installment_scale_mode;
  if (scaleMode !== undefined && !['fixed', 'equity'].includes(scaleMode)) {
    issue('installment_scale_mode', '须为 fixed / equity 之一');
  }
  const scaleFloor = config.installment_scale_floor;
  if (scaleMode === 'equity' && !(isNum(scaleFloor) && scaleFloor > 0 && scaleFloor <= 1)) {
    issue('installment_scale_floor', '须为 0~100%（不含 0）的倍数（放大倍数下限）');
  }
  // 最大个股持仓金额（元；0 = 不限）：0 合法，仅非有限数或负数视为非法
  // （与后端 __post_init__ 同口径；null 兼容老配置）。
  const maxStockPos = config.max_stock_position_amount;
  if (maxStockPos !== undefined && maxStockPos !== null && !(isNum(maxStockPos) && maxStockPos >= 0)) {
    issue('max_stock_position_amount', '须为 ≥ 0 的金额（元，0 = 不限）');
  }

  // ---- 实时重筛（换轮次口径修复）---------------------------------------------
  // 盘中 L3 当日成交额口径：avg_only / prorate_after_tail 二选一（与后端 __post_init__ 同口径）。
  const l3Mode = config.l3_intraday_mode;
  if (l3Mode !== undefined && l3Mode !== null && !['avg_only', 'prorate_after_tail'].includes(l3Mode)) {
    issue('l3_intraday_mode', '须为 avg_only / prorate_after_tail 之一');
  }

  // ---- 方案A 两段式止盈（达标转 Trailing）------------------------------------
  // 仅在开关开启时校验配套的回撤比例：浮盈到价格轨止盈（price_take_profit）后转 trailing，
  // 从浮盈峰值回撤 trailing_drawdown_pct 即清仓。
  if (config.trailing_take_profit_enabled) {
    const trailDd = config.trailing_drawdown_pct;
    if (trailDd !== undefined && !(isNum(trailDd) && trailDd > 0 && trailDd <= 1)) {
      issue('trailing_drawdown_pct', '须为 0~100%（不含 0）的小数（从浮盈峰值回撤多少清仓）');
    }
    // ATR 自适应（实验 M5）：cap 须在 (0,1]，且必须大于回撤下限 trailing_drawdown_pct，
    // 否则 clamp(下限, 2×ATR/价, 上限) 区间为空、自适应失效（与后端 __post_init__ 同口径）。
    const trailCap = config.trailing_atr_cap;
    if (trailCap !== undefined && !(isNum(trailCap) && trailCap > 0 && trailCap <= 1)) {
      issue('trailing_atr_cap', '须为 0~100%（不含 0）的小数（ATR 自适应回撤上限）');
    } else if (isNum(trailCap) && isNum(trailDd) && trailCap <= trailDd) {
      issue('trailing_atr_cap', '须大于 Trailing 回撤清仓（下限），否则 ATR 自适应区间为空');
    }
  }

  return issues;
}
