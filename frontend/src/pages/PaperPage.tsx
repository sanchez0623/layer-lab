import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
  Activity, AlertTriangle, ArrowDownLeft, ArrowUpRight, ChevronDown, ChevronRight, CircleDollarSign, FastForward, Landmark, Loader2, Pause, Play,
  Plus, Radio, RefreshCw, Repeat2, RotateCcw, Send, ShieldCheck, StepForward, Timer, Wallet, XCircle,
} from 'lucide-react';
import { toast } from 'sonner';
import { ApiError, api, fetchFeishu, saveFeishuConfig, sendFeishuTest } from '../lib/api';
import { cleanSymbolInput, dateTime, displaySymbol, integer, lower, money, number, orderTypeLabel, priceDigits, purposeLabel, shortDate, sideLabel, signedMoney, signedPercent, statusLabel } from '../lib/format';
import FeeConfigPanel from '../components/FeeConfigPanel';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { PaginationBar } from '../components/PaginationBar';
import { InstallmentPatternPicker, effectivePattern } from '../components/InstallmentPatternPicker';
import type { InstallmentPattern } from '../components/InstallmentPatternPicker';
import { Badge, EmptyState, ErrorBanner, Field, FormGrid, InlineSwitch, Loading, Metric, MetricGrid, PageHeader, Panel, ParamGrid, ParamSection, SaveInline, SectionToolbar, SelectField, SwitchRow, SyntheticNotice, TableEmpty } from '../components/Ui';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { NumberInput } from '@/components/ui/number-input';
import { Progress } from '@/components/ui/progress';
import { Switch } from '@/components/ui/switch';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { cn } from '@/lib/utils';
import { groupExitReasonDetail, pnlToneClass } from '@/lib/exitReasons';
import { defaultFeeConfig, feeBreakdownTitle, strategyToFeeConfig, stripFeeFields } from '../lib/feeConfig';
import { validateStrategyConfig } from '../lib/configValidation';
import { PAPER_SECTIONS, SECTION_META } from '../lib/paramSections';
import { DEFENSIVE_ETF_OPTIONS } from '../lib/defensiveEtf';
import type { SectionId } from '../lib/paramSections';
import { useSectionState } from '../lib/sectionState';
import type { AccountState, BoardRules, Dataset, FeeConfig, FeishuConfig, FeishuConfigPatch, FeishuTestResponse, Order, OrderPurpose, OrderSide, OrderType, Paginated, PaperBetaSummary, PaperMetrics, PaperRound, PaperStrategyMetrics, PaperSwitchesResponse, PositionQuote, RotationPoolItem, SchedulerStatus, StrategyConfig, Trade, TradingRulesResponse, TradingSession, Withdrawal } from '../types';

const POOL_PREVIEW_LIMIT = 10;

// 自动同步窗口（本地时间）：09:25 起、15:30 停（收盘后不再轮询）。
// 后端定时器本身只在 09:30–11:30 / 13:00–15:00 成交推进；15:30 留出收尾观察期。
const AUTO_SYNC_START_MINUTES = 9 * 60 + 25;
const AUTO_SYNC_END_MINUTES = 15 * 60 + 30;
const AUTO_SYNC_INTERVAL_MS = 15000;

const minutesOfDay = (date: Date): number => date.getHours() * 60 + date.getMinutes();

const localDateText = (date: Date): string =>
  `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;

/** 当前是否处于「页面自动同步」时段：必须是交易日（后端日历判定）且 09:25–15:30。 */
const isAutoSyncWindow = (date: Date, isTradingDay: boolean): boolean =>
  isTradingDay
  && minutesOfDay(date) >= AUTO_SYNC_START_MINUTES
  && minutesOfDay(date) < AUTO_SYNC_END_MINUTES;

/**
 * 到下一次自动同步窗口开始的毫秒数。
 * 优先用后端给出的 next_trading_day（能跳过节假日）；拿不到时回落到「下一个工作日」。
 */
const msUntilAutoSyncResume = (
  date: Date, isTradingDay: boolean, nextTradingDay: string | null,
): number => {
  if (isTradingDay && minutesOfDay(date) < AUTO_SYNC_START_MINUTES) {
    const todayOpen = new Date(date);
    todayOpen.setHours(9, 25, 0, 0);
    return Math.max(1000, todayOpen.getTime() - date.getTime());
  }
  if (nextTradingDay) {
    const target = new Date(`${nextTradingDay}T09:25:00`);
    if (!Number.isNaN(target.getTime())) {
      return Math.max(1000, target.getTime() - date.getTime());
    }
  }
  const next = new Date(date);
  do {
    next.setDate(next.getDate() + 1);
  } while (next.getDay() === 0 || next.getDay() === 6);
  next.setHours(9, 25, 0, 0);
  return Math.max(1000, next.getTime() - date.getTime());
};
const AMOUNT_TIERS = [100_000, 200_000, 300_000, 400_000] as const;

/**
 * 本轮持有自然日数：自「本轮入口日」起算（当日算第 1 天）。
 *
 * 模拟盘没有逐日持仓快照，前端只拿得到入口日，因此按自然日计；口径与后端的
 * 交易日指标（回测 holding_days）不同，标签上明确写「自然日」。
 */
const holdingDaysSince = (entryDate?: string | null): number | null => {
  if (!entryDate) return null;
  const start = new Date(`${entryDate.slice(0, 10)}T00:00:00`);
  if (Number.isNaN(start.getTime())) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const elapsed = Math.round((today.getTime() - start.getTime()) / 86_400_000);
  return Math.max(0, elapsed) + 1;
};

const defaultConfig: StrategyConfig = {
  enable_t: true, commission_rate: 0.00005, min_commission: 5, stamp_tax_rate: 0.0005,
  handling_fee_rate: 0.0000341, regulatory_fee_rate: 0.00002, transfer_fee_rate: 0.00001,
  slippage_bps: 1, volume_participation: 0.2,
};

function Segmented({ options, value, onChange }: { options: Array<{ value: string; label: string }>; value: string; onChange: (value: string) => void }) {
  return (
    <div className="flex gap-0.5 rounded-lg bg-muted p-0.5">
      {options.map((option) => (
        <button key={option.value} type="button" onClick={() => onChange(option.value)} className={cn('rounded-md px-2.5 py-1 text-[11px] transition-colors', value === option.value ? 'bg-card text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground')}>{option.label}</button>
      ))}
    </div>
  );
}

/** 分组图标：从注册表取对应 Lucide 图标（id 含连字符，不能直接写成 JSX 成员表达式）。 */
function SectionIcon({ id }: { id: SectionId }) {
  const Icon = SECTION_META[id].icon;
  return <Icon className="size-4" />;
}

/** 方案 B：草稿与当前持久化值是否有差异（驱动 SaveInline 的 dirty 主色实底）。留空 = 沿用当前值，不算 dirty。 */
const draftDirty = (draft: string, current: string | number | null): boolean => {
  if (draft === '') return false;
  if (typeof current === 'number') {
    const value = Number(draft);
    return !Number.isFinite(value) || Math.abs(value - current) > 1e-9;
  }
  return draft !== (current ?? '');
};

/**
 * 方案 B 自适应栅格列模板：≥640px 起按最小列宽自动排满，<640px 仍单列。
 * 旧 flex+窄字段能并排 5 个短字段，默认 sm2/xl3/2xl4 在 1520 只有 3 列，会把做 T / ETF 挤高。
 * 1520 视口下参数区内容宽约 1186px、列距 20px：230px 最小列宽只排得下 4 列（4×230+3×20=980，
 * 5 列需 5×230+4×20=1230>1186），因此取 220px 使每组排 5 列（5×220+4×20=1180≤1186），
 * 同时统一列宽、不依赖 w-* 固定宽度。
 */
const PAPER_GRID_COLS = 'grid-cols-1 min-[640px]:grid-cols-[repeat(auto-fill,minmax(220px,1fr))]';

/**
 * 方案 B 参数项：18px 标签行 + 32px 控件行（输入框 + SaveInline，gap 6px）+ 10px 单行提示行。
 * children 为输入控件；save 槽放行内保存按钮。fieldsetDisabled 仅把输入控件包进 fieldset（用于
 * repo：开关关闭时输入置灰，但保存按钮仍需可点以提交关闭状态）。
 */
function ParamField({ label, hint, action, save, children, fieldsetDisabled }: {
  label: string;
  hint?: string;
  action?: ReactNode;
  save?: ReactNode;
  children: ReactNode;
  fieldsetDisabled?: boolean;
}) {
  const control = fieldsetDisabled === undefined
    ? children
    : <fieldset disabled={fieldsetDisabled} className="m-0 w-full min-w-0 border-0 p-0">{children}</fieldset>;
  return (
    <div className="flex min-w-0 flex-col">
      <span className="mb-[7px] flex h-[22px] min-w-0 items-center justify-between gap-2">
        <span className="min-w-0 truncate text-[12px] font-medium leading-[18px] text-foreground/80" title={label}>{label}</span>
        {(action || save) && <span className="flex shrink-0 items-center gap-1.5">{action}{save}</span>}
      </span>
      <div className="min-w-0 [&_[data-slot=input]]:h-8 [&_select]:h-8">{control}</div>
      {hint
        ? <small className="block h-3 truncate text-[10px] leading-3 text-muted-foreground" title={hint}>{hint}</small>
        : <small className="block h-3" aria-hidden="true" />}
    </div>
  );
}

export default function PaperPage() {
  const [account, setAccount] = useState<AccountState | null>(null);
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [config, setConfig] = useState<StrategyConfig>(defaultConfig);
  const [fees, setFees] = useState<FeeConfig>(defaultFeeConfig);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [pendingReset, setPendingReset] = useState(false);
  const [accountName, setAccountName] = useState('本地模拟账户');
  const [initialCash, setInitialCash] = useState(4000000);
  const [datasetId, setDatasetId] = useState('');
  const [autoStrategy, setAutoStrategy] = useState(false);
  const [togglingAuto, setTogglingAuto] = useState(false);
  const [togglingRotation, setTogglingRotation] = useState(false);
  const [creating, setCreating] = useState(false);
  const [advancing, setAdvancing] = useState(false);
  const [playing, setPlaying] = useState(false);
  const advancingRef = useRef(false);
  const [liveLoading, setLiveLoading] = useState(false);
  // 后端定时器状态 + 最近一次页面同步时间：让「成交已发生」在页面上可见。
  const [scheduler, setScheduler] = useState<SchedulerStatus | null>(null);
  const [lastSync, setLastSync] = useState('');
  /** 收盘/非交易时段：自动同步已暂停（不再发起轮询请求）。 */
  const [autoSyncPaused, setAutoSyncPaused] = useState(false);
  /** 后端交易日历判定：周末/节假日不轮询。 */
  const [tradingSession, setTradingSession] = useState<TradingSession | null>(null);
  // 记录已知成交笔数：轮询发现新增成交时给一条提示，避免「成交了但页面没反应」。
  const knownTradeCountRef = useRef<number | null>(null);
  // 记录已知委托笔数：轮询发现新增委托（自动推进）时同样把当前列表页拉回第 1 页。
  const knownOrderCountRef = useRef<number | null>(null);
  // 参数分组折叠态：按规范 §4 由 useSectionState 托管（localStorage 持久化，scope=paper）。
  const sections = useSectionState('paper', PAPER_SECTIONS);
  // 读时派生指标（/metrics、/beta）：单独端点按需拉取，不塞进轮询用的账户 payload。
  const [accountMetrics, setAccountMetrics] = useState<PaperMetrics | null>(null);
  const [betaSummary, setBetaSummary] = useState<PaperBetaSummary | null>(null);
  // 轮次明细（后台分页）+ 策略指标汇总 + 策略开关（均来自账户读时派生 / config 快照）。
  const [roundsPage, setRoundsPage] = useState(1);
  const [roundsPageSize, setRoundsPageSize] = useState(20);
  const [roundsData, setRoundsData] = useState<Paginated<PaperRound> | null>(null);
  const [roundsLoading, setRoundsLoading] = useState(false);
  const [strategyMetrics, setStrategyMetrics] = useState<PaperStrategyMetrics | null>(null);
  const [switches, setSwitches] = useState<PaperSwitchesResponse | null>(null);
  const [switchesOpen, setSwitchesOpen] = useState(false);
  const [expandedRound, setExpandedRound] = useState<string | null>(null);
  const [side, setSide] = useState<OrderSide>('buy');
  const [purpose, setPurpose] = useState<OrderPurpose>('PERMANENT');
  const [orderType, setOrderType] = useState<OrderType>('market');
  const [symbol, setSymbol] = useState('');
  const [quantity, setQuantity] = useState(100);
  const [limitPrice, setLimitPrice] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState<string | number | null>(null);
  const [resetting, setResetting] = useState(false);
  const [recordTab, setRecordTab] = useState<'orders' | 'trades'>('orders');
  // 订单 / 成交 / 提现：后台分页（规范 §6.5）。只拉当前 Tab；写操作成功后回到第 1 页并重拉。
  const [ordersPage, setOrdersPage] = useState(1);
  const [ordersPageSize, setOrdersPageSize] = useState(20);
  const [ordersData, setOrdersData] = useState<Paginated<Order> | null>(null);
  const [ordersLoading, setOrdersLoading] = useState(false);
  const [tradesPage, setTradesPage] = useState(1);
  const [tradesPageSize, setTradesPageSize] = useState(20);
  const [tradesData, setTradesData] = useState<Paginated<Trade> | null>(null);
  const [tradesLoading, setTradesLoading] = useState(false);
  const [withdrawalsPage, setWithdrawalsPage] = useState(1);
  const [withdrawalsPageSize, setWithdrawalsPageSize] = useState(20);
  const [withdrawalsData, setWithdrawalsData] = useState<Paginated<Withdrawal> | null>(null);
  const [withdrawalsLoading, setWithdrawalsLoading] = useState(false);
  // 写操作 / 自动推进后自增，驱动当前列表重拉（不依赖展开数组）。
  const [recordsVersion, setRecordsVersion] = useState(0);
  // 分板块交易规则：按 symbol 实时拉取，驱动快捷档位 / 默认数量 / 实时校验。
  const [tradingRules, setTradingRules] = useState<TradingRulesResponse | null>(null);
  const [allBoards, setAllBoards] = useState<BoardRules[]>([]);
  const [rulesView, setRulesView] = useState<'current' | 'all'>('current');
  const [rulesLoading, setRulesLoading] = useState(false);
  const [qtyError, setQtyError] = useState('');
  const [tierAmount, setTierAmount] = useState<number | null>(null);
  const [tierNote, setTierNote] = useState('');
  const [tierError, setTierError] = useState(false);
  const [tierPicking, setTierPicking] = useState<number | null>(null);
  const [showAllPool, setShowAllPool] = useState(false);

  // 池内轮动（v2）：清仓后重新跑五层选股取当时第一名；live-tick 优先使用当前标的。
  const rotation = account?.rotation ?? null;
  const rotationCurrent = rotation?.current_symbol || '';
  const liveCode = cleanSymbolInput(rotationCurrent || symbol);
  const lastScreen = rotation?.last_screen ?? null;
  const lastScreenFirst = lastScreen?.first ?? null;
  const lastAttempt = rotation?.last_attempt_date || lastScreen?.as_of || '';
  const lastRunId = lastScreen?.run_id || rotation?.last_run_id || rotation?.run_id || '';
  // 实时重筛可观测性（设计 §2.4 / §2.7）：last_screen 顶层与 data_info 摘要都可能带口径字段，
  // 旧后端两处都没有 → 一律按「日线口径」处理，不误报实时。
  const screenInfo = lastScreen?.data_info ?? null;
  const screenRealtime = Boolean(lastScreen?.realtime ?? screenInfo?.realtime);
  const screenSnapshot = lastScreen?.snapshot_time ?? screenInfo?.snapshot_time ?? '';
  const screenBasis = screenInfo?.as_of_basis ?? (screenRealtime ? 'daily_close+realtime' : 'daily_close');
  const screenL3Mode = lastScreen?.l3_mode ?? screenInfo?.l3_mode ?? '';
  const screenDropped = lastScreen?.l1_realtime_dropped ?? screenInfo?.l1_realtime_dropped;
  const screenL3Text = screenL3Mode === 'avg_only' ? '仅均额' : screenL3Mode ? '尾盘折算' : '';
  const screenBasisNote = lastScreen
    ? screenRealtime
      ? `实时选股（${screenBasis === 'daily_close+realtime' ? '日线收盘 + 实时快照' : screenBasis}${screenSnapshot ? ` · 快照 ${screenSnapshot}` : ''}${screenL3Text ? ` · L3 ${screenL3Text}` : ''}${typeof screenDropped === 'number' ? ` · 实时重判剔除 ${integer(screenDropped)} 只` : ''}）`
      : '日线口径选股（本次未叠加实时快照，实时重筛可能已关闭或快照过期）'
    : '';
  const rotationCandidates: RotationPoolItem[] = rotation?.pool?.length
    ? rotation.pool
    : lastScreenFirst
      ? [{ symbol: lastScreenFirst.code, name: lastScreenFirst.name, chg20d: lastScreenFirst.chg20d ?? undefined }]
      : [];

  // 持仓表只认真实持仓：后端 positions 已过滤零持仓，这里再兜底一次，
  // 避免旧后端把「只有最新价」的行情缓存也塞进 positions 时出现 0 股幽灵持仓行。
  const holdingPositions = useMemo(
    () => (account?.positions ?? []).filter((position) => position.total_qty > 0),
    [account],
  );
  const heldQtyBySymbol = useMemo(
    () => new Map(holdingPositions.map((position) => [position.symbol, position.total_qty])),
    [holdingPositions],
  );
  // 行情列表 = 后端 quotes + 仍持仓但旧后端未返回 quotes 的兜底标的。
  const quoteRows = useMemo<PositionQuote[]>(() => {
    const rows: PositionQuote[] = [...(account?.quotes ?? [])];
    const seen = new Set(rows.map((quote) => quote.symbol));
    for (const position of account?.positions ?? []) {
      if (!seen.has(position.symbol)) rows.push({ symbol: position.symbol, last_price: position.last_price });
    }
    return rows;
  }, [account]);

  const load = async () => {
    setLoading(true);
    setError('');
    try {
      const [datasetResult, defaults] = await Promise.all([api.datasets(), api.strategyDefaults()]);
      setDatasets(datasetResult);
      const defaultConfigFromApi = defaults.config || defaults;
      setConfig((current) => ({ ...current, ...defaultConfigFromApi }));
      // 模拟交易页的费用面板是「账户级」的：编辑的是当前模拟账户自己的费率（与回测/选股那边
      // 的全局费率分开）。没有账户时（待创建）才回落到全局默认，作为新建账户的初始值。
      setFees(defaults.fees || strategyToFeeConfig(defaultConfigFromApi));
      const daily = datasetResult.find((item) => item.timeframe === 'daily') || datasetResult[0];
      if (daily) { setDatasetId((current) => current || daily.id); }
      try {
        let current = await api.currentAccount();
        // 选股页「带入模拟盘」写入的提示：优先对齐实际带入的账户 ID（单账户模式下即当前账户）。
        const pendingPaper = sessionStorage.getItem('layerlab.pendingPaper');
        let broughtIn = false;
        let broughtInLabel = '';
        let pendingRunId = '';
        if (pendingPaper) {
          sessionStorage.removeItem('layerlab.pendingPaper');
          try {
            const pending = JSON.parse(pendingPaper) as {
              runId?: string; accountId?: string | null; candidate?: { code?: string; name?: string };
            };
            if (pending.accountId && pending.accountId !== current.id) {
              try { current = await api.account(pending.accountId); } catch { /* 目标账户不存在时回落当前账户 */ }
            }
            const code = pending.candidate?.code ? cleanSymbolInput(pending.candidate.code) : '';
            if (code) { setSymbol(code); broughtIn = true; }
            broughtInLabel = [code, pending.candidate?.name].filter(Boolean).join(' ');
            pendingRunId = pending.runId || '';
          } catch {
            // 忽略损坏的 sessionStorage 数据
          }
        }
        setAccount(current);
        setAutoStrategy(Boolean(current.auto_strategy));
        if (current.dataset_id) setDatasetId(current.dataset_id);
        const rotationCode = current.rotation?.current_symbol ? cleanSymbolInput(current.rotation.current_symbol) : '';
        if (broughtIn) {
          const rotationText = current.rotation?.enabled ? '，已自动开启轮动（每次清仓后重新选股）' : '';
          toast.success(`已更新模拟账户「${current.name}」并带入：${broughtInLabel || '候选标的'}（运行 ${pendingRunId || '—'}）${rotationText}。`);
        } else if (!rotationCode) {
          const held = current.positions.find((position) => position.total_qty > 0);
          if (held) setSymbol(cleanSymbolInput(held.symbol));
        }
      }
      catch (cause) {
        if (!(cause instanceof ApiError && cause.status === 404)) throw cause;
        setAccount(null);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '模拟账户读取失败。');
    } finally { setLoading(false); }
  };

  useEffect(() => { void load(); }, []);

  // 读时派生指标：`/metrics`（净收益/总收益率/盈利出金/ETF 盈亏/做T笔数/max_invested）
  // 与 `/beta`（ETF beta 腿摘要）都不在账户 payload 里，避免 15 秒轮询变重，这里按需拉取。
  // 触发键 = 账户 + 成交/提现笔数 + 权益（盯市后净利与收益率会变）+ ETF 配置。
  const derivedAccountId = account?.id ?? '';
  // Tab 计数与表头统计一律用主状态瘦身后的 *_total（旧后端缺省按 0 处理，不做前端本地截断）。
  const ordersTotal = account?.orders_total ?? 0;
  const tradesTotal = account?.trades_total ?? 0;
  const withdrawalsTotal = account?.withdrawals_total ?? 0;
  const derivedKey = account
    ? [
      account.id, account.trades_total ?? 0, account.withdrawals_total ?? 0,
      account.equity, account.config.etf_beta_enabled, account.config.etf_symbol,
      account.config.idle_cash_repo_enabled ?? false,
    ].join('|')
    : '';
  useEffect(() => {
    if (!derivedAccountId) { setAccountMetrics(null); setBetaSummary(null); return; }
    let cancelled = false;
    Promise.all([api.accountMetrics(derivedAccountId), api.accountBeta(derivedAccountId)])
      .then(([metricsBody, betaBody]) => {
        if (cancelled) return;
        setAccountMetrics(metricsBody.metrics);
        setBetaSummary(betaBody.beta);
      })
      .catch(() => {
        // 派生指标失败不阻塞账户面板：卡片显示「—」，下一轮同步/刷新会重试。
      });
    return () => { cancelled = true; };
  }, [derivedAccountId, derivedKey]);

  // 轮次明细：后台分页（成交/权益变化后重新拉当前页；服务端越界会收敛页码）。
  useEffect(() => {
    if (!derivedAccountId) { setRoundsData(null); return; }
    let cancelled = false;
    setRoundsLoading(true);
    api.accountRounds(derivedAccountId, roundsPage, roundsPageSize)
      .then((body) => {
        if (cancelled) return;
        setRoundsData(body);
        if (body.page !== roundsPage) setRoundsPage(body.page);
      })
      .catch(() => {
        // 轮次明细失败不阻塞账户面板：表格显示空态，下一轮同步重试。
      })
      .finally(() => { if (!cancelled) setRoundsLoading(false); });
    return () => { cancelled = true; };
  }, [derivedAccountId, derivedKey, roundsPage, roundsPageSize]);

  // 订单 / 成交 / 提现：后台分页，只拉当前 Tab；切 Tab / 翻页 / 换账户 / 写操作后拉取。
  useEffect(() => {
    if (!derivedAccountId || recordTab !== 'orders') return;
    let cancelled = false;
    setOrdersLoading(true);
    api.accountOrders(derivedAccountId, ordersPage, ordersPageSize)
      .then((body) => {
        if (cancelled) return;
        setOrdersData(body);
        if (body.page !== ordersPage) setOrdersPage(body.page);
      })
      .catch(() => { /* 订单列表失败不阻塞账户面板：表格显示空态，翻页/下一轮同步重试 */ })
      .finally(() => { if (!cancelled) setOrdersLoading(false); });
    return () => { cancelled = true; };
  }, [derivedAccountId, recordTab, ordersPage, ordersPageSize, recordsVersion]);

  useEffect(() => {
    if (!derivedAccountId || recordTab !== 'trades') return;
    let cancelled = false;
    setTradesLoading(true);
    api.accountTrades(derivedAccountId, tradesPage, tradesPageSize)
      .then((body) => {
        if (cancelled) return;
        setTradesData(body);
        if (body.page !== tradesPage) setTradesPage(body.page);
      })
      .catch(() => { /* 成交列表失败不阻塞账户面板：表格显示空态，翻页/下一轮同步重试 */ })
      .finally(() => { if (!cancelled) setTradesLoading(false); });
    return () => { cancelled = true; };
  }, [derivedAccountId, recordTab, tradesPage, tradesPageSize, recordsVersion]);

  // 提现面板仅在 withdrawals_total > 0 时渲染与拉取（旧后端缺省 0 → 不渲染）。
  useEffect(() => {
    if (!derivedAccountId || withdrawalsTotal <= 0) { setWithdrawalsData(null); return; }
    let cancelled = false;
    setWithdrawalsLoading(true);
    api.accountWithdrawals(derivedAccountId, withdrawalsPage, withdrawalsPageSize)
      .then((body) => {
        if (cancelled) return;
        setWithdrawalsData(body);
        if (body.page !== withdrawalsPage) setWithdrawalsPage(body.page);
      })
      .catch(() => { /* 提现列表失败不阻塞账户面板：表格显示空态，翻页/下一轮同步重试 */ })
      .finally(() => { if (!cancelled) setWithdrawalsLoading(false); });
    return () => { cancelled = true; };
  }, [derivedAccountId, withdrawalsTotal, withdrawalsPage, withdrawalsPageSize, recordsVersion]);

  // 策略指标汇总（胜率 / 盈亏比 / 平均单轮 / 加仓与退出原因分布）。
  useEffect(() => {
    if (!derivedAccountId) { setStrategyMetrics(null); return; }
    let cancelled = false;
    api.accountRoundsSummary(derivedAccountId)
      .then((body) => { if (!cancelled) setStrategyMetrics(body.strategy_metrics); })
      .catch(() => { /* 汇总失败时面板显示「—」 */ });
    return () => { cancelled = true; };
  }, [derivedAccountId, derivedKey]);

  // 策略开关：只读账户 config 快照（架构原则 3），配置更新后刷新。
  const configSnapshotKey = account ? JSON.stringify(account.config) : '';
  // 模拟交易页费用面板 = 账户级费率：跟随账户 config 快照同步（账户切换 / 回测导入覆盖 / 重置都会变）。
  const accountFeesKey = account ? JSON.stringify(strategyToFeeConfig(account.config)) : '';
  useEffect(() => {
    if (!account) return;
    setFees(strategyToFeeConfig(account.config));
    // 依赖只用 fee 快照：其它配置变化不重置正在编辑的费用输入。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountFeesKey]);
  useEffect(() => {
    if (!derivedAccountId) { setSwitches(null); return; }
    let cancelled = false;
    api.accountSwitches(derivedAccountId)
      .then((body) => { if (!cancelled) setSwitches(body); })
      .catch(() => { /* 开关面板失败时整块隐藏，不影响交易面板 */ });
    return () => { cancelled = true; };
  }, [derivedAccountId, configSnapshotKey]);

  // 板块规则全表：进页面拉一次，供「全部板块」对比视图使用（后端返回含 B股，渲染时过滤）。
  useEffect(() => {
    let cancelled = false;
    api.tradingRulesAll()
      .then((data) => { if (!cancelled) setAllBoards(data.boards); })
      .catch(() => { /* 全表加载失败不阻塞下单，仅对比视图显示为空 */ });
    return () => { cancelled = true; };
  }, []);

  // 按标的拉取分板块交易规则：科创板/创业板/主板数量口径与涨跌幅不同，进页面即对齐。
  const rulesCode = cleanSymbolInput(symbol);
  useEffect(() => {
    if (rulesCode.length !== 6) { setTradingRules(null); setQtyError(''); return; }
    let cancelled = false;
    setRulesLoading(true);
    api.tradingRules(rulesCode)
      .then((data) => {
        if (cancelled) return;
        setTradingRules(data);
        // 默认数量自动对齐板块最小申报量：科创板进页面就是 200 股，不再一进来就报红。
        setQuantity((current) => (current < data.rules.min_qty ? data.rules.min_qty : current));
      })
      .catch(() => { if (!cancelled) setTradingRules(null); })
      .finally(() => { if (!cancelled) setRulesLoading(false); });
    return () => { cancelled = true; };
  }, [rulesCode]);

  // 快捷档位改为「金额」：按参考价与板块规则换算成股数，并校验最小申报/递增/单笔上限。
  const resetTier = () => {
    setTierAmount(null);
    setTierNote('');
    setTierError(false);
  };

  const applySymbol = (next: string) => {
    setSymbol(next);
    resetTier();
  };

  const referencePriceFor = (code: string) => {
    const quote = quoteRows.find((item) => cleanSymbolInput(item.symbol) === code && item.last_price > 0);
    return quote?.last_price ?? 0;
  };

  const applyAmountTier = async (amount: number) => {
    const code = cleanSymbolInput(symbol);
    if (!code) {
      setTierAmount(null);
      setTierError(true);
      setTierNote('请先填写标的代码，再选择快捷金额。');
      return;
    }
    const rules = tradingRules?.rules;
    if (!rules) {
      setTierError(true);
      setTierNote(rulesLoading ? '正在加载交易规则，请稍候再试。' : '交易规则尚未加载，请重新输入 6 位代码。');
      return;
    }
    let reference = 0;
    if (orderType === 'limit') {
      reference = Number(limitPrice);
      if (!Number.isFinite(reference) || reference <= 0) {
        setTierError(true);
        setTierNote('限价委托请先填写委托价格，再选择快捷金额。');
        return;
      }
    } else {
      reference = referencePriceFor(code);
      if (!reference) {
        setTierPicking(amount);
        try {
          const quote = await api.marketQuote(code);
          reference = Number(quote.price);
        } catch {
          setTierError(true);
          setTierNote('未获取到最新价：请先拉取实时快照，或切到「限价」填写委托价。');
          return;
        } finally {
          setTierPicking(null);
        }
      }
    }
    if (!Number.isFinite(reference) || reference <= 0) {
      setTierError(true);
      setTierNote('参考价无效，请先拉取实时快照或填写委托价。');
      return;
    }
    const step = Math.max(1, rules.step);
    const cap = orderType === 'limit' ? rules.limit_order_cap : rules.market_order_cap;
    let qty = Math.floor(amount / reference / step) * step;
    if (qty < rules.min_qty) qty = rules.min_qty;
    if (cap > 0) qty = Math.min(qty, Math.max(rules.min_qty, Math.floor(cap / step) * step));
    qty = Math.max(rules.min_qty, Math.floor(qty / step) * step);
    setQuantity(qty);
    setTierAmount(amount);
    setTierError(false);
    setTierNote(`${amount / 10_000} 万 ≈ ${integer(qty)} 股 · 参考价 ¥${reference.toFixed(2)}${cap > 0 && qty >= cap ? '（已按单笔上限截断）' : ''}`);
  };

  // 实时校验：数量符合板块口径才允许提交，并把具体原因直接展示。
  useEffect(() => {
    const rules = tradingRules?.rules;
    if (!rules || !Number.isInteger(quantity) || quantity <= 0) { setQtyError(''); return; }
    if (quantity < rules.min_qty) { setQtyError(`${rules.board}最小申报 ${rules.min_qty} 股，当前 ${quantity} 股`); return; }
    if (rules.step > 1 && quantity % rules.step) { setQtyError(`${rules.board}申报数量须为 ${rules.step} 股整数倍`); return; }
    const cap = rules.limit_order_cap;
    if (orderType === 'limit' && cap > 0 && quantity > cap) {
      setQtyError(`${rules.board}限价单笔上限 ${integer(cap)} 股，当前 ${integer(quantity)} 股`);
      return;
    }
    const marketCap = rules.market_order_cap;
    if (orderType === 'market' && marketCap > 0 && quantity > marketCap) {
      setQtyError(`${rules.board}市价单笔上限 ${integer(marketCap)} 股，当前 ${integer(quantity)} 股`);
      return;
    }
    setQtyError('');
  }, [tradingRules, quantity, orderType, limitPrice]);

  const refreshAccount = async (id: string, silent = false) => {
    if (!silent) setLoading(true);
    try {
      const current = await api.account(id);
      setAccount(current);
      setAutoStrategy(Boolean(current.auto_strategy));
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : '账户刷新失败。'); }
    finally { if (!silent) setLoading(false); }
  };

  /** 写操作 / 自动推进成功后：订单、成交、提现列表回到第 1 页并立即重拉（规范 §6.5）。 */
  const resetRecordViews = () => {
    setOrdersPage(1);
    setTradesPage(1);
    setWithdrawalsPage(1);
    setRecordsVersion((version) => version + 1);
  };

  const advance = async (bars: number, fromPlayer = false) => {
    if (!account || advancingRef.current) return;
    advancingRef.current = true;
    if (!fromPlayer) setAdvancing(true);
    setError('');
    try {
      const next = await api.advance(account.id, bars);
      setAccount(next);
      resetRecordViews();
      if (lower(next.status) !== 'active' && fromPlayer) setPlaying(false);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '行情推送失败。');
      if (fromPlayer) setPlaying(false);
    } finally {
      advancingRef.current = false;
      if (!fromPlayer) setAdvancing(false);
    }
  };

  useEffect(() => {
    if (!playing || !account) return;
    const timer = window.setInterval(() => void advance(1, true), 1400);
    return () => window.clearInterval(timer);
  }, [playing, account?.id]);

  const liveTick = async () => {
    const code = liveCode;
    if (!account || code.length !== 6) return;
    setLiveLoading(true);
    setError('');
    try {
      const next = await api.liveTick(account.id, code);
      setAccount(next);
      resetRecordViews();
      toast.success('已按腾讯实时快照刷新本地撮合账户。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '腾讯实时行情刷新失败。');
    } finally {
      setLiveLoading(false);
    }
  };

  // 成交推进由后端定时器负责（/api/paper/scheduler，交易时段每 5 分钟一轮）；
  // 页面只负责把结果同步上来，不参与撮合。
  //
  // 自动同步窗口：**交易日**（后端 quan 交易日历判定，周末/节假日不轮询）09:25–15:30；
  // 15:30 收盘后停止发请求，下一个交易日 09:25 自动恢复；标签页隐藏时同样暂停。
  // 只更新账户数据（委托/成交/持仓/轮动状态），不碰表单与回放等本地状态。
  const accountId = account?.id;
  useEffect(() => {
    if (!accountId) return;
    let cancelled = false;
    let inFlight = false;
    let timer: number | undefined;
    let session: TradingSession | null = null;
    let sessionAt = 0;
    knownTradeCountRef.current = null;
    knownOrderCountRef.current = null;
    // quan 日历是权威数据，当天内可一直用；工作日回落/行情探测可能随开盘变化，
    // 只缓存 5 分钟（例如节假日 09:25 醒来时还探测不到，09:35 后要重新确认）。
    const SESSION_TTL_MS = 5 * 60 * 1000;

    const scheduleNext = (delay: number) => {
      if (cancelled) return;
      timer = window.setTimeout(() => void run(), delay);
    };

    const sync = async () => {
      if (cancelled || inFlight || document.hidden || advancingRef.current) return;
      inFlight = true;
      try {
        const [next, status] = await Promise.all([
          api.account(accountId),
          api.scheduler().catch(() => null),
        ]);
        if (cancelled) return;
        const tradeCount = next.trades_total ?? 0;
        const orderCount = next.orders_total ?? 0;
        const knownTrades = knownTradeCountRef.current;
        const knownOrders = knownOrderCountRef.current;
        // 自动推进（后端定时器）新增了成交或委托 → 当前 Tab 回到第 1 页并重拉。
        const advanced = (knownTrades !== null && tradeCount > knownTrades)
          || (knownOrders !== null && orderCount > knownOrders);
        if (knownTrades !== null && tradeCount > knownTrades) {
          // 主状态已不带成交明细：按最新倒序取第 1 条拼提示文案，取不到则只报新增笔数。
          let latest: Trade | undefined;
          try {
            latest = (await api.accountTrades(accountId, 1, 1)).items[0];
          } catch {
            /* 最新成交摘要失败只影响提示文案，不影响同步 */
          }
          if (cancelled) return;
          if (latest) {
            toast.success(`后端已自动成交：${sideLabel(latest.side)} ${integer(latest.quantity)} 股 @ ${money(latest.price)}（${dateTime(latest.timestamp)}），页面已同步。`);
          } else {
            toast.success(`后端已自动成交 ${tradeCount - knownTrades} 笔，页面已同步。`);
          }
        }
        knownTradeCountRef.current = tradeCount;
        knownOrderCountRef.current = orderCount;
        if (advanced) resetRecordViews();
        // 内容没变就不 setState，避免 15 秒一次的整页重渲染。
        setAccount((prev) => (prev && JSON.stringify(prev) === JSON.stringify(next) ? prev : next));
        if (status) {
          setScheduler(status);
          if (status.last_tick_at) setLastSync(status.last_tick_at.slice(11, 19));
        }
      } catch {
        /* 轮询失败静默：下一轮再试，不打断用户操作 */
      } finally {
        inFlight = false;
      }
    };

    /** 交易日判定：后端 quan 日历优先（能识别节假日），接口失败才回落「周一到周五」。 */
    const loadSession = async (now: Date): Promise<TradingSession | null> => {
      const day = localDateText(now);
      const ttl = session?.source?.includes('calendar') ? Number.POSITIVE_INFINITY : SESSION_TTL_MS;
      if (session && session.today === day && now.getTime() - sessionAt < ttl) return session;
      try {
        session = await api.tradingSession();
        sessionAt = now.getTime();
        if (!cancelled) setTradingSession(session);
      } catch {
        session = null;
      }
      return session;
    };

    const run = async () => {
      if (cancelled) return;
      const now = new Date();
      const info = await loadSession(now);
      const tradingNow = info ? info.is_trading_day : now.getDay() >= 1 && now.getDay() <= 5;
      if (!isAutoSyncWindow(now, tradingNow)) {
        // 收盘 / 周末 / 节假日：不发任何行情请求，直接睡到下一个交易日 09:25。
        setAutoSyncPaused(true);
        scheduleNext(msUntilAutoSyncResume(now, tradingNow, info?.next_trading_day ?? null));
        return;
      }
      setAutoSyncPaused(false);
      await sync();
      scheduleNext(AUTO_SYNC_INTERVAL_MS);
    };

    const onVisible = () => {
      if (document.hidden) return;
      if (timer !== undefined) window.clearTimeout(timer);
      void run();
    };
    document.addEventListener('visibilitychange', onVisible);
    void run();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [accountId]);

  const createAccount = async () => {
    if (!accountName.trim() || !Number.isFinite(initialCash) || initialCash <= 0) { setError('请填写账户名称，并确保初始资金大于 0。'); return; }
    setCreating(true); setError('');
    try {
      const next = await api.createAccount({
        name: accountName.trim(), initial_cash: initialCash,
        dataset_id: datasetId || undefined, auto_strategy: autoStrategy,
        config: stripFeeFields(config), fees,
      });
      setAccount(next);
      setAutoStrategy(Boolean(next.auto_strategy));
      const selected = datasets.find((item) => item.id === next.dataset_id);
      if (selected) setSymbol(cleanSymbolInput(selected.symbol));
      toast.success('虚拟账户已创建，可以开始逐根推送行情。');
    } catch (cause) { setError(cause instanceof Error ? cause.message : '账户创建失败。'); }
    finally { setCreating(false); }
  };

  const toggleAutoStrategy = async () => {
    if (!account) return;
    setTogglingAuto(true); setError('');
    try {
      const next = await api.setAutoStrategy(account.id, !account.auto_strategy);
      setAccount(next);
      setAutoStrategy(Boolean(next.auto_strategy));
      toast.success(next.auto_strategy ? '自动策略已开启：将复用回测策略状态机。' : '自动策略已关闭：仅保留手工委托撮合。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '自动策略切换失败。');
    } finally {
      setTogglingAuto(false);
    }
  };

  // 做T净利止盈 + 尾盘硬截止（截止日 T+0/T+1 + 截止时刻）：改完立刻 PATCH 账户 config，下一根K线起的新操作即用新值。
  const [tSpreadInput, setTSpreadInput] = useState('');
  const [savingTSpread, setSavingTSpread] = useState(false);
  const tNetSpread = account?.config?.t_target_net_spread ?? defaultConfig.t_target_net_spread ?? 0.03;
  const [tCutoffInput, setTCutoffInput] = useState('');
  const [savingTCutoff, setSavingTCutoff] = useState(false);
  const tCutoff = account?.config?.t_exit_cutoff ?? defaultConfig.t_exit_cutoff ?? '14:50';
  const [tCutoffDayInput, setTCutoffDayInput] = useState('');
  const tCutoffDay = account?.config?.t_exit_cutoff_day ?? defaultConfig.t_exit_cutoff_day ?? 'T+1';
  // 超期未 arm 处理：持有 ≥N 交易日后对未激活 trailing 的弱家的处理方式（下拉框二选一）。
  const [holdingDaysInput, setHoldingDaysInput] = useState('');
  const [holdingModeInput, setHoldingModeInput] = useState('');
  const [holdingTpInput, setHoldingTpInput] = useState('');
  const [savingHolding, setSavingHolding] = useState(false);
  const holdingDays = account?.config?.max_holding_days ?? null;
  const holdingMode = account?.config?.max_holding_mode ?? 'unarmed_clear';
  const holdingTp = account?.config?.holding_tp_override ?? null;
  // 指数 beta 腿（ETF）：个股空仓时用创业板 ETF 承接 beta，选到个股后卖出换股。
  const [etfSymbolInput, setEtfSymbolInput] = useState('');
  const [etfPctInput, setEtfPctInput] = useState('');
  const [etfEntryMaInput, setEtfEntryMaInput] = useState('');
  const [etfExitMaInput, setEtfExitMaInput] = useState('');
  const [etfStopInput, setEtfStopInput] = useState('');
  const [etfDevInput, setEtfDevInput] = useState('');
  const [etfCooldownInput, setEtfCooldownInput] = useState('');
  const [savingEtf, setSavingEtf] = useState(false);
  const etfEnabled = Boolean(account?.config?.etf_beta_enabled);
  const etfCoexist = Boolean(account?.config?.etf_beta_coexist);
  const etfSymbol = account?.config?.etf_symbol ?? 'sz.159915';
  const etfPct = account?.config?.etf_position_pct ?? 0.2;
  const etfEntryMa = account?.config?.etf_entry_ma_days ?? 60;
  const etfExitMa = account?.config?.etf_exit_ma_days ?? 20;
  const etfStop = account?.config?.etf_hard_stop_pct ?? 0.06;
  const etfDev = account?.config?.etf_entry_max_deviation ?? 0;
  const etfCooldown = account?.config?.etf_reentry_cooldown_days ?? 0;
  // 补位 ETF（cash_parking）：与回测页同口径；草稿 + 一次「保存补位」提交全部字段
  // （开启须至少勾选一只，先改草稿再保存，避免「开了但没选标的」被后端 400 卡住）。
  const [cpEnabledDraft, setCpEnabledDraft] = useState<boolean | null>(null);
  const [cpSymbolsDraft, setCpSymbolsDraft] = useState<string[] | null>(null);
  const [cpExitMaOnDraft, setCpExitMaOnDraft] = useState<boolean | null>(null);
  const [cpStopOnDraft, setCpStopOnDraft] = useState<boolean | null>(null);
  const [cpBudgetInput, setCpBudgetInput] = useState('');
  const [cpExitMaInput, setCpExitMaInput] = useState('');
  const [cpStopInput, setCpStopInput] = useState('');
  const [savingCashParking, setSavingCashParking] = useState(false);
  const cpEnabledCurrent = Boolean(account?.config?.etf_defensive_enabled);
  const cpSymbolsCurrent = account?.config?.etf_defensive_symbols ?? [];
  const cpBudgetCurrent = account?.config?.etf_defensive_budget_pct ?? 0;
  const cpExitMaCurrent = account?.config?.etf_defensive_exit_ma_days ?? 20;
  const cpExitMaOnCurrent = account?.config?.etf_defensive_exit_ma_enabled !== false;
  const cpStopCurrent = account?.config?.etf_defensive_hard_stop_pct ?? 0.06;
  const cpStopOnCurrent = account?.config?.etf_defensive_hard_stop_enabled !== false;
  const cpEnabled = cpEnabledDraft ?? cpEnabledCurrent;
  const cpSymbols = cpSymbolsDraft ?? cpSymbolsCurrent;
  const cpExitMaOn = cpExitMaOnDraft ?? cpExitMaOnCurrent;
  const cpStopOn = cpStopOnDraft ?? cpStopOnCurrent;
  const cpDirty = cpEnabledDraft !== null
    || cpSymbolsDraft !== null
    || cpExitMaOnDraft !== null
    || cpStopOnDraft !== null
    || draftDirty(cpBudgetInput, cpBudgetCurrent * 100)
    || draftDirty(cpExitMaInput, cpExitMaCurrent)
    || draftDirty(cpStopInput, cpStopCurrent * 100);

  const saveCashParking = async () => {
    if (!account) return;
    const symbols = cpSymbols;
    let budgetPct = cpBudgetInput === '' ? cpBudgetCurrent * 100 : Number(cpBudgetInput);
    // 首次开启且从未设过预算（旧配置默认 0）时给 40%，避免一开就撞上「预算须 >0」校验。
    if (cpEnabled && cpBudgetInput === '' && !(cpBudgetCurrent > 0)) budgetPct = 40;
    const exitMa = cpExitMaInput === '' ? cpExitMaCurrent : Number(cpExitMaInput);
    const stopPct = cpStopInput === '' ? cpStopCurrent * 100 : Number(cpStopInput);
    if (!Number.isFinite(budgetPct) || !Number.isFinite(exitMa) || !Number.isFinite(stopPct)) {
      setError('补位 ETF 参数须为数字。'); return;
    }
    // 与后端 StrategyConfig.__post_init__ 同口径预校验（关闭时后端不校验数值字段，前端同样跳过）。
    if (cpEnabled) {
      if (symbols.length === 0) { setError('开启补位 ETF 前须至少勾选一只补位 ETF。'); return; }
      if (symbols.includes(etfSymbol) || new Set(symbols).size !== symbols.length) {
        setError('补位 ETF 不能与主 ETF 相同或重复勾选。'); return;
      }
      if (!(budgetPct > 0 && budgetPct <= 70)) { setError('补位总预算须大于 0 且不超过 70%。'); return; }
      if (cpExitMaOn && (!Number.isInteger(exitMa) || exitMa < 2 || exitMa > 250)) {
        setError('补位出场均线须为 2–250 的整数交易日。'); return;
      }
      if (cpStopOn && !(stopPct > 0 && stopPct < 100)) {
        setError('补位硬止损须为 0–100% 之间的百分数（不含 0 与 100）。'); return;
      }
    }
    setSavingCashParking(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, {
        etf_defensive_enabled: cpEnabled,
        etf_defensive_symbols: symbols,
        etf_defensive_budget_pct: budgetPct / 100,
        etf_defensive_exit_ma_days: Math.round(exitMa),
        etf_defensive_exit_ma_enabled: cpExitMaOn,
        etf_defensive_hard_stop_enabled: cpStopOn,
        etf_defensive_hard_stop_pct: stopPct / 100,
      });
      setAccount(next);
      setCpEnabledDraft(null); setCpSymbolsDraft(null);
      setCpExitMaOnDraft(null); setCpStopOnDraft(null);
      setCpBudgetInput(''); setCpExitMaInput(''); setCpStopInput('');
      toast.success('补位 ETF 配置已更新，下一根 K 线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '补位 ETF 配置更新失败。');
    } finally {
      setSavingCashParking(false);
    }
  };
  // 16 笔加仓模式（v3.19）：金额曲线 + A3 严格度一次设定，替代旧开关。
  const [savingTier, setSavingTier] = useState(false);
  const pattern = effectivePattern(account?.config ?? {});
  const savePattern = async (nextPattern: InstallmentPattern) => {
    if (!account || nextPattern === pattern) return;
    setSavingTier(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { installment_pattern: nextPattern });
      setAccount(next);
      toast.success('16 笔加仓模式已更新：本轮保持不变，下一轮建仓起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '加仓模式更新失败。');
    } finally {
      setSavingTier(false);
    }
  };
  // 16 笔金额口径 + 缩放下限 + 最大个股持仓金额（与回测页同口径：fixed=绝对金额 / equity=按权益等比缩放）。
  const [scaleModeInput, setScaleModeInput] = useState('');
  const [scaleFloorInput, setScaleFloorInput] = useState('');
  const [maxPosInput, setMaxPosInput] = useState('');
  const [savingScale, setSavingScale] = useState(false);
  const scaleMode = account?.config?.installment_scale_mode ?? 'fixed';
  const scaleFloor = account?.config?.installment_scale_floor ?? 0.5;
  // 最大个股持仓金额（元；0 = 不限），UI 以「万」为单位编辑。
  const maxPosAmount = account?.config?.max_stock_position_amount ?? 0;
  const saveScale = async () => {
    if (!account) return;
    setSavingScale(true); setError('');
    try {
      const patch: Partial<Pick<StrategyConfig, 'installment_scale_mode' | 'installment_scale_floor' | 'max_stock_position_amount'>> = {};
      if (scaleModeInput && scaleModeInput !== scaleMode) {
        patch.installment_scale_mode = scaleModeInput as StrategyConfig['installment_scale_mode'];
      }
      if (scaleFloorInput !== '') {
        const floor = Number(scaleFloorInput);
        if (!Number.isFinite(floor) || floor <= 0 || floor > 1) {
          setError('缩放下限需为 0~1 之间的小数（默认 0.5）。');
          return;
        }
        if (Math.abs(floor - scaleFloor) > 1e-9) patch.installment_scale_floor = floor;
      }
      // 最大个股持仓金额：留空 = 沿用当前值（不回写）；显式 0 = 不限（发 0 清回不限）。
      // 负值无需再判：NumberInput 已按 min=0 clamp 为 0。
      if (maxPosInput !== '') {
        const wan = Number(maxPosInput);
        if (!Number.isFinite(wan)) {
          setError('最大个股持仓金额需为有效金额（万元，0 = 不限）。');
          return;
        }
        const amount = wan * 10000;
        if (wan === 0) {
          if (maxPosAmount !== 0) patch.max_stock_position_amount = 0;
        } else if (Math.abs(amount - maxPosAmount) > 1e-9) {
          patch.max_stock_position_amount = amount;
        }
      }
      if (Object.keys(patch).length === 0) {
        setError('没有需要保存的改动。');
        return;
      }
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setScaleModeInput(''); setScaleFloorInput(''); setMaxPosInput('');
      toast.success('16 笔金额口径已更新，下一笔加仓起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '16 笔金额口径更新失败。');
    } finally {
      setSavingScale(false);
    }
  };
  // 深跌幅当日做T：日内跌幅 ≥ 阈值时绕过底仓笔数门槛（关闭传 0，后端归一化为 None）。
  const [deepDropInput, setDeepDropInput] = useState('');
  const [savingDeepDrop, setSavingDeepDrop] = useState(false);
  const deepDropPct = account?.config?.t_deep_drop_pct ?? null;
  const saveDeepDrop = async (enabled: boolean) => {
    if (!account) return;
    setSavingDeepDrop(true); setError('');
    try {
      if (!enabled) {
        const next = await api.updateAccountConfig(account.id, { t_deep_drop_pct: 0 });
        setAccount(next); setDeepDropInput('');
        toast.success('深跌幅当日做T已关闭。');
      } else {
        const pct = Number(deepDropInput);
        if (!Number.isFinite(pct) || pct <= 0 || pct > 100) {
          setError('深跌幅阈值需为大于 0 且不超过 100 的百分数（0 = 关闭）。');
          return;
        }
        const next = await api.updateAccountConfig(account.id, { t_deep_drop_pct: pct / 100 });
        setAccount(next); setDeepDropInput('');
        toast.success(`深跌幅当日做T已开启：日内跌幅 ≥ ${number(pct, 1)}% 时绕过底仓笔数门槛。`);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '深跌幅当日做T更新失败。');
    } finally {
      setSavingDeepDrop(false);
    }
  };

  // 做T准入四阈值（最小振幅 / 换手率区间 / 最小期望净利）：一次性 PATCH，四项一起保存。
  const [tGate, setTGate] = useState({ amplitude: '', minTurnover: '', maxTurnover: '', netSpread: '' });
  const [savingTGate, setSavingTGate] = useState(false);
  const tMinAmplitude = account?.config?.t_min_amplitude ?? 0.04;
  const tMinTurnover = account?.config?.t_min_turnover ?? 0.03;
  const tMaxTurnover = account?.config?.t_max_turnover ?? 0.12;
  const tMinNetSpread = account?.config?.t_min_expected_net_spread ?? 0.03;
  const saveTGate = async () => {
    if (!account) return;
    const amplitude = Number(tGate.amplitude);
    const minTurnover = Number(tGate.minTurnover);
    const maxTurnover = Number(tGate.maxTurnover);
    const netSpread = Number(tGate.netSpread);
    if (!Number.isFinite(amplitude) || amplitude <= 0 || amplitude >= 100) { setError('最小振幅需为 0–100 之间的百分数。'); return; }
    if (!Number.isFinite(minTurnover) || minTurnover < 0 || minTurnover > 100) { setError('换手率下限需为 0–100 之间的百分数。'); return; }
    if (!Number.isFinite(maxTurnover) || maxTurnover <= 0 || maxTurnover > 100) { setError('换手率上限需为 0–100 之间的百分数。'); return; }
    if (!Number.isFinite(netSpread) || netSpread <= 0 || netSpread >= 100) { setError('最小期望净利需为 0–100 之间的百分数。'); return; }
    if (minTurnover > maxTurnover) { setError('换手率下限不能高于上限。'); return; }
    setSavingTGate(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, {
        t_min_amplitude: amplitude / 100, t_min_turnover: minTurnover / 100,
        t_max_turnover: maxTurnover / 100, t_min_expected_net_spread: netSpread / 100,
      });
      setAccount(next);
      setTGate({ amplitude: '', minTurnover: '', maxTurnover: '', netSpread: '' });
      toast.success('做T准入门槛已更新，下一根K线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做T准入门槛更新失败。');
    } finally {
      setSavingTGate(false);
    }
  };

  // 做T底仓笔数门槛：累计底仓（sequence_index）达到该笔数才允许做T准入（1~16 笔，默认 1 = 首笔建仓后即可）。
  // 深跌幅当日做T（t_deep_drop_pct）仍可绕过。单独 PATCH 保存。
  const [baseEntriesInput, setBaseEntriesInput] = useState('');
  const [savingBaseEntries, setSavingBaseEntries] = useState(false);
  const baseEntries = account?.config?.t_min_base_entries ?? 1;
  const saveBaseEntries = async () => {
    if (!account) return;
    const value = Number(baseEntriesInput);
    if (!Number.isInteger(value) || value < 1 || value > 16) {
      setError('底仓笔数门槛需为 1~16 之间的整数。');
      return;
    }
    setSavingBaseEntries(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { t_min_base_entries: value });
      setAccount(next);
      setBaseEntriesInput('');
      toast.success(`做T底仓笔数门槛已更新为 ${value} 笔，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做T底仓笔数门槛更新失败。');
    } finally {
      setSavingBaseEntries(false);
    }
  };

  // 做T每日次数上限：一个交易日内最多允许的做T完整回合数（1~20 整数，默认 1 = 旧行为每日一次）。
  // 单独 PATCH 保存，下一根K线起生效。
  const [dailyCountInput, setDailyCountInput] = useState('');
  const [savingDailyCount, setSavingDailyCount] = useState(false);
  const tDailyCount = account?.config?.t_daily_count ?? 1;
  const saveDailyCount = async () => {
    if (!account) return;
    const value = Number(dailyCountInput);
    if (!Number.isInteger(value) || value < 1 || value > 20) {
      setError('做T每日次数需为 1–20 的整数。');
      return;
    }
    setSavingDailyCount(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { t_daily_count: value });
      setAccount(next);
      setDailyCountInput('');
      toast.success(`做T每日次数已更新为 ${value} 次，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做T每日次数更新失败。');
    } finally {
      setSavingDailyCount(false);
    }
  };

  // Armed 量价背离缩量项口径：盘中把当日累计量折算成日量当量再与前5日均量比。
  // annualized=线性年化（默认，只会高估早盘量→缩量项偏保守）/debiased=实测分布去偏/
  // cumulative=旧口径（累计量直比，偏松，仅回滚）。缩量阈值一起保存。
  const [riskCaliber, setRiskCaliber] = useState('');
  const [riskRatio, setRiskRatio] = useState('');
  const [savingRisk, setSavingRisk] = useState(false);
  // 滑点模型（fixed/impact）+ 冲击系数 k。留空表示沿用当前值。
  const [slipModelInput, setSlipModelInput] = useState('');
  const [impactKInput, setImpactKInput] = useState('');
  const [savingSlip, setSavingSlip] = useState(false);
  // 闲置资金逆回购：开关 + 年化收益率区间（%）。留空表示沿用当前值。
  const repoEnabledCurrent = Boolean(account?.config?.idle_cash_repo_enabled);
  const repoMinCurrent = account?.config?.repo_yield_min ?? 0.010;
  const repoMaxCurrent = account?.config?.repo_yield_max ?? 0.015;
  const [repoEnabledDraft, setRepoEnabledDraft] = useState<boolean | null>(null);
  const [repoMinInput, setRepoMinInput] = useState('');
  const [repoMaxInput, setRepoMaxInput] = useState('');
  const [savingRepo, setSavingRepo] = useState(false);
  const saveRepo = async () => {
    if (!account) return;
    const enabled = repoEnabledDraft ?? repoEnabledCurrent;
    // 留空沿用当前值；填了就按 % → 小数换算。
    const minPct = repoMinInput === '' ? repoMinCurrent * 100 : Number(repoMinInput);
    const maxPct = repoMaxInput === '' ? repoMaxCurrent * 100 : Number(repoMaxInput);
    if (!Number.isFinite(minPct) || !Number.isFinite(maxPct)) { setError('逆回购年化收益率须为数字。'); return; }
    const minY = minPct / 100;
    const maxY = maxPct / 100;
    // 与后端 StrategyConfig.__post_init__ 同口径预校验：0 <= min <= max <= 10%。
    if (!(minY >= 0 && minY <= 0.1)) { setError('逆回购年化下限须为 0~10% 之间的小数。'); return; }
    if (!(maxY >= 0 && maxY <= 0.1)) { setError('逆回购年化上限须为 0~10% 之间的小数（上限最多 10%）。'); return; }
    if (minY > maxY) { setError('逆回购年化下限不能高于上限。'); return; }
    setSavingRepo(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, {
        idle_cash_repo_enabled: enabled,
        repo_yield_min: minY,
        repo_yield_max: maxY,
      });
      setAccount(next);
      setRepoEnabledDraft(null);
      setRepoMinInput('');
      setRepoMaxInput('');
      toast.success(enabled ? '闲置资金逆回购已开启，下一根K线起盘后结算。' : '闲置资金逆回购已关闭。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '逆回购配置更新失败。');
    } finally {
      setSavingRepo(false);
    }
  };
  const riskCaliberCurrent = account?.config?.risk_volume_caliber ?? 'annualized';
  const riskRatioCurrent = account?.config?.risk_volume_ratio ?? 0.8;
  const saveRiskCaliber = async () => {
    if (!account) return;
    const caliber = riskCaliber || riskCaliberCurrent;
    const ratioInput = riskRatio;
    const ratio = ratioInput === '' ? riskRatioCurrent * 100 : Number(ratioInput);
    if (!['annualized', 'debiased', 'cumulative'].includes(caliber)) {
      setError('缩量口径需为 annualized / debiased / cumulative 之一。');
      return;
    }
    if (!Number.isFinite(ratio) || ratio <= 0 || ratio > 100) {
      setError('缩量阈值需为 0–100 之间的百分数。');
      return;
    }
    setSavingRisk(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, {
        risk_volume_caliber: caliber,
        risk_volume_ratio: ratio / 100,
      });
      setAccount(next);
      setRiskCaliber('');
      setRiskRatio('');
      toast.success('Armed 量价背离缩量口径已更新，下一根K线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Armed 量价背离缩量口径更新失败。');
    } finally {
      setSavingRisk(false);
    }
  };

  // 滑点模型 / 冲击系数：走 updateAccountConfig 局部更新，下一根K线起生效。
  const slipModelCurrent = account?.config?.slippage_model ?? 'fixed';
  const impactKCurrent = account?.config?.impact_coefficient ?? 1.0;
  const saveSlippageModel = async () => {
    if (!account) return;
    const model = slipModelInput || slipModelCurrent;
    if (!['fixed', 'impact'].includes(model)) {
      setError('滑点模型需为 fixed / impact 之一。');
      return;
    }
    // 冲击系数仅在 impact 模式下需要；留空沿用当前值。
    const k = impactKInput === '' ? impactKCurrent : Number(impactKInput);
    if (!Number.isFinite(k) || k < 0) {
      setError('冲击系数不能为负。');
      return;
    }
    setSavingSlip(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, {
        slippage_model: model as 'fixed' | 'impact',
        impact_coefficient: k,
      });
      setAccount(next);
      setSlipModelInput('');
      setImpactKInput('');
      toast.success(model === 'impact' ? '冲击成本模型已更新，下一根K线起生效。' : '已切回固定滑点（bps），下一根K线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '滑点模型更新失败。');
    } finally {
      setSavingSlip(false);
    }
  };

  const saveTNetSpread = async () => {
    if (!account) return;
    const pct = Number(tSpreadInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct >= 100) { setError('做T净利止盈需为 0–100 之间的百分数。'); return; }
    setSavingTSpread(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { t_target_net_spread: pct / 100 });
      setAccount(next);
      setTSpreadInput('');
      toast.success(`做T净利止盈已更新为 ${number(pct, 2)}%，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做T净利止盈更新失败。');
    } finally {
      setSavingTSpread(false);
    }
  };

  const saveTCutoff = async () => {
    if (!account) return;
    const value = tCutoffInput.trim();
    if (value && !/^\d{1,2}:\d{2}$/.test(value)) { setError('截止时间需为 HH:MM 格式，如 14:50。'); return; }
    let normalized = tCutoff;
    if (value) {
      const [hh, mm] = value.split(':').map(Number);
      if (hh < 0 || hh > 23 || mm < 0 || mm > 59) { setError('截止时间需为合法的 24 小时制时间。'); return; }
      normalized = `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
    }
    // 下拉框改截止日（T+0 建仓当日 / T+1 次日），未动下拉则不传该字段。
    const day = tCutoffDayInput || tCutoffDay;
    const patch: Partial<StrategyConfig> = {};
    if (value) patch.t_exit_cutoff = normalized;
    if (tCutoffDayInput) patch.t_exit_cutoff_day = day as StrategyConfig['t_exit_cutoff_day'];
    setSavingTCutoff(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setTCutoffInput('');
      setTCutoffDayInput('');
      toast.success(`做T尾盘截止已更新为 ${day} ${normalized}，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做T截止时间更新失败。');
    } finally {
      setSavingTCutoff(false);
    }
  };

  const saveHoldingOverride = async () => {
    if (!account) return;
    const mode = (holdingModeInput || holdingMode) as StrategyConfig['max_holding_mode'];
    const days = Number(holdingDaysInput);
    if (!Number.isInteger(days) || days < 1) { setError('超期天数需为正整数交易日。'); return; }
    const patch: Record<string, unknown> = { max_holding_days: days, max_holding_mode: mode };
    if (mode === 'tp_override') {
      const pct = Number(holdingTpInput);
      if (!Number.isFinite(pct) || pct <= 0 || pct >= 100) { setError('降阈后止盈需为 0–100 之间的百分数（不含 0）。'); return; }
      patch.holding_tp_override = pct / 100;
    } else {
      // unarmed_clear 模式不读降阈值；清空该字段避免历史值残留造成误导。
      patch.holding_tp_override = null;
    }
    setSavingHolding(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setHoldingDaysInput('');
      setHoldingModeInput('');
      setHoldingTpInput('');
      const summary = mode === 'unarmed_clear'
        ? `持有 ≥${days} 日未 arm 即清`
        : `持有 ≥${days} 日后止盈降为 ${number(Number(patch.holding_tp_override) * 100, 2)}%`;
      toast.success(`超期未 arm 处理已更新：${summary}，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '超期未 arm 处理更新失败。');
    } finally {
      setSavingHolding(false);
    }
  };

  // 硬性最大持仓天数：持有 ≥N 个交易日后无条件强平（0 = 不限/关闭）。
  // 独立于超期降阈止盈（那个只降阈，这个是到期强制清仓兜底）。
  const [forceExitInput, setForceExitInput] = useState('');
  const [savingForceExit, setSavingForceExit] = useState(false);
  const forceExitDays = account?.config?.force_exit_holding_days ?? 0;
  const saveForceExit = async () => {
    if (!account) return;
    const value = Number(forceExitInput);
    if (!Number.isInteger(value) || value < 0 || value > 250) {
      setError('最大持仓天数需为 0~250 之间的整数（0 = 不限）。');
      return;
    }
    setSavingForceExit(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { force_exit_holding_days: value });
      setAccount(next);
      setForceExitInput('');
      toast.success(value > 0
        ? `最大持仓天数已更新为 ${value} 个交易日，超期无条件强平。`
        : '最大持仓天数已关闭（不限）。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '最大持仓天数更新失败。');
    } finally {
      setSavingForceExit(false);
    }
  };

  // 硬止损：持仓价格收益 ≤ 该线立即清仓（0 = 关闭，负值 = 止损比例）。
  const [stopLossInput, setStopLossInput] = useState('');
  const [savingStopLoss, setSavingStopLoss] = useState(false);
  const stopLossPct = account?.config?.stop_loss_pct ?? 0;
  const saveStopLoss = async () => {
    if (!account) return;
    const value = Number(stopLossInput);
    if (!Number.isFinite(value) || value < -100 || value > 0) {
      setError('硬止损需为 -100%~0 之间的数值（0 = 关闭）。');
      return;
    }
    setSavingStopLoss(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { stop_loss_pct: value / 100 });
      setAccount(next);
      setStopLossInput('');
      toast.success(value < 0
        ? `硬止损已更新为 -${Math.abs(value)}%（浮亏到线即平仓）。`
        : '硬止损已关闭（0 = 不触发）。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '硬止损更新失败。');
    } finally {
      setSavingStopLoss(false);
    }
  };

  // 做 T 总开关：关闭后不再新开做T回合（当前持仓与轮动不受影响，仅停新开）。
  const [savingEnableT, setSavingEnableT] = useState(false);
  const enableT = account?.config?.enable_t ?? true;
  const toggleEnableT = async (checked: boolean) => {
    if (!account) return;
    setSavingEnableT(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { enable_t: checked });
      setAccount(next);
      toast.success(checked ? '做 T 已开启：满足条件时恢复新开做T回合。' : '做 T 已关闭：不再新开做T回合，当前持仓与轮动不受影响。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '做 T 开关更新失败。');
    } finally {
      setSavingEnableT(false);
    }
  };

  // 逆 T（先卖后买）：高位高抛一笔可卖底仓、价格回落到回补阈值再买回；与正 T 相互独立。
  const [savingReverseT, setSavingReverseT] = useState(false);
  const enableReverseT = account?.config?.enable_reverse_t ?? false;
  const rtNetSpread = account?.config?.reverse_t_target_net_spread ?? 0.012;
  const rtStopLoss = account?.config?.reverse_t_stop_loss_pct ?? -0.015;
  const rtExitCutoff = account?.config?.reverse_t_exit_cutoff ?? '14:50';
  const rtEntryStart = account?.config?.reverse_t_entry_start ?? null;
  const rtRally = account?.config?.reverse_t_rally_pct ?? 0.02;
  const rtDailyCount = account?.config?.reverse_t_daily_count ?? 1;
  const rtGapRatio = account?.config?.reverse_t_max_gap_ratio ?? 0.5;
  const rtLossCap = account?.config?.reverse_t_daily_loss_cap ?? null;
  const [rtSpreadInput, setRtSpreadInput] = useState('');
  const [rtStopInput, setRtStopInput] = useState('');
  const [rtCutoffInput, setRtCutoffInput] = useState('');
  const [rtEntryInput, setRtEntryInput] = useState('');
  const [rtRallyInput, setRtRallyInput] = useState('');
  const [rtCountInput, setRtCountInput] = useState('');
  const [rtGapInput, setRtGapInput] = useState('');
  const [rtLossCapInput, setRtLossCapInput] = useState('');
  // 统一的类型安全 PATCH：入参为 Partial<StrategyConfig>（受 api.ts Pick 白名单约束），不绕过类型。
  const patchReverseT = async (patch: Partial<StrategyConfig>, successMsg: string) => {
    if (!account) return;
    setSavingReverseT(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      toast.success(successMsg);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '逆T配置更新失败。');
    } finally {
      setSavingReverseT(false);
    }
  };
  const toggleEnableReverseT = (checked: boolean) => {
    void patchReverseT({ enable_reverse_t: checked }, checked ? '逆 T 已开启：满足条件时先卖后买。' : '逆 T 已关闭：不再新开逆T回合，当前持仓不受影响。');
  };
  const saveReverseTNetSpread = () => {
    const pct = Number(rtSpreadInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct >= 100) { setError('逆T净利回补阈值需为 0–100 之间的百分数（不含两端）。'); return; }
    setRtSpreadInput('');
    void patchReverseT({ reverse_t_target_net_spread: pct / 100 }, `逆T净利回补阈值已更新为 ${number(pct, 2)}%，下一根K线起生效。`);
  };
  const saveReverseTStop = () => {
    const pct = Number(rtStopInput);
    if (!Number.isFinite(pct) || pct > 0 || pct < -100) { setError('逆T缺口腿止损需为 -100~0 之间的百分数（0 = 关闭，负值 = 止损比例）。'); return; }
    setRtStopInput('');
    void patchReverseT({ reverse_t_stop_loss_pct: pct / 100 }, `逆T缺口腿止损已更新为 ${number(pct, 2)}%，下一根K线起生效。`);
  };
  const saveReverseTCutoff = () => {
    const value = rtCutoffInput.trim();
    if (!/^\d{1,2}:\d{2}$/.test(value)) { setError('逆T尾盘截止需为 HH:MM 格式，如 14:50。'); return; }
    const [hh, mm] = value.split(':').map(Number);
    if (hh < 0 || hh > 23 || mm < 0 || mm > 59) { setError('逆T尾盘截止需为合法的 24 小时制时间。'); return; }
    setRtCutoffInput('');
    void patchReverseT({ reverse_t_exit_cutoff: `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}` }, `逆T尾盘截止已更新为 ${value}，下一根K线起生效。`);
  };
  const saveReverseTEntryStart = () => {
    const value = rtEntryInput.trim();
    if (value === '') {
      setRtEntryInput('');
      void patchReverseT({ reverse_t_entry_start: null }, '逆T入场窗口下限已清空：不再限制高抛入场时间。');
      return;
    }
    if (!/^\d{1,2}:\d{2}$/.test(value)) { setError('逆T入场窗口下限需为 HH:MM 格式，如 09:40；留空 = 不限制。'); return; }
    const [hh, mm] = value.split(':').map(Number);
    if (hh < 0 || hh > 23 || mm < 0 || mm > 59) { setError('逆T入场窗口下限需为合法的 24 小时制时间。'); return; }
    setRtEntryInput('');
    void patchReverseT({ reverse_t_entry_start: `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}` }, `逆T入场窗口下限已更新为 ${value}，下一根K线起生效。`);
  };
  const saveReverseTTriggers = () => {
    const patch: Partial<StrategyConfig> = {};
    if (rtRallyInput !== '') {
      const rally = Number(rtRallyInput);
      if (!Number.isFinite(rally) || rally < 0 || rally > 100) { setError('逆T高位触发涨幅需为 0–100 之间的百分数（0 = 关闭该项）。'); return; }
      patch.reverse_t_rally_pct = rally / 100;
    }
    if (rtCountInput !== '') {
      const cnt = Number(rtCountInput);
      if (!Number.isInteger(cnt) || cnt < 1 || cnt > 20) { setError('逆T每日次数需为 1–20 的整数。'); return; }
      patch.reverse_t_daily_count = cnt;
    }
    if (rtGapInput !== '') {
      const gap = Number(rtGapInput);
      if (!Number.isFinite(gap) || gap <= 0 || gap > 100) { setError('逆T缺口比例上限需为 0–100 之间的百分数（不含 0）。'); return; }
      patch.reverse_t_max_gap_ratio = gap / 100;
    }
    if (Object.keys(patch).length === 0) { setError('没有需要保存的改动（触发涨幅 / 每日次数 / 缺口比例均留空）。'); return; }
    setRtRallyInput(''); setRtCountInput(''); setRtGapInput('');
    void patchReverseT(patch, '逆T触发与限额已更新，下一根K线起生效。');
  };
  const saveReverseTLossCap = () => {
    const value = rtLossCapInput.trim();
    if (value === '') {
      setRtLossCapInput('');
      void patchReverseT({ reverse_t_daily_loss_cap: null }, '逆T当日亏损熔断已关闭。');
      return;
    }
    const pct = Number(value);
    if (!Number.isFinite(pct) || pct >= 0 || pct < -100) { setError('逆T当日亏损熔断需为 -100~0 之间且不为 0 的负百分数；留空 = 关闭。'); return; }
    setRtLossCapInput('');
    void patchReverseT({ reverse_t_daily_loss_cap: pct / 100 }, `逆T当日亏损熔断已更新为 ${number(pct, 2)}%，下一根K线起生效。`);
  };

  // ATR 自适应止损：模式 + 倍数 / 幅度下限 / 幅度上限（floor/cap 存小数，UI 用 % 换算）。
  const [slModeInput, setSlModeInput] = useState('');
  const [slAtrMultInput, setSlAtrMultInput] = useState('');
  const [slAtrFloorInput, setSlAtrFloorInput] = useState('');
  const [slAtrCapInput, setSlAtrCapInput] = useState('');
  const [savingSlMode, setSavingSlMode] = useState(false);
  const [savingSlAtr, setSavingSlAtr] = useState(false);
  const stopLossMode = account?.config?.stop_loss_mode ?? 'fixed';
  const slAtrMult = account?.config?.stop_loss_atr_mult ?? 2.0;
  const slAtrFloor = account?.config?.stop_loss_atr_floor ?? 0.10;
  const slAtrCap = account?.config?.stop_loss_atr_cap ?? 0.25;
  const saveStopLossMode = async (value: StrategyConfig['stop_loss_mode']) => {
    if (!account) return;
    setSavingSlMode(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { stop_loss_mode: value });
      setAccount(next);
      setSlModeInput('');
      toast.success(value === 'atr' ? '止损模式已切换为 ATR 自适应（按倍数×ATR/价格，clamp 到上下限）。' : '止损模式已切换为固定止损。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '止损模式更新失败。');
    } finally {
      setSavingSlMode(false);
    }
  };
  const saveStopLossAtr = async () => {
    if (!account) return;
    const patch: Partial<Pick<StrategyConfig, 'stop_loss_atr_mult' | 'stop_loss_atr_floor' | 'stop_loss_atr_cap'>> = {};
    let changed = false;
    if (slAtrMultInput !== '') {
      const m = Number(slAtrMultInput);
      if (!Number.isFinite(m) || m < 0.1 || m > 10) { setError('ATR 倍数需在 0.1~10 之间。'); return; }
      if (Math.abs(m - slAtrMult) > 1e-9) { patch.stop_loss_atr_mult = m; changed = true; }
    }
    if (slAtrFloorInput !== '') {
      const f = Number(slAtrFloorInput) / 100;
      if (!Number.isFinite(f) || f <= 0 || f > 1) { setError('幅度下限需在 0~100% 之间。'); return; }
      if (Math.abs(f - slAtrFloor) > 1e-9) { patch.stop_loss_atr_floor = f; changed = true; }
    }
    if (slAtrCapInput !== '') {
      const c = Number(slAtrCapInput) / 100;
      if (!Number.isFinite(c) || c <= 0 || c > 1) { setError('幅度上限需在 0~100% 之间。'); return; }
      if (Math.abs(c - slAtrCap) > 1e-9) { patch.stop_loss_atr_cap = c; changed = true; }
    }
    if (!changed) { setError('没有需要保存的改动。'); return; }
    setSavingSlAtr(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setSlAtrMultInput(''); setSlAtrFloorInput(''); setSlAtrCapInput('');
      toast.success('ATR 自适应止损参数已更新，下一根 K 线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ATR 止损参数更新失败。');
    } finally {
      setSavingSlAtr(false);
    }
  };

  // 浮盈右侧回撤加仓节流：仅约束回撤加仓信号，A3 浮亏加仓不受限。
  const [ddMaxAddsInput, setDdMaxAddsInput] = useState('');
  const [ddGapDaysInput, setDdGapDaysInput] = useState('');
  const [savingDdAdds, setSavingDdAdds] = useState(false);
  const [savingDdGap, setSavingDdGap] = useState(false);
  const ddMaxAdds = account?.config?.right_drawdown_max_adds ?? 3;
  const ddGapDays = account?.config?.right_drawdown_gap_days ?? 2;
  const saveDdMaxAdds = async () => {
    if (!account) return;
    const n = Number(ddMaxAddsInput);
    if (!Number.isInteger(n) || n < 1 || n > 16) { setError('回撤加仓单轮上限需为 1~16 的整数（次）。'); return; }
    setSavingDdAdds(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { right_drawdown_max_adds: n });
      setAccount(next); setDdMaxAddsInput('');
      toast.success(`回撤加仓单轮上限已更新为 ${n} 次。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '回撤加仓上限更新失败。');
    } finally {
      setSavingDdAdds(false);
    }
  };
  const saveDdGapDays = async () => {
    if (!account) return;
    const n = Number(ddGapDaysInput);
    if (!Number.isInteger(n) || n < 1 || n > 20) { setError('回撤加仓最小间隔需为 1~20 的整数（交易日）。'); return; }
    setSavingDdGap(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { right_drawdown_gap_days: n });
      setAccount(next); setDdGapDaysInput('');
      toast.success(`回撤加仓最小间隔已更新为 ${n} 个交易日。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '回撤加仓间隔更新失败。');
    } finally {
      setSavingDdGap(false);
    }
  };

  // 价格轨 / 账户轨止盈：两条轨各自独立阈值、各自保存，互不影响（规范 §5.6 / §6.5）。
  // 不做一致性提示、不做两值自动同步；保存后由后端在下一根 K 线起按新阈值判定。
  const [priceTpInput, setPriceTpInput] = useState('');
  const [savingPriceTp, setSavingPriceTp] = useState(false);
  const [accountTpInput, setAccountTpInput] = useState('');
  const [savingAccountTp, setSavingAccountTp] = useState(false);
  const priceTpCurrent = account?.config?.price_take_profit ?? 0.15;
  const accountTpCurrent = account?.config?.account_take_profit ?? 0.15;
  const savePriceTakeProfit = async () => {
    if (!account) return;
    const pct = Number(priceTpInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct > 100) {
      setError('价格轨止盈需为 0–100 之间的百分数（不含 0）。');
      return;
    }
    setSavingPriceTp(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { price_take_profit: pct / 100 });
      setAccount(next);
      setPriceTpInput('');
      toast.success(`价格轨止盈已更新为 ${number(pct, 2)}%，下一根 K 线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '价格轨止盈更新失败。');
    } finally {
      setSavingPriceTp(false);
    }
  };
  const saveAccountTakeProfit = async () => {
    if (!account) return;
    const pct = Number(accountTpInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct > 100) {
      setError('账户轨止盈需为 0–100 之间的百分数（不含 0）。');
      return;
    }
    setSavingAccountTp(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { account_take_profit: pct / 100 });
      setAccount(next);
      setAccountTpInput('');
      toast.success(`账户轨止盈已更新为 ${number(pct, 2)}%，下一根 K 线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '账户轨止盈更新失败。');
    } finally {
      setSavingAccountTp(false);
    }
  };

  // 方案A 两段式止盈：达标转 trailing（激活点复用后端 price_take_profit=15%），从浮盈峰值回撤该比例清仓。
  const [savingTrailing, setSavingTrailing] = useState(false);
  const trailingEnabled = Boolean(account?.config?.trailing_take_profit_enabled);
  const trailingDd = account?.config?.trailing_drawdown_pct ?? 0.06;
  const [trailingDdInput, setTrailingDdInput] = useState('');
  // ATR 自适应（实验 M5）：阈值 = clamp(回撤清仓, 2×ATR/价格, 回撤上限)，上限须大于下限。
  const trailingAtrEnabled = Boolean(account?.config?.trailing_atr_adaptive);
  const trailingAtrCap = account?.config?.trailing_atr_cap ?? 0.15;
  const [trailingAtrCapInput, setTrailingAtrCapInput] = useState('');
  const toggleTrailing = async (checked: boolean) => {
    if (!account) return;
    setSavingTrailing(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { trailing_take_profit_enabled: checked });
      setAccount(next);
      toast.success(checked
        ? '达标转 Trailing 已开启：浮盈到价格轨止盈后转跟踪、回撤即清仓。'
        : '达标转 Trailing 已关闭：到点一次性清仓（旧行为）。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Trailing 开关更新失败。');
    } finally {
      setSavingTrailing(false);
    }
  };
  const saveTrailingDd = async () => {
    if (!account) return;
    const pct = Number(trailingDdInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct > 100) {
      setError('Trailing 回撤需为 0–100 之间的百分数（不含 0）。');
      return;
    }
    setSavingTrailing(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { trailing_drawdown_pct: pct / 100 });
      setAccount(next);
      setTrailingDdInput('');
      toast.success(`Trailing 回撤清仓已更新为 ${number(pct, 1)}%，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Trailing 回撤更新失败。');
    } finally {
      setSavingTrailing(false);
    }
  };
  const toggleTrailingAtr = async (checked: boolean) => {
    if (!account) return;
    setSavingTrailing(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { trailing_atr_adaptive: checked });
      setAccount(next);
      toast.success(checked
        ? 'Trailing ATR 自适应已开启：按 clamp(回撤清仓, 2×ATR/价格, 回撤上限) 动态放宽，高波动让大趋势奔跑。'
        : 'Trailing ATR 自适应已关闭：固定用回撤清仓比例。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Trailing ATR 开关更新失败。');
    } finally {
      setSavingTrailing(false);
    }
  };
  const saveTrailingAtrCap = async () => {
    if (!account) return;
    const pct = Number(trailingAtrCapInput);
    if (!Number.isFinite(pct) || pct <= 0 || pct > 100) {
      setError('Trailing 回撤上限需为 0–100 之间的百分数（不含 0）。');
      return;
    }
    if (pct / 100 <= trailingDd) {
      setError('Trailing 回撤上限须大于回撤清仓（下限），否则 ATR 自适应区间为空。');
      return;
    }
    setSavingTrailing(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { trailing_atr_cap: pct / 100 });
      setAccount(next);
      setTrailingAtrCapInput('');
      toast.success(`Trailing 回撤上限已更新为 ${number(pct, 1)}%，下一根K线起生效。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Trailing 回撤上限更新失败。');
    } finally {
      setSavingTrailing(false);
    }
  };

  const toggleEtfBeta = async (enabled: boolean) => {
    if (!account) return;
    setSavingEtf(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { etf_beta_enabled: enabled });
      setAccount(next);
      toast.success(enabled
        ? `ETF beta 腿已开启（${etfSymbol}，${number(etfPct * 100, 0)}% 权益）；个股空仓且指数在 ${etfEntryMa} 日线上方时持有，选到个股后卖出换股。`
        : 'ETF beta 腿已关闭，已有 ETF 持仓不会被自动清仓。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ETF beta 腿切换失败。');
    } finally {
      setSavingEtf(false);
    }
  };

  const toggleEtfCoexist = async (coexist: boolean) => {
    if (!account) return;
    setSavingEtf(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { etf_beta_coexist: coexist });
      setAccount(next);
      toast.success(coexist
        ? 'ETF 与个股并存：选到个股后不清 ETF，建仓额度按可用现金封顶，与个股共用现金。'
        : 'ETF 与个股互斥：回到「个股空仓才持 ETF、选到个股清仓」。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ETF 并存模式切换失败。');
    } finally {
      setSavingEtf(false);
    }
  };

  const toggleEtfRequireExitMa = async (require: boolean) => {
    if (!account) return;
    setSavingEtf(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { etf_entry_require_exit_ma: require });
      setAccount(next);
      toast.success(require
        ? 'ETF 入场须同时站上出场均线：防「刚清仓次日又买回」的隔日空转，V 型反弹入场会更晚。'
        : 'ETF 入场只看入场均线：不再被出场均线额外卡住，V 型反弹可更早入场。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ETF 入场门槛切换失败。');
    } finally {
      setSavingEtf(false);
    }
  };

  const saveEtfConfig = async () => {
    if (!account) return;
    const patch: Record<string, unknown> = {};
    if (etfSymbolInput) patch.etf_symbol = etfSymbolInput;
    if (etfPctInput !== '') {
      const pct = Number(etfPctInput);
      if (!Number.isFinite(pct) || pct <= 0 || pct > 100) { setError('ETF 仓位需为 0–100 之间的百分数（上限 100%，仍受可用现金封顶）。'); return; }
      patch.etf_position_pct = pct / 100;
    }
    if (etfEntryMaInput !== '') {
      const value = Number(etfEntryMaInput);
      if (!Number.isInteger(value) || value < 2 || value > 250) { setError('入场均线需为 2–250 的整数交易日。'); return; }
      patch.etf_entry_ma_days = value;
    }
    if (etfExitMaInput !== '') {
      const value = Number(etfExitMaInput);
      if (!Number.isInteger(value) || value < 2 || value > 250) { setError('出场均线需为 2–250 的整数交易日。'); return; }
      patch.etf_exit_ma_days = value;
    }
    if (etfStopInput !== '') {
      const value = Number(etfStopInput);
      if (!Number.isFinite(value) || value <= 0 || value >= 100) { setError('ETF 硬止损需为 0–100 之间的百分数。'); return; }
      patch.etf_hard_stop_pct = value / 100;
    }
    if (etfDevInput !== '') {
      const value = Number(etfDevInput);
      if (!Number.isFinite(value) || value < 0 || value >= 100) { setError('不追高上限需为 0–100 之间的百分数（0 关闭）。'); return; }
      patch.etf_entry_max_deviation = value / 100;
    }
    if (etfCooldownInput !== '') {
      const value = Number(etfCooldownInput);
      if (!Number.isInteger(value) || value < 0 || value > 60) { setError('清仓后冷却需为 0–60 的整数交易日（0 关闭）。'); return; }
      patch.etf_reentry_cooldown_days = value;
    }
    if (!Object.keys(patch).length) { setError('没有要更新的 ETF 配置字段。'); return; }
    setSavingEtf(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setEtfSymbolInput(''); setEtfPctInput(''); setEtfEntryMaInput('');
      setEtfExitMaInput(''); setEtfStopInput('');
      setEtfDevInput(''); setEtfCooldownInput('');
      toast.success('ETF beta 腿配置已更新，下一根 K 线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'ETF 配置更新失败。');
    } finally {
      setSavingEtf(false);
    }
  };

  // 盈利提现：把已落袋盈利从账户现金中取出（真实资金离场，减少可买资金与权益）。
  const [wdModeInput, setWdModeInput] = useState('');
  const [wdMethodInput, setWdMethodInput] = useState('');
  const [wdRatioInput, setWdRatioInput] = useState('');
  const [wdFixedInput, setWdFixedInput] = useState('');
  const [savingWithdraw, setSavingWithdraw] = useState(false);
  const wdMode = account?.config?.withdraw_mode ?? 'none';
  const wdMethod = account?.config?.withdraw_method ?? 'ratio';
  const wdRatio = account?.config?.withdraw_ratio ?? 0.2;
  const wdFixed = account?.config?.withdraw_fixed_amount ?? 5000;
  const wdSkipNoProfit = account?.config?.withdraw_skip_when_no_profit ?? true;

  const saveWithdrawConfig = async () => {
    if (!account) return;
    const patch: Record<string, unknown> = {};
    if (wdModeInput) {
      if (!['none', 'monthly', 'per_trade'].includes(wdModeInput)) { setError('提现模式不合法。'); return; }
      patch.withdraw_mode = wdModeInput;
    }
    if (wdMethodInput) {
      if (!['ratio', 'fixed'].includes(wdMethodInput)) { setError('提现方式不合法。'); return; }
      patch.withdraw_method = wdMethodInput;
    }
    if (wdRatioInput !== '') {
      const pct = Number(wdRatioInput);
      if (!Number.isFinite(pct) || pct <= 0 || pct > 100) { setError('提取比例需为 0–100 之间的百分数。'); return; }
      patch.withdraw_ratio = pct / 100;
    }
    if (wdFixedInput !== '') {
      const value = Number(wdFixedInput);
      if (!Number.isFinite(value) || value < 0) { setError('固定提取金额不能为负。'); return; }
      patch.withdraw_fixed_amount = value;
    }
    if (!Object.keys(patch).length) { setError('没有要更新的提现配置字段。'); return; }
    setSavingWithdraw(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      setWdModeInput(''); setWdMethodInput(''); setWdRatioInput(''); setWdFixedInput('');
      toast.success('盈利提现配置已更新，下一根 K 线起生效。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '盈利提现配置更新失败。');
    } finally {
      setSavingWithdraw(false);
    }
  };

  const toggleWithdrawSkip = async (checked: boolean) => {
    if (!account) return;
    setSavingWithdraw(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, { withdraw_skip_when_no_profit: checked });
      setAccount(next);
      toast.success(checked
        ? '当月不盈利则不提取已开启：无盈利月份不触发提现。'
        : '当月不盈利则不提取已关闭：无盈利月份仍按固定金额提取（仅以现金余额封顶）。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '提现开关更新失败。');
    } finally {
      setSavingWithdraw(false);
    }
  };

  const toggleRotation = async () => {
    if (!account) return;
    setTogglingRotation(true);
    setError('');
    try {
      const next = await api.setRotation(account.id, { enabled: !account.rotation?.enabled });
      setAccount(next);
      toast.success(next.rotation?.enabled ? '池内轮动已开启：清仓后按 L4 顺序换票，L0 关门则空仓等待。' : '池内轮动已关闭。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '轮动开关切换失败。');
    } finally {
      setTogglingRotation(false);
    }
  };

  // 实时重筛（换轮次口径修复）：模拟盘没有「选股漏斗」分组，三个 StrategyConfig 字段统一挂在轮动卡片上。
  // 默认值与后端 domain.py 一致：realtime_rescreen=true / block_same_day_stop_reentry=true / l3_intraday_mode=prorate_after_tail。
  const [savingRescreen, setSavingRescreen] = useState(false);
  const realtimeRescreen = account?.config?.realtime_rescreen !== false;
  const blockStopReentry = account?.config?.block_same_day_stop_reentry !== false;
  const l3IntradayMode = account?.config?.l3_intraday_mode === 'avg_only' ? 'avg_only' : 'prorate_after_tail';
  const saveRescreen = async (
    patch: Partial<Pick<StrategyConfig, 'realtime_rescreen' | 'block_same_day_stop_reentry' | 'l3_intraday_mode'>>,
    okText: string,
  ) => {
    if (!account) return;
    setSavingRescreen(true); setError('');
    try {
      const next = await api.updateAccountConfig(account.id, patch);
      setAccount(next);
      toast.success(okText);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '重筛口径更新失败。');
    } finally {
      setSavingRescreen(false);
    }
  };

  // 飞书群机器人通知：全局配置（不挂在账户上），每笔买卖成交各推一条卡片。
  // 输入框只填「要改的字段」，留空表示沿用当前值；页面上展示的地址/密钥一律用后端脱敏值。
  const [feishu, setFeishu] = useState<FeishuConfig | null>(null);
  const [feishuUrlInput, setFeishuUrlInput] = useState('');
  const [feishuSecretInput, setFeishuSecretInput] = useState('');
  const [savingFeishu, setSavingFeishu] = useState(false);
  const [testingFeishu, setTestingFeishu] = useState(false);
  const [feishuTestResult, setFeishuTestResult] = useState<FeishuTestResponse | null>(null);

  const loadFeishu = async () => {
    try {
      setFeishu(await fetchFeishu());
      setFeishuTestResult(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '飞书通知配置读取失败。');
    }
  };

  useEffect(() => { void loadFeishu(); }, []);

  const submitFeishuConfig = async () => {
    const patch: FeishuConfigPatch = {};
    if (feishuUrlInput.trim() !== '') patch.webhook_url = feishuUrlInput.trim();
    if (feishuSecretInput.trim() !== '') patch.sign_secret = feishuSecretInput.trim();
    if (!Object.keys(patch).length) { setError('没有要更新的飞书通知字段。'); return; }
    setSavingFeishu(true); setError('');
    try {
      setFeishu(await saveFeishuConfig(patch));
      setFeishuUrlInput(''); setFeishuSecretInput(''); setFeishuTestResult(null);
      toast.success('飞书通知配置已保存，后续成交会推送到该群。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '飞书通知配置保存失败。');
    } finally {
      setSavingFeishu(false);
    }
  };

  const toggleFeishuEnabled = async (checked: boolean) => {
    setSavingFeishu(true); setError('');
    try {
      setFeishu(await saveFeishuConfig({ enabled: checked }));
      toast.success(checked ? '飞书通知已开启：每笔买入/卖出成交各推一条卡片。' : '飞书通知已关闭：不再推送成交卡片。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '飞书通知开关更新失败。');
    } finally {
      setSavingFeishu(false);
    }
  };

  const sendFeishuTestMessage = async () => {
    setTestingFeishu(true); setError('');
    try {
      setFeishuTestResult(await sendFeishuTest());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '测试消息发送失败。');
    } finally {
      setTestingFeishu(false);
    }
  };

  // 飞书通知：测试消息的中文反馈（成功带飞书返回，失败带后端 error）。
  const feishuTestText = feishuTestResult
    ? (feishuTestResult.ok
      ? `飞书已收到测试卡片（HTTP ${feishuTestResult.status ?? '—'} · code ${feishuTestResult.code ?? 0}）。`
      : `测试消息未送达：${feishuTestResult.error || `HTTP ${feishuTestResult.status ?? '—'}（code ${feishuTestResult.code ?? '—'}）`}`)
    : '';
  // 飞书通知：生效地址来源（页面配置优先于环境变量）。
  const feishuSourceText = feishu?.source === 'settings' ? '页面配置' : feishu?.source === 'env' ? '环境变量' : '未配置';

  const placeOrder = async () => {
    if (!account) return;
    const code = cleanSymbolInput(symbol);
    if (code.length !== 6) { setError('请输入 6 位 A 股代码，例如 688200；沪深交易所由后端自动识别。'); return; }
    if (!Number.isInteger(quantity) || quantity <= 0) { setError('请填写正整数委托数量。'); return; }
    if (orderType === 'limit' && (!Number(limitPrice) || Number(limitPrice) <= 0)) { setError('限价委托需要填写大于 0 的委托价格。'); return; }
    setSubmitting(true); setError('');
    try {
      const result = await api.placeOrder(account.id, {
        symbol: code, side, order_type: orderType, quantity,
        limit_price: orderType === 'limit' ? Number(limitPrice) : undefined,
        purpose,
      });
      setAccount(result.account);
      resetRecordViews();
      toast.success(`${sideLabel(side)}委托已提交，状态：${statusLabel(result.order.status)}。`);
    } catch (cause) { setError(cause instanceof Error ? cause.message : '委托提交失败。'); }
    finally { setSubmitting(false); }
  };

  const cancelOrder = async (id: string | number) => {
    if (!account) return;
    setCancelling(id); setError('');
    try { setAccount(await api.cancelOrder(account.id, id)); resetRecordViews(); toast.success('委托已撤销，账户状态已同步。'); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '撤单失败。'); }
    finally { setCancelling(null); }
  };

  const resetAccount = async () => {
    if (!account) return;
    setResetting(true); setError(''); setPlaying(false);
    try {
      setAccount(await api.resetAccount(account.id));
      resetRecordViews();
      toast.success('虚拟账户已恢复至初始状态。');
      setPendingReset(false);
    } catch (cause) { setError(cause instanceof Error ? cause.message : '账户重置失败。'); }
    finally { setResetting(false); }
  };

  const currentDataset = datasets.find((item) => item.id === account?.dataset_id);
  const canCancel = (status: string) => ['open', 'pending', 'partial', 'partially_filled', 'new'].includes(status.toLowerCase());
  // 本轮入口日（后端从 strategy_state 只读投影）：用于「本轮持有自然日」卡片。
  const roundEntryDate = account?.round_entry_date ?? null;
  const roundHoldingDays = holdingDaysSince(roundEntryDate);

  // 各分组待修正校验条数（规范 §3.3 第 3 条）：展示校验错误，不改变保存语义。
  const configIssues = useMemo(() => validateStrategyConfig(account?.config ?? defaultConfig), [account?.config]);
  const sectionErrorCount = (id: SectionId) => SECTION_META[id].fields.filter((field) => field in configIssues).length;

  // 各分组收起态摘要（规范 §3.3 第 4 条）：显示当前值，展开态不显示避免重复。
  const sectionSummaries: Partial<Record<SectionId, string>> = {
    t: `净利 ${number(tNetSpread * 100, 1)}% · ${tCutoffDay} ${tCutoff} · 振幅 ≥ ${number(tMinAmplitude * 100, 1)}%${enableT ? '' : ' · 做T关'}`,
    'reverse-t': `逆 T ${enableReverseT ? '开' : '关'} · 回补 ${number(rtNetSpread * 100, 1)}% · ${rtExitCutoff}`,
    installment: `模式 ${pattern === 'uniform' ? '全档统一' : pattern === 'tier_decreasing' ? '多到少' : pattern === 'tier_flat' ? '平均' : '少到多'} · 口径 ${scaleMode === 'equity' ? '按权益等比' : '绝对金额'}`,
    'take-profit': `价格轨 ${number(priceTpCurrent * 100, 1)}% / 账户轨 ${number(accountTpCurrent * 100, 1)}% · Trailing ${trailingEnabled ? '开' : '关'}`,
    holding: `${holdingMode === 'tp_override' ? `超期降阈 ${holdingTp != null ? `${number(holdingTp * 100, 1)}%` : '—'}` : '未 arm 即清'} · ${holdingDays != null ? `${holdingDays} 日` : '超期不限'} · ${forceExitDays > 0 ? `强平 ${forceExitDays} 日` : '强平不限'}`,
    'stop-loss': stopLossMode === 'atr'
      ? `ATR ${number(slAtrMult, 1)}× · 幅度 ${number(slAtrFloor * 100, 0)}~${number(slAtrCap * 100, 0)}%`
      : (stopLossPct < 0 ? `固定止损 ${number(Math.abs(stopLossPct) * 100, 0)}%` : '止损关闭'),
    'risk-volume': `口径 ${riskCaliberCurrent} · 阈值 ${number(riskRatioCurrent * 100, 0)}%`,
    'etf-beta': `${etfSymbol} · ${number(etfPct * 100, 0)}% · ${etfEntryMa}/${etfExitMa} 日线${etfEnabled ? '' : ' · 关'}${cpEnabled ? ` · 补位 ${cpSymbols.length} 只 / ${number((cpBudgetCurrent > 0 ? cpBudgetCurrent : 0.4) * 100, 0)}%` : ' · 补位关'}`,
    repo: `${repoEnabledCurrent ? '开' : '关'} · 年化 ${number(repoMinCurrent * 100, 2)}~${number(repoMaxCurrent * 100, 2)}%`,
    withdraw: wdMode === 'none'
      ? '提现关闭'
      : `${wdMode === 'monthly' ? '每月提现' : '每笔提现'} · ${wdMethod === 'fixed' ? `固定 ${money(wdFixed)}` : `${number(wdRatio * 100, 0)}%`}`,
    friction: `佣金万${Number(fees.commission_rate.toFixed(3))} · 滑点 ${number(account?.config?.slippage_bps ?? 0, 0)}bps${slipModelCurrent === 'impact' ? '（冲击模型）' : ''}`,
  };

  // 当前分页返回的明细行（旧后端 / 加载中为空数组，表格显示空态；不做前端本地截断）。
  const orderRows = ordersData?.items ?? [];
  const tradeRows = tradesData?.items ?? [];
  const withdrawalRows = withdrawalsData?.items ?? [];

  // 方案 B：多字段共同保存（金额口径 / 超期规则 / 滑点）在条件字段切换时，按钮仍只渲染 1 个且落在最后一行控件右侧。
  const equityScale = (scaleModeInput || scaleMode) === 'equity';
  const scaleSave = (
    <SaveInline
      label="保存" ariaLabel="保存金额口径"
      onClick={() => void saveScale()}
      saving={savingScale}
      dirty={draftDirty(scaleModeInput, scaleMode) || draftDirty(scaleFloorInput, scaleFloor) || draftDirty(maxPosInput, maxPosAmount / 10000)}
    />
  );
  const holdingTpMode = (holdingModeInput || holdingMode) === 'tp_override';
  const holdingSave = (
    <SaveInline
      label="保存" ariaLabel="保存超期规则"
      onClick={() => void saveHoldingOverride()}
      disabled={holdingDaysInput === '' || (holdingTpMode && holdingTpInput === '')}
      saving={savingHolding}
      dirty={draftDirty(holdingDaysInput, holdingDays) || draftDirty(holdingModeInput, holdingMode) || draftDirty(holdingTpInput, holdingTp != null ? holdingTp * 100 : null)}
    />
  );
  const slipImpact = (slipModelInput || slipModelCurrent) === 'impact';
  const slipSave = (
    <SaveInline
      label="保存" ariaLabel="保存滑点"
      onClick={() => void saveSlippageModel()}
      saving={savingSlip}
      dirty={draftDirty(slipModelInput, slipModelCurrent) || draftDirty(impactKInput, impactKCurrent)}
    />
  );
  const withdrawSave = (
    <SaveInline
      label="保存" ariaLabel="保存提现配置"
      onClick={() => void saveWithdrawConfig()}
      saving={savingWithdraw}
      dirty={draftDirty(wdModeInput, wdMode) || draftDirty(wdMethodInput, wdMethod) || draftDirty(wdRatioInput, wdRatio * 100) || draftDirty(wdFixedInput, wdFixed)}
    />
  );

  return (
    <div className="animate-[page-in_.22s_ease-out]">
      <PageHeader
        eyebrow="EXECUTION / PAPER"
        title="模拟交易"
        description="接入腾讯 5 分钟实时快照，观察委托、T+1 可卖约束与双账本状态。"
        actions={account ? <Button variant="outline" size="sm" onClick={() => void refreshAccount(account.id)} disabled={loading}><RefreshCw className={loading ? 'animate-spin' : ''} />刷新账户</Button> : undefined}
      />
      {error && <ErrorBanner message={error} onClose={() => setError('')} onRetry={() => void load()} />}

      {loading && !account ? <Panel><Loading label="正在读取模拟账户" /></Panel> : !account ? (
        <Panel title="建立本地虚拟账户" description="账户仅用于规则与撮合验证，不连接券商，不产生真实资金变动。" action={<Landmark className="size-4" />}>
          <FormGrid>
            <Field label="账户名称" wide><Input value={accountName} onChange={(event) => setAccountName(event.target.value)} /></Field>
            <Field label="初始资金"><NumberInput unit="CNY" min={1} step={10000} precision={0} value={initialCash} onChange={(value) => { const parsed = Number(value); setInitialCash(Number.isFinite(parsed) ? parsed : 0); }} /></Field>
            <Field label="行情数据集" hint="用于逐根推送" wide>
              <SelectField value={datasetId || '__none__'} onValueChange={(value) => { const nextValue = value === '__none__' ? '' : value; setDatasetId(nextValue); const selected = datasets.find((item) => item.id === nextValue); if (selected) setSymbol(cleanSymbolInput(selected.symbol)); }} options={[{ value: '__none__', label: '暂不绑定' }, ...datasets.map((item) => ({ value: item.id, label: `${item.name} · ${displaySymbol(item.symbol)} · ${item.timeframe}` }))]} ariaLabel="行情数据集" />
            </Field>
            <SwitchRow label="自动执行策略" description="复用回测 LayeredTStrategy 状态机" checked={autoStrategy} onCheckedChange={setAutoStrategy} className="w-full self-end sm:w-[260px]" />
          </FormGrid>
          <Button className="mt-3 w-full sm:w-auto" onClick={() => void createAccount()} disabled={creating}>{creating ? <><Loader2 className="animate-spin" />正在创建</> : <><Plus />创建虚拟账户</>}</Button>
        </Panel>
      ) : (
        <>
          <div className="mb-3 flex flex-col gap-2 rounded-xl border bg-card px-3.5 py-3 shadow-xs lg:flex-row lg:items-center lg:justify-between">
            <div className="flex items-center gap-2.5">
              <span className="grid size-9 place-items-center rounded-lg bg-accent font-mono text-sm font-medium text-accent-foreground">{account.name.slice(0, 1).toUpperCase()}</span>
              <div><strong className="block text-[13px]">{account.name}</strong><span className="block font-mono text-[10px] text-muted-foreground">ID {account.id.slice(0, 12)} · 游标 {integer(account.cursor)}</span><span className="block text-[10px] text-muted-foreground">单账户模式：模拟交易与飞书推送均归属此账户；选股页「一键带入」将在确认后重置并更新此账户</span></div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="outline" size="sm" onClick={() => void toggleAutoStrategy()} disabled={togglingAuto}><RefreshCw className={togglingAuto ? 'animate-spin' : ''} />{account.auto_strategy ? '自动策略开启' : '自动策略关闭'}</Button>
              {currentDataset?.is_synthetic && <SyntheticNotice compact />}
              <Badge tone={lower(account.status) === 'active' ? 'green' : 'neutral'}>{statusLabel(account.status)}</Badge>
              {rotation?.enabled && <Badge tone="indigo">池内轮动</Badge>}
              <span className="text-[11px] text-muted-foreground">状态机 <b className="font-mono text-foreground">{account.armed_state}</b></span>
              <span className="text-[11px] text-muted-foreground">序列 <b className="font-mono text-foreground">{account.sequence_index} / 16</b></span>
            </div>
          </div>

          <MetricGrid columns={4}>
            <Metric label="账户权益" value={money(account.equity)} icon={<Wallet className="size-3.5" />} sub={`初始资金 ${money(account.initial_cash, 0)}`} />
            <Metric
              label="净收益"
              value={signedMoney(accountMetrics?.net_profit)}
              tone={accountMetrics ? (accountMetrics.net_profit >= 0 ? 'positive' : 'negative') : ''}
              sub={accountMetrics && accountMetrics.profit_withdrawn > 0
                ? `含盈利出金 ${money(accountMetrics.profit_withdrawn)}（已落袋）`
                : '权益 − 初始资金（盈利提现加回）'}
            />
            <Metric
              label="总收益率"
              value={signedPercent(accountMetrics?.total_return)}
              tone={accountMetrics ? (accountMetrics.total_return >= 0 ? 'positive' : 'negative') : ''}
              sub="净收益 / 初始资金"
            />
            <Metric
              label="盈利出金"
              value={money(accountMetrics?.profit_withdrawn)}
              tone={accountMetrics && accountMetrics.profit_withdrawn > 0 ? 'positive' : ''}
              sub={`累计提现 ${money(accountMetrics?.total_withdrawn ?? account.total_withdrawn)} · ${integer(accountMetrics?.withdrawn_count ?? account.withdrawals_total ?? 0)} 笔`}
            />
            <Metric label="可用资金" value={money(account.available_cash)} sub={`账面现金 ${money(account.cash)}`} />
            <Metric label="持仓市值" value={money(account.market_value)} sub={`敞口 ${account.equity ? number(account.market_value / account.equity * 100, 1) : '0.0'}%`} />
            <Metric
              label="已实现盈亏"
              value={signedMoney(account.realized_pnl)}
              tone={account.realized_pnl >= 0 ? 'positive' : 'negative'}
              sub={`${integer(accountMetrics?.total_trades ?? account.trades_total ?? 0)} 笔成交 · 总费用 ${money(account.total_fees)}`}
            />
            <Metric label="累计提现" value={money(account.total_withdrawn)} tone={account.total_withdrawn > 0 ? 'positive' : undefined} sub={account.total_withdrawn > 0 ? `${account.withdrawals_total ?? 0} 笔已取出` : '盈利提现关闭'} />
            <Metric
              label="逆回购收益"
              value={signedMoney(accountMetrics?.repo_income_total ?? 0)}
              tone={accountMetrics && (accountMetrics.repo_income_total ?? 0) > 0 ? 'positive' : ''}
              sub="累计 · 已计入现金/权益"
              title="闲置资金逆回购累计收益（元，Σ paper_equity.repo_income，来自 /metrics 的 repo_income_total）"
            />
            <Metric
              label="ETF beta 净盈亏"
              value={signedMoney(accountMetrics?.beta_pnl)}
              tone={accountMetrics ? (accountMetrics.beta_pnl >= 0 ? 'positive' : 'negative') : ''}
              sub={betaSummary
                ? (betaSummary.enabled
                  ? `${integer(betaSummary.trade_count)} 笔成交 · 持仓 ${integer(betaSummary.position_qty)} 份`
                  : 'ETF beta 腿未启用')
                : '读时派生（BETA 卖出已实现）'}
            />
            <Metric
              label="做 T 笔数"
              value={integer(accountMetrics?.t_trade_count)}
              sub={`做 T 净贡献 ${signedMoney(accountMetrics?.t_net_profit ?? account.t_net_profit)}`}
            />
            {/* 逆T（先卖后买）：仅当开关开启或已有逆T数据时展示，避免旧后端/未开逆T显示 0 干扰 */}
            {(enableReverseT || (accountMetrics?.reverse_t_trade_count ?? 0) > 0 || (accountMetrics?.reverse_t_net_profit ?? 0) !== 0) && (
              <Metric
                label="逆 T 笔数"
                value={integer(accountMetrics?.reverse_t_trade_count)}
                sub={`逆 T 净贡献 ${signedMoney(accountMetrics?.reverse_t_net_profit)}`}
              />
            )}
            <Metric
              label="本轮持有"
              value={roundHoldingDays === null ? '—' : `${integer(roundHoldingDays)} 天`}
              sub={roundEntryDate ? `入口日 ${shortDate(roundEntryDate)}（自然日）` : '本轮未建仓 / 已清仓'}
            />
          </MetricGrid>

          {switches && (
            <Panel
              className="mb-3"
              title="策略开关（账户配置快照）"
              description={`来自账户创建 / 更新时定格的 config，不回读全局设置；快照时间 ${switches.config_snapshot_at ? dateTime(switches.config_snapshot_at) : '—'}`}
              action={<Button variant="outline" size="sm" onClick={() => setSwitchesOpen(!switchesOpen)}>{switchesOpen ? <ChevronDown /> : <ChevronRight />}{switchesOpen ? '收起' : '展开'}</Button>}
            >
              {!switchesOpen ? (
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(switches.switches).map(([group, items]) => (
                    <span key={group} className="rounded-md border bg-card px-2 py-1 text-[10px]">
                      <small className="mr-1 text-muted-foreground">{group}</small>
                      <b className="font-mono text-foreground">{items.filter((item) => item.enabled).length}/{items.length}</b> 开启
                    </span>
                  ))}
                </div>
              ) : (
                <div className="grid gap-2 lg:grid-cols-2">
                  {Object.entries(switches.switches).map(([group, items]) => (
                    <div key={group} className="rounded-lg border bg-muted/20 p-2.5">
                      <div className="mb-1.5 flex items-center justify-between">
                        <strong className="text-[12px]">{group}</strong>
                        <span className="text-[10px] text-muted-foreground">{items.filter((item) => item.enabled).length}/{items.length} 开启</span>
                      </div>
                      <div className="grid gap-1">
                        {items.map((item) => (
                          <div key={item.key} title={item.hint || item.label} className={cn('flex items-center justify-between gap-2 rounded border bg-card px-2 py-1 text-[11px]', !item.enabled && 'opacity-55')}>
                            <span className="flex min-w-0 items-center gap-1.5">
                              <Badge tone={item.enabled ? 'green' : 'neutral'}>{item.enabled ? '开' : '关'}</Badge>
                              <span className="truncate">{item.label}</span>
                            </span>
                            <span className="shrink-0 font-mono text-[11px] text-foreground">{item.value}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </Panel>
          )}

          <div className="mb-3">
            {/* 9 个策略参数分组及其工具条仅自动策略开启时渲染（恢复旧行为）；withdraw / friction 常显。 */}
            {account.auto_strategy && (
              <>
              <SectionToolbar
              className="mb-1.5"
              allOpen={sections.allOpen}
              allCollapsed={sections.allCollapsed}
              onExpandAll={sections.expandAll}
              onCollapseAll={sections.collapseAll}
              hint={`${PAPER_SECTIONS.length} 组 · 已展开 ${PAPER_SECTIONS.filter((id) => sections.isOpen(id)).length} 组`}
              />

            {/* 1. 做 T（日内做差价） */}
            <div className="mb-1.5">
            <ParamSection
              id="t"
              title={SECTION_META.t.title}
              icon={<SectionIcon id="t" />}
              description="日内做差价：T 仓扣完成本后净利达到该幅度即平 T（T0 当天满足就当天做完）；截止日到截止时间（默认 T+1 14:50）仍未止盈则无条件强平。改动保存后下一根 K 线起生效。"
              summary={sectionSummaries.t}
              action={(
                <span className="inline-flex items-center gap-1.5 text-[11px]">
                  <span>启用</span>
                  <Switch aria-label="启用做 T" checked={enableT} onCheckedChange={(checked) => void toggleEnableT(checked)} disabled={savingEnableT} />
                </span>
              )}
              errorCount={sectionErrorCount('t')}
              open={sections.isOpen('t')}
              onOpenChange={(next) => sections.setOpen('t', next)}
            >
              <fieldset disabled={!enableT} className="m-0 min-w-0 border-0 p-0">
                <ParamGrid cols={PAPER_GRID_COLS}>
                  <ParamField
                    label="净利止盈（%）"
                    hint={`当前 ${number(tNetSpread * 100, 2)}%（扣成本后）；留空沿用当前值，填入新值点保存。做 T 为正 T，卖出走可卖底仓份额、不裸卖。`}
                    save={<SaveInline label="保存" ariaLabel="保存止盈" onClick={() => void saveTNetSpread()} disabled={tSpreadInput === ''} saving={savingTSpread} dirty={draftDirty(tSpreadInput, tNetSpread * 100)} />}
                  >
                    <NumberInput unit="%" min={0} max={100} step={0.1} allowEmpty placeholder={number(tNetSpread * 100, 2)} value={tSpreadInput} onChange={setTSpreadInput} disabled={savingTSpread} />
                  </ParamField>
                  <ParamField label="截止日" hint="T+1 = 次日尾盘截止（默认）；T+0 = 建仓当日到点即强平">
                    <SelectField value={tCutoffDayInput || tCutoffDay} onValueChange={setTCutoffDayInput} disabled={savingTCutoff} options={[
                      { value: 'T+1', label: 'T+1 · 次日尾盘（默认）' },
                      { value: 'T+0', label: 'T+0 · 建仓当日' },
                    ]} ariaLabel="做 T 截止日" />
                  </ParamField>
                  <ParamField
                    label="截止时间"
                    hint={`当前 ${tCutoff}（HH:MM，尾盘强平）`}
                    save={<SaveInline label="保存" ariaLabel="保存截止" onClick={() => void saveTCutoff()} disabled={tCutoffInput === '' && tCutoffDayInput === ''} saving={savingTCutoff} dirty={draftDirty(tCutoffInput, tCutoff) || draftDirty(tCutoffDayInput, tCutoffDay)} />}
                  >
                    <Input type="time" step={300} value={tCutoffInput} onChange={(event) => setTCutoffInput(event.target.value)} disabled={savingTCutoff} />
                  </ParamField>
                </ParamGrid>
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-1.5 border-t pt-1.5">
                  <div className="flex min-w-0 flex-col">
                    <span className="flex h-[18px] min-w-0 items-center gap-2">
                      <Switch checked={deepDropPct != null} onCheckedChange={(checked) => (checked ? setDeepDropInput(String(Number(((deepDropPct ?? 0.1) * 100).toFixed(1)))) : void saveDeepDrop(false))} disabled={savingDeepDrop} />
                      <strong className="min-w-0 truncate text-[12px] font-medium leading-[18px]">深跌幅当日做T</strong>
                    </span>
                    <small
                      className="block h-3 truncate text-[10px] leading-3 text-muted-foreground"
                      title={deepDropPct != null ? `日内跌幅 ≥ ${number(deepDropPct * 100, 1)}% 时绕过底仓笔数门槛（极端恐慌日抢反弹）` : '关闭'}
                    >
                      {deepDropPct != null ? `日内跌幅 ≥ ${number(deepDropPct * 100, 1)}% 时绕过底仓笔数门槛（极端恐慌日抢反弹）` : '关闭'}
                    </small>
                  </div>
                  {deepDropPct != null && (
                    <ParamField
                      label="阈值（%）"
                      hint="大于 0 且 ≤100，0 = 关闭"
                      save={<SaveInline label="保存" ariaLabel="保存阈值" onClick={() => void saveDeepDrop(true)} disabled={deepDropInput === ''} saving={savingDeepDrop} dirty={draftDirty(deepDropInput, deepDropPct * 100)} />}
                    >
                      <NumberInput unit="%" min={0.5} max={100} step={0.5} allowEmpty placeholder={number(deepDropPct * 100, 1)} value={deepDropInput} onChange={setDeepDropInput} disabled={savingDeepDrop} />
                    </ParamField>
                  )}
                </ParamGrid>
                <div className="mt-1.5 border-t pt-1.5">
                  <strong className="block text-[12px] leading-[18px]">做 T 准入门槛</strong>
                  <ParamGrid cols={PAPER_GRID_COLS} className="mt-1.5">
                    <ParamField label="最小振幅（%）" hint="近5根平均振幅下限">
                      <NumberInput unit="%" min={0} max={100} step={0.5} allowEmpty placeholder={number(tMinAmplitude * 100, 2)} value={tGate.amplitude} onChange={(value) => setTGate((prev) => ({ ...prev, amplitude: value }))} disabled={savingTGate} />
                    </ParamField>
                    <ParamField label="换手下限（%）" hint="当日换手率下限">
                      <NumberInput unit="%" min={0} max={100} step={0.5} allowEmpty placeholder={number(tMinTurnover * 100, 2)} value={tGate.minTurnover} onChange={(value) => setTGate((prev) => ({ ...prev, minTurnover: value }))} disabled={savingTGate} />
                    </ParamField>
                    <ParamField label="换手上限（%）" hint="当日换手率上限">
                      <NumberInput unit="%" min={0} max={100} step={0.5} allowEmpty placeholder={number(tMaxTurnover * 100, 2)} value={tGate.maxTurnover} onChange={(value) => setTGate((prev) => ({ ...prev, maxTurnover: value }))} disabled={savingTGate} />
                    </ParamField>
                    <ParamField
                      label="期望净利（%）"
                      hint="振幅扣成本后仍需 ≥"
                      save={<SaveInline label="保存" ariaLabel="保存门槛" onClick={() => void saveTGate()} disabled={!tGate.amplitude || !tGate.minTurnover || !tGate.maxTurnover || !tGate.netSpread} saving={savingTGate} dirty={draftDirty(tGate.amplitude, tMinAmplitude * 100) || draftDirty(tGate.minTurnover, tMinTurnover * 100) || draftDirty(tGate.maxTurnover, tMaxTurnover * 100) || draftDirty(tGate.netSpread, tMinNetSpread * 100)} />}
                    >
                      <NumberInput unit="%" min={0} max={100} step={0.5} allowEmpty placeholder={number(tMinNetSpread * 100, 2)} value={tGate.netSpread} onChange={(value) => setTGate((prev) => ({ ...prev, netSpread: value }))} disabled={savingTGate} />
                    </ParamField>
                  </ParamGrid>
                  <ParamGrid cols={PAPER_GRID_COLS} className="mt-2.5">
                    <ParamField
                      label="底仓笔数门槛（笔）"
                      hint="累计底仓达该笔数才允许做T准入（1~16，默认 1 = 首笔建仓后即可）；深跌幅当日可绕过"
                      save={<SaveInline label="保存" ariaLabel="保存门槛" onClick={() => void saveBaseEntries()} disabled={baseEntriesInput === ''} saving={savingBaseEntries} dirty={draftDirty(baseEntriesInput, baseEntries)} />}
                    >
                      <NumberInput unit="笔" min={1} max={16} step={1} allowEmpty placeholder={String(baseEntries)} value={baseEntriesInput} onChange={setBaseEntriesInput} disabled={savingBaseEntries} />
                    </ParamField>
                    <ParamField
                      label="每日次数上限（次）"
                      hint="日内最多做T回合数（1~20，默认1）"
                      save={<SaveInline label="保存" ariaLabel="保存次数" onClick={() => void saveDailyCount()} disabled={dailyCountInput === ''} saving={savingDailyCount} dirty={draftDirty(dailyCountInput, tDailyCount)} />}
                    >
                      <NumberInput unit="次" min={1} max={20} step={1} allowEmpty placeholder={String(tDailyCount)} value={dailyCountInput} onChange={setDailyCountInput} disabled={savingDailyCount} />
                    </ParamField>
                  </ParamGrid>
                </div>
              </fieldset>
            </ParamSection>
            </div>

            {/* 2. 逆 T（先卖后买） */}
            <div className="mb-1.5">
            <ParamSection
              id="reverse-t"
              title={SECTION_META['reverse-t'].title}
              icon={<SectionIcon id="reverse-t" />}
              description="高位高抛一笔可卖底仓、价格回落到回补阈值再买回；与正 T 相互独立。改动保存后下一根 K 线起生效。"
              summary={sectionSummaries['reverse-t']}
              action={(
                <span className="inline-flex items-center gap-1.5 text-[11px]">
                  <span>启用</span>
                  <Switch aria-label="启用逆 T" checked={enableReverseT} onCheckedChange={toggleEnableReverseT} disabled={savingReverseT} />
                </span>
              )}
              errorCount={sectionErrorCount('reverse-t')}
              open={sections.isOpen('reverse-t')}
              onOpenChange={(next) => sections.setOpen('reverse-t', next)}
            >
              <fieldset disabled={!enableReverseT} className="m-0 min-w-0 border-0 p-0">
                <ParamGrid cols={PAPER_GRID_COLS}>
                  <ParamField
                    label="净利回补阈值（%）"
                    hint={`当前 ${number(rtNetSpread * 100, 2)}%（高抛后回落该幅度即买回）；留空沿用当前值，填入新值点保存。逆 T 为先卖后买，高抛走可卖底仓份额、不裸卖。`}
                    save={<SaveInline label="保存" ariaLabel="保存回补" onClick={saveReverseTNetSpread} disabled={rtSpreadInput === ''} saving={savingReverseT} dirty={draftDirty(rtSpreadInput, rtNetSpread * 100)} />}
                  >
                    <NumberInput unit="%" min={0} max={100} step={0.1} allowEmpty placeholder={number(rtNetSpread * 100, 2)} value={rtSpreadInput} onChange={setRtSpreadInput} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField
                    label="缺口腿止损（%）"
                    hint={`当前 ${number(rtStopLoss * 100, 2)}%（0 = 关闭，负值 = 止损比例）`}
                    save={<SaveInline label="保存" ariaLabel="保存止损" onClick={saveReverseTStop} disabled={rtStopInput === ''} saving={savingReverseT} dirty={draftDirty(rtStopInput, rtStopLoss * 100)} />}
                  >
                    <NumberInput unit="%" min={-100} max={0} step={0.1} allowEmpty placeholder={number(rtStopLoss * 100, 2)} value={rtStopInput} onChange={setRtStopInput} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField
                    label="尾盘截止时间"
                    hint={`当前 ${rtExitCutoff}（HH:MM，到点未买回则尾盘买回）`}
                    save={<SaveInline label="保存" ariaLabel="保存截止" onClick={saveReverseTCutoff} disabled={rtCutoffInput === ''} saving={savingReverseT} dirty={draftDirty(rtCutoffInput, rtExitCutoff)} />}
                  >
                    <Input type="time" step={300} value={rtCutoffInput} onChange={(event) => setRtCutoffInput(event.target.value)} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField
                    label="入场窗口下限"
                    hint={`当前 ${rtEntryStart ?? '不限制'}（HH:MM，上界固定 14:00；留空 = 不限制）`}
                    save={<SaveInline label="保存" ariaLabel="保存窗口" onClick={saveReverseTEntryStart} saving={savingReverseT} dirty={draftDirty(rtEntryInput, rtEntryStart)} />}
                  >
                    <Input type="time" step={300} value={rtEntryInput} onChange={(event) => setRtEntryInput(event.target.value)} disabled={savingReverseT} />
                  </ParamField>
                </ParamGrid>
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-2 border-t pt-1.5">
                  <ParamField label="高位触发涨幅（%）" hint="当日涨幅达到该幅度才高抛（0~100%，0 = 关闭该项）">
                    <NumberInput unit="%" min={0} max={100} step={0.1} allowEmpty placeholder={number(rtRally * 100, 2)} value={rtRallyInput} onChange={setRtRallyInput} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField label="每日次数上限（次）" hint="日内最多逆T回合数（1~20，默认1）">
                    <NumberInput unit="次" min={1} max={20} step={1} allowEmpty placeholder={String(rtDailyCount)} value={rtCountInput} onChange={setRtCountInput} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField
                    label="缺口比例上限（%）"
                    hint="单次缺口 ≤ 可卖底仓 × 该比例（0~100%，不含 0）"
                    save={<SaveInline label="保存" ariaLabel="保存触发与限额" onClick={saveReverseTTriggers} saving={savingReverseT} dirty={draftDirty(rtRallyInput, rtRally * 100) || draftDirty(rtCountInput, rtDailyCount) || draftDirty(rtGapInput, rtGapRatio * 100)} />}
                  >
                    <NumberInput unit="%" min={0} max={100} step={5} allowEmpty placeholder={number(rtGapRatio * 100, 0)} value={rtGapInput} onChange={setRtGapInput} disabled={savingReverseT} />
                  </ParamField>
                  <ParamField
                    label="当日亏损熔断（%）"
                    hint={`当前 ${rtLossCap != null ? `${number(rtLossCap * 100, 2)}%` : '关闭'}（-100~0 且不为 0 的负值；留空 = 关闭）`}
                    save={<SaveInline label="保存" ariaLabel="保存熔断" onClick={saveReverseTLossCap} saving={savingReverseT} dirty={draftDirty(rtLossCapInput, rtLossCap != null ? rtLossCap * 100 : null)} />}
                  >
                    <NumberInput unit="%" min={-100} max={0} step={0.1} allowEmpty placeholder={rtLossCap != null ? number(rtLossCap * 100, 2) : '留空=关闭'} value={rtLossCapInput} onChange={setRtLossCapInput} disabled={savingReverseT} />
                  </ParamField>
                </ParamGrid>
              </fieldset>
            </ParamSection>
            </div>

            {/* 3. 加仓（16 笔） */}
            <div className="mb-1.5">
            <ParamSection
              id="installment"
              title={SECTION_META.installment.title}
              icon={<SectionIcon id="installment" />}
              description="金额曲线与 A3 严格度一次设定：少到多 / 多到少 / 平均 / 全档统一。切换后本轮保持不变，下一轮建仓起生效。"
              summary={sectionSummaries.installment}
              action={<div className="flex items-center gap-2"><span className="text-[10px] text-muted-foreground">{pattern === 'uniform' ? '全档统一' : pattern === 'tier_decreasing' ? '多到少' : pattern === 'tier_flat' ? '平均' : '少到多'}{savingTier ? ' · 保存中' : ''}</span>{savingTier ? <Loader2 className="animate-spin h-3.5 w-3.5" /> : null}</div>}
              errorCount={sectionErrorCount('installment')}
              open={sections.isOpen('installment')}
              onOpenChange={(next) => sections.setOpen('installment', next)}
            >
              <InstallmentPatternPicker value={pattern} onChange={(value) => void savePattern(value)} disabled={savingTier} />
              <ParamGrid cols={PAPER_GRID_COLS} className="mt-1.5 border-t pt-1.5">
                <ParamField
                  label="16 笔金额口径"
                  hint={`fixed=绝对金额（默认，向后兼容）；equity=按权益等比缩放；A3 逐档加严：档1 最松（浮亏 + 当日缩量）→ 档2 + 收盘站回前3日低点 → 档3 + 此前破过新低 → 档4 最严（+ 缩量 < 5日均量 × ${number(account.config.oversold_volume_ratio ?? 0.8, 2)}）。${account.config.installment_pattern ? '下一轮建仓起生效（本轮已定格，架构原则 3）。对应配置字段 installment_pattern，回测页同步可调，可先回测验证。' : '当前为老配置（未显式设置模式），按金额序列与严格度自动识别；点选任一模式即迁移。'}`}
                  save={equityScale ? undefined : scaleSave}
                >
                  <SelectField value={scaleModeInput || scaleMode} onValueChange={setScaleModeInput} disabled={savingScale} options={[
                    { value: 'fixed', label: 'fixed · 绝对金额（默认）' },
                    { value: 'equity', label: 'equity · 按权益等比缩放' },
                  ]} ariaLabel="16 笔金额口径" />
                </ParamField>
                <ParamField
                  label="缩放下限（倍）"
                  hint="equity 模式下的放大倍数下限：权益回撤时最少按该倍数下注（默认 0.5）；fixed 模式下不生效但可预填"
                >
                  <NumberInput step={0.1} min={0.05} max={1} allowEmpty placeholder={number(scaleFloor, 2)} value={scaleFloorInput} onChange={setScaleFloorInput} disabled={savingScale} />
                </ParamField>
                {equityScale && (
                  <ParamField
                    label="最大个股持仓金额"
                    hint={`当前 ${maxPosAmount > 0 ? `${number(maxPosAmount / 10000, 2)} 万` : '不限'}（万元，0 = 不限；留空 = 沿用当前值）。equity 口径下单只个股累计永久投入封顶，达上限后不再加仓（先到先停），保存后下一笔加仓起生效`}
                    save={scaleSave}
                  >
                    <NumberInput unit="万" min={0} step={10} allowEmpty placeholder={maxPosAmount > 0 ? number(maxPosAmount / 10000, 2) : '0'} value={maxPosInput} onChange={setMaxPosInput} disabled={savingScale} />
                  </ParamField>
                )}
                <ParamField
                  label="回撤加仓单轮上限（次）"
                  hint={`当前 ${ddMaxAdds} 次（达上限即不再回撤加仓，默认 3）；仅约束浮盈右侧回撤加仓，A3 浮亏加仓不受限；下一根 K 线起生效。`}
                  save={<SaveInline label="保存" ariaLabel="保存上限" onClick={() => void saveDdMaxAdds()} disabled={ddMaxAddsInput === ''} saving={savingDdAdds} dirty={draftDirty(ddMaxAddsInput, ddMaxAdds)} />}
                >
                  <NumberInput unit="次" min={1} max={16} step={1} allowEmpty placeholder={String(ddMaxAdds)} value={ddMaxAddsInput} onChange={setDdMaxAddsInput} disabled={savingDdAdds} />
                </ParamField>
                <ParamField
                  label="回撤加仓最小间隔（交易日）"
                  hint={`当前 ${ddGapDays} 个交易日（默认 2 = 相邻交易日不连加）`}
                  save={<SaveInline label="保存" ariaLabel="保存间隔" onClick={() => void saveDdGapDays()} disabled={ddGapDaysInput === ''} saving={savingDdGap} dirty={draftDirty(ddGapDaysInput, ddGapDays)} />}
                >
                  <NumberInput unit="交易日" min={1} max={20} step={1} allowEmpty placeholder={String(ddGapDays)} value={ddGapDaysInput} onChange={setDdGapDaysInput} disabled={savingDdGap} />
                </ParamField>
              </ParamGrid>
            </ParamSection>
            </div>

            {/* 4. 止盈（价格轨 / 账户轨 / Trailing） */}
            <div className="mb-1.5">
            <ParamSection
              id="take-profit"
              title={SECTION_META['take-profit'].title}
              icon={<SectionIcon id="take-profit" />}
              description="价格轨与账户轨各自独立判定、各自保存；开启 Trailing 后达标转为跟踪浮盈峰值、从峰值回撤设定比例才清仓。"
              summary={sectionSummaries['take-profit']}
              action={(
                <span className="inline-flex items-center gap-1.5 text-[11px]">
                  <span>达标转 Trailing</span>
                  <Switch aria-label="达标转 Trailing" checked={trailingEnabled} onCheckedChange={(checked) => void toggleTrailing(checked)} disabled={savingTrailing} />
                </span>
              )}
              errorCount={sectionErrorCount('take-profit')}
              open={sections.isOpen('take-profit')}
              onOpenChange={(next) => sections.setOpen('take-profit', next)}
            >
              {/* 止盈 4 个字段合并为一个栅格：4 列等分正好填满整行（自动 220px 轨道会留 1 条空轨）。 */}
              <ParamGrid cols="grid-cols-1 sm:grid-cols-2 xl:grid-cols-4">
                <ParamField
                  label="价格轨止盈（%）"
                  hint={`当前 ${number(priceTpCurrent * 100, 2)}%（个股腿浮动盈亏达到即清仓，独立判定；保存后下一根 K 线起生效）`}
                  save={<SaveInline label="保存" ariaLabel="保存价格轨" onClick={() => void savePriceTakeProfit()} disabled={priceTpInput === ''} saving={savingPriceTp} dirty={draftDirty(priceTpInput, priceTpCurrent * 100)} />}
                >
                  <NumberInput unit="%" min={0.1} max={100} step={0.1} allowEmpty placeholder={number(priceTpCurrent * 100, 2)} value={priceTpInput} onChange={setPriceTpInput} disabled={savingPriceTp} />
                </ParamField>
                <ParamField
                  label="账户轨止盈（%）"
                  hint={`当前 ${number(accountTpCurrent * 100, 2)}%（账户收益 = 个股腿浮动盈亏 + 本轮做T/逆T净贡献，达到即清仓，独立判定；保存后下一根 K 线起生效）`}
                  save={<SaveInline label="保存" ariaLabel="保存账户轨" onClick={() => void saveAccountTakeProfit()} disabled={accountTpInput === ''} saving={savingAccountTp} dirty={draftDirty(accountTpInput, accountTpCurrent * 100)} />}
                >
                  <NumberInput unit="%" min={0.1} max={100} step={0.1} allowEmpty placeholder={number(accountTpCurrent * 100, 2)} value={accountTpInput} onChange={setAccountTpInput} disabled={savingAccountTp} />
                </ParamField>
                <ParamField
                  label="回撤清仓（%）"
                  hint={`当前 ${number(trailingDd * 100, 1)}%（从浮盈峰值回撤多少清仓）；开启后浮盈达到价格轨止盈（默认 15%）不立即清仓，转为跟踪浮盈峰值、从峰值回撤设定比例才清仓；关闭 = 到点即一次性清仓（旧行为）。激活点复用价格轨止盈，不额外设阈值。回撤比例越大越「拿得住」，越小越「锁利快」。改动保存后下一根 K 线起生效。`}
                  fieldsetDisabled={!trailingEnabled}
                  save={<SaveInline label="保存" ariaLabel="保存回撤" onClick={() => void saveTrailingDd()} disabled={!trailingEnabled || trailingDdInput === ''} saving={savingTrailing} dirty={draftDirty(trailingDdInput, trailingDd * 100)} />}
                >
                  <NumberInput unit="%" min={0.1} max={100} step={0.5} allowEmpty placeholder={number(trailingDd * 100, 1)} value={trailingDdInput} onChange={setTrailingDdInput} disabled={savingTrailing} />
                </ParamField>
                <ParamField
                  label="回撤上限（%）"
                  hint={`当前 ${number(trailingAtrCap * 100, 1)}%（ATR 自适应时阈值最高到此，须大于回撤清仓）`}
                  fieldsetDisabled={!trailingEnabled}
                  action={<InlineSwitch checked={trailingAtrEnabled} onCheckedChange={(checked) => void toggleTrailingAtr(checked)} label="ATR 自适应" title="ATR 自适应回撤（实验M5）：开启后每根 bar 按 clamp(回撤清仓, 2×ATR/价格, 回撤上限) 动态放宽阈值；关闭 = 固定用回撤清仓比例" disabled={savingTrailing || !trailingEnabled} />}
                  save={<SaveInline label="保存" ariaLabel="保存上限" onClick={() => void saveTrailingAtrCap()} disabled={!trailingEnabled || trailingAtrCapInput === ''} saving={savingTrailing} dirty={draftDirty(trailingAtrCapInput, trailingAtrCap * 100)} />}
                >
                  <NumberInput unit="%" min={0.1} max={100} step={0.5} allowEmpty placeholder={number(trailingAtrCap * 100, 1)} value={trailingAtrCapInput} onChange={setTrailingAtrCapInput} disabled={savingTrailing} />
                </ParamField>
              </ParamGrid>
            </ParamSection>
            </div>

            {/* 5. 超期与最大持仓（原「超期未 arm 处理」+「最大持仓天数」合并） */}
            <div className="mb-1.5">
            <ParamSection
              id="holding"
              title={SECTION_META.holding.title}
              icon={<SectionIcon id="holding" />}
              description="超期未 arm 处理与最大持仓天数强平兜底；两个子块各自保存、语义互不影响，保存后下一根 K 线起生效。"
              summary={sectionSummaries.holding}
              action={<Badge tone={holdingDays != null || forceExitDays > 0 ? 'indigo' : 'neutral'}>{holdingDays != null ? (holdingMode === 'unarmed_clear' ? '未arm即清' : '降阈止盈') : '超期关闭'}{forceExitDays > 0 ? ` · 强平 ${forceExitDays} 日` : ''}</Badge>}
              errorCount={sectionErrorCount('holding')}
              open={sections.isOpen('holding')}
              onOpenChange={(next) => sections.setOpen('holding', next)}
            >
              <div>
                <strong className="block text-[12px] leading-[18px]">超期未 arm 处理</strong>
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-1">
                  <ParamField label="模式" hint="unarmed_clear=持有N日未arm即清（默认）；tp_override=超期降阈止盈。unarmed_clear：持有 ≥N 日且 trailing 未 arm（未到 15% 激活点）立即清仓（+8% 也清）；tp_override：持有 ≥N 日后止盈阈值降为设定百分比（两项需同时填写）。建议 22 个交易日 / 3%。">
                    <SelectField value={holdingModeInput || holdingMode} onValueChange={setHoldingModeInput} disabled={savingHolding} options={[
                      { value: 'unarmed_clear', label: '持有 N 日未 arm 即清' },
                      { value: 'tp_override', label: '超期降阈止盈（降阈后止盈）' },
                    ]} ariaLabel="超期未 arm 处理模式" />
                  </ParamField>
                  <ParamField label="超期天数（交易日）" hint="持有 ≥N 个交易日后触发上方规则；留空=关闭" save={holdingTpMode ? undefined : holdingSave}>
                    <NumberInput unit="日" min={1} max={250} step={1} allowEmpty placeholder={holdingDays != null ? String(holdingDays) : '22'} value={holdingDaysInput} onChange={setHoldingDaysInput} disabled={savingHolding} />
                  </ParamField>
                  {holdingTpMode && (
                    <ParamField label="降阈后止盈（%）" hint="价格轨/账户轨同时降为该值" save={holdingSave}>
                      <NumberInput unit="%" min={0.1} max={100} step={0.1} allowEmpty placeholder={holdingTp != null ? number(holdingTp * 100, 2) : '3'} value={holdingTpInput} onChange={setHoldingTpInput} disabled={savingHolding} />
                    </ParamField>
                  )}
                </ParamGrid>
              </div>
              <div className="mt-2 border-t pt-1.5">
                <strong className="block text-[12px] leading-[18px]">最大持仓天数（强制清仓）</strong>
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-1">
                  <ParamField
                    label="最大持仓天数（交易日）"
                    hint="0 = 不限；超期无条件强平。独立于超期降阈止盈：那个只把止盈阈值降下来，这个到期直接强制清仓；默认 0 = 不限。"
                    save={<SaveInline label="保存" ariaLabel="保存强平" onClick={() => void saveForceExit()} disabled={forceExitInput === ''} saving={savingForceExit} dirty={draftDirty(forceExitInput, forceExitDays)} />}
                  >
                    <NumberInput unit="日" min={0} max={250} step={1} allowEmpty placeholder={String(forceExitDays)} value={forceExitInput} onChange={setForceExitInput} disabled={savingForceExit} />
                  </ParamField>
                </ParamGrid>
              </div>
            </ParamSection>
            </div>

            {/* 6. 止损 */}
            <div className="mb-1.5">
            <ParamSection
              id="stop-loss"
              title={SECTION_META['stop-loss'].title}
              icon={<SectionIcon id="stop-loss" />}
              description={`硬止损：浮亏到线即平仓，不等最大持仓天数强平；ATR 模式按倍数×ATR/价格 clamp 上下限。当前 ${stopLossMode === 'atr' ? `ATR ${number(slAtrMult, 1)}×（${number(slAtrFloor * 100, 0)}%~${number(slAtrCap * 100, 0)}%）` : stopLossPct < 0 ? `浮亏 ≤ ${Math.abs(stopLossPct * 100).toFixed(0)}% → 平仓` : '关闭'}`}
              summary={sectionSummaries['stop-loss']}
              action={<Badge tone={stopLossMode === 'atr' || stopLossPct < 0 ? 'indigo' : 'neutral'}>{stopLossMode === 'atr' ? 'ATR 自适应' : stopLossPct < 0 ? '已开启' : '关闭'}</Badge>}
              errorCount={sectionErrorCount('stop-loss')}
              open={sections.isOpen('stop-loss')}
              onOpenChange={(next) => sections.setOpen('stop-loss', next)}
            >
              <ParamGrid cols={PAPER_GRID_COLS}>
                <ParamField label="止损模式" hint="fixed=固定；atr=ATR 自适应；与超期强平互补：止损「亏到线就走」，超期「持有太久就走」；ATR 三参数各自填新值点保存、留空沿用；下一根 K 线起生效。">
                  <SelectField value={slModeInput || stopLossMode} onValueChange={(v) => void saveStopLossMode(v as StrategyConfig['stop_loss_mode'])} disabled={savingSlMode} options={[
                    { value: 'fixed', label: '固定止损' },
                    { value: 'atr', label: 'ATR 自适应' },
                  ]} ariaLabel="止损模式" />
                </ParamField>
                {stopLossMode === 'atr' ? (
                  <>
                    <ParamField label="ATR 倍数（×）" hint={`当前 ${number(slAtrMult, 1)}×`}>
                      <NumberInput unit="×" min={0.1} max={10} step={0.1} allowEmpty placeholder={number(slAtrMult, 1)} value={slAtrMultInput} onChange={setSlAtrMultInput} disabled={savingSlAtr} />
                    </ParamField>
                    <ParamField label="幅度下限（%）" hint={`当前 ${number(slAtrFloor * 100, 1)}%`}>
                      <NumberInput unit="%" min={0.1} max={100} step={0.5} allowEmpty placeholder={number(slAtrFloor * 100, 1)} value={slAtrFloorInput} onChange={setSlAtrFloorInput} disabled={savingSlAtr} />
                    </ParamField>
                    <ParamField
                      label="幅度上限（%）"
                      hint={`当前 ${number(slAtrCap * 100, 1)}%`}
                      save={<SaveInline label="保存" ariaLabel="保存 ATR 参数" onClick={() => void saveStopLossAtr()} saving={savingSlAtr} dirty={draftDirty(slAtrMultInput, slAtrMult) || draftDirty(slAtrFloorInput, slAtrFloor * 100) || draftDirty(slAtrCapInput, slAtrCap * 100)} />}
                    >
                      <NumberInput unit="%" min={0.1} max={100} step={0.5} allowEmpty placeholder={number(slAtrCap * 100, 1)} value={slAtrCapInput} onChange={setSlAtrCapInput} disabled={savingSlAtr} />
                    </ParamField>
                  </>
                ) : (
                  <ParamField
                    label="止损比例（%，负值）"
                    hint="0 = 关闭；与超期强平互补：止损「亏到线就走」，超期「持有太久就走」；下一根 K 线起生效。"
                    save={<SaveInline label="保存" ariaLabel="保存止损" onClick={() => void saveStopLoss()} disabled={stopLossInput === ''} saving={savingStopLoss} dirty={draftDirty(stopLossInput, stopLossPct * 100)} />}
                  >
                    <NumberInput unit="%" min={-100} max={0} step={1} allowEmpty placeholder={String((stopLossPct * 100).toFixed(0))} value={stopLossInput} onChange={setStopLossInput} disabled={savingStopLoss} />
                  </ParamField>
                )}
              </ParamGrid>
            </ParamSection>
            </div>

            {/* 7. 量价背离（缩量口径）：从原「做 T 止盈与截止」面板拆出 */}
            <div className="mb-1.5">
            <ParamSection
              id="risk-volume"
              title={SECTION_META['risk-volume'].title}
              icon={<SectionIcon id="risk-volume" />}
              description="Armed 区间量价背离辅助清仓的缩量口径与阈值；保存后下一根 K 线起生效。"
              summary={sectionSummaries['risk-volume']}
              errorCount={sectionErrorCount('risk-volume')}
              open={sections.isOpen('risk-volume')}
              onOpenChange={(next) => sections.setOpen('risk-volume', next)}
            >
              <ParamGrid cols={PAPER_GRID_COLS}>
                <ParamField label="缩量口径" hint="annualized=线性年化（默认）/debiased=实测去偏/cumulative=旧口径（回滚）">
                  <SelectField value={riskCaliber || riskCaliberCurrent} onValueChange={setRiskCaliber} disabled={savingRisk} options={[
                    { value: 'annualized', label: 'annualized · 线性年化（默认）' },
                    { value: 'debiased', label: 'debiased · 实测分布去偏' },
                    { value: 'cumulative', label: 'cumulative · 旧口径（回滚）' },
                  ]} ariaLabel="Armed 量价背离缩量口径" />
                </ParamField>
                <ParamField
                  label="缩量阈值（%）"
                  hint="折算后当日量能 < 前5日均量 × 该比例即缩量"
                  save={<SaveInline label="保存" ariaLabel="保存口径" onClick={() => void saveRiskCaliber()} saving={savingRisk} dirty={draftDirty(riskCaliber, riskCaliberCurrent) || draftDirty(riskRatio, riskRatioCurrent * 100)} />}
                >
                  <NumberInput unit="%" min={0.1} max={100} step={1} allowEmpty placeholder={number(riskRatioCurrent * 100, 0)} value={riskRatio} onChange={setRiskRatio} disabled={savingRisk} />
                </ParamField>
              </ParamGrid>
            </ParamSection>
            </div>

            {/* 8. ETF beta 腿 */}
            <div className="mb-1.5">
            <ParamSection
              id="etf-beta"
              title={SECTION_META['etf-beta'].title}
              icon={<SectionIcon id="etf-beta" />}
              description={`个股空仓期间用 ${etfSymbol} 承接 beta：指数收盘站上 ${etfEntryMa} 日线买入，跌破 ${etfExitMa} 日线或 ETF 较成本回撤 ${number(etfStop * 100, 1)}% 卖出；${etfCoexist ? '与个股并存：选到个股不清仓，共用现金。' : '一旦选出个股并建仓，ETF 卖出换股。'}`}
              summary={sectionSummaries['etf-beta']}
              action={(
                <span className="inline-flex items-center gap-1.5 text-[11px]">
                  <span>启用</span>
                  <Switch aria-label="启用 ETF beta 腿" checked={etfEnabled} onCheckedChange={(checked) => void toggleEtfBeta(checked)} disabled={savingEtf} />
                </span>
              )}
              errorCount={sectionErrorCount('etf-beta')}
              open={sections.isOpen('etf-beta')}
              onOpenChange={(next) => sections.setOpen('etf-beta', next)}
            >
              <fieldset disabled={!etfEnabled} className="m-0 min-w-0 border-0 p-0">
                <ParamGrid cols={PAPER_GRID_COLS}>
                  <ParamField label="ETF 代码" hint={`当前 ${etfSymbol}`}>
                    <SelectField value={etfSymbolInput || etfSymbol} onValueChange={setEtfSymbolInput} disabled={savingEtf || !etfEnabled} options={[{ value: 'sz.159915', label: 'sz.159915 · 创业板ETF易方达' }, { value: 'sz.159952', label: 'sz.159952 · 创业板ETF广发' }, { value: 'sz.159964', label: 'sz.159964 · 创业板ETF平安' }]} ariaLabel="ETF 代码" />
                  </ParamField>
                  <ParamField
                    label="仓位（%权益）"
                    hint={`当前 ${number(etfPct * 100, 0)}%`}
                    action={<InlineSwitch checked={etfCoexist} onCheckedChange={(checked) => void toggleEtfCoexist(checked)} label="与个股并存" title="与个股并存（不互斥）：选到个股后不清 ETF，与个股共用现金；建仓额度按可用现金封顶。关闭则回到「个股空仓才持 ETF、选到个股清仓」" disabled={savingEtf || !etfEnabled} />}
                  >
                    <NumberInput unit="%" min={1} max={100} step={1} allowEmpty placeholder={number(etfPct * 100, 0)} value={etfPctInput} onChange={setEtfPctInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                  <ParamField
                    label="入场均线（日）"
                    hint={`当前 ${etfEntryMa} 日；「双均线」开启时还须站上出场均线`}
                    action={<InlineSwitch checked={account?.config?.etf_entry_require_exit_ma !== false} onCheckedChange={(checked) => void toggleEtfRequireExitMa(checked)} label="双均线" title="入场须同时站上出场均线：开启（默认）时除站上入场均线外还须站上出场均线才建仓，防「刚跌破出场均线清仓、次日又买回」的 T+1 隔日空转；关闭则只看入场均线" disabled={savingEtf || !etfEnabled} />}
                  >
                    <NumberInput unit="日" min={2} max={250} step={1} allowEmpty placeholder={String(etfEntryMa)} value={etfEntryMaInput} onChange={setEtfEntryMaInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                  <ParamField label="出场均线（日）" hint={`当前 ${etfExitMa} 日`}>
                    <NumberInput unit="日" min={2} max={250} step={1} allowEmpty placeholder={String(etfExitMa)} value={etfExitMaInput} onChange={setEtfExitMaInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                  <ParamField label="硬止损（%）" hint={`当前 ${number(etfStop * 100, 1)}%`}>
                    <NumberInput unit="%" min={0.1} max={99} step={0.1} allowEmpty placeholder={number(etfStop * 100, 1)} value={etfStopInput} onChange={setEtfStopInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                  <ParamField label="不追高上限（偏离均线 %）" hint={`当前 ${etfDev > 0 ? `${number(etfDev * 100, 1)}%（关闭=0）` : '关闭'}`}>
                    <NumberInput unit="%" min={0} max={50} step={0.5} allowEmpty placeholder={number(etfDev * 100, 1)} value={etfDevInput} onChange={setEtfDevInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                  <ParamField
                    label="清仓后冷却（交易日）"
                    hint={`当前 ${etfCooldown > 0 ? `${etfCooldown} 个交易日（关闭=0）` : '关闭'}；留空沿用当前值；ETF 不占 16 笔加仓序列${etfCoexist ? '，与个股并存、共用现金（建仓额度按可用现金封顶）' : '，与个股互斥：个股建仓后 ETF 自动卖出'}。首版仅支持创业板 ETF（结算规则 100 份/手、T+1、±20%）。`}
                    save={<SaveInline label="保存" ariaLabel="保存 ETF" onClick={() => void saveEtfConfig()} disabled={!etfEnabled} saving={savingEtf} dirty={draftDirty(etfSymbolInput, etfSymbol) || draftDirty(etfPctInput, etfPct * 100) || draftDirty(etfEntryMaInput, etfEntryMa) || draftDirty(etfExitMaInput, etfExitMa) || draftDirty(etfStopInput, etfStop * 100) || draftDirty(etfDevInput, etfDev * 100) || draftDirty(etfCooldownInput, etfCooldown)} />}
                  >
                    <NumberInput unit="日" min={0} max={60} step={1} allowEmpty placeholder={String(etfCooldown)} value={etfCooldownInput} onChange={setEtfCooldownInput} disabled={savingEtf || !etfEnabled} />
                  </ParamField>
                </ParamGrid>
              </fieldset>

              {/* 8b. 补位 ETF（cash_parking）：与回测页同口径（候选/开关语义一致），一次「保存补位」提交全部字段 */}
              <div className="mt-3 border-t pt-3">
                <SwitchRow
                  className="mt-1"
                  label="补位 ETF · 双空仓停车场（cash_parking）"
                  description="个股与 159915 都没持仓、且当日没选出个股时，次一交易日开盘按预算等权买入勾选的 ETF；159915 恢复入场或个股资金不足时整体卖出让位；也按自身硬止损/跌破均线卖出"
                  checked={cpEnabled}
                  onCheckedChange={setCpEnabledDraft}
                  disabled={!etfEnabled || savingCashParking}
                />
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-2">
                  <ParamField
                    label="补位出场均线（日）"
                    hint={cpExitMaOn ? `当前 ${cpExitMaCurrent} 日；补位 ETF 自身收盘跌破该均线即卖出` : '已关闭：不按均线出场，只保留硬止损与让位卖出'}
                    action={<InlineSwitch checked={cpExitMaOn} onCheckedChange={(checked) => setCpExitMaOnDraft(checked)} label="启用" title="补位出场均线：开启（默认）时补位 ETF 自身收盘跌破该均线即卖出；关闭则不按均线出场，只保留独立硬止损与让位卖出" disabled={!etfEnabled || !cpEnabled || savingCashParking} />}
                    fieldsetDisabled={!cpEnabled || !cpExitMaOn}
                  >
                    <NumberInput unit="日" min={2} max={250} step={1} precision={0} allowEmpty placeholder={String(cpExitMaCurrent)} value={cpExitMaInput} onChange={setCpExitMaInput} disabled={savingCashParking} />
                  </ParamField>
                  <ParamField
                    label="补位独立硬止损（%）"
                    hint={cpStopOn ? `当前 ${number(cpStopCurrent * 100, 1)}%；补位 ETF 较其建仓成本回撤达该幅度即卖出；独立于主 ETF 的硬止损` : '已关闭：不按硬止损出场，只保留均线出场与让位卖出'}
                    action={<InlineSwitch checked={cpStopOn} onCheckedChange={(checked) => setCpStopOnDraft(checked)} label="启用" title="补位独立硬止损：开启（默认）时补位 ETF 较其建仓成本回撤达该幅度即卖出；关闭则不按硬止损出场，只保留均线出场与让位卖出" disabled={!etfEnabled || !cpEnabled || savingCashParking} />}
                    fieldsetDisabled={!cpEnabled || !cpStopOn}
                  >
                    <NumberInput unit="%" min={0.1} max={99} step={0.5} allowEmpty placeholder={number(cpStopCurrent * 100, 1)} value={cpStopInput} onChange={setCpStopInput} disabled={savingCashParking} />
                  </ParamField>
                </ParamGrid>
                <div className="mt-2 rounded-lg border bg-background/60 p-2.5">
                  <div className="mb-1.5 text-xs font-medium">勾选补位 ETF（可多选，未持仓者等权分摊预算）</div>
                  <div className="flex flex-wrap gap-2">
                    {DEFENSIVE_ETF_OPTIONS.map((option) => {
                      const checked = cpSymbols.includes(option.value);
                      return (
                        <label key={option.value} className={cn('inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs', checked ? 'border-primary bg-primary/10 text-primary' : 'text-muted-foreground', (!cpEnabled || savingCashParking) && 'cursor-not-allowed opacity-60')}>
                          <input
                            type="checkbox"
                            className="size-3 accent-primary"
                            checked={checked}
                            disabled={!cpEnabled || savingCashParking}
                            onChange={(event) => {
                              const next = event.target.checked
                                ? [...cpSymbols, option.value]
                                : cpSymbols.filter((item) => item !== option.value);
                              setCpSymbolsDraft(next);
                            }}
                          />
                          {option.label}
                        </label>
                      );
                    })}
                    {/* 历史配置/带入模拟盘快照里可能带着已下线的代码（如 512890）：显示出来让用户能取消勾选，
                        否则既看不到也去不掉，模拟盘会静默沿用（与回测页同口径）。 */}
                    {cpSymbols
                      .filter((symbol) => !DEFENSIVE_ETF_OPTIONS.some((option) => option.value === symbol))
                      .map((symbol) => (
                        <label key={symbol} title="该代码已从候选中移除；点击取消勾选" className={cn('inline-flex items-center gap-1.5 rounded-md border border-dashed px-2 py-1 text-xs text-muted-foreground', (!cpEnabled || savingCashParking) && 'cursor-not-allowed opacity-60')}>
                          <input
                            type="checkbox"
                            className="size-3 accent-primary"
                            checked
                            disabled={!cpEnabled || savingCashParking}
                            onChange={() => setCpSymbolsDraft(cpSymbols.filter((item) => item !== symbol))}
                          />
                          {symbol} · 已下线（点击取消）
                        </label>
                      ))}
                  </div>
                  <div className="mt-2">
                    <ParamField
                      label="补位总预算（占可用现金 %）"
                      hint={cpBudgetCurrent > 0 ? `当前 ${number(cpBudgetCurrent * 100, 0)}%；双空仓时，勾选的 ETF 中未持仓者平分这笔预算（1~70%）` : '双空仓时，勾选的 ETF 中未持仓者平分这笔预算（1~70%）；首次开启默认 40%'}
                      fieldsetDisabled={!cpEnabled}
                      save={<SaveInline label="保存补位" ariaLabel="保存补位 ETF" onClick={() => void saveCashParking()} disabled={!etfEnabled} saving={savingCashParking} dirty={cpDirty} />}
                    >
                      <NumberInput unit="%" min={1} max={70} step={5} allowEmpty placeholder={number(cpBudgetCurrent > 0 ? cpBudgetCurrent * 100 : 40, 0)} value={cpBudgetInput} onChange={setCpBudgetInput} disabled={savingCashParking} />
                    </ParamField>
                  </div>
                </div>
              </div>
            </ParamSection>
            </div>

            {/* 9. 闲置资金逆回购：从原「做 T 止盈与截止」面板拆出 */}
            <div className="mb-1.5">
            <ParamSection
              id="repo"
              title={SECTION_META.repo.title}
              icon={<SectionIcon id="repo" />}
              description="空仓 / 未占用现金每日盘后结算，模拟国债逆回购收益（回测与模拟盘同一套算法）；开关与年化区间随「保存逆回购」一起提交。收益每日落库 paper_equity.repo_income，累计值见下方「逆回购收益」（已计入现金/权益）。"
              summary={sectionSummaries.repo}
              action={(
                <span className="inline-flex items-center gap-1.5 text-[11px]">
                  <span>启用</span>
                  <Switch aria-label="启用闲置资金逆回购" checked={repoEnabledDraft ?? repoEnabledCurrent} onCheckedChange={setRepoEnabledDraft} disabled={savingRepo} />
                </span>
              )}
              errorCount={sectionErrorCount('repo')}
              open={sections.isOpen('repo')}
              onOpenChange={(next) => sections.setOpen('repo', next)}
            >
              <ParamGrid cols={PAPER_GRID_COLS}>
                <ParamField label="年化下限（%）" hint="每日收益率在 [下限, 上限] 区间按日期确定性取值" fieldsetDisabled={!(repoEnabledDraft ?? repoEnabledCurrent)}>
                  <NumberInput unit="%" min={0} max={10} step={0.1} allowEmpty placeholder={number(repoMinCurrent * 100, 2)} value={repoMinInput} onChange={setRepoMinInput} disabled={savingRepo} />
                </ParamField>
                <ParamField
                  label="年化上限（%）"
                  hint="上限最多 10%（防误填成 100%）；须 ≥ 下限；留空沿用当前值；逆回购收益每日盘后结算，与回测同一套算法。"
                  fieldsetDisabled={!(repoEnabledDraft ?? repoEnabledCurrent)}
                  save={<SaveInline label="保存" ariaLabel="保存逆回购" onClick={() => void saveRepo()} saving={savingRepo} dirty={draftDirty(repoMinInput, repoMinCurrent * 100) || draftDirty(repoMaxInput, repoMaxCurrent * 100) || repoEnabledDraft !== null} />}
                >
                  <NumberInput unit="%" min={0} max={10} step={0.1} allowEmpty placeholder={number(repoMaxCurrent * 100, 2)} value={repoMaxInput} onChange={setRepoMaxInput} disabled={savingRepo} />
                </ParamField>
              </ParamGrid>
              <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border bg-background/60 px-2.5 py-1.5 text-[11px] text-muted-foreground">
                <span>累计逆回购收益</span>
                <b className={cn('font-mono text-[12px]', (accountMetrics?.repo_income_total ?? 0) > 0 ? 'text-destructive' : 'text-foreground')} title="Σ paper_equity.repo_income（来自 /metrics 的 repo_income_total）">{signedMoney(accountMetrics?.repo_income_total ?? 0)}</b>
                <span>已计入现金/权益（每日盘后计提，旧后端不返回该字段时显示 0）</span>
              </div>
            </ParamSection>
            </div>
              </>
            )}

            {/* 10. 盈利提现 */}
            <div className="mb-1.5 last:mb-0">
            <ParamSection
              id="withdraw"
              title={SECTION_META.withdraw.title}
              icon={<SectionIcon id="withdraw" />}
              description="把已落袋盈利从账户现金中取出（真实资金离场，降低可买资金与权益）；仅按已实现盈亏计算，持仓浮盈不计。两种模式：每月提现（跨月按上一自然月已实现盈亏提取一次）/ 每笔提现（每笔盈利卖出后立即提取）。"
              summary={sectionSummaries.withdraw}
              action={<span className="text-[10px] text-muted-foreground">{wdMode === 'none' ? '提现关闭' : wdMode === 'monthly' ? '每月提现' : '每笔提现'}</span>}
              errorCount={sectionErrorCount('withdraw')}
              open={sections.isOpen('withdraw')}
              onOpenChange={(next) => sections.setOpen('withdraw', next)}
            >
              <ParamGrid cols={PAPER_GRID_COLS}>
                <ParamField label="提现模式" hint="关闭 / 每月提现 / 每笔提现（保存后下一根 K 线起生效）；提现会真实扣减账户现金，累计提现额见下方「累计提现」指标与「提现记录」。">
                  <Segmented value={wdModeInput || wdMode} onChange={setWdModeInput} options={[{ value: 'none', label: '关闭' }, { value: 'monthly', label: '每月提现' }, { value: 'per_trade', label: '每笔提现' }]} />
                </ParamField>
                <ParamField label="提取方式" hint={wdMethod === 'ratio' ? `当前 ${number(wdRatio * 100, 1)}%` : `当前 ${money(wdFixed)}`}>
                  <SelectField value={wdMethodInput || wdMethod} onValueChange={setWdMethodInput} options={[{ value: 'ratio', label: '按盈利比例' }, { value: 'fixed', label: '按固定金额' }]} ariaLabel="提现提取方式" />
                </ParamField>
                {(wdMethodInput || wdMethod) === 'ratio' ? (
                  <ParamField
                    label="提取比例（%）"
                    hint="提取当期已实现盈亏的该比例；留空沿用当前值。"
                    save={withdrawSave}
                  >
                    <NumberInput unit="%" min={0.1} max={100} step={1} allowEmpty placeholder={number(wdRatio * 100, 1)} value={wdRatioInput} onChange={setWdRatioInput} disabled={savingWithdraw} />
                  </ParamField>
                ) : (
                  <ParamField
                    label="固定金额（元）"
                    hint="当期盈利不足该金额时仍提取该金额，仅以现金余额封顶；留空沿用当前值。"
                    save={withdrawSave}
                  >
                    <NumberInput unit="CNY" min={0} step={1000} precision={2} allowEmpty placeholder={money(wdFixed)} value={wdFixedInput} onChange={setWdFixedInput} disabled={savingWithdraw} />
                  </ParamField>
                )}
                {wdModeInput === 'monthly' || wdMode === 'monthly' ? (
                  <ParamField
                    label="当月不盈利则不提取"
                    hint={wdSkipNoProfit ? '无盈利月份跳过' : '无盈利月份仍按固定金额提取'}
                    action={<InlineSwitch checked={wdSkipNoProfit} onCheckedChange={(checked) => void toggleWithdrawSkip(checked)} label={wdSkipNoProfit ? '开启' : '关闭'} title="当月不盈利则不提取：开启时已实现盈亏 <= 0 的月份不触发提现；关闭则无盈利月份仍按固定金额提取（仅以现金余额封顶）" disabled={savingWithdraw} />}
                  >
                    <div className="h-8" aria-hidden="true" />
                  </ParamField>
                ) : null}
              </ParamGrid>
            </ParamSection>
            </div>

            {/* 11. 交易摩擦与撮合：原「交易费用配置」面板 + 从做 T 面板拆出的滑点模型/冲击系数 */}
            <div className="mb-1.5 last:mb-0">
            <ParamSection
              id="friction"
              title={SECTION_META.friction.title}
              icon={<SectionIcon id="friction" />}
              description="当前模拟账户自己的费率（与回测/选股那边的全局费率分开）：按万分之自定义五项费率与最低佣金，仅对此后的成交生效；另含滑点模型与冲击系数。"
              summary={sectionSummaries.friction}
              errorCount={sectionErrorCount('friction')}
              open={sections.isOpen('friction')}
              onOpenChange={(next) => sections.setOpen('friction', next)}
            >
              <FeeConfigPanel scope="account" value={fees} onChange={setFees} accountId={account?.id} onAccountUpdated={(state) => { setAccount(state); toast.success('当前账户的费用配置已更新。'); }} bare />
              {/* 滑点模型 / 冲击系数旧属做 T 面板：随 auto_strategy 同一门控（费用字段始终渲染）。 */}
              {account.auto_strategy && (
                <ParamGrid cols={PAPER_GRID_COLS} className="mt-1.5">
                  {/* 滑点模型：fixed=固定 bps（旧行为）/ impact=平方根冲击成本（随成交量变化） */}
                  <ParamField
                    label="滑点模型"
                    hint="fixed=固定 slippage（bps，旧行为）；impact=冲击成本模型，滑点随成交量变化（大单更贵）"
                    save={slipImpact ? undefined : slipSave}
                  >
                    <SelectField value={slipModelInput || slipModelCurrent} onValueChange={setSlipModelInput} disabled={savingSlip} options={[
                      { value: 'fixed', label: '固定 slippage（bps）' },
                      { value: 'impact', label: '冲击成本模型（随量变化）' },
                    ]} ariaLabel="滑点模型" />
                  </ParamField>
                  {slipImpact && (
                    <ParamField label="冲击系数" hint="rate = 系数 × √(本笔量/当日成交量)；默认 1.0 时满额单≈√(参与度)" save={slipSave}>
                      <NumberInput unit="k" min={0} step={0.001} allowEmpty placeholder={number(impactKCurrent, 3)} value={impactKInput} onChange={setImpactKInput} disabled={savingSlip} />
                    </ParamField>
                  )}
                </ParamGrid>
              )}
            </ParamSection>
            </div>
          </div>

          <Panel
            className="mb-3"
            title="飞书通知"
            description="模拟盘每笔买入/卖出成交各推一条卡片到飞书群（自定义机器人）；通知失败只打日志，不影响撮合。配置全局生效，不挂在单个账户上。"
            action={feishu ? (
              <div className="flex items-center gap-2">
                <Badge tone={feishu.enabled ? 'green' : 'neutral'}>{feishu.enabled ? '已启用' : '未启用'}</Badge>
                <span className="text-[10px] text-muted-foreground">{feishu.source === 'env' ? '地址来自环境变量' : feishu.configured ? '地址已配置' : '尚未配置地址'}</span>
                <Switch checked={feishu.enabled} onCheckedChange={(checked) => void toggleFeishuEnabled(checked)} disabled={savingFeishu} />
              </div>
            ) : <span className="text-[10px] text-muted-foreground">正在读取飞书配置</span>}
          >
            <div className="mb-2 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">当前生效地址（脱敏）</span><strong className="block truncate font-mono text-[12px]" title={feishu?.webhook_url || undefined}>{feishu?.webhook_url || '未配置'}</strong><small className="block text-[10px] text-muted-foreground">只读展示，后端一律脱敏返回</small></div>
              <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">地址来源</span><strong className="block text-[13px]">{feishuSourceText}</strong><small className="block text-[10px] text-muted-foreground">页面保存的地址优先于环境变量</small></div>
              <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">签名校验</span><strong className={cn('block text-[13px]', feishu?.signed && 'text-success')}>{feishu?.signed ? `已启用（${feishu.sign_secret}）` : '未启用'}</strong><small className="block text-[10px] text-muted-foreground">{feishu?.sign_note}</small></div>
              <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">最近保存</span><strong className="block font-mono text-[13px]">{feishu?.updated_at ? dateTime(feishu.updated_at) : '—'}</strong><small className="block text-[10px] text-muted-foreground">{feishu?.note}</small></div>
            </div>
            {feishuTestResult && (
              <div className={cn('mb-2 flex items-start gap-1.5 rounded-lg border px-2.5 py-2 text-[11px]', feishuTestResult.ok ? 'border-success/25 bg-success/5 text-success' : 'border-destructive/25 bg-destructive/5 text-destructive')}>
                {feishuTestResult.ok ? <ShieldCheck className="mt-0.5 size-3.5 shrink-0" /> : <XCircle className="mt-0.5 size-3.5 shrink-0" />}
                <span>{feishuTestText}</span>
              </div>
            )}
            <FormGrid>
              <Field label="飞书 Webhook 地址" hint={feishu?.webhook_url ? `当前 ${feishu.webhook_url}` : '尚未配置'} wide>
                <Input value={feishuUrlInput} onChange={(event) => setFeishuUrlInput(event.target.value)} placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/xxxx" disabled={savingFeishu} />
              </Field>
              <Field label="签名密钥" hint="机器人开启「签名校验」时必填，留空 = 未开启">
                <Input value={feishuSecretInput} onChange={(event) => setFeishuSecretInput(event.target.value)} placeholder="开启签名校验时粘贴密钥" disabled={savingFeishu} />
              </Field>
            </FormGrid>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <SaveInline onClick={() => void submitFeishuConfig()} disabled={savingFeishu} saving={savingFeishu} dirty={feishuUrlInput.trim() !== '' || feishuSecretInput.trim() !== ''} label="保存" />
              <Button size="sm" className="h-8" variant="outline" onClick={() => void sendFeishuTestMessage()} disabled={testingFeishu}>{testingFeishu ? <Loader2 className="animate-spin" /> : <Send />}{testingFeishu ? '正在发送' : '发送测试消息'}</Button>
              <p className="text-[10px] leading-4 text-muted-foreground">留空表示沿用当前值；签名密钥填空串表示清空。「发送测试消息」无视开关，直接发一条卡片验证连通性与签名。</p>
            </div>
          </Panel>

          <Panel className="mb-3" title="池内轮动 · 每次清仓后重新选股" description="清仓后自动重新运行五层选股；L0 大盘门关闭则空仓等待，不降格选票" action={<div className="flex items-center gap-2">{screenRealtime && <Badge tone="green">实时</Badge>}<span className="text-[10px] text-muted-foreground">{rotation?.enabled ? '清仓后重新选股' : '开启后按新语义轮动'}</span><Switch checked={Boolean(rotation?.enabled)} onCheckedChange={() => void toggleRotation()} disabled={togglingRotation} /></div>}>
            {/* 实时重筛口径（StrategyConfig 字段）：模拟盘没有「选股漏斗」分组，统一挂在轮动卡片上，改动立即生效（下一根 K 线起）。 */}
            <ParamGrid cols={PAPER_GRID_COLS} className="mb-3">
              <ParamField
                label="实时重筛"
                hint="清仓后重筛时叠加实时快照（默认开启）；关闭 = 回退纯日线口径"
                action={<InlineSwitch checked={realtimeRescreen} onCheckedChange={(checked) => void saveRescreen({ realtime_rescreen: checked }, checked ? '实时重筛已开启：清仓后按实时快照重新选股并重判 L1。' : '实时重筛已关闭：重筛回到纯日线口径。')} label="实时" title="实时重筛：清仓后重新选股时叠加实时快照并重判 L1（默认开）；关闭 = 回退纯日线口径" disabled={savingRescreen} />}
              >
                <span className="block text-[12px] leading-8 text-muted-foreground">{realtimeRescreen ? '叠加实时快照' : '纯日线口径'}</span>
              </ParamField>
              <ParamField
                label="止损当日不重入"
                hint="同一标的当日止损/时间止损平仓后，不在同一交易日重选回来（次一交易日允许）"
                action={<InlineSwitch checked={blockStopReentry} onCheckedChange={(checked) => void saveRescreen({ block_same_day_stop_reentry: checked }, checked ? '止损当日不重入已开启。' : '止损当日不重入已关闭：止损当日允许重选回同一标的。')} label="拦截" title="止损当日不重入（默认开）：同一标的当日止损/时间止损平仓后，不在同一交易日重选回来；次一交易日允许重入" disabled={savingRescreen} />}
              >
                <span className="block text-[12px] leading-8 text-muted-foreground">{blockStopReentry ? '当日拦截重入' : '允许当日重入'}</span>
              </ParamField>
              <ParamField
                label="盘中 L3 成交额口径"
                hint="avg_only=只判 20 日均额；prorate_after_tail=14:30 后折算当日额（默认）"
              >
                <SelectField
                  value={l3IntradayMode}
                  onValueChange={(value) => void saveRescreen({ l3_intraday_mode: value as StrategyConfig['l3_intraday_mode'] }, '盘中 L3 成交额口径已更新。')}
                  options={[
                    { value: 'prorate_after_tail', label: '14:30 后折算当日额（默认）' },
                    { value: 'avg_only', label: '仅判 20 日均额' },
                  ]}
                  ariaLabel="盘中 L3 成交额口径"
                  disabled={savingRescreen}
                />
              </ParamField>
            </ParamGrid>
            {togglingRotation ? <Loading label="正在同步轮动状态" /> : !rotation || rotationCandidates.length === 0 ? (
              <EmptyState compact icon={<Repeat2 className="size-6" />} title="尚未开启轮动" description="在选股页对第一名点「带入模拟盘（开启轮动：每次清仓后重新选股）」，账户会在每次清仓后重新筛选并取当时第一名；已有账户可在此开启或关闭轮动。" />
            ) : (
              <>
                <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                  <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">当前标的</span><strong className="block font-mono text-[13px]">{rotation.current_symbol ? displaySymbol(rotation.current_symbol) : '空仓'}</strong><small className="block text-[10px] text-muted-foreground">{rotation.current_symbol || '等待清仓后重新选股'}</small></div>
                  <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">状态</span><strong className={cn('block text-[13px]', rotation.waiting && 'text-success')}>{rotation.waiting ? '空仓等待' : '正常推进'}</strong></div>
                  <div className="rounded-lg border bg-card px-3 py-2"><span className="flex items-center gap-1.5 text-[10px] text-muted-foreground">最近重筛{screenRealtime && <Badge tone="green">实时</Badge>}</span><strong className="block text-[13px]">{lastAttempt ? shortDate(lastAttempt) : '—'}</strong><small className="block text-[10px] text-muted-foreground">{lastScreen?.as_of ? `as_of ${shortDate(lastScreen.as_of)}` : '尚未触发过'}{screenSnapshot ? ` · 快照 ${screenSnapshot}` : ''}</small></div>
                  <div className="rounded-lg border bg-card px-3 py-2"><span className="block text-[10px] text-muted-foreground">L0 大盘门</span>{lastScreen?.gate_open === undefined ? <strong className="block text-[13px]">—</strong> : <Badge tone={lastScreen.gate_open ? 'green' : 'amber'}>{lastScreen.gate_open ? '开门' : '关门'}</Badge>}</div>
                </div>
                {screenBasisNote && <div className="mt-2 flex items-start gap-1.5 rounded-lg border bg-muted/40 px-2.5 py-2 text-[11px] text-muted-foreground"><Radio className="mt-0.5 size-3.5 shrink-0" /><span>{screenBasisNote}</span></div>}
                {rotation.note && <div className={cn('mt-2 flex items-start gap-1.5 rounded-lg border px-2.5 py-2 text-[11px]', rotation.waiting ? 'border-warning/25 bg-warning/5 text-warning' : 'bg-muted/40 text-muted-foreground')}><Repeat2 className="mt-0.5 size-3.5 shrink-0" /><span>{rotation.note}{rotation.waiting ? ' · 次日会自动重试' : ''}</span></div>}
                <div className="mt-3 rounded-lg border bg-muted/20 p-2.5">
                  <div className="mb-2 flex items-center justify-between gap-2"><strong className="text-[12px]">最近一次选股结果</strong><span className="font-mono text-[10px] text-muted-foreground">{lastRunId ? `run ${lastRunId}` : '暂无运行'}{typeof lastScreen?.eligible_count === 'number' ? ` · 符合条件 ${integer(lastScreen.eligible_count)} 只` : ''}</span></div>
                  <ol className="grid gap-1.5 md:grid-cols-2">
                    {(showAllPool ? rotationCandidates : rotationCandidates.slice(0, POOL_PREVIEW_LIMIT)).map((item, index) => {
                      const isFirst = index === 0 || item.symbol === lastScreenFirst?.code;
                      return (
                        <li key={item.symbol} className={cn('flex items-center gap-2 rounded-md border bg-card px-2.5 py-1.5', isFirst && 'border-primary/30 bg-accent/40')}>
                          <span className="font-mono text-[10px] text-muted-foreground">{String(index + 1).padStart(2, '0')}</span>
                          <div className="min-w-0 flex-1"><strong className="block font-mono text-[12px]">{displaySymbol(item.symbol)} <small className="font-sans font-normal text-muted-foreground">{item.name || item.symbol}</small></strong><span className="block text-[10px] text-muted-foreground">{item.board || '—'}{item.chg20d !== undefined && item.chg20d !== null ? ` · Chg20D ${signedPercent(item.chg20d)}` : ''}</span></div>
                          {isFirst ? <Badge tone="indigo">第 1 名</Badge> : <Badge>候选</Badge>}
                        </li>
                      );
                    })}
                  </ol>
                  {rotationCandidates.length > POOL_PREVIEW_LIMIT && <div className="mt-2 flex items-center justify-between text-[10px] text-muted-foreground"><span>共 {integer(rotationCandidates.length)} 只候选，默认仅展示前 {POOL_PREVIEW_LIMIT} 只</span><button className="text-primary hover:underline" onClick={() => setShowAllPool(!showAllPool)}>{showAllPool ? '收起列表' : `展开全部 ${integer(rotationCandidates.length)} 只`}</button></div>}
                  {lastScreen?.warnings && lastScreen.warnings.length > 0 && <div className="mt-2 flex items-start gap-1.5 rounded-md border border-warning/20 bg-warning/5 px-2 py-1 text-[10px] text-warning"><AlertTriangle className="mt-0.5 size-3 shrink-0" /><span>{lastScreen.warnings[0]}{lastScreen.warnings.length > 1 ? ` 等 ${lastScreen.warnings.length} 条警告` : ''}</span></div>}
                </div>
              </>
            )}
          </Panel>

          <div className="mb-2.5 grid gap-2.5 xl:grid-cols-[minmax(0,1fr)_minmax(0,0.9fr)]">
            <Panel title="腾讯实时行情" description={currentDataset ? `${currentDataset.name} · ${currentDataset.timeframe}` : '直接读取腾讯快照，无需绑定缓存数据集'} action={<Badge tone="indigo">5 MIN</Badge>}>
              <div className="grid gap-1.5">
                {quoteRows.length === 0 ? <EmptyState compact icon={<Activity className="size-6" />} title="等待实时快照" description="输入标的并拉取腾讯行情后，本地账户会显示最新价；不会用前端行情替代后端状态。" /> : quoteRows.map((quote) => {
                  const heldQty = heldQtyBySymbol.get(quote.symbol) ?? 0;
                  return (
                    <div className="flex items-center justify-between gap-3 rounded-lg border bg-card px-3 py-2" key={quote.symbol}>
                      <div><strong className="block font-mono text-[12px]" title={quote.symbol}>{displaySymbol(quote.symbol)}</strong><span className="block text-[10px] text-muted-foreground">{heldQty > 0 ? `持仓 ${integer(heldQty)}` : '最新行情'}</span></div>
                      <div className="text-right"><strong className="block font-mono text-[13px]">{money(quote.last_price)}</strong><span className="block text-[10px] text-muted-foreground">后端最新价</span></div>
                    </div>
                  );
                })}
              </div>
              <div className="mt-2.5 grid gap-2.5">
                <div className="rounded-lg border bg-muted/25 p-2.5">
                  <div className="flex items-center justify-between gap-2"><strong className="inline-flex items-center gap-1 text-[12px]"><Radio className="size-3.5" />实时快照</strong><small className="text-[10px] text-muted-foreground">腾讯 · 5 分钟</small></div>
                  <div className="mt-2 flex items-center gap-2">
                    <Button variant="outline" size="sm" disabled={liveLoading || liveCode.length !== 6} onClick={() => void liveTick()}>{liveLoading ? <Loader2 className="animate-spin" /> : <Radio />}拉取实时快照</Button>
                    <Badge tone={autoSyncPaused ? 'neutral' : scheduler?.running ? 'green' : 'neutral'} title={autoSyncPaused ? '后端自动同步已暂停' : scheduler?.running ? '后端自动同步运行中' : '后端自动同步'}>后端自动</Badge>
                  </div>
                  <div className="mt-1.5 flex items-start gap-1.5 text-[10px] leading-4 text-muted-foreground"><Timer className="mt-0.5 size-3 shrink-0" /><span>{scheduler && !scheduler.enabled ? '后端定时器未启用，需手动拉取快照' : autoSyncPaused ? `${tradingSession && !tradingSession.is_trading_day ? '今日休市' : '已收盘'}，自动同步已暂停${lastSync ? `（最后同步 ${lastSync}）` : ''}${tradingSession?.next_trading_day ? `，${tradingSession.next_trading_day} 09:25 恢复` : '，下一交易日 09:25 恢复'}` : `成交由后端定时器每 5 分钟推进${lastSync ? `（最近 ${lastSync}）` : ''}，页面每 15 秒自动同步`}</span></div>
                </div>
                <div className="rounded-lg border bg-muted/25 p-2.5">
                  <div className="flex items-center justify-between gap-2"><strong className="inline-flex items-center gap-1 text-[12px]"><StepForward className="size-3.5" />缓存回放</strong><small className="text-[10px] text-muted-foreground">批量验证撮合与订单生命周期</small></div>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    <Button variant="outline" size="sm" disabled={advancing || playing || !account.dataset_id} onClick={() => void advance(1)}><StepForward />推送 1 根</Button>
                    <Button variant="outline" size="sm" disabled={advancing || playing || !account.dataset_id} onClick={() => void advance(10)}><FastForward />推送 10 根</Button>
                    <Button variant={playing ? 'destructive' : 'outline'} size="sm" disabled={!account.dataset_id} onClick={() => setPlaying(!playing)}>{playing ? <Pause /> : <Play />}{playing ? '暂停回放' : '加速回放'}</Button>
                  </div>
                  <div className="mt-1.5 flex items-center gap-1.5 text-[10px] text-muted-foreground"><span className={cn('size-1.5 rounded-full', playing ? 'animate-pulse bg-primary' : 'bg-muted-foreground/50')} />{playing ? '回放模式：每 1.4 秒推进 1 根缓存 5 分钟K线' : advancing ? '正在推送行情并同步账户' : '回放已暂停 · 行情由后端逐根推进'}</div>
                </div>
              </div>
            </Panel>

            <Panel title="委托下单" description="订单将提交至本地仿真撮合引擎" action={<span className="font-mono text-[9px] tracking-wider text-muted-foreground">ORDER TICKET</span>}>
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-[11px] text-muted-foreground"><span>仓位用途</span><Segmented value={purpose} onChange={(value) => setPurpose(value as OrderPurpose)} options={[{ value: 'PERMANENT', label: '永久仓' }, { value: 'T', label: '做T仓' }]} /></div>
                <div className="flex gap-1.5">
                  <button type="button" className={cn('flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px]', side === 'buy' ? 'border-destructive/30 bg-destructive/10 text-destructive' : 'bg-card text-muted-foreground')} onClick={() => setSide('buy')}><ArrowDownLeft className="size-3.5" />买入</button>
                  <button type="button" className={cn('flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px]', side === 'sell' ? 'border-success/30 bg-success/10 text-success' : 'bg-card text-muted-foreground')} onClick={() => setSide('sell')}><ArrowUpRight className="size-3.5" />卖出</button>
                </div>
              </div>
              <p className="mb-2 text-[10px] text-muted-foreground">{purpose === 'PERMANENT' ? '买入成交推进 16 笔序列；卖出为永久仓减仓。' : '不占 16 笔序列，次日可卖，盈亏单独统计。'}</p>
              <div className="mb-2 flex items-center gap-2 text-[11px]"><span className="text-muted-foreground">委托方式</span><Segmented value={orderType} onChange={(value) => { setOrderType(value as OrderType); resetTier(); }} options={[{ value: 'market', label: '市价' }, { value: 'limit', label: '限价' }]} /></div>
              <FormGrid>
                <Field label="标的代码" hint="6 位代码"><Input value={symbol} onChange={(event) => applySymbol(cleanSymbolInput(event.target.value))} placeholder="例如 688200" inputMode="numeric" maxLength={6} /></Field>
                <Field label="委托数量" hint={tradingRules ? `最小 ${integer(tradingRules.rules.min_qty)} 股` : '校验中…'}><NumberInput unit="股" min={1} step={tradingRules?.rules.step || 100} value={quantity} onChange={(value) => { setQuantity(Number(value)); resetTier(); }} /></Field>
                {orderType === 'limit' && <Field label="委托价格"><NumberInput unit="元" min={0.01} step={0.01} allowEmpty value={limitPrice} onChange={(value) => { setLimitPrice(value); resetTier(); }} placeholder="0.00" /></Field>}
              </FormGrid>
              <div className="mt-2 grid grid-cols-4 gap-1.5">
                {AMOUNT_TIERS.map((amount) => (
                  <Button key={amount} type="button" variant="outline" size="sm" className={cn('font-mono', tierAmount === amount && 'border-primary/40 bg-accent text-accent-foreground')} disabled={tierPicking !== null} title="按参考价与板块规则换算股数" onClick={() => void applyAmountTier(amount)}>
                    {tierPicking === amount ? <Loader2 className="animate-spin" /> : `${amount / 10_000}万`}
                  </Button>
                ))}
              </div>
              {tierNote && <div className={cn('mt-1.5 rounded-md px-2 py-1 text-[10px]', tierError ? 'bg-destructive/5 text-destructive' : 'bg-muted/50 text-muted-foreground')}>{tierNote}</div>}
              {qtyError && <div className="mt-1.5 flex items-start gap-1.5 rounded-md border border-warning/25 bg-warning/5 px-2 py-1 text-[10px] text-warning"><AlertTriangle className="mt-0.5 size-3 shrink-0" /><span>{qtyError}</span></div>}
              <div className="mt-2 flex items-center justify-between gap-2 text-[10px] text-muted-foreground"><span>可用资金 <b className="font-mono text-foreground">{money(account.available_cash)}</b></span>{orderType === 'limit' && limitPrice && <span>委托金额约 <b className="font-mono text-foreground">{money(Number(limitPrice) * quantity)}</b></span>}</div>
              <Button className={cn('mt-2 w-full', side === 'buy' ? 'bg-destructive text-white hover:bg-destructive/90' : 'bg-success text-white hover:bg-success/90')} disabled={submitting || Boolean(qtyError)} onClick={() => void placeOrder()}>{submitting ? <Loader2 className="animate-spin" /> : <Send />}{submitting ? '正在提交委托' : `提交${sideLabel(side)}委托`}</Button>
              <p className="mt-1.5 text-center text-[9px] text-muted-foreground">虚拟委托，不会发送至任何真实交易市场。</p>
            </Panel>
          </div>

          <Panel className="mb-3" title="持仓与双账本" description="永久仓和 T 仓分账记录，可卖数量遵循 T+1 约束；平均成本已含买入手续费；ETF 列为 beta 腿独立账本" action={<span className="text-[10px] text-muted-foreground" title="佣金 + 印花税 + 经手费 + 证管费 + 过户费；滑点体现在成交价，不计入费用">累计费用 <b className="font-mono text-foreground">{money(account.total_fees)}</b>（五项合计）</span>} flush>
            <Table>
              <TableHeader><TableRow><TableHead>标的</TableHead><TableHead className="text-right">最新价</TableHead><TableHead className="text-right">总持仓</TableHead><TableHead className="text-right">可卖数量</TableHead><TableHead className="text-right">永久仓</TableHead><TableHead className="text-right">永久仓成本</TableHead><TableHead className="text-right" title="ETF beta 腿持仓份数（与个股永久仓/T 仓互不影响）">ETF 持仓</TableHead><TableHead className="text-right" title="ETF beta 腿成本（含买入费用）">ETF 成本</TableHead><TableHead className="text-right" title="平均成本 = 总成本 / 总持仓，已包含买入手续费">平均成本（含费）</TableHead><TableHead className="text-right" title="当前持仓成本中仍包含的买入手续费；卖出费用计入已实现盈亏">买入费用</TableHead><TableHead className="text-right">T 仓在途</TableHead><TableHead className="text-right" title="逆T缺口腿股数（高抛后待回补的缺口，与永久仓/T 仓独立）">逆T缺口</TableHead><TableHead className="text-right">持仓市值</TableHead><TableHead className="text-right">浮动盈亏</TableHead></TableRow></TableHeader>
              <TableBody>
                {holdingPositions.length === 0 ? <TableEmpty colSpan={14} message="暂无持仓，提交买入委托并推送行情后查看" /> : holdingPositions.map((position) => {
                  const floatPnl = position.float_pnl;
                  return <TableRow key={position.symbol}><TableCell><strong className="font-mono text-[12px]" title={position.symbol}>{displaySymbol(position.symbol)}</strong></TableCell><TableCell className="text-right font-mono text-[12px]">{money(position.last_price)}</TableCell><TableCell className="text-right font-mono text-[12px]"><strong>{integer(position.total_qty)}</strong></TableCell><TableCell className="text-right font-mono text-[12px]">{integer(position.sellable_qty)}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(position.permanent_qty)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(position.permanent_cost)}</TableCell><TableCell className="text-right font-mono text-[12px]">{(position.beta_qty ?? 0) > 0 ? <Badge tone="indigo">{integer(position.beta_qty)}</Badge> : '0'}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(position.beta_cost ?? 0)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(position.average_cost)}</TableCell><TableCell className="text-right font-mono text-[12px]" title="已包含在平均成本内">{money(position.buy_fee ?? 0)}</TableCell><TableCell className="text-right font-mono text-[12px]">{position.t_active_qty > 0 ? <Badge tone="indigo">{integer(position.t_active_qty)}</Badge> : '0'}</TableCell><TableCell className="text-right font-mono text-[12px]">{(position.reverse_t_qty ?? 0) > 0 ? <Badge tone="amber">{integer(position.reverse_t_qty)}</Badge> : '0'}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(position.market_value)}</TableCell><TableCell className={cn('text-right font-mono text-[12px]', floatPnl >= 0 ? 'text-destructive' : 'text-success')}>{signedMoney(floatPnl)}</TableCell></TableRow>;
                })}
              </TableBody>
            </Table>
          </Panel>

          <Panel
            className="mb-3"
            flush
            title="轮次明细"
            description="按净个股持仓（永久仓 + T，不含 ETF）0→正→0 读时重建，T / ETF 成交不切轮次；pnl = 区间权益差，三腿口径与回测一致。无逐日净值快照时净盈亏显示「—」。"
            action={<span className="text-[10px] text-muted-foreground">{roundsData ? `共 ${integer(roundsData.total)} 轮` : '—'}</span>}
          >
            {strategyMetrics && (
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b bg-muted/20 px-4 py-2 text-[10px] text-muted-foreground">
                <span>轮次 <b className="font-mono text-foreground">{integer(strategyMetrics.total_rounds)}</b>（已结束 {integer(strategyMetrics.closed_rounds)}）</span>
                <span>胜率 <b className="font-mono text-foreground">{number(strategyMetrics.win_rate * 100, 1)}%</b></span>
                <span>盈亏比 <b className="font-mono text-foreground">{strategyMetrics.profit_factor != null ? number(strategyMetrics.profit_factor, 2) : '—'}</b></span>
                <span>平均单轮 <b className={cn('font-mono', strategyMetrics.avg_round_return == null ? 'text-foreground' : strategyMetrics.avg_round_return >= 0 ? 'text-destructive' : 'text-success')}>{strategyMetrics.avg_round_return != null ? signedPercent(strategyMetrics.avg_round_return) : '—'}</b></span>
                <span>平均持有 <b className="font-mono text-foreground">{strategyMetrics.avg_holding_days != null ? `${number(strategyMetrics.avg_holding_days, 1)} 日` : '—'}</b></span>
                <span>做 T 净贡献 <b className="font-mono text-foreground">{signedMoney(strategyMetrics.t_net_profit)}</b></span>
                {/* 逆T净贡献：仅当已有逆T数据时展示，避免旧后端/未开逆T显示 0 干扰 */}
                {((strategyMetrics.reverse_t_trade_count ?? 0) > 0 || (strategyMetrics.reverse_t_net_profit ?? 0) !== 0) && <span>逆 T 净贡献 <b className="font-mono text-foreground">{signedMoney(strategyMetrics.reverse_t_net_profit)}</b></span>}
                <span>平均建仓 <b className="font-mono text-foreground">{strategyMetrics.installment_avg != null ? `${number(strategyMetrics.installment_avg, 1)} 笔` : '—'}</b></span>
                {/* 退出原因：新后端带逐原因盈亏分解 → 按模板归并的族 chip（盈红/亏绿 + 净额）；
                    旧后端只有纯计数 → 回退原 reason×count 文本。 */}
                {strategyMetrics.close_reason_detail && Object.keys(strategyMetrics.close_reason_detail).length > 0 ? (
                  <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
                    <span>退出原因</span>
                    {groupExitReasonDetail(strategyMetrics.close_reason_detail).map((family) => (
                      <span key={family.key} className="whitespace-nowrap">
                        {family.label} <b className="font-mono text-foreground">{integer(family.detail.total)}</b>
                        <span className="font-mono">（盈<b className={cn('font-mono', 'text-destructive')}>{integer(family.detail.wins)}</b>/亏<b className={cn('font-mono', 'text-success')}>{integer(family.detail.losses)}</b>
                          {' '}· <b className={cn('font-mono', pnlToneClass(family.detail.net_pnl))}>{signedMoney(family.detail.net_pnl)}</b>）</span>
                      </span>
                    ))}
                  </span>
                ) : (
                  <span>退出原因 <b className="font-mono text-foreground">{Object.entries(strategyMetrics.close_reason_distribution).map(([reason, count]) => `${reason}×${count}`).join(' / ') || '—'}</b></span>
                )}
              </div>
            )}
            <Table>
              <TableHeader><TableRow>
                <TableHead className="w-8" />
                <TableHead>轮次</TableHead>
                <TableHead>标的</TableHead>
                <TableHead>持仓区间</TableHead>
                <TableHead className="text-right">持有交易日</TableHead>
                <TableHead className="text-right">本轮收益率</TableHead>
                <TableHead className="text-right">净盈亏</TableHead>
                <TableHead className="text-right" title="个股腿真实盈亏 = pnl + 轮内提现 − ETF 腿">个股腿</TableHead>
                <TableHead className="text-right" title="轮内 ETF beta 腿盈亏（含未实现）">ETF 腿</TableHead>
                <TableHead className="text-right" title="轮次区间 (start_date, end_date] 内的提现合计">轮内提现</TableHead>
                <TableHead>退出原因</TableHead>
              </TableRow></TableHeader>
              <TableBody>
                {!roundsData || roundsData.items.length === 0 ? (
                  <TableEmpty colSpan={11} message={roundsLoading ? '正在读取轮次明细' : '暂无轮次：自动策略建仓后按轮次聚合'} />
                ) : roundsData.items.map((round) => {
                  const expanded = expandedRound === round.id;
                  return (
                    <Fragment key={round.id}>
                      <TableRow className={cn(round.status !== 'CLOSED' && 'bg-accent/20')}>
                        <TableCell className="w-8 pr-0">
                          <Button variant="ghost" size="sm" type="button" className="h-6 w-6 p-0" onClick={() => setExpandedRound(expanded ? null : round.id)} aria-label={expanded ? '收起轮次详情' : '展开轮次详情'}>
                            {expanded ? <ChevronDown /> : <ChevronRight />}
                          </Button>
                        </TableCell>
                        <TableCell className="whitespace-nowrap">
                          <strong className="font-mono text-[11px]">{round.id}</strong>
                          <Badge tone={round.status === 'CLOSED' ? 'neutral' : 'indigo'}>{round.status === 'CLOSED' ? '已结束' : '持仓中'}</Badge>
                        </TableCell>
                        <TableCell>
                          <strong className="block font-mono text-[12px]" title={round.symbol}>{displaySymbol(round.symbol)}</strong>
                          {round.name && <small className="block text-[10px] text-muted-foreground">{round.name}</small>}
                        </TableCell>
                        <TableCell className="whitespace-nowrap font-mono text-[11px]">
                          {shortDate(round.start_date)} → {round.exit_date ? shortDate(round.exit_date) : '持仓中'}
                        </TableCell>
                        <TableCell className="text-right font-mono text-[12px]">{round.holding_days != null ? `${integer(round.holding_days)} 日` : '—'}</TableCell>
                        <TableCell className="text-right font-mono text-[12px]">
                          <span className={cn(round.round_return == null ? '' : round.round_return >= 0 ? 'text-destructive' : 'text-success')}>{round.round_return != null ? signedPercent(round.round_return) : '—'}</span>
                        </TableCell>
                        <TableCell className="text-right font-mono text-[12px]">
                          <span className={cn(round.pnl == null ? 'text-muted-foreground' : round.pnl >= 0 ? 'text-destructive' : 'text-success')} title={round.approx ? '净值序列未完整覆盖本轮，pnl 为近似值' : undefined}>
                            {round.pnl != null ? `${round.approx ? '≈' : ''}${signedMoney(round.pnl)}` : '—'}
                          </span>
                        </TableCell>
                        <TableCell className="text-right font-mono text-[12px]">{round.stock_pnl != null ? signedMoney(round.stock_pnl) : '—'}</TableCell>
                        <TableCell className="text-right font-mono text-[12px]">{round.beta_pnl != null ? signedMoney(round.beta_pnl) : '—'}</TableCell>
                        <TableCell className="text-right font-mono text-[12px]">{round.withdraw_in_round > 0 ? money(round.withdraw_in_round) : '—'}</TableCell>
                        <TableCell className="max-w-[180px] whitespace-normal text-[11px]" title={round.close_reason || undefined}>
                          {round.close_reason_label ?? (round.status === 'CLOSED' ? '—' : '持仓中')}
                        </TableCell>
                      </TableRow>
                      {expanded && (
                        <TableRow className="bg-muted/20">
                          <TableCell />
                          <TableCell colSpan={10}>
                            <div className="grid gap-2 py-1 lg:grid-cols-2">
                              <div className="flex flex-wrap gap-x-4 gap-y-1 text-[10px] text-muted-foreground">
                                <span>峰值投入 <b className="font-mono text-foreground">{money(round.max_invested)}</b></span>
                                <span>建仓 <b className="font-mono text-foreground">{integer(round.installment_count)} 笔</b></span>
                                <span>做 T 净贡献 <b className="font-mono text-foreground">{signedMoney(round.t_net_profit)}</b></span>
                                {round.pnl == null && <span className="text-warning">无逐日净值快照，净盈亏与三腿未计算</span>}
                              </div>
                              {round.close_diagnostic && (round.close_diagnostic.signal_price != null || round.close_diagnostic.fill_price != null) && (
                                <div className="rounded-md border bg-card px-2.5 py-2 text-[10px]">
                                  <small className="block text-muted-foreground">止盈执行诊断（信号 → 成交）</small>
                                  <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
                                    {round.close_signal_trigger_label != null && <span><span className="text-muted-foreground">触发 </span><b className="font-mono text-foreground">{round.close_signal_trigger_label}</b></span>}
                                    {round.close_signal_price != null && <span><span className="text-muted-foreground">信号价 </span><b className="font-mono text-foreground">{money(round.close_signal_price)}</b>{round.close_signal_return != null && <b className="ml-1 font-mono text-foreground">{signedPercent(round.close_signal_return)}</b>}</span>}
                                    {round.close_signal_time && <span><span className="text-muted-foreground">信号时间 </span><b className="font-mono text-foreground">{shortDate(round.close_signal_time)}</b></span>}
                                    {round.close_fill_price != null && <span><span className="text-muted-foreground">成交价 </span><b className="font-mono text-foreground">{money(round.close_fill_price)}</b></span>}
                                    {round.close_fill_time && <span><span className="text-muted-foreground">成交时间 </span><b className="font-mono text-foreground">{shortDate(round.close_fill_time)}</b></span>}
                                    {round.close_execution_gap != null && <span><span className="text-muted-foreground">执行落差 </span><b className={cn('font-mono', round.close_execution_gap < 0 ? 'text-success' : 'text-muted-foreground')}>{signedPercent(round.close_execution_gap)}</b></span>}
                                    {round.close_round_return != null && <span><span className="text-muted-foreground">轮次收益 </span><b className="font-mono text-foreground">{signedPercent(round.close_round_return)}</b></span>}
                                    {round.close_return_gap != null && <span><span className="text-muted-foreground">总落差 </span><b className={cn('font-mono', round.close_return_gap < 0 ? 'text-success' : 'text-muted-foreground')}>{signedPercent(round.close_return_gap)}</b></span>}
                                  </div>
                                </div>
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
            {roundsData && roundsData.total > 0 && (
              <div className="px-4 pb-3">
                <PaginationBar
                  page={roundsData.page}
                  pageSize={roundsData.page_size}
                  total={roundsData.total}
                  totalPages={roundsData.total_pages}
                  onPageChange={setRoundsPage}
                  onPageSizeChange={(size) => { setRoundsPageSize(size); setRoundsPage(1); }}
                />
              </div>
            )}
          </Panel>

          <Panel className="mb-3" flush>
            <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5">
              <Tabs value={recordTab} onValueChange={(value) => setRecordTab(value as 'orders' | 'trades')}>
                <TabsList>
                  <TabsTrigger value="orders">订单<span className="ml-1 font-mono text-[10px] text-muted-foreground">{ordersTotal}</span></TabsTrigger>
                  <TabsTrigger value="trades">成交<span className="ml-1 font-mono text-[10px] text-muted-foreground">{tradesTotal}</span></TabsTrigger>
                </TabsList>
              </Tabs>
              <Button variant="ghost" size="sm" className="text-destructive hover:bg-destructive/10" onClick={() => setPendingReset(true)} disabled={resetting}><RotateCcw className={resetting ? 'animate-spin' : ''} />{resetting ? '正在重置' : '重置虚拟账户'}</Button>
            </div>
            {recordTab === 'orders' ? (
              <>
                <Table><TableHeader><TableRow><TableHead>委托时间</TableHead><TableHead>标的</TableHead><TableHead>方向</TableHead><TableHead>类型</TableHead><TableHead className="text-right">限价</TableHead><TableHead className="text-right">委托数量</TableHead><TableHead className="text-right">已成交</TableHead><TableHead>状态</TableHead><TableHead>操作</TableHead></TableRow></TableHeader><TableBody>
                  {orderRows.length === 0 ? <TableEmpty colSpan={9} message={ordersLoading ? '正在读取订单记录' : '暂无订单记录'} /> : orderRows.map((order) => <TableRow key={order.id}><TableCell>{dateTime(order.created_at || order.timestamp)}</TableCell><TableCell><strong className="font-mono text-[12px]" title={order.symbol}>{displaySymbol(order.symbol)}</strong></TableCell><TableCell><span className={cn('rounded px-1.5 py-0.5 text-[10px]', lower(order.side) === 'buy' ? 'bg-destructive/10 text-destructive' : 'bg-success/10 text-success')}>{sideLabel(order.side)}</span></TableCell><TableCell>{orderTypeLabel(order.order_type || order.type)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(order.limit_price ?? order.price, priceDigits(order.symbol, order.purpose))}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(order.quantity)}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(order.filled_quantity ?? order.filled_qty)}</TableCell><TableCell><Badge tone={lower(order.status) === 'filled' ? 'green' : lower(order.status) === 'rejected' ? 'red' : 'neutral'}>{statusLabel(order.status)}</Badge></TableCell><TableCell>{canCancel(order.status) ? <button className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-destructive hover:bg-destructive/10" disabled={cancelling === order.id} onClick={() => void cancelOrder(order.id)}>{cancelling === order.id ? <RefreshCw className="size-3 animate-spin" /> : <XCircle className="size-3" />}撤单</button> : <span className="text-muted-foreground">—</span>}</TableCell></TableRow>)}
                </TableBody></Table>
                {ordersTotal > 0 && (
                  <div className="px-4 pb-3">
                    <PaginationBar
                      page={ordersData?.page ?? ordersPage}
                      pageSize={ordersData?.page_size ?? ordersPageSize}
                      total={ordersData?.total ?? ordersTotal}
                      totalPages={ordersData?.total_pages ?? 0}
                      onPageChange={setOrdersPage}
                      onPageSizeChange={(size) => { setOrdersPageSize(size); setOrdersPage(1); }}
                      disabled={ordersLoading}
                    />
                  </div>
                )}
              </>
            ) : (
              <>
                <Table><TableHeader><TableRow><TableHead>成交时间</TableHead><TableHead>标的</TableHead><TableHead>方向</TableHead><TableHead>用途</TableHead><TableHead className="text-right">价格</TableHead><TableHead className="text-right">数量</TableHead><TableHead className="text-right">成交额</TableHead><TableHead className="text-right">费用</TableHead><TableHead className="text-right">已实现盈亏</TableHead></TableRow></TableHeader><TableBody>
                  {tradeRows.length === 0 ? <TableEmpty colSpan={9} message={tradesLoading ? '正在读取成交记录' : '暂无成交记录'} /> : tradeRows.map((trade, index) => <TableRow key={String(trade.id ?? index)}><TableCell>{dateTime(trade.timestamp)}</TableCell><TableCell><strong className="font-mono text-[12px]" title={trade.symbol}>{displaySymbol(trade.symbol)}</strong></TableCell><TableCell><span className={cn('rounded px-1.5 py-0.5 text-[10px]', lower(trade.side) === 'buy' ? 'bg-destructive/10 text-destructive' : 'bg-success/10 text-success')}>{sideLabel(trade.side)}</span></TableCell><TableCell>{purposeLabel(trade.purpose)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(trade.price, priceDigits(trade.symbol, trade.purpose))}</TableCell><TableCell className="text-right font-mono text-[12px]">{integer(trade.quantity)}</TableCell><TableCell className="text-right font-mono text-[12px]">{money(trade.amount ?? trade.notional)}</TableCell><TableCell className="text-right font-mono text-[12px]" title={feeBreakdownTitle(trade)}>{money(trade.total_fee ?? trade.fee)}</TableCell><TableCell className={cn('text-right font-mono text-[12px]', (trade.realized_pnl || 0) >= 0 ? 'text-destructive' : 'text-success')}>{trade.realized_pnl === undefined ? '—' : signedMoney(trade.realized_pnl)}</TableCell></TableRow>)}
                </TableBody></Table>
                {tradesTotal > 0 && (
                  <div className="px-4 pb-3">
                    <PaginationBar
                      page={tradesData?.page ?? tradesPage}
                      pageSize={tradesData?.page_size ?? tradesPageSize}
                      total={tradesData?.total ?? tradesTotal}
                      totalPages={tradesData?.total_pages ?? 0}
                      onPageChange={setTradesPage}
                      onPageSizeChange={(size) => { setTradesPageSize(size); setTradesPage(1); }}
                      disabled={tradesLoading}
                    />
                  </div>
                )}
              </>
            )}
          </Panel>

          {withdrawalsTotal > 0 && (
            <Panel className="mb-3" flush title="提现记录" description={`累计提现 ${money(account.total_withdrawn)} · ${withdrawalsTotal} 笔，均为从账户现金中真实取出（降低可买资金与权益）`} action={<CircleDollarSign className="size-4" />}>
              <Table>
                <TableHeader><TableRow><TableHead>日期</TableHead><TableHead className="text-right">提取金额</TableHead><TableHead>模式</TableHead><TableHead>方式</TableHead><TableHead className="text-right">当期盈利基准</TableHead><TableHead>触发来源</TableHead><TableHead className="text-right">提现后现金</TableHead></TableRow></TableHeader>
                <TableBody>
                  {withdrawalRows.length === 0 ? <TableEmpty colSpan={7} message={withdrawalsLoading ? '正在读取提现记录' : '暂无提现记录'} /> : withdrawalRows.map((withdrawal) => (
                    <TableRow key={withdrawal.id}>
                      <TableCell>{shortDate(withdrawal.date)}</TableCell>
                      <TableCell className="text-right font-mono text-[12px] text-destructive">{money(withdrawal.amount)}</TableCell>
                      <TableCell>{withdrawal.mode === 'monthly' ? '每月提现' : '每笔提现'}</TableCell>
                      <TableCell>{withdrawal.method === 'ratio' ? '按盈利比例' : '按固定金额'}</TableCell>
                      <TableCell className="text-right font-mono text-[12px]">{signedMoney(withdrawal.period_profit)}</TableCell>
                      <TableCell className="font-mono text-[11px] text-muted-foreground">{withdrawal.trigger}</TableCell>
                      <TableCell className="text-right font-mono text-[12px]">{money(withdrawal.cash_after)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <div className="px-4 pb-3">
                <PaginationBar
                  page={withdrawalsData?.page ?? withdrawalsPage}
                  pageSize={withdrawalsData?.page_size ?? withdrawalsPageSize}
                  total={withdrawalsData?.total ?? withdrawalsTotal}
                  totalPages={withdrawalsData?.total_pages ?? 0}
                  onPageChange={setWithdrawalsPage}
                  onPageSizeChange={(size) => { setWithdrawalsPageSize(size); setWithdrawalsPage(1); }}
                  disabled={withdrawalsLoading}
                />
              </div>
            </Panel>
          )}

          <div className="mb-3 flex items-start gap-1.5 text-[10px] leading-4 text-muted-foreground"><CircleDollarSign className="mt-0.5 size-3.5 shrink-0" /><span>账户权益与盈亏均由本地后端仿真状态计算。模拟结果不代表实盘表现，也不构成收益承诺。</span></div>

          <Panel className="mb-3" collapsible title={`交易规则 · ${rulesView === 'all' ? '全部板块对比' : (tradingRules?.board || '按标的加载')}`} description={rulesView === 'all' ? '创业板/科创板/沪深主板/ETF 口径并列对比；B股不在模拟交易范围；下单校验仍以当前标的所属板块为准' : (tradingRules ? (tradingRules.is_modeled_board ? tradingRules.rules.rule_basis : '合成标的无板块，回退「100股整数手 + ±20%」旧口径') : '输入 6 位标的代码后加载其板块交易规则')} action={<div className="flex items-center gap-2"><Segmented value={rulesView} onChange={(value) => setRulesView(value as 'current' | 'all')} options={[{ value: 'current', label: '当前标的' }, { value: 'all', label: '全部板块' }]} /></div>}>
            {rulesView === 'all' ? (
              allBoards.length === 0 ? <Loading label="正在加载板块规则全表" /> : (
                <div className="grid gap-2">
                  <Table>
                    <TableHeader><TableRow><TableHead>板块</TableHead><TableHead className="text-right">最小申报</TableHead><TableHead className="text-right">递增</TableHead><TableHead className="text-right">限价上限</TableHead><TableHead className="text-right">市价上限</TableHead><TableHead className="text-right">零股卖出</TableHead><TableHead className="text-right">涨跌幅</TableHead><TableHead className="text-right">价格笼子</TableHead></TableRow></TableHeader>
                    <TableBody>
                      {allBoards.filter((b) => !b.board.includes('B股')).map((board) => {
                        const isCurrent = tradingRules?.board === board.board;
                        return <TableRow key={board.board} className={isCurrent ? 'bg-accent/40' : ''}><TableCell><strong className="inline-flex items-center gap-1.5">{board.board}{isCurrent && <Badge tone="indigo">当前</Badge>}</strong></TableCell><TableCell className="text-right font-mono text-[12px]">{integer(board.min_qty)} 股</TableCell><TableCell className="text-right font-mono text-[12px]">{board.step === 1 ? '1 股' : `${integer(board.step)} 整数倍`}</TableCell><TableCell className="text-right font-mono text-[12px]">{board.limit_order_cap > 0 ? `${integer(board.limit_order_cap)} 股` : '未建模'}</TableCell><TableCell className="text-right font-mono text-[12px]">{board.market_order_cap > 0 ? `${integer(board.market_order_cap)} 股` : '未建模'}</TableCell><TableCell className="text-right font-mono text-[12px]">{board.odd_lot_label}</TableCell><TableCell className="text-right font-mono text-[12px]">{number(board.limit_pct * 100, 0)}%</TableCell><TableCell className="text-right font-mono text-[12px]">{board.cage_label}</TableCell></TableRow>;
                      })}
                    </TableBody>
                  </Table>
                  <div className="rounded-lg border border-warning/20 bg-warning/5 p-2.5 text-[11px]"><strong className="block text-warning">未建模项（如实标注，不伪称覆盖）</strong><ul className="mt-1 list-disc space-y-0.5 pl-4 text-muted-foreground">{(tradingRules?.not_modeled ?? []).map((item) => <li key={item}>{item}</li>)}</ul><small className="mt-1 block text-muted-foreground">规则依据：沪深交易所《交易规则》（2026年修订，2026-07-06 施行）分板块口径</small></div>
                </div>
              )
            ) : !tradingRules ? (
              rulesLoading ? <Loading label="正在加载交易规则" /> : <div className="flex items-start gap-1.5 rounded-lg bg-muted/50 px-3 py-2 text-[11px] text-muted-foreground"><ShieldCheck className="mt-0.5 size-3.5 shrink-0" /><span>输入 6 位标的代码，或在「委托下单 · 选股结果」中点击候选，即自动加载所属板块的交易规则。</span></div>
            ) : (
              <div className="grid gap-2">
                <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-4">
                  {[
                    ['最小申报', `${integer(tradingRules.rules.min_qty)} 股`],
                    ['递增单位', tradingRules.rules.step === 1 ? '1 股' : `${integer(tradingRules.rules.step)} 整数倍`],
                    ['限价上限', tradingRules.rules.limit_order_cap > 0 ? `${integer(tradingRules.rules.limit_order_cap)} 股` : '未建模'],
                    ['市价上限', tradingRules.rules.market_order_cap > 0 ? `${integer(tradingRules.rules.market_order_cap)} 股` : '未建模'],
                    ['零股卖出', tradingRules.rules.odd_lot_label],
                    ['涨跌幅', `${number(tradingRules.rules.limit_pct * 100, 0)}%`],
                    ['价格笼子', tradingRules.rules.cage_label],
                  ].map(([label, value]) => <div key={label} className="rounded-lg border bg-muted/30 px-2.5 py-2"><span className="block text-[10px] text-muted-foreground">{label}</span><strong className="block font-mono text-[12px]">{value}</strong>{label === '价格笼子' && tradingRules.price_cage && <small className="block text-[10px] text-muted-foreground">当前 {money(tradingRules.price_cage.lower)} ~ {money(tradingRules.price_cage.upper)} 元</small>}</div>)}
                </div>
                <div className="rounded-lg border border-warning/20 bg-warning/5 p-2.5 text-[11px]"><strong className="block text-warning">未建模项（如实标注，不伪称覆盖）</strong><ul className="mt-1 list-disc space-y-0.5 pl-4 text-muted-foreground">{tradingRules.not_modeled.map((item) => <li key={item}>{item}</li>)}</ul><small className="mt-1 block text-muted-foreground">规则依据：{tradingRules.rules.rule_basis}</small></div>
              </div>
            )}
          </Panel>
        </>
      )}


      <ConfirmDialog
        open={pendingReset}
        onOpenChange={setPendingReset}
        title="重置虚拟账户"
        description="当前持仓、订单、成交、轮次明细和净值曲线都将清除，此操作无法撤销。"
        confirmLabel="重置"
        destructive
        busy={resetting}
        onConfirm={resetAccount}
      />
    </div>
  );
}
