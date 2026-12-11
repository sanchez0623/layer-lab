import type { ReactNode } from 'react';
import { CalendarDays, Info, ShieldAlert, Shuffle, Sparkles } from 'lucide-react';
import { Field, FormGrid, Segmented, SelectField } from './Ui';
import { ManualSymbolField, SymbolProfileEcho } from './ManualSymbolField';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { NumberInput } from '@/components/ui/number-input';
import { cn } from '@/lib/utils';
import type { BacktestIndexGate, SymbolProfile } from '../types';

/** 随机选股的板块池选项：手工选股只覆盖创业板 / 科创板（后端 SUPPORTED_BOARDS 同口径）。 */
export const RANDOM_BOARD_OPTIONS = ['创业板', '科创板'] as const;

/** 手工选股的取票方式：symbol=固定标的（输入代码）/ random=随机选股（板块多选随机池）。 */
export type ManualPickMode = 'symbol' | 'random';

/**
 * 手工选股 quick-start 卡（A+C 排版的手工模式首屏）：
 * 实验名 → 取票方式（固定标的 / 随机选股）→ 代码回显或板块随机池 → 起止日期 → 初始资金
 * → 回测配置 → 大盘门。
 *
 * 日期沿用原生 input type=date + CalendarDays 叠放，min/max 绑定个股日线首末日；
 * 日期为空时由页面自动填入（固定标的按个股区间，随机选股按近 3 年默认区间）。
 * 换子模式 / 换板块不重置用户已选日期。
 */
export default function ManualSymbolCard({
  name, onNameChange, symbolCode, onSymbolChange,
  profile, profileLoading, profileError, onRetryProfile,
  pickMode, onPickModeChange,
  randomBoards, onRandomBoardsChange, randomSeed, onRandomSeedChange,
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
  /** 取票方式：固定标的 / 随机选股。 */
  pickMode: ManualPickMode;
  onPickModeChange: (mode: string) => void;
  /** 随机选股：板块池（至少一个）。 */
  randomBoards: string[];
  onRandomBoardsChange: (boards: string[]) => void;
  /** 随机选股：随机种子（'' = 后端自动派生种子）。 */
  randomSeed: number | '';
  onRandomSeedChange: (seed: number | '') => void;
  startDate: string;
  endDate: string;
  onStartDateChange: (value: string) => void;
  onEndDateChange: (value: string) => void;
  /** 日期是否由页面自动填入（提示用，用户手改后置 false）。 */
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
  // 日期 min/max 只在固定标的模式绑定个股日线首末日；随机选股没有单只标的，用默认区间即可。
  const firstDate = pickMode === 'symbol' ? profile?.first_date || undefined : undefined;
  const lastDate = pickMode === 'symbol' ? profile?.last_date || undefined : undefined;
  // 区间内 0 根日线：后端 profile 会同时给 backtestable=false + 中文 reasons，这里提前在日期下提示。
  const rangeHint = pickMode === 'symbol' && profile && startDate && endDate && profile.range && profile.range.bar_count === 0
    ? '所选区间内没有该标的的日线数据，请调整日期或换票。'
    : '';
  const dateAutoHint = datesAutoFilled
    ? (pickMode === 'random' ? '已按默认区间（近 3 年）自动填入' : '已按日线区间自动填入')
    : undefined;

  /** 板块 chip 切换：至少保留一个（与选股漏斗的板块必选口径一致）。 */
  const toggleRandomBoard = (board: string) => {
    if (disabled) return;
    if (randomBoards.includes(board)) {
      if (randomBoards.length <= 1) return;
      onRandomBoardsChange(randomBoards.filter((item) => item !== board));
      return;
    }
    // 按固定顺序合并，避免板块顺序随点击顺序漂移。
    onRandomBoardsChange(RANDOM_BOARD_OPTIONS.filter((item) => randomBoards.includes(item) || item === board));
  };

  return (
    <div className="rounded-xl border border-primary/20 bg-accent/20 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-2 text-[12px] font-semibold text-foreground">
          <Sparkles className="size-3.5 text-primary" />
          手工选股 · 快速开始
        </span>
        <Segmented
          ariaLabel="手工选股取票方式"
          value={pickMode}
          disabled={disabled}
          onChange={onPickModeChange}
          options={[
            { value: 'symbol', label: '固定标的' },
            { value: 'random', label: '随机选股', icon: <Shuffle className="size-3" /> },
          ]}
        />
      </div>
      <p className="mt-1 text-[10px] text-muted-foreground">仅支持创业板 / 科创板 · 起始日按开盘价建首仓（该笔不过大盘门）</p>

      <FormGrid className="mt-2">
        <Field label="实验名称" wide>
          <Input
            value={name}
            placeholder="输入回测名称"
            disabled={disabled}
            onChange={(event) => onNameChange(event.target.value)}
          />
        </Field>
        {pickMode === 'symbol' && (
          <div className="w-full min-w-0 sm:max-w-[220px]">
            <ManualSymbolField
              value={symbolCode}
              onChange={onSymbolChange}
              loading={profileLoading}
              error={profileError}
              disabled={disabled}
            />
          </div>
        )}
      </FormGrid>

      {pickMode === 'symbol' ? (
        <SymbolProfileEcho
          className="mt-2"
          profile={profile}
          loading={profileLoading}
          error={profileError}
          symbolCode={symbolCode}
          onRetry={onRetryProfile}
        />
      ) : (
        <div className="mt-2 rounded-lg border border-primary/15 bg-accent/30 px-3 py-2.5">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
            <span className="text-[12px] font-medium text-foreground/80">选股范围</span>
            <div className="flex flex-wrap gap-1.5" role="group" aria-label="随机选股板块（可多选，至少一个）">
              {RANDOM_BOARD_OPTIONS.map((board) => {
                const active = randomBoards.includes(board);
                const onlyOne = active && randomBoards.length <= 1;
                return (
                  <button
                    key={board}
                    type="button"
                    disabled={disabled}
                    aria-pressed={active}
                    title={onlyOne ? '至少需要保留一个板块' : undefined}
                    onClick={() => toggleRandomBoard(board)}
                    className={cn(
                      'rounded-md border px-2.5 py-1 text-[11px] transition-colors',
                      active ? 'border-primary/40 bg-primary/10 text-primary' : 'bg-card text-muted-foreground hover:text-foreground',
                      disabled && 'cursor-not-allowed opacity-60',
                    )}
                  >
                    {active ? '✓ ' : ''}{board}
                  </button>
                );
              })}
            </div>
            <span className="text-[10px] text-muted-foreground">至少选一个</span>
          </div>
          <p className="mt-1.5 text-[10px] leading-4 text-muted-foreground">
            每一轮平仓后从所选板块的双创标的中随机选出一只（不锁定单只股票）；其余交易逻辑与固定标的完全一致。
          </p>
          <FormGrid className="mt-2">
            <Field label="随机种子（可选）" hint="留空 = 后端自动派生种子（同参数重跑可复现）；固定种子可指定一组抽样">
              <div className="flex items-center gap-1.5">
                <NumberInput
                  min={0}
                  step={1}
                  precision={0}
                  allowEmpty
                  value={randomSeed}
                  disabled={disabled}
                  onChange={(raw) => onRandomSeedChange(raw === '' ? '' : Number(raw))}
                />
                <Button
                  variant="outline"
                  size="sm"
                  type="button"
                  className="h-8 shrink-0"
                  disabled={disabled}
                  title="生成一个随机种子"
                  onClick={() => onRandomSeedChange(Math.floor(Math.random() * 1_000_000))}
                >
                  <Shuffle className="size-3.5" />随机
                </Button>
              </div>
            </Field>
          </FormGrid>
        </div>
      )}

      <FormGrid className="mt-2">
        <Field label="开始日期" error={rangeHint} hint={dateAutoHint}>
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
        <Field label="结束日期" hint={dateAutoHint}>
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
