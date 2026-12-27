import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle, ArrowDownUp, Download, FlaskConical, Loader2, Play, RefreshCw, ShieldCheck, Square, Trash2,
} from 'lucide-react';
import { toast } from 'sonner';
import { api, cancelOptimization, createOptimization, deleteOptimization, exportOptimization, optimization, optimizationParamSchema, optimizationTrials, optimizations } from '../lib/api';
import { dateTime, integer, number, percent, shortDate, statusLabel } from '../lib/format';
import { defaultFeeConfig, stripFeeFields } from '../lib/feeConfig';
import {
  Badge, EmptyState, ErrorBanner, Field, FormGrid, Loading, Metric, MetricGrid, PageHeader, Panel, Segmented, SelectField, TableEmpty,
} from '../components/Ui';
import PaginationBar from '../components/PaginationBar';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Progress } from '@/components/ui/progress';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { cn } from '@/lib/utils';
import type {
  FeeConfig, MethodConfig, OptimizationCreateRequest, OptimizationEquityPoint, OptimizationFold, OptimizationJob,
  OptimizationMethod, OptimizationParamField, OptimizationParamSchema, OptimizationScore, OptimizationSummary,
  OptimizationTrial, Paginated, ParamSpace, ParamSpaceSpec, ScreenerConfig, StrategyConfig,
} from '../types';

/* ==========================================================================
 * 常量与工具
 * ========================================================================== */

const METHOD_OPTIONS: Array<{ value: OptimizationMethod; label: string }> = [
  { value: 'grid', label: '网格搜索' },
  { value: 'random', label: '随机搜索' },
  { value: 'holdout', label: '留出验证' },
  { value: 'walk_forward', label: '滚动前向' },
];

const METHOD_LABEL: Record<string, string> = {
  grid: '网格搜索', random: '随机搜索', holdout: '留出验证', walk_forward: '滚动前向',
};

const METHOD_DESC: Record<OptimizationMethod, string> = {
  grid: '穷举参数空间的全部组合（组合数见下方参数空间统计）。',
  random: '在参数空间内随机采样 max_trials 组参数，适合空间较大的场景。',
  holdout: '按 split_date 把样本切成样本内 / 样本外两段，用样本外检验过拟合。',
  walk_forward: '滚动或扩展窗口逐 fold 训练与测试，输出逐 fold 的样本外表现与净值曲线。',
};

const SCORE_OPTIONS: Array<{ value: OptimizationScore; label: string }> = [
  { value: 'sharpe_ratio', label: '夏普比率' },
  { value: 'calmar_ratio', label: 'Calmar 比率' },
  { value: 'annualized_return', label: '年化收益率' },
  { value: 'total_return', label: '总收益率' },
];

const SCORE_LABEL: Record<string, string> = Object.fromEntries(SCORE_OPTIONS.map((o) => [o.value, o.label]));

const TERMINAL_STATUSES = ['completed', 'cancelled', 'failed', 'interrupted'];

const STATUS_LABEL: Record<string, string> = {
  pending: '排队中', running: '运行中', completed: '已完成', cancelled: '已取消', failed: '失败', interrupted: '已中断',
};

const VERDICT_META: Record<string, { label: string; tone: 'green' | 'amber' | 'red' | 'neutral'; box: string; desc: string }> = {
  robust: { label: '稳健', tone: 'green', box: 'border-success/30 bg-success/5', desc: '样本外表现与样本内一致，过拟合风险低。' },
  fragile: { label: '脆弱', tone: 'amber', box: 'border-warning/30 bg-warning/5', desc: '样本外有衰减或邻域不稳定，需谨慎使用。' },
  overfit: { label: '过拟合', tone: 'red', box: 'border-destructive/30 bg-destructive/5', desc: '样本外显著衰减，参数大概率是拟合噪声。' },
  unknown: { label: '待定', tone: 'neutral', box: 'border-border bg-muted/40', desc: '证据不足以给出稳健性结论。' },
};

const isTerminal = (status?: string | null) => TERMINAL_STATUSES.includes(String(status || '').toLowerCase());
const isRunning = (status?: string | null) => ['pending', 'running'].includes(String(status || '').toLowerCase());

const statusTone = (status?: string | null): 'neutral' | 'indigo' | 'green' | 'red' | 'amber' => {
  switch (String(status || '').toLowerCase()) {
    case 'completed': return 'green';
    case 'running':
    case 'pending': return 'indigo';
    case 'failed': return 'red';
    case 'cancelled':
    case 'interrupted': return 'amber';
    default: return 'neutral';
  }
};

const fmtNum = (value?: number | null, digits = 3): string =>
  (value === undefined || value === null || !Number.isFinite(value) ? '—' : number(value, digits));

const fmtPct = (value?: number | null, digits = 2): string =>
  (value === undefined || value === null || !Number.isFinite(value) ? '—' : percent(value, digits));

const fmtAny = (value: unknown): string => {
  if (value === undefined || value === null) return '—';
  if (typeof value === 'number') return Number.isInteger(value) ? String(value) : fmtNum(value, 4);
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return value;
  try { return JSON.stringify(value); } catch { return String(value); }
};

const fmtParamValue = (value: unknown): string => {
  if (typeof value === 'number') {
    if (Number.isInteger(value)) return String(value);
    return String(Number(value.toFixed(6)));
  }
  return fmtAny(value);
};

/** 精简兜底策略配置：服务端 strategyDefaults 不可用时用它打底（字段与后端默认值一致）。 */
const fallbackStrategy: StrategyConfig = {
  enable_t: true,
  commission_rate: 0.00005,
  min_commission: 5,
  stamp_tax_rate: 0.0005,
  handling_fee_rate: 0.0000341,
  regulatory_fee_rate: 0.00002,
  transfer_fee_rate: 0.00001,
  slippage_bps: 1,
  volume_participation: 0.2,
  slippage_model: 'fixed',
  impact_coefficient: 1.0,
  t_target_net_spread: 0.03,
  t_exit_cutoff: '14:50',
  t_exit_cutoff_day: 'T+1',
  max_holding_days: 22,
  max_holding_mode: 'unarmed_clear',
  holding_tp_override: 0.03,
  price_take_profit: 0.15,
  account_take_profit: 0.15,
  force_exit_holding_days: 0,
  stop_loss_pct: 0,
  stop_loss_mode: 'fixed',
  stop_loss_atr_mult: 2.0,
  stop_loss_atr_floor: 0.10,
  stop_loss_atr_cap: 0.25,
  add_tier_strict: true,
  installment_pattern: 'tier_increasing',
  t_deep_drop_pct: 0.10,
  t_min_amplitude: 0.04,
  t_min_turnover: 0.03,
  t_max_turnover: 0.12,
  t_min_expected_net_spread: 0.03,
  t_min_base_entries: 1,
  t_daily_count: 1,
  enable_reverse_t: false,
  etf_beta_enabled: true,
  etf_symbol: 'sz.159915',
  etf_position_pct: 0.2,
  etf_entry_ma_days: 60,
  etf_exit_ma_days: 20,
  etf_hard_stop_pct: 0.06,
  etf_entry_max_deviation: 0.08,
  etf_reentry_cooldown_days: 5,
  etf_entry_require_exit_ma: true,
  etf_defensive_enabled: false,
  withdraw_mode: 'none',
  withdraw_method: 'ratio',
  withdraw_ratio: 0.2,
  risk_volume_caliber: 'annualized',
  risk_volume_ratio: 0.8,
  installment_scale_mode: 'fixed',
  installment_scale_floor: 0.5,
  max_stock_position_amount: 0,
  idle_cash_repo_enabled: false,
  repo_yield_min: 0.010,
  repo_yield_max: 0.015,
  trailing_take_profit_enabled: false,
  trailing_drawdown_pct: 0.06,
  trailing_atr_adaptive: true,
  trailing_atr_cap: 0.15,
};

/** 漏斗轮动回测兜底选股阈值（与 BacktestPage / ScreenerPage 保持一致）。 */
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

/* ---------- 参数空间编辑器草稿 ---------- */

interface FieldDraft {
  checked: boolean;
  mode: 'values' | 'range';
  /** 枚举取值（逗号分隔字符串；bool / choice 由选项芯片维护）。 */
  values: string;
  min: string;
  max: string;
  step: string;
}

const NICE_STEP = (raw: number, type: 'float' | 'int'): number => {
  if (!Number.isFinite(raw) || raw <= 0) return type === 'int' ? 1 : 0.01;
  if (type === 'int') return Math.max(1, Math.round(raw));
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  const n = raw / pow;
  const nice = n >= 5 ? 5 : n >= 2 ? 2 : 1;
  return Number((nice * pow).toFixed(6));
};

const makeFieldDraft = (field: OptimizationParamField): FieldDraft => {
  const defaultText = field.default === undefined || field.default === null ? '' : String(field.default);
  const hasRange = typeof field.min === 'number' && typeof field.max === 'number' && field.max > field.min;
  const start = hasRange ? Number(field.min) : (typeof field.default === 'number' ? field.default : 0);
  const end = hasRange ? Number(field.max) : (typeof field.default === 'number' ? field.default : 0);
  const step = hasRange ? NICE_STEP((end - start) / 4, field.type === 'int' ? 'int' : 'float') : (field.type === 'int' ? 1 : 0.01);
  const values = field.type === 'bool'
    ? 'false,true'
    : field.type === 'choice'
      ? (field.default !== undefined && field.default !== null ? String(field.default) : (field.options?.[0] ?? ''))
      : defaultText;
  return {
    checked: false,
    mode: hasRange ? 'range' : 'values',
    values,
    min: String(start),
    max: String(end),
    step: String(step),
  };
};

const parseFieldValues = (field: OptimizationParamField, text: string): unknown[] => {
  const tokens = text.split(/[,，\s]+/).map((token) => token.trim()).filter(Boolean);
  if (field.type === 'int' || field.type === 'float') {
    const nums = tokens.map(Number).filter((value) => Number.isFinite(value));
    const normalized = field.type === 'int' ? nums.map((value) => Math.round(value)) : nums;
    return Array.from(new Set(normalized));
  }
  if (field.type === 'bool') {
    const bools = tokens.map((token) => {
      const lower = token.toLowerCase();
      if (lower === 'true' || lower === '1') return true;
      if (lower === 'false' || lower === '0') return false;
      return null;
    }).filter((value): value is boolean => value !== null);
    return Array.from(new Set(bools));
  }
  return Array.from(new Set(tokens));
};

/** 把 range + step 展开为等距取值（组合数统计与前端校验用；提交仍按 range+step 发）。 */
const expandRange = (field: OptimizationParamField, draft: FieldDraft): number[] => {
  const start = Number(draft.min);
  const end = Number(draft.max);
  const step = Number(draft.step);
  if (![start, end, step].every(Number.isFinite) || step <= 0 || end < start) return [];
  const out: number[] = [];
  for (let value = start, guard = 0; value <= end + 1e-9 && guard < 20000; value += step, guard += 1) {
    out.push(field.type === 'int' ? Math.round(value) : Number(value.toFixed(6)));
  }
  return Array.from(new Set(out));
};

interface FieldSpecResult {
  spec: ParamSpaceSpec | null;
  count: number;
  issue: string;
}

const buildFieldSpec = (field: OptimizationParamField, draft: FieldDraft): FieldSpecResult => {
  if (field.type === 'bool' || field.type === 'choice') {
    const values = parseFieldValues(field, draft.values);
    if (values.length === 0) return { spec: null, count: 0, issue: `「${field.label}」至少选择一个取值` };
    return { spec: { values }, count: values.length, issue: '' };
  }
  if (draft.mode === 'values') {
    const values = parseFieldValues(field, draft.values);
    if (values.length === 0) return { spec: null, count: 0, issue: `「${field.label}」枚举取值无法解析为数字` };
    return { spec: { values }, count: values.length, issue: '' };
  }
  const start = Number(draft.min);
  const end = Number(draft.max);
  const step = Number(draft.step);
  if (![start, end, step].every(Number.isFinite)) return { spec: null, count: 0, issue: `「${field.label}」range / step 需为数字` };
  if (step <= 0) return { spec: null, count: 0, issue: `「${field.label}」步长必须 > 0` };
  if (end < start) return { spec: null, count: 0, issue: `「${field.label}」结束值不能小于起始值` };
  const expanded = expandRange(field, draft);
  if (expanded.length === 0) return { spec: null, count: 0, issue: `「${field.label}」range 无有效取值` };
  return {
    spec: { range: [start, end], step },
    count: expanded.length,
    issue: '',
  };
};

/* ==========================================================================
 * 参数编辑行
 * ========================================================================== */

function ParamEditorRow({
  field, draft, onChange, disabled,
}: {
  field: OptimizationParamField;
  draft: FieldDraft;
  onChange: (patch: Partial<FieldDraft>) => void;
  disabled?: boolean;
}) {
  const isNumeric = field.type === 'float' || field.type === 'int';
  const isChoice = field.type === 'choice' || field.type === 'bool';
  const options = field.type === 'bool'
    ? ['false', 'true']
    : (field.options ?? []);
  const optionLabel = (value: string) => {
    if (field.type === 'bool') return value === 'true' ? '开启 (true)' : '关闭 (false)';
    return value;
  };
  const selectedTokens = draft.values.split(',').map((token) => token.trim()).filter(Boolean);
  const toggleOption = (value: string) => {
    const next = selectedTokens.includes(value)
      ? selectedTokens.filter((token) => token !== value)
      : [...selectedTokens, value];
    onChange({ values: next.join(',') });
  };
  const typeLabel = field.type === 'int' ? '整数' : field.type === 'float' ? '小数' : field.type === 'bool' ? '开关' : '枚举';

  return (
    <div className={cn('rounded-lg border bg-card px-2.5 py-2', draft.checked && 'border-primary/30 bg-accent/20')}>
      <div className="flex flex-wrap items-center gap-2">
        <Checkbox
          checked={draft.checked}
          disabled={disabled}
          onCheckedChange={(checked) => onChange({ checked: Boolean(checked) })}
          aria-label={`启用参数 ${field.label}`}
        />
        <span className="text-[13px] font-medium text-foreground">{field.label}</span>
        <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">{field.name}</code>
        <Badge tone="neutral">{typeLabel}</Badge>
        <span className="ml-auto text-[11px] text-muted-foreground">
          默认 <span className="font-mono text-foreground/80">{fmtParamValue(field.default)}</span>
          {typeof field.min === 'number' && typeof field.max === 'number' && (
            <span className="ml-2">范围 {field.min} ~ {field.max}</span>
          )}
        </span>
      </div>

      {draft.checked && (
        <div className="mt-2 flex flex-col gap-2 pl-6">
          {isNumeric && (
            <Segmented
              options={[{ value: 'values', label: '枚举取值' }, { value: 'range', label: 'range + step' }]}
              value={draft.mode}
              onChange={(value) => onChange({ mode: value as FieldDraft['mode'] })}
              ariaLabel={`${field.label} 取值方式`}
            />
          )}
          {isChoice && (
            <div className="flex flex-wrap items-center gap-1.5">
              {options.length === 0 && <span className="text-[11px] text-muted-foreground">该字段未提供可选项</span>}
              {options.map((option) => {
                const active = selectedTokens.includes(option);
                return (
                  <button
                    key={option}
                    type="button"
                    aria-pressed={active}
                    disabled={disabled}
                    onClick={() => toggleOption(option)}
                    className={cn(
                      'rounded-md border px-2 py-1 text-[11px] transition-colors',
                      active ? 'border-primary bg-primary text-primary-foreground' : 'border-border bg-card text-muted-foreground hover:text-foreground',
                    )}
                  >
                    {optionLabel(option)}
                  </button>
                );
              })}
            </div>
          )}
          {isNumeric && draft.mode === 'values' && (
            <Field label="枚举取值（逗号分隔）" hint={field.type === 'int' ? '整数，如 10, 20, 30' : '小数，如 0.05, 0.1, 0.15'} wide>
              <Input
                value={draft.values}
                disabled={disabled}
                onChange={(event) => onChange({ values: event.target.value })}
                placeholder="0.05, 0.1, 0.15"
              />
            </Field>
          )}
          {isNumeric && draft.mode === 'range' && (
            <FormGrid>
              <Field label="起始">
                <Input value={draft.min} disabled={disabled} inputMode="decimal" onChange={(event) => onChange({ min: event.target.value })} />
              </Field>
              <Field label="结束">
                <Input value={draft.max} disabled={disabled} inputMode="decimal" onChange={(event) => onChange({ max: event.target.value })} />
              </Field>
              <Field label="步长">
                <Input value={draft.step} disabled={disabled} inputMode="decimal" onChange={(event) => onChange({ step: event.target.value })} />
              </Field>
            </FormGrid>
          )}
        </div>
      )}
    </div>
  );
}

/* ==========================================================================
 * 敏感性热力图（两参数网格）
 * ========================================================================== */

function SensitivityHeatmap({ trials, labelOf }: { trials: OptimizationTrial[]; labelOf: (name: string) => string }) {
  const numericParams = useMemo(() => {
    const valuesByKey = new Map<string, Set<number>>();
    trials.forEach((trial) => {
      Object.entries(trial.params || {}).forEach(([key, value]) => {
        if (typeof value === 'number' && Number.isFinite(value)) {
          if (!valuesByKey.has(key)) valuesByKey.set(key, new Set());
          valuesByKey.get(key)!.add(value);
        }
      });
    });
    return Array.from(valuesByKey.entries())
      .filter(([, set]) => set.size >= 2)
      .map(([key]) => key);
  }, [trials]);

  const signature = numericParams.join('|');
  const [xKey, setXKey] = useState('');
  const [yKey, setYKey] = useState('');

  useEffect(() => {
    const keys = signature ? signature.split('|') : [];
    setXKey((prev) => (keys.includes(prev) ? prev : (keys[0] ?? '')));
    setYKey((prev) => (keys.includes(prev) && prev !== keys[0] ? prev : (keys[1] ?? keys[0] ?? '')));
  }, [signature]);

  const matrix = useMemo(() => {
    if (!xKey || !yKey) return null;
    const xs = new Set<number>();
    const ys = new Set<number>();
    const cells = new Map<string, { sum: number; count: number }>();
    trials.forEach((trial) => {
      const x = trial.params?.[xKey];
      const y = trial.params?.[yKey];
      const score = trial.score;
      if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) return;
      if (typeof score !== 'number' || !Number.isFinite(score)) return;
      xs.add(x);
      ys.add(y);
      const key = `${x}||${y}`;
      const cell = cells.get(key) || { sum: 0, count: 0 };
      cell.sum += score;
      cell.count += 1;
      cells.set(key, cell);
    });
    const xValues = Array.from(xs).sort((a, b) => a - b);
    const yValues = Array.from(ys).sort((a, b) => a - b);
    if (xValues.length === 0 || yValues.length === 0) return null;
    const values: Array<number | null> = [];
    yValues.forEach((y) => {
      xValues.forEach((x) => {
        const cell = cells.get(`${x}||${y}`);
        values.push(cell && cell.count > 0 ? cell.sum / cell.count : null);
      });
    });
    const valid = values.filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
    const min = valid.length > 0 ? Math.min(...valid) : 0;
    const max = valid.length > 0 ? Math.max(...valid) : 1;
    return { xValues, yValues, values, min, max };
  }, [trials, xKey, yKey]);

  if (numericParams.length < 2) {
    return (
      <EmptyState
        compact
        icon={<FlaskConical className="size-5" />}
        title="无法生成敏感性热力图"
        description="至少需要两个「枚举 / 网格取值数 ≥ 2」的数值参数，且有带得分的试验记录。"
      />
    );
  }

  const paramOptions = numericParams.map((key) => ({ value: key, label: `${labelOf(key)}（${key}）` }));
  const range = matrix ? matrix.max - matrix.min : 0;

  return (
    <div className="flex flex-col gap-2.5">
      <div className="flex flex-wrap items-end gap-3">
        <Field label="横轴参数">
          <SelectField value={xKey} onValueChange={setXKey} options={paramOptions} ariaLabel="热力图横轴参数" />
        </Field>
        <Field label="纵轴参数">
          <SelectField value={yKey} onValueChange={setYKey} options={paramOptions} ariaLabel="热力图纵轴参数" />
        </Field>
        <div className="flex items-center gap-2 pb-5 text-[11px] text-muted-foreground">
          <span className="inline-block h-3 w-24 rounded-sm bg-gradient-to-r from-muted via-destructive/40 to-destructive" />
          <span>低分 → 高分（单元格为该参数组合的平均得分）</span>
        </div>
      </div>
      {!matrix ? (
        <EmptyState compact icon={<FlaskConical className="size-5" />} title="暂无可用数据" description="所选两个参数没有同时出现的带得分试验。" />
      ) : (
        <div className="overflow-auto rounded-lg border">
          <table className="border-collapse text-[11px]">
            <thead>
              <tr>
                <th className="sticky left-0 z-10 border-b border-r bg-muted px-2 py-1.5 text-left font-medium text-muted-foreground">
                  {labelOf(yKey)} \ {labelOf(xKey)}
                </th>
                {matrix.xValues.map((x) => (
                  <th key={x} className="border-b border-r px-2 py-1.5 text-center font-mono font-medium text-muted-foreground last:border-r-0">
                    {fmtParamValue(x)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {matrix.yValues.map((y, yi) => (
                <tr key={y}>
                  <th className="sticky left-0 z-10 border-b border-r bg-muted px-2 py-1.5 text-left font-mono font-medium text-muted-foreground">
                    {fmtParamValue(y)}
                  </th>
                  {matrix.xValues.map((x, xi) => {
                    const value = matrix.values[yi * matrix.xValues.length + xi];
                    if (value === null) {
                      return <td key={`${x}-${y}`} className="border-b border-r bg-muted/30 px-2 py-1.5 text-center text-muted-foreground last:border-r-0">—</td>;
                    }
                    const t = range > 0 ? (value - matrix.min) / range : 0.5;
                    const alpha = 0.08 + t * 0.78;
                    return (
                      <td
                        key={`${x}-${y}`}
                        className="border-b border-r px-2 py-1.5 text-center font-mono last:border-r-0"
                        style={{ backgroundColor: `rgba(204, 69, 76, ${alpha.toFixed(3)})`, color: t > 0.55 ? '#ffffff' : undefined }}
                        title={`${xKey}=${fmtParamValue(x)} · ${yKey}=${fmtParamValue(y)} · 得分 ${fmtNum(value, 4)}`}
                      >
                        {fmtNum(value, 2)}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/* ==========================================================================
 * OOS 净值曲线 / fold 得分柱状图（SVG）
 * ========================================================================== */

const normalizeEquity = (raw: OptimizationEquityPoint[] | null | undefined): Array<{ date: string; equity: number }> => {
  if (!Array.isArray(raw)) return [];
  const out: Array<{ date: string; equity: number }> = [];
  raw.forEach((point: unknown) => {
    if (Array.isArray(point) && point.length >= 2) {
      const [first, second] = point as [unknown, unknown];
      if (typeof first === 'string' && typeof second === 'number' && Number.isFinite(second)) {
        out.push({ date: first, equity: second });
      } else if (typeof first === 'number' && typeof second === 'number' && Number.isFinite(second)) {
        out.push({ date: '', equity: second });
      }
      return;
    }
    if (point && typeof point === 'object') {
      const obj = point as Record<string, unknown>;
      const date = typeof obj.date === 'string' ? obj.date : '';
      const equity = typeof obj.equity === 'number'
        ? obj.equity
        : typeof obj.value === 'number' ? obj.value : null;
      if (equity !== null && Number.isFinite(equity)) out.push({ date, equity });
    }
  });
  return out;
};

function OosCurve({ summary }: { summary: OptimizationSummary }) {
  const folds: OptimizationFold[] = Array.isArray(summary.folds) ? summary.folds : [];
  const points = useMemo(() => {
    const direct = normalizeEquity(summary.oos_equity);
    if (direct.length >= 2) return direct;
    const merged: Array<{ date: string; equity: number }> = [];
    folds.forEach((fold) => {
      const raw = fold.oos_equity ?? fold.test_equity;
      normalizeEquity(raw).forEach((point) => merged.push(point));
    });
    return merged;
  }, [summary.oos_equity, folds]);

  if (points.length >= 2) {
    const width = 720;
    const height = 200;
    const padX = 8;
    const padY = 12;
    const equities = points.map((point) => point.equity);
    const min = Math.min(...equities);
    const max = Math.max(...equities);
    const span = max - min || 1;
    const stepX = points.length > 1 ? (width - padX * 2) / (points.length - 1) : 0;
    const coords = points.map((point, index) => {
      const x = padX + index * stepX;
      const y = padY + (1 - (point.equity - min) / span) * (height - padY * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const firstDate = points.find((point) => point.date)?.date || '';
    const lastDate = [...points].reverse().find((point) => point.date)?.date || '';
    return (
      <div className="flex flex-col gap-1.5">
        <svg viewBox={`0 0 ${width} ${height}`} className="h-[200px] w-full rounded-lg border bg-card" role="img" aria-label="样本外净值曲线">
          <line x1={padX} x2={width - padX} y1={height - padY} y2={height - padY} stroke="currentColor" strokeOpacity="0.12" />
          <line x1={padX} x2={width - padX} y1={padY} y2={padY} stroke="currentColor" strokeOpacity="0.12" />
          <polyline
            fill="none"
            stroke="#5046d8"
            strokeWidth="1.8"
            strokeLinejoin="round"
            strokeLinecap="round"
            points={coords.join(' ')}
          />
        </svg>
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
          <span>{firstDate ? shortDate(firstDate) : '起点'} → {lastDate ? shortDate(lastDate) : '终点'} · 共 {integer(points.length)} 点</span>
          <span>最低 <span className="font-mono text-foreground">{fmtNum(min, 2)}</span> · 最高 <span className="font-mono text-foreground">{fmtNum(max, 2)}</span></span>
        </div>
      </div>
    );
  }

  if (folds.length > 0) {
    const width = 720;
    const height = 180;
    const padX = 16;
    const padY = 16;
    const scores = folds.map((fold) => (typeof fold.oos_score === 'number' && Number.isFinite(fold.oos_score) ? fold.oos_score : 0));
    const maxAbs = Math.max(...scores.map((score) => Math.abs(score)), 1e-6);
    const slot = (width - padX * 2) / folds.length;
    const zeroY = height / 2;
    return (
      <div className="flex flex-col gap-1.5">
        <svg viewBox={`0 0 ${width} ${height}`} className="h-[180px] w-full rounded-lg border bg-card" role="img" aria-label="各 fold 样本外得分">
          <line x1={padX} x2={width - padX} y1={zeroY} y2={zeroY} stroke="currentColor" strokeOpacity="0.2" />
          {folds.map((fold, index) => {
            const score = scores[index];
            const barHeight = (Math.abs(score) / maxAbs) * (height / 2 - padY);
            const x = padX + index * slot + slot * 0.2;
            const barWidth = Math.max(slot * 0.6, 4);
            const y = score >= 0 ? zeroY - barHeight : zeroY;
            return (
              <g key={`${fold.fold}-${index}`}>
                <rect x={x} y={y} width={barWidth} height={Math.max(barHeight, 1)} rx="2" fill={score >= 0 ? '#cc454c' : '#138064'} fillOpacity="0.8" />
                <text x={x + barWidth / 2} y={height - 4} textAnchor="middle" fontSize="10" fill="currentColor" fillOpacity="0.6">
                  F{fold.fold}
                </text>
              </g>
            );
          })}
        </svg>
        <span className="text-[11px] text-muted-foreground">后端未返回逐日 OOS 净值，退化为展示各 fold 样本外得分（红=正 / 绿=负）。</span>
      </div>
    );
  }

  return null;
}

/* ==========================================================================
 * 主页面
 * ========================================================================== */

type TabKey = 'new' | 'jobs' | 'result';

export default function OptimizePage() {
  const [tab, setTab] = useState<TabKey>('new');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  /* ---------- 参数 schema ---------- */
  const [schema, setSchema] = useState<OptimizationParamSchema | null>(null);
  const [drafts, setDrafts] = useState<Record<string, FieldDraft>>({});

  /* ---------- 基准配置 ---------- */
  const [strategyConfig, setStrategyConfig] = useState<StrategyConfig>(fallbackStrategy);
  const [screener, setScreener] = useState<ScreenerConfig>(fallbackScreener);
  const [fees, setFees] = useState<FeeConfig>(defaultFeeConfig);

  /* ---------- 任务表单 ---------- */
  const [name, setName] = useState('');
  const [method, setMethod] = useState<OptimizationMethod>('grid');
  const [score, setScore] = useState<OptimizationScore>('sharpe_ratio');
  const [cashText, setCashText] = useState('4000000');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [maxTrialsText, setMaxTrialsText] = useState('50');
  const [seedText, setSeedText] = useState('42');
  const [trainDaysText, setTrainDaysText] = useState('250');
  const [testDaysText, setTestDaysText] = useState('60');
  const [windowMode, setWindowMode] = useState<'rolling' | 'expanding'>('rolling');
  const [foldsText, setFoldsText] = useState('');
  const [splitDate, setSplitDate] = useState('');
  const [submitting, setSubmitting] = useState(false);

  /* ---------- 任务列表 ---------- */
  const [jobsData, setJobsData] = useState<Paginated<OptimizationJob> | null>(null);
  const [jobsLoading, setJobsLoading] = useState(false);
  const [jobsPage, setJobsPage] = useState(1);
  const [jobsPageSize, setJobsPageSize] = useState(20);
  const [pendingDelete, setPendingDelete] = useState<OptimizationJob | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [exportingId, setExportingId] = useState<string | null>(null);
  const [cancellingId, setCancellingId] = useState<string | null>(null);

  /* ---------- 当前任务 / 结果 ---------- */
  const [activeJob, setActiveJob] = useState<OptimizationJob | null>(null);
  const [trials, setTrials] = useState<OptimizationTrial[]>([]);
  const [trialsLoading, setTrialsLoading] = useState(false);
  const [trialSort, setTrialSort] = useState<{ key: 'score' | 'trial_index' | 'fold_index'; dir: 'asc' | 'desc' }>({ key: 'score', dir: 'desc' });
  const [trialFold, setTrialFold] = useState('');
  const [trialPage, setTrialPage] = useState(1);
  const [trialPageSize, setTrialPageSize] = useState(20);

  const pollTimerRef = useRef<number | null>(null);
  const pollBusyRef = useRef(false);
  const jobIdRef = useRef<string | null>(null);

  const stopPolling = () => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  };

  /* ---------- 加载 schema / 默认基准配置 ---------- */
  const loadInitial = async () => {
    setLoading(true);
    setError('');
    try {
      const [schemaResult, defaultsResult, screenerResult] = await Promise.all([
        optimizationParamSchema(),
        api.strategyDefaults().catch(() => null),
        api.screenerDefaults().catch(() => null),
      ]);
      setSchema(schemaResult);
      const nextDrafts: Record<string, FieldDraft> = {};
      (schemaResult.fields || []).forEach((field) => { nextDrafts[field.name] = makeFieldDraft(field); });
      setDrafts(nextDrafts);
      if (defaultsResult) {
        const defaultConfig = defaultsResult.config || defaultsResult;
        setStrategyConfig({ ...fallbackStrategy, ...defaultConfig });
        setFees(defaultsResult.fees || strategyToFees(defaultConfig));
        if (typeof defaultsResult.initial_cash === 'number' && defaultsResult.initial_cash > 0) {
          setCashText(String(defaultsResult.initial_cash));
        }
      }
      if (screenerResult?.config) setScreener({ ...fallbackScreener, ...screenerResult.config });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '优化参数元数据读取失败，请检查后端服务。');
    } finally {
      setLoading(false);
    }
  };

  const loadJobs = async (page = jobsPage, pageSize = jobsPageSize) => {
    setJobsLoading(true);
    try {
      const data = await optimizations({ page, pageSize });
      setJobsData(data);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '优化任务列表读取失败。');
    } finally {
      setJobsLoading(false);
    }
  };

  const loadTrials = async (id: string) => {
    setTrialsLoading(true);
    try {
      const all: OptimizationTrial[] = [];
      const pageSize = 200;
      for (let page = 1; page <= 50; page += 1) {
        const response = await optimizationTrials(id, { page, pageSize });
        all.push(...(response.items || []));
        if (!response.has_next || page >= response.total_pages) break;
      }
      setTrials(all);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '试验记录读取失败。');
    } finally {
      setTrialsLoading(false);
    }
  };

  useEffect(() => {
    void loadInitial();
    return () => stopPolling();
    // 仅在挂载时初始化；轮询在 startPolling 内自行清理。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (tab === 'jobs') void loadJobs();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, jobsPage, jobsPageSize]);

  /* ---------- 轮询 ---------- */
  const settleJob = (view: OptimizationJob) => {
    stopPolling();
    setActiveJob(view);
    if (String(view.status || '').toLowerCase() === 'completed') {
      toast.success(`优化「${view.name || view.id}」已完成`);
      setTrialPage(1);
      setTrialFold('');
      void loadTrials(view.id);
    } else if (String(view.status || '').toLowerCase() === 'failed') {
      toast.error(view.error || `优化「${view.name || view.id}」运行失败`);
    }
    void loadJobs();
  };

  const pollOnce = async () => {
    const id = jobIdRef.current;
    if (!id || pollBusyRef.current) return;
    pollBusyRef.current = true;
    try {
      const view = await optimization(id);
      if (id !== jobIdRef.current) return;
      setActiveJob(view);
      if (isTerminal(view.status)) settleJob(view);
    } catch (cause) {
      stopPolling();
      setError(cause instanceof Error ? cause.message : '优化任务进度读取失败。');
    } finally {
      pollBusyRef.current = false;
    }
  };

  const startPolling = (id: string) => {
    stopPolling();
    jobIdRef.current = id;
    pollTimerRef.current = window.setInterval(() => void pollOnce(), 2000);
  };

  const attachJob = (job: OptimizationJob) => {
    setActiveJob(job);
    jobIdRef.current = job.id;
    setTab('result');
    if (isTerminal(job.status)) {
      stopPolling();
      if (String(job.status || '').toLowerCase() === 'completed') {
        setTrialPage(1);
        setTrialFold('');
        void loadTrials(job.id);
      }
    } else {
      startPolling(job.id);
    }
  };

  const openJob = async (job: OptimizationJob) => {
    setError('');
    try {
      const view = await optimization(job.id);
      attachJob(view);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '优化任务详情读取失败。');
    }
  };

  /* ---------- 参数空间统计 ---------- */
  const fieldMap = useMemo(() => {
    const map = new Map<string, OptimizationParamField>();
    (schema?.fields || []).forEach((field) => map.set(field.name, field));
    return map;
  }, [schema]);

  const groups = useMemo(() => {
    if (!schema) return [] as Array<{ group: string; fields: OptimizationParamField[] }>;
    const order = Array.isArray(schema.groups) && schema.groups.length > 0
      ? schema.groups
      : Array.from(new Set((schema.fields || []).map((field) => field.group)));
    const grouped = new Map<string, OptimizationParamField[]>();
    order.forEach((group) => grouped.set(group, []));
    (schema.fields || []).forEach((field) => {
      const key = field.group || '其他';
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key)!.push(field);
    });
    return Array.from(grouped.entries())
      .filter(([, fields]) => fields.length > 0)
      .map(([group, fields]) => ({ group, fields }));
  }, [schema]);

  const spaceStats = useMemo(() => {
    const issues: string[] = [];
    let combos = 1;
    let selected = 0;
    const space: ParamSpace = {};
    Object.entries(drafts).forEach(([nameKey, draft]) => {
      if (!draft.checked) return;
      const field = fieldMap.get(nameKey);
      if (!field) return;
      selected += 1;
      const result = buildFieldSpec(field, draft);
      if (result.issue) issues.push(result.issue);
      if (result.spec) space[nameKey] = result.spec;
      combos *= Math.max(result.count, 0);
    });
    if (selected === 0) combos = 0;
    return { combos, selected, issues, space };
  }, [drafts, fieldMap]);

  const labelOf = (fieldName: string): string => fieldMap.get(fieldName)?.label || fieldName;

  /* ---------- 提交 ---------- */
  const submit = async () => {
    setError('');
    if (spaceStats.selected === 0) { setError('请至少勾选一个要优化的参数。'); return; }
    if (spaceStats.issues.length > 0) { setError(spaceStats.issues[0]); return; }
    if (spaceStats.combos <= 0) { setError('参数空间为空，请检查取值设置。'); return; }
    const initialCash = Number(cashText);
    if (!Number.isFinite(initialCash) || initialCash <= 0) { setError('初始资金必须大于 0。'); return; }
    if (startDate && endDate && endDate <= startDate) { setError('结束日期必须晚于开始日期。'); return; }

    const methodConfig: MethodConfig = {};
    if (method === 'grid') {
      methodConfig.max_trials = Math.min(spaceStats.combos, 100000);
    } else {
      const maxTrials = Number.parseInt(maxTrialsText, 10);
      if (!Number.isFinite(maxTrials) || maxTrials <= 0) { setError('最大试验次数必须为正整数。'); return; }
      methodConfig.max_trials = maxTrials;
    }
    if (seedText.trim() !== '') {
      const seed = Number.parseInt(seedText, 10);
      if (!Number.isFinite(seed)) { setError('随机种子必须为整数。'); return; }
      methodConfig.seed = seed;
    }
    if (method === 'holdout' && splitDate) {
      methodConfig.split_date = splitDate;
    }
    if (method === 'walk_forward') {
      const trainDays = Number.parseInt(trainDaysText, 10);
      const testDays = Number.parseInt(testDaysText, 10);
      if (!Number.isFinite(trainDays) || trainDays <= 0) { setError('训练窗口天数必须为正整数。'); return; }
      if (!Number.isFinite(testDays) || testDays <= 0) { setError('测试窗口天数必须为正整数。'); return; }
      methodConfig.train_days = trainDays;
      methodConfig.test_days = testDays;
      methodConfig.window = windowMode;
      if (foldsText.trim() !== '') {
        const folds = Number.parseInt(foldsText, 10);
        if (!Number.isFinite(folds) || folds <= 0) { setError('折数必须为正整数。'); return; }
        methodConfig.folds = folds;
      }
    }

    const payload: OptimizationCreateRequest = {
      name: name.trim() || `${METHOD_LABEL[method]}优化`,
      method,
      score,
      base: {
        mode: 'funnel',
        initial_cash: initialCash,
        ...(startDate ? { start_date: startDate } : {}),
        ...(endDate ? { end_date: endDate } : {}),
        config: stripFeeFields(strategyConfig),
        fees,
        screener,
        symbols: [],
        boards: [],
        index_gate: 'auto',
        first_day_entry: false,
      },
      param_space: spaceStats.space,
      method_config: methodConfig,
    };

    setSubmitting(true);
    try {
      const job = await createOptimization(payload);
      toast.success('优化任务已创建，正在后台运行');
      attachJob(job);
      void loadJobs(1, jobsPageSize);
      setJobsPage(1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '优化任务创建失败。');
    } finally {
      setSubmitting(false);
    }
  };

  /* ---------- 列表操作 ---------- */
  const handleCancel = async (job: OptimizationJob) => {
    setCancellingId(job.id);
    setError('');
    try {
      const view = await cancelOptimization(job.id);
      toast.success('已请求取消优化任务');
      if (activeJob?.id === job.id) attachJob(view);
      void loadJobs();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '取消优化任务失败。');
    } finally {
      setCancellingId(null);
    }
  };

  const handleDelete = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    setError('');
    try {
      await deleteOptimization(pendingDelete.id);
      toast.success('优化任务已删除');
      if (activeJob?.id === pendingDelete.id) {
        stopPolling();
        jobIdRef.current = null;
        setActiveJob(null);
        setTrials([]);
      }
      setPendingDelete(null);
      void loadJobs();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '删除优化任务失败。');
    } finally {
      setDeleting(false);
    }
  };

  const handleExport = async (job: OptimizationJob, format: 'csv' | 'json') => {
    setExportingId(`${job.id}:${format}`);
    setError('');
    try {
      await exportOptimization(job.id, format);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '导出优化结果失败。');
    } finally {
      setExportingId(null);
    }
  };

  /* ---------- 试验表格（本地排序 / 过滤 / 分页） ---------- */
  const foldOptions = useMemo(() => {
    const values = Array.from(new Set(trials.map((trial) => trial.fold_index))).sort((a, b) => a - b);
    return values.map((value) => ({ value: String(value), label: `Fold ${value}` }));
  }, [trials]);

  const sortedTrials = useMemo(() => {
    const filtered = trialFold === ''
      ? trials
      : trials.filter((trial) => String(trial.fold_index) === trialFold);
    const list = [...filtered];
    list.sort((a, b) => {
      const dir = trialSort.dir === 'asc' ? 1 : -1;
      if (trialSort.key === 'score') {
        const av = typeof a.score === 'number' ? a.score : -Infinity;
        const bv = typeof b.score === 'number' ? b.score : -Infinity;
        return (av - bv) * dir;
      }
      if (trialSort.key === 'fold_index') return (a.fold_index - b.fold_index) * dir || (a.trial_index - b.trial_index);
      return (a.trial_index - b.trial_index) * dir;
    });
    return list;
  }, [trials, trialFold, trialSort]);

  const trialTotalPages = Math.max(1, Math.ceil(sortedTrials.length / trialPageSize));
  const currentTrialPage = Math.min(trialPage, trialTotalPages);
  const pagedTrials = sortedTrials.slice((currentTrialPage - 1) * trialPageSize, currentTrialPage * trialPageSize);

  const toggleTrialSort = (key: 'score' | 'trial_index' | 'fold_index') => {
    setTrialSort((prev) => (prev.key === key ? { key, dir: prev.dir === 'asc' ? 'desc' : 'asc' } : { key, dir: key === 'trial_index' || key === 'fold_index' ? 'asc' : 'desc' }));
    setTrialPage(1);
  };

  const summary = activeJob?.summary ?? null;
  const verdictKey = String(summary?.verdict || 'unknown').toLowerCase();
  const verdict = VERDICT_META[verdictKey] ?? VERDICT_META.unknown;
  const activeRunning = isRunning(activeJob?.status);
  const progressValue = Math.max(0, Math.min(100, Number(activeJob?.progress) || 0));

  return (
    <div className="animate-[page-in_.22s_ease-out]">
      <PageHeader
        eyebrow="OPTIMIZATION"
        title="参数优化"
        description="在参数空间内自动搜索策略参数，并用样本外检验、DSR、PBO、邻域稳定性与滚动前向验证评估过拟合风险。"
        actions={
          <>
            <Button variant="outline" size="sm" onClick={() => { void loadInitial(); if (tab === 'jobs') void loadJobs(); }} disabled={loading}>
              <RefreshCw className={loading ? 'animate-spin' : ''} />刷新
            </Button>
            <Button size="sm" onClick={() => setTab('new')}>
              <Play />新建任务
            </Button>
          </>
        }
      />

      <div className="mb-3 flex flex-wrap items-center gap-3">
        <Segmented
          options={[
            { value: 'new', label: '新建任务' },
            { value: 'jobs', label: '任务列表' },
            { value: 'result', label: '结果视图' },
          ]}
          value={tab}
          onChange={(value) => setTab(value as TabKey)}
          ariaLabel="参数优化视图"
        />
        {activeJob && (
          <span className="text-[11px] text-muted-foreground">
            当前任务：<strong className="text-foreground">{activeJob.name || activeJob.id}</strong>
            <Badge tone={statusTone(activeJob.status)} className="ml-2">{STATUS_LABEL[String(activeJob.status || '').toLowerCase()] || statusLabel(activeJob.status)}</Badge>
          </span>
        )}
      </div>

      {error && <ErrorBanner message={error} onClose={() => setError('')} />}

      {/* ================= 新建任务 ================= */}
      {tab === 'new' && (
        loading && !schema ? (
          <Loading label="正在读取可优化参数元数据" />
        ) : (
          <div className="flex flex-col gap-3">
            <Panel title="任务与方法" description="命名任务，选择优化方法、评分口径与回测区间。">
              <FormGrid>
                <Field label="任务名称" wide>
                  <Input value={name} onChange={(event) => setName(event.target.value)} placeholder={`例如：${METHOD_LABEL[method]}参数扫描`} maxLength={80} />
                </Field>
                <Field label="初始资金（元）">
                  <Input value={cashText} inputMode="numeric" onChange={(event) => setCashText(event.target.value)} />
                </Field>
                <Field label="开始日期">
                  <Input type="date" value={startDate} onChange={(event) => setStartDate(event.target.value)} />
                </Field>
                <Field label="结束日期">
                  <Input type="date" value={endDate} onChange={(event) => setEndDate(event.target.value)} />
                </Field>
                <Field label="评分指标">
                  <SelectField
                    value={score}
                    onValueChange={(value) => setScore(value as OptimizationScore)}
                    options={SCORE_OPTIONS}
                    ariaLabel="评分指标"
                  />
                </Field>
              </FormGrid>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <span className="text-xs font-medium text-muted-foreground">优化方法</span>
                <Segmented
                  options={METHOD_OPTIONS}
                  value={method}
                  onChange={(value) => setMethod(value as OptimizationMethod)}
                  ariaLabel="优化方法"
                />
                <span className="text-[11px] text-muted-foreground">{METHOD_DESC[method]}</span>
              </div>
            </Panel>

            <Panel title="方法配置" description="不同方法使用不同字段；留空的可选项由后端自动派生。">
              <FormGrid>
                {method !== 'grid' && (
                  <Field label="最大试验次数" hint="random / holdout / walk_forward 的采样上限">
                    <Input value={maxTrialsText} inputMode="numeric" onChange={(event) => setMaxTrialsText(event.target.value)} />
                  </Field>
                )}
                <Field label="随机种子" hint="固定后可复现同一组采样">
                  <Input value={seedText} inputMode="numeric" onChange={(event) => setSeedText(event.target.value)} />
                </Field>
                {method === 'holdout' && (
                  <Field label="切分日期" hint="样本内结束 / 样本外开始（留空 = 后端自动按比例切）">
                    <Input type="date" value={splitDate} onChange={(event) => setSplitDate(event.target.value)} />
                  </Field>
                )}
                {method === 'walk_forward' && (
                  <>
                    <Field label="训练窗口（交易日）">
                      <Input value={trainDaysText} inputMode="numeric" onChange={(event) => setTrainDaysText(event.target.value)} />
                    </Field>
                    <Field label="测试窗口（交易日）">
                      <Input value={testDaysText} inputMode="numeric" onChange={(event) => setTestDaysText(event.target.value)} />
                    </Field>
                    <Field label="窗口模式">
                      <SelectField
                        value={windowMode}
                        onValueChange={(value) => setWindowMode(value === 'expanding' ? 'expanding' : 'rolling')}
                        options={[{ value: 'rolling', label: 'rolling（滚动）' }, { value: 'expanding', label: 'expanding（扩展）' }]}
                        ariaLabel="窗口模式"
                      />
                    </Field>
                    <Field label="折数" hint="留空 = 后端按区间自动划分">
                      <Input value={foldsText} inputMode="numeric" onChange={(event) => setFoldsText(event.target.value)} />
                    </Field>
                  </>
                )}
              </FormGrid>
              {method === 'grid' && (
                <p className="mt-2 text-[11px] text-muted-foreground">
                  网格搜索会穷举参数空间的全部组合，试验次数由下方参数空间自动决定。
                </p>
              )}
            </Panel>

            <Panel title="参数空间" description="勾选要优化的参数：枚举取值（逗号分隔）或设置 range + step 等距网格。">
              {groups.length === 0 && (
                <EmptyState compact title="暂无可优化参数" description="后端 param-schema 未返回任何字段，请确认优化模块已启用。" />
              )}
              {groups.map(({ group, fields }) => {
                const selectedInGroup = fields.filter((field) => drafts[field.name]?.checked).length;
                return (
                  <div key={group} className="mb-2.5 rounded-lg border bg-card p-2.5">
                    <div className="mb-2 flex items-center gap-2">
                      <strong className="text-[13px] text-foreground">{group}</strong>
                      <Badge tone="neutral">{fields.length} 项</Badge>
                      {selectedInGroup > 0 && <Badge tone="indigo">已选 {selectedInGroup}</Badge>}
                    </div>
                    <div className="flex flex-col gap-1.5">
                      {fields.map((field) => (
                        <ParamEditorRow
                          key={field.name}
                          field={field}
                          draft={drafts[field.name] || makeFieldDraft(field)}
                          disabled={submitting}
                          onChange={(patch) => setDrafts((prev) => ({
                            ...prev,
                            [field.name]: { ...(prev[field.name] || makeFieldDraft(field)), ...patch },
                          }))}
                        />
                      ))}
                    </div>
                  </div>
                );
              })}
            </Panel>

            <div className="sticky bottom-0 z-10 flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-background/95 px-3.5 py-2.5 shadow-sm backdrop-blur">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                <span>已选参数 <strong className="font-mono text-foreground">{spaceStats.selected}</strong> 个</span>
                <span>
                  预计组合数{' '}
                  <strong className="font-mono text-foreground">
                    {spaceStats.selected === 0 ? '—' : spaceStats.combos > 1e9 ? '> 10 亿' : integer(spaceStats.combos)}
                  </strong>
                </span>
                {spaceStats.issues.length > 0 && (
                  <span className="flex items-center gap-1 text-destructive"><AlertTriangle className="size-3.5" />{spaceStats.issues[0]}</span>
                )}
              </div>
              <Button onClick={() => void submit()} disabled={submitting || spaceStats.selected === 0 || spaceStats.combos <= 0 || spaceStats.issues.length > 0}>
                {submitting ? <Loader2 className="animate-spin" /> : <Play />}
                创建优化任务
              </Button>
            </div>
          </div>
        )
      )}

      {/* ================= 任务列表 ================= */}
      {tab === 'jobs' && (
        <Panel
          title="优化任务列表"
          description="所有参数优化任务；运行中可取消，完成后可查看结果或导出 CSV / JSON。"
          action={
            <Button variant="outline" size="sm" onClick={() => void loadJobs()} disabled={jobsLoading}>
              <RefreshCw className={jobsLoading ? 'animate-spin' : ''} />刷新列表
            </Button>
          }
          flush
        >
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>名称</TableHead>
                  <TableHead>方法</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="w-[160px]">进度</TableHead>
                  <TableHead>最佳得分</TableHead>
                  <TableHead>稳健性</TableHead>
                  <TableHead>创建时间</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {jobsLoading && !jobsData && (
                  <TableEmpty colSpan={8} message="正在读取优化任务列表…" />
                )}
                {!jobsLoading && (jobsData?.items.length ?? 0) === 0 && (
                  <TableEmpty
                    colSpan={8}
                    message="还没有优化任务"
                    action={<Button size="sm" onClick={() => setTab('new')}><Play />新建任务</Button>}
                  />
                )}
                {(jobsData?.items || []).map((job) => {
                  const jobVerdict = VERDICT_META[String(job.summary?.verdict || 'unknown').toLowerCase()] ?? VERDICT_META.unknown;
                  const jobRunning = isRunning(job.status);
                  const bestScore = job.summary?.best?.score;
                  return (
                    <TableRow key={job.id}>
                      <TableCell>
                        <div className="flex min-w-0 flex-col">
                          <strong className="truncate text-[13px] font-medium text-foreground">{job.name || '未命名任务'}</strong>
                          <code className="truncate font-mono text-[10px] text-muted-foreground">{job.id}</code>
                        </div>
                      </TableCell>
                      <TableCell>{METHOD_LABEL[String(job.method || '').toLowerCase()] || job.method || '—'}</TableCell>
                      <TableCell>
                        <Badge tone={statusTone(job.status)}>{STATUS_LABEL[String(job.status || '').toLowerCase()] || statusLabel(job.status)}</Badge>
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-1">
                          <Progress value={Math.max(0, Math.min(100, Number(job.progress) || 0))} />
                          <span className="font-mono text-[10px] text-muted-foreground">{fmtNum(Number(job.progress) || 0, 1)}%</span>
                        </div>
                      </TableCell>
                      <TableCell className="font-mono text-[12px]">
                        {typeof bestScore === 'number' ? fmtNum(bestScore, 4) : '—'}
                      </TableCell>
                      <TableCell>
                        {job.summary ? <Badge tone={jobVerdict.tone}>{jobVerdict.label}</Badge> : <span className="text-muted-foreground">—</span>}
                      </TableCell>
                      <TableCell className="text-[11px] text-muted-foreground">{dateTime(job.created_at)}</TableCell>
                      <TableCell>
                        <div className="flex flex-wrap items-center justify-end gap-1.5">
                          <Button variant="outline" size="sm" onClick={() => void openJob(job)}>查看</Button>
                          {jobRunning && (
                            <Button
                              variant="outline"
                              size="sm"
                              onClick={() => void handleCancel(job)}
                              disabled={cancellingId === job.id}
                            >
                              {cancellingId === job.id ? <Loader2 className="animate-spin" /> : <Square />}取消
                            </Button>
                          )}
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => void handleExport(job, 'csv')}
                            disabled={exportingId === `${job.id}:csv`}
                          >
                            {exportingId === `${job.id}:csv` ? <Loader2 className="animate-spin" /> : <Download />}CSV
                          </Button>
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => void handleExport(job, 'json')}
                            disabled={exportingId === `${job.id}:json`}
                          >
                            {exportingId === `${job.id}:json` ? <Loader2 className="animate-spin" /> : <Download />}JSON
                          </Button>
                          <Button variant="outline" size="sm" onClick={() => setPendingDelete(job)}>
                            <Trash2 />删除
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
          {jobsData && (
            <div className="px-3.5 pb-3.5">
              <PaginationBar
                page={jobsData.page}
                pageSize={jobsData.page_size}
                total={jobsData.total}
                totalPages={jobsData.total_pages}
                onPageChange={(page) => setJobsPage(page)}
                onPageSizeChange={(size) => { setJobsPageSize(size); setJobsPage(1); }}
                disabled={jobsLoading}
              />
            </div>
          )}
        </Panel>
      )}

      {/* ================= 结果视图 ================= */}
      {tab === 'result' && (
        !activeJob ? (
          <EmptyState
            icon={<FlaskConical className="size-6" />}
            title="尚未选择优化任务"
            description="在「新建任务」提交优化，或在「任务列表」中点击「查看」打开已有任务的结果。"
            action={<Button size="sm" onClick={() => setTab('jobs')}>查看任务列表</Button>}
          />
        ) : (
          <div className="flex flex-col gap-3">
            <Panel
              title={activeJob.name || '优化任务'}
              description={`${METHOD_LABEL[String(activeJob.method || '').toLowerCase()] || activeJob.method} · ${SCORE_LABEL[String(summary?.score || '').toLowerCase()] || summary?.score || '—'} · 创建于 ${dateTime(activeJob.created_at)}`}
              action={
                <div className="flex flex-wrap items-center gap-1.5">
                  <Badge tone={statusTone(activeJob.status)}>{STATUS_LABEL[String(activeJob.status || '').toLowerCase()] || statusLabel(activeJob.status)}</Badge>
                  {activeRunning && (
                    <Button variant="outline" size="sm" onClick={() => void handleCancel(activeJob)} disabled={cancellingId === activeJob.id}>
                      {cancellingId === activeJob.id ? <Loader2 className="animate-spin" /> : <Square />}取消
                    </Button>
                  )}
                  {!activeRunning && (
                    <>
                      <Button variant="outline" size="sm" onClick={() => void handleExport(activeJob, 'csv')} disabled={exportingId === `${activeJob.id}:csv`}>
                        {exportingId === `${activeJob.id}:csv` ? <Loader2 className="animate-spin" /> : <Download />}CSV
                      </Button>
                      <Button variant="outline" size="sm" onClick={() => void handleExport(activeJob, 'json')} disabled={exportingId === `${activeJob.id}:json`}>
                        {exportingId === `${activeJob.id}:json` ? <Loader2 className="animate-spin" /> : <Download />}JSON
                      </Button>
                    </>
                  )}
                </div>
              }
            >
              {activeRunning && (
                <div className="flex flex-col gap-2">
                  <Progress value={progressValue} />
                  <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
                    <span className="flex items-center gap-1.5"><Loader2 className="size-3.5 animate-spin" />任务运行中，每 2 秒刷新进度…</span>
                    <span>进度 <strong className="font-mono text-foreground">{fmtNum(progressValue, 1)}%</strong></span>
                    {activeJob.cursor !== null && activeJob.cursor !== undefined && (
                      <span>游标 <strong className="font-mono text-foreground">{String(activeJob.cursor)}</strong></span>
                    )}
                  </div>
                </div>
              )}
              {String(activeJob.status || '').toLowerCase() === 'failed' && (
                <ErrorBanner message={activeJob.error || '优化任务运行失败。'} />
              )}
              {String(activeJob.status || '').toLowerCase() === 'cancelled' && (
                <p className="text-xs text-muted-foreground">任务已取消，已有部分结果（若有）仍可在下方查看或导出。</p>
              )}
              {!activeRunning && activeJob.status && String(activeJob.status).toLowerCase() === 'completed' && !summary && (
                <Loading label="正在读取优化汇总" />
              )}
            </Panel>

            {summary && (
              <>
                {/* 汇总卡片 */}
                <Panel title="稳健性判定与汇总" description="样本内 / 样本外对比 + 多重检验校正（DSR）与过拟合概率（PBO）。">
                  <div className={cn('mb-2.5 flex flex-col gap-2 rounded-lg border p-3', verdict.box)}>
                    <div className="flex flex-wrap items-center gap-2">
                      <ShieldCheck className="size-4 text-muted-foreground" />
                      <Badge tone={verdict.tone}>{verdict.label}</Badge>
                      <strong className="text-[13px] text-foreground">{verdict.desc}</strong>
                      <span className="ml-auto text-[11px] text-muted-foreground">
                        方法 {METHOD_LABEL[String(summary.method || '').toLowerCase()] || summary.method} · 评分 {SCORE_LABEL[String(summary.score || '').toLowerCase()] || summary.score} · 试验 {integer(summary.n_trials)}
                      </span>
                    </div>
                    {Array.isArray(summary.verdict_reasons) && summary.verdict_reasons.length > 0 && (
                      <ul className="list-inside list-disc space-y-0.5 text-[12px] leading-5 text-muted-foreground">
                        {summary.verdict_reasons.map((reason, index) => <li key={index}>{reason}</li>)}
                      </ul>
                    )}
                  </div>

                  <MetricGrid columns={4}>
                    <Metric
                      label="最佳得分"
                      value={fmtNum(summary.best?.score, 4)}
                      sub={`trial #${summary.best?.trial_index ?? '—'}`}
                    />
                    <Metric label="样本内 Sharpe" value={fmtNum(summary.is_oos?.is_sharpe, 4)} sub="IS" />
                    <Metric
                      label="样本外 Sharpe"
                      value={fmtNum(summary.is_oos?.oos_sharpe, 4)}
                      sub="OOS"
                      tone={typeof summary.is_oos?.oos_sharpe === 'number' && summary.is_oos.oos_sharpe > 0 ? 'positive' : ''}
                    />
                    <Metric
                      label="OOS/IS 保留率"
                      value={fmtPct(summary.is_oos?.decay, 2)}
                      sub={summary.is_oos?.decay === undefined || summary.is_oos?.decay === null ? '—' : `OOS/IS（1.0 = 无衰减）= ${fmtNum(summary.is_oos.decay, 4)}`}
                    />
                    <Metric label="DSR 赤字夏普" value={fmtNum(summary.dsr, 4)} sub="多重检验校正后显著" />
                    <Metric
                      label="PBO 过拟合概率"
                      value={typeof summary.pbo === 'number' ? (Math.abs(summary.pbo) <= 1 ? fmtPct(summary.pbo, 1) : fmtNum(summary.pbo, 4)) : '—'}
                      sub="越低越好"
                      tone={typeof summary.pbo === 'number' && summary.pbo > 0.5 ? 'negative' : ''}
                    />
                    <Metric label="邻域均值比" value={fmtNum(summary.stability?.neighbor_mean_ratio, 3)} sub="最佳点邻域均值 / 最佳得分" />
                    <Metric
                      label="平台性 / 边际"
                      value={`${fmtAny(summary.stability?.plateau)} / ${summary.stability?.marginal ? `${Object.keys(summary.stability.marginal).length} 参数` : '—'}`}
                      sub="plateau / marginal"
                    />
                  </MetricGrid>

                  <div className="flex flex-col gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[12px] font-medium text-muted-foreground">最佳参数</span>
                      {Object.entries(summary.best?.params || {}).length === 0 && <span className="text-[12px] text-muted-foreground">—</span>}
                      {Object.entries(summary.best?.params || {}).map(([key, value]) => (
                        <Badge key={key} tone="indigo" title={key}>
                          {labelOf(key)} = <span className="font-mono">{fmtParamValue(value)}</span>
                        </Badge>
                      ))}
                    </div>
                    {summary.best?.metrics && (
                      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                        <span>夏普 <strong className="font-mono text-foreground">{fmtNum(summary.best.metrics.sharpe_ratio, 3)}</strong></span>
                        <span>Calmar <strong className="font-mono text-foreground">{fmtNum(summary.best.metrics.calmar_ratio, 3)}</strong></span>
                        <span>年化 <strong className="font-mono text-foreground">{fmtPct(summary.best.metrics.annualized_return)}</strong></span>
                        <span>总收益 <strong className="font-mono text-foreground">{fmtPct(summary.best.metrics.total_return)}</strong></span>
                        <span>最大回撤 <strong className="font-mono text-foreground">{fmtPct(summary.best.metrics.max_drawdown)}</strong></span>
                        <span>胜率 <strong className="font-mono text-foreground">{fmtPct(summary.best.metrics.win_rate)}</strong></span>
                      </div>
                    )}
                  </div>
                </Panel>

                {/* walk-forward 逐 fold 表 + OOS 曲线 */}
                {(Array.isArray(summary.folds) && summary.folds.length > 0) || (summary.oos_equity && summary.oos_equity.length > 0) ? (
                  <Panel title="前向验证（逐 fold）" description="每个 fold 的训练 / 测试区间、样本内外得分与 OOS 净值曲线。">
                    <div className="mb-3">
                      <OosCurve summary={summary} />
                    </div>
                    {Array.isArray(summary.folds) && summary.folds.length > 0 && (
                      <div className="overflow-x-auto rounded-lg border">
                        <Table>
                          <TableHeader>
                            <TableRow>
                              <TableHead>Fold</TableHead>
                              <TableHead>训练区间</TableHead>
                              <TableHead>测试区间</TableHead>
                              <TableHead>IS 得分</TableHead>
                              <TableHead>OOS 得分</TableHead>
                              <TableHead>OOS/IS</TableHead>
                              <TableHead>最佳参数</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {summary.folds.map((fold) => {
                              const decay = typeof fold.is_score === 'number' && typeof fold.oos_score === 'number' && fold.is_score !== 0
                                ? fold.oos_score / fold.is_score
                                : null;
                              return (
                                <TableRow key={fold.fold}>
                                  <TableCell className="font-mono">{fold.fold}</TableCell>
                                  <TableCell className="font-mono text-[11px]">{shortDate(fold.train?.[0])} ~ {shortDate(fold.train?.[1])}</TableCell>
                                  <TableCell className="font-mono text-[11px]">{shortDate(fold.test?.[0])} ~ {shortDate(fold.test?.[1])}</TableCell>
                                  <TableCell className="font-mono">{fmtNum(fold.is_score, 4)}</TableCell>
                                  <TableCell className={cn('font-mono', typeof fold.oos_score === 'number' && fold.oos_score >= 0 ? 'text-destructive' : 'text-success')}>
                                    {fmtNum(fold.oos_score, 4)}
                                  </TableCell>
                                  <TableCell className="font-mono">{decay === null ? '—' : fmtNum(decay, 4)}</TableCell>
                                  <TableCell>
                                    <div className="flex flex-wrap gap-1">
                                      {Object.entries(fold.best_params || {}).map(([key, value]) => (
                                        <Badge key={key} tone="neutral" title={key}>
                                          {labelOf(key)} = <span className="font-mono">{fmtParamValue(value)}</span>
                                        </Badge>
                                      ))}
                                    </div>
                                  </TableCell>
                                </TableRow>
                              );
                            })}
                          </TableBody>
                        </Table>
                      </div>
                    )}
                  </Panel>
                ) : null}

                {/* 敏感性热力图 */}
                <Panel title="敏感性热力图" description="任选两个数值参数，按参数组合聚合试验得分（平均），观察参数平台与孤峰。">
                  {trialsLoading && trials.length === 0 ? (
                    <Loading label="正在读取试验记录" />
                  ) : (
                    <SensitivityHeatmap trials={trials} labelOf={labelOf} />
                  )}
                </Panel>

                {/* 试验表格 */}
                <Panel
                  title="试验明细"
                  description={`共 ${integer(sortedTrials.length)} 条${trialFold !== '' ? `（Fold ${trialFold}）` : ''}；点击表头可排序，分页见下方。`}
                  action={
                    foldOptions.length > 0 ? (
                      <SelectField
                        value={trialFold || '__all__'}
                        onValueChange={(value) => { setTrialFold(value === '__all__' ? '' : value); setTrialPage(1); }}
                        options={[{ value: '__all__', label: '全部 Fold' }, ...foldOptions]}
                        ariaLabel="按 Fold 过滤"
                        className="w-[140px]"
                      />
                    ) : undefined
                  }
                  flush
                >
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>
                            <button type="button" className="inline-flex items-center gap-1 hover:text-foreground" onClick={() => toggleTrialSort('trial_index')}>
                              Trial <ArrowDownUp className="size-3" />
                            </button>
                          </TableHead>
                          <TableHead>
                            <button type="button" className="inline-flex items-center gap-1 hover:text-foreground" onClick={() => toggleTrialSort('fold_index')}>
                              Fold <ArrowDownUp className="size-3" />
                            </button>
                          </TableHead>
                          <TableHead>
                            <button type="button" className="inline-flex items-center gap-1 hover:text-foreground" onClick={() => toggleTrialSort('score')}>
                              得分 <ArrowDownUp className="size-3" />
                            </button>
                          </TableHead>
                          <TableHead>夏普</TableHead>
                          <TableHead>Calmar</TableHead>
                          <TableHead>年化</TableHead>
                          <TableHead>最大回撤</TableHead>
                          <TableHead>参数</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {trialsLoading && trials.length === 0 && <TableEmpty colSpan={8} message="正在读取试验记录…" />}
                        {!trialsLoading && sortedTrials.length === 0 && <TableEmpty colSpan={8} message="暂无试验记录" />}
                        {pagedTrials.map((trial) => (
                          <TableRow key={String(trial.id)}>
                            <TableCell className="font-mono">{trial.trial_index}</TableCell>
                            <TableCell className="font-mono">{trial.fold_index}</TableCell>
                            <TableCell className={cn('font-mono', typeof trial.score === 'number' && trial.score >= 0 ? 'text-destructive' : 'text-success')}>
                              {fmtNum(trial.score, 4)}
                            </TableCell>
                            <TableCell className="font-mono">{fmtNum(trial.metrics?.sharpe_ratio, 3)}</TableCell>
                            <TableCell className="font-mono">{fmtNum(trial.metrics?.calmar_ratio, 3)}</TableCell>
                            <TableCell className="font-mono">{fmtPct(trial.metrics?.annualized_return)}</TableCell>
                            <TableCell className="font-mono">{fmtPct(trial.metrics?.max_drawdown)}</TableCell>
                            <TableCell>
                              <div className="flex flex-wrap gap-1">
                                {Object.entries(trial.params || {}).map(([key, value]) => (
                                  <Badge key={key} tone="neutral" title={key}>
                                    {labelOf(key)} = <span className="font-mono">{fmtParamValue(value)}</span>
                                  </Badge>
                                ))}
                              </div>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                  {sortedTrials.length > 0 && (
                    <div className="px-3.5 pb-3.5">
                      <PaginationBar
                        page={currentTrialPage}
                        pageSize={trialPageSize}
                        total={sortedTrials.length}
                        totalPages={trialTotalPages}
                        onPageChange={setTrialPage}
                        onPageSizeChange={(size) => { setTrialPageSize(size); setTrialPage(1); }}
                        disabled={trialsLoading}
                      />
                    </div>
                  )}
                </Panel>
              </>
            )}
          </div>
        )
      )}

      <ConfirmDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => { if (!open) setPendingDelete(null); }}
        title="删除优化任务"
        description={<>将删除任务「{pendingDelete?.name || pendingDelete?.id}」及其全部试验记录，删除后不可恢复。运行中的任务请先取消。</>}
        confirmLabel="删除"
        destructive
        busy={deleting}
        onConfirm={() => void handleDelete()}
      />
    </div>
  );
}

/** 从策略配置反推界面费率（万分之），兜底用。 */
function strategyToFees(config: Partial<StrategyConfig>): FeeConfig {
  const toWan = (value: number | undefined, fallback: number) =>
    (value === undefined ? fallback : Math.round(value * 10000 * 1_000_000) / 1_000_000);
  return {
    commission_rate: toWan(config.commission_rate, defaultFeeConfig.commission_rate),
    min_commission: config.min_commission ?? defaultFeeConfig.min_commission,
    stamp_tax_rate: toWan(config.stamp_tax_rate, defaultFeeConfig.stamp_tax_rate),
    handling_fee_rate: toWan(config.handling_fee_rate, defaultFeeConfig.handling_fee_rate),
    regulatory_fee_rate: toWan(config.regulatory_fee_rate, defaultFeeConfig.regulatory_fee_rate),
    transfer_fee_rate: toWan(config.transfer_fee_rate, defaultFeeConfig.transfer_fee_rate),
  };
}
