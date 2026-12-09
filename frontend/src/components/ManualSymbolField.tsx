import { useEffect, useRef, useState } from 'react';
import { AlertCircle, BadgeCheck, CalendarDays, Loader2, Search, ShieldQuestion } from 'lucide-react';
import { ApiError, api } from '../lib/api';
import { cleanSymbolInput, integer, shortDate } from '../lib/format';
import { Badge } from './Ui';
import { Input } from '@/components/ui/input';
import type { SymbolProfile, SymbolProfileWarning } from '../types';

/** 手工选股允许的板块：创业板 300/301、科创板 688/689（后端同口径校验）。 */
const DOUBLE_CREATIVE_CODE = /^(?:300|301|688|689)\d{3}$/;

/** 是否为可回测的双创代码（前端即时校验；最终以后端 profile 为准）。 */
export function isDoubleCreativeCode(code: string): boolean {
  return DOUBLE_CREATIVE_CODE.test(code);
}

/** profile 回显里的提醒 → 灰字：优先用后端 message，已知 code 在缺 message 时补中文兜底。 */
export function profileWarningText(
  warning: SymbolProfileWarning | string,
  profile: SymbolProfile | null,
): string {
  const code = typeof warning === 'string' ? warning : (warning.code ?? '');
  const message = typeof warning === 'string' ? '' : warning.message;
  if (message) return message;
  switch (code) {
    case 't_unavailable_no_turnover':
      return profile?.turnover_last_date
        ? `做 T 换手率门槛不可用：换手率数据只到 ${shortDate(profile.turnover_last_date)}`
        : '做 T 换手率门槛不可用：该标的缺少换手率数据';
    case 'index_stale':
      return profile?.index_stale_days != null
        ? `大盘门指数数据落后 ${integer(profile.index_stale_days)} 天，门状态可能失真`
        : '大盘门指数数据落后，门状态可能失真';
    case 'minute5_missing':
      return '无 5 分钟数据：按日线口径回测（盘中做 T / 尾盘精确撮合不可用）';
    default:
      return code;
  }
}

/** profile 不可回测原因 → 中文（后端可能直接下发中文，未知码原样展示）。 */
export function profileReasonText(code: string): string {
  switch (code) {
    case 'not_double_creative': return '非创业板 / 科创板标的';
    case 'no_daily': return '缺少日线数据';
    case 'insufficient_daily': return '日线根数不足';
    case 'st':
    case 'is_st': return 'ST 标的不可回测';
    case 'delisting': return '退市整理标的不可回测';
    case 'no_minute5': return '缺少 5 分钟数据';
    case 'range_empty': return '所选区间内没有交易日';
    case 'range_too_short': return '所选区间交易日太少';
    case 'no_overlap': return '所选区间与日线数据没有交集';
    case 'suspended': return '长期停牌';
    default: return code;
  }
}

export interface SymbolProfileState {
  profile: SymbolProfile | null;
  loading: boolean;
  error: string;
  /** 最近一次成功返回的 6 位代码（切换标的时旧 profile 已清空，这里仅用于回显定位）。 */
  checkedCode: string;
}

/**
 * 手工选股：代码 → 个股资料拉取。
 *
 * - 只在「提交后的 6 位代码」变化时请求，输入过程天然不打扰后端；
 * - 请求竞态守卫：后发请求覆盖先发，卸载/改代码后旧响应直接丢弃；
 * - start_date/end_date 变化会重拉（后端据此计算 range / backtestable）；
 * - 非双创代码前端即时拦截，不发请求。
 */
export function useSymbolProfile(
  symbol: string,
  params: { startDate?: string; endDate?: string } = {},
): SymbolProfileState & { revalidate: () => void } {
  const [profile, setProfile] = useState<SymbolProfile | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [checkedCode, setCheckedCode] = useState('');
  const [reloadToken, setReloadToken] = useState(0);
  const seqRef = useRef(0);
  const { startDate, endDate } = params;

  useEffect(() => {
    const code = cleanSymbolInput(symbol);
    const seq = ++seqRef.current;
    const stale = () => seq !== seqRef.current;
    if (!code) {
      setProfile(null);
      setError('');
      setLoading(false);
      setCheckedCode('');
      return;
    }
    if (!isDoubleCreativeCode(code)) {
      setProfile(null);
      setError('仅支持创业板（300/301）与科创板（688/689）标的。');
      setLoading(false);
      setCheckedCode(code);
      return;
    }
    setLoading(true);
    setError('');
    // 换票：先清掉上一个标的的资料（同一秒内自动填日期逻辑也按 code 匹配守卫，不会串到旧票）。
    if (checkedCode && checkedCode !== code) setProfile(null);
    api.symbolProfile(code, { startDate: startDate || undefined, endDate: endDate || undefined })
      .then((result) => {
        if (stale()) return;
        setProfile(result);
        setCheckedCode(code);
        setError('');
      })
      .catch((cause) => {
        if (stale()) return;
        setProfile(null);
        setCheckedCode(code);
        // 后端 detail 是具体中文原因（404「本地数据源没有…」「非双创」等），原样透出。
        if (cause instanceof ApiError) setError(cause.message);
        else setError(cause instanceof Error ? cause.message : '标的数据校验失败。');
      })
      .finally(() => { if (!stale()) setLoading(false); });
    // startDate/endDate 变化时重新校验（后端按区间计算 range / backtestable）。
  }, [symbol, startDate, endDate, reloadToken]);

  return { profile, loading, error, checkedCode, revalidate: () => setReloadToken((value) => value + 1) };
}

/**
 * 代码输入框：本地草稿 + 失焦/Enter 提交（清洗成 6 位数字）。
 * 只有提交后的代码才会触发资料请求，避免每敲一位打一次后端。
 */
export function ManualSymbolField({
  value, onChange, loading = false, error = '', invalidHint = '', disabled = false,
}: {
  value: string;
  onChange: (code: string) => void;
  loading?: boolean;
  error?: string;
  /** 本地格式提示（如不足 6 位），优先于外部错误以外的情况展示。 */
  invalidHint?: string;
  disabled?: boolean;
}) {
  const [draft, setDraft] = useState(value);
  const focusedRef = useRef(false);

  // 外部值变化（草稿恢复 / 报告带入 / 清空）且用户没在编辑时同步草稿。
  useEffect(() => {
    if (!focusedRef.current) setDraft(value);
  }, [value]);

  const commit = () => {
    const cleaned = cleanSymbolInput(draft);
    setDraft(cleaned);
    if (cleaned !== value) onChange(cleaned);
  };

  const hint = error || (draft.length > 0 && draft.length < 6
    ? '请输入 6 位代码（创业板 300/301 · 科创板 688/689）'
    : invalidHint);

  return (
    <div className="flex w-full min-w-0 flex-col gap-1">
      <span className="block h-5 truncate text-[13px] font-medium leading-5 text-foreground/80">标的代码</span>
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={draft}
          disabled={disabled}
          inputMode="numeric"
          maxLength={6}
          placeholder="如 300001 / 688200"
          aria-label="标的代码（创业板 / 科创板）"
          className="pl-8 pr-8 font-mono tracking-[0.18em]"
          onFocus={() => { focusedRef.current = true; }}
          onChange={(event) => setDraft(cleanSymbolInput(event.target.value))}
          onBlur={() => { focusedRef.current = false; commit(); }}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commit();
              event.currentTarget.blur();
            }
          }}
        />
        {loading && <Loader2 className="absolute right-2.5 top-1/2 size-3.5 -translate-y-1/2 animate-spin text-muted-foreground" />}
      </div>
      {hint
        ? <small className="block min-h-4 text-[10px] leading-4 text-destructive">{hint}</small>
        : <small className="block min-h-4 text-[10px] leading-4 text-muted-foreground">输入代码后自动带出名称 / 板块 / 数据区间</small>}
    </div>
  );
}

/** 回显条：loading / 错误 / 资料概览 + 数据提醒。 */
export function SymbolProfileEcho({
  profile, loading, error, symbolCode, onRetry, className = '',
}: {
  profile: SymbolProfile | null;
  loading: boolean;
  error: string;
  /** 当前输入（用于 loading 时显示正在校验谁）。 */
  symbolCode?: string;
  /** 校验失败时的重试（重新拉取当前代码的档案）。 */
  onRetry?: () => void;
  className?: string;
}) {
  if (loading) {
    return (
      <div className={`flex items-center gap-2 rounded-lg border border-dashed bg-muted/25 px-3 py-2 text-[11px] text-muted-foreground ${className}`}>
        <Loader2 className="size-3.5 animate-spin" />
        正在校验 {symbolCode ? <b className="font-mono text-foreground">{symbolCode}</b> : '标的'} 的日线与板块数据…
      </div>
    );
  }
  if (error) {
    return (
      <div className={`flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/5 px-3 py-2 text-[11px] leading-5 text-destructive ${className}`}>
        <AlertCircle className="mt-0.5 size-3.5 shrink-0" />
        <span className="flex-1">{error}</span>
        {onRetry && (
          <button type="button" className="shrink-0 underline underline-offset-2 hover:text-foreground" onClick={onRetry}>
            重试
          </button>
        )}
      </div>
    );
  }
  if (!profile) {
    return (
      <div className={`flex items-center gap-2 rounded-lg border border-dashed bg-muted/20 px-3 py-2 text-[11px] text-muted-foreground ${className}`}>
        <ShieldQuestion className="size-3.5" />
        输入 6 位双创代码后，这里会显示名称、板块、可回测性与日线覆盖区间。
      </div>
    );
  }
  const warnings = profile.warnings ?? [];
  const reasons = profile.reasons ?? [];
  const dailyRange = profile.first_date || profile.last_date
    ? `${shortDate(profile.first_date)} ~ ${shortDate(profile.last_date)}`
    : '—';
  return (
    <div className={`rounded-lg border bg-muted/20 px-3 py-2 ${className}`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <strong className="text-[13px] font-semibold text-foreground">{profile.name || profile.code}</strong>
        <Badge tone="indigo">{profile.board || '—'}</Badge>
        <span className="font-mono text-[11px] text-muted-foreground" title={profile.symbol}>{profile.symbol || profile.code}</span>
        {profile.backtestable
          ? <Badge tone="green"><BadgeCheck className="size-3" />可回测</Badge>
          : <Badge tone="red">不可回测</Badge>}
        {profile.is_st && <Badge tone="amber">ST</Badge>}
        {profile.has_minute5
          ? <Badge tone="green">5分钟 ✓</Badge>
          : <Badge>无 5 分钟</Badge>}
        {profile.adjustment && <span className="text-[10px] text-muted-foreground">复权：{profile.adjustment}</span>}
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted-foreground">
        <span className="inline-flex items-center gap-1"><CalendarDays className="size-3" />日线 {dailyRange}</span>
        <span>共 <b className="font-mono text-foreground">{integer(profile.bar_count)}</b> 根</span>
        {profile.has_index && profile.index_code && <span>大盘门指数 <b className="font-mono text-foreground">{profile.index_code}</b></span>}
        {(() => {
          const freshness = profile.data_freshness as { is_stale?: boolean; lag_days?: number | null } | null | undefined;
          if (!freshness?.is_stale) return null;
          return <span className="text-warning">数据更新滞后{freshness.lag_days != null ? ` ${integer(freshness.lag_days)} 天` : ''}</span>;
        })()}
      </div>
      {!profile.backtestable && reasons.length > 0 && (
        <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[10px] leading-4 text-destructive">
          {reasons.map((reason, index) => <li key={`${reason}-${index}`}>{profileReasonText(reason)}</li>)}
        </ul>
      )}
      {warnings.length > 0 && (
        <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[10px] leading-4 text-muted-foreground">
          {warnings.map((warning, index) => {
            const key = typeof warning === 'string' ? warning : (warning.code ?? warning.message);
            return <li key={`${key}-${index}`}>{profileWarningText(warning, profile)}</li>;
          })}
        </ul>
      )}
    </div>
  );
}
