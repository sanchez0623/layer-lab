import {
  Activity,
  ArrowLeftRight,
  Banknote,
  CalendarDays,
  Coins,
  Filter,
  Layers,
  PiggyBank,
  Repeat,
  ShieldAlert,
  Target,
  TrendingUp,
  Users,
  type LucideIcon,
} from 'lucide-react';
import type { StrategyConfig } from '../types';

/**
 * 参数面板分组注册表（v4.2.0「参数面板统一」的唯一真相源）。
 *
 * 规范见 `docs/agents/ui-param-sections.md` §1：
 * - 分组 id 是**跨页共享的语义键**（回测 / 模拟盘同一语义用同一 id），不是页面前缀；
 * - 两页的差异只体现在「渲染哪些组、按什么顺序渲染」（`BACKTEST_SECTIONS` / `PAPER_SECTIONS`）；
 * - `defaultCollapsed` 是默认折叠集合的硬口径：核心组展开、次要组收起；
 * - `fields` 登记该组覆盖的 `StrategyConfig` 字段（非策略组留空数组，来源写注释）。
 *
 * ⚠️ 新增 / 调整分组前先读规范 §7「新增分组的操作步骤」；id 一旦发布不得改名（改名 = 折叠态重置）。
 */
export type SectionId =
  | 't'
  | 'reverse-t'
  | 'installment'
  | 'take-profit'
  | 'holding'
  | 'stop-loss'
  | 'risk-volume'
  | 'etf-beta'
  | 'repo'
  | 'withdraw'
  | 'friction'
  | 'screener'
  | 'accounts';

/** 策略字段键（= `StrategyConfig` 的键），供 `fields` / `sectionOfField` 复用。 */
export type StrategyField = keyof StrategyConfig;

export interface SectionMeta {
  id: SectionId;
  /** 中文标题（页面 ParamSection 的 title 必须与本值完全一致）。 */
  title: string;
  icon: LucideIcon;
  /** 默认折叠态：false = 展开（核心组），true = 收起（次要组）。 */
  defaultCollapsed: boolean;
  /** 该组覆盖的 `StrategyConfig` 字段；非策略组为空数组（见各行注释）。 */
  fields: readonly StrategyField[];
}

export const SECTION_META: Record<SectionId, SectionMeta> = {
  t: {
    id: 't',
    title: '做 T（日内做差价）',
    icon: Repeat,
    defaultCollapsed: false,
    fields: [
      'enable_t',
      't_target_net_spread',
      't_exit_cutoff',
      't_exit_cutoff_day',
      't_min_amplitude',
      't_min_turnover',
      't_max_turnover',
      't_min_expected_net_spread',
      't_min_base_entries',
      't_daily_count',
      't_deep_drop_pct',
      // 同组内部字段（当前不暴露控件，仍归属本组）：
      't_entry_start',
      't_stop_loss_pct',
      't_order_amount',
      'limit_pct',
    ],
  },
  'reverse-t': {
    id: 'reverse-t',
    title: '逆 T（先卖后买）',
    icon: ArrowLeftRight,
    defaultCollapsed: true,
    fields: [
      'enable_reverse_t',
      'reverse_t_target_net_spread',
      'reverse_t_stop_loss_pct',
      'reverse_t_exit_cutoff',
      'reverse_t_entry_start',
      'reverse_t_rally_pct',
      'reverse_t_daily_count',
      'reverse_t_max_gap_ratio',
      'reverse_t_daily_loss_cap',
    ],
  },
  installment: {
    id: 'installment',
    title: '加仓（16 笔）',
    icon: Layers,
    defaultCollapsed: false,
    fields: [
      'installment_pattern',
      'installment_scale_mode',
      'installment_scale_floor',
      'max_stock_position_amount',
      'right_drawdown_max_adds',
      'right_drawdown_gap_days',
      // 同组内部字段（由 installment_pattern 派生或不暴露控件）：
      'installment_amounts',
      'add_tier_strict',
      'oversold_volume_ratio',
      'a3_require_new_low',
      'min_add_gap_days',
      'right_drawdown',
      'max_invested_pct',
    ],
  },
  'take-profit': {
    id: 'take-profit',
    title: '止盈（价格轨 / 账户轨 / Trailing）',
    icon: Target,
    defaultCollapsed: false,
    fields: [
      'price_take_profit',
      'account_take_profit',
      'trailing_take_profit_enabled',
      'trailing_drawdown_pct',
      'trailing_atr_adaptive',
      'trailing_atr_cap',
      // 同组内部字段（arm / disarm 阈值）：
      'price_armed',
      'price_disarm',
    ],
  },
  holding: {
    id: 'holding',
    title: '超期与最大持仓',
    icon: CalendarDays,
    defaultCollapsed: true,
    fields: [
      'max_holding_mode',
      'max_holding_days',
      'holding_tp_override',
      'force_exit_holding_days',
    ],
  },
  'stop-loss': {
    id: 'stop-loss',
    title: '止损',
    icon: ShieldAlert,
    defaultCollapsed: true,
    fields: [
      'stop_loss_mode',
      'stop_loss_pct',
      'stop_loss_atr_mult',
      'stop_loss_atr_floor',
      'stop_loss_atr_cap',
      // 同组内部字段：
      'stop_loss_anchor',
      'deep_loss_threshold',
      'atr_period',
    ],
  },
  'risk-volume': {
    id: 'risk-volume',
    title: '量价背离（缩量口径）',
    icon: Activity,
    defaultCollapsed: true,
    fields: [
      'risk_volume_caliber',
      'risk_volume_ratio',
      // 同组内部字段（Armed 区间辅助清仓的两个阈值）：
      'divergence_ticks',
      'vwap_drawdown',
    ],
  },
  'etf-beta': {
    id: 'etf-beta',
    title: 'ETF beta 腿',
    icon: TrendingUp,
    defaultCollapsed: false,
    fields: [
      'etf_beta_enabled',
      'etf_symbol',
      'etf_position_pct',
      'etf_entry_ma_days',
      'etf_exit_ma_days',
      'etf_hard_stop_pct',
      'etf_entry_max_deviation',
      'etf_reentry_cooldown_days',
      'etf_beta_coexist',
      'etf_entry_require_exit_ma',
      // 补位腿（etf_defensive_*）：回测页与模拟盘页（ETF beta 分组内的 cash_parking 子块）共用，归属本组：
      'etf_defensive_enabled',
      'etf_defensive_exit_ma_days',
      'etf_defensive_exit_ma_enabled',
      'etf_defensive_hard_stop_pct',
      'etf_defensive_hard_stop_enabled',
      'etf_defensive_symbols',
      'etf_defensive_budget_pct',
    ],
  },
  repo: {
    id: 'repo',
    title: '闲置资金逆回购',
    icon: PiggyBank,
    defaultCollapsed: true,
    fields: ['idle_cash_repo_enabled', 'repo_yield_min', 'repo_yield_max'],
  },
  withdraw: {
    id: 'withdraw',
    title: '盈利提现',
    icon: Banknote,
    defaultCollapsed: true,
    fields: [
      'withdraw_mode',
      'withdraw_method',
      'withdraw_ratio',
      'withdraw_fixed_amount',
      'withdraw_skip_when_no_profit',
    ],
  },
  friction: {
    id: 'friction',
    title: '交易摩擦与撮合',
    icon: Coins,
    defaultCollapsed: true,
    fields: [
      'commission_rate',
      'min_commission',
      'stamp_tax_rate',
      'handling_fee_rate',
      'regulatory_fee_rate',
      'transfer_fee_rate',
      'slippage_bps',
      'volume_participation',
      'slippage_model',
      'impact_coefficient',
    ],
  },
  screener: {
    id: 'screener',
    title: '选股漏斗',
    icon: Filter,
    defaultCollapsed: false,
    // 主字段来自 ScreenerConfig，由 ScreenerConfigPanel 渲染（非 StrategyConfig，不计入 errorCount 之外的口径）；
    // 末尾三个 StrategyConfig 字段（实时重筛口径）由 BacktestPage 在本组 body 末尾额外渲染，errorCount 照常按 fields 统计。
    fields: ['realtime_rescreen', 'block_same_day_stop_reentry', 'l3_intraday_mode'],
  },
  accounts: {
    id: 'accounts',
    title: '多账户并行',
    icon: Users,
    defaultCollapsed: false,
    // 非 StrategyConfig 组：请求级数组 BacktestAccountInput { name, initial_cash, pick_index }，
    // 因此 fields 留空、errorCount 恒为 0。
    fields: [],
  },
};

/** 13 组的规范顺序（§1.1 表格顺序），也是两页注册表的排序来源。 */
export const SECTION_ORDER: readonly SectionId[] = [
  't',
  'reverse-t',
  'installment',
  'take-profit',
  'holding',
  'stop-loss',
  'risk-volume',
  'etf-beta',
  'repo',
  'withdraw',
  'friction',
  'screener',
  'accounts',
];

/** 回测工作台渲染顺序：13 组全量（screener / accounts 仅自动选股模式实际渲染）。 */
export const BACKTEST_SECTIONS: readonly SectionId[] = [...SECTION_ORDER];

/** 模拟交易渲染顺序：前 11 组（screener / accounts 不适用）。 */
export const PAPER_SECTIONS: readonly SectionId[] = SECTION_ORDER.slice(0, 11);

/**
 * 字段 → 分组反查表（由 `SECTION_META.fields` 派生，避免两处手写漂移）。
 * 约束：每个字段只能属于一个分组（§7 第 3 条）；重复登记时保留先登记者并告警。
 */
export const sectionOfField: Partial<Record<StrategyField, SectionId>> = (() => {
  const index: Partial<Record<StrategyField, SectionId>> = {};
  for (const id of SECTION_ORDER) {
    for (const field of SECTION_META[id].fields) {
      const existing = index[field];
      if (existing !== undefined && existing !== id) {
        console.warn(`[paramSections] 字段 ${field} 同时归属分组 ${existing} 与 ${id}，已保留 ${existing}。`);
        continue;
      }
      index[field] = id;
    }
  }
  return index;
})();
