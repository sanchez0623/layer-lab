import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import { ArrowLeft, BarChart3, ChevronDown, ChevronRight, Clock3, Gauge, RefreshCw } from 'lucide-react';
import { api } from '../lib/api';
import type { PerfLog, PerfLogsResponse, PerfSlowSample } from '../types';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { EmptyState, ErrorBanner, Loading, Metric, MetricGrid } from '../components/Ui';
import { integer } from '../lib/format';
import { cn } from '@/lib/utils';

/** operation 键 → 中文标签（来自埋点清单）；未登记的键原样展示。 */
const OP_LABELS: Record<string, string> = {
  screen_daily: '选股筛选',
  prepare_data: '数据准备',
  finalize_metrics: '指标结算',
  load_daily_panel: '加载日线面板',
  prepare_index_history: '准备指数历史',
  load_index_series: '加载指数序列',
  prepare_etf: '准备 ETF 数据',
  load_bars: '加载 K 线',
  load_intraday_m5: '加载 5 分钟线',
  run_intraday_loop: '日内撮合循环',
  save_checkpoint: '保存检查点',
};

const opLabel = (op?: string): string => (op ? (OP_LABELS[op] ?? op) : '—');

/** 耗时展示：≥1s 用秒，其余用毫秒。 */
function fmtMs(ms?: number | null): string {
  if (ms == null || !Number.isFinite(ms)) return '—';
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  if (ms >= 1) return `${ms.toFixed(ms >= 100 ? 0 : 1)} ms`;
  return `${ms.toFixed(2)} ms`;
}

/** 慢样本单次耗时展示（后端为秒）。 */
function fmtSec(s?: number | null): string {
  if (s == null || !Number.isFinite(s)) return '—';
  if (s >= 1) return `${s.toFixed(2)} s`;
  return `${(s * 1000).toFixed(0)} ms`;
}

/** 把 slow_samples 归一化成数组：后端可能给已解析数组、JSON 串或 null。 */
function normalizeSamples(raw: PerfLog['slow_samples']): PerfSlowSample[] {
  if (!raw) return [];
  let value: unknown = raw;
  if (typeof raw === 'string') {
    try { value = JSON.parse(raw); } catch { return []; }
  }
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is PerfSlowSample => !!item && typeof item === 'object')
    .sort((a, b) => (b.seconds ?? 0) - (a.seconds ?? 0));
}

/** 把埋点 detail（结构不固定）渲染成可读文本，尽量提取日期 / 标的。 */
function detailText(detail: unknown): string {
  if (detail == null) return '';
  if (typeof detail === 'string') return detail;
  if (typeof detail === 'number' || typeof detail === 'boolean') return String(detail);
  if (typeof detail === 'object') {
    const obj = detail as Record<string, unknown>;
    const parts: string[] = [];
    for (const key of ['date', 'day', 'trade_date', 'cursor_date', 'symbol', 'code', 'name']) {
      if (obj[key] != null && obj[key] !== '') parts.push(String(obj[key]));
    }
    if (parts.length) return parts.join(' · ');
    try { return JSON.stringify(detail); } catch { return ''; }
  }
  return String(detail);
}

export default function BacktestPerfPage({ reportId }: { reportId: string }) {
  const [data, setData] = useState<PerfLogsResponse | null>(null);
  const [reportName, setReportName] = useState<string>('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    // 报告名仅用于标题，属 best-effort：拉不到就用 reportId 兜底，不影响耗时数据展示。
    const [perf, report] = await Promise.allSettled([
      api.backtestPerfLogs(reportId),
      api.backtest(reportId),
    ]);
    if (perf.status === 'fulfilled') {
      setData(perf.value);
      setError(null);
    } else {
      setData(null);
      setError(perf.reason instanceof Error ? perf.reason.message : '加载耗时日志失败');
    }
    if (report.status === 'fulfilled') setReportName(report.value.name ?? '');
    setLoading(false);
  }, [reportId]);

  useEffect(() => { void load(); }, [load]);

  const logs = useMemo<PerfLog[]>(() => {
    if (!data?.logs) return [];
    return [...data.logs].sort((a, b) => (b.total_ms ?? 0) - (a.total_ms ?? 0));
  }, [data]);

  const totalMs = useMemo(
    () => data?.total_ms ?? logs.reduce((acc, item) => acc + (item.total_ms ?? 0), 0),
    [data, logs],
  );
  const totalCalls = useMemo(() => logs.reduce((acc, item) => acc + (item.count ?? 0), 0), [logs]);
  const totalSlowSamples = useMemo(
    () => logs.reduce((acc, item) => acc + normalizeSamples(item.slow_samples).length, 0),
    [logs],
  );
  const maxTotalMs = logs.length ? logs[0].total_ms ?? 0 : 0;
  const slowestOp = logs.length ? logs[0].operation : undefined;

  /** 单次最慢 Top-N：按 max_ms 降序。 */
  const byMax = useMemo<PerfLog[]>(
    () => [...logs].sort((a, b) => (b.max_ms ?? 0) - (a.max_ms ?? 0)),
    [logs],
  );

  const backHref = `#/backtest/${encodeURIComponent(reportId)}`;
  const toggle = (op: string) => setExpanded((prev) => ({ ...prev, [op]: !prev[op] }));

  return (
    <div>
      <div className="mb-2 flex items-center justify-between gap-2">
        <Button variant="outline" size="sm" type="button" onClick={() => { window.location.hash = backHref; }}>
          <ArrowLeft />返回报告详情
        </Button>
        <Button variant="outline" size="sm" type="button" onClick={() => void load()} disabled={loading}>
          <RefreshCw className={cn(loading && 'animate-spin')} />刷新
        </Button>
      </div>

      <div className="mb-3">
        <div className="mb-1 flex items-center gap-2 font-mono text-[10px] tracking-wide text-muted-foreground">
          <Gauge className="size-3.5" />
          <span>PERF / {reportId.slice(0, 8).toUpperCase()}</span>
        </div>
        <h2 className="text-xl font-semibold tracking-tight">耗时分析{reportName ? ` · ${reportName}` : ''}</h2>
        <p className="mt-1 text-[12px] text-muted-foreground">
          各阶段 operation 的累计耗时聚合（无条件记录）与单次慢样本（≥ 阈值，screen_daily 阈值 1s、其余 5s）。
        </p>
      </div>

      {error ? <ErrorBanner message={error} onRetry={() => void load()} /> : null}

      {loading ? (
        <Loading label="正在读取耗时日志" />
      ) : !error && logs.length === 0 ? (
        <EmptyState
          icon={<Clock3 className="size-6" />}
          title="暂无耗时数据"
          description="该报告没有耗时日志。可能是旧版本生成的报告（当时未埋点），或运行时间过短未记录到任何阶段耗时。"
          action={<Button variant="outline" size="sm" type="button" onClick={() => { window.location.hash = backHref; }}>返回报告详情</Button>}
        />
      ) : (
        <>
          <MetricGrid columns={4}>
            <Metric label="总耗时" value={fmtMs(totalMs)} icon={<Clock3 className="size-3.5" />} sub={`${integer(totalCalls)} 次调用`} />
            <Metric label="最慢阶段" value={opLabel(slowestOp)} icon={<Gauge className="size-3.5" />} sub={slowestOp ? `${fmtMs(maxTotalMs)} · ${slowestOp}` : '—'} />
            <Metric label="记录阶段数" value={integer(logs.length)} sub={`${integer(totalSlowSamples)} 条慢样本`} />
            <Metric label="单次最慢" value={fmtMs(byMax[0]?.max_ms)} icon={<Clock3 className="size-3.5" />} sub={byMax[0] ? opLabel(byMax[0].operation) : '—'} />
          </MetricGrid>

          {/* 横向条形图：按 total_ms 降序，纯 CSS 实现，条尾标「次数 × 均值」。 */}
          <Card className="mb-3">
            <CardHeader>
              <CardTitle className="flex items-center gap-1.5 text-[15px]"><BarChart3 className="size-4 text-muted-foreground" />阶段累计耗时</CardTitle>
              <CardDescription className="text-[12px]">按累计耗时降序；条尾标注调用次数 × 单次均值，并给出占总耗时比例。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-2">
              {logs.map((item) => {
                const total = item.total_ms ?? 0;
                const count = item.count ?? 0;
                const mean = count > 0 ? total / count : 0;
                const width = maxTotalMs > 0 ? Math.max((total / maxTotalMs) * 100, 1.5) : 0;
                const share = totalMs > 0 ? (total / totalMs) * 100 : 0;
                return (
                  <div key={item.operation} className="flex items-center gap-3">
                    <div className="w-32 shrink-0 truncate text-[12px] text-foreground sm:w-44" title={item.operation}>
                      {opLabel(item.operation)}
                    </div>
                    <div className="h-5 flex-1 overflow-hidden rounded bg-muted">
                      <div className="h-full rounded bg-primary/80" style={{ width: `${width}%` }} />
                    </div>
                    <div className="w-40 shrink-0 text-right sm:w-56">
                      <div className="font-mono text-[12px] font-medium text-foreground">{fmtMs(total)}</div>
                      <div className="font-mono text-[10px] text-muted-foreground">
                        {integer(count)} 次 × {fmtMs(mean)} · {share.toFixed(1)}%
                      </div>
                    </div>
                  </div>
                );
              })}
            </CardContent>
          </Card>

          {/* 单次最慢 Top-N 表格：按 max_ms 降序，展开可见慢样本明细（含日期 / 标的上下文）。 */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-1.5 text-[15px]"><Clock3 className="size-4 text-muted-foreground" />单次最慢 Top-N</CardTitle>
              <CardDescription className="text-[12px]">按单次最大耗时降序；点击行展开该阶段的慢样本明细（单次 ≥ 阈值才会记录）。</CardDescription>
            </CardHeader>
            <CardContent className="p-0">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="w-10" />
                    <TableHead>阶段</TableHead>
                    <TableHead className="text-right">累计耗时</TableHead>
                    <TableHead className="text-right">调用次数</TableHead>
                    <TableHead className="text-right">单次最慢</TableHead>
                    <TableHead className="text-right">慢样本</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {byMax.map((item) => {
                    const samples = normalizeSamples(item.slow_samples);
                    const isOpen = !!expanded[item.operation];
                    return (
                      <Fragment key={item.operation}>
                        <TableRow
                          className="cursor-pointer"
                          onClick={() => toggle(item.operation)}
                          aria-expanded={isOpen}
                        >
                          <TableCell className="text-muted-foreground">
                            {isOpen ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
                          </TableCell>
                          <TableCell>
                            <div className="text-[13px] text-foreground">{opLabel(item.operation)}</div>
                            <div className="font-mono text-[10px] text-muted-foreground">{item.operation}</div>
                          </TableCell>
                          <TableCell className="text-right font-mono text-[12px]">{fmtMs(item.total_ms)}</TableCell>
                          <TableCell className="text-right font-mono text-[12px]">{integer(item.count)}</TableCell>
                          <TableCell className="text-right font-mono text-[12px] text-foreground">{fmtMs(item.max_ms)}</TableCell>
                          <TableCell className="text-right">
                            {samples.length
                              ? <span className="font-mono text-[12px]">{integer(samples.length)}</span>
                              : <span className="text-[11px] text-muted-foreground">无</span>}
                          </TableCell>
                        </TableRow>
                        {isOpen && (
                          <TableRow className="hover:bg-transparent">
                            <TableCell colSpan={6} className="bg-muted/30 p-0">
                              {samples.length === 0 ? (
                                <div className="px-4 py-3 text-[12px] text-muted-foreground">无慢样本：该阶段所有单次调用都低于阈值。</div>
                              ) : (
                                <ul className="divide-y divide-border/60">
                                  {samples.map((sample, index) => {
                                    const context = detailText(sample.detail);
                                    return (
                                      <li key={index} className="flex items-center justify-between gap-3 px-4 py-2">
                                        <span className="truncate text-[12px] text-foreground">{context || '（无上下文）'}</span>
                                        <span className="shrink-0 font-mono text-[12px] text-muted-foreground">{fmtSec(sample.seconds)}</span>
                                      </li>
                                    );
                                  })}
                                </ul>
                              )}
                            </TableCell>
                          </TableRow>
                        )}
                      </Fragment>
                    );
                  })}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
