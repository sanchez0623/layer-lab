import type { StrategyConfig } from '../types';

export type InstallmentPattern = NonNullable<StrategyConfig['installment_pattern']>;

const MODES: Array<{
  value: InstallmentPattern;
  label: string;
  subtitle: string;
  curve: number[];
  strict: string;
  note: string;
}> = [
  {
    value: 'tier_increasing',
    label: '先松后紧 · 少到多',
    subtitle: '10→40 万 · 各 4 笔',
    curve: [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4],
    strict: 'A3 逐档加严：档1 最松 → 档4 最严',
    note: '早期轻仓试错、信号放松让资金打满；后段重仓时高门槛封顶暴露（现行默认口径）。',
  },
  {
    value: 'tier_decreasing',
    label: '先松后紧 · 多到少',
    subtitle: '40→10 万 · 各 4 笔',
    curve: [4, 4, 4, 4, 3, 3, 3, 3, 2, 2, 2, 2, 1, 1, 1, 1],
    strict: 'A3 逐档加严：档1 最松 → 档4 最严',
    note: '早期信号松且单笔最重，摊薄均价更快；代价是买在下跌中继时浮亏敞口更大。',
  },
  {
    value: 'tier_flat',
    label: '先松后紧 · 平均加仓',
    subtitle: '25 万 × 16 笔',
    curve: [2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5],
    strict: 'A3 逐档加严：档1 最松 → 档4 最严',
    note: '弱化金额曲线，只保留信号松紧差异；每笔等额，便于 A/B 归因。',
  },
  {
    value: 'uniform',
    label: '全档统一（旧版）',
    subtitle: '10→40 万 · 各 4 笔',
    curve: [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4],
    strict: '全档统一原始 A3（含此前破新低前置）',
    note: '旧 add_tier_strict=false 行为，保留给历史配置与对照回测。',
  },
];

/** 推断入参：前端 StrategyConfig 不含 installment_amounts（后端 config 才有），故单独可选。 */
type PatternSource = Partial<Pick<StrategyConfig, 'installment_pattern' | 'add_tier_strict'>> & {
  installment_amounts?: number[];
};

/** 从现有 config 推断当前模式：新配置看 installment_pattern；老配置按严格度回落展示。 */
export function effectivePattern(config: PatternSource): InstallmentPattern {
  if (config.installment_pattern) return config.installment_pattern;
  if (config.add_tier_strict === false) return 'uniform';
  const amounts = config.installment_amounts;
  if (amounts && amounts.length === 16) {
    const desc = amounts[0] > amounts[15];
    const flat = amounts.every((value) => value === amounts[0]);
    if (desc) return 'tier_decreasing';
    if (flat) return 'tier_flat';
  }
  return 'tier_increasing';
}

function MiniCurve({ values, active }: { values: number[]; active: boolean }) {
  return (
    <div className="flex h-8 items-end gap-[2px]" aria-hidden="true">
      {values.map((value, index) => (
        <div
          key={index}
          className={`min-w-0 flex-1 rounded-[1px] ${active ? 'bg-primary' : 'bg-muted-foreground/40'}`}
          style={{ height: `${Math.round(value / 4 * 100)}%` }}
        />
      ))}
    </div>
  );
}

/** 16 笔建仓模式四选一：金额曲线 + A3 严格度在一个控件里表达。 */
export function InstallmentPatternPicker({
  value,
  onChange,
  disabled = false,
}: {
  value: InstallmentPattern;
  onChange: (value: InstallmentPattern) => void;
  disabled?: boolean;
}) {
  const active = MODES.find((mode) => mode.value === value) ?? MODES[0];
  return (
    <div className={disabled ? 'opacity-60' : ''}>
      <div className="grid gap-1.5 sm:grid-cols-2 xl:grid-cols-4">
        {MODES.map((mode) => {
          const selected = mode.value === value;
          return (
            <button
              key={mode.value}
              type="button"
              disabled={disabled}
              aria-pressed={selected}
              onClick={() => onChange(mode.value)}
              className={`flex flex-col gap-1 rounded-lg border px-2.5 py-2 text-left transition-colors ${
                selected
                  ? 'border-primary bg-primary/5 text-foreground'
                  : 'border-border bg-muted/20 text-muted-foreground hover:border-foreground/30 hover:text-foreground'
              } ${disabled ? 'cursor-not-allowed' : ''}`}
            >
              <MiniCurve values={mode.curve} active={selected} />
              <span className="text-[11px] font-semibold leading-tight">{mode.label}</span>
              <span className="text-[10px] leading-tight opacity-80">{mode.subtitle}</span>
            </button>
          );
        })}
      </div>
      <div className="mt-2 rounded-lg border bg-muted/20 px-2.5 py-2 text-[10px] leading-4 text-muted-foreground">
        <div className="text-[11px] font-medium text-foreground">{active.label} · 总投入 400 万</div>
        <div className="mt-0.5">{active.strict}</div>
        <div>{active.note}</div>
      </div>
    </div>
  );
}
