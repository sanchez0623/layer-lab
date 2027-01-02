import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity, AlertTriangle, ArrowDownToLine, ArrowLeft, BarChart3, CalendarDays, Check, ChevronDown, ChevronUp,
  CircleDollarSign, Clock3, Copy, FlaskConical, Gauge, Landmark, Layers3, Loader2, Pencil, Play, Plus, RefreshCw, RotateCcw, Save, ShieldAlert, ShieldCheck, Sparkles, Square, Squirrel, Trash2, TrendingDown, WalletCards, Waves,
} from 'lucide-react';
import {
  Area, Bar, BarChart, CartesianGrid, Cell, ComposedChart, Line, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from 'recharts';
import { api, downloadBacktestCsv } from '../lib/api';
import { copyText } from '../lib/clipboard';
import {
  cleanSymbolInput, dateTime, displaySymbol, integer, lower, money, number, orderTypeLabel, percent, priceDigits, purposeLabel, shortDate, sideLabel,
  signedMoney, signedPercent, statusLabel,
} from '../lib/format';
import { toast } from 'sonner';
import FeeConfigPanel from '../components/FeeConfigPanel';
import ScreenerConfigPanel, { ScreenerBoardChips } from '../components/ScreenerConfigPanel';
import PaginationBar from '../components/PaginationBar';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { Badge, EmptyState, ErrorBanner, Field, FilterSelect, FormGrid, InlineSwitch, Loading, Metric, MetricGrid, PageHeader, Panel, ParamSection, SectionToolbar, Segmented, SelectField, SwitchRow, SyntheticNotice, TableEmpty, TruncatedText } from '../components/Ui';
import SearchInput from '../components/SearchInput';
import { InstallmentPatternPicker, effectivePattern } from '../components/InstallmentPatternPicker';
import BatchResultsPanel from '../components/BatchResultsPanel';
import ManualSymbolCard, { RANDOM_BOARD_OPTIONS } from '../components/ManualSymbolCard';
import { profileReasonText, useSymbolProfile } from '../components/ManualSymbolField';
import BacktestConfigPicker, { PresetImportDialog } from '../components/BacktestConfigPicker';
import SaveConfigPresetDialog from '../components/SaveConfigPresetDialog';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { ExitReasonBreakdownPanel } from '@/components/ExitReasonBreakdownPanel';
import { Input } from '@/components/ui/input';
import { NumberInput } from '@/components/ui/number-input';
import { Progress } from '@/components/ui/progress';
import { Switch } from '@/components/ui/switch';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { cn } from '@/lib/utils';
import { defaultFeeConfig, feeBreakdownTitle, feeConfigToStrategyPatch, strategyToFeeConfig, stripFeeFields } from '../lib/feeConfig';
import { applyPresetToForm, buildPresetPayload, isPresetDirty, presetSignature } from '../lib/configPreset';
import { EMPTY_TRADE_FILTERS, PURPOSE_FILTER_OPTIONS, SIDE_FILTER_OPTIONS, matchesTradeFilters, tradeFilterActive } from '../lib/recordFilters';
import type { TradeFilters } from '../lib/recordFilters';
import { validateStrategyConfig, describeConfigIssue } from '../lib/configValidation';
import { BACKTEST_SECTIONS, SECTION_META, sectionOfField } from '../lib/paramSections';
import type { SectionId } from '../lib/paramSections';
import { useSectionState } from '../lib/sectionState';
import type { BacktestAccountConfig, BacktestBatchSummary, BacktestConfigDraft, BacktestConfigPreset, BacktestConfigPresetList, BacktestIndexGate, BacktestJobView, BacktestJobRequest, BacktestMode, BacktestSummary, DepthBucket, EquityPoint, FeeConfig, ManualReportDataInfo, ManualSelectionInfo, MonthlyPnl, Order, Paginated, RecordsPage, RepoDaily, Report, ReportConfig, Rolling3yPoint, Rolling3yResponse, Round, RotationTrailItem, RotationTrailPage, RotationTrailSummary, ScreenerConfig, StrategyConfig, Trade, Withdrawal } from '../types';

/** 弱势补位 ETF 候选（可多选）；首次回测若本地无缓存会自动联网补采日线。 */
const DEFENSIVE_ETF_OPTIONS = [
  // 510880（上证红利）流动性最好，让位时一天内可清仓；512890（红利低波）日成交额中位仅 87 万，
  // 按 20% 参与度算容量 17 万/天，160 万仓位需 9 个交易日才能卖光，会长期挡住主腿建仓，故不再提供。
  // 510300/588000 属宽基，与「弱市补位」语义不符（本身跟随指数下跌），一并移除。
  { value: 'sh.510880', label: '上证红利 510880' },
  { value: 'sh.518880', label: '黄金 ETF 518880' },
  { value: 'sh.511010', label: '国债 ETF 511010' },
];

/** 列表总耗时展示：与耗时分析页 fmtMs 同口径（毫秒 → s / ms）。 */
const formatPerfMs = (ms?: number | null): string => {
  if (ms == null || !Number.isFinite(ms)) return '—';
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  if (ms >= 1) return `${ms.toFixed(ms >= 100 ? 0 : 1)} ms`;
  return `${ms.toFixed(2)} ms`;
};

/**
 * 「复制完整 Report ID」小按钮：点击复制 uuid，成功时图标短暂变成对勾。
 * 列表（ID 只展示前 8 位）和报告详情头部共用同一份实现。
 */
function CopyIdButton({ id, className = '' }: { id: string; className?: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1600);
    return () => window.clearTimeout(timer);
  }, [copied]);
  const onCopy = async () => {
    const ok = await copyText(id);
    if (ok) {
      setCopied(true);
      toast.success('已复制完整 Report ID');
    } else {
      toast.error('复制失败：浏览器拒绝了剪贴板权限，可悬停 ID 手动选中复制');
    }
  };
  return (
    <button
      type="button"
      aria-label="复制完整 Report ID"
      title={copied ? '已复制' : '复制完整 Report ID'}
      onClick={() => void onCopy()}
      className={cn('shrink-0 rounded p-0.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground', className)}
    >
      {copied ? <Check className="size-3 text-success" /> : <Copy className="size-3" />}
    </button>
  );
}

/**
 * 列表 Report ID 单元格：短 ID（悬停看完整）+ 复制按钮。
 * ID 整条铺开要占 230px，会把名称 / 操作列挤出可视区，故默认只展示前 8 位。
 */
function ReportIdCopy({ id }: { id: string }) {
  return (
    <div className="flex items-center gap-1">
      <TruncatedText text={id} maxWidthClass="max-w-[72px]" className="font-mono text-[10px] text-muted-foreground" />
      <CopyIdButton id={id} />
    </div>
  );
}

const fallbackConfig: StrategyConfig = {
  enable_t: true,
  commission_rate: 0.00005,
  min_commission: 5,
  stamp_tax_rate: 0.0005,
  handling_fee_rate: 0.0000341,
  regulatory_fee_rate: 0.00002,
  transfer_fee_rate: 0.00001,
  slippage_bps: 1,
  volume_participation: 0.2,
  // 滑点模型：fixed=固定 slippage（bps，旧行为）/ impact=平方根冲击成本模型（随成交量变化）。
  // 必须登记在 fallbackConfig 里，否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值。
  slippage_model: 'fixed',
  // 冲击成本系数 k（>=0，默认 1.0）：impact 模式下 rate = k × √(本笔量/当日成交量)。
  impact_coefficient: 1.0,
  t_target_net_spread: 0.03,
  t_exit_cutoff: '14:50',
  // 硬截止的截止日：T+0 = 建仓当日到点强平 / T+1 = 次日尾盘（默认）。
  // 同样必须登记在 fallbackConfig，否则「带入回测」会丢掉报告快照里的截止日。
  t_exit_cutoff_day: 'T+1',
  max_holding_days: 22,
  // 超期未 arm 处理模式：unarmed_clear=持有 N 日未 arm 即清（默认硬二元）/
  // tp_override=超期后止盈阈值降为 holding_tp_override。必须登记在 fallbackConfig，
  // 否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值（永远回落默认）。
  max_holding_mode: 'unarmed_clear',
  holding_tp_override: 0.03,
  // 价格轨/账户轨止盈阈值：浮盈达到该幅度即触发清仓（默认 15%），也是超期降阈的基准值。
  // 必须登记在 fallbackConfig 里，否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值。
  price_take_profit: 0.15,
  account_take_profit: 0.15,
  // 硬性最大持仓天数：持有 ≥N 个交易日后无条件强平（0 = 不限/关闭）。
  force_exit_holding_days: 0,
  // 硬止损：持仓价格收益 ≤ 该线立即清仓（0 = 关闭，负值 = 止损比例）。
  stop_loss_pct: 0,
  // 止损模式：fixed=固定止损 / atr=ATR 自适应（高波动股给更宽止损）。须登记在 fallbackConfig。
  stop_loss_mode: 'fixed',
  stop_loss_atr_mult: 2.0,
  stop_loss_atr_floor: 0.10,
  stop_loss_atr_cap: 0.25,
  // 加仓按档位先松后紧：A3 浮亏信号逐档加严（档1 最松 → 档4 最严，缩量收紧）。
  add_tier_strict: true,
  // 16 笔加仓模式（v3.19）：必须登记在 fallbackConfig，否则「带入回测」时被 mergeKnown 丢弃。
  installment_pattern: 'tier_increasing',
  // 深跌幅当日做T：日内跌幅 ≥ 该值绕过底仓笔数门槛（大于 0 即可，不强制 ≥10%；0 = 关闭）。
  t_deep_drop_pct: 0.10,
  // 做T准入四阈值：最小振幅 / 换手率区间 / 最小期望净利（振幅扣掉一次往返成本后）。
  t_min_amplitude: 0.04,
  t_min_turnover: 0.03,
  t_max_turnover: 0.12,
  t_min_expected_net_spread: 0.03,
  // 做T底仓笔数门槛：累计底仓（sequence_index）达到该笔数才允许做T准入（默认 1 = 首笔建仓后即可）。
  t_min_base_entries: 1,
  // 做T每日次数上限：一个交易日内最多允许的做T完整回合数（默认 1 = 旧行为每日一次）。
  t_daily_count: 1,
  // 逆T（先卖后买）：默认关闭；开启后高位高抛一笔、价格回补到位再买回。
  // 必须登记在 fallbackConfig，否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值。
  enable_reverse_t: false,
  reverse_t_target_net_spread: 0.012,
  reverse_t_stop_loss_pct: -0.015,
  reverse_t_exit_cutoff: '14:50',
  reverse_t_entry_start: null,
  reverse_t_rally_pct: 0.02,
  reverse_t_daily_count: 1,
  reverse_t_max_gap_ratio: 0.5,
  reverse_t_daily_loss_cap: null,
  // 实时重筛：清仓后重筛叠加实时快照 + 实时重判 L1（默认开；关 = 回退纯 T-1 日线）。
  realtime_rescreen: true,
  // 止损/时间止损当日不重入（同一标的当日止损平仓后不在同一交易日重选回来）。
  block_same_day_stop_reentry: true,
  // 盘中 L3 当日成交额口径：avg_only=只判 20 日均额 / prorate_after_tail=14:30 后按进度折算。
  l3_intraday_mode: 'prorate_after_tail',
  // 指数 beta 腿默认开启（需求：空仓期默认用创业板 ETF 承接 beta，可手动关闭）。
  etf_beta_enabled: true,
  // beta 腿与个股「并存」（不互斥）：必须登记在 fallbackConfig 里，否则 mergeKnown
  // 只拷贝 base 已有的键，「带入回测」时报告快照里的 etf_beta_coexist 会被静默丢弃，
  // 开关永远回退到默认 false（bug：ETF 与个股并存配置带入不生效）。
  etf_beta_coexist: false,
  etf_symbol: 'sz.159915',
  etf_position_pct: 0.2,
  etf_entry_ma_days: 60,
  etf_exit_ma_days: 20,
  etf_hard_stop_pct: 0.06,
  // 入场保护（回测默认开启，可置 0 关闭）：不追高 8% + 清仓后冷却 5 个交易日。
  etf_entry_max_deviation: 0.08,
  etf_reentry_cooldown_days: 5,
  // 入场是否额外要求「同时站上出场均线」（默认开 = 防 T+1 隔日空转）。登记进 fallbackConfig，
  // 否则 mergeKnown 只拷 base 已有键，「带入回测」时报告快照里该开关会被静默丢弃（同 etf_beta_coexist 的坑）。
  etf_entry_require_exit_ma: true,
  // 持仓期再平衡补仓（默认关，保持旧行为）与个股买入抽血开关（默认开，保持旧行为）：
  // 必须登记在 fallbackConfig，否则「带入回测」时会被 mergeKnown 静默丢弃。
  etf_rebalance_enabled: false,
  etf_rebalance_tolerance_pct: 0.05,
  etf_funding_sell_enabled: true,
  // 补位 ETF（cash_parking）：默认关闭；必须登记在 fallbackConfig，否则「带入回测」时
  // mergeKnown 会把报告快照里的字段静默丢弃（同 etf_beta_coexist 的坑）。
  etf_defensive_enabled: false,
  etf_defensive_exit_ma_days: 20,
  etf_defensive_exit_ma_enabled: true,
  etf_defensive_hard_stop_pct: 0.06,
  etf_defensive_hard_stop_enabled: true,
  etf_defensive_symbols: [],
  etf_defensive_budget_pct: 0.4,
  // 盈利提现：把已落袋盈利从账户现金中取出（真实资金离场）。默认关闭。
  withdraw_mode: 'none',
  withdraw_method: 'ratio',
  withdraw_ratio: 0.2,
  withdraw_fixed_amount: 5000,
  withdraw_skip_when_no_profit: true,
  // Armed 量价背离缩量项口径：annualized=线性年化（默认）/debiased=实测去偏/cumulative=旧口径（回滚）。
  risk_volume_caliber: 'annualized',
  // 缩量阈值：折算后的当日量能低于「前 5 日全天均量 × 本比例」即视为缩量（0~1 小数）。
  risk_volume_ratio: 0.8,
  // 16 笔金额的规模口径：fixed=绝对金额（默认，向后兼容）/
  // equity=按「当前权益/初始本金」等比缩放（不含已提现），避免账户增长后相对仓位被稀释。
  // 必须登记在 fallbackConfig 里，否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值。
  installment_scale_mode: 'fixed',
  installment_scale_floor: 0.5,
  max_stock_position_amount: 0,
  // 闲置资金逆回购（每日盘后结算）：空仓/未占用现金每日模拟国债逆回购收益。
  // 默认关闭（与后端 domain.py 一致）；必须登记在 fallbackConfig 里，
  // 否则 mergeKnown 在「带入回测」时会静默丢弃报告快照里的值。
  idle_cash_repo_enabled: false,
  // 逆回购年化收益率下限/上限（小数，0.010 = 1.00%）。校验：0 <= min <= max <= 0.1。
  repo_yield_min: 0.010,
  repo_yield_max: 0.015,
  // 方案A 两段式止盈：达标转 trailing（激活点复用后端 price_take_profit=15%）。
  // 必须登记在 fallbackConfig，否则「带入回测」会静默丢弃报告快照里的值。
  trailing_take_profit_enabled: false,
  trailing_drawdown_pct: 0.06,
  // ATR 自适应（实验 M5）：默认开启，阈值 = clamp(回撤清仓, 2×ATR/价格, 回撤上限)。
  // 同样必须登记在 fallbackConfig（与后端 domain.py 默认值一致）。
  trailing_atr_adaptive: true,
  trailing_atr_cap: 0.15,

  // ---- 以下字段前端不暴露 UI（高级/内部参数），但必须登记在 fallbackConfig ----
  // 否则 mergeKnown 的「只拷 base 已有键」会把报告快照/预设里的这些值静默丢弃，
  // 导致「带入回测」表面同参、实际回落默认值（曾致 deep_loss_threshold/right_drawdown_max_adds
  // 被悄悄改写，同参回测结果 213.6% vs 225.3%）。值必须与后端 StrategyConfig 默认值一致，
  // 由 backend/tests/test_config_field_sync.py 守卫字段集对齐。
  installment_amounts: [100000, 100000, 100000, 100000, 200000, 200000, 200000, 200000, 300000, 300000, 300000, 300000, 400000, 400000, 400000, 400000],
  t_order_amount: 100000,
  limit_pct: 0.2,
  right_drawdown: 0.05,
  min_add_gap_days: 1,
  right_drawdown_max_adds: 3,
  right_drawdown_gap_days: 2,
  oversold_volume_ratio: 0.8,
  a3_require_new_low: true,
  price_armed: 0.1,
  price_disarm: 0.095,
  atr_period: 14,
  divergence_ticks: 3,
  vwap_drawdown: 0.04,
  stop_loss_anchor: 'avg_cost',
  t_entry_start: null,
  deep_loss_threshold: -0.1,
  t_stop_loss_pct: -0.015,
  max_invested_pct: 1.0,
};

/** 回测仅保留漏斗轮动模式（清仓后重跑选股换票）；旧的单标的模式已下线。 */

/** 工作台子视图：run = 运行回测（配置 / 进度），reports = 回测报告（列表 / 详情），
 *  batches = 批次结果（多账户并行横评列表 / 逐账户详情）。 */
type WorkspaceTab = 'run' | 'reports' | 'batches';

/** 后台作业终态：轮询到这些状态即停止。CANCELLED / INTERRUPTED / FAILED 可续跑。 */
const JOB_TERMINAL_STATUSES = ['COMPLETED', 'CANCELLED', 'FAILED', 'INTERRUPTED'];
const JOB_RESUMABLE_STATUSES = ['CANCELLED', 'INTERRUPTED', 'FAILED'];
/** 在途状态：服务端 worker 还挂着（或正在收尾取消），页面重挂后要继续轮询进度。 */
const JOB_ACTIVE_STATUSES = ['RUNNING', 'CANCELLING'];
/** 多账户并行回测：最多 5 个账户，每个账户默认 400 万、取第一名（与单账户行为一致）。 */
const MAX_ACCOUNTS = 5;
/** 实验名称默认值：同时作为第一个账户名的默认值，保证初始/重置时两者天然同步。 */
const DEFAULT_EXPERIMENT_NAME = '分层双账本策略回测';
const DEFAULT_ACCOUNTS: BacktestAccountConfig[] = [
  { name: DEFAULT_EXPERIMENT_NAME, initial_cash: 4_000_000, pick_index: 1 },
];

/** 归一化账户配置：名称补默认、资金为正数、名次为 ≥1 的整数；截断到 1–5 个。 */
const normalizeAccounts = (raw?: BacktestAccountConfig[] | null): BacktestAccountConfig[] => {
  const list = (Array.isArray(raw) ? raw : []).slice(0, MAX_ACCOUNTS);
  const accounts = list.map((item, index) => ({
    name: String(item?.name ?? '').trim() || `账户${index + 1}`,
    initial_cash: Number.isFinite(Number(item?.initial_cash)) && Number(item?.initial_cash) > 0
      ? Number(item.initial_cash) : 4_000_000,
    pick_index: Number.isInteger(Number(item?.pick_index)) && Number(item?.pick_index) >= 1
      ? Number(item.pick_index) : 1,
  }));
  return accounts.length > 0 ? accounts : DEFAULT_ACCOUNTS.map((account) => ({ ...account }));
};

/** 新增账户的默认名称：沿用第一个账户名称作为前缀 + 序号（如第一个为 xxx，则第二个 xxx2、第三个 xxx3）。
 *  默认「账户1」这类带尾号的名称先剥掉尾部数字再拼序号，避免加出「账户12」；首个名称为空时兜底「账户」。 */
const nextAccountName = (accounts: BacktestAccountConfig[]): string => {
  const base = ((accounts[0]?.name ?? '').trim().replace(/\d+$/, '')) || '账户';
  return `${base}${accounts.length + 1}`;
};

/** 「放弃」过的作业 id 落 sessionStorage：刷新后不再重新弹面板（内存 ref 刷新即丢）。 */
const DISMISSED_JOBS_KEY = 'layerlab.dismissedBacktestJobs';

const readDismissedJobs = (): Set<string> => {
  try {
    const raw = sessionStorage.getItem(DISMISSED_JOBS_KEY);
    return new Set(raw ? (JSON.parse(raw) as string[]) : []);
  } catch { return new Set(); }
};

const rememberDismissedJob = (jobId: string) => {
  const dismissed = readDismissedJobs();
  dismissed.add(jobId);
  try { sessionStorage.setItem(DISMISSED_JOBS_KEY, JSON.stringify([...dismissed])); } catch { /* 存储不可用时忽略 */ }
};

/** 漏斗轮动回测默认选股阈值；比率字段为小数，界面百分比换算在 ScreenerConfigPanel 内完成。 */
const fallbackScreener: ScreenerConfig = {
  boards: ['创业板', '科创板'],
  chg20_max: -0.15,
  week52_drawdown: 0.3,
  l1_above_ma20: false,
  l1_stabilize_days: 0,
  l1_min_rebound: null,
  day_change_max: 0.05,
  min_amount: 5e8,
  min_avg_amount_20d: 5e8,
  min_listing_sessions: 6,
  exclude_st: true,
  exclude_delisting: true,
  exclude_unprofitable_u: true,
  enable_fundamental_veto: false,
  max_deep_checks: 10,
  blacklist: [],
};

/** 草稿/报告配置合并：只覆盖表单已有的键（null 也保留，如「超期降阈天数清空=关闭」）。 */
const mergeKnown = <T extends object>(base: T, saved?: Partial<T> | null): T => {
  if (!saved) return base;
  const source = saved as Record<string, unknown>;
  const next = { ...base } as Record<string, unknown>;
  Object.keys(base).forEach((key) => {
    if (key in source && source[key] !== undefined) next[key] = source[key];
  });
  return next as T;
};

const ISO_DATE = /^\d{4}-\d{2}-\d{2}/;

/** 日期字符串（YYYY-MM-DD）前推 N 年；非法输入返回空串（用于手工选股自动填入回测区间）。 */
const shiftYears = (date: string, years: number): string => {
  if (!ISO_DATE.test(date)) return '';
  const [year, month, day] = date.slice(0, 10).split('-').map(Number);
  if (!year || !month || !day) return '';
  const target = new Date(Date.UTC(year + years, month - 1, day));
  if (Number.isNaN(target.getTime())) return '';
  return target.toISOString().slice(0, 10);
};

/** 今天（YYYY-MM-DD，本地时区口径，避免 UTC 偏移把「今天」算成昨天）。 */
const todayISO = (): string => {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
};

/** 随机选股默认板块池：创业板 + 科创板全选（可多选，至少一个）。 */
const DEFAULT_RANDOM_BOARDS: string[] = [...RANDOM_BOARD_OPTIONS];

/** 报告里的手工大盘门字段兼容对象（policy/enabled）与旧字符串两种形状。 */
const indexGateFromReport = (raw: ManualReportDataInfo['index_gate'] | undefined): BacktestIndexGate => {
  if (!raw) return 'auto';
  if (typeof raw === 'string') return raw === 'off' ? 'off' : 'auto';
  return raw.policy === 'off' || raw.enabled === false ? 'off' : 'auto';
};

/** 配置预设命名弹窗的三种用途：保存当前表单 / 改名 / 从报告生成。 */
type PresetDialogState = {
  kind: 'create' | 'rename' | 'report';
  presetId?: string;
  reportId?: string;
  title: string;
  description?: string;
  initialName: string;
  submitLabel?: string;
};

/** 月度最大回撤按「负号 + 百分比」展示；0 不加负号。 */
const drawdownLabel = (value: number): string => (value > 0 ? `-${percent(value)}` : percent(0));

/** 图表 X 轴月份压缩为 YY-MM（2026-01 → 26-01），满轴时避免标签相互挤压。 */
const shortMonth = (month: string): string => month.slice(2);

/** 空仓瓶颈层 → 可读标签（与后端 rotation_trail.funnel_bottleneck 口径对应）。 */
const trailBottleneckLabel: Record<string, string> = {
  L1: 'L1 超跌',
  L2: 'L2 否决',
  L3: 'L3 容量',
  L4: 'L4 深筛',
  unknown: '未知阶段',
};

/** 空仓区间行的原因文案：L0 关门 / 无候选（卡在哪一层）。 */
const trailWaitReason = (item: RotationTrailItem): string => {
  if (item.reason === 'gate_closed') return 'L0 大盘门关闭';
  const stage = item.bottleneck ? trailBottleneckLabel[item.bottleneck] ?? item.bottleneck : '漏斗';
  return `无候选（${stage}后为空）`;
};

/** 把回测详情/列表同步进 URL hash：详情 #/backtest/<id>，列表 #/backtest。
 *  目标与当前一致时不写，避免触发多余的 hashchange（防 App.tsx 重设 reportId prop 造成死循环）。 */
const setBacktestHash = (reportId?: string) => {
  const target = reportId ? `#/backtest/${encodeURIComponent(reportId)}` : '#/backtest';
  if (window.location.hash !== target) window.location.hash = target;
};

/** 把批次结果同步进 URL hash：横评 #/backtest/batch/<jobId>，批次内单报告 #/backtest/batch/<jobId>/report/<reportId>。
 *  目标与当前一致时不写，避免触发多余的 hashchange（防 App.tsx 重设 prop 造成死循环）。 */
const setBatchHash = (jobId?: string, reportId?: string) => {
  const target = jobId
    ? `#/backtest/batch/${encodeURIComponent(jobId)}${reportId ? `/report/${encodeURIComponent(reportId)}` : ''}`
    : '#/backtest';
  if (window.location.hash !== target) window.location.hash = target;
};

/** 读取当前 hash 里的报告 id 段（#/backtest/<id> → id），用于区分「浏览器前进/后退」与「组件内点击」。
 *  批次路由（segments[1]==='batch'）里没有报告 id，返回 undefined，避免把 'batch' 误当报告 id。 */
const readBacktestHashId = (): string | undefined => {
  const segments = window.location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
  if (segments[0] !== 'backtest' || segments[1] === 'batch') return undefined;
  return segments[1] ? decodeURIComponent(segments[1]) : undefined;
};

/** 读取当前 hash 里的批次作业 id（#/backtest/batch/<jobId> → jobId），用于「批次内单报告返回批次」。 */
const readBatchHashId = (): string | undefined => {
  const segments = window.location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
  return segments[0] === 'backtest' && segments[1] === 'batch' && segments[2]
    ? decodeURIComponent(segments[2]) : undefined;
};

/** 加仓模式 → 收起态摘要短标签（与 InstallmentPatternPicker 四选一一致）。 */
const installmentPatternLabel: Record<string, string> = {
  tier_increasing: '少到多',
  tier_decreasing: '多到少',
  tier_flat: '平均加仓',
  uniform: '全档统一',
};

/** 分组图标：从注册表取对应 Lucide 图标（id 含连字符，不能直接写成 JSX 成员表达式）。 */
function SectionIcon({ id }: { id: SectionId }) {
  const Icon = SECTION_META[id].icon;
  return <Icon className="size-4" />;
}

export default function BacktestPage({ initialReportId, initialBatchJobId }: { initialReportId?: string; initialBatchJobId?: string } = {}) {
  const [config, setConfig] = useState<StrategyConfig>(fallbackConfig);
  // 参数分组折叠态：按规范 §4 由 useSectionState 托管（localStorage 持久化，scope=backtest）。
  const sections = useSectionState('backtest', BACKTEST_SECTIONS);
  const [fees, setFees] = useState<FeeConfig>(defaultFeeConfig);
  const [name, setName] = useState(DEFAULT_EXPERIMENT_NAME);
  const [initialCash, setInitialCash] = useState(4000000);
  // 多账户并行：1–5 个账户，各自初始资金（默认 400 万）与选股名次（1=取第一名）
  const [accounts, setAccounts] = useState<BacktestAccountConfig[]>(DEFAULT_ACCOUNTS);
  const [batchResult, setBatchResult] = useState<BacktestBatchSummary | null>(null);
  const [batchLoading, setBatchLoading] = useState(false);
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [applying, setApplying] = useState(false);
  const [report, setReport] = useState<Report | null>(null);
  // 当前报告的滚动 N 年收益序列（TWR）：详情面板按需加载，列表列只给末点。
  const [rolling3y, setRolling3y] = useState<Rolling3yResponse | null>(null);
  const [rolling3yLoading, setRolling3yLoading] = useState(false);
  const [error, setError] = useState('');
  const [pendingDelete, setPendingDelete] = useState<{ id: string; name: string } | null>(null);
  // 批次删除确认态：记录待删批次的作业 id / 名称 / 账户数，供 ConfirmDialog 文案与提交用。
  const [pendingBatchDelete, setPendingBatchDelete] = useState<{ jobId: string; name: string; count: number } | null>(null);
  const [deletingBatchId, setDeletingBatchId] = useState<string | null>(null);
  // 当前打开（横评中）的批次作业 id：删的是当前打开批次时，确认后要关掉横评回列表。
  const [openBatchJobId, setOpenBatchJobId] = useState<string | null>(null);
  // 后台回测作业：submitting=提交中，jobView=轮询到的最新进度，jobBusy=取消/续跑请求在途。
  // 轮询只由 jobView 驱动（jobId 存进 ref 避免闭包过期），卸载时清 interval，导航离开后服务端仍继续跑。
  const [submitting, setSubmitting] = useState(false);
  const [jobView, setJobView] = useState<BacktestJobView | null>(null);
  const [jobBusy, setJobBusy] = useState(false);
  const jobIdRef = useRef<string | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  // 已加载到 batchResult 的批次作业 id：防止路由回流时重复拉取，刷新后首次进入会拉一次。
  const loadedBatchRef = useRef<string | null>(null);
  // 本会话内已落地为终态的作业 id：重挂载时用它避免把刚「放弃」的已完成作业重新拉起。
  const settledJobIdsRef = useRef<Set<string>>(new Set());
  const [tableTab, setTableTab] = useState<'trades' | 'orders' | 'withdrawals'>('trades');
  const [exporting, setExporting] = useState<'trades' | 'orders' | 'trail' | null>(null);
  const [screener, setScreener] = useState<ScreenerConfig>(fallbackScreener);
  // 换票轨迹后台分页状态：主报告已瘦身不含全量 trail，列表按页拉取；
  // 后端默认把连续同因空仓合并成区间并附带 summary 汇总块。
  const [trailData, setTrailData] = useState<RotationTrailPage | null>(null);
  const [trailPage, setTrailPage] = useState(1);
  const [trailPageSize, setTrailPageSize] = useState(20);
  const [trailLoading, setTrailLoading] = useState(false);
  // 成交明细 / 委托记录 / 已结束轮次 后台分页：主报告只带 *_total，明细按页拉取。
  const [recordData, setRecordData] = useState<RecordsPage<Trade | Order | Round | Withdrawal> | null>(null);
  const [recordPage, setRecordPage] = useState(1);
  const [recordPageSize, setRecordPageSize] = useState(20);
  const [recordLoading, setRecordLoading] = useState(false);
  // 每月盈亏表前端分页：月度数据由后端 metrics.monthly 下发（派生自权益曲线），无需额外请求。
  const [monthPage, setMonthPage] = useState(1);
  const [monthPageSize, setMonthPageSize] = useState(12);
  // 逆回购每日明细弹窗：点某月行打开，按自然月后台分页拉取逐日计提明细。
  const [repoMonth, setRepoMonth] = useState<string | null>(null);
  const [repoData, setRepoData] = useState<Paginated<RepoDaily> | null>(null);
  const [repoPage, setRepoPage] = useState(1);
  const [repoLoading, setRepoLoading] = useState(false);
  // 成交明细筛选：symbolDraft 是输入框即时值（防抖后提交进 tradeFilter），
  // purpose / side 由下拉直接提交；三者都是空串表示「全部」。
  const [symbolDraft, setSymbolDraft] = useState('');
  const [tradeFilter, setTradeFilter] = useState<TradeFilters>(EMPTY_TRADE_FILTERS);
  const tradeFilterOn = tradeFilterActive(tradeFilter);
  // 轮次下拉的轮次 id 列表：新报告主报告已瘦身（rounds=[]），成交明细 tab 下按需
  // 从 /records/rounds 分页端点回退拉取填充；旧报告自带 rounds 时直接用报告内的，不用此列表。
  const [roundList, setRoundList] = useState<string[]>([]);
  // 工作台视图：运行回测 / 回测报告。报告列表走后台分页 + 服务端搜索，列表项只含轻量摘要。
  const [workspaceTab, setWorkspaceTab] = useState<WorkspaceTab>('run');
  const [viewingReport, setViewingReport] = useState(false);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportList, setReportList] = useState<Paginated<BacktestSummary> | null>(null);
  const [reportPage, setReportPage] = useState(1);
  const [reportPageSize, setReportPageSize] = useState(20);
  const [reportSearch, setReportSearch] = useState('');
  const [reportQuery, setReportQuery] = useState('');
  const [reportListLoading, setReportListLoading] = useState(false);
  const [reportListVersion, setReportListVersion] = useState(0);
  // 「用户当前是否正停在报告详情看某份报告」的实时镜像。settleJob 由轮询 interval 的闭包调用，
  // 直接读 workspaceTab/viewingReport/report state 会拿到建 interval 时的过期快照，故用 ref 同步。
  // 用途：后台新回测完成时，不抢占用户正在看的旧报告详情，只刷新列表 + toast 提示。
  const viewStateRef = useRef({ tab: workspaceTab, viewing: viewingReport, reportId: (report?.id ?? null) as string | null });
  useEffect(() => {
    viewStateRef.current = { tab: workspaceTab, viewing: viewingReport, reportId: report?.id ?? null };
  }, [workspaceTab, viewingReport, report?.id]);
  // 批次结果列表（报告页入口）：已完成的多账户作业，点行进批次横评。
  const [batchList, setBatchList] = useState<BacktestJobView[]>([]);
  const [batchListLoading, setBatchListLoading] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  // 报告批量删除：当前页选中集合（跨页/搜索/刷新时清空，避免误删）+ 批量删除确认态。
  const [reportSelection, setReportSelection] = useState<Set<string>>(new Set());
  const [confirmReportBatchDelete, setConfirmReportBatchDelete] = useState(false);
  const [batchDeletingReports, setBatchDeletingReports] = useState(false);
  // 报告重命名：内联编辑态（编辑中标志 + 草稿值 + 提交中标志）。
  const [renamingReport, setRenamingReport] = useState(false);
  const [renameValue, setRenameValue] = useState('');
  const [renaming, setRenaming] = useState(false);
  // ---------- 回测模式：自动选股（漏斗轮动）/ 手工选股（固定标的 / 随机选股） ----------
  // manual=手工固定标的；random=手工随机选股（子模式，共用日期/资金/配置/大盘门）。
  const [backtestMode, setBacktestMode] = useState<'funnel' | 'manual' | 'random'>('funnel');
  // 手工选股内的取票方式（顶层切回漏斗再切回来时恢复上次子模式）。
  const manualPickModeRef = useRef<'manual' | 'random'>('manual');
  // 手工选股：输入框里的 6 位代码（提交/请求用 6 位，回测 payload 用 profile.symbol 标准代码）。
  const [manualSymbol, setManualSymbol] = useState('');
  // 随机选股：板块池（创业板 / 科创板，至少一个）+ 可选随机种子（'' = 后端自动派生种子）。
  const [randomBoards, setRandomBoards] = useState<string[]>(DEFAULT_RANDOM_BOARDS);
  const [randomSeed, setRandomSeed] = useState<number | ''>('');
  const [indexGate, setIndexGate] = useState<BacktestIndexGate>('auto');
  // 手工族（固定标的 / 随机选股）共用日期、资金、配置与大盘门等行为。
  const isManualFamily = backtestMode !== 'funnel';
  const pickMode: 'symbol' | 'random' = backtestMode === 'random' ? 'random' : 'symbol';
  // 日期是否由个股数据区间自动填入（用户手改后置 false，仅用于灰字提示）。
  const [datesAutoFilled, setDatesAutoFilled] = useState(false);
  // ---------- 回测配置预设（config + fees + screener 三件套） ----------
  const [presets, setPresets] = useState<BacktestConfigPreset[]>([]);
  const [presetsLoading, setPresetsLoading] = useState(false);
  const [presetsError, setPresetsError] = useState('');
  const [presetsMax, setPresetsMax] = useState<number | undefined>(undefined);
  const [selectedPresetId, setSelectedPresetId] = useState('');
  const [presetDialog, setPresetDialog] = useState<PresetDialogState | null>(null);
  const [presetBusy, setPresetBusy] = useState(false);
  const [presetDialogError, setPresetDialogError] = useState('');
  const [importDialogOpen, setImportDialogOpen] = useState(false);
  const [importBusy, setImportBusy] = useState(false);
  const [importError, setImportError] = useState('');
  const [pendingPresetDelete, setPendingPresetDelete] = useState<BacktestConfigPreset | null>(null);
  const [deletingPreset, setDeletingPreset] = useState(false);
  // 回测表单草稿：服务端持久化，改完自动保存，进入页面优先恢复（不再被默认值重置）。
  const [draftStatus, setDraftStatus] = useState<'idle' | 'saving' | 'saved' | 'invalid' | 'error'>('idle');
  const [draftError, setDraftError] = useState('');
  const [resettingDraft, setResettingDraft] = useState(false);
  const draftHydratedRef = useRef(false);
  const lastSavedDraftRef = useRef('');
  // 前端预校验：约束与后端 StrategyConfig.__post_init__ 同口径，结果直接显示在字段下方（tips），
  // 存在问题时暂停自动保存并阻止运行/应用，避免每敲一次输入就吃一个 400。
  const configIssues = useMemo(() => validateStrategyConfig(config), [config]);
  const configInvalid = Object.keys(configIssues).length > 0;
  const firstConfigIssueField = (Object.keys(configIssues)[0] ?? undefined) as keyof StrategyConfig | undefined;
  const firstConfigIssue = firstConfigIssueField ? (configIssues[firstConfigIssueField] ?? '') : '';
  const firstConfigIssueText = firstConfigIssueField ? describeConfigIssue(firstConfigIssueField, firstConfigIssue) : '';
  // 字段下方红字在长表单里容易被忽略：出现/变化时再弹一次 toast（同一错误只弹一次）。
  const lastIssueToastRef = useRef('');
  useEffect(() => {
    if (!firstConfigIssueField) { lastIssueToastRef.current = ''; return; }
    const key = `${firstConfigIssueField}|${firstConfigIssue}`;
    if (key === lastIssueToastRef.current) return;
    lastIssueToastRef.current = key;
    toast.error(firstConfigIssueText, { duration: 5000 });
  }, [firstConfigIssueField, firstConfigIssue, firstConfigIssueText]);

  /** 分组错误计数：SECTION_META[id].fields 中命中 configIssues 的字段数（规范 §3.3 第 3 条）。 */
  const sectionErrorCount = (id: SectionId): number =>
    SECTION_META[id].fields.filter((field) => field in configIssues).length;

  /** 提交校验失败：展开所有出错分组，并滚动到首个错误字段（规范 §3.3 第 5 条）。 */
  const expandIssuesAndScroll = () => {
    const fields = Object.keys(configIssues) as (keyof StrategyConfig)[];
    const errorSections = Array.from(new Set(
      fields.map((field) => sectionOfField[field]).filter((id): id is SectionId => Boolean(id)),
    ));
    if (errorSections.length > 0) sections.expand(errorSections);
    const field = firstConfigIssueField;
    if (!field) return;
    const message = configIssues[field] ?? '';
    const sectionId = sectionOfField[field];
    const scrollToIssue = (attempt: number) => {
      const scope = sectionId ? document.getElementById(`param-section-${sectionId}`) : null;
      if (!scope) return;
      const errorEls = Array.from(scope.querySelectorAll<HTMLElement>('small.text-destructive'));
      // Field 的错误 red 字带 title=原始错误文案：优先命中首个出错字段所在的红字，否则取该组第一条红字。
      const target = errorEls.find((el) => el.getAttribute('title') === message) ?? errorEls[0];
      if (!target && attempt < 4) {
        window.setTimeout(() => scrollToIssue(attempt + 1), 60);
        return;
      }
      (target ?? scope).scrollIntoView({ block: 'center' });
    };
    // 展开是异步渲染：等一帧让收起的内容挂载后再定位错误字段。
    window.requestAnimationFrame(() => scrollToIssue(0));
  };

  // ---------- 手工选股：代码 → 个股资料（名称 / 板块 / 区间 / 可回测性） ----------
  // 只在手工模式下请求；输入过程不发请求，失焦 / Enter 提交的 6 位代码才拉。
  const {
    profile: symbolProfile,
    loading: symbolProfileLoading,
    error: symbolProfileError,
    revalidate: revalidateSymbolProfile,
  } = useSymbolProfile(backtestMode === 'manual' ? manualSymbol : '', { startDate, endDate });

  // profile 就绪且起止日期为空时自动填入：end=min(last_date, 今天)，start=end 前推 3 年且不早于 first_date。
  // 只在「日期为空」时填（首次进手工模式 / 草稿没带日期）。换票保留用户已选区间，不重置。
  useEffect(() => {
    if (backtestMode !== 'manual') return;
    if (!symbolProfile?.first_date || !symbolProfile.last_date) return;
    // 竞态守卫：资料必须属于当前输入的代码（换票后旧 profile 还没被清掉的那一帧不能用于填日期）。
    const profileCode = cleanSymbolInput(symbolProfile.code || symbolProfile.symbol);
    if (!profileCode || profileCode !== cleanSymbolInput(manualSymbol)) return;
    if (startDate || endDate) return;
    const firstDate = String(symbolProfile.first_date).slice(0, 10);
    const lastDate = String(symbolProfile.last_date).slice(0, 10);
    const end = lastDate < todayISO() ? lastDate : todayISO();
    const threeYearsAgo = shiftYears(end, -3);
    const start = threeYearsAgo && threeYearsAgo > firstDate ? threeYearsAgo : firstDate;
    setStartDate(start);
    setEndDate(end);
    setDatesAutoFilled(true);
  }, [backtestMode, symbolProfile, startDate, endDate, manualSymbol]);

  /** 手工选股换票：只换标的，保留用户已选的起止日期（新票数据区间不重叠时由提交校验提示）。 */
  const changeManualSymbol = (code: string) => {
    setManualSymbol(code);
  };

  // 随机选股没有个股档案可参考：只在起止日期为空时填入默认区间（end=今天，start=前推 3 年）。
  // 换子模式 / 换板块不重置用户已选日期（与固定标的的「换票保留日期」约定一致）。
  useEffect(() => {
    if (backtestMode !== 'random') return;
    if (startDate || endDate) return;
    const end = todayISO();
    setStartDate(shiftYears(end, -3));
    setEndDate(end);
    setDatesAutoFilled(true);
  }, [backtestMode, startDate, endDate]);

  // 记录手工子模式，供顶层「自动选股 ⇄ 手工选股」切回时恢复上次的取票方式。
  useEffect(() => {
    if (backtestMode !== 'funnel') manualPickModeRef.current = backtestMode;
  }, [backtestMode]);

  /** 手工模式内切换取票方式（固定标的 / 随机选股）：只切换取票来源，保留已选日期及其它表单。 */
  const switchManualPickMode = (mode: string) => {
    if (jobActive) return;
    const next: 'manual' | 'random' = mode === 'random' ? 'random' : 'manual';
    if (next === backtestMode) return;
    setBacktestMode(next);
    setError('');
    // 日期保留不动，只清掉「自动填入」提示（不同取票方式的自动填来源不同，避免提示文案误导）。
    setDatesAutoFilled(false);
  };

  /** 切换自动选股 / 手工选股（作业在途时禁用，避免中途改变回测语义）。 */
  const switchBacktestMode = (mode: string) => {
    if (jobActive) return;
    setError('');
    if (mode === 'manual') {
      // 顶层切到手工：恢复上次的手工子模式（默认固定标的）；已在手工模式时由卡内 Segmented 切换。
      if (isManualFamily) return;
      const next = manualPickModeRef.current;
      setBacktestMode(next);
      return;
    }
    if (backtestMode === 'funnel') return;
    setBacktestMode('funnel');
  };

  // ---------- 回测配置预设：加载 / 应用 / 保存 / 改名 / 删除 / 从报告生成 ----------
  const selectedPreset = presets.find((item) => item.id === selectedPresetId) ?? null;
  // 选中预设后又改了参数 → 提示「不会自动写回预设，可另存为新配置」。签名口径见 lib/configPreset.ts。
  const presetDirty = useMemo(() => isPresetDirty({
    preset: selectedPreset,
    bases: { config: fallbackConfig, screener: fallbackScreener },
    current: { config, fees, screener },
  }), [selectedPreset, config, fees, screener]);

  const loadPresets = async (): Promise<BacktestConfigPresetList | null> => {
    setPresetsLoading(true);
    setPresetsError('');
    try {
      const data = await api.configPresets();
      const items = Array.isArray(data.items) ? data.items : [];
      setPresets(items);
      setPresetsMax(data.max_presets);
      setSelectedPresetId((current) => (current && !items.some((item) => item.id === current) ? '' : current));
      return data;
    } catch (cause) {
      setPresetsError(cause instanceof Error ? cause.message : '回测配置预设读取失败。');
      return null;
    } finally {
      setPresetsLoading(false);
    }
  };

  useEffect(() => { void loadPresets(); }, []);

  /** 选中预设：只覆盖 {config, fees, screener}，不动日期 / 资金 / 账户 / 实验名。 */
  const selectPreset = (id: string) => {
    setSelectedPresetId(id);
    if (!id) return;
    const preset = presets.find((item) => item.id === id);
    if (!preset) return;
    const applied = applyPresetToForm(preset, { config: fallbackConfig, screener: fallbackScreener });
    setConfig({ ...applied.config, ...feeConfigToStrategyPatch(applied.fees) });
    setFees(applied.fees);
    setScreener(applied.screener);
  };

  /** 打开「保存当前为配置 / 另存为新配置」命名弹窗。 */
  const openSavePreset = () => {
    setPresetDialogError('');
    setPresetDialog({
      kind: 'create',
      title: selectedPresetId ? '另存为新配置' : '保存当前配置为预设',
      description: '保存策略参数 + 费率 + 选股阈值；不会改动回测日期、初始资金与实验名称。',
      initialName: selectedPreset ? `${selectedPreset.name} 副本` : (name.trim() || '回测配置'),
      submitLabel: '保存配置',
    });
  };

  /** 打开改名字弹窗（仅选中预设时可用，改名只动预设本身）。 */
  const openRenamePreset = () => {
    if (!selectedPreset) return;
    setPresetDialogError('');
    setPresetDialog({
      kind: 'rename',
      presetId: selectedPreset.id,
      title: '重命名配置预设',
      description: '只修改预设名称，不改变当前表单参数。',
      initialName: selectedPreset.name,
      submitLabel: '保存名称',
    });
  };

  /** 从报告带入：先弹报告选择，选中后由后端从报告快照生成预设。 */
  const importPresetFromReport = async (reportId: string, reportName: string) => {
    setImportBusy(true);
    setImportError('');
    try {
      const created = await api.configPresetFromReport({ report_id: reportId, name: reportName || undefined });
      const data = await loadPresets();
      const match = data?.items.find((item) => item.id === created?.id)
        ?? data?.items.filter((item) => item.name === (created?.name ?? reportName)).slice(-1)[0];
      if (match) selectPreset(match.id);
      setImportDialogOpen(false);
      toast.success(`已从报告「${reportName || reportId}」生成配置预设。`);
    } catch (cause) {
      setImportError(cause instanceof Error ? cause.message : '从报告生成配置失败。');
    } finally {
      setImportBusy(false);
    }
  };

  /** 提交命名弹窗：新建 / 改名 / 从报告生成三态共用；409 重名等错误留在弹窗内展示。 */
  const submitPresetDialog = async (presetName: string) => {
    if (!presetDialog) return;
    setPresetBusy(true);
    setPresetDialogError('');
    try {
      if (presetDialog.kind === 'create') {
        const created = await api.createConfigPreset(buildPresetPayload({ name: presetName, config, fees, screener }));
        const data = await loadPresets();
        const match = data?.items.find((item) => item.id === created?.id)
          ?? data?.items.filter((item) => item.name === presetName).slice(-1)[0];
        if (match) setSelectedPresetId(match.id);
        toast.success(`已保存配置预设「${presetName}」。`);
      } else if (presetDialog.kind === 'rename' && presetDialog.presetId) {
        const updated = await api.patchConfigPreset(presetDialog.presetId, { name: presetName });
        await loadPresets();
        setSelectedPresetId(updated?.id ?? presetDialog.presetId);
        toast.success('配置预设已重命名。');
      } else if (presetDialog.kind === 'report' && presetDialog.reportId) {
        const created = await api.configPresetFromReport({ report_id: presetDialog.reportId, name: presetName });
        const data = await loadPresets();
        const match = data?.items.find((item) => item.id === created?.id)
          ?? data?.items.filter((item) => item.name === presetName).slice(-1)[0];
        if (match) setSelectedPresetId(match.id);
        toast.success(`已把报告配置保存为预设「${presetName}」。`);
      }
      setPresetDialog(null);
    } catch (cause) {
      // 重名 / 超出上限后端返回 409，detail 原样显示在弹窗内红字，不关闭弹窗方便改名重试。
      setPresetDialogError(cause instanceof Error ? cause.message : '保存配置预设失败。');
    } finally {
      setPresetBusy(false);
    }
  };

  /** 删除选中预设（只动预设，不动表单与草稿）。 */
  const performDeletePreset = async () => {
    const target = pendingPresetDelete;
    if (!target) return;
    setDeletingPreset(true);
    try {
      await api.deleteConfigPreset(target.id);
      await loadPresets();
      setSelectedPresetId('');
      setPendingPresetDelete(null);
      toast.success(`已删除配置预设「${target.name}」。`);
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '删除配置预设失败。';
      setPresetsError(message);
      toast.error(message);
    } finally {
      setDeletingPreset(false);
    }
  };

  /** 报告详情「保存为配置」：打开命名弹窗，确认后由后端从报告快照生成预设。 */
  const openReportPresetDialog = () => {
    if (!report) return;
    setPresetDialogError('');
    setPresetDialog({
      kind: 'report',
      reportId: report.id,
      title: '把报告配置保存为预设',
      description: '从该报告的策略参数 + 费率 + 选股阈值生成配置预设，供之后一键复用。',
      initialName: `${report.name || '回测报告'} 配置`.slice(0, 60),
      submitLabel: '保存为配置',
    });
  };

  const loadInitial = async (resetForm = false) => {
    setLoading(true);
    setError('');
    try {
      const [defaults, draftResponse, presetResponse] = await Promise.all([
        api.strategyDefaults(),
        // 草稿读取失败不阻塞页面：退回服务端默认配置。
        api.backtestConfigDraft().catch(() => ({ draft: null, updated_at: null })),
        // 配置预设列表：失败不阻塞页面（仍可用自定义参数跑回测），错误在配置选择器下方提示。
        api.configPresets().catch(() => null),
      ]);
      if (presetResponse) {
        setPresets(Array.isArray(presetResponse.items) ? presetResponse.items : []);
        setPresetsMax(presetResponse.max_presets);
      }
      // 重挂载时重新挂到仍在跑的后台作业（导航离开后服务端继续跑），避免丢失进度条。
      // 除 RUNNING 外还要重挂「可续跑但没在跑」的作业（刷新前进程重启/取消/失败）：
      // 这类作业不在轮询态，但必须把面板带回来，否则用户刷新后既看不到也续跑不了。
      try {
        const { jobs } = await api.backtestJobList(20);
        const fresh = (jobId: string) => !settledJobIdsRef.current.has(jobId)
          && !readDismissedJobs().has(jobId);
        const active = jobs.find((job) => fresh(job.id) && JOB_ACTIVE_STATUSES.includes(job.status));
        if (active) {
          jobIdRef.current = active.id;
          setJobView(active);
          setRunning(true);
        } else {
          const resumable = jobs.find((job) => fresh(job.id) && JOB_RESUMABLE_STATUSES.includes(job.status));
          if (resumable) {
            jobIdRef.current = resumable.id;
            setJobView(resumable);
            setRunning(false);
          }
        }
      } catch { /* 作业列表不可用时静默忽略，不影响页面初始化 */ }
      const defaultConfig = defaults.config || defaults;
      const draft = resetForm ? null : draftResponse.draft;
      // 超期降阈默认预填 22 天 / 3%（后端默认 None = 关闭，UI 侧给推荐值，可由用户改空关闭）。
      // ETF 入场保护同理：后端 StrategyConfig 默认 0（关闭，保证旧账户/接口调用方行为不变），
      // 回测表单默认预填推荐值 8% / 5 个交易日，用户可改成 0 关闭。
      // 有服务端草稿时，草稿字段覆盖默认值（null 也保留，如清空超期降阈=关闭）。
      const baseConfig: StrategyConfig = {
        ...fallbackConfig,
        ...defaultConfig,
        etf_beta_enabled: defaultConfig.etf_beta_enabled ?? true,
        etf_beta_coexist: defaultConfig.etf_beta_coexist ?? false,
        max_holding_days: defaultConfig.max_holding_days ?? 22,
        max_holding_mode: defaultConfig.max_holding_mode ?? 'unarmed_clear',
        holding_tp_override: defaultConfig.holding_tp_override ?? 0.03,
        etf_entry_max_deviation: defaultConfig.etf_entry_max_deviation || 0.08,
        etf_reentry_cooldown_days: defaultConfig.etf_reentry_cooldown_days || 5,
        etf_entry_require_exit_ma: defaultConfig.etf_entry_require_exit_ma ?? true,
      };
      const baseFees = defaults.fees || strategyToFeeConfig(defaultConfig);
      const restoredFees = draft?.fees ? { ...baseFees, ...draft.fees } : baseFees;
      setConfig({ ...mergeKnown(baseConfig, draft?.config), ...feeConfigToStrategyPatch(restoredFees) });
      setFees(restoredFees);
      setScreener(mergeKnown(fallbackScreener, draft?.screener));
      setInitialCash(
        typeof draft?.initial_cash === 'number' ? draft.initial_cash : (defaults.initial_cash ?? 4_000_000),
      );
      if (draft) {
        // 草稿加载：以实验名称为准强制第一个账户名同步（兼容该功能上线前的旧草稿）。
        const nextName = draft.name !== undefined ? draft.name : name;
        setName(nextName);
        if (draft.start_date && ISO_DATE.test(draft.start_date)) setStartDate(draft.start_date.slice(0, 10));
        if (draft.end_date && ISO_DATE.test(draft.end_date)) setEndDate(draft.end_date.slice(0, 10));
        // 多账户草稿：空数组/缺省都回落到单个默认账户
        setAccounts(normalizeAccounts(draft.accounts).map((a, i) => (i === 0 ? { ...a, name: nextName } : a)));
        // 回测模式 / 手工标的 / 随机池 / 大盘门 / 选中预设：旧草稿没有这些字段时按自动选股恢复。
        const restoredMode: 'funnel' | 'manual' | 'random' =
          draft.mode === 'manual' ? 'manual' : draft.mode === 'random' ? 'random' : 'funnel';
        setBacktestMode(restoredMode);
        manualPickModeRef.current = restoredMode === 'random' ? 'random' : 'manual';
        const restoredSymbol = Array.isArray(draft.symbols) ? draft.symbols[0] : '';
        if (restoredSymbol) setManualSymbol(displaySymbol(restoredSymbol));
        // 随机选股：恢复板块池（只保留合法双创板块，空/非法回落默认全选）与随机种子。
        if (restoredMode === 'random') {
          const restoredBoards = Array.isArray(draft.boards)
            ? draft.boards.filter((board) => (RANDOM_BOARD_OPTIONS as readonly string[]).includes(board))
            : [];
          setRandomBoards(restoredBoards.length > 0 ? restoredBoards : DEFAULT_RANDOM_BOARDS);
          setRandomSeed(typeof draft.random_seed === 'number' ? draft.random_seed : '');
        }
        setIndexGate(draft.index_gate === 'off' ? 'off' : 'auto');
        setDatesAutoFilled(false);
        // 预设 id 只有在列表里仍存在时才恢复（预设可能已被删除）。
        const draftPresetId = draft.preset_id;
        const presetExists = Boolean(draftPresetId && presetResponse?.items?.some((item) => item.id === draftPresetId));
        setSelectedPresetId(presetExists && draftPresetId ? draftPresetId : '');
      } else if (resetForm) {
        // 「恢复默认」：表单字段一并回到出厂状态（删草稿不删预设，预设列表保留）。
        setName(DEFAULT_EXPERIMENT_NAME);
        setStartDate('');
        setEndDate('');
        setAccounts(normalizeAccounts(DEFAULT_ACCOUNTS));
        setBacktestMode('funnel');
        manualPickModeRef.current = 'manual';
        setManualSymbol('');
        setRandomBoards(DEFAULT_RANDOM_BOARDS);
        setRandomSeed('');
        setIndexGate('auto');
        setDatesAutoFilled(false);
        setSelectedPresetId('');
      }
      // 漏斗轮动回测：用后端选股默认阈值打底（失败不阻塞，沿用本地 fallbackScreener）。
      // 有草稿时草稿字段优先级最高，避免异步默认值把用户改过的阈值覆盖掉。
      api.screenerDefaults().then((screenerDefaults) => {
        if (screenerDefaults?.config) {
          setScreener((current) => ({
            ...current,
            ...screenerDefaults.config,
            ...(draft?.screener ?? {}),
            enable_fundamental_veto: false,
          }));
        }
      }).catch(() => undefined);
      // 旧的选股页「带入回测」是为单标的模式准备的，单标的已下线：消费并丢弃一次，避免残留提示。
      sessionStorage.removeItem('layerlab.pendingDatasets');
      // 初始化完成前不自动保存，避免把默认值写回覆盖已有草稿。
      draftHydratedRef.current = true;
      // 报告列表按需在「回测报告」tab 加载，进入页面不再自动拉取最新报告（大 payload 只在打开详情时读取）。
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '初始化失败，请检查后端服务。');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void loadInitial(); }, []);

  // 回测表单草稿自动保存：任何改动 700ms 后把整份表单 PUT 到服务端。
  // 初始金额暂不合法（用户清空重输）时跳过，避免每敲一个字符报一次 422。
  // 前端校验不通过（如做T阈值越界）也不发请求：后端必然 400，改为字段下方 tips + 底部红字提示。
  useEffect(() => {
    if (!draftHydratedRef.current) return;
    if (!Number.isFinite(initialCash) || initialCash <= 0) return;
    const payload: BacktestConfigDraft = {
      mode: backtestMode,
      name: name.trim(),
      initial_cash: initialCash,
      start_date: startDate || null,
      end_date: endDate || null,
      config: stripFeeFields(config),
      fees,
      screener,
      // 手工族（固定标的 / 随机选股）：提交空账户；自动选股保持多账户并行配置。
      accounts: isManualFamily ? [] : normalizeAccounts(accounts),
      symbols: backtestMode === 'manual' && manualSymbol ? [symbolProfile?.symbol || manualSymbol] : [],
      // 随机选股：板块池与可选种子（非随机模式不传这些后端新键，保持旧请求形状）。
      ...(backtestMode === 'random'
        ? {
            boards: randomBoards,
            random_seed: randomSeed !== '' ? Number(randomSeed) : undefined,
          }
        : {}),
      index_gate: indexGate,
      // 首日建仓只对回测有意义；自动选股模式不传该字段（避免给旧后端 draft 模型喂未知键）。
      first_day_entry: isManualFamily ? true : undefined,
      preset_id: selectedPresetId || null,
    };
    const serialized = JSON.stringify(payload);
    // 与已保存内容一致（例如把非法值改回原值）：恢复「已保存」状态并清掉错误。
    if (serialized === lastSavedDraftRef.current) { setDraftStatus('saved'); setDraftError(''); return; }
    if (configInvalid) { setDraftStatus('invalid'); return; }
    setDraftStatus('saving');
    const timer = window.setTimeout(() => {
      api.saveBacktestConfigDraft(payload).then(() => {
        lastSavedDraftRef.current = serialized;
        setDraftStatus('saved');
        setDraftError('');
      }).catch((cause) => {
        setDraftStatus('error');
        // 后端 detail 里就是具体原因（如「t_deep_drop_pct 必须…」），原样透出，
        // 别再只显示一句泛泛的「保存失败」让用户去翻 Network 面板。
        setDraftError(cause instanceof Error ? cause.message : '');
      });
    }, 700);
    return () => window.clearTimeout(timer);
  }, [name, initialCash, startDate, endDate, config, fees, screener, accounts, configInvalid, backtestMode, isManualFamily, manualSymbol, symbolProfile?.symbol, indexGate, selectedPresetId, randomBoards, randomSeed]);

  // 在途作业：RUNNING/CANCELLING 或可续跑（CANCELLED/INTERRUPTED/FAILED）时禁止再起新回测，
  // 避免与服务端单作业互斥冲突；想另起必须先对旧作业做「继续」或「放弃」。
  const jobActive = running || submitting
    || (!!jobView && (JOB_ACTIVE_STATUSES.includes(jobView.status) || JOB_RESUMABLE_STATUSES.includes(jobView.status)));

  const stopPolling = () => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  };

  /** 作业到达终态后的收尾：COMPLETED 拉全量报告并切到报告详情；终态保留在 jobView 供继续/放弃，直到用户处理。
   *  抢视图前先看用户当前是否正停在另一份报告详情：是则只刷新列表 + toast 提示，不打断阅读。 */
  const settleJob = async (view: BacktestJobView) => {
    stopPolling();
    jobIdRef.current = view.id;
    setJobView(view);
    setRunning(false);
    if (view.status === 'COMPLETED') {
      settledJobIdsRef.current.add(view.id);
      // 新报告是最新一份：清空搜索并刷新列表，返回列表时立即可见（无论是否跳转都要做）。
      const refreshList = () => {
        setReportSearch('');
        setReportQuery('');
        setReportPage(1);
        setReportListVersion((current) => current + 1);
      };
      // 实时读取（非闭包快照）：用户正停在报告 tab 的某份详情上 → 不抢占视图。
      const { tab, viewing, reportId } = viewStateRef.current;
      const busyReadingReport = tab === 'reports' && viewing && !!reportId;
      if (view.result?.batch) {
        if (busyReadingReport) {
          // 多账户新作业完成，但用户在看旧报告详情：只刷新列表让批次入口可见，不切到横评。
          refreshList();
          toast.success(`多账户回测「${view.name || '新回测'}」已完成，可到批次结果查看。`);
          return;
        }
        // 多账户作业：job_id 不是报告 id（每账户各有一份报告），切到「批次结果」模块展示横评，
        // 用户从横评里逐账户「查看报告」再进详情。同步进 URL hash，刷新/分享可停留。
        loadedBatchRef.current = view.id; // 已就绪，hash 回流时批次路由 effect 跳过重复拉取
        setBatchResult(view.result);
        setBatchHash(view.id);
        setWorkspaceTab('batches');
        refreshList();
        return;
      }
      try {
        const result = await api.backtest(view.id);
        // 用户正在看另一份报告详情（reportId 与本次完成的不同）：不覆盖、不跳 hash、不切 tab。
        if (busyReadingReport && reportId !== result.id) {
          refreshList();
          toast.success(`回测「${result.name || view.name || '新回测'}」已完成，可到报告列表查看。`);
          return;
        }
        setReport(result);
        setViewingReport(true);
        setWorkspaceTab('reports');
        setTableTab('trades');
        setBacktestHash(result.id); // 新报告详情也映射进 URL，刷新可停留
        refreshList();
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : '回测报告读取失败。');
      }
    }
  };

  /** 提交后台作业并开始轮询进度；409（已有回测在跑）向上抛出，由调用方 setError 呈现。 */
  const startJob = async (jobAccounts: BacktestAccountConfig[] = []) => {
    const defaultName = backtestMode === 'manual'
      ? '手工选股回测'
      : backtestMode === 'random' ? '随机选股回测' : '选股漏斗轮动回测';
    const base = {
      name: name.trim() || defaultName,
      initial_cash: initialCash, start_date: startDate || undefined, end_date: endDate || undefined,
      config: stripFeeFields(config), fees,
    };
    // 自动选股：漏斗轮动 + 多账户并行；手工固定标的：symbols；手工随机选股：boards（不带 symbols）。
    // 手工族（含随机）的 accounts 按契约恒为空数组。
    let payload: BacktestJobRequest;
    if (backtestMode === 'manual') {
      payload = {
        ...base,
        mode: 'manual',
        symbols: [symbolProfile?.symbol || manualSymbol].filter(Boolean),
        index_gate: indexGate,
        first_day_entry: true,
        accounts: [],
      };
    } else if (backtestMode === 'random') {
      payload = {
        ...base,
        mode: 'random',
        boards: randomBoards,
        index_gate: indexGate,
        first_day_entry: true,
        accounts: [],
        // 种子可选：留空则不传，由后端自动派生种子（同参数重跑可复现）；传值则固定该组抽样。
        ...(randomSeed !== '' && Number.isFinite(Number(randomSeed)) ? { random_seed: Number(randomSeed) } : {}),
      };
    } else {
      payload = { ...base, mode: 'funnel', screener, accounts: jobAccounts };
    }
    const { job_id } = await api.runBacktestJob(payload);
    jobIdRef.current = job_id;
    setRunning(true);
    try {
      const view = await api.backtestJobProgress(job_id);
      setJobView(view);
      if (JOB_TERMINAL_STATUSES.includes(view.status)) await settleJob(view);
    } catch (cause) {
      // 进度查询失败不阻断：保留在途状态，交给轮询继续重试。
      setError(cause instanceof Error ? cause.message : '回测进度查询失败。');
    }
  };

  const run = async () => {
    if (configInvalid) { setError(`配置有误：${firstConfigIssueText}`); expandIssuesAndScroll(); return; }
    if (startDate && endDate && startDate > endDate) { setError('开始日期不能晚于结束日期，请调整回测区间。'); return; }
    if (!Number.isFinite(initialCash) || initialCash <= 0) { setError('初始资金必须大于 0。'); return; }
    let nextAccounts: BacktestAccountConfig[] = [];
    if (backtestMode === 'manual') {
      // 手工选股：代码 → profile 校验通过后才允许运行；起止日期与日线区间必须有交集。
      if (!manualSymbol) { setError('请先输入 6 位创业板 / 科创板代码。'); return; }
      if (symbolProfileLoading) { setError('正在校验标的，请稍候再运行。'); return; }
      if (symbolProfileError || !symbolProfile) { setError(symbolProfileError || '标的数据校验未通过，请检查代码后重试。'); return; }
      if (!symbolProfile.backtestable) {
        const reasons = (symbolProfile.reasons ?? []).map(profileReasonText).join('；');
        setError(`标的不可回测：${reasons || '数据不足'}`);
        return;
      }
      if (!startDate || !endDate) { setError('请选择回测起止日期。'); return; }
      const firstDate = symbolProfile.first_date ? String(symbolProfile.first_date).slice(0, 10) : '';
      const lastDate = symbolProfile.last_date ? String(symbolProfile.last_date).slice(0, 10) : '';
      if ((firstDate && startDate > lastDate) || (lastDate && endDate < firstDate)) {
        setError('所选日期与该标的的日线区间没有交集，请调整起止日期。');
        return;
      }
      if (symbolProfile.range && symbolProfile.range.bar_count === 0) {
        setError('所选区间内没有该标的的日线数据，请调整起止日期。');
        return;
      }
    } else if (backtestMode === 'random') {
      // 随机选股：板块池至少一个 + 起止日期必填；标的数据可用性由后端按池校验。
      if (randomBoards.length === 0) { setError('请至少选择一个板块（创业板 / 科创板）。'); return; }
      if (!startDate || !endDate) { setError('请选择回测起止日期。'); return; }
      if (randomSeed !== '' && !Number.isFinite(Number(randomSeed))) { setError('随机种子需为有效数字（可留空）。'); return; }
    } else {
      // 多账户：1–5 个，每个账户资金为正、名次为 ≥1 的整数
      // 单账户时以上方「初始资金」为准（两个入口是同一个数）；多账户时各自独立。
      nextAccounts = normalizeAccounts(accounts).map((account) =>
        accounts.length === 1 ? { ...account, initial_cash: initialCash } : account);
      if (nextAccounts.length === 0 || nextAccounts.length > MAX_ACCOUNTS) {
        setError(`请配置 1–${MAX_ACCOUNTS} 个账户。`); return;
      }
      if (nextAccounts.some((account) => !(account.initial_cash > 0) || account.pick_index < 1)) {
        setError('账户配置有误：初始资金需大于 0，选股名次需 ≥ 1。'); return;
      }
      setAccounts(nextAccounts);
      // 漏斗轮动模式用本地 universe.db，无需选择数据集；手工模式不渲染选股漏斗，跳过板块必选校验。
      if (screener.boards.length === 0) { setError('请至少选择一个板块（创业板 / 科创板）。'); return; }
    }
    setSubmitting(true);
    setRunning(true);
    setError('');
    setBatchResult(null);   // 新一轮回测：清掉上一次的多账户批次结果
    try {
      await startJob(nextAccounts);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '回测运行失败，请稍后重试。');
      setRunning(false);
    } finally {
      setSubmitting(false);
    }
  };

  // 把当前回测配置（策略字段 + 费率）整套应用到模拟盘「当前账户」，下一根 K 起生效。
  const applyToPaper = async () => {
    if (configInvalid) { setError(`配置有误：${firstConfigIssueText}`); expandIssuesAndScroll(); return; }
    setApplying(true);
    setError('');
    try {
      const current = await api.currentAccount();
      await api.applyAccountConfig(current.id, { config: stripFeeFields(config), fees });
      toast.success(`已把回测配置应用到模拟盘账户「${current.name}」，下一根 K 线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '应用到模拟盘失败，请确认模拟盘服务可用。');
    } finally {
      setApplying(false);
    }
  };

  /** 恢复默认：删除服务端草稿并重新载入默认配置（数据集/日期也回到默认选择）。 */
  const resetConfigDraft = async () => {
    setResettingDraft(true);
    setError('');
    try {
      await api.resetBacktestConfigDraft();
      await loadInitial(true);
      toast.success('已恢复默认回测配置。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '恢复默认配置失败，请稍后重试。');
    } finally {
      setResettingDraft(false);
    }
  };

  /** 续跑 CANCELLED / INTERRUPTED / FAILED 作业：从 checkpoint 接着跑并恢复轮询。 */
  const resumeJob = async () => {
    const jobId = jobIdRef.current || jobView?.id;
    if (!jobId) return;
    setJobBusy(true);
    setError('');
    try {
      await api.resumeBacktestJob(jobId);
      jobIdRef.current = jobId;
      setRunning(true);
      const view = await api.backtestJobProgress(jobId);
      // 续跑成功即清掉中断时写入的 error（后端 resume 已置 error=None），红字提示立刻消失，
      // 不再残留到进度条/终态；真正再次出错时后端会写入新 error，红字才会重新出现。
      setJobView({ ...view, error: null });
      if (JOB_TERMINAL_STATUSES.includes(view.status)) await settleJob(view);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '续跑失败，请稍后重试。');
    } finally {
      setJobBusy(false);
    }
  };

  /** 请求取消：后端在下一个交易日边界停下，作业转 CANCELLED（可续跑）。 */
  const cancelJob = async () => {
    const jobId = jobIdRef.current || jobView?.id;
    if (!jobId) return;
    setJobBusy(true);
    setError('');
    try { await api.cancelBacktestJob(jobId); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '取消失败，请稍后重试。'); }
    finally { setJobBusy(false); }
  };

  /** 放弃在途作业：清空前端在途状态，并删除服务端作业行 + 检查点。
   *
   * 旧实现只清前端状态 + 写 sessionStorage（刷新即丢），服务端那行 CANCELLED/FAILED
   * 任务永远还在，一刷新又被 list_jobs 拉回来重新弹「可续传」横幅。现在真正调
   * DELETE /backtests/jobs/{id} 删掉服务端作业，刷新后不再复现。删除失败（如网络/
   * 已被并发删除）不阻塞前端收尾，仅提示。
   */
  const dismissJob = async () => {
    stopPolling();
    const id = jobIdRef.current || jobView?.id;
    jobIdRef.current = null;
    setJobView(null);
    setRunning(false);
    if (!id) return;
    settledJobIdsRef.current.add(id);
    try {
      await api.deleteBacktestJob(id);
    } catch {
      // 删除失败不阻塞前端收尾：作业已到终态，最坏情况是刷新后再看到一次横幅。
    }
  };

  // 进度轮询：作业在途时每秒拉一次，直到终态；卸载即清 interval，导航离开后服务端继续跑。
  useEffect(() => {
    if (!running || !jobView || JOB_TERMINAL_STATUSES.includes(jobView.status)) return;
    stopPolling();
    pollTimerRef.current = window.setInterval(() => {
      const jobId = jobIdRef.current;
      if (!jobId) return;
      void api.backtestJobProgress(jobId).then(async (view) => {
        if (JOB_TERMINAL_STATUSES.includes(view.status)) await settleJob(view);
        else setJobView(view);
      }).catch(() => undefined);
    }, 1000);
    return stopPolling;
  }, [running, jobView?.id, jobView?.status]);

  const loadReport = async (id: string) => {
    if (!id) return;
    setWorkspaceTab('reports');
    setViewingReport(true);
    setReportLoading(true);
    setError('');
    setRolling3y(null);
    // 滚动序列与详情并行拉取；失败不阻断详情，面板内单独显示错误。
    void (async () => {
      setRolling3yLoading(true);
      try {
        setRolling3y(await api.backtestRolling3y(id));
      } catch {
        setRolling3y(null);
      } finally {
        setRolling3yLoading(false);
      }
    })();
    try {
      setReport(await api.backtest(id));
      // 从批次进入的单报告：hash 带批次段，刷新/返回都回批次；否则按普通单报告映射。
      const batchOrigin = readBatchHashId();
      if (batchOrigin) setBatchHash(batchOrigin, id);
      else setBacktestHash(id); // 成功：详情映射进 URL，刷新/分享可停留该报告
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '报告读取失败。';
      setError(message);
      // 报告不存在/读取失败：优雅回落列表视图并清回 #/backtest，不白屏。
      setReport(null);
      setViewingReport(false);
      setBacktestHash();
      toast.error(`无法打开回测报告：${message}`);
    } finally {
      setReportLoading(false);
    }
  };

  /** 关闭详情：批次内单报告回批次横评，普通单报告回列表；清详情态并把 hash 同步。
   *  回列表时顺带刷新回测列表（点击「返回报告列表」/浏览器后退/删报告等路径），
   *  避免详情期间其它会话新增/删除的报告在列表里不可见。 */
  const closeDetail = () => {
    setViewingReport(false);
    setReport(null);
    setTrailData(null);
    setRecordData(null);
    setReportListVersion((current) => current + 1);
    const batchOrigin = readBatchHashId();
    if (batchOrigin) setBatchHash(batchOrigin);
    else setBacktestHash();
  };

  /** 进入报告重命名内联编辑态：草稿预填当前名称。 */
  const startRename = () => {
    if (!report) return;
    setRenameValue(report.name || '');
    setRenamingReport(true);
  };

  const cancelRename = () => {
    setRenamingReport(false);
    setRenameValue('');
  };

  /** 提交重命名：前端先校验非空，成功后同步详情态与列表并退出编辑态。 */
  const submitRename = async () => {
    if (!report) return;
    const nextName = renameValue.trim();
    if (!nextName) {
      toast.error('报告名称不能为空。');
      return;
    }
    setRenaming(true);
    try {
      const result = await api.renameBacktest(report.id, nextName);
      // 同步当前详情（report.name 即标题展示），并刷新列表缓存里的摘要名。
      setReport((current) => (current ? { ...current, name: result.name } : current));
      setReportList((current) => current
        ? { ...current, items: current.items.map((item) => (item.id === result.id ? { ...item, name: result.name } : item)) }
        : current);
      setRenamingReport(false);
      setRenameValue('');
      toast.success('报告已重命名。');
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '重命名失败。';
      toast.error(`重命名失败：${message}`);
    } finally {
      setRenaming(false);
    }
  };

  // 浏览器前进/后退 + 刷新恢复：reportId prop 变化时打开或关闭详情。
  // 只用 report?.id 做守卫即可：loadReport 异步完成后 report.id === initialReportId，
  // hash 回流再触发 effect 时条件为 false，自然跳过，不会死循环。
  // 不再额外比对 readBacktestHashId()（刷新时 hash 与 initialReportId 必然相同，
  // 那个守卫会错误地阻止初始加载，导致刷新后永远停在 run tab 而不进详情）。
  useEffect(() => {
    if (initialReportId) {
      if (initialReportId !== report?.id) {
        void loadReport(initialReportId);
      }
    } else if (viewingReport && !readBacktestHashId()) {
      closeDetail();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialReportId]);

  /** 拉取批次作业摘要进 batchResult（刷新/分享恢复批次横评用）。非批次/不存在时优雅清回列表。 */
  const loadBatch = async (jobId: string) => {
    if (!jobId) return;
    setBatchLoading(true);
    setError('');
    try {
      const view = await api.backtestJobProgress(jobId);
      if (view.result?.batch) {
        loadedBatchRef.current = jobId;
        setBatchResult(view.result);
        setOpenBatchJobId(jobId);
        setWorkspaceTab('batches');
      } else if (JOB_ACTIVE_STATUSES.includes(view.status) || JOB_RESUMABLE_STATUSES.includes(view.status)) {
        // 批次作业仍在跑/可续跑：重挂作业面板（同 loadInitial 逻辑），不清 hash。
        loadedBatchRef.current = null;
        jobIdRef.current = jobId;
        setJobView(view);
        setRunning(JOB_ACTIVE_STATUSES.includes(view.status));
      } else {
        // 作业不存在/单账户/已终态非批次：清回列表，避免停在无效批次路由。
        loadedBatchRef.current = null;
        setBatchResult(null);
        setBatchHash();
      }
    } catch (cause) {
      loadedBatchRef.current = null;
      setBatchResult(null);
      setBatchHash();
      setError(cause instanceof Error ? cause.message : '批次结果读取失败。');
    } finally {
      setBatchLoading(false);
    }
  };

  // 批次横评路由恢复：#/backtest/batch/<jobId> 刷新/前进后退时拉作业摘要并切到批次结果模块。
  // 批次内单报告（同带 reportId）由上面的 reportId effect 负责；从单报告返回批次也走这里切 tab。
  useEffect(() => {
    if (initialBatchJobId) {
      if (initialReportId) return;
      setWorkspaceTab('batches');
      if (loadedBatchRef.current === initialBatchJobId) return;
      void loadBatch(initialBatchJobId);
    } else if (loadedBatchRef.current) {
      // 离开批次路由：清缓存，下次进入重新拉取（幂等）。
      loadedBatchRef.current = null;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialBatchJobId, initialReportId]);

  /** 批次列表「查看」：切到批次结果模块并映射批次路由，由批次路由 effect 负责拉取。 */
  const openBatch = (jobId: string) => {
    setBatchLoading(true);
    setWorkspaceTab('batches');
    setOpenBatchJobId(jobId);
    setBatchHash(jobId);
  };

  /** 批次列表「删除」：弹二次确认，记录待删批次的作业 id / 名称 / 账户数。 */
  const requestDeleteBatch = (jobId: string) => {
    const job = batchList.find((item) => item.id === jobId);
    setPendingBatchDelete({
      jobId,
      name: job?.name || '多账户批次',
      count: job?.result?.accounts?.length ?? 0,
    });
  };

  /** 确认删除批次：连带删掉该批次的全部逐账户报告、后台任务与断点。 */
  const performDeleteBatch = async () => {
    const target = pendingBatchDelete;
    if (!target) return;
    setDeletingBatchId(target.jobId);
    setError('');
    try {
      const result = await api.deleteBatchBacktest(target.jobId);
      // 从批次列表移除该行。
      setBatchList((current) => current.filter((job) => job.id !== target.jobId));
      // 若删的是当前打开（横评中）的批次，关掉横评回列表。
      if (openBatchJobId === target.jobId || loadedBatchRef.current === target.jobId) {
        setOpenBatchJobId(null);
        loadedBatchRef.current = null;
        setBatchResult(null);
        setBatchHash();
      }
      settledJobIdsRef.current.add(target.jobId);
      if (jobIdRef.current === target.jobId) jobIdRef.current = null;
      toast.success(`批次已删除，连同 ${result.deleted_reports} 份账户报告一并清理。`);
      setPendingBatchDelete(null);
      setReportListVersion((current) => current + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '删除批次失败。');
      toast.error(cause instanceof Error ? cause.message : '删除批次失败。');
    } finally {
      setDeletingBatchId(null);
    }
  };

  /** 报告批量删除：确认后一次性删掉选中的报告（运行中 / 不存在的由后端计入 skipped）。 */
  const performBatchDeleteReports = async () => {
    const ids = [...reportSelection];
    if (!ids.length) return;
    setBatchDeletingReports(true);
    setError('');
    try {
      const result = await api.deleteBacktests(ids);
      toast.success(
        result.skipped > 0
          ? `已删除 ${result.deleted} 份报告，跳过 ${result.skipped} 份（运行中或不存在）。`
          : `已删除 ${result.deleted} 份报告。`,
      );
      setConfirmReportBatchDelete(false);
      setReportSelection(new Set());
      setReportListVersion((current) => current + 1);
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '批量删除报告失败。';
      setError(message);
      toast.error(message);
    } finally {
      setBatchDeletingReports(false);
    }
  };

  /** 切换某行选中态。 */
  const toggleReportSelection = (id: string) => {
    setReportSelection((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  /** 全选 / 全不选当前页。 */
  const toggleSelectAllReports = () => {
    const items = reportList?.items ?? [];
    const allSelected = items.length > 0 && items.every((item) => reportSelection.has(item.id));
    setReportSelection(() => {
      if (allSelected) return new Set();
      return new Set(items.map((item) => item.id));
    });
  };

  /** 删除报告：二次确认后调用 DELETE，成功则清理当前详情 / 作业展示并刷新列表。 */
  const performDeleteReport = async () => {
    const target = pendingDelete;
    if (!target) return;
    setDeletingId(target.id);
    setError('');
    try {
      const result = await api.deleteBacktest(target.id);
      if (!result.deleted) setError('后端未找到该报告，可能已被其他会话删除。');
      if (report?.id === target.id) {
        closeDetail(); // 清详情态并把 hash 同步回 #/backtest
      }
      if (jobView?.id === target.id) {
        settledJobIdsRef.current.add(target.id);
        if (jobIdRef.current === target.id) jobIdRef.current = null;
        setJobView(null);
        setRunning(false);
      }
      toast.success('回测报告已删除。');
      setPendingDelete(null);
      setReportListVersion((current) => current + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '删除回测报告失败。');
    } finally {
      setDeletingId(null);
    }
  };

  const exportCsv = async (kind: 'trades' | 'orders' | 'trail') => {
    if (!report) return;
    setExporting(kind);
    setError('');
    try { await downloadBacktestCsv(report.id, kind); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '导出失败。'); }
    finally { setExporting(null); }
  };

  const updateConfig = <K extends keyof StrategyConfig>(key: K, value: StrategyConfig[K]) => setConfig((current) => ({ ...current, [key]: value }));

  /** 「带入回测」单一实现：详情按钮与列表操作列共用，报告由调用方传入（避免两份逻辑漂移）。 */
  const applyReportToForm = (target: Report) => {
    const saved = target.config as ReportConfig;
    const reportFees = strategyToFeeConfig(saved);
    // 模式判定必须从入参报告派生，不能读详情态的 report / isRandomReport（列表调用时详情为空）。
    const targetMode = String(target.data_info?.mode ?? '');
    const targetSelection = (target.data_info?.selection ?? null) as ManualSelectionInfo | null;
    const targetIsRandom = String(targetSelection?.policy ?? '') === 'random'
      || targetMode === 'random' || targetMode === 'random_symbols';
    const targetIsManual = targetMode === 'manual_symbols' || targetIsRandom;
    setConfig({ ...mergeKnown(fallbackConfig, saved), ...feeConfigToStrategyPatch(reportFees) });
    setFees(reportFees);
    if (saved.screener) setScreener(mergeKnown(fallbackScreener, saved.screener));
    // 「带入回测」时实验名称自动更新为「基于」+ 回测 id 前 8 位（如 3a22d7e1-… → 基于3a22d7e1）；
    // 并同步第一个账户名，维持「实验名称 ↔ 多账户第一个账户名」恒同步的不变式。
    const derivedName = `基于${target.id.slice(0, 8)}`;
    setName(derivedName);
    setAccounts((prev) => prev.map((a, i) => (i === 0 ? { ...a, name: derivedName } : a)));
    if (typeof saved.initial_cash === 'number') setInitialCash(saved.initial_cash);
    if (saved.start_date && ISO_DATE.test(saved.start_date)) setStartDate(saved.start_date.slice(0, 10));
    if (saved.end_date && ISO_DATE.test(saved.end_date)) setEndDate(saved.end_date.slice(0, 10));
    // 报告模式还原：手工固定标的 → mode=manual + 代码；手工随机选股 → mode=random + 板块池/种子；
    // 两者都恢复大盘门，固定标的再触发一次 profile 重新校验。
    if (targetIsRandom) {
      const info = target.data_info as ManualReportDataInfo;
      setBacktestMode('random');
      manualPickModeRef.current = 'random';
      // 板块池：报告自带 boards；过滤为合法双创板块，空则回落默认全选。
      const declaredBoards = Array.isArray(info.boards) ? info.boards : [];
      const restoredBoards = declaredBoards.filter((board) => (RANDOM_BOARD_OPTIONS as readonly string[]).includes(board));
      setRandomBoards(restoredBoards.length > 0 ? restoredBoards : DEFAULT_RANDOM_BOARDS);
      const seed = info.selection?.seed;
      setRandomSeed(typeof seed === 'number' && Number.isFinite(seed) ? seed : '');
      setIndexGate(indexGateFromReport(info.index_gate));
      setDatesAutoFilled(false);
    } else if (targetIsManual) {
      const info = target.data_info as ManualReportDataInfo;
      const restoredSymbol = Array.isArray(info.symbols) && info.symbols[0] ? displaySymbol(info.symbols[0]) : '';
      setBacktestMode('manual');
      manualPickModeRef.current = 'manual';
      setManualSymbol(restoredSymbol);
      setIndexGate(indexGateFromReport(info.index_gate));
      setDatesAutoFilled(false);
    } else {
      setBacktestMode('funnel');
    }
    // 带入的是一份新参数组合，不再对应任何已保存预设（选预设只覆盖三件套，模式/标的由报告决定）。
    setSelectedPresetId('');
    setWorkspaceTab('run');
    toast.success(`已把报告「${target.name}」的参数带入回测配置，可直接运行或微调。`);
  };

  // 报告列表操作列「带入回测」：先拉完整报告（config/data_info 只在 payload 里），再复用上面的单一实现。
  const [applyingReportId, setApplyingReportId] = useState<string | null>(null);
  const applyReportFromList = async (id: string) => {
    if (applyingReportId) return;
    setApplyingReportId(id);
    try {
      applyReportToForm(await api.backtest(id));
    } catch (cause) {
      toast.error(`带入回测失败：${cause instanceof Error ? cause.message : '报告读取失败'}`);
    } finally {
      setApplyingReportId(null);
    }
  };

  const metrics = report?.metrics;
  // 现金流调整（TWR）口径指标：以 metrics.cashflow_adjusted 为主，逐字段回退顶层旧口径，
  // 兼容旧报告（无 cashflow_adjusted）与残缺块（部分字段缺失），绝不显示 NaN。
  const cfa = metrics?.cashflow_adjusted;
  const cf = {
    annualized_return: cfa?.annualized_return ?? metrics?.annualized_return ?? 0,
    max_drawdown: cfa?.max_drawdown ?? metrics?.max_drawdown ?? 0,
    sharpe_ratio: cfa?.sharpe_ratio ?? metrics?.sharpe_ratio ?? 0,
    calmar_ratio: cfa?.calmar_ratio ?? metrics?.calmar_ratio ?? 0,
    volatility: cfa?.volatility ?? metrics?.volatility ?? 0,
  };
  // ETF beta 腿摘要（新报告才有；旧报告 undefined）。
  const betaInfo = (report?.data_info?.beta as {
    enabled?: boolean; symbol?: string; trade_count?: number; pnl?: number;
    entry_date?: string | null; last_exit_date?: string | null; exit_reason?: string | null;
  } | undefined) ?? null;
  // 敞口口径（旧报告由后端读取时补齐；仍缺省时回退旧 exposure 字段）。
  const exposureTotal = metrics?.exposure_total ?? metrics?.exposure ?? 0;
  const exposureBeta = metrics?.exposure_beta ?? 0;
  const exposureStock = Math.max(0, metrics?.exposure_stock ?? Math.max(0, exposureTotal - exposureBeta));
  const exposureTargetPct = report?.config?.etf_position_pct;
  const hasBetaSplit = metrics?.exposure_beta_primary != null || metrics?.exposure_beta_defensive != null;
  const hasBetaCurve = (report?.equity_curve ?? []).some((item) => item.beta_value != null);
  // 明细条数：主报告只带 *_total；旧缓存报告回退到本地数组长度。
  const tradesTotal = report?.trades_total ?? report?.trades?.length ?? 0;
  const ordersTotal = report?.orders_total ?? report?.orders?.length ?? 0;
  const withdrawalsTotal = report?.withdrawals_total ?? report?.withdrawals?.length ?? 0;
  // 轮动类报告（自动选股漏斗 / 手工固定标的 / 手工随机选股）都有逐轮轨迹：主报告已瘦身不含全量 trail，
  // 改走 GET /backtests/{id}/rotation-trail 后台分页；手工族报告把「换票轨迹」呈现为「轮次轨迹」。
  const reportMode = String(report?.data_info?.mode ?? '');
  // data_info.selection.policy=random 是随机选股报告的权威标记（mode 兼容 random/random_symbols 两种写法）。
  const reportSelectionInfo = (report?.data_info?.selection ?? null) as ManualSelectionInfo | null;
  const isRandomReport = String(reportSelectionInfo?.policy ?? '') === 'random'
    || reportMode === 'random' || reportMode === 'random_symbols';
  const isManualReport = reportMode === 'manual_symbols' || isRandomReport;
  const isFunnel = reportMode === 'funnel_rotation' || isManualReport;
  // 手工族报告专属 data_info 块（旧报告 / 自动选股报告为 undefined）。
  const manualInfo = (isManualReport ? report?.data_info as unknown as ManualReportDataInfo : null);
  const manualSymbols = Array.isArray(manualInfo?.symbols) ? manualInfo.symbols : [];
  const manualFirstEntry = manualInfo?.first_entry ?? null;
  const manualDataCoverage = manualInfo?.data_coverage ?? null;
  // 随机选股报告：板块池 / 随机池大小 / 种子（用于数据血缘标注与「带入回测」）。
  const manualBoards = Array.isArray(manualInfo?.boards) ? manualInfo.boards : [];
  const randomPoolSize = reportSelectionInfo?.random_pool_size;
  const randomSeedUsed = reportSelectionInfo?.seed;
  // index_gate 兼容两种形状：新报告是对象（policy / enabled），简化实现可能下发字符串。
  const manualIndexGate = (() => {
    const raw = manualInfo?.index_gate;
    if (!raw) return '';
    if (typeof raw === 'string') return raw === 'off' ? 'off' : 'auto';
    if (raw.policy === 'off' || raw.enabled === false) return 'off';
    return 'auto';
  })();
  const manualCoverageText = useMemo(() => {
    if (!manualDataCoverage) return '';
    const parts: string[] = [];
    if (manualDataCoverage.has_turnover === false) parts.push('换手率数据缺失');
    if (manualDataCoverage.turnover_last_date) parts.push(`换手率至 ${shortDate(manualDataCoverage.turnover_last_date)}`);
    const indexLastDates = manualDataCoverage.index_last_dates;
    if (indexLastDates && typeof indexLastDates === 'object') {
      const entries = Object.entries(indexLastDates).filter(([, value]) => Boolean(value));
      if (entries.length > 0) parts.push(`指数数据至 ${entries.map(([code, value]) => `${code} ${shortDate(String(value))}`).join(' / ')}`);
    }
    return parts.join(' · ');
  }, [manualDataCoverage]);
  // 数据血缘只读报告自身快照，避免查看旧报告时混入当前配置表单的数据集选择。
  // 4.0.5 起后端注入 daily_source_resolved；4.0.4 前 data_info.daily_source 写的是
  // provider 标签（恒 quan_parquet），不能当数据源展示，只在真值白名单内回退。
  const knownDailySource = (value: unknown): string | null =>
    typeof value === 'string' && ['quan', 'ths', 'universe_db'].includes(value.toLowerCase())
      ? value.toLowerCase() : null;
  const reportDailySource = report
    ? (knownDailySource(report.data_info.daily_source_resolved)
        ?? knownDailySource(report.data_info.daily_source) ?? '—')
    : '—';
  const reportDailySourceTitle = '报告实际使用的日线数据源（quan / ths；最早期为 universe_db）。旧报告的 quan_parquet 是适配层标签，已按报告快照修正；— 表示无法判定';
  const reportDailySourceTone: 'indigo' | 'neutral' | 'amber' =
    reportDailySource.toLowerCase() === 'ths' ? 'indigo'
      : reportDailySource.toLowerCase() === 'quan' ? 'neutral'
        : 'amber';
  const reportIntradaySource = report?.data_info.intraday_source ? String(report.data_info.intraday_source) : null;
  const reportIndexSource = report?.data_info.index_source ? String(report.data_info.index_source) : null;
  const reportSynthetic = Boolean(report?.data_info.is_synthetic);
  // 「数据与近似口径提醒」只放数据/口径类说明：委托被拒属于交易执行流水（拒绝仍可在
  // 事件/委托里查到），其中 T+1 可卖数量不足是隔夜单提交时点的瞬时限制，不进这份提醒
  // （个股与 ETF 一致口径）。
  const visibleWarnings = (report?.warnings ?? []).filter(
    (warning) => !String(warning).includes('T+1可卖数量不足'),
  );
  // 每月盈亏：后端 monthly_breakdown 按自然月汇总（旧报告由读取端点按权益曲线补算）。
  const monthly = useMemo<MonthlyPnl[]>(() => metrics?.monthly ?? [], [metrics]);
  const monthlySummary = useMemo(() => {
    const wins = monthly.filter((item) => item.pnl > 0).length;
    const losses = monthly.filter((item) => item.pnl < 0).length;
    const best = monthly.reduce<MonthlyPnl | null>((acc, item) => (!acc || item.pnl > acc.pnl ? item : acc), null);
    const worst = monthly.reduce<MonthlyPnl | null>((acc, item) => (!acc || item.pnl < acc.pnl ? item : acc), null);
    return {
      wins, losses, best, worst,
      winRate: monthly.length ? wins / monthly.length : 0,
      average: monthly.length ? monthly.reduce((sum, item) => sum + item.pnl, 0) / monthly.length : 0,
    };
  }, [monthly]);
  // 逆回购收益列 / 弹窗入口：仅当报告带 repo_income（新报告且开启逆回购）才显示，旧报告全 undefined 时隐藏。
  const hasRepoIncome = useMemo(() => monthly.some((item) => item.repo_income != null), [monthly]);
  const monthPageCount = Math.max(1, Math.ceil(monthly.length / monthPageSize));
  // 切换每页条数后旧页码可能越界：渲染前收敛到最后一页，避免出现空表。
  const safeMonthPage = Math.min(monthPage, monthPageCount);
  const monthRows = monthly.slice((safeMonthPage - 1) * monthPageSize, safeMonthPage * monthPageSize);
  const rotationTrail = useMemo<RotationTrailItem[]>(() => trailData?.items ?? [], [trailData]);
  // 换票轨迹汇总（后端读时聚合；旧报告同样有）：节奏、空仓构成、胜率与退出原因。
  const trailSummary = useMemo<RotationTrailSummary | null>(() => trailData?.summary ?? null, [trailData]);
  const trailStageSummary = useMemo(() => {
    if (!trailSummary) return '';
    return Object.entries(trailSummary.no_candidate_by_stage)
      .sort(([, a], [, b]) => b - a)
      .map(([stage, days]) => `${trailBottleneckLabel[stage] ?? stage} ${integer(days)} 天`)
      .join(' / ');
  }, [trailSummary]);
  const trailExitSummary = useMemo(() => {
    if (!trailSummary) return '';
    return Object.entries(trailSummary.exit_reasons)
      .sort(([, a], [, b]) => b - a)
      .slice(0, 4)
      .map(([reason, count]) => `${reason} ${integer(count)}`)
      .join(' · ');
  }, [trailSummary]);
  // 换票轨迹行展开：查看该选股日的逐轮决策日志（为什么开门/关门/空仓/旁路几只）+ 漏斗计数。
  const [expandedTrails, setExpandedTrails] = useState<Set<string>>(new Set());
  const toggleTrail = (key: string) => {
    setExpandedTrails((current) => {
      const next = new Set(current);
      if (next.has(key)) { next.delete(key); } else { next.add(key); }
      return next;
    });
  };
  // 轮次行 →「成交明细」联动：切 tab 会清空筛选，因此先把标的（+可选轮次）存 ref，由下面的 effect 清空后应用。
  const pendingTrailSymbolRef = useRef<{ symbol: string; round: string } | null>(null);
  const focusRoundTrades = (symbol: string, round?: string) => {
    const code = displaySymbol(symbol);
    if (!code || code === '—') return;
    if (tableTab === 'trades') {
      setSymbolDraft(code);
      setTradeFilter((previous) => ({ ...previous, symbol: code, round: round ?? previous.round }));
      setRecordPage(1);
    } else {
      pendingTrailSymbolRef.current = { symbol: code, round: round ?? '' };
      setTableTab('trades');
    }
    window.requestAnimationFrame(() => {
      document.getElementById('backtest-records')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  };

  // 切换报告时回到第一页（同一 report 内翻页不重置）。
  useEffect(() => { setTrailPage(1); setMonthPage(1); }, [report?.id]);

  useEffect(() => {
    if (!report || !isFunnel) { setTrailData(null); return; }
    let cancelled = false;
    setTrailLoading(true);
    api.backtestRotationTrail(report.id, trailPage, trailPageSize)
      .then((paged) => { if (!cancelled) setTrailData(paged); })
      .catch(() => { if (!cancelled) setTrailData(null); })
      .finally(() => { if (!cancelled) setTrailLoading(false); });
    return () => { cancelled = true; };
  }, [report, isFunnel, trailPage, trailPageSize]);

  // 逆回购每日明细弹窗：打开某月（repoMonth）或翻页时按自然月拉取一页；关闭时清空。
  // page_size 默认 31（一个月最多 31 个自然日，单页基本覆盖整月，超出再翻）。
  useEffect(() => {
    if (!report || !repoMonth) { setRepoData(null); return; }
    let cancelled = false;
    setRepoLoading(true);
    api.repoDaily(report.id, { page: repoPage, pageSize: 31, month: repoMonth })
      .then((paged) => { if (!cancelled) setRepoData(paged); })
      .catch(() => { if (!cancelled) setRepoData(null); })
      .finally(() => { if (!cancelled) setRepoLoading(false); });
    return () => { cancelled = true; };
  }, [report, repoMonth, repoPage]);

  // 成交 / 委托 / 轮次 明细分页：切 tab 或翻页时按需拉取当前 tab 的一页。
  useEffect(() => { setRecordPage(1); }, [report?.id, tableTab]);

  // 成交明细筛选：切 tab / 换报告时清空（筛选栏只服务成交明细 tab）。
  // 换票轨迹「在成交明细中查看」会先把标的放进 ref，这里清空后立即应用，避免被覆盖。
  useEffect(() => {
    const pending = pendingTrailSymbolRef.current;
    pendingTrailSymbolRef.current = null;
    setSymbolDraft(pending?.symbol ?? '');
    setTradeFilter(pending ? { ...EMPTY_TRADE_FILTERS, symbol: pending.symbol, round: pending.round } : EMPTY_TRADE_FILTERS);
  }, [report?.id, tableTab]);

  /** 提交标的筛选（防抖回调与 Enter 立即提交共用）；值未变化时返回 prev，避免多余请求。 */
  const commitSymbol = (raw: string) => {
    const symbol = raw.trim();
    setTradeFilter((prev) => (prev.symbol === symbol ? prev : { ...prev, symbol }));
    setRecordPage(1);
  };

  // 标的输入防抖 300ms 后提交。
  useEffect(() => {
    const timer = window.setTimeout(() => commitSymbol(symbolDraft), 300);
    return () => window.clearTimeout(timer);
    // commitSymbol 每次渲染重建但只读写稳定 setter，按输入值触发即可。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [symbolDraft]);

  /** 下拉筛选（用途 / 方向）立即提交并回到第一页。 */
  const updateTradeFilter = (patch: Partial<TradeFilters>) => {
    setTradeFilter((prev) => {
      const next = { ...prev, ...patch };
      const unchanged = next.symbol === prev.symbol && next.purpose === prev.purpose && next.side === prev.side && next.round === prev.round && next.reason === prev.reason;
      return unchanged ? prev : next;
    });
    setRecordPage(1);
  };

  /** 清空全部筛选（输入框草稿 + 已提交条件）。 */
  const clearTradeFilters = () => {
    setSymbolDraft('');
    setTradeFilter(EMPTY_TRADE_FILTERS);
    setRecordPage(1);
  };

  // 轮次下拉选项来源：旧报告主报告自带 rounds；新报告已被 _slim_records 瘦身成 []，
  // 切到成交明细 tab 时按需从 /records/rounds 分页端点回退拉取轮次 id（去重保序）。
  // 失败降级为仅「全部」，不阻塞页面。
  useEffect(() => {
    setRoundList([]);
    if (!report || tableTab !== 'trades') return;
    const inReport = report.rounds;
    if (Array.isArray(inReport) && inReport.length > 0) return; // 旧报告自带 rounds，直接用
    let cancelled = false;
    const PAGE_SIZE = 200; // = 后端 MAX_PAGE_SIZE
    (async () => {
      try {
        const seen = new Set<string>();
        const ids: string[] = [];
        const collect = (items: Array<{ id?: string | number }> | undefined) => {
          for (const round of items ?? []) {
            if (round?.id == null) continue;
            const key = String(round.id);
            if (seen.has(key)) continue;
            seen.add(key);
            ids.push(key);
          }
        };
        const first = await api.backtestRecords(report.id, 'rounds', 1, PAGE_SIZE);
        collect(first.items);
        const totalPages = Math.max(1, first.total_pages ?? 1);
        for (let p = 2; p <= totalPages; p++) {
          if (cancelled) return;
          const next = await api.backtestRecords(report.id, 'rounds', p, PAGE_SIZE);
          collect(next.items);
        }
        if (!cancelled) setRoundList(ids);
      } catch {
        if (!cancelled) setRoundList([]);
      }
    })();
    return () => { cancelled = true; };
  }, [report?.id, tableTab]);

  useEffect(() => {
    if (!report) { setRecordData(null); return; }
    let cancelled = false;
    setRecordLoading(true);
    const filters = tableTab === 'trades' && tradeFilterOn
      ? { symbol: tradeFilter.symbol, purpose: tradeFilter.purpose, side: tradeFilter.side, round: tradeFilter.round || undefined, reason: tradeFilter.reason || undefined }
      : undefined;
    api.backtestRecords(report.id, tableTab, recordPage, recordPageSize, filters)
      .then((paged) => {
        if (cancelled) return;
        setRecordData(paged);
        // 过滤后总页数可能变小：服务端收敛页码后同步回写，避免停在空页。
        if (paged.page !== recordPage) setRecordPage(paged.page);
      })
      .catch((cause) => {
        if (cancelled) return;
        setRecordData(null);
        setError(cause instanceof Error ? cause.message : '成交明细读取失败。');
      })
      .finally(() => { if (!cancelled) setRecordLoading(false); });
    return () => { cancelled = true; };
  }, [report, tableTab, recordPage, recordPageSize, tradeFilter, tradeFilterOn]);

  // 报告搜索防抖：输入 300ms 后才提交服务端查询，并回到第一页。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setReportPage(1);
      setReportQuery(reportSearch.trim());
    }, 300);
    return () => window.clearTimeout(timer);
  }, [reportSearch]);

  // 回测报告列表：挂载即加载（供「回测报告」tab 角标显示总数），并在翻页 / 搜索 / 删除后刷新。
  // 列表端点只返回轻量摘要（id/name/status/created_at），不解析全量 payload，挂载加载开销可忽略；
  // 不再只在切到「回测报告」tab 才拉取——否则角标计数每次都要点进去才出现（与批次结果不一致）。
  useEffect(() => {
    let cancelled = false;
    setReportListLoading(true);
    api.backtests({ q: reportQuery || undefined, page: reportPage, pageSize: reportPageSize })
      .then((data) => {
        if (cancelled) return;
        setReportList(data);
        // 删除当前页最后一条时后端会把越界页收敛到上一页，这里同步回写触发重取。
        if (data.page !== reportPage) setReportPage(data.page);
      })
      .catch((cause) => {
        if (!cancelled) setError(cause instanceof Error ? cause.message : '回测报告列表读取失败。');
      })
      .finally(() => { if (!cancelled) setReportListLoading(false); });
    return () => { cancelled = true; };
  }, [reportQuery, reportPage, reportPageSize, reportListVersion]);

  // 搜索 / 翻页 / 刷新 / 改每页条数时清空选中，避免跨页误删看不见的报告。
  useEffect(() => {
    setReportSelection(new Set());
  }, [reportSearch, reportQuery, reportPage, reportPageSize, reportListVersion]);

  // 批次结果列表：挂载即加载（供 tab 角标），批次完成（reportListVersion 递增）后重取；
  // 过滤已完成的多账户作业，按完成时间倒序。与 tab 无关，tab 切换不重复拉取。
  useEffect(() => {
    let cancelled = false;
    setBatchListLoading(true);
    api.backtestJobList(20)
      .then(({ jobs }) => {
        if (cancelled) return;
        const batches = jobs
          .filter((job) => job.status === 'COMPLETED' && job.result?.batch)
          .sort((a, b) => (b.updated_at ?? '').localeCompare(a.updated_at ?? ''));
        setBatchList(batches);
      })
      .catch(() => { /* 批次列表不可用静默忽略，不影响报告列表 */ })
      .finally(() => { if (!cancelled) setBatchListLoading(false); });
    return () => { cancelled = true; };
  }, [reportListVersion]);

  // 当前 tab 的一页明细（旧缓存报告若仍带全量数组则回退用本地切片；成交明细筛选在本地同样生效）。
  const { recordItems, filteredTotal, recordFacets } = useMemo(() => {
    if (recordData) return { recordItems: recordData.items, filteredTotal: recordData.total, recordFacets: recordData.facets };
    const local = tableTab === 'trades' ? report?.trades : tableTab === 'orders' ? report?.orders : report?.withdrawals;
    let list: any[] = local ?? [];
    if (tableTab === 'trades' && tradeFilterOn) list = list.filter((item: Trade) => matchesTradeFilters(item, tradeFilter));
    const start = (recordPage - 1) * recordPageSize;
    return { recordItems: list.slice(start, start + recordPageSize), filteredTotal: list.length, recordFacets: undefined };
  }, [recordData, tableTab, report, recordPage, recordPageSize, tradeFilter, tradeFilterOn]);

  // 用途 / 方向下拉选项：带分面条数（facets 缺失时降级为纯标签）；0 条选项禁用，
  // 但当前已选中的选项保持可选，避免过滤后自身值被禁用。
  // facets 存在时，缺省的分面键视为 0 条（该组合下没有数据），展示为「(0)」并禁用。
  const purposeCounts = recordFacets?.purpose;
  const sideCounts = recordFacets?.side;
  const purposeFilterOptions = useMemo(() => PURPOSE_FILTER_OPTIONS.map((value) => {
    const count = purposeCounts?.[value] ?? 0;
    return {
      value,
      label: purposeCounts ? `${purposeLabel(value)} (${count})` : purposeLabel(value),
      disabled: Boolean(purposeCounts) && count === 0 && tradeFilter.purpose !== value,
    };
  }), [purposeCounts, tradeFilter.purpose]);
  const sideFilterOptions = useMemo(() => SIDE_FILTER_OPTIONS.map((value) => {
    const count = sideCounts?.[value] ?? 0;
    return {
      value,
      label: sideCounts ? `${sideLabel(value)} (${count})` : sideLabel(value),
      disabled: Boolean(sideCounts) && count === 0 && tradeFilter.side !== value,
    };
  }), [sideCounts, tradeFilter.side]);
  // 退出原因下拉选项：由 facets.reason 的 distinct 原因文案 + 条数生成（与 purpose/side 同款，
  // 按「剔除自身条件、其余条件生效」口径计数）。value 为完整原因文案，长文案靠 truncate/title 展示。
  const reasonCounts = recordFacets?.reason;
  const reasonFilterOptions = useMemo(() => Object.entries(reasonCounts ?? {}).map(([value, count]) => ({
    value,
    label: `${value} (${count})`,
    disabled: count === 0 && tradeFilter.reason !== value,
  })), [reasonCounts, tradeFilter.reason]);
  // 轮次下拉选项：旧报告用主报告自带 rounds；新报告（rounds 被瘦身成 []）用从
  // /records/rounds 回退拉取的 roundList。统一去重保序，形如 R001。
  const roundFilterOptions = useMemo(() => {
    const seen = new Set<string>();
    const options: Array<{ value: string; label: string; disabled?: boolean }> = [];
    const inReport = report?.rounds;
    const sourceIds = (Array.isArray(inReport) && inReport.length > 0)
      ? inReport.map((round) => (round.id == null ? '' : String(round.id)))
      : roundList;
    for (const id of sourceIds) {
      if (!id || seen.has(id)) continue;
      seen.add(id);
      options.push({ value: id, label: id });
    }
    return options;
  }, [report?.rounds, roundList]);

  // 明细分页总数：筛选时跟随过滤后条数，否则用报告自带 *_total。
  const recordsTotal = tableTab === 'trades' ? tradesTotal : tableTab === 'orders' ? ordersTotal : withdrawalsTotal;
  const paginationTotal = tableTab === 'trades' && tradeFilterOn ? filteredTotal : recordsTotal;
  const paginationTotalPages = recordData?.total_pages ?? Math.max(1, Math.ceil(paginationTotal / recordPageSize));

  // 回测配置选择器（自动 / 手工模式共用），放在运行表单顶部的基础信息之后。
  const configPickerNode = (
    <BacktestConfigPicker
      presets={presets}
      loading={presetsLoading}
      selectedId={selectedPresetId}
      dirty={presetDirty}
      disabled={jobActive}
      maxPresets={presetsMax}
      error={presetsError}
      onSelect={selectPreset}
      onRefresh={() => void loadPresets()}
      onSaveCurrent={openSavePreset}
      onRenameSelected={openRenamePreset}
      onDeleteSelected={() => setPendingPresetDelete(selectedPreset)}
      onImportFromReport={() => { setImportError(''); setImportDialogOpen(true); }}
    />
  );

  // 各分组收起态摘要（规范 §3.3 第 4 条）：展示当前值（默认值只在摘要里体现），展开态不显示避免重复。
  const withdrawMode = config.withdraw_mode ?? 'none';
  const sectionSummaries: Record<SectionId, string> = {
    t: `净利 ${percent(config.t_target_net_spread ?? 0.03, 1)} · ${config.t_exit_cutoff_day ?? 'T+1'} ${config.t_exit_cutoff ?? '14:50'} · 振幅 ≥ ${percent(config.t_min_amplitude ?? 0.04, 1)}`,
    'reverse-t': `逆 T ${config.enable_reverse_t ? '开' : '关'} · 回补 ${percent(config.reverse_t_target_net_spread ?? 0.012, 1)} · ${config.reverse_t_exit_cutoff ?? '14:50'}`,
    installment: `模式 ${installmentPatternLabel[effectivePattern(config)] ?? effectivePattern(config)} · 口径 ${(config.installment_scale_mode ?? 'fixed') === 'equity' ? '按权益等比' : '绝对金额'}`,
    'take-profit': `价格轨 ${percent(config.price_take_profit ?? 0.15, 1)} / 账户轨 ${percent(config.account_take_profit ?? 0.15, 1)} · Trailing ${config.trailing_take_profit_enabled ? '开' : '关'}`,
    holding: `${config.max_holding_mode === 'tp_override' ? `超期降阈 ${percent(config.holding_tp_override ?? 0.03, 1)}` : '未 arm 即清'} · ${config.max_holding_days != null ? `${config.max_holding_days} 日` : '超期不限'} · ${config.force_exit_holding_days ? `强平 ${config.force_exit_holding_days} 日` : '强平不限'}`,
    'stop-loss': config.stop_loss_mode === 'atr'
      ? `ATR ${config.stop_loss_atr_mult ?? 2}× · 幅度 ${percent(config.stop_loss_atr_floor ?? 0.10, 1)}~${percent(config.stop_loss_atr_cap ?? 0.25, 1)}`
      : `固定止损 ${(config.stop_loss_pct ?? 0) === 0 ? '关闭' : percent(config.stop_loss_pct ?? 0, 1)}`,
    'risk-volume': `口径 ${config.risk_volume_caliber ?? 'annualized'} · 阈值 ${percent(config.risk_volume_ratio ?? 0.8, 0)}`,
    'etf-beta': `${config.etf_symbol ?? 'sz.159915'} · ${percent(config.etf_position_pct ?? 0.2, 0)} · ${config.etf_entry_ma_days ?? 60}/${config.etf_exit_ma_days ?? 20} 日线${config.etf_beta_enabled ? '' : ' · 关'}`,
    repo: `${config.idle_cash_repo_enabled ? '开' : '关'} · 年化 ${percent(config.repo_yield_min ?? 0.01, 2)}~${percent(config.repo_yield_max ?? 0.015, 2)}`,
    withdraw: withdrawMode === 'none'
      ? '提现关闭'
      : `${withdrawMode === 'monthly' ? '每月提现' : '每笔提现'} · ${config.withdraw_method === 'fixed' ? `固定 ${config.withdraw_fixed_amount ?? 5000} 元` : percent(config.withdraw_ratio ?? 0.2, 0)}`,
    friction: `佣金万${Number(fees.commission_rate.toFixed(3))} · 滑点 ${config.slippage_bps}bps${config.slippage_model === 'impact' ? '（冲击模型）' : ''}`,
    screener: `板块 ${screener.boards.join(' / ') || '未选'} · 排除 ST ${screener.exclude_st ? '是' : '否'} · 实时重筛 ${config.realtime_rescreen === false ? '关' : '开'} · L3 ${config.l3_intraday_mode === 'avg_only' ? '仅均额' : '尾盘折算'}`,
    accounts: `${accounts.length}/${MAX_ACCOUNTS} 个账户 · ${accounts.map((account) => account.name || '未命名').join(' / ')}`,
  };

  return (
    <div className="animate-[page-in_.22s_ease-out]">
      <PageHeader
        eyebrow="RESEARCH / BACKTEST"
        title="回测工作台"
        description="运行新的策略实验，或检索、复查与清理历史回测报告。"
      />

      {error && <ErrorBanner message={error} onRetry={!report && !loading ? () => void loadInitial() : undefined} onClose={() => setError('')} />}

      <Tabs value={workspaceTab} onValueChange={(value) => setWorkspaceTab(value as WorkspaceTab)}>
        <TabsList className="mb-3">
          <TabsTrigger value="run" className="gap-1.5 px-3"><Play className="size-3.5" />运行回测{jobActive && <span className="size-1.5 rounded-full bg-primary" />}</TabsTrigger>
          <TabsTrigger value="reports" className="gap-1.5 px-3"><BarChart3 className="size-3.5" />回测报告{reportList && <span className="rounded bg-muted px-1 font-mono text-[10px] text-muted-foreground">{reportList.total}</span>}</TabsTrigger>
          <TabsTrigger value="batches" className="gap-1.5 px-3"><Layers3 className="size-3.5" />批次结果{batchList.length > 0 && <span className="rounded bg-muted px-1 font-mono text-[10px] text-muted-foreground">{batchList.length}</span>}</TabsTrigger>
        </TabsList>

        {workspaceTab === 'run' && (
          <Panel
            className="mb-3"
            flush
            title="实验配置"
            description={backtestMode === 'manual'
              ? '手工选股 · 固定标的：输入双创代码自动带出名称 / 板块 / 数据区间，起始日即建首仓。'
              : backtestMode === 'random'
                ? '手工选股 · 随机选股：每一轮平仓后从所选双创板块随机选一只标的，起始日即建首仓。'
                : '漏斗轮动回测：清仓后重跑选股漏斗换票；定义数据边界与交易摩擦，再启动本地回测。'}
            action={(
              <Segmented
                ariaLabel="选股方式"
                value={isManualFamily ? 'manual' : 'funnel'}
                disabled={jobActive}
                onChange={switchBacktestMode}
                options={[
                  { value: 'funnel', label: '自动选股', icon: <Layers3 className="size-3" /> },
                  { value: 'manual', label: '手工选股', icon: <Sparkles className="size-3" /> },
                ]}
              />
            )}
          >
            <form onSubmit={(event) => { event.preventDefault(); void run(); }} noValidate className="p-4">
              {backtestMode === 'funnel' ? (
                <div className="grid gap-2">
                  <FormGrid>
                    <Field label="实验名称" wide>
                      <Input value={name} placeholder="输入回测名称"
                        onChange={(event) => {
                          const v = event.target.value;
                          setName(v);
                          setAccounts((prev) => prev.map((a, i) => (i === 0 ? { ...a, name: v } : a)));
                        }} />
                    </Field>
                    <Field label="开始日期">
                      <div className="relative"><CalendarDays className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" /><Input type="date" value={startDate} max={endDate || undefined} onChange={(event) => setStartDate(event.target.value)} className="pl-8" /></div>
                    </Field>
                    <Field label="结束日期">
                      <div className="relative"><CalendarDays className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" /><Input type="date" value={endDate} min={startDate || undefined} onChange={(event) => setEndDate(event.target.value)} className="pl-8" /></div>
                    </Field>
                    <Field label="初始资金">
                      <NumberInput unit="CNY" min={1} step={10000} precision={0} value={initialCash} onChange={(value) => { const parsed = Number(value); setInitialCash(Number.isFinite(parsed) ? parsed : 0); }} />
                    </Field>
                  </FormGrid>
                  {/* 与手工选股卡内的回测配置块同款纯布局：不再套旧卡片外壳（旧壳统一由 ParamSection 提供）。 */}
                  <div className="mt-1 w-full">
                    <span className="mb-1 block text-[13px] font-medium leading-5 text-foreground/80">回测配置</span>
                    {configPickerNode}
                  </div>
                </div>
              ) : (
                <ManualSymbolCard
                  name={name}
                  onNameChange={(value) => {
                    setName(value);
                    setAccounts((prev) => prev.map((a, i) => (i === 0 ? { ...a, name: value } : a)));
                  }}
                  symbolCode={manualSymbol}
                  onSymbolChange={changeManualSymbol}
                  profile={symbolProfile}
                  profileLoading={symbolProfileLoading}
                  profileError={symbolProfileError}
                  onRetryProfile={revalidateSymbolProfile}
                  pickMode={pickMode}
                  onPickModeChange={switchManualPickMode}
                  randomBoards={randomBoards}
                  onRandomBoardsChange={setRandomBoards}
                  randomSeed={randomSeed}
                  onRandomSeedChange={setRandomSeed}
                  startDate={startDate}
                  endDate={endDate}
                  onStartDateChange={(value) => { setStartDate(value); setDatesAutoFilled(false); }}
                  onEndDateChange={(value) => { setEndDate(value); setDatesAutoFilled(false); }}
                  datesAutoFilled={datesAutoFilled}
                  initialCash={initialCash}
                  onInitialCashChange={setInitialCash}
                  configPicker={configPickerNode}
                  indexGate={indexGate}
                  onIndexGateChange={setIndexGate}
                  disabled={jobActive}
                />
              )}

              <div className="mt-2 grid gap-2">
                <SectionToolbar
                  allOpen={sections.allOpen}
                  allCollapsed={sections.allCollapsed}
                  onExpandAll={sections.expandAll}
                  onCollapseAll={sections.collapseAll}
                  hint={`${BACKTEST_SECTIONS.length} 组 · 已展开 ${BACKTEST_SECTIONS.filter((id) => sections.isOpen(id)).length} 组`}
                />

                {/* 1. 做 T（日内做差价） */}
                <ParamSection
                  id="t"
                  title={SECTION_META.t.title}
                  icon={<SectionIcon id="t" />}
                  description="日内做差价：净利达到阈值即平 T，可选不占用 16 笔序列。"
                  summary={sectionSummaries.t}
                  action={(
                    <span className="inline-flex items-center gap-1.5 text-[11px]">
                      <span>启用</span>
                      <Switch aria-label="启用做 T" checked={config.enable_t} onCheckedChange={(checked) => updateConfig('enable_t', checked)} />
                    </span>
                  )}
                  errorCount={sectionErrorCount('t')}
                  open={sections.isOpen('t')}
                  onOpenChange={(next) => sections.setOpen('t', next)}
                >
                  <fieldset disabled={!config.enable_t} className="m-0 min-w-0 border-0 p-0">
                    <FormGrid>
                      <Field label="做 T 净利止盈（%）" hint="扣完成本后净赚该幅度即平 T" error={configIssues.t_target_net_spread}>
                        <NumberInput unit="%" min={0} max={100} step={0.1} value={Number(((config.t_target_net_spread ?? 0.03) * 100).toFixed(2))} onChange={(value) => updateConfig('t_target_net_spread', Number(value) / 100)} />
                      </Field>
                      <Field label="做 T 截止日" hint="T+1 = 次日尾盘截止（默认，T0 当日不强平）；T+0 = 建仓当日到点即强平" error={configIssues.t_exit_cutoff_day}>
                        <SelectField value={config.t_exit_cutoff_day ?? 'T+1'} onValueChange={(value) => updateConfig('t_exit_cutoff_day', value as StrategyConfig['t_exit_cutoff_day'])} options={[
                          { value: 'T+1', label: 'T+1 · 次日尾盘截止（默认）' },
                          { value: 'T+0', label: 'T+0 · 建仓当日截止' },
                        ]} ariaLabel="做 T 截止日" />
                      </Field>
                      <Field label="做 T 截止时间" hint="截止日到点仍未止盈则尾盘强平" error={configIssues.t_exit_cutoff}>
                        <Input type="time" step={300} value={config.t_exit_cutoff ?? '14:50'} onChange={(event) => updateConfig('t_exit_cutoff', event.target.value)} />
                      </Field>
                      <Field label="深跌幅当日做T（%）" hint="日内跌幅 ≥ 该值绕过底仓笔数门槛（大于 0 即可，不强制 ≥10%）；0 = 关闭" error={configIssues.t_deep_drop_pct}>
                        <NumberInput unit="%" min={0} max={100} step={0.5} value={Number((((config.t_deep_drop_pct ?? 0.10) || 0) * 100).toFixed(1))} onChange={(value) => updateConfig('t_deep_drop_pct', Number(value) === 0 ? 0 : Number(value) / 100)} />
                      </Field>
                      <Field label="做 T 最小振幅（%）" hint="近5根平均振幅低于该值不做 T" error={configIssues.t_min_amplitude}>
                        <NumberInput unit="%" min={0} max={100} step={0.5} value={Number(((config.t_min_amplitude ?? 0.04) * 100).toFixed(2))} onChange={(value) => updateConfig('t_min_amplitude', Number(value) / 100)} />
                      </Field>
                      <Field label="做 T 换手率下限（%）" hint="当日换手低于该值不做 T" error={configIssues.t_min_turnover}>
                        <NumberInput unit="%" min={0} max={100} step={0.5} value={Number(((config.t_min_turnover ?? 0.03) * 100).toFixed(2))} onChange={(value) => updateConfig('t_min_turnover', Number(value) / 100)} />
                      </Field>
                      <Field label="做 T 换手率上限（%）" hint="当日换手高于该值不做 T（需 ≥ 下限）" error={configIssues.t_max_turnover}>
                        <NumberInput unit="%" min={0} max={100} step={0.5} value={Number(((config.t_max_turnover ?? 0.12) * 100).toFixed(2))} onChange={(value) => updateConfig('t_max_turnover', Number(value) / 100)} />
                      </Field>
                      <Field label="做 T 最小期望净利（%）" hint="振幅扣掉一次往返成本后仍需 ≥ 该值" error={configIssues.t_min_expected_net_spread}>
                        <NumberInput unit="%" min={0} max={100} step={0.5} value={Number(((config.t_min_expected_net_spread ?? 0.03) * 100).toFixed(2))} onChange={(value) => updateConfig('t_min_expected_net_spread', Number(value) / 100)} />
                      </Field>
                      <Field label="底仓笔数门槛（笔）" hint="累计底仓达到该笔数才允许做T准入；深跌幅当日可绕过。1~16，默认 1（首笔建仓后即可做T）" error={configIssues.t_min_base_entries}>
                        <NumberInput unit="笔" min={1} max={16} step={1} value={config.t_min_base_entries ?? 1} onChange={(value) => updateConfig('t_min_base_entries', Number(value))} />
                      </Field>
                      <Field label="做 T 每日次数" hint="一个交易日内最多做 T 回合数（1~20，默认 1 = 每日一次）" error={configIssues.t_daily_count}>
                        <NumberInput unit="次" min={1} max={20} step={1} value={config.t_daily_count ?? 1} onChange={(value) => updateConfig('t_daily_count', Number(value))} />
                      </Field>
                    </FormGrid>
                  </fieldset>
                </ParamSection>

                {/* 2. 逆 T（先卖后买） */}
                <ParamSection
                  id="reverse-t"
                  title={SECTION_META['reverse-t'].title}
                  icon={<SectionIcon id="reverse-t" />}
                  description="先卖后买：高位高抛一笔可卖底仓，价格回落到回补阈值再买回；与正 T 相互独立。"
                  summary={sectionSummaries['reverse-t']}
                  action={(
                    <span className="inline-flex items-center gap-1.5 text-[11px]">
                      <span>启用</span>
                      <Switch aria-label="启用逆 T" checked={config.enable_reverse_t ?? false} onCheckedChange={(checked) => updateConfig('enable_reverse_t', checked)} />
                    </span>
                  )}
                  errorCount={sectionErrorCount('reverse-t')}
                  open={sections.isOpen('reverse-t')}
                  onOpenChange={(next) => sections.setOpen('reverse-t', next)}
                >
                  <fieldset disabled={!(config.enable_reverse_t ?? false)} className="m-0 min-w-0 border-0 p-0">
                    <FormGrid>
                      <Field label="逆 T 净利回补阈值（%）" hint="高抛后价格回落该幅度即买回（0~100%，不含两端）" error={configIssues.reverse_t_target_net_spread}>
                        <NumberInput unit="%" min={0.1} max={99.9} step={0.1} value={Number(((config.reverse_t_target_net_spread ?? 0.012) * 100).toFixed(2))} onChange={(value) => updateConfig('reverse_t_target_net_spread', Number(value) / 100)} />
                      </Field>
                      <Field label="逆 T 缺口腿止损（%）" hint="缺口腿较高抛价回撤到该幅度即止损买回（-100~0，0 = 关闭，负值 = 止损比例）" error={configIssues.reverse_t_stop_loss_pct}>
                        <NumberInput unit="%" min={-100} max={0} step={0.1} value={Number(((config.reverse_t_stop_loss_pct ?? -0.015) * 100).toFixed(2))} onChange={(value) => updateConfig('reverse_t_stop_loss_pct', Number(value) / 100)} />
                      </Field>
                      <Field label="逆 T 尾盘截止时间" hint="到点仍未买回则尾盘无条件买回" error={configIssues.reverse_t_exit_cutoff}>
                        <Input type="time" step={300} value={config.reverse_t_exit_cutoff ?? '14:50'} onChange={(event) => updateConfig('reverse_t_exit_cutoff', event.target.value)} />
                      </Field>
                      <Field label="逆 T 入场窗口下限" hint="高抛入场窗口下限（HH:MM），上界固定 14:00；清空 = 不限制" error={configIssues.reverse_t_entry_start}>
                        <Input type="time" step={300} value={config.reverse_t_entry_start ?? ''} onChange={(event) => updateConfig('reverse_t_entry_start', event.target.value === '' ? null : event.target.value)} />
                      </Field>
                      <Field label="逆 T 高位触发涨幅（%）" hint="当日涨幅达到该幅度才触发高抛（0~100%，0 = 关闭该项）" error={configIssues.reverse_t_rally_pct}>
                        <NumberInput unit="%" min={0} max={100} step={0.1} value={Number(((config.reverse_t_rally_pct ?? 0.02) * 100).toFixed(2))} onChange={(value) => updateConfig('reverse_t_rally_pct', Number(value) / 100)} />
                      </Field>
                      <Field label="逆 T 每日次数" hint="一个交易日内最多逆 T 回合数（1~20，默认 1）" error={configIssues.reverse_t_daily_count}>
                        <NumberInput unit="次" min={1} max={20} step={1} value={config.reverse_t_daily_count ?? 1} onChange={(value) => updateConfig('reverse_t_daily_count', Number(value))} />
                      </Field>
                      <Field label="逆 T 缺口比例上限（%）" hint="单次缺口 ≤ 可卖底仓 × 该比例（0~100%，不含 0）" error={configIssues.reverse_t_max_gap_ratio}>
                        <NumberInput unit="%" min={1} max={100} step={5} value={Number(((config.reverse_t_max_gap_ratio ?? 0.5) * 100).toFixed(0))} onChange={(value) => updateConfig('reverse_t_max_gap_ratio', Number(value) / 100)} />
                      </Field>
                      <Field label="逆 T 当日亏损熔断（%）" hint="当日逆 T 亏损达到该幅度即暂停逆 T（-100~0 且不为 0，负值）；留空 = 关闭熔断" error={configIssues.reverse_t_daily_loss_cap}>
                        <NumberInput unit="%" min={-100} max={0} step={0.1} allowEmpty placeholder="留空=关闭" value={config.reverse_t_daily_loss_cap == null ? '' : Number((config.reverse_t_daily_loss_cap * 100).toFixed(2))} onChange={(value) => updateConfig('reverse_t_daily_loss_cap', value === '' ? null : Number(value) / 100)} />
                      </Field>
                    </FormGrid>
                  </fieldset>
                </ParamSection>

                {/* 3. 加仓（16 笔） */}
                <ParamSection
                  id="installment"
                  title={SECTION_META.installment.title}
                  icon={<SectionIcon id="installment" />}
                  description="16 笔加仓曲线与 A3 严格度、金额规模口径与浮盈回撤加仓节流。"
                  summary={sectionSummaries.installment}
                  errorCount={sectionErrorCount('installment')}
                  open={sections.isOpen('installment')}
                  onOpenChange={(next) => sections.setOpen('installment', next)}
                >
                  {/* v3.19：金额曲线与 A3 严格度合并为四选一（替代旧开关） */}
                  <InstallmentPatternPicker
                    value={effectivePattern(config)}
                    onChange={(value) => updateConfig('installment_pattern', value)}
                  />
                  {/* 16 笔金额的规模口径：对所有模式继承生效（equity 按权益等比缩放） */}
                  <FormGrid className="mt-2">
                    <Field label="16 笔金额口径" hint="对所有加仓模式继承生效。fixed=绝对金额（默认，向后兼容）；equity=按「当前权益/初始本金」等比缩放（不含已提现），账户增长时同步放大仓位、回撤时同步缩小（研究报告：敞口与 TWR 年化双升，代价 maxDD 放大）" error={configIssues.installment_scale_mode}>
                      <SelectField value={config.installment_scale_mode ?? 'fixed'} onValueChange={(value) => updateConfig('installment_scale_mode', value as StrategyConfig['installment_scale_mode'])} options={[
                        { value: 'fixed', label: 'fixed · 绝对金额（默认）' },
                        { value: 'equity', label: 'equity · 按权益等比缩放' },
                      ]} />
                    </Field>
                    <Field label="缩放下限（倍）" hint="对所有加仓模式继承生效。equity 模式下的放大倍数下限：权益跌到初始本金一半以下也至少按半仓规模下注，防止尘粒单（0~1 小数）" error={configIssues.installment_scale_floor}>
                      <NumberInput unit="×" min={0.1} max={1} step={0.1} value={config.installment_scale_floor ?? 0.5} onChange={(value) => updateConfig('installment_scale_floor', Number(value))} />
                    </Field>
                    {/* equity 口径：单只个股累计永久投入封顶（先到先停），仅 equity 模式生效 */}
                    {config.installment_scale_mode === 'equity' && (
                      <Field label="最大个股持仓金额" hint="equity 口径下单只个股累计永久投入封顶（单位万元，0 = 不限）。达上限后不再加仓（先到先停）；做T 仓与 ETF 腿不计入" error={configIssues.max_stock_position_amount}>
                        <NumberInput unit="万" min={0} step={10} allowEmpty={false} placeholder="0" value={(config.max_stock_position_amount ?? 0) / 10000} onChange={(value) => updateConfig('max_stock_position_amount', Number(value) * 10000)} />
                      </Field>
                    )}
                  </FormGrid>
                  {/* 浮盈右侧回撤加仓节流（仅回撤信号，A3 浮亏加仓不受限） */}
                  <FormGrid className="mt-2">
                    <Field label="回撤加仓单轮上限（次）" hint="浮盈右侧回撤加仓单轮最多次数，达上限即不再加（默认 3）；仅约束回撤信号，A3 浮亏加仓不受限" error={configIssues.right_drawdown_max_adds}>
                      <NumberInput unit="次" min={1} max={16} step={1} value={config.right_drawdown_max_adds ?? 3} onChange={(value) => updateConfig('right_drawdown_max_adds', Number(value))} />
                    </Field>
                    <Field label="回撤加仓最小间隔（交易日）" hint="两次回撤加仓的最小交易日间隔（默认 2 = 相邻交易日不能连加，隔 1 个完整交易日放行）" error={configIssues.right_drawdown_gap_days}>
                      <NumberInput unit="交易日" min={1} max={20} step={1} value={config.right_drawdown_gap_days ?? 2} onChange={(value) => updateConfig('right_drawdown_gap_days', Number(value))} />
                    </Field>
                  </FormGrid>
                </ParamSection>

                {/* 4. 止盈（价格轨 / 账户轨 / Trailing） */}
                <ParamSection
                  id="take-profit"
                  title={SECTION_META['take-profit'].title}
                  icon={<SectionIcon id="take-profit" />}
                  description="浮盈达价格轨或账户轨阈值即清仓；可选达标转 Trailing，跟踪峰值回撤。"
                  summary={sectionSummaries['take-profit']}
                  action={(
                    <span className="inline-flex items-center gap-1.5 text-[11px]">
                      <span>启用</span>
                      <Switch aria-label="达标转 Trailing" checked={Boolean(config.trailing_take_profit_enabled)} onCheckedChange={(checked) => updateConfig('trailing_take_profit_enabled', checked)} />
                    </span>
                  )}
                  errorCount={sectionErrorCount('take-profit')}
                  open={sections.isOpen('take-profit')}
                  onOpenChange={(next) => sections.setOpen('take-profit', next)}
                >
                  <FormGrid>
                    <Field label="价格轨止盈（%）" hint="持仓浮盈达到该幅度即清仓（默认 15%）；超期降阈也以该值为基准" error={configIssues.price_take_profit}>
                      <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.price_take_profit ?? 0.15) * 100).toFixed(2))} onChange={(value) => updateConfig('price_take_profit', Number(value) / 100)} />
                    </Field>
                    <Field label="账户轨止盈（%）" hint="账户轨独立按本阈值判定（默认 15%）" error={configIssues.account_take_profit}>
                      <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.account_take_profit ?? 0.15) * 100).toFixed(2))} onChange={(value) => updateConfig('account_take_profit', Number(value) / 100)} />
                    </Field>
                  </FormGrid>
                  <fieldset disabled={!config.trailing_take_profit_enabled} className="m-0 mt-2 min-w-0 border-0 p-0">
                    <p className="mb-2 text-[11px] leading-5 text-muted-foreground">
                      开启后：浮盈达到价格轨止盈（默认 15%）不立即清仓，转为跟踪浮盈峰值、从峰值回撤设定比例才清仓；关闭 = 到点即一次性清仓（旧行为）。
                    </p>
                    <FormGrid>
                      <Field label="Trailing 回撤清仓（%）" hint="转 trailing 后，从浮盈峰值回撤该比例即清仓（0~100，不含 0）。默认 6%；ATR 自适应时作为下限" error={configIssues.trailing_drawdown_pct}>
                        <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.trailing_drawdown_pct ?? 0.06) * 100).toFixed(1))} onChange={(value) => updateConfig('trailing_drawdown_pct', Number(value) / 100)} />
                      </Field>
                      <Field
                        label="回撤上限（%）"
                        hint="ATR 自适应时阈值最高到此（默认 15%），须大于回撤清仓（下限）"
                        error={configIssues.trailing_atr_cap}
                        action={<InlineSwitch checked={Boolean(config.trailing_atr_adaptive)} onCheckedChange={(checked) => updateConfig('trailing_atr_adaptive', checked)} label="ATR 自适应" title="ATR 自适应回撤（实验M5）：开启后每根 bar 按 clamp(回撤清仓, 2×ATR/价格, 回撤上限) 动态放宽阈值；关闭 = 固定用回撤清仓比例" />}
                      >
                        <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.trailing_atr_cap ?? 0.15) * 100).toFixed(1))} onChange={(value) => updateConfig('trailing_atr_cap', Number(value) / 100)} />
                      </Field>
                    </FormGrid>
                  </fieldset>
                </ParamSection>

                {/* 5. 超期与最大持仓 */}
                <ParamSection
                  id="holding"
                  title={SECTION_META.holding.title}
                  icon={<SectionIcon id="holding" />}
                  description="超期未 arm 的处理规则与最大持仓天数强平兜底。"
                  summary={sectionSummaries.holding}
                  errorCount={sectionErrorCount('holding')}
                  open={sections.isOpen('holding')}
                  onOpenChange={(next) => sections.setOpen('holding', next)}
                >
                  <FormGrid>
                    <Field label="超期未 arm 模式" hint="持有 ≥N 个交易日后如何处理未激活 trailing 的弱家：unarmed_clear = 持有 N 日未 arm 即清（默认，硬二元，+8% 也清）；tp_override = 超期后止盈阈值降为下方百分比（旧「超期降阈止盈」）" error={configIssues.max_holding_mode}>
                      <SelectField value={config.max_holding_mode ?? 'unarmed_clear'} onValueChange={(value) => updateConfig('max_holding_mode', value as StrategyConfig['max_holding_mode'])} options={[
                        { value: 'unarmed_clear', label: '持有 N 日未 arm 即清' },
                        { value: 'tp_override', label: '超期降阈止盈（降阈后止盈）' },
                      ]} />
                    </Field>
                    <Field label="超期天数（N）" hint="持有 ≥N 个交易日后触发上方规则；留空=关闭" error={configIssues.max_holding_days}>
                      <NumberInput unit="交易日" min={1} max={250} step={1} allowEmpty value={config.max_holding_days ?? ''} onChange={(value) => updateConfig('max_holding_days', value === '' ? null : Number(value))} />
                    </Field>
                    {config.max_holding_mode === 'tp_override' && (
                      <Field label="降阈后止盈（%）" hint="超期后价格轨/账户轨止盈阈值降为该值（不含 0）" error={configIssues.holding_tp_override}>
                        <NumberInput unit="%" min={0.1} max={100} step={0.1} allowEmpty value={config.holding_tp_override != null ? Number((config.holding_tp_override * 100).toFixed(2)) : ''} onChange={(value) => updateConfig('holding_tp_override', value === '' ? null : Number(value) / 100)} />
                      </Field>
                    )}
                    <Field label="最大持仓天数" hint="持有 ≥N 个交易日后无条件强平（兜底）；0 = 不限" error={configIssues.force_exit_holding_days}>
                      <NumberInput unit="交易日" min={0} max={250} step={1} value={config.force_exit_holding_days ?? 0} onChange={(value) => updateConfig('force_exit_holding_days', Number(value))} />
                    </Field>
                  </FormGrid>
                </ParamSection>

                {/* 6. 止损 */}
                <ParamSection
                  id="stop-loss"
                  title={SECTION_META['stop-loss'].title}
                  icon={<SectionIcon id="stop-loss" />}
                  description="硬止损：固定比例或 ATR 自适应（高波动股给更宽止损、低波动收紧）。"
                  summary={sectionSummaries['stop-loss']}
                  errorCount={sectionErrorCount('stop-loss')}
                  open={sections.isOpen('stop-loss')}
                  onOpenChange={(next) => sections.setOpen('stop-loss', next)}
                >
                  <FormGrid>
                    <Field label="止损模式" hint="fixed=固定止损（下方百分比）；atr=ATR 自适应（高波动股给更宽止损、低波动收紧，按 clamp(下限, 倍数×ATR/价格, 上限)）" error={configIssues.stop_loss_mode}>
                      <SelectField value={config.stop_loss_mode ?? 'fixed'} onValueChange={(value) => updateConfig('stop_loss_mode', value as StrategyConfig['stop_loss_mode'])} options={[
                        { value: 'fixed', label: '固定止损' },
                        { value: 'atr', label: 'ATR 自适应' },
                      ]} />
                    </Field>
                    {config.stop_loss_mode === 'atr' ? (
                      <>
                        <Field label="ATR 倍数" hint="止损幅度 = 倍数 × ATR / 价格（默认 2.0）" error={configIssues.stop_loss_atr_mult}>
                          <NumberInput unit="×" min={0.1} max={10} step={0.1} value={config.stop_loss_atr_mult ?? 2.0} onChange={(value) => updateConfig('stop_loss_atr_mult', Number(value))} />
                        </Field>
                        <Field label="幅度下限（%）" hint="低波动股收紧到该止损幅度（默认 10%）" error={configIssues.stop_loss_atr_floor}>
                          <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.stop_loss_atr_floor ?? 0.10) * 100).toFixed(1))} onChange={(value) => updateConfig('stop_loss_atr_floor', Number(value) / 100)} />
                        </Field>
                        <Field label="幅度上限（%）" hint="高波动股最宽到此止损幅度（默认 25%）" error={configIssues.stop_loss_atr_cap}>
                          <NumberInput unit="%" min={0.1} max={100} step={0.5} value={Number(((config.stop_loss_atr_cap ?? 0.25) * 100).toFixed(1))} onChange={(value) => updateConfig('stop_loss_atr_cap', Number(value) / 100)} />
                        </Field>
                      </>
                    ) : (
                      <Field label="硬止损（%）" hint="持仓浮亏达该比例立即清仓（不等最大持仓天数强平）；0 = 关闭" error={configIssues.stop_loss_pct}>
                        <NumberInput unit="%" min={-100} max={0} step={1} value={config.stop_loss_pct != null ? Number((config.stop_loss_pct * 100).toFixed(1)) : 0} onChange={(value) => updateConfig('stop_loss_pct', Number(value) / 100)} />
                      </Field>
                    )}
                  </FormGrid>
                </ParamSection>

                {/* 7. 量价背离（缩量口径） */}
                <ParamSection
                  id="risk-volume"
                  title={SECTION_META['risk-volume'].title}
                  icon={<SectionIcon id="risk-volume" />}
                  description="Armed 区间量价背离辅助清仓的缩量口径与阈值。"
                  summary={sectionSummaries['risk-volume']}
                  errorCount={sectionErrorCount('risk-volume')}
                  open={sections.isOpen('risk-volume')}
                  onOpenChange={(next) => sections.setOpen('risk-volume', next)}
                >
                  <FormGrid>
                    <Field label="缩量口径" hint="盘中把当日累计量折算成日量当量再与前5日均量比：annualized=线性年化（默认，只会高估早盘量→缩量项偏保守）；debiased=用实测累计分布去偏；cumulative=旧口径（累计量直比，偏松，仅回滚）" error={configIssues.risk_volume_caliber}>
                      <SelectField value={config.risk_volume_caliber ?? 'annualized'} onValueChange={(value) => updateConfig('risk_volume_caliber', value as StrategyConfig['risk_volume_caliber'])} options={[
                        { value: 'annualized', label: 'annualized · 线性年化（默认）' },
                        { value: 'debiased', label: 'debiased · 实测分布去偏' },
                        { value: 'cumulative', label: 'cumulative · 旧口径（回滚）' },
                      ]} />
                    </Field>
                    <Field label="缩量阈值（%）" hint="折算后的当日量能低于「前 5 日全天均量 × 本比例」即视为缩量" error={configIssues.risk_volume_ratio}>
                      <NumberInput unit="%" min={0.1} max={100} step={1} value={Number(((config.risk_volume_ratio ?? 0.8) * 100).toFixed(0))} onChange={(value) => updateConfig('risk_volume_ratio', Number(value) / 100)} />
                    </Field>
                  </FormGrid>
                </ParamSection>

                {/* 8. ETF beta 腿 */}
                <ParamSection
                  id="etf-beta"
                  title={SECTION_META['etf-beta'].title}
                  icon={<SectionIcon id="etf-beta" />}
                  description="个股空仓时持有创业板 ETF；选到个股后卖出换股，不占 16 笔加仓序列。"
                  summary={sectionSummaries['etf-beta']}
                  action={(
                    <span className="inline-flex items-center gap-1.5 text-[11px]">
                      <span>启用</span>
                      <Switch aria-label="启用 ETF beta 腿" checked={Boolean(config.etf_beta_enabled)} onCheckedChange={(checked) => updateConfig('etf_beta_enabled', checked)} />
                    </span>
                  )}
                  errorCount={sectionErrorCount('etf-beta')}
                  open={sections.isOpen('etf-beta')}
                  onOpenChange={(next) => sections.setOpen('etf-beta', next)}
                >
                  <fieldset disabled={!config.etf_beta_enabled} className="m-0 min-w-0 border-0 p-0">
                    <FormGrid>
                      <Field label="ETF 代码" hint="默认创业板 ETF 159915" error={configIssues.etf_symbol}>
                        <SelectField value={config.etf_symbol ?? 'sz.159915'} onValueChange={(value) => updateConfig('etf_symbol', value)} options={[
                          { value: 'sz.159915', label: 'sz.159915 · 创业板ETF易方达' },
                          { value: 'sz.159952', label: 'sz.159952 · 创业板ETF广发' },
                          { value: 'sz.159964', label: 'sz.159964 · 创业板ETF平安' },
                        ]} />
                      </Field>
                      <Field
                        label="仓位（%权益）"
                        hint="空仓时买入的 ETF 市值占账户权益比例（上限 100%，仍受可用现金封顶；个股腿可满仓）"
                        error={configIssues.etf_position_pct}
                        action={<InlineSwitch checked={Boolean(config.etf_beta_coexist)} onCheckedChange={(checked) => updateConfig('etf_beta_coexist', checked)} label="与个股并存" title="与个股并存（不互斥）：选到个股后不清 ETF，与个股共用现金；建仓额度按可用现金封顶。关闭则回到「个股空仓才持 ETF、选到个股清仓」" />}
                      >
                        <NumberInput unit="%" min={1} max={100} step={1} value={Number(((config.etf_position_pct ?? 0.2) * 100).toFixed(0))} onChange={(value) => updateConfig('etf_position_pct', Number(value) / 100)} />
                      </Field>
                      <Field
                        label="入场均线（日）"
                        hint="创业板指收盘站上该均线才持 ETF；「双均线」开启时还须站上出场均线"
                        error={configIssues.etf_entry_ma_days}
                        action={<InlineSwitch checked={config.etf_entry_require_exit_ma !== false} onCheckedChange={(checked) => updateConfig('etf_entry_require_exit_ma', checked)} label="双均线" title="入场须同时站上出场均线：开启（默认）时除站上入场均线外还须站上出场均线才建仓，防「刚跌破出场均线清仓、次日又买回」的 T+1 隔日空转；关闭则只看入场均线" />}
                      >
                        <NumberInput unit="日" min={2} max={250} step={1} precision={0} value={config.etf_entry_ma_days ?? 60} onChange={(value) => updateConfig('etf_entry_ma_days', Number(value))} />
                      </Field>
                      <Field label="出场均线（日）" hint="创业板指收盘跌破该均线清 ETF" error={configIssues.etf_exit_ma_days}><NumberInput unit="日" min={2} max={250} step={1} precision={0} value={config.etf_exit_ma_days ?? 20} onChange={(value) => updateConfig('etf_exit_ma_days', Number(value))} /></Field>
                      <Field label="ETF 硬止损（%）" hint="ETF 价格较建仓成本回撤达到该幅度立即清仓" error={configIssues.etf_hard_stop_pct}><NumberInput unit="%" min={0.1} max={99} step={0.1} value={Number(((config.etf_hard_stop_pct ?? 0.06) * 100).toFixed(1))} onChange={(value) => updateConfig('etf_hard_stop_pct', Number(value) / 100)} /></Field>
                      <Field label="不追高上限（偏离均线 %）" hint="指数收盘高于入场均线超过该幅度时不建仓，等回踩再买；0 关闭" error={configIssues.etf_entry_max_deviation}><NumberInput unit="%" min={0} max={50} step={0.5} value={Number(((config.etf_entry_max_deviation ?? 0) * 100).toFixed(1))} onChange={(value) => updateConfig('etf_entry_max_deviation', Number(value) / 100)} /></Field>
                      <Field label="清仓后冷却（交易日）" hint="ETF 清仓后至少 N 个交易日内不再建仓，抑制均线附近反复打脸；0 关闭" error={configIssues.etf_reentry_cooldown_days}><NumberInput unit="日" min={0} max={60} step={1} precision={0} value={config.etf_reentry_cooldown_days ?? 0} onChange={(value) => updateConfig('etf_reentry_cooldown_days', Number(value))} /></Field>
                    </FormGrid>
                    <div className="mt-3 border-t pt-3">
                      <SwitchRow
                        className="mt-1"
                        label="持仓期再平衡补仓"
                        description="持有主腿期间趋势仍成立、无出场信号与在途订单时，用可用现金把 ETF 敞口补回目标仓位（只补不减、不卖个股；受可用现金封顶）"
                        checked={Boolean(config.etf_rebalance_enabled)}
                        onCheckedChange={(checked) => updateConfig('etf_rebalance_enabled', checked)}
                        disabled={!config.etf_beta_enabled}
                      />
                      <FormGrid className="mt-2">
                        <Field label="再平衡触发缺口（%权益）" hint="当前 ETF 市值低于「权益 × 仓位目标」超过该缺口才补仓；低于容差不交易，避免每日小额补仓磨损" error={configIssues.etf_rebalance_tolerance_pct}>
                          <NumberInput unit="%" min={0} max={99} step={1} disabled={!config.etf_rebalance_enabled} value={Number(((config.etf_rebalance_tolerance_pct ?? 0.05) * 100).toFixed(0))} onChange={(value) => updateConfig('etf_rebalance_tolerance_pct', Number(value) / 100)} />
                        </Field>
                      </FormGrid>
                      <SwitchRow
                        className="mt-1"
                        label="个股买入现金不足时卖出主腿 ETF"
                        description="开启（默认）=旧行为：个股资金缺口先卖补位 ETF、不足再卖主腿 159915；关闭后不卖主腿，个股只能用手头现金（补位 ETF 让位不受影响）"
                        checked={config.etf_funding_sell_enabled !== false}
                        onCheckedChange={(checked) => updateConfig('etf_funding_sell_enabled', checked)}
                        disabled={!config.etf_beta_enabled}
                      />
                    </div>
                    <div className="mt-3 border-t pt-3">
                      <SwitchRow className="mt-1" label="补位 ETF · 双空仓停车场（cash_parking）" description="个股与 159915 都没持仓、且当日没选出个股时，次一交易日开盘按预算等权买入勾选的 ETF；159915 恢复入场或个股资金不足时整体卖出让位；也按自身硬止损/跌破均线卖出" checked={Boolean(config.etf_defensive_enabled)} onCheckedChange={(checked) => updateConfig('etf_defensive_enabled', checked)} disabled={!config.etf_beta_enabled} />
                      <fieldset disabled={!config.etf_defensive_enabled} className="m-0 mt-2 min-w-0 border-0 p-0">
                        <FormGrid>
                          <Field
                            label="补位出场均线（日）"
                            hint={config.etf_defensive_exit_ma_enabled === false ? '已关闭：不按均线出场，只保留硬止损与让位卖出' : '补位 ETF 自身收盘跌破该均线即卖出'}
                            error={configIssues.etf_defensive_exit_ma_days}
                            action={<InlineSwitch checked={config.etf_defensive_exit_ma_enabled !== false} onCheckedChange={(checked) => updateConfig('etf_defensive_exit_ma_enabled', checked)} label="启用" title="补位出场均线：开启（默认）时补位 ETF 自身收盘跌破该均线即卖出；关闭则不按均线出场，只保留独立硬止损与让位卖出" />}
                          >
                            <NumberInput unit="日" min={2} max={250} step={1} precision={0} disabled={config.etf_defensive_exit_ma_enabled === false} value={config.etf_defensive_exit_ma_days ?? 20} onChange={(value) => updateConfig('etf_defensive_exit_ma_days', Number(value))} />
                          </Field>
                          <Field
                            label="补位独立硬止损（%）"
                            hint={config.etf_defensive_hard_stop_enabled === false ? '已关闭：不按硬止损出场，只保留均线出场与让位卖出' : '补位 ETF 较其建仓成本回撤达该幅度即卖出；独立于主 ETF 的硬止损'}
                            error={configIssues.etf_defensive_hard_stop_pct}
                            action={<InlineSwitch checked={config.etf_defensive_hard_stop_enabled !== false} onCheckedChange={(checked) => updateConfig('etf_defensive_hard_stop_enabled', checked)} label="启用" title="补位独立硬止损：开启（默认）时补位 ETF 较其建仓成本回撤达该幅度即卖出；关闭则不按硬止损出场，只保留均线出场与让位卖出" />}
                          >
                            <NumberInput unit="%" min={0.1} max={99} step={0.5} disabled={config.etf_defensive_hard_stop_enabled === false} value={Number(((config.etf_defensive_hard_stop_pct ?? 0.06) * 100).toFixed(1))} onChange={(value) => updateConfig('etf_defensive_hard_stop_pct', Number(value) / 100)} />
                          </Field>
                        </FormGrid>
                        <div className="mt-2 rounded-lg border bg-background/60 p-2.5">
                          <div className="mb-1.5 text-xs font-medium">勾选补位 ETF（可多选，未持仓者等权分摊预算；首次回测缺缓存会联网补采）</div>
                          <div className="flex flex-wrap gap-2">
                            {DEFENSIVE_ETF_OPTIONS.map((option) => {
                              const checked = (config.etf_defensive_symbols ?? []).includes(option.value);
                              return (
                                <label key={option.value} className={cn('inline-flex cursor-pointer items-center gap-1.5 rounded-md border px-2 py-1 text-xs', checked ? 'border-primary bg-primary/10 text-primary' : 'text-muted-foreground')}>
                                  <input
                                    type="checkbox"
                                    className="size-3 accent-primary"
                                    checked={checked}
                                    onChange={(event) => {
                                      const current = config.etf_defensive_symbols ?? [];
                                      const next = event.target.checked
                                        ? [...current, option.value]
                                        : current.filter((item) => item !== option.value);
                                      updateConfig('etf_defensive_symbols', next);
                                      if (next.length > 0 && !config.etf_defensive_budget_pct) {
                                        updateConfig('etf_defensive_budget_pct', 0.4);
                                      }
                                    }}
                                  />
                                  {option.label}
                                </label>
                              );
                            })}
                            {/* 历史配置/带入回测的快照里可能带着已下线的代码（如 512890）：必须显示出来
                                让用户能取消勾选，否则既看不到也去不掉，回测会静默沿用。 */}
                            {(config.etf_defensive_symbols ?? [])
                              .filter((symbol) => !DEFENSIVE_ETF_OPTIONS.some((option) => option.value === symbol))
                              .map((symbol) => (
                                <label key={symbol} title="该代码已从候选中移除；点击取消勾选" className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-dashed px-2 py-1 text-xs text-muted-foreground">
                                  <input
                                    type="checkbox"
                                    className="size-3 accent-primary"
                                    checked
                                    onChange={() => updateConfig('etf_defensive_symbols', (config.etf_defensive_symbols ?? []).filter((item) => item !== symbol))}
                                  />
                                  {symbol} · 已下线（点击取消）
                                </label>
                              ))}
                          </div>
                          <div className="mt-2">
                            <Field label="补位总预算（占可用现金 %）" hint="双空仓时，勾选的 ETF 中未持仓者平分这笔预算（1~70%）" error={configIssues.etf_defensive_budget_pct}>
                              <NumberInput unit="%" min={1} max={70} step={5} value={Number(((config.etf_defensive_budget_pct ?? 0.4) * 100).toFixed(0))} onChange={(value) => updateConfig('etf_defensive_budget_pct', Number(value) / 100)} />
                            </Field>
                          </div>
                        </div>
                      </fieldset>
                    </div>
                  </fieldset>
                </ParamSection>

                {/* 9. 闲置资金逆回购 */}
                <ParamSection
                  id="repo"
                  title={SECTION_META.repo.title}
                  icon={<SectionIcon id="repo" />}
                  description="空仓 / 未占用现金每日盘后结算，模拟国债逆回购收益（回测与模拟盘同一套算法）。"
                  summary={sectionSummaries.repo}
                  action={(
                    <span className="inline-flex items-center gap-1.5 text-[11px]">
                      <span>启用</span>
                      <Switch aria-label="启用闲置资金逆回购" checked={Boolean(config.idle_cash_repo_enabled)} onCheckedChange={(checked) => updateConfig('idle_cash_repo_enabled', checked)} />
                    </span>
                  )}
                  errorCount={sectionErrorCount('repo')}
                  open={sections.isOpen('repo')}
                  onOpenChange={(next) => sections.setOpen('repo', next)}
                >
                  <fieldset disabled={!config.idle_cash_repo_enabled} className="m-0 min-w-0 border-0 p-0">
                    <FormGrid>
                      <Field label="年化下限（%）" hint="每日收益率在 [下限, 上限] 区间按日期确定性取值（同一天同 rate，可复现）" error={configIssues.repo_yield_min}>
                        <NumberInput unit="%" min={0} max={10} step={0.1} value={Number(((config.repo_yield_min ?? 0.010) * 100).toFixed(2))} onChange={(value) => updateConfig('repo_yield_min', Number(value) / 100)} />
                      </Field>
                      <Field label="年化上限（%）" hint="上限最多 10%（防把 1% 误填成 100%）；须 ≥ 下限" error={configIssues.repo_yield_max}>
                        <NumberInput unit="%" min={0} max={10} step={0.1} value={Number(((config.repo_yield_max ?? 0.015) * 100).toFixed(2))} onChange={(value) => updateConfig('repo_yield_max', Number(value) / 100)} />
                      </Field>
                    </FormGrid>
                  </fieldset>
                </ParamSection>

                {/* 10. 盈利提现 */}
                <ParamSection
                  id="withdraw"
                  title={SECTION_META.withdraw.title}
                  icon={<SectionIcon id="withdraw" />}
                  description="把已落袋盈利从账户现金中取出（真实资金离场，降低可买资金与权益）。"
                  summary={sectionSummaries.withdraw}
                  errorCount={sectionErrorCount('withdraw')}
                  open={sections.isOpen('withdraw')}
                  onOpenChange={(next) => sections.setOpen('withdraw', next)}
                >
                  <FormGrid>
                    <Field label="盈利提现模式" hint="把已落袋盈利从账户现金中取出（真实资金离场，降低可买资金与权益）；仅按已实现盈亏计算">
                      <SelectField value={config.withdraw_mode ?? 'none'} onValueChange={(value) => updateConfig('withdraw_mode', value as StrategyConfig['withdraw_mode'])} options={[
                        { value: 'none', label: '关闭' },
                        { value: 'monthly', label: '每月提现（跨月按上一自然月已实现盈亏）' },
                        { value: 'per_trade', label: '每笔提现（每笔盈利卖出后）' },
                      ]} />
                    </Field>
                    {(config.withdraw_mode ?? 'none') !== 'none' && (
                      <>
                        <Field label="提取方式" hint={config.withdraw_method === 'fixed' ? '当期盈利不足固定金额仍提取该金额，仅以现金余额封顶' : '提取当期已实现盈亏的该比例'}>
                          <SelectField value={config.withdraw_method ?? 'ratio'} onValueChange={(value) => updateConfig('withdraw_method', value as StrategyConfig['withdraw_method'])} options={[
                            { value: 'ratio', label: '按盈利比例' },
                            { value: 'fixed', label: '按固定金额' },
                          ]} />
                        </Field>
                        {(config.withdraw_method ?? 'ratio') === 'ratio' ? (
                          <Field label="提取比例（%）" hint="提取当期已实现盈亏的该比例（0~100）" error={configIssues.withdraw_ratio}>
                            <NumberInput unit="%" min={0.1} max={100} step={1} value={Number(((config.withdraw_ratio ?? 0.2) * 100).toFixed(1))} onChange={(value) => updateConfig('withdraw_ratio', Number(value) / 100)} />
                          </Field>
                        ) : (
                          <Field label="固定金额（元）" hint="当期盈利不足该金额时仍提取该金额（仅以现金余额封顶）" error={configIssues.withdraw_fixed_amount}>
                            <NumberInput unit="CNY" min={0} step={1000} precision={2} value={config.withdraw_fixed_amount ?? 5000} onChange={(value) => updateConfig('withdraw_fixed_amount', Number(value))} />
                          </Field>
                        )}
                        {config.withdraw_mode === 'monthly' && (
                          <Field
                            label="当月不盈利则不提取"
                            hint={config.withdraw_skip_when_no_profit ? '无盈利月份跳过' : '无盈利月份仍按固定金额提取'}
                            action={<InlineSwitch checked={Boolean(config.withdraw_skip_when_no_profit)} onCheckedChange={(checked) => updateConfig('withdraw_skip_when_no_profit', checked)} label={config.withdraw_skip_when_no_profit ? '开启' : '关闭'} title="当月不盈利则不提取：开启时已实现盈亏 <= 0 的月份不触发提现；关闭则无盈利月份仍按固定金额提取（仅以现金余额封顶）" />}
                          />
                        )}
                      </>
                    )}
                  </FormGrid>
                </ParamSection>

                {/* 11. 交易摩擦与撮合 */}
                <ParamSection
                  id="friction"
                  title={SECTION_META.friction.title}
                  icon={<SectionIcon id="friction" />}
                  description="交易佣金、印花税等费率与滑点模型；当前编辑值直接用于本次回测。"
                  summary={sectionSummaries.friction}
                  errorCount={sectionErrorCount('friction')}
                  open={sections.isOpen('friction')}
                  onOpenChange={(next) => sections.setOpen('friction', next)}
                >
                  <FeeConfigPanel value={fees} onChange={setFees} bare />
                  <FormGrid className="mt-2">
                    <Field label="滑点模型" hint="fixed=固定 slippage（bps，旧行为，与历史回测一致）；impact=冲击成本模型，滑点随成交量变化（大单更贵）" error={configIssues.slippage_model}>
                      <SelectField value={config.slippage_model ?? 'fixed'} onValueChange={(value) => updateConfig('slippage_model', value as StrategyConfig['slippage_model'])} options={[{ value: 'fixed', label: '固定 slippage（bps）' }, { value: 'impact', label: '冲击成本模型（随量变化）' }]} ariaLabel="滑点模型" />
                    </Field>
                    {config.slippage_model === 'impact' ? (
                      <Field label="冲击系数" hint="rate = 系数 × √(本笔量/当日成交量)；默认 1.0 时满额单≈√(参与度)" error={configIssues.impact_coefficient}>
                        <NumberInput unit="k" min={0} step={0.001} value={config.impact_coefficient ?? 1.0} onChange={(value) => updateConfig('impact_coefficient', Number(value))} />
                      </Field>
                    ) : (
                      <Field label="滑点" error={configIssues.slippage_bps}><NumberInput unit="bps" min={0} step={1} precision={0} value={config.slippage_bps} onChange={(value) => updateConfig('slippage_bps', Number(value))} /></Field>
                    )}
                    <Field label="成交量参与上限" error={configIssues.volume_participation}><NumberInput unit="%" min={0} max={100} step={1} value={Number((config.volume_participation * 100).toFixed(0))} onChange={(value) => updateConfig('volume_participation', Number(value) / 100)} /></Field>
                  </FormGrid>
                </ParamSection>

                {/* 12. 选股漏斗：仅自动选股（漏斗轮动）模式渲染；手工选股不换票，不展示 L0→L4 阈值。 */}
                {backtestMode === 'funnel' && (
                  <ParamSection
                    id="screener"
                    title={SECTION_META.screener.title}
                  icon={<SectionIcon id="screener" />}
                    description="清仓后按 L0→L4 重新筛选，取当时第一名换票；仅自动选股模式生效。"
                    summary={sectionSummaries.screener}
                    action={(
                      <ScreenerBoardChips
                        boards={screener.boards}
                        onBoardsChange={(boards) => setScreener((current) => ({ ...current, boards }))}
                      />
                    )}
                    errorCount={sectionErrorCount('screener')}
                    open={sections.isOpen('screener')}
                    onOpenChange={(next) => sections.setOpen('screener', next)}
                  >
                    <div className="mb-2 flex items-start gap-2 rounded-lg border border-primary/15 bg-accent/40 px-3 py-2 text-[11px] leading-5 text-muted-foreground">
                      <Layers3 className="mt-0.5 size-3.5 shrink-0 text-primary" />
                      <span>漏斗轮动回测：<strong className="text-foreground">不再锁定单一标的</strong>，每次清仓后按下方选股漏斗（L0→L4）重跑、按各账户设定的名次换票；行情取自本地 universe.db 缓存（双创日线），为日线口径。</span>
                    </div>
                    <ScreenerConfigPanel value={screener} onChange={setScreener} fundamentalLockedOff bare />
                    {/* 重筛实时口径（StrategyConfig 字段）：只在漏斗轮动模式可见，与上方选股漏斗同属「选股漏斗」组。 */}
                    <FormGrid className="mt-3">
                      <Field
                        label="实时重筛"
                        hint="清仓后重筛时叠加实时快照（默认开启）；关闭 = 回退纯日线口径"
                        action={<InlineSwitch checked={Boolean(config.realtime_rescreen ?? true)} onCheckedChange={(checked) => updateConfig('realtime_rescreen', checked)} label="实时" title="实时重筛：清仓后重新选股时叠加实时快照并重判 L1（默认开）；关闭 = 回退纯日线口径" />}
                      />
                      <Field
                        label="止损当日不重入"
                        hint="同一标的当日止损/时间止损平仓后，不在同一交易日重选回来（次一交易日允许）"
                        action={<InlineSwitch checked={Boolean(config.block_same_day_stop_reentry ?? true)} onCheckedChange={(checked) => updateConfig('block_same_day_stop_reentry', checked)} label="拦截" title="止损当日不重入（默认开）：同一标的当日止损/时间止损平仓后，不在同一交易日重选回来；次一交易日允许重入" />}
                      />
                      <Field
                        label="盘中 L3 成交额口径"
                        hint="avg_only=只判 20 日均额；prorate_after_tail=14:30 后折算当日额（默认）；仅影响模拟盘实时路径"
                        error={configIssues.l3_intraday_mode}
                      >
                        <SelectField
                          value={config.l3_intraday_mode ?? 'prorate_after_tail'}
                          onValueChange={(value) => updateConfig('l3_intraday_mode', value as StrategyConfig['l3_intraday_mode'])}
                          options={[
                            { value: 'prorate_after_tail', label: '14:30 后折算当日额（默认）' },
                            { value: 'avg_only', label: '仅判 20 日均额' },
                          ]}
                          ariaLabel="盘中 L3 成交额口径"
                        />
                      </Field>
                    </FormGrid>
                  </ParamSection>
                )}

                {/* 13. 多账户并行：仅自动选股（漏斗轮动）模式渲染；手工选股 accounts 恒为空数组。 */}
                {backtestMode === 'funnel' && (
                  <ParamSection
                    id="accounts"
                    title={SECTION_META.accounts.title}
                  icon={<SectionIcon id="accounts" />}
                    description="多账户并行横评：一个作业同时跑 1–5 个账户，各自独立初始资金与选股名次。"
                    summary={sectionSummaries.accounts}
                    action={(
                      <Button variant="outline" size="sm" className="h-7" type="button"
                        disabled={accounts.length >= MAX_ACCOUNTS}
                        onClick={() => setAccounts([...accounts, { name: nextAccountName(accounts), initial_cash: initialCash > 0 ? initialCash : 4_000_000, pick_index: 1 }])}>
                        <Plus className="size-3.5" />添加账户
                      </Button>
                    )}
                    errorCount={sectionErrorCount('accounts')}
                    open={sections.isOpen('accounts')}
                    onOpenChange={(next) => sections.setOpen('accounts', next)}
                  >
                    <p className="text-[11px] leading-5 text-muted-foreground">
                      一个作业同时跑 1–5 个账户，各自独立初始资金与选股名次；名次指重筛后候选按 Chg20D 升序排的第几个，1 = 取第一名（现行为）。
                    </p>
                    <div className="mt-2 grid gap-2">
                      <div className="grid grid-cols-2 gap-2 text-[10px] text-muted-foreground sm:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)_minmax(0,0.9fr)_2rem]">
                        <span>账户名称</span><span>初始资金</span><span>选股名次</span><span aria-hidden="true" />
                      </div>
                      {accounts.map((account, index) => (
                        <div key={index} className="grid grid-cols-2 items-center gap-2 sm:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)_minmax(0,0.9fr)_2rem]">
                          <Input value={account.name} placeholder={`账户${index + 1}`} aria-label={`账户${index + 1} 名称`}
                            onChange={(event) => {
                              const v = event.target.value;
                              setAccounts((prev) => prev.map((item, itemIndex) => (itemIndex === index ? { ...item, name: v } : item)));
                              if (index === 0) setName(v);
                            }} />
                          <NumberInput unit="CNY" min={1} step={100000} precision={0} value={account.initial_cash} aria-label={`账户${index + 1} 初始资金`}
                            onChange={(value) => {
                              const parsed = Number(value);
                              setAccounts(accounts.map((item, itemIndex) => (itemIndex === index ? { ...item, initial_cash: Number.isFinite(parsed) ? parsed : 0 } : item)));
                            }} />
                          <NumberInput unit="名" min={1} step={1} precision={0} value={account.pick_index} aria-label={`账户${index + 1} 选股名次`}
                            onChange={(value) => {
                              const parsed = Number(value);
                              setAccounts(accounts.map((item, itemIndex) => (itemIndex === index ? { ...item, pick_index: Number.isInteger(parsed) && parsed >= 1 ? parsed : 1 } : item)));
                            }} />
                          <Button variant="ghost" size="sm" className="h-8 px-2" type="button" disabled={accounts.length <= 1}
                            aria-label={`删除账户${index + 1}`}
                            onClick={() => setAccounts(accounts.filter((_, itemIndex) => itemIndex !== index))}>
                            <Trash2 className="size-3.5" />
                          </Button>
                        </div>
                      ))}
                    </div>
                  </ParamSection>
                )}
              </div>
              <div className="mt-3 flex flex-col gap-2 border-t pt-3 lg:flex-row lg:items-center lg:justify-between">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
                  {backtestMode === 'random' ? (
                    <span>
                      随机选股 · {randomBoards.join(' / ') || '未选板块'} · 每轮平仓后随机选一只{randomSeed !== '' ? ` · seed ${randomSeed}` : ''} · 起始日按开盘价建首仓{indexGate === 'off' ? ' · 大盘门关闭' : ' · 大盘门自动'}（日线口径）
                    </span>
                  ) : backtestMode === 'manual' ? (
                    <span>
                      手工选股 · {manualSymbol || '未选标的'}{symbolProfile ? ` · ${symbolProfile.board}` : ''} · 起始日按开盘价建首仓{indexGate === 'off' ? ' · 大盘门关闭' : ' · 大盘门自动'}（日线口径）
                    </span>
                  ) : (
                    <span>漏斗轮动 · {screener.boards.join(' / ')} · 每次清仓后重跑 L0→L4 取第一名换票（日线口径）</span>
                  )}
                  {draftStatus !== 'idle' && (
                    <>
                      <i className="size-1 rounded-full bg-border" />
                      <span className={cn((draftStatus === 'error' || draftStatus === 'invalid') && 'text-destructive')}>
                        {draftStatus === 'saving' ? '配置保存中…'
                          : draftStatus === 'saved' ? '配置已自动保存'
                            : draftStatus === 'invalid' ? '配置有误，暂未自动保存，请按字段下方提示修正'
                              : `配置保存失败${draftError ? `：${draftError}` : '，改动仍保留在页面'}`}
                      </span>
                    </>
                  )}
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button variant="ghost" size="sm" className="h-8" type="button" onClick={() => void resetConfigDraft()} disabled={resettingDraft || jobActive}>
                    {resettingDraft ? <><Loader2 className="animate-spin" />正在恢复</> : <><RotateCcw />恢复默认</>}
                  </Button>
                  <Button variant="outline" size="sm" className="h-8" type="button" onClick={() => void applyToPaper()} disabled={applying || jobActive}>
                    {applying ? <><Loader2 className="animate-spin" />正在应用</> : <><ArrowDownToLine />应用到模拟盘</>}
                  </Button>
                  <Button size="sm" className="h-8" type="submit" disabled={jobActive}>
                    {jobActive ? <><Loader2 className="animate-spin" />正在运行回测</> : <><Play />运行回测</>}
                  </Button>
                </div>
              </div>

              {jobView && (
                <div className="mt-3 rounded-xl border bg-muted/30 p-3" role="status">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[12px] font-semibold">{jobView.status === 'RUNNING' ? '回测进行中' : `回测${statusLabel(jobView.status)}`} · {jobView.name || '后台回测'}</span>
                      {(jobView.num_accounts ?? 1) > 1
                        ? <Badge tone="indigo"><Layers3 className="size-3" />并行回测 · {jobView.num_accounts} 账户</Badge>
                        : backtestMode === 'manual'
                          ? <Badge tone="indigo"><Sparkles className="size-3" />手工选股</Badge>
                          : backtestMode === 'random'
                            ? <Badge tone="indigo"><Sparkles className="size-3" />随机选股</Badge>
                            : <Badge><Layers3 className="size-3" />单个回测</Badge>}
                    </div>
                    <div className="flex items-center gap-1.5">
                      {jobView.status === 'RUNNING' && <Button variant="outline" size="sm" onClick={() => void cancelJob()} disabled={jobBusy}><Square className="size-3.5" />停止</Button>}
                      {JOB_RESUMABLE_STATUSES.includes(jobView.status) && <><Button variant="outline" size="sm" onClick={() => void resumeJob()} disabled={jobBusy}><Play />继续</Button><Button variant="ghost" size="sm" onClick={() => void dismissJob()} disabled={jobBusy}>放弃</Button></>}
                    </div>
                  </div>
                  <Progress value={Math.max(0, Math.min(100, jobView.progress))} className="mt-2" />
                  <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 font-mono text-[10px] text-muted-foreground">
                    <span>{jobView.progress.toFixed(1)}%</span>
                    <span>{jobView.cursor_date ? `已跑至 ${jobView.cursor_date}` : '等待首个交易日完成'}</span>
                    {jobView.total_days ? <span>共 {integer(jobView.total_days)} 交易日</span> : null}
                    {jobView.error ? <span className="text-destructive">{jobView.error}</span> : null}
                  </div>
                </div>
              )}
            </form>
          </Panel>
        )}

        {workspaceTab === 'reports' && (
          viewingReport ? (
            reportLoading ? <Panel><Loading label="正在读取回测报告" /></Panel> : report && metrics ? (
              <div>
                <div className="mb-2 flex items-center justify-between gap-2">
                  <Button variant="outline" size="sm" type="button" onClick={closeDetail}><ArrowLeft />返回报告列表</Button>
                </div>
                <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
                  <div>
                    <div className="mb-1 flex flex-wrap items-center gap-2 font-mono text-[10px] tracking-wide text-muted-foreground">
                      <Badge tone="indigo">{statusLabel(report.status)}</Badge>
                      <Badge tone={reportDailySourceTone} title={reportDailySourceTitle}>数据源 {reportDailySource}</Badge>
                      {isManualReport && <Badge tone="green"><Sparkles className="size-3" />{isRandomReport ? '随机选股' : '手工选股'}</Badge>}
                      <span className="inline-flex items-center gap-1">REPORT / {report.id.slice(0, 8).toUpperCase()}<CopyIdButton id={report.id} /></span>
                    </div>
                    {renamingReport ? (
                      <div className="flex flex-wrap items-center gap-2">
                        <Input
                          value={renameValue}
                          onChange={(event) => setRenameValue(event.target.value)}
                          onKeyDown={(event) => {
                            if (event.key === 'Enter') { event.preventDefault(); void submitRename(); }
                            if (event.key === 'Escape') { event.preventDefault(); cancelRename(); }
                          }}
                          placeholder="报告名称"
                          aria-label="报告名称"
                          maxLength={200}
                          className="h-8 w-64 text-base font-semibold"
                          autoFocus
                        />
                        <Button variant="outline" size="sm" onClick={() => void submitRename()} disabled={renaming}>
                          {renaming ? <Loader2 className="animate-spin" /> : null}{renaming ? '保存中' : '保存'}
                        </Button>
                        <Button variant="ghost" size="sm" onClick={cancelRename} disabled={renaming}>取消</Button>
                      </div>
                    ) : (
                      <h2 className="group flex items-center gap-2 text-xl font-semibold tracking-tight">
                        {report.name}
                        <button
                          type="button"
                          onClick={startRename}
                          title="重命名报告"
                          aria-label="重命名报告"
                          className="rounded p-1 text-muted-foreground opacity-60 transition hover:bg-accent hover:text-foreground hover:opacity-100"
                        >
                          <Pencil className="size-3.5" />
                        </button>
                      </h2>
                    )}
                    <p className="mt-1 text-[12px] text-muted-foreground">
                      生成于 {dateTime(report.created_at)} · 初始资金 {money(metrics.initial_cash, 0)}
                      {isRandomReport
                        ? (manualBoards.length > 0 ? <> · 板块 {manualBoards.join(' / ')}</> : null)
                        : (isManualReport && manualSymbols.length > 0 && <> · 标的 {manualSymbols.map((symbol) => displaySymbol(symbol)).join(' / ')}</>)}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button variant="outline" size="sm" type="button" onClick={openReportPresetDialog}><Save />保存为配置</Button>
                    <Button variant="outline" size="sm" onClick={() => applyReportToForm(report)}><FlaskConical />带入回测</Button>
                    <Button variant="outline" size="sm" onClick={() => void exportCsv('trades')} disabled={exporting !== null}><ArrowDownToLine />{exporting === 'trades' ? '导出中' : '导出成交'}</Button>
                    <Button variant="outline" size="sm" onClick={() => void exportCsv('orders')} disabled={exporting !== null}><ArrowDownToLine />{exporting === 'orders' ? '导出中' : '导出委托'}</Button>
                    <Button variant="outline" size="sm" onClick={() => { window.location.hash = `#/backtest/${encodeURIComponent(report.id)}/perf`; }}><Gauge />耗时分析</Button>
                    <Button variant="destructive" size="sm" onClick={() => setPendingDelete({ id: report.id, name: report.name })} disabled={deletingId === report.id}><Trash2 />{deletingId === report.id ? '删除中' : '删除报告'}</Button>
                  </div>
                </div>

                <MetricGrid columns={6}>
                  <Metric label="总收益率" value={signedPercent(metrics.total_return)} tone={metrics.total_return >= 0 ? 'positive' : 'negative'} sub={<span className="whitespace-normal break-words">{`期末权益 ${money(metrics.final_equity)}`}{metrics.profit_withdrawn ? ` · 盈利出金 ${money(metrics.profit_withdrawn)}` : ''}</span>} />
                  <Metric label="年化收益率（TWR 口径）" value={signedPercent(cf.annualized_return)} tone={cf.annualized_return >= 0 ? 'positive' : 'negative'} title={metrics.xirr_annualized != null ? `XIRR ${signedPercent(metrics.xirr_annualized)}：资金加权年化收益率（按每笔资金实际进出时点折算，反映真实资金的时间价值；与 TWR 时间加权口径互为补充）` : undefined} />
                  <Metric label="最大回撤（TWR 口径）" value={percent(Math.abs(cf.max_drawdown))} tone="negative" title="TWR 口径剔除提现台阶，只反映真实投资亏损的回撤；权益曲线图上的「回撤（含提现）」含提现造成的权益台阶，两者数值会不同（本报告：不含提现 16.75% / 含提现 23.50%）" sub="剔除提现台阶" />
                  <Metric label="夏普比率（TWR 口径）" value={number(cf.sharpe_ratio)} title="TWR 口径夏普＝年化收益 / 年化波动率，剔除提现台阶；含提现口径夏普见「本轮风险诊断」。" />
                  {(() => {
                    // 三口径胜率并列：账户（pnl，含 ETF）/ 选股（stock_pnl，剔 ETF）/
                    // ETF（beta 腿自己的平仓回合）。分母各不相同，sub 里分别标注。
                    const parts: string[] = [`${metrics.closed_rounds} / ${metrics.total_rounds} 轮已结束`];
                    if (metrics.stock_win_rate != null) {
                      parts.push(`选股 ${percent(metrics.stock_win_rate)}`);
                    }
                    if (metrics.beta_win_rate != null) {
                      parts.push(`ETF ${percent(metrics.beta_win_rate)}（${integer(metrics.beta_sell_wins ?? 0)}/${integer(metrics.beta_sell_rounds ?? 0)} 回合）`);
                    }
                    return (
                      <Metric
                        label="轮次胜率"
                        value={percent(metrics.win_rate)}
                        title="账户口径胜率（按轮次 pnl，含 ETF 腿盯市盈亏）。ETF beta 腿跨轮独立持有，其盈亏会记进轮次 pnl——故并列给出剔 ETF 的「选股胜率」与 ETF 腿自己的「交易回合胜率」，三者分母不同。"
                        sub={<span className="whitespace-normal break-words">{parts.join(' · ')}</span>}
                      />
                    );
                  })()}
                  <Metric label="净利润" value={signedMoney(metrics.net_profit)} tone={metrics.net_profit >= 0 ? 'positive' : 'negative'} sub={<span className="whitespace-normal break-words">{`${integer(metrics.total_trades)} 笔成交 · PF ${number(metrics.profit_factor)}`}{metrics.repo_income_total ? ` · 逆回购 ${signedMoney(metrics.repo_income_total)}` : ''}</span>} />
                </MetricGrid>

                {/* 买入持有基准：单独成框，给出各基准区间收益与相对策略的超额 */}
                {(metrics.buy_hold_benchmarks?.length || metrics.buy_hold_return != null) && (
                  <div className="mb-3 rounded-xl border bg-card px-3.5 py-3">
                    <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                      <span className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-foreground"><BarChart3 className="size-3.5 text-muted-foreground" />买入持有基准</span>
                      {(metrics.buy_hold_benchmarks?.length ? metrics.buy_hold_benchmarks : []).map((b) => {
                        const excess = metrics.total_return - b.return;
                        return (
                          <span key={b.symbol} className="inline-flex items-baseline gap-1.5 text-[11px]">
                            <span className="text-muted-foreground">{b.symbol === '组合' ? '双创' : b.label}</span>
                            <b className={cn('font-mono', b.return >= 0 ? 'text-success' : 'text-destructive')}>{signedPercent(b.return)}</b>
                            <span className="text-[10px] text-muted-foreground">超额 {signedPercent(excess)}</span>
                          </span>
                        );
                      })}
                      {!metrics.buy_hold_benchmarks?.length && metrics.buy_hold_return != null && (
                        <span className="inline-flex items-baseline gap-1.5 text-[11px]">
                          <span className="text-muted-foreground">基准</span>
                          <b className={cn('font-mono', metrics.buy_hold_return >= 0 ? 'text-success' : 'text-destructive')}>{signedPercent(metrics.buy_hold_return)}</b>
                          <span className="text-[10px] text-muted-foreground">超额 {signedPercent(metrics.total_return - metrics.buy_hold_return)}</span>
                        </span>
                      )}
                      <span className="ml-auto text-[10px] text-muted-foreground">同期买入持有 · 正超额＝策略跑赢基准</span>
                    </div>
                  </div>
                )}

                <div className="mb-3 grid gap-3 xl:grid-cols-[minmax(0,1fr)_300px] xl:grid-rows-[auto_auto]">
                  <Panel className="xl:col-start-1 xl:row-start-1" title="权益与风险轨迹" description="账户权益、持仓占用与回撤随时间的变化" action={<div className="flex items-center gap-2 text-[10px] text-muted-foreground"><span className="inline-flex items-center gap-1"><i className="size-1.5 rounded-full bg-primary" />账户权益</span><span className="inline-flex items-center gap-1"><i className="size-1.5 rounded-full bg-[#64748b]" />账户权益（含出金）</span><span className="inline-flex items-center gap-1"><i className="size-1.5 rounded-full bg-[#b45309]" />持仓市值（实际占用资金）</span>{hasBetaCurve && <span className="inline-flex items-center gap-1"><i className="size-1.5 rounded-full bg-[#138064]" />ETF beta 市值</span>}<span className="inline-flex items-center gap-1"><i className="size-1.5 rounded-full bg-success" />回撤</span></div>}>
                    <div className="h-[320px] w-full">
                      {report.equity_curve.length > 0 ? (
                        <ResponsiveContainer width="100%" height="100%">
                          <ComposedChart data={report.equity_curve} margin={{ top: 12, right: 4, left: 4, bottom: 0 }}>
                            <defs><linearGradient id="equityFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="#5046d8" stopOpacity={0.14} /><stop offset="100%" stopColor="#5046d8" stopOpacity={0} /></linearGradient></defs>
                            <CartesianGrid stroke="#ececf1" strokeDasharray="3 4" vertical={false} />
                            <XAxis dataKey="date" tickFormatter={(value: string) => value.slice(5, 10)} tick={{ fill: '#85858f', fontSize: 11 }} axisLine={false} tickLine={false} minTickGap={48} dy={8} />
                            <YAxis yAxisId="money" tickFormatter={(value: number) => `${(value / 10000).toFixed(0)}万`} tick={{ fill: '#85858f', fontSize: 11 }} axisLine={false} tickLine={false} width={52} domain={['auto', 'auto']} />
                            <YAxis yAxisId="drawdown" orientation="right" tickFormatter={(value: number) => `${(value * 100).toFixed(0)}%`} tick={{ fill: '#9a9aa3', fontSize: 11 }} axisLine={false} tickLine={false} width={42} domain={['auto', 0]} />
                            <Tooltip content={({ active, payload, label }) => {
                              if (!active || !payload?.length) return null;
                              const point = payload[0].payload as EquityPoint;
                              const rows: [string, string][] = [
                                ['账户权益', money(point.equity)],
                                ['账户权益（含出金）', money(point.equity_incl_withdrawal)],
                                ['持仓市值（实际占用）', money(point.market_value)],
                                ...(point.beta_value != null ? [
                                  ['其中：ETF beta 市值', money(point.beta_value)] as [string, string],
                                  ...(point.beta_primary_value != null ? [['  · 主腿 ETF', money(point.beta_primary_value)] as [string, string]] : []),
                                  ...(point.beta_defensive_value != null ? [['  · 补位 ETF', money(point.beta_defensive_value)] as [string, string]] : []),
                                  ['其中：个股市值', money(Math.max(0, (point.market_value ?? 0) - point.beta_value))] as [string, string],
                                ] : []),
                                ['实际投入（个股永久仓成本）', money(point.invested)],
                                ['可用现金', money(point.cash)],
                                ['回撤（含提现）', percent(point.drawdown)],
                                ['持仓数量', integer(point.position_qty)],
                              ];
                              return <div className="rounded-lg border bg-popover p-3 text-xs shadow-md"><strong className="block text-foreground">{label}</strong>{rows.map(([k, v]) => <div key={k} className="mt-1 flex items-center justify-between gap-4"><span className="text-muted-foreground">{k}</span><b className="font-mono text-foreground">{v}</b></div>)}</div>;
                            }} />
                            <Area yAxisId="money" type="monotone" dataKey="equity" stroke="#5046d8" strokeWidth={2.2} fill="url(#equityFill)" activeDot={{ r: 4, fill: '#5046d8', stroke: '#fff', strokeWidth: 2 }} />
                             <Line yAxisId="money" type="monotone" dataKey="equity_incl_withdrawal" stroke="#64748b" strokeWidth={1.6} strokeDasharray="6 4" dot={false} />
                             <Line yAxisId="money" type="monotone" dataKey="market_value" stroke="#b45309" strokeWidth={1.5} dot={false} strokeDasharray="5 4" />
                             {hasBetaCurve && <Line yAxisId="money" type="monotone" dataKey="beta_value" stroke="#138064" strokeWidth={1.2} dot={false} strokeDasharray="2 3" />}
                             <Line yAxisId="drawdown" type="stepAfter" dataKey="drawdown" stroke="#138064" strokeWidth={1.4} dot={false} />
                          </ComposedChart>
                        </ResponsiveContainer>
                      ) : <EmptyState compact title="暂无权益曲线" description="报告未返回可绘制的时序数据。" />}
                    </div>
                    <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted-foreground"><span>左轴：资金（万元） · 右轴：回撤（%，含提现）</span><span>期末 {report.equity_curve[report.equity_curve.length - 1]?.date || '—'}</span></div>
                  </Panel>

                  <Panel className="xl:col-start-2 xl:row-start-1 xl:row-span-2" contentClassName="flex-1 flex flex-col" title="本轮风险诊断" description="从资金占用到尾部风险的横向检查" action={<ShieldAlert className="size-4" />}>
                    <div className="flex flex-1 flex-col gap-1.5">
                      {[
                        { icon: WalletCards, label: '最大资金投入', value: money(metrics.max_invested), note: '峰值占用' },
                        { icon: TrendingDown, label: '最大浮亏', value: money(metrics.max_float_loss), note: '未实现口径', tone: 'text-success' },
                        { icon: RotateCcw, label: '做 T 净贡献', value: signedMoney(metrics.t_net_profit), note: `${integer(metrics.t_trade_count)} 笔`, tone: metrics.t_net_profit >= 0 ? 'text-destructive' : 'text-success' },
                        // 逆T（先卖后买）净贡献：仅当报告带逆T数据时展示，避免旧报告/未开逆T显示 0 干扰
                        ...(((metrics.reverse_t_trade_count ?? 0) > 0 || (metrics.reverse_t_net_profit ?? 0) !== 0) ? [{ icon: RefreshCw, label: '逆 T 净贡献', value: signedMoney(metrics.reverse_t_net_profit ?? 0), note: `${integer(metrics.reverse_t_trade_count)} 笔`, tone: (metrics.reverse_t_net_profit ?? 0) >= 0 ? 'text-destructive' : 'text-success' }] : []),
                        ...(betaInfo?.enabled ? [{ icon: Layers3, label: 'ETF beta 净贡献', value: signedMoney(Number(betaInfo.pnl ?? 0)), note: `${integer(Number(betaInfo.trade_count ?? 0))} 笔 · ${betaInfo.exit_reason || '持仓中'}`, tone: Number(betaInfo.pnl ?? 0) >= 0 ? 'text-destructive' : 'text-success' }] : []),
                        { icon: CircleDollarSign, label: '累计交易费用', value: money(metrics.total_fees), note: '五項分项相加，滑点另计' },
                        ...(metrics.total_withdrawn != null ? [{ icon: Landmark, label: '累计提现', value: money(metrics.total_withdrawn), note: `${metrics.withdrawn_count ? `${integer(metrics.withdrawn_count)} 笔` : '未提取'}${metrics.profit_withdrawn != null && metrics.profit_withdrawn > 0 ? ' · 盈利' : ''}`, tone: (metrics.total_withdrawn ?? 0) > 0 ? 'text-destructive' : undefined }] : []),
                      ].map(({ icon: Icon, label, value, note, tone }) => (
                        <div key={label} className="flex flex-1 flex-col justify-center rounded-lg border bg-card px-2.5 py-2">
                          <div className="flex items-center gap-2">
                            <span className="grid size-7 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground"><Icon className="size-3.5" /></span>
                            <div className="min-w-0 flex-1"><small className="block text-[10px] text-muted-foreground">{label}</small><strong className={cn('block font-mono text-[13px]', tone)}>{value}</strong></div>
                          </div>
                          {note && <div className="mt-1 whitespace-normal break-words text-right text-[10px] text-muted-foreground">{note}</div>}
                        </div>
                      ))}
                      {(() => {
                        const total = exposureTotal;
                        const stock = Math.max(0, exposureStock);
                        const beta = Math.max(0, exposureBeta);
                        const base = Math.max(total, stock + beta, 1e-9);
                        return (
                          <div className="flex flex-1 flex-col justify-center rounded-lg border bg-card px-2.5 py-2" title="平均资金敞口 = 每个交易日 (个股市值 + ETF beta 市值) / 当日权益 的算术平均，空仓日也计入。持有天数占比 = beta 持仓天数 / 回测交易日数。实际平均 ≈ 持有天数占比 × 持仓日平均比例；目标仓位还会被可用现金、择时出场与权益增长摊薄。">
                            <div className="flex items-center gap-2">
                              <span className="grid size-7 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground"><Activity className="size-3.5" /></span>
                              <div className="min-w-0 flex-1">
                                <small className="block text-[10px] text-muted-foreground">平均资金敞口</small>
                                <strong className="block font-mono text-[13px]">{percent(total)}</strong>
                              </div>
                              {exposureTargetPct != null && <span className="text-[10px] text-muted-foreground">目标 ETF {percent(exposureTargetPct, 0)}</span>}
                            </div>
                            <div className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-muted">
                              {stock > 0 && <span className="h-full bg-[#b45309]" style={{ width: `${(stock / base) * 100}%` }} />}
                              {beta > 0 && <span className="h-full bg-primary" style={{ width: `${(beta / base) * 100}%` }} />}
                            </div>
                            <div className="mt-1 flex flex-wrap gap-x-2 text-[10px] text-muted-foreground">
                              <span>个股 {percent(stock)} · ETF {percent(beta)}</span>
                              {metrics.beta_holding_ratio != null && <span>beta 持有 {percent(metrics.beta_holding_ratio)}</span>}
                              {metrics.beta_primary_holding_ratio != null && <span>主腿持有 {percent(metrics.beta_primary_holding_ratio)}</span>}
                              {metrics.idle_ratio != null && <span>完全空仓 {percent(metrics.idle_ratio)}</span>}
                            </div>
                            {hasBetaSplit && (
                              <div className="mt-0.5 text-[10px] text-muted-foreground">
                                主腿 {report?.config?.etf_symbol ?? 'sz.159915'} {metrics.exposure_beta_primary != null ? percent(metrics.exposure_beta_primary) : '—'} · 补位 {metrics.exposure_beta_defensive != null ? percent(metrics.exposure_beta_defensive) : '—'}
                              </div>
                            )}
                          </div>
                        );
                      })()}
                      <div className="mt-1 flex items-center gap-2 pt-1 text-[10px] font-medium text-muted-foreground"><span className="h-px flex-1 bg-border" />风险调整<span className="h-px flex-1 bg-border" /></div>
                      {([
                        { icon: Gauge, label: 'Calmar', value: number(cf.calmar_ratio), note: '年化收益 / 最大回撤（TWR）' },
                        { icon: Waves, label: '波动率', value: percent(cf.volatility), note: 'TWR 日收益年化' },
                        ...(cfa?.sharpe_ratio != null ? [{ icon: Squirrel, label: '夏普（含提现口径）', value: number(metrics.sharpe_ratio), note: '对比顶部 TWR 口径' }] : []),
                      ] as { icon: React.ComponentType<{ className?: string }>; label: string; value: string; note: string; tone?: string }[]).map(({ icon: Icon, label, value, note, tone }) => (
                        <div key={label} className="flex flex-1 flex-col justify-center rounded-lg border bg-card px-2.5 py-2">
                          <div className="flex items-center gap-2">
                            <span className="grid size-7 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground"><Icon className="size-3.5" /></span>
                            <div className="min-w-0 flex-1"><small className="block text-[10px] text-muted-foreground">{label}</small><strong className={cn('block font-mono text-[13px]', tone)}>{value}</strong></div>
                          </div>
                          {note && <div className="mt-1 whitespace-normal break-words text-right text-[10px] text-muted-foreground">{note}</div>}
                        </div>
                      ))}
                    </div>
                    <div className="mt-2 flex items-start gap-1.5 rounded-lg bg-muted/60 px-2.5 py-2 text-[10px] leading-4 text-muted-foreground"><Gauge className="mt-0.5 size-3 shrink-0" /><span>风险表现需结合数据粒度、成交假设与样本区间共同判断。</span></div>
                  </Panel>

                {(() => {
                  const rb = metrics.robustness;
                  const u = metrics.underwater;
                  if (rb == null && u == null) return null;
                  const tiles: { label: string; value: string; note?: string; tone?: string }[] = [];
                  if (rb != null) {
                    tiles.push({ label: '稳健版净利润', value: signedMoney(rb.net_profit), note: `剔最大3笔盈利 ${signedMoney(rb.excluded_top3_win_pnl)} + 最大3笔亏损 ${signedMoney(rb.excluded_top3_loss_pnl)}`, tone: rb.net_profit >= 0 ? 'text-destructive' : 'text-success' });
                    tiles.push({ label: '稳健版总收益', value: signedPercent(rb.total_return), note: `vs 完整 ${signedPercent(metrics.total_return)}` });
                    tiles.push({ label: '稳健版年化', value: signedPercent(rb.annualized_return), note: `vs 完整 ${signedPercent(metrics.annualized_return)}` });
                  }
                  if (u != null) {
                    tiles.push({ label: '最长水下时长', value: `${integer(u.longest_underwater_days)} 交易日`, note: `${shortDate(u.longest_underwater_start)} ~ ${shortDate(u.longest_underwater_end)} · ${integer(u.longest_underwater_calendar_days)} 自然日` });
                    tiles.push({ label: '水下占比', value: percent(u.underwater_ratio), note: `${integer(u.underwater_days)} / ${integer(report.equity_curve.length)} 交易日` });
                    tiles.push({ label: '当前状态', value: u.currently_underwater ? `水下第 ${integer(u.current_drawdown_days)} 日` : '处于峰值上方', tone: u.currently_underwater ? 'text-success' : 'text-foreground' });
                  }
                  const dd = u?.drawdown_depth_distribution ?? null;
                  type DepthKey = 'lte_2pct' | '2_to_5pct' | '5_to_10pct' | 'gt_10pct';
                  // 四档按浅→深排列；某档 0 天仍显示（让人看到「没有深度回撤」也是信息）。
                  const depthRows: { key: DepthKey; label: string; tone: string; bar: string; bucket: DepthBucket }[] = dd
                    ? ([
                        { key: 'lte_2pct', label: '≤2%', tone: 'text-success', bar: 'bg-success' },
                        { key: '2_to_5pct', label: '2–5%', tone: 'text-foreground', bar: 'bg-muted-foreground' },
                        { key: '5_to_10pct', label: '5–10%', tone: 'text-warning', bar: 'bg-warning' },
                        { key: 'gt_10pct', label: '>10%', tone: 'text-destructive', bar: 'bg-destructive' },
                      ] as { key: DepthKey; label: string; tone: string; bar: string }[])
                      .map((row) => ({ ...row, bucket: dd[row.key] }))
                    : [];
                  return (
                    <Panel className="xl:col-start-1 xl:row-start-2" title="稳健性与水下时长" description="剔除极端项后的收益成色 · 净值曲线在水下的时长分布" action={<ShieldCheck className="size-4" />}>
                      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                        {tiles.map((tile) => (
                          <div key={tile.label} className="rounded-lg border bg-card px-2.5 py-2">
                            <small className="block text-[10px] text-muted-foreground">{tile.label}</small>
                            <strong className={cn('block font-mono text-[13px]', tile.tone)}>{tile.value}</strong>
                            <span className="mt-0.5 block text-[10px] leading-4 text-muted-foreground">{tile.note}</span>
                          </div>
                        ))}
                      </div>
                      {depthRows.length > 0 && (
                        <div className="mt-3 rounded-lg border bg-card px-2.5 py-2">
                          <div className="mb-1.5 flex items-center justify-between gap-2">
                            <small className="text-[10px] text-muted-foreground">水下深度分布 · 水下日按回撤深度拆分</small>
                            <span className="text-[10px] text-muted-foreground">共 {integer(u!.underwater_days)} 个水下交易日</span>
                          </div>
                          <div className="space-y-1">
                            {depthRows.map(({ key, label, tone, bar, bucket }) => {
                              const days = bucket.days;
                              // 条宽按「占全部交易日」比例，直观看到每档在整体里的分量。
                              const widthPct = Math.max(days > 0 ? 1 : 0, bucket.pct_of_trading * 100);
                              return (
                                <div key={key} className="flex items-center gap-2">
                                  <span className={cn('w-12 shrink-0 text-right font-mono text-[10px]', tone)}>{label}</span>
                                  <div className="h-1.5 flex-1 overflow-hidden rounded bg-muted">
                                    <div className={cn('h-full rounded', bar)} style={{ width: `${widthPct}%` }} />
                                  </div>
                                  <span className="min-w-24 shrink-0 whitespace-nowrap text-right font-mono text-[10px] text-muted-foreground">
                                    {integer(days)} 天 · {percent(bucket.pct_of_underwater)}
                                  </span>
                                </div>
                              );
                            })}
                          </div>
                          <div className="mt-1.5 text-[10px] leading-4 text-muted-foreground">
                            占比口径：条长=占全部交易日，右侧 %=占全部水下日。深档越少说明「水下」多为峰值附近浅晃，而非深度回撤。
                          </div>
                        </div>
                      )}
                    </Panel>
                  );
                })()}
                </div>

                <Panel className="mb-3" title="滚动 3 年收益率" description="每个交易日回溯 3 个自然年到最近交易日，TWR 口径（加回提现）· 列表「当前滚动3年」即曲线终点" action={<TrendingDown className="size-4" />}>
                  {rolling3yLoading ? (
                    <Loading label="正在计算滚动 3 年序列" />
                  ) : rolling3y == null || rolling3y.items.length === 0 ? (
                    <EmptyState compact title="暂无滚动 3 年数据" description="报告区间不足 3 年，或缺少可计算的日净值序列。" />
                  ) : (
                    <>
                      <div className="mb-3 flex flex-wrap items-center gap-x-5 gap-y-1 rounded-lg bg-muted/40 px-3 py-2 text-[11px] text-muted-foreground">
                        <span>窗口数 <strong className="font-mono text-foreground">{integer(rolling3y.items.length)}</strong></span>
                        <span>当前 <strong className={cn('font-mono', (rolling3y.current_return ?? 0) >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(rolling3y.current_return)}</strong></span>
                        <span>最优 <strong className="font-mono text-destructive">{signedPercent(Math.max(...rolling3y.items.map((p) => p.return_rate)))}</strong></span>
                        <span>最差 <strong className="font-mono text-success">{signedPercent(Math.min(...rolling3y.items.map((p) => p.return_rate)))}</strong></span>
                        <span className="ml-auto">口径 {rolling3y.caliber} · 区间 {rolling3y.items[0]?.date} ~ {rolling3y.items[rolling3y.items.length - 1]?.date}</span>
                      </div>
                      <div className="h-[180px] w-full">
                        <ResponsiveContainer width="100%" height="100%">
                          <ComposedChart data={rolling3y.items} margin={{ top: 8, right: 8, left: 4, bottom: 0 }}>
                            <CartesianGrid stroke="#ececf1" strokeDasharray="3 4" vertical={false} />
                            <XAxis dataKey="date" tickFormatter={(value: string) => value.slice(0, 7)} tick={{ fill: '#85858f', fontSize: 10 }} axisLine={false} tickLine={false} minTickGap={40} dy={6} />
                            <YAxis tickFormatter={(value: number) => `${(value * 100).toFixed(0)}%`} tick={{ fill: '#85858f', fontSize: 10 }} axisLine={false} tickLine={false} width={44} />
                            <Tooltip content={({ active, payload }) => {
                              const point = active && payload?.length ? payload[0].payload as Rolling3yPoint : null;
                              return point ? <div className="rounded-lg border bg-popover p-3 text-xs shadow-md"><strong className="block text-foreground">{point.start_date} → {point.date}</strong><div className="mt-1 flex items-center justify-between gap-4"><span className="text-muted-foreground">滚动3年收益（TWR）</span><b className={cn('font-mono', point.return_rate >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(point.return_rate)}</b></div></div> : null;
                            }} />
                            <ReferenceLine y={0} stroke="#c9c9d1" />
                            <Area type="monotone" dataKey="return_rate" stroke="#5046d8" strokeWidth={1.8} fill="#5046d8" fillOpacity={0.1} dot={false} isAnimationActive={false} />
                          </ComposedChart>
                        </ResponsiveContainer>
                      </div>
                      <div className="mt-2 text-[10px] text-muted-foreground">起点按自然年回溯、取不晚于目标日的最后一个交易日；提现视为外部现金流加回（TWR），与列表列同源。鼠标悬停曲线可看每个窗口的起止日与收益。</div>
                    </>
                  )}
                </Panel>

                {monthly.length > 0 && (
                  <Panel className="mb-3" title="每月盈亏" description={`按自然月汇总账户权益变动（含未实现盈亏与手续费）· 共 ${monthly.length} 个月 · 红涨绿跌`} action={<CalendarDays className="size-4" />}>
                    <div className="mb-2 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg bg-muted/40 px-2.5 py-1.5 text-[11px] text-muted-foreground">
                      <span>盈利月 <strong className="font-mono text-destructive">{monthlySummary.wins}</strong></span>
                      <span>亏损月 <strong className="font-mono text-success">{monthlySummary.losses}</strong></span>
                      <span>月胜率 <strong className="font-mono text-foreground">{percent(monthlySummary.winRate)}</strong></span>
                      <span>月均盈亏 <strong className={cn('font-mono', monthlySummary.average >= 0 ? 'text-destructive' : 'text-success')}>{signedMoney(monthlySummary.average)}</strong></span>
                      <span>最佳月 <strong className="font-mono text-destructive">{monthlySummary.best?.month || '—'} {monthlySummary.best ? signedMoney(monthlySummary.best.pnl) : ''}</strong></span>
                      <span>最差月 <strong className="font-mono text-success">{monthlySummary.worst?.month || '—'} {monthlySummary.worst ? signedMoney(monthlySummary.worst.pnl) : ''}</strong></span>
                    </div>
                    <div className="h-[220px] w-full">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={monthly} margin={{ top: 8, right: 4, left: 4, bottom: 0 }}>
                          <CartesianGrid stroke="#ececf1" strokeDasharray="3 4" vertical={false} />
                          <XAxis dataKey="month" tickFormatter={shortMonth} tick={{ fill: '#85858f', fontSize: 10 }} axisLine={false} tickLine={false} minTickGap={28} dy={6} />
                          <YAxis tickFormatter={(value: number) => `${(value / 10000).toFixed(0)}万`} tick={{ fill: '#85858f', fontSize: 11 }} axisLine={false} tickLine={false} width={52} domain={['auto', 'auto']} />
                          <ReferenceLine y={0} stroke="#c9c9d2" strokeWidth={1} />
                          <Tooltip cursor={{ fill: '#f4f4f7' }} content={({ active, payload }) => {
                            const item = active && payload?.length ? (payload[0].payload as MonthlyPnl) : null;
                            return item ? <div className="rounded-lg border bg-popover p-3 text-xs shadow-md"><strong className="block text-foreground">{item.month}</strong>{[['净盈亏', signedMoney(item.pnl)], ['收益率', signedPercent(item.return_rate)], ['基期权益', money(item.start_equity, 0)], ['月末权益', money(item.end_equity, 0)], ['交易日', `${integer(item.trading_days)} 天`], ['当月最大回撤', drawdownLabel(item.max_drawdown)], ['累计收益率', signedPercent(item.cumulative_return)]].map(([k, v]) => <div key={String(k)} className="mt-1 flex items-center justify-between gap-4"><span className="text-muted-foreground">{k}</span><b className="font-mono text-foreground">{v}</b></div>)}</div> : null;
                          }} />
                          <Bar dataKey="pnl" maxBarSize={28} radius={[2, 2, 0, 0]}>
                            {monthly.map((item) => <Cell key={item.month} fill={item.pnl >= 0 ? '#cc454c' : '#138064'} />)}
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted-foreground"><span>柱高＝当月净盈亏（元），向上盈利 / 向下亏损</span><span>月度盈亏基于每月最后一个交易日权益，不含外部资金进出</span></div>
                    <Table className="mt-2">
                      <TableHeader><TableRow><TableHead>月份</TableHead><TableHead className="text-right">净盈亏</TableHead>{hasRepoIncome && <TableHead className="text-right">逆回购收益</TableHead>}<TableHead className="text-right">收益率</TableHead><TableHead className="text-right">交易日</TableHead><TableHead className="text-right">当月最大回撤</TableHead><TableHead className="text-right">累计收益率</TableHead></TableRow></TableHeader>
                      <TableBody>
                        {monthRows.map((item) => (
                          <TableRow
                            key={item.month}
                            onClick={hasRepoIncome ? () => { setRepoPage(1); setRepoMonth(item.month); } : undefined}
                            className={hasRepoIncome ? 'cursor-pointer' : undefined}
                            title={hasRepoIncome ? '点击查看该月逆回购每日明细' : undefined}
                          >
                            <TableCell><strong className="font-mono text-[12px]">{item.month}</strong></TableCell>
                            <TableCell className={cn('text-right font-mono text-[12px]', item.pnl >= 0 ? 'text-destructive' : 'text-success')}>{signedMoney(item.pnl)}</TableCell>
                            {hasRepoIncome && <TableCell className="text-right font-mono text-[12px] text-muted-foreground">{signedMoney(item.repo_income)}</TableCell>}
                            <TableCell className={cn('text-right font-mono text-[12px]', item.return_rate >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(item.return_rate)}</TableCell>
                            <TableCell className="text-right font-mono text-[12px]">{integer(item.trading_days)}</TableCell>
                            <TableCell className="text-right font-mono text-[12px] text-muted-foreground">{drawdownLabel(item.max_drawdown)}</TableCell>
                            <TableCell className={cn('text-right font-mono text-[12px]', item.cumulative_return >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(item.cumulative_return)}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                    <div className="pt-3"><PaginationBar page={safeMonthPage} pageSize={monthPageSize} total={monthly.length} totalPages={monthPageCount} onPageChange={setMonthPage} onPageSizeChange={(size) => { setMonthPageSize(size); setMonthPage(1); }} pageSizeOptions={[12, 24, 36, 60]} /></div>
                  </Panel>
                )}

                {/* 逆回购每日明细弹窗：点每月盈亏表的月份行打开，按自然月后台分页下发逐日计提。 */}
                <Dialog open={repoMonth !== null} onOpenChange={(open) => { if (!open) setRepoMonth(null); }}>
                  <DialogContent className="max-w-2xl">
                    <DialogHeader>
                      <DialogTitle>{repoMonth} 逆回购每日明细</DialogTitle>
                      <DialogDescription>闲置资金逆回购盘后逐日计提 · 当日收益已计入当月净盈亏</DialogDescription>
                    </DialogHeader>
                    <div className="mb-2 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg bg-muted/40 px-2.5 py-1.5 text-[11px] text-muted-foreground">
                      <span>当月合计收益 <strong className={cn('font-mono', (monthly.find((m) => m.month === repoMonth)?.repo_income ?? 0) > 0 ? 'text-destructive' : 'text-foreground')}>{signedMoney(monthly.find((m) => m.month === repoMonth)?.repo_income)}</strong></span>
                      <span>计提天数 <strong className="font-mono text-foreground">{integer(repoData?.total ?? 0)}</strong></span>
                    </div>
                    <Table>
                      <TableHeader><TableRow><TableHead>日期</TableHead><TableHead className="text-right">闲置资金</TableHead><TableHead className="text-right">年化收益率</TableHead><TableHead className="text-right">当日收益</TableHead></TableRow></TableHeader>
                      <TableBody>
                        {(repoData?.items.length ?? 0) === 0 ? (
                          <TableEmpty colSpan={4} message="该月没有逆回购计提日（未开启或闲置资金为 0）" />
                        ) : repoData?.items.map((row) => (
                          <TableRow key={row.date}>
                            <TableCell className="font-mono text-[12px]">{shortDate(row.date)}</TableCell>
                            <TableCell className="text-right font-mono text-[12px]">{money(row.idle_cash, 0)}</TableCell>
                            <TableCell className="text-right font-mono text-[12px] text-muted-foreground">{percent(row.rate)}</TableCell>
                            <TableCell className={cn('text-right font-mono text-[12px]', row.income > 0 ? 'text-destructive' : 'text-success')}>{signedMoney(row.income)}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                    {repoData && repoData.total > repoData.page_size && (
                      <div className="pt-3"><PaginationBar page={repoData.page} pageSize={repoData.page_size} total={repoData.total} totalPages={repoData.total_pages} onPageChange={setRepoPage} disabled={repoLoading} /></div>
                    )}
                  </DialogContent>
                </Dialog>

                <Panel className="mb-3" title="数据血缘与口径" description="本报告基于后端实际返回的数据元信息" action={<Layers3 className="size-4" />}>
                  <div className="mb-2 flex flex-wrap gap-1.5"><Badge tone={reportDailySourceTone} title={reportDailySourceTitle}>{reportDailySource} 日线</Badge>{reportIntradaySource && <Badge tone="indigo">{reportIntradaySource} 5分钟</Badge>}{reportIndexSource && <Badge tone="green">指数大盘门</Badge>}{reportSynthetic && <SyntheticNotice compact />}</div>
                  {isManualReport && (
                    <div className="mb-2 rounded-lg border border-primary/15 bg-accent/30 px-2.5 py-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone="indigo"><Sparkles className="size-3" />{isRandomReport ? '随机选股' : '手工选股'}</Badge>
                        {isRandomReport ? (
                          <>
                            {manualBoards.map((board) => <Badge key={board}>{board}</Badge>)}
                            <span className="text-[10px] text-muted-foreground">
                              随机池 {randomPoolSize != null ? `${integer(Number(randomPoolSize))} 只` : '—'}
                              {typeof randomSeedUsed === 'number' ? ` · seed ${randomSeedUsed}` : ' · 自动种子'}
                            </span>
                          </>
                        ) : manualSymbols.map((symbol) => <Badge key={symbol}>{displaySymbol(symbol)}</Badge>)}
                        {manualIndexGate === 'off'
                          ? <Badge tone="amber">大盘门关闭</Badge>
                          : manualIndexGate === 'auto' ? <Badge tone="green">大盘门自动</Badge> : null}
                        {manualInfo?.reentry_policy && <span className="text-[10px] text-muted-foreground">再入场：{String(manualInfo.reentry_policy)}</span>}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted-foreground">
                        {manualFirstEntry && (
                          <span>
                            {manualFirstEntry.filled === false
                              ? `起始日尝试建仓未成交（${manualFirstEntry.date ? shortDate(String(manualFirstEntry.date)) : '起始日'} · ${manualFirstEntry.symbol ? displaySymbol(String(manualFirstEntry.symbol)) : '—'}，原因见下方提醒）`
                              : <>
                                  {manualFirstEntry.forced ? '强制首仓' : '首仓'} {manualFirstEntry.date ? shortDate(String(manualFirstEntry.date)) : '—'}
                                  {manualFirstEntry.symbol ? ` · ${displaySymbol(String(manualFirstEntry.symbol))}` : ''}
                                  {manualFirstEntry.price_mode ? ` · ${manualFirstEntry.price_mode === 'open' ? '起始日开盘价' : String(manualFirstEntry.price_mode)}` : ''}
                                  {typeof manualFirstEntry.fill_price === 'number' ? ` · 成交 ${money(Number(manualFirstEntry.fill_price))}` : ''}
                                  {manualFirstEntry.gate_bypassed ? ' · 不过大盘门' : ''}
                                </>}
                          </span>
                        )}
                        {manualCoverageText && <span>数据覆盖 {manualCoverageText}</span>}
                        {manualInfo?.selection && !isRandomReport && <span>选股快照已记录</span>}
                        {isRandomReport && <span>每轮标的见下方「轮次轨迹」</span>}
                      </div>
                    </div>
                  )}
                  {Object.keys(report.data_info || {}).length > 0 && <div className="grid gap-1.5 sm:grid-cols-2 xl:grid-cols-3">{Object.entries(report.data_info).map(([key, value]) => <div key={key} className="flex items-center justify-between gap-3 rounded-md bg-muted/40 px-2 py-1 text-[10px]"><span className="text-muted-foreground">{key}</span><strong className="truncate font-mono text-foreground" title={typeof value === 'object' ? JSON.stringify(value) : String(value)}>{typeof value === 'object' ? JSON.stringify(value) : String(value)}</strong></div>)}</div>}
                  {visibleWarnings.length > 0 ? (
                    <Alert className="mt-2 border-warning/25 bg-warning/5 text-warning">
                      <AlertTriangle />
                      <AlertTitle>数据与近似口径提醒</AlertTitle>
                      <AlertDescription className="text-warning/80"><ul className="list-disc space-y-0.5 pl-4">{visibleWarnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul></AlertDescription>
                    </Alert>
                  ) : <div className="mt-2 flex items-center gap-1.5 text-[10px] text-muted-foreground"><FlaskConical className="size-3.5" />后端未返回额外警告；仍请留意日线无法还原精确 tick 成交路径。</div>}
                </Panel>

                {isFunnel && trailData && trailData.total > 0 && (
                  <Panel
                    className="mb-3"
                    title={isManualReport ? '轮次轨迹' : '换票轨迹'}
                    description={isRandomReport
                      ? `随机选股每一轮平仓后从 ${manualBoards.length > 0 ? manualBoards.join(' / ') : '所选板块'} 随机选一只标的（每轮标的不同属预期）；连续空仓合并为区间，可展开看逐轮决策日志${trailSummary ? ` · 共 ${integer(trailSummary.rounds)} 轮` : ''}`
                      : isManualReport
                        ? `手工选股按策略条件逐轮建仓 / 清仓（不换票）；连续空仓合并为区间，可展开看逐轮决策日志${trailSummary ? ` · 共 ${integer(trailSummary.rounds)} 轮` : ''}`
                        : `每次清仓后重跑选股漏斗（L0→L4）取当时第一名；连续同因空仓合并为区间，可展开看逐轮决策日志${trailSummary ? ` · 共 ${integer(trailSummary.screens)} 次筛选` : ''}`}
                    action={<div className="flex items-center gap-2">
                      <Button variant="outline" size="sm" className="h-7" type="button" onClick={() => void exportCsv('trail')} disabled={exporting !== null || !report}>
                        <ArrowDownToLine />{exporting === 'trail' ? '导出中' : '导出轨迹'}
                      </Button>
                      <Layers3 className="size-4" />
                    </div>}
                    flush
                  >
                    {trailSummary && (
                      <div className="border-b bg-muted/20 px-4 py-2.5">
                        <div className="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-[11px] text-muted-foreground">
                          {!isManualReport && <span>筛选 <strong className="font-mono text-foreground">{integer(trailSummary.screens)}</strong> 次</span>}
                          <span>{isManualReport ? '轮次' : '换票'} <strong className="font-mono text-foreground">{integer(trailSummary.rounds)}</strong> 轮（已结束 {integer(trailSummary.closed_rounds)}）</span>
                          <span>空仓 <strong className="font-mono text-foreground">{integer(trailSummary.waiting_days)}</strong> 天 · {percent(trailSummary.waiting_ratio)}</span>
                          {(trailSummary.beta_holding_days ?? 0) > 0 && <span>ETF持仓 <strong className="font-mono text-foreground">{integer(trailSummary.beta_holding_days ?? 0)}</strong> 天{trailSummary.beta_pnl != null ? ` · ${signedMoney(trailSummary.beta_pnl)}` : ''}</span>}
                          <span>持仓利用率 <strong className="font-mono text-foreground">{percent(trailSummary.holding_ratio)}</strong>{trailSummary.covered_ratio != null ? <span className="text-muted-foreground"> · 覆盖 {percent(trailSummary.covered_ratio)}</span> : null}</span>
                          <span>轮次胜率 <strong className="font-mono text-foreground">{percent(trailSummary.win_rate)}</strong></span>
                          <span>平均单轮 <strong className={cn('font-mono', (trailSummary.avg_return ?? 0) >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(trailSummary.avg_return)}</strong></span>
                          {trailSummary.avg_entry_delay_days != null && <span>平均建仓延迟 <strong className="font-mono text-foreground">{number(trailSummary.avg_entry_delay_days, 1)}</strong> 天</span>}
                          {trailSummary.longest_wait && (
                            <span>最长空仓 <strong className="font-mono text-foreground">{integer(trailSummary.longest_wait.days)}</strong> 天（{shortDate(trailSummary.longest_wait.start_date)} ~ {shortDate(trailSummary.longest_wait.end_date)}）</span>
                          )}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] text-muted-foreground">
                          {/* 「空仓构成 / 漏斗阶段」是漏斗专属统计：手工选股不换票，只看轮次与交易结果。 */}
                          {!isManualReport && (
                            <span>空仓构成：L0 关门 {integer(trailSummary.gate_closed_days)} 天 · 无候选 {integer(trailSummary.no_candidate_days)} 天{trailStageSummary ? `（${trailStageSummary}）` : ''}</span>
                          )}
                          {/* 退出原因：新后端带逐原因盈亏分解 → 渲染归并分解块（方案A）；
                              旧后端只有纯计数 → 回退原「前 4 名」文字行。 */}
                          {trailSummary.exit_reason_detail && Object.keys(trailSummary.exit_reason_detail).length > 0 ? (
                            <ExitReasonBreakdownPanel
                              detail={trailSummary.exit_reason_detail}
                              closedRounds={trailSummary.closed_rounds}
                              className="w-full basis-full"
                            />
                          ) : (
                            trailExitSummary && <span>退出原因：{trailExitSummary}</span>
                          )}
                        </div>
                      </div>
                    )}
                    <Table>
                      <TableHeader><TableRow>
                        <TableHead className="w-8" />
                        <TableHead>轮次 / 区间</TableHead>
                        <TableHead>标的 / 板块</TableHead>
                        <TableHead>{isManualReport ? '状态' : '门 · 状态'}</TableHead>
                        <TableHead className="text-right">持仓</TableHead>
                        <TableHead className="text-right">收益 / 盈亏</TableHead>
                      </TableRow></TableHeader>
                      <TableBody>
                        {rotationTrail.map((item, index) => {
                          const isBeta = item.kind === 'BETA';
                          const isBetaSpan = item.kind === 'BETA_SPAN';
                          const isWaitingSpan = item.kind === 'WAITING_SPAN';
                          const isSpan = isWaitingSpan || isBetaSpan;
                          const trailKey = isSpan
                            ? `span-${item.start_date}-${index}`
                            : item.round || `row-${item.select_date}-${index}`;
                          const expanded = expandedTrails.has(trailKey);
                          const status = String(item.status || '').toUpperCase();
                          const gateBoards = Object.entries(item.gate?.boards ?? {});
                          const candidates = item.candidates ?? [];
                          // 轮次盈亏拆分（个股腿 / ETF 腿 / 轮内提现 / 轮内逆回购）：仅在读时派生成功后展示。
                          const pnlSplit = !isSpan && item.stock_pnl != null && item.beta_pnl != null
                            ? `个股 ${signedMoney(item.stock_pnl)} · ETF ${signedMoney(item.beta_pnl)}${(item.withdraw_in_round ?? 0) > 0 ? ` · 提现 ${money(item.withdraw_in_round)}` : ''}${(item.repo_in_round ?? 0) > 0 ? ` · 逆回购 ${signedMoney(item.repo_in_round)}` : ''}`
                            : null;
                          return (
                            <Fragment key={trailKey}>
                              <TableRow className={isSpan ? 'bg-muted/25' : ''}>
                                <TableCell><button className="grid size-6 place-items-center rounded text-muted-foreground hover:bg-muted" onClick={() => toggleTrail(trailKey)} aria-label={expanded ? '收起本轮决策日志' : '展开本轮决策日志'} title={expanded ? '收起决策日志' : '查看本轮决策日志'}>{expanded ? <ChevronUp className="size-3.5" /> : <ChevronDown className="size-3.5" />}</button></TableCell>
                                <TableCell className="whitespace-nowrap">
                                  {isBeta || isBetaSpan ? (
                                    <div><Badge tone="indigo">ETF持仓</Badge><small className="mt-0.5 block font-mono text-[10px] text-muted-foreground">{shortDate(item.start_date)} ~ {shortDate(item.end_date)}</small></div>
                                  ) : isSpan ? (
                                    <div><Badge tone="amber">空仓</Badge><small className="mt-0.5 block font-mono text-[10px] text-muted-foreground">{shortDate(item.start_date)} ~ {shortDate(item.end_date)}{isWaitingSpan && item.days != null ? `（${integer(item.days)} 日）` : ''}</small></div>
                                  ) : (
                                    <div><strong className="font-mono text-[11px] text-primary">{item.round || '待建仓'}</strong><small className="mt-0.5 block font-mono text-[10px] text-muted-foreground">{shortDate(item.select_date)}</small></div>
                                  )}
                                </TableCell>
                                <TableCell>
                                  {isBeta || isBetaSpan ? (
                                    <div><span className="text-[11px] text-muted-foreground">ETF持仓覆盖</span><small className="mt-0.5 block text-[10px] text-muted-foreground">{item.beta_symbol ? displaySymbol(item.beta_symbol) : 'beta 腿'}</small></div>
                                  ) : isSpan ? (
                                    isManualReport
                                      ? <div><span className="text-[11px] text-muted-foreground">空仓</span><small className="mt-0.5 block text-[10px] text-muted-foreground">策略条件未满足持有仓位</small></div>
                                      : <div><span className="text-[11px] text-muted-foreground">{item.reason === 'gate_closed' ? 'L0 关门' : '无候选'}</span><small className="mt-0.5 block text-[10px] text-muted-foreground">{trailWaitReason(item)}</small></div>
                                  ) : item.symbol ? (
                                    <div className="max-w-[13rem]">
                                      <div className="flex items-baseline gap-1"><strong className="font-mono text-[12px]" title={item.symbol}>{displaySymbol(item.symbol)}</strong><span className="truncate text-[11px] text-muted-foreground" title={item.name || ''}>{item.name || '—'}</span>{!isManualReport && item.pick_rank != null ? <Badge tone={item.pick_rank === 1 ? 'green' : 'indigo'}>第 {item.pick_rank} 名</Badge> : null}{item.entry_path === 'daily' ? <Badge tone="amber" title={item.entry_no_intraday ? '无5分钟数据降级：首仓走日线收盘信号、次一交易日开盘成交；该轮无盘中做T，加仓均为次日开盘' : '首仓走日线收盘信号、次一交易日开盘成交（发单当日有5分钟数据，尾盘窗口未触发）'}>日线执行</Badge> : null}{item.entry_path === 'manual' ? <Badge tone="neutral" title="回测起始日手工开盘价强制建仓（不过大盘门）">手工建仓</Badge> : null}</div>
                                      <small className="mt-0.5 block text-[10px] text-muted-foreground">{item.board || '—'}{!isManualReport && item.chg20d_at_select != null ? <b className={cn('ml-1 font-mono', item.chg20d_at_select >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(item.chg20d_at_select)}</b> : null}</small>
                                    </div>
                                  ) : <span className="text-[11px] text-muted-foreground">空仓等待</span>}
                                </TableCell>
                                <TableCell className="whitespace-nowrap">
                                  {isBeta || isBetaSpan || isSpan ? (
                                    isManualReport
                                      ? <Badge tone={isBeta || isBetaSpan ? 'indigo' : 'amber'}>{isBeta || isBetaSpan ? 'ETF持仓' : '空仓'}</Badge>
                                      : <Badge tone={item.gate_open ? 'green' : 'amber'}>{item.gate_open ? '开门' : '关门'}</Badge>
                                  ) : (
                                    <div>
                                      <div className="flex items-center gap-1">
                                        <Badge tone={status === 'CLOSED' ? 'green' : status === 'OPEN' ? 'indigo' : 'amber'}>{status === 'CLOSED' ? '已结束' : status === 'OPEN' ? (item.entry_date ? '持仓中' : '待建仓') : '空仓等待'}</Badge>
                                        {!isManualReport && <Badge tone={item.gate_open ? 'green' : 'amber'}>{item.gate_open ? '开门' : '关门'}</Badge>}
                                      </div>
                                      {item.close_reason && <small className="mt-0.5 block text-[10px] text-muted-foreground">{item.close_reason}</small>}
                                    </div>
                                  )}
                                </TableCell>
                                <TableCell className="text-right whitespace-nowrap">
                                  {isSpan ? <span className="text-[11px] text-muted-foreground">—</span> : item.entry_date || item.exit_date ? (
                                    <div>
                                      <span className="font-mono text-[11px]">{item.entry_date ? shortDate(item.entry_date) : '—'} → {item.exit_date ? shortDate(item.exit_date) : '持仓中'}</span>
                                      {item.holding_days != null && <small className="mt-0.5 block text-[10px] text-muted-foreground">持有 {integer(item.holding_days)} 日</small>}
                                    </div>
                                  ) : <span className="text-[11px] text-muted-foreground">—</span>}
                                </TableCell>
                                <TableCell className="text-right whitespace-nowrap">
                                  {isWaitingSpan ? <span className="text-[11px] text-muted-foreground">—</span> : (
                                    <div>
                                      <span className={cn('font-mono text-[12px]', item.return_rate != null && (item.return_rate >= 0 ? 'text-destructive' : 'text-success'))}>{item.return_rate != null ? signedPercent(item.return_rate) : '—'}</span>
                                      <small className={cn('mt-0.5 block font-mono text-[11px]', item.pnl != null && (item.pnl >= 0 ? 'text-destructive' : 'text-success'))}>{item.pnl != null ? signedMoney(item.pnl) : '—'}</small>
                                      {pnlSplit && <small className="mt-0.5 block text-[9px] leading-3 text-muted-foreground">{pnlSplit}</small>}
                                    </div>
                                  )}
                                </TableCell>
                              </TableRow>
                              {expanded && (
                                <TableRow className="bg-muted/20">
                                  <TableCell />
                                  <TableCell colSpan={5}>
                                    <div className="py-1">
                                      {!isManualReport && (
                                        <div className="flex flex-wrap gap-1.5">
                                          {[{ tag: '全市场', value: item.funnel?.universe }, { tag: 'L0 大盘门', value: item.funnel?.after_l0 }, { tag: 'L1 超跌', value: item.funnel?.after_l1 }, { tag: 'L2 否决', value: item.funnel?.after_l2 }, { tag: 'L3 容量', value: item.funnel?.after_l3 }, { tag: '可用候选', value: item.funnel?.eligible }].map((stage) => (
                                            <span key={stage.tag} className="rounded-md border bg-card px-2 py-1 text-[10px]"><small className="mr-1 text-muted-foreground">{stage.tag}</small><strong className="font-mono">{stage.value ?? '—'}</strong></span>
                                          ))}
                                        </div>
                                      )}
                                      {!isManualReport && gateBoards.length > 0 && (
                                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                          <small className="text-muted-foreground">L0 板块门：</small>
                                          {gateBoards.map(([board, entry]) => (
                                            <span key={board} className="rounded-md border bg-card px-2 py-0.5 text-[10px]">
                                              {board} <strong className={cn('font-mono', (entry.ret20 ?? 0) < 0 ? 'text-success' : 'text-destructive')}>{entry.ret20 != null ? signedPercent(entry.ret20) : '—'}</strong>
                                              <small className="ml-1 text-muted-foreground">{entry.open ? '开门' : '关门'}{entry.bypass ? '·超跌旁路' : ''}</small>
                                            </span>
                                          ))}
                                        </div>
                                      )}
                                      {!isManualReport && !isSpan && candidates.length > 0 && (
                                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                          <small className="text-muted-foreground">候选列表（按 Chg20D 升序）：</small>
                                          {candidates.map((candidate, candidateIndex) => (
                                            <span key={candidate.code} className={cn('rounded-md border bg-card px-2 py-0.5 text-[10px]', item.pick_rank === candidateIndex + 1 && 'border-primary/40 bg-primary/10')}>
                                              <small className={cn('mr-1 font-mono', item.pick_rank === candidateIndex + 1 ? 'text-primary' : 'text-muted-foreground')}>第 {candidateIndex + 1} 名</small><strong className="font-mono">{displaySymbol(candidate.code)}</strong> {candidate.name}{item.pick_rank === candidateIndex + 1 ? <small className="ml-1 text-primary">已选中</small> : null}
                                              <span className={cn('ml-1 font-mono', candidate.chg20d >= 0 ? 'text-destructive' : 'text-success')}>{signedPercent(candidate.chg20d)}</span>
                                            </span>
                                          ))}
                                        </div>
                                      )}
                                      {!isSpan && (item.entry_delay_days != null || item.max_invested != null || item.t_net_profit != null || item.stock_pnl != null || item.beta_pnl != null || (item.repo_in_round ?? 0) > 0) && (
                                        <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[10px] text-muted-foreground">
                                          {item.entry_delay_days != null && <span>建仓延迟 <b className="font-mono text-foreground">{integer(item.entry_delay_days)}</b> 天</span>}
                                          {item.max_invested != null && <span>峰值投入 <b className="font-mono text-foreground">{money(item.max_invested)}</b></span>}
                                          {item.t_net_profit != null && <span>做 T 净贡献 <b className="font-mono text-foreground">{signedMoney(item.t_net_profit)}</b></span>}
                                          {item.stock_pnl != null && <span>个股腿盈亏 <b className={cn('font-mono', item.stock_pnl >= 0 ? 'text-destructive' : 'text-success')}>{signedMoney(item.stock_pnl)}</b></span>}
                                          {item.beta_pnl != null && <span>ETF 腿盈亏 <b className={cn('font-mono', item.beta_pnl >= 0 ? 'text-destructive' : 'text-success')}>{signedMoney(item.beta_pnl)}</b></span>}
                                          {(item.withdraw_in_round ?? 0) > 0 && <span>轮内提现 <b className="font-mono text-foreground">{money(item.withdraw_in_round)}</b></span>}
                                          {(item.repo_in_round ?? 0) > 0 && <span>轮内逆回购 <b className="font-mono text-foreground">{signedMoney(item.repo_in_round)}</b></span>}
                                        </div>
                                      )}
                                      {!isSpan && item.close_signal_price != null && (
                                        <div className="mt-1.5 rounded-md border bg-card px-2.5 py-2 text-[10px]">
                                          <small className="block text-muted-foreground">止盈执行诊断（信号 → 成交）</small>
                                          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
                                            {item.close_signal_trigger != null && <span><span className="text-muted-foreground">触发 </span><b className="font-mono text-foreground">{item.close_signal_trigger}</b></span>}
                                            <span><span className="text-muted-foreground">信号价 </span><b className="font-mono text-foreground">{money(item.close_signal_price)}</b>{item.close_signal_return != null && <b className="ml-1 font-mono text-foreground">{signedPercent(item.close_signal_return)}</b>}</span>
                                            {item.close_signal_time != null && <span><span className="text-muted-foreground">信号时间 </span><b className="font-mono text-foreground">{shortDate(item.close_signal_time)}</b></span>}
                                            {item.close_fill_price != null && <span><span className="text-muted-foreground">成交价 </span><b className="font-mono text-foreground">{money(item.close_fill_price)}</b></span>}
                                            {item.close_fill_time != null && <span><span className="text-muted-foreground">成交时间 </span><b className="font-mono text-foreground">{shortDate(item.close_fill_time)}</b></span>}
                                            {item.close_execution_gap != null && <span><span className="text-muted-foreground">执行落差 </span><b className={cn('font-mono', item.close_execution_gap < 0 ? 'text-success' : 'text-muted-foreground')}>{signedPercent(item.close_execution_gap)}</b></span>}
                                            {item.close_round_return != null && <span><span className="text-muted-foreground">轮次收益 </span><b className="font-mono text-foreground">{signedPercent(item.close_round_return)}</b><small className="ml-1 text-muted-foreground">含 ETF 腿与轮内提现</small></span>}
                                            {item.close_return_gap != null && <span><span className="text-muted-foreground">总落差 </span><b className={cn('font-mono', item.close_return_gap < 0 ? 'text-success' : 'text-muted-foreground')}>{signedPercent(item.close_return_gap)}</b></span>}
                                          </div>
                                        </div>
                                      )}
                                      {item.screen_warnings && item.screen_warnings.length > 0 ? <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[10px] text-muted-foreground">{item.screen_warnings.map((warning, wIndex) => <li key={wIndex}>{warning}</li>)}</ul> : <p className="mt-1.5 text-[10px] text-muted-foreground">{isBeta || isBetaSpan ? '该 ETF 持仓区间无额外决策提示。' : isSpan ? '该空仓区间无额外决策提示。' : '本轮选股无逐轮决策提示。'}</p>}
                                      {!isSpan && item.symbol && (
                                        <Button variant="outline" size="sm" className="mt-1.5 h-7" type="button" onClick={() => focusRoundTrades(String(item.symbol), String(item.round ?? ''))}>
                                          <ArrowDownToLine className="rotate-180" />在成交明细中查看
                                        </Button>
                                      )}
                                    </div>
                                  </TableCell>
                                </TableRow>
                              )}
                            </Fragment>
                          );
                        })}
                      </TableBody>
                    </Table>
                    <div className="px-4 pb-4"><PaginationBar page={trailData.page} pageSize={trailData.page_size} total={trailData.total} totalPages={trailData.total_pages} onPageChange={setTrailPage} onPageSizeChange={(size) => { setTrailPageSize(size); setTrailPage(1); }} disabled={trailLoading} /></div>
                  </Panel>
                )}

                <Panel className="mb-3" flush>
                  <div id="backtest-records" className="flex flex-col gap-2 border-b px-4 py-2.5 sm:flex-row sm:items-center sm:justify-between">
                    <Tabs value={tableTab} onValueChange={(value) => setTableTab(value as 'trades' | 'orders' | 'withdrawals')}>
                      <TabsList>
                        <TabsTrigger value="trades">成交明细<span className="ml-1 font-mono text-[10px] text-muted-foreground">{tradesTotal}</span></TabsTrigger>
                        <TabsTrigger value="orders">委托记录<span className="ml-1 font-mono text-[10px] text-muted-foreground">{ordersTotal}</span></TabsTrigger>
                        {withdrawalsTotal > 0 && <TabsTrigger value="withdrawals">提现记录<span className="ml-1 font-mono text-[10px] text-muted-foreground">{withdrawalsTotal}</span></TabsTrigger>}
                      </TabsList>
                    </Tabs>
                    <span className="inline-flex items-center gap-1 text-[10px] text-muted-foreground"><Clock3 className="size-3" />按时间顺序记录</span>
                  </div>
                  {tableTab === 'trades' && tradesTotal > 0 && (
                    <div className="flex flex-col gap-2 border-b bg-muted/20 px-4 py-2.5 lg:flex-row lg:items-center lg:justify-between">
                      <div className="flex flex-wrap items-center gap-2">
                        <SearchInput value={symbolDraft} onChange={setSymbolDraft} onEnter={() => commitSymbol(symbolDraft)} placeholder="标的代码（如 688200）" ariaLabel="按标的筛选成交明细" className="w-48" />
                        <FilterSelect value={tradeFilter.purpose} onValueChange={(value) => updateTradeFilter({ purpose: value })} options={purposeFilterOptions} allLabel="全部用途" ariaLabel="按用途筛选成交明细" className="w-40" />
                        <FilterSelect value={tradeFilter.side} onValueChange={(value) => updateTradeFilter({ side: value })} options={sideFilterOptions} allLabel="全部方向" ariaLabel="按方向筛选成交明细" className="w-36" />
                        <FilterSelect value={tradeFilter.round} onValueChange={(value) => updateTradeFilter({ round: value })} options={roundFilterOptions} allLabel="全部轮次" ariaLabel="按轮次筛选成交明细" className="w-32" />
                        <FilterSelect value={tradeFilter.reason} onValueChange={(value) => updateTradeFilter({ reason: value })} options={reasonFilterOptions} allLabel="全部退出原因" ariaLabel="按退出原因筛选成交明细" className="w-48" />
                        {tradeFilterOn && <Button variant="ghost" size="sm" type="button" onClick={clearTradeFilters}>清空筛选</Button>}
                      </div>
                      <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground" aria-live="polite">
                        {recordLoading && <Loader2 className="size-3.5 animate-spin" />}
                        <span>{tradeFilterOn ? `筛选出 ${filteredTotal} / ${tradesTotal} 条` : `共 ${tradesTotal} 条`}{recordLoading ? ' · 筛选中' : ''}</span>
                      </div>
                    </div>
                  )}
                  {tableTab === 'trades' && <Table><TableHeader><TableRow><TableHead>成交时间</TableHead><TableHead>标的</TableHead><TableHead>轮次</TableHead><TableHead>方向</TableHead><TableHead>用途</TableHead><TableHead>操作原因</TableHead><TableHead className="text-right">价格</TableHead><TableHead className="text-right">数量</TableHead><TableHead className="text-right">成交额</TableHead><TableHead className="text-right">费用</TableHead><TableHead className="text-right">已实现盈亏</TableHead></TableRow></TableHeader><TableBody>
                    {tradesTotal === 0 ? <TableEmpty colSpan={11} message="本次回测没有成交记录" /> : tradeFilterOn && recordItems.length === 0 && !recordLoading ? <TableEmpty colSpan={11} message="没有符合条件的成交记录" action={<Button variant="outline" size="sm" type="button" onClick={clearTradeFilters}>清空筛选</Button>} /> : recordItems.map((trade, index) => <TableRow key={String(trade.id ?? `${trade.timestamp}-${index}`)}><TableCell>{dateTime(trade.timestamp)}</TableCell><TableCell><strong className="font-mono text-[12px]" title={trade.symbol}>{displaySymbol(trade.symbol)}</strong></TableCell><TableCell className="font-mono text-[11px]">{trade.round_id || '—'}</TableCell><TableCell><span className={cn('rounded px-1.5 py-0.5 text-[10px]', lower(trade.side) === 'buy' ? 'bg-destructive/10 text-destructive' : 'bg-success/10 text-success')}>{sideLabel(trade.side)}</span></TableCell><TableCell>{purposeLabel(trade.purpose)}</TableCell><TableCell className="max-w-[160px] truncate text-[11px] text-muted-foreground" title={trade.reason || ''}>{trade.reason || '—'}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(trade.price, priceDigits(trade.symbol, trade.purpose))}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(trade.quantity)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(trade.amount ?? trade.notional)}</TableCell><TableCell className="text-right font-mono text-[12px]" title={feeBreakdownTitle(trade)}>{money(trade.total_fee ?? trade.fee)}</TableCell><TableCell className={cn('text-right font-mono text-[12px]', (trade.realized_pnl || 0) >= 0 ? 'text-destructive' : 'text-success')}>{trade.realized_pnl === undefined ? '—' : signedMoney(trade.realized_pnl)}</TableCell></TableRow>)}
                  </TableBody></Table>}
                  {tableTab === 'orders' && <Table><TableHeader><TableRow><TableHead>委托时间</TableHead><TableHead>标的</TableHead><TableHead>方向</TableHead><TableHead>类型</TableHead><TableHead className="text-right">限价</TableHead><TableHead className="text-right">委托数量</TableHead><TableHead className="text-right">已成交</TableHead><TableHead>状态</TableHead></TableRow></TableHeader><TableBody>
                    {ordersTotal === 0 ? <TableEmpty colSpan={8} message="本次回测没有委托记录" /> : recordItems.map((order) => <TableRow key={order.id}><TableCell>{dateTime(order.created_at || order.timestamp)}</TableCell><TableCell><strong className="font-mono text-[12px]" title={order.symbol}>{displaySymbol(order.symbol)}</strong></TableCell><TableCell><span className={cn('rounded px-1.5 py-0.5 text-[10px]', lower(order.side) === 'buy' ? 'bg-destructive/10 text-destructive' : 'bg-success/10 text-success')}>{sideLabel(order.side)}</span></TableCell><TableCell>{orderTypeLabel(order.order_type || order.type)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(order.limit_price ?? order.price, priceDigits(order.symbol, order.purpose))}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(order.quantity)}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(order.filled_quantity ?? order.filled_qty)}</TableCell><TableCell><Badge>{statusLabel(order.status)}</Badge></TableCell></TableRow>)}
                  </TableBody></Table>}
                  {tableTab === 'withdrawals' && <Table><TableHeader><TableRow><TableHead>日期</TableHead><TableHead className="text-right">提取金额</TableHead><TableHead>模式</TableHead><TableHead>方式</TableHead><TableHead className="text-right">当期盈利基准</TableHead><TableHead>触发来源</TableHead><TableHead className="text-right">提现后现金</TableHead></TableRow></TableHeader><TableBody>
                    {withdrawalsTotal === 0 ? <TableEmpty colSpan={7} message="本次回测没有提现记录" /> : recordItems.map((withdrawal) => <TableRow key={withdrawal.id}><TableCell>{shortDate(withdrawal.date)}</TableCell><TableCell className="text-right font-mono text-[12px] text-destructive">{money(withdrawal.amount)}</TableCell><TableCell>{withdrawal.mode === 'monthly' ? '每月提现' : '每笔提现'}</TableCell><TableCell>{withdrawal.method === 'ratio' ? '按盈利比例' : '按固定金额'}</TableCell><TableCell className="text-right font-mono text-[12px]">{signedMoney(withdrawal.period_profit)}</TableCell><TableCell className="font-mono text-[11px] text-muted-foreground">{withdrawal.trigger}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(withdrawal.cash_after)}</TableCell></TableRow>)}
                  </TableBody></Table>}
                  <div className="px-4 pb-4">
                    <PaginationBar page={recordData?.page ?? recordPage} pageSize={recordData?.page_size ?? recordPageSize} total={paginationTotal} totalPages={paginationTotalPages} onPageChange={setRecordPage} onPageSizeChange={(size) => { setRecordPageSize(size); setRecordPage(1); }} disabled={recordLoading} />
                  </div>
                </Panel>
              </div>
            ) : (
              <Panel>
                <EmptyState icon={<BarChart3 className="size-6" />} title="报告数据不可用" description="该报告缺少指标数据，可能仍在生成或已被删除。" action={<Button variant="outline" size="sm" type="button" onClick={closeDetail}>返回报告列表</Button>} />
              </Panel>
            )
          ) : (
            <Panel title="回测报告" description={reportQuery ? `搜索「${reportQuery}」 · 共 ${reportList?.total ?? 0} 份` : `共 ${reportList?.total ?? 0} 份报告 · 可按 Report ID 或名称搜索`} action={<Button variant="outline" size="sm" type="button" onClick={() => setReportListVersion((current) => current + 1)} disabled={reportListLoading}><RefreshCw className={reportListLoading ? 'animate-spin' : ''} />刷新</Button>} flush>
              <div className="flex flex-wrap items-center gap-2 px-4 pb-2 pt-1">
                <SearchInput value={reportSearch} onChange={setReportSearch} onEnter={() => setReportQuery(reportSearch.trim())} placeholder="搜索 Report ID 或名称" ariaLabel="搜索回测报告" className="w-full max-w-sm" />
                {reportSelection.size > 0 && (
                  <div className="flex items-center gap-2">
                    <span className="text-[12px] text-muted-foreground">已选 {reportSelection.size} 项</span>
                    <Button variant="destructive" size="sm" type="button" onClick={() => setConfirmReportBatchDelete(true)}>
                      <Trash2 />批量删除
                    </Button>
                  </div>
                )}
              </div>
              {reportListLoading && !reportList ? <div className="px-4 pb-4"><Loading label="正在载入回测报告" /></div> : (
                <Table>
                  <TableHeader><TableRow>
                    <TableHead className="w-8"><input type="checkbox" aria-label="全选当前页报告" className="size-3.5 accent-primary align-middle" checked={(reportList?.items.length ?? 0) > 0 && (reportList?.items ?? []).every((item) => reportSelection.has(item.id))} onChange={toggleSelectAllReports} disabled={reportListLoading} /></TableHead>
                    <TableHead>Report ID</TableHead><TableHead>名称</TableHead><TableHead>状态</TableHead>
                    <TableHead title="报告实际使用的日线数据源（quan / ths；极早期 baostock 链路为 universe_db）；旧报告的 provider 标签已按报告快照修正，无法判定显示 —">数据源</TableHead>
                    <TableHead className="text-right" title="年化收益率，TWR 时间加权口径；与报告详情一致">年化收益</TableHead>
                    <TableHead className="text-right" title="总收益率，与报告详情一致">总收益</TableHead>
                    <TableHead className="text-right" title="当前滚动3年收益率（TWR 口径，加回提现）；点开报告看每个窗口。窗口不足3年显示 —">当前滚动3年</TableHead>
                    <TableHead className="text-right" title="各阶段埋点累计耗时（非墙钟运行时长）；旧报告未埋点显示 —">总耗时</TableHead>
                    <TableHead>创建时间</TableHead><TableHead className="sticky right-0 z-10 w-[1%] border-l bg-card text-right">操作</TableHead>
                  </TableRow></TableHeader>
                  <TableBody>
                    {(reportList?.items.length ?? 0) === 0 ? <TableEmpty colSpan={11} message={reportQuery ? `没有匹配「${reportQuery}」的报告` : '暂无回测报告，先去运行一组实验吧'} /> : reportList?.items.map((item) => (
                      <TableRow key={item.id}>
                        <TableCell><input type="checkbox" aria-label={`选择报告 ${item.name}`} className="size-3.5 accent-primary align-middle" checked={reportSelection.has(item.id)} onChange={() => toggleReportSelection(item.id)} /></TableCell>
                        <TableCell><ReportIdCopy id={item.id} /></TableCell>
                        <TableCell><TruncatedText text={item.name} className="text-[12px] font-semibold text-foreground" /></TableCell>
                        <TableCell><Badge tone={lower(item.status) === 'completed' ? 'green' : 'neutral'}>{statusLabel(item.status)}</Badge></TableCell>
                        <TableCell><span className="font-mono text-[11px] text-muted-foreground" title={item.daily_source ? `报告实际日线源：${item.daily_source}` : '无法从报告快照判定日线源'}>{item.daily_source ?? '—'}</span></TableCell>
                        <TableCell className={cn('text-right font-mono text-[12px]', item.annualized_return != null && (item.annualized_return >= 0 ? 'text-destructive' : 'text-success'))} title="年化收益率（TWR 口径）">{signedPercent(item.annualized_return)}</TableCell>
                        <TableCell className={cn('text-right font-mono text-[12px]', item.total_return != null && (item.total_return >= 0 ? 'text-destructive' : 'text-success'))} title="总收益率">{signedPercent(item.total_return)}</TableCell>
                        <TableCell className={cn('text-right font-mono text-[12px]', item.rolling_3y_return != null && (item.rolling_3y_return >= 0 ? 'text-destructive' : 'text-success'))} title="当前滚动3年收益率（TWR 口径）；点开报告查看详情序列">{item.rolling_3y_return != null ? signedPercent(item.rolling_3y_return) : '—'}</TableCell>
                        <TableCell className="text-right font-mono text-[12px] text-muted-foreground" title="埋点累计耗时，点击「查看」后可进耗时分析页看各阶段">{formatPerfMs(item.perf_total_ms)}</TableCell>
                        <TableCell className="text-[12px]">{dateTime(item.created_at)}</TableCell>
                        <TableCell className="sticky right-0 z-10 border-l bg-card">
                          <div className="flex items-center justify-end gap-1">
                            <button className="rounded px-1.5 py-0.5 text-[11px] text-primary hover:bg-accent" type="button" onClick={() => void loadReport(item.id)} disabled={deletingId === item.id || applyingReportId === item.id}>查看</button>
                            <button className="rounded px-1.5 py-0.5 text-[11px] text-primary hover:bg-accent" type="button" onClick={() => void applyReportFromList(item.id)} disabled={deletingId === item.id || applyingReportId !== null}>{applyingReportId === item.id ? '带入中' : '带入回测'}</button>
                            <button className="rounded px-1.5 py-0.5 text-[11px] text-destructive hover:bg-destructive/10" type="button" onClick={() => setPendingDelete({ id: item.id, name: item.name })} disabled={deletingId === item.id || applyingReportId === item.id}>{deletingId === item.id ? '删除中' : '删除'}</button>
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
              <div className="px-4 pb-4"><PaginationBar page={reportList?.page ?? reportPage} pageSize={reportList?.page_size ?? reportPageSize} total={reportList?.total ?? 0} totalPages={reportList?.total_pages ?? 0} onPageChange={setReportPage} onPageSizeChange={(size) => { setReportPageSize(size); setReportPage(1); }} disabled={reportListLoading} /></div>
              {(reportList?.items.length ?? 0) === 0 && !reportQuery && !reportListLoading && (
                <div className="flex justify-center pb-4"><Button type="button" onClick={() => setWorkspaceTab('run')}><Play />去运行回测</Button></div>
              )}
            </Panel>
          )
        )}

        {workspaceTab === 'batches' && (
          <BatchResultsPanel
            batches={batchList}
            batch={batchResult}
            loading={batchLoading}
            listLoading={batchListLoading}
            onOpenBatch={openBatch}
            onCloseBatch={() => { setOpenBatchJobId(null); setBatchResult(null); setBatchHash(); }}
            onViewReport={(reportId) => void loadReport(reportId)}
            onRunBacktest={() => setWorkspaceTab('run')}
            onDeleteBatch={requestDeleteBatch}
          />
        )}
      </Tabs>

      <ConfirmDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => { if (!open) setPendingDelete(null); }}
        title="删除回测报告"
        description={pendingDelete ? <>确定删除报告「{pendingDelete.name}」吗？<br />Report ID: <span className="font-mono">{pendingDelete.id}</span><br />将同步删除该报告的后台任务与检查点数据，且无法恢复。</> : ''}
        confirmLabel="删除"
        destructive
        busy={deletingId !== null}
        onConfirm={performDeleteReport}
      />

      <ConfirmDialog
        open={pendingBatchDelete !== null}
        onOpenChange={(open) => { if (!open) setPendingBatchDelete(null); }}
        title="删除批次结果"
        description={pendingBatchDelete ? <>确定删除批次「{pendingBatchDelete.name}」吗？<br />该批次的 {pendingBatchDelete.count} 个账户报告、后台任务与断点将永久删除，无法恢复。</> : ''}
        confirmLabel="删除"
        destructive
        busy={deletingBatchId !== null}
        onConfirm={performDeleteBatch}
      />

      <ConfirmDialog
        open={confirmReportBatchDelete}
        onOpenChange={setConfirmReportBatchDelete}
        title={`批量删除 ${reportSelection.size} 份报告`}
        description={<>已选 {reportSelection.size} 份报告及其后台任务/断点将永久删除，无法恢复。</>}
        confirmLabel="删除"
        destructive
        busy={batchDeletingReports}
        onConfirm={performBatchDeleteReports}
      />

      {/* 配置预设：命名弹窗（新建 / 另存为 / 改名 / 从报告生成）+ 从报告选择 + 删除确认。 */}
      <SaveConfigPresetDialog
        open={presetDialog !== null}
        onOpenChange={(open) => { if (!open) { setPresetDialog(null); setPresetDialogError(''); } }}
        title={presetDialog?.title ?? '保存配置预设'}
        description={presetDialog?.description}
        initialName={presetDialog?.initialName ?? ''}
        submitLabel={presetDialog?.submitLabel}
        busy={presetBusy}
        error={presetDialogError}
        onSubmit={(presetName) => void submitPresetDialog(presetName)}
      />

      <PresetImportDialog
        open={importDialogOpen}
        onOpenChange={(open) => { if (!open) { setImportDialogOpen(false); setImportError(''); } }}
        busy={importBusy}
        error={importError}
        onConfirm={(reportId, reportName) => void importPresetFromReport(reportId, reportName)}
      />

      <ConfirmDialog
        open={pendingPresetDelete !== null}
        onOpenChange={(open) => { if (!open) setPendingPresetDelete(null); }}
        title="删除配置预设"
        description={pendingPresetDelete ? <>确定删除配置预设「{pendingPresetDelete.name}」吗？<br />只删除这份预设，不影响当前回测表单与表单草稿。</> : ''}
        confirmLabel="删除"
        destructive
        busy={deletingPreset}
        onConfirm={performDeletePreset}
      />
    </div>
  );
}
