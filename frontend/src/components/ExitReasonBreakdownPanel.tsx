import { useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { cn } from '@/lib/utils';
import { integer, signedMoney, signedPercent } from '@/lib/format';
import { groupExitReasonDetail, pnlToneClass } from '@/lib/exitReasons';
import type { ExitReasonBreakdown } from '@/types';
import type { ExitReasonFamily } from '@/lib/exitReasons';

interface ExitReasonBreakdownPanelProps {
  /** 后端逐原因盈亏分解（exit_reason_detail / close_reason_detail）。 */
  detail?: Record<string, ExitReasonBreakdown> | null;
  /** 已结束轮数（用于标题说明）；缺省时按族合计展示。 */
  closedRounds?: number;
  className?: string;
}

/** 涨红跌绿口径：盈利用 destructive（红）、亏损用 success（绿），与全站一致。 */
const pnlTone = pnlToneClass;

function StackedBar({ family }: { family: ExitReasonFamily }) {
  const { total, wins } = family.detail;
  if (total <= 0) return null;
  const winWidth = Math.round((wins / total) * 100);
  const lossWidth = 100 - winWidth;
  return (
    <div className="flex h-1.5 overflow-hidden rounded-full bg-muted" aria-hidden="true">
      {winWidth > 0 && <span style={{ width: `${winWidth}%` }} className="bg-destructive" />}
      {lossWidth > 0 && <span style={{ width: `${lossWidth}%` }} className="bg-success" />}
    </div>
  );
}

/**
 * 退出原因盈亏分解（方案A）：按模板把逐轮数字归并为族（数字→N），
 * 每族一行 = 笔数 + 盈/亏计数 + 双色构成条 + 平均收益率 + 净额；
 * 多变体的族可展开逐变体明细。旧后端无 detail 时由调用方回退纯计数文案。
 */
export function ExitReasonBreakdownPanel({ detail, closedRounds, className }: ExitReasonBreakdownPanelProps) {
  const families = groupExitReasonDetail(detail);
  const [collapsed, setCollapsed] = useState(false);
  const [openVariants, setOpenVariants] = useState<Set<string>>(new Set());
  if (families.length === 0) return null;

  const total = families.reduce((acc, family) => acc + family.detail.total, 0);
  const netPnl = families.reduce((acc, family) => acc + family.detail.net_pnl, 0);
  const toggleVariants = (key: string) => {
    setOpenVariants((current) => {
      const next = new Set(current);
      if (next.has(key)) { next.delete(key); } else { next.add(key); }
      return next;
    });
  };

  return (
    <div className={cn('rounded-md border bg-card/60 px-3 py-2', className)}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="text-[11px] font-medium text-foreground">退出原因盈亏分解</span>
        <span className="text-[10px] text-muted-foreground">
          {integer(closedRounds ?? total)} 笔已结束轮 · 净{' '}
          <b className={cn('font-mono', pnlTone(netPnl))}>{signedMoney(netPnl)}</b>
        </span>
        <span className="flex items-center gap-3 text-[10px] text-muted-foreground">
          <span className="flex items-center gap-1"><span className="size-2 rounded-sm bg-destructive" />盈利</span>
          <span className="flex items-center gap-1"><span className="size-2 rounded-sm bg-success" />亏损</span>
        </span>
        <button
          type="button"
          className="ml-auto flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-muted-foreground hover:bg-muted/60"
          onClick={() => setCollapsed(!collapsed)}
          aria-expanded={!collapsed}
        >
          {collapsed ? <ChevronRight className="size-3" /> : <ChevronDown className="size-3" />}
          {collapsed ? '展开' : '收起'}
        </button>
      </div>
      {!collapsed && (
        <div className="mt-2 flex flex-col gap-1.5">
          {families.map((family) => {
            const expandable = family.variants.length > 1;
            const expanded = openVariants.has(family.key);
            return (
              <div key={family.key} className="rounded border border-border/60 px-2.5 py-1.5">
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  {expandable ? (
                    <button
                      type="button"
                      className="flex min-w-0 items-baseline gap-1 text-left text-[11px] font-medium text-foreground hover:underline"
                      onClick={() => toggleVariants(family.key)}
                      aria-expanded={expanded}
                    >
                      <span className="break-all">{family.label}</span>
                      {expanded ? <ChevronDown className="size-3 shrink-0" /> : <ChevronRight className="size-3 shrink-0" />}
                    </button>
                  ) : (
                    <span className="min-w-0 break-all text-[11px] font-medium text-foreground">{family.label}</span>
                  )}
                  <span className="text-[10px] text-muted-foreground">
                    {integer(family.detail.total)} 笔 · 盈 <b className={cn('font-mono', 'text-destructive')}>{integer(family.detail.wins)}</b>
                    {' '}/ 亏 <b className={cn('font-mono', 'text-success')}>{integer(family.detail.losses)}</b>
                    {family.detail.flat > 0 && <> / 平 <b className="font-mono text-foreground">{integer(family.detail.flat)}</b></>}
                    {family.detail.avg_return != null && <> · 均 <b className={cn('font-mono', pnlTone(family.detail.avg_return))}>{signedPercent(family.detail.avg_return)}</b></>}
                  </span>
                  <span className={cn('ml-auto shrink-0 font-mono text-[11px]', pnlTone(family.detail.net_pnl))}>
                    {signedMoney(family.detail.net_pnl)}
                  </span>
                </div>
                <div className="mt-1"><StackedBar family={family} /></div>
                {expandable && expanded && (
                  <div className="mt-1.5 grid grid-cols-1 gap-x-4 gap-y-0.5 border-t pt-1.5 sm:grid-cols-2">
                    {family.variants.map((variant) => (
                      <div key={variant.reason} className="flex flex-wrap items-baseline gap-x-1.5 text-[10px] text-muted-foreground">
                        <span className="min-w-0 break-all">{variant.label}</span>
                        <span className="font-mono">×{integer(variant.detail.total)}</span>
                        <span>· 盈 <b className={cn('font-mono', 'text-destructive')}>{integer(variant.detail.wins)}</b>
                          / 亏 <b className={cn('font-mono', 'text-success')}>{integer(variant.detail.losses)}</b></span>
                        {variant.detail.avg_return != null && (
                          <span>· 均 <b className={cn('font-mono', pnlTone(variant.detail.avg_return))}>{signedPercent(variant.detail.avg_return)}</b></span>
                        )}
                        <span>· <b className={cn('font-mono', pnlTone(variant.detail.net_pnl))}>{signedMoney(variant.detail.net_pnl)}</b></span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
