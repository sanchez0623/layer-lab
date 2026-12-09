import type { ReactNode } from 'react';
import { CalendarDays, Info, ShieldAlert, Sparkles } from 'lucide-react';
import { Field, FormGrid, SelectField } from './Ui';
import { ManualSymbolField, SymbolProfileEcho } from './ManualSymbolField';
import { Input } from '@/components/ui/input';
import { NumberInput } from '@/components/ui/number-input';
import { cn } from '@/lib/utils';
import type { BacktestIndexGate, SymbolProfile } from '../types';

/**
 * 手工选股 quick-start 卡（A+C 排版的手工模式首屏）：
 * 实验名 → 代码（自动回显名称/板块/数据区间）→ 起止日期 → 初始资金 → 回测配置 → 大盘门。
 *
 * 日期沿用原生 input type=date + CalendarDays 叠放，min/max 绑定个股日线首末日；
 * profile 就绪且日期为空时由页面自动填入（end=min(last_date, today)、start=end 前推 3 年）。
 */
export default function ManualSymbolCard({
  name, onNameChange, symbolCode, onSymbolChange,
  profile, profileLoading, profileError, onRetryProfile,
  startDate, endDate, onStartDateChange, onEndDateChange, datesAutoFilled = false,
  initialCash, onInitialCashChange,
  configPicker, configHint,
  indexGate, onIndexGateChange,
  disabled = false,
}: {
  name: string;
  onNameChange: (value: string) => void;
  symbolCode: string;
  onSymbolChange: (value: string) => void;
  profile: SymbolProfile | null;
  profileLoading: boolean;
  profileError: string;
  /** 资料校验失败时的重试（重新拉取当前代码的档案）。 */
  onRetryProfile?: () => void;
  startDate: string;
  endDate: string;
  onStartDateChange: (value: string) => void;
  onEndDateChange: (value: string) => void;
  /** 日期是否由个股数据区间自动填入（提示用，用户手改后置 false）。 */
  datesAutoFilled?: boolean;
  initialCash: number;
  onInitialCashChange: (value: number) => void;
  /** 回测配置选择器（BacktestConfigPicker）由页面注入，本卡只负责布局。 */
  configPicker: ReactNode;
  /** 配置选择器下方的 dirty / 保存状态提示。 */
  configHint?: ReactNode;
  indexGate: BacktestIndexGate;
  onIndexGateChange: (value: BacktestIndexGate) => void;
  disabled?: boolean;
}) {
  const firstDate = profile?.first_date || undefined;
  const lastDate = profile?.last_date || undefined;
  // 区间内 0 根日线：后端 profile 会同时给 backtestable=false + 中文 reasons，这里提前在日期下提示。
  const rangeHint = profile && startDate && endDate && profile.range && profile.range.bar_count === 0
    ? '所选区间内没有该标的的日线数据，请调整日期或换票。'
    : '';

  return (
    <div className="rounded-xl border border-primary/20 bg-accent/20 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-2 text-[12px] font-semibold text-foreground">
          <Sparkles className="size-3.5 text-primary" />
          手工选股 · 快速开始
        </span>
        <span className="text-[10px] text-muted-foreground">仅支持创业板 / 科创板 · 起始日按开盘价建首仓</span>
      </div>

      <FormGrid className="mt-2">
        <Field label="实验名称" wide>
          <Input
            value={name}
            placeholder="输入回测名称"
            disabled={disabled}
            onChange={(event) => onNameChange(event.target.value)}
          />
        </Field>
        <div className="w-full min-w-0 sm:max-w-[220px]">
          <ManualSymbolField
            value={symbolCode}
            onChange={onSymbolChange}
            loading={profileLoading}
            error={profileError}
            disabled={disabled}
          />
        </div>
      </FormGrid>

      <SymbolProfileEcho
        className="mt-2"
        profile={profile}
        loading={profileLoading}
        error={profileError}
        symbolCode={symbolCode}
        onRetry={onRetryProfile}
      />

      <FormGrid className="mt-2">
        <Field label="开始日期" error={rangeHint} hint={datesAutoFilled ? '已按日线区间自动填入' : undefined}>
          <div className="relative">
            <CalendarDays className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              type="date"
              value={startDate}
              min={firstDate}
              max={lastDate || endDate || undefined}
              disabled={disabled}
              className="pl-8"
              onChange={(event) => onStartDateChange(event.target.value)}
            />
          </div>
        </Field>
        <Field label="结束日期" hint={datesAutoFilled ? '已按日线区间自动填入' : undefined}>
          <div className="relative">
            <CalendarDays className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              type="date"
              value={endDate}
              min={firstDate || startDate || undefined}
              max={lastDate}
              disabled={disabled}
              className="pl-8"
              onChange={(event) => onEndDateChange(event.target.value)}
            />
          </div>
        </Field>
        <Field label="初始资金">
          <NumberInput
            unit="CNY"
            min={1}
            step={10000}
            precision={0}
            value={initialCash}
            disabled={disabled}
            onChange={(value) => {
              const parsed = Number(value);
              onInitialCashChange(Number.isFinite(parsed) ? parsed : 0);
            }}
          />
        </Field>
      </FormGrid>

      <div className="mt-1 w-full">
        <span className="mb-1 block text-[13px] font-medium leading-5 text-foreground/80">回测配置</span>
        {configPicker}
        {configHint && <div className="mt-1 text-[10px] leading-4 text-muted-foreground">{configHint}</div>}
      </div>

      <FormGrid className="mt-2">
        <Field label="大盘门" hint="自动：按持仓板块指数 ret20 判门；关闭：任何交易日都可建仓">
          <SelectField
            value={indexGate}
            ariaLabel="手工选股大盘门"
            disabled={disabled}
            onValueChange={(value) => onIndexGateChange(value === 'off' ? 'off' : 'auto')}
            options={[
              { value: 'auto', label: '自动（按板块指数 ret20）' },
              { value: 'off', label: '关闭（不判大盘门）' },
            ]}
          />
        </Field>
      </FormGrid>
      {indexGate === 'off' && (
        <div className="mt-1.5 flex items-start gap-1.5 rounded-lg border border-warning/25 bg-warning/5 px-2.5 py-1.5 text-[10px] leading-4 text-warning">
          <ShieldAlert className="mt-0.5 size-3 shrink-0" />
          <span>已关闭大盘门：入场时点与「自动选股」回测不一致（自动模式按 L0 板块门过滤建仓日），横向对比收益时需注意口径差异。</span>
        </div>
      )}
      <div className={cn('mt-1.5 flex items-start gap-1.5 text-[10px] leading-4 text-muted-foreground')}>
        <Info className="mt-0.5 size-3 shrink-0" />
        <span>起始日按开盘价建首仓（该笔不过大盘门）：确保从所选区间第一天就持有标的，避免因门未开而空仓错过首段行情。</span>
      </div>
    </div>
  );
}
