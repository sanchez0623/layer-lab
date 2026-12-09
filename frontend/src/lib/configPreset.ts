import type { BacktestConfigPreset, BacktestConfigPresetPayload, FeeConfig, ScreenerConfig, StrategyConfig } from '../types';
import { strategyToFeeConfig } from './feeConfig';

/**
 * 回测配置预设的纯函数：把「当前表单的三件套（config / fees / screener）」规范化成
 * 可比较的签名，并负责把预设应用到表单基线。页面只保存状态，不做签名逻辑。
 *
 * 为什么要签名而不是逐字段比较：
 * - 预设可能来自「保存当前表单」或「从报告生成」两条路，后者 config 里含费率字段，
 *   前者已剥离；签名前统一剥掉费率键，避免同一套参数因来源不同永远判 dirty。
 * - 选中预设后表单会被补上 fallback 默认值，因此预设签名也按「应用到 fallback 基线后」
 *   的口径计算，两边同构，选中后不会立刻误报「已修改」。
 */

const STRATEGY_FEE_KEYS = new Set([
  'commission_rate', 'min_commission', 'stamp_tax_rate',
  'handling_fee_rate', 'regulatory_fee_rate', 'transfer_fee_rate',
]);

/** 与回测页 mergeKnown 同口径：只用 saved 里存在的键覆盖 base（undefined 视为未提供）。 */
function mergeKnownFields<T extends object>(base: T, saved?: Partial<T> | null): T {
  if (!saved) return base;
  const source = saved as Record<string, unknown>;
  const next = { ...base } as Record<string, unknown>;
  Object.keys(base).forEach((key) => {
    if (key in source && source[key] !== undefined) next[key] = source[key];
  });
  return next as T;
}

/** 剥离 StrategyConfig 里的费率字段（费率统一走 fees，避免与 config 内旧费率打架）。 */
export function stripStrategyFeeFields(config: Partial<StrategyConfig>): Partial<StrategyConfig> {
  const next: Record<string, unknown> = { ...config };
  STRATEGY_FEE_KEYS.forEach((key) => delete next[key]);
  return next as Partial<StrategyConfig>;
}

/** 稳定序列化：对象键排序后 JSON，保证同一份配置无论字段顺序/来源都得到同一签名。 */
function stableSerialize(value: unknown): string {
  if (value === null || value === undefined) return 'null';
  if (Array.isArray(value)) return `[${value.map(stableSerialize).join(',')}]`;
  if (typeof value === 'object') {
    const record = value as Record<string, unknown>;
    return `{${Object.keys(record).sort()
      .filter((key) => record[key] !== undefined)
      .map((key) => `${JSON.stringify(key)}:${stableSerialize(record[key])}`)
      .join(',')}}`;
  }
  return JSON.stringify(value);
}

/** 表单签名：config（剥费率）+ fees + screener。 */
export function configSignature(params: {
  config: Partial<StrategyConfig>;
  fees?: FeeConfig | null;
  screener?: Partial<ScreenerConfig> | null;
}): string {
  return stableSerialize({
    config: stripStrategyFeeFields(params.config),
    fees: params.fees ?? null,
    screener: params.screener ?? null,
  });
}

/** 预设应用到当前表单基线后的三件套（页面选中预设时用同一套逻辑，保证签名一致）。 */
export function applyPresetToForm(
  preset: BacktestConfigPreset,
  bases: { config: StrategyConfig; screener: ScreenerConfig },
): { config: StrategyConfig; fees: FeeConfig; screener: ScreenerConfig } {
  const fees = preset.fees ?? strategyToFeeConfig(preset.config);
  const config = mergeKnownFields(bases.config, preset.config);
  // 费率以 fees 为准回填 config 的费率字段（与页面「带入回测」同口径）。
  STRATEGY_FEE_KEYS.forEach((key) => delete (config as unknown as Record<string, unknown>)[key]);
  const screener = mergeKnownFields(bases.screener, preset.screener ?? undefined);
  return { config, fees, screener };
}

/** 预设自身的三件套签名（先按基线应用，再签名）。 */
export function presetSignature(
  preset: BacktestConfigPreset | null | undefined,
  bases: { config: StrategyConfig; screener: ScreenerConfig },
): string {
  if (!preset) return '';
  const applied = applyPresetToForm(preset, bases);
  return configSignature(applied);
}

/** 当前表单是否已偏离选中预设（选中预设后又改了参数 → 提示另存为新配置）。 */
export function isPresetDirty(params: {
  preset: BacktestConfigPreset | null | undefined;
  bases: { config: StrategyConfig; screener: ScreenerConfig };
  current: { config: StrategyConfig; fees: FeeConfig; screener: ScreenerConfig };
}): boolean {
  if (!params.preset) return false;
  const currentSignature = configSignature({
    config: params.current.config,
    fees: params.current.fees,
    screener: params.current.screener,
  });
  return currentSignature !== presetSignature(params.preset, params.bases);
}

/** 用当前表单构造保存 / 覆盖预设的请求体（config 剥费率，费率单独放 fees）。 */
export function buildPresetPayload(params: {
  name: string;
  config: StrategyConfig;
  fees: FeeConfig;
  screener: ScreenerConfig;
}): BacktestConfigPresetPayload {
  return {
    name: params.name.trim(),
    config: stripStrategyFeeFields(params.config),
    fees: params.fees,
    screener: params.screener,
  };
}

/** 预设名称前端预校验：非空、长度；重名由后端 409 兜底，这里只做体验层提示。 */
export function validatePresetName(name: string, existing: BacktestConfigPreset[], currentId?: string): string {
  const trimmed = name.trim();
  if (!trimmed) return '配置名称不能为空。';
  if (trimmed.length > 60) return '配置名称最多 60 个字符。';
  const duplicated = existing.some((item) => item.id !== currentId && item.name.trim() === trimmed);
  if (duplicated) return '已存在同名配置，请换一个名称。';
  return '';
}

/** 预设下拉选项文案：名称 + 来源提示（从报告生成的预设标注）。 */
export function presetOptionLabel(preset: BacktestConfigPreset): string {
  return preset.source_report_id ? `${preset.name}（来自报告）` : preset.name;
}
