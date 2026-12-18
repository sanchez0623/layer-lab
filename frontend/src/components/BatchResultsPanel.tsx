import { ArrowLeft, Layers3, Play, Trash2 } from 'lucide-react';
import type { BacktestBatchSummary, BacktestJobView } from '../types';
import { Badge, EmptyState, Loading, Panel, TruncatedText } from './Ui';
import { Button } from '@/components/ui/button';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { dateTime, integer, money, percent, signedPercent } from '../lib/format';
import { cn } from '@/lib/utils';

export interface BatchResultsPanelProps {
  /** 已完成的多账户批次作业（按完成时间倒序）。 */
  batches: BacktestJobView[];
  /** 当前打开的批次横评；null 时展示批次列表。 */
  batch: BacktestBatchSummary | null;
  /** 横评摘要读取中（刷新/分享恢复时）。 */
  loading: boolean;
  /** 批次列表刷新中。 */
  listLoading: boolean;
  onOpenBatch: (jobId: string) => void;
  onCloseBatch: () => void;
  onViewReport: (reportId: string) => void;
  onRunBacktest: () => void;
  /** 删除整个批次作业及其全部逐账户报告（父级负责二次确认）。 */
  onDeleteBatch: (jobId: string) => void;
}

/** 批次结果模块：和「回测报告」并列的独立 tab。有选中批次时展示逐账户横评，否则展示批次列表。 */
export default function BatchResultsPanel({
  batches, batch, loading, listLoading, onOpenBatch, onCloseBatch, onViewReport, onRunBacktest, onDeleteBatch,
}: BatchResultsPanelProps) {
  if (batch) {
    return <BatchSummary batch={batch} onClose={onCloseBatch} onViewReport={onViewReport} />;
  }
  if (loading) {
    return <Panel><Loading label="正在读取批次结果" /></Panel>;
  }
  if (!batches.length && listLoading) {
    return <Panel><Loading label="正在读取批次列表" /></Panel>;
  }
  if (!batches.length) {
    return (
      <Panel>
        <EmptyState
          icon={<Layers3 className="size-6" />}
          title="暂无批次结果"
          description="多账户并行回测完成后，这里会列出各账户横评，并可点进查看逐账户报告。"
          action={<Button type="button" onClick={onRunBacktest}><Play />去运行多账户回测</Button>}
        />
      </Panel>
    );
  }
  return (
    <Panel
      title="批次结果"
      description={`共 ${batches.length} 个批次 · 多账户横评`}
      action={<span className="text-[10px] text-muted-foreground">点「查看」进入横评</span>}
      flush
    >
      <Table>
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            <TableHead>作业</TableHead>
            <TableHead>完成时间</TableHead>
            <TableHead className="text-right">账户</TableHead>
            <TableHead className="text-right">总收益区间</TableHead>
            <TableHead className="w-16 text-right">操作</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {batches.map((job) => {
            const accounts = job.result?.accounts ?? [];
            const returns = accounts
              .map((account) => account.total_return)
              .filter((value): value is number => value != null);
            const lo = returns.length ? Math.min(...returns) : null;
            const hi = returns.length ? Math.max(...returns) : null;
            return (
              <TableRow key={job.id} className="cursor-pointer" onClick={() => onOpenBatch(job.id)}>
                <TableCell className="max-w-[320px]"><TruncatedText text={job.name} maxWidthClass="max-w-[320px]" className="font-medium text-foreground" /></TableCell>
                <TableCell className="text-[12px]">{dateTime(job.updated_at)}</TableCell>
                <TableCell className="text-right font-mono text-[12px]">{accounts.length}</TableCell>
                <TableCell className="text-right font-mono text-[12px]">
                  {lo != null && hi != null ? `${signedPercent(lo)} ~ ${signedPercent(hi)}` : '—'}
                </TableCell>
                <TableCell className="text-right">
                  <div className="flex items-center justify-end gap-1">
                    <button
                      className="rounded px-1.5 py-0.5 text-[11px] text-primary hover:bg-accent"
                      type="button"
                      onClick={(event) => { event.stopPropagation(); onOpenBatch(job.id); }}
                    >
                      查看
                    </button>
                    <button
                      className="rounded px-1.5 py-0.5 text-[11px] text-destructive hover:bg-destructive/10"
                      type="button"
                      onClick={(event) => { event.stopPropagation(); onDeleteBatch(job.id); }}
                    >
                      <Trash2 className="inline size-3 align-[-2px]" /> 删除
                    </button>
                  </div>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {listLoading && <div className="px-4 py-3"><Loading label="正在刷新批次结果" /></div>}
    </Panel>
  );
}

/** 单个批次横评：逐账户核心指标 + 每账户「查看报告」入口。 */
function BatchSummary({ batch, onClose, onViewReport }: {
  batch: BacktestBatchSummary;
  onClose: () => void;
  onViewReport: (reportId: string) => void;
}) {
  const range = [batch.start_date, batch.end_date].filter(Boolean).join(' ~ ');
  return (
    <div>
      <div className="mb-2 flex items-center justify-between gap-2">
        <Button variant="outline" size="sm" type="button" onClick={onClose}><ArrowLeft />返回批次列表</Button>
      </div>
      <Panel
        title={`批次结果 · ${batch.accounts.length} 个账户`}
        description={[batch.name, range].filter(Boolean).join(' · ') || '多账户横评'}
        action={<span className="text-[10px] text-muted-foreground">点「查看报告」进逐账户详情</span>}
        flush
      >
        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead>账户</TableHead>
              <TableHead className="text-right">初始资金</TableHead>
              <TableHead>选股名次</TableHead>
              <TableHead className="text-right">期末权益</TableHead>
              <TableHead className="text-right">总收益</TableHead>
              <TableHead className="text-right">年化</TableHead>
              <TableHead className="text-right">最大回撤</TableHead>
              <TableHead className="text-right">胜率</TableHead>
              <TableHead className="text-right">轮次</TableHead>
              <TableHead className="w-28 text-right">操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {batch.accounts.map((row) => (
              <TableRow key={row.id}>
                <TableCell className="max-w-[280px]"><TruncatedText text={row.name} maxWidthClass="max-w-[280px]" className="font-medium text-foreground" /></TableCell>
                <TableCell className="text-right font-mono text-[12px]">{money(row.initial_cash, 0)}</TableCell>
                <TableCell><Badge tone="indigo">第 {row.pick_index} 名</Badge></TableCell>
                <TableCell className="text-right font-mono text-[12px]">{row.final_equity != null ? money(row.final_equity, 0) : '—'}</TableCell>
                <TableCell className={cn('text-right font-mono text-[12px]', row.total_return != null && (row.total_return >= 0 ? 'text-destructive' : 'text-success'))}>
                  {row.total_return != null ? signedPercent(row.total_return) : '—'}
                </TableCell>
                <TableCell className={cn('text-right font-mono text-[12px]', row.annualized_return != null && (row.annualized_return >= 0 ? 'text-destructive' : 'text-success'))}>
                  {row.annualized_return != null ? signedPercent(row.annualized_return) : '—'}
                </TableCell>
                <TableCell className="text-right font-mono text-[12px]">{row.max_drawdown != null ? percent(row.max_drawdown) : '—'}</TableCell>
                <TableCell className="text-right font-mono text-[12px]">{row.win_rate != null ? percent(row.win_rate) : '—'}</TableCell>
                <TableCell className="text-right font-mono text-[12px]">{row.total_rounds != null ? integer(row.total_rounds) : '—'}</TableCell>
                <TableCell className="text-right">
                  <Button variant="outline" size="sm" className="h-7" type="button" onClick={() => onViewReport(row.id)}>查看报告</Button>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Panel>
    </div>
  );
}
