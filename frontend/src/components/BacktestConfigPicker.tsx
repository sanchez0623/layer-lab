import { useEffect, useState } from 'react';
import { FileDown, Loader2, RefreshCw, Save, Trash2, Wand2 } from 'lucide-react';
import { api } from '../lib/api';
import { dateTime, shortDate } from '../lib/format';
import { presetOptionLabel } from '../lib/configPreset';
import { Badge, EmptyState, ErrorBanner, Loading, SelectField } from './Ui';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import type { BacktestConfigPreset, BacktestSummary, Paginated } from '../types';

/**
 * 回测配置选择器：首项固定「自定义（当前表单参数）」+ 已保存预设；右侧是刷新 / 保存 / 从报告带入 /
 * 改名 / 删除。选中预设只覆盖 {config, fees, screener}，不动日期、资金、账户、实验名。
 * dirty 提示由页面按签名计算传入（选中后改了参数 → 另存为新配置，不自动写回）。
 */
export default function BacktestConfigPicker({
  presets, loading = false, selectedId, dirty = false, disabled = false,
  maxPresets, error = '',
  onSelect, onRefresh, onSaveCurrent, onRenameSelected, onDeleteSelected, onImportFromReport,
}: {
  presets: BacktestConfigPreset[];
  loading?: boolean;
  /** '' = 自定义（未选中预设）。 */
  selectedId: string;
  dirty?: boolean;
  disabled?: boolean;
  maxPresets?: number;
  error?: string;
  onSelect: (id: string) => void;
  onRefresh: () => void;
  onSaveCurrent: () => void;
  onRenameSelected: () => void;
  onDeleteSelected: () => void;
  onImportFromReport: () => void;
}) {
  const selected = presets.find((item) => item.id === selectedId) ?? null;
  const options = [
    { value: '', label: '自定义（当前表单参数）' },
    ...presets.map((preset) => ({ value: preset.id, label: presetOptionLabel(preset) })),
  ];
  return (
    <div>
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-full min-w-0 sm:max-w-[320px]">
          <SelectField
            value={selectedId}
            options={options}
            onValueChange={onSelect}
            disabled={disabled || loading}
            ariaLabel="回测配置预设"
          />
        </div>
        <Button variant="outline" size="sm" type="button" className="h-8" onClick={onRefresh} disabled={loading} title="刷新配置列表">
          <RefreshCw className={loading ? 'animate-spin' : ''} />刷新
        </Button>
        <Button variant="outline" size="sm" type="button" className="h-8" onClick={onSaveCurrent} disabled={disabled}>
          <Save />保存当前为配置
        </Button>
        <Button variant="outline" size="sm" type="button" className="h-8" onClick={onImportFromReport} disabled={disabled}>
          <FileDown />从报告带入
        </Button>
        {selected && (
          <>
            <Button variant="ghost" size="sm" type="button" className="h-8" onClick={onRenameSelected} disabled={disabled}>
              <Wand2 />改名
            </Button>
            <Button variant="ghost" size="sm" type="button" className="h-8 text-destructive hover:bg-destructive/10" onClick={onDeleteSelected} disabled={disabled}>
              <Trash2 />删除
            </Button>
          </>
        )}
        {maxPresets != null && (
          <span className="text-[10px] text-muted-foreground">已保存 {presets.length}/{maxPresets}</span>
        )}
      </div>
      {error && <div className="mt-1 text-[10px] leading-4 text-destructive">{error}</div>}
      {selected && dirty && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 rounded-lg border border-warning/25 bg-warning/5 px-2.5 py-1.5 text-[10px] leading-4 text-warning">
          已修改选中配置「{selected.name}」（不会自动写回预设）·
          <button type="button" className="underline underline-offset-2 hover:text-foreground" onClick={onSaveCurrent}>另存为新配置</button>
        </div>
      )}
      {selected && (
        <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted-foreground">
          {selected.source_report_id && <Badge tone="indigo">来自报告 {selected.source_report_id.slice(0, 8)}</Badge>}
          {selected.updated_at && <span>更新于 {dateTime(selected.updated_at)}</span>}
          {selected.created_at && <span>创建于 {dateTime(selected.created_at)}</span>}
        </div>
      )}
    </div>
  );
}

/**
 * 从报告带入配置：搜索 / 分页列出历史报告，选中一份由后端从报告快照生成预设
 * （POST /backtest/config-presets/from-report），成功后页面刷新预设并自动选中。
 * 弹窗自管报告列表（打开时按需拉取，搜索 300ms 防抖），父级只管创建与 409 错误展示。
 */
export function PresetImportDialog({
  open, onOpenChange, busy = false, error = '', onConfirm,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  busy?: boolean;
  error?: string;
  onConfirm: (reportId: string, reportName: string) => void;
}) {
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [data, setData] = useState<Paginated<BacktestSummary> | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState('');

  // 打开时重置；关闭时清空，避免下次打开看到旧列表。
  useEffect(() => {
    if (!open) { setSearch(''); setQuery(''); setData(null); setLoadError(''); return; }
  }, [open]);

  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(search.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    setLoadError('');
    api.backtests({ q: query || undefined, page: 1, pageSize: 50 })
      .then((page) => { if (!cancelled) setData(page); })
      .catch((cause) => { if (!cancelled) setLoadError(cause instanceof Error ? cause.message : '报告列表读取失败。'); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [open, query]);

  const items = data?.items ?? [];
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!busy) onOpenChange(next); }}>
      {/* 基类 DialogContent 自带 sm:max-w-sm，且同一 @media 块内它排在 max-w-4xl 之后
          → 无论写 max-w-4xl / sm:max-w-4xl / sm:max-w-[56rem] 都会被它覆盖（弹窗始终很窄）。
          用 Tailwind 的 important 修饰符 sm:max-w-[56rem]!（56rem = max-w-4xl 的实际值）
          才能稳定压过基类；无前缀写法在桌面端同样被 sm:max-w-sm 盖掉，必须带 sm:。 */}
      <DialogContent className="sm:max-w-[56rem]!">
        <DialogHeader>
          <DialogTitle>从报告带入配置</DialogTitle>
          <DialogDescription>选择一份历史回测报告，由后端从报告快照生成配置预设（策略参数 + 费率 + 选股阈值）。</DialogDescription>
        </DialogHeader>
        <Input
          value={search}
          placeholder="搜索 Report ID 或名称"
          aria-label="搜索回测报告"
          onChange={(event) => setSearch(event.target.value)}
        />
        {error && <ErrorBanner message={error} />}
        {loadError && <ErrorBanner message={loadError} />}
        <div className="max-h-[60vh] min-h-[240px] overflow-auto rounded-lg border">
          {loading && !data ? (
            <Loading label="正在载入回测报告" />
          ) : items.length === 0 ? (
            <EmptyState compact title="没有可用报告" description={query ? `没有匹配「${query}」的回测报告` : '还没有历史回测报告，先跑一组实验吧'} />
          ) : (
            <Table>
              <TableHeader>
                <TableRow><TableHead className="w-[40%]">Report</TableHead><TableHead className="w-[38%]">名称</TableHead><TableHead className="w-[22%]">创建时间</TableHead><TableHead /></TableRow>
              </TableHeader>
              <TableBody>
                {items.map((item) => (
                  <TableRow key={item.id}>
                    <TableCell><code className="font-mono text-[10px] text-muted-foreground" title={item.id}>{item.id.slice(0, 12)}</code></TableCell>
                    <TableCell><strong className="truncate text-[12px]" title={item.name}>{item.name}</strong></TableCell>
                    <TableCell className="text-[11px] text-muted-foreground">{item.created_at ? shortDate(item.created_at) : '—'}</TableCell>
                    <TableCell className="text-right">
                      <Button variant="outline" size="sm" type="button" disabled={busy} onClick={() => onConfirm(item.id, item.name)}>
                        {busy ? <Loader2 className="animate-spin" /> : <FileDown />}带入
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
        <div className="flex justify-end">
          <Button variant="ghost" type="button" onClick={() => onOpenChange(false)} disabled={busy}>取消</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
