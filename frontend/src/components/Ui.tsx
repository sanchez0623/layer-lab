import type { ReactNode, Ref } from 'react';
import { useEffect, useRef, useState } from 'react';
import { AlertCircle, Check, ChevronDownIcon, ChevronsDownUp, ChevronsUpDown, FlaskConical, Inbox, Loader2, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge as ShadcnBadge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Switch } from '@/components/ui/switch';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';

export function PageHeader({ eyebrow, title, description, actions }: { eyebrow?: string; title: string; description: string; actions?: ReactNode }) {
  return (
    <div className="mb-3 flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
      <div className="min-w-0">
        {eyebrow && <div className="mb-1 font-mono text-[11px] font-medium tracking-[0.14em] text-primary">{eyebrow}</div>}
        <h1 className="text-[28px] font-semibold leading-tight tracking-[-0.025em] text-foreground">{title}</h1>
        <p className="mt-1 max-w-[680px] text-[13px] leading-6 text-muted-foreground">{description}</p>
      </div>
      {actions && <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

export function Panel({
  title, description, action, children, className = '', contentClassName = '', flush = false,
  collapsible = false, defaultCollapsed = false,
}: {
  title?: string;
  description?: string;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
  /** 内容区额外类名：用于让面板内容自身控制布局（如 flex 撑满高度）。 */
  contentClassName?: string;
  /** 无内边距模式：表格 / 自定义布局直接贴边。 */
  flush?: boolean;
  /** 可折叠：CardHeader 左侧（标题 + 描述）作为折叠触发器，action 仍在同一行且可独立点击。 */
  collapsible?: boolean;
  /** 初始是否收起（仅 collapsible=true 时生效，默认 false = 展开）。 */
  defaultCollapsed?: boolean;
}) {
  // 仅可折叠面板用到 open 状态（用于旋转 chevron 指示）。受控模式，避免各处再维护状态。
  const [open, setOpen] = useState(!defaultCollapsed);
  const cardClass = cn('gap-0 py-0 shadow-xs', className);
  const header = (title || description || action) && (
    <CardHeader className="mb-2.5 flex flex-row items-start justify-between gap-3 space-y-0 px-3.5 pt-3.5">
      {collapsible ? (
        <>
          <CollapsibleTrigger type="button" className="group flex min-w-0 flex-1 items-start gap-2 text-left">
            <ChevronDownIcon className={cn('mt-1 size-4 shrink-0 text-muted-foreground transition-transform', !open && '-rotate-90')} />
            <span className="min-w-0">
              {title && <CardTitle className="text-[15px] font-semibold tracking-[-0.01em] text-foreground">{title}</CardTitle>}
              {description && <CardDescription className="mt-0.5 text-[12px] leading-5">{description}</CardDescription>}
            </span>
          </CollapsibleTrigger>
          {action && <div className="flex shrink-0 items-center gap-2 text-muted-foreground">{action}</div>}
        </>
      ) : (
        <>
          <div className="min-w-0">
            {title && <CardTitle className="text-[15px] font-semibold tracking-[-0.01em] text-foreground">{title}</CardTitle>}
            {description && <CardDescription className="mt-0.5 text-[12px] leading-5">{description}</CardDescription>}
          </div>
          {action && <div className="flex shrink-0 items-center gap-2 text-muted-foreground">{action}</div>}
        </>
      )}
    </CardHeader>
  );
  const body = flush ? children : <CardContent className={cn('px-3.5 pb-3.5', contentClassName)}>{children}</CardContent>;
  if (!collapsible) {
    return <Card className={cardClass}>{header}{body}</Card>;
  }
  return (
    <Card className={cardClass}>
      <Collapsible open={open} onOpenChange={setOpen}>
        {header}
        <CollapsibleContent>{body}</CollapsibleContent>
      </Collapsible>
    </Card>
  );
}

/**
 * 参数分组外壳（v4.2.0「参数面板统一」）：回测工作台与模拟交易页共用的可折叠参数块。
 * 规范见 `docs/agents/ui-param-sections.md` §3.1。
 *
 * 约定：
 * - header 左侧（icon + title + description）**整体是一个 `type="button"` 的折叠按钮**，
 *   带 `aria-expanded` / `aria-controls`，箭头随开合旋转（收起时 `-rotate-90`）；
 * - `action` 渲染在该按钮之外（同一行右侧），可独立点击，点开关不触发折叠；
 * - 内容区复用 `@/components/ui/collapsible`，收起时**不渲染** body（不是 CSS 隐藏）；
 * - 收起态在标题下方显示 `summary`（当前值摘要），展开态显示 `description`；
 * - 组件本身不做持久化、不感知页面语义：折叠态由调用方用 `open` / `onOpenChange` 托管（§4）。
 *
 * 与 `Panel` 的关系：`ParamSection` 是新增组件，不改写也不复用 `Panel` 的折叠实现，
 * 其他页面的 `Panel` 调用点零改动。
 */
export interface ParamSectionProps {
  /** 分组 id（与 paramSections.ts 的 SectionId 对齐；手工选股卡用 'manual'）。 */
  id: string;
  /** 中文标题（与 SECTION_META.title 完全一致）。 */
  title: string;
  icon?: ReactNode;
  /** 一句语义说明；不写参数默认值（默认值写在 summary / hint 里）。 */
  description?: ReactNode;
  /** 收起态显示的「当前值摘要」（展开时隐藏，避免与 description 重复）。 */
  summary?: ReactNode;
  /** header 右侧动作槽：模块开关 / 只读 Badge / 板块 chips。 */
  action?: ReactNode;
  /** 该分组待修正的校验错误条数；>0 时 header 显示红色「N 处待修正」。 */
  errorCount?: number;
  /** default = 常规外壳；primary = 强调外壳（手工选股卡）。 */
  tone?: 'default' | 'primary';
  /** default = 常规密度；sm = 子块密度（配合 bare 化的子面板）。 */
  density?: 'default' | 'sm';
  /** 是否可折叠，默认 true。 */
  collapsible?: boolean;
  /** 非受控初始态：默认 false（展开）。受控时忽略。 */
  defaultCollapsed?: boolean;
  /** 受控展开态：由 useSectionState 托管。 */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactNode;
}

export function ParamSection({
  id, title, icon, description, summary, action, errorCount = 0,
  tone = 'default', density = 'default', collapsible = true,
  defaultCollapsed = false, open, onOpenChange, children,
}: ParamSectionProps) {
  const [uncontrolledOpen, setUncontrolledOpen] = useState(!defaultCollapsed);
  const controlled = open !== undefined;
  const isOpen = collapsible ? (controlled ? open : uncontrolledOpen) : true;
  const contentId = `param-section-${id}`;

  const handleOpenChange = (next: boolean) => {
    if (!collapsible) return;
    if (!controlled) setUncontrolledOpen(next);
    onOpenChange?.(next);
  };

  // 收起态优先显示当前值摘要；展开态显示语义说明。
  const subline = !isOpen && summary ? summary : description;
  const heading = (
    <span className="min-w-0">
      <span className="flex flex-wrap items-center gap-1.5">
        {icon}
        <span className="text-[15px] font-semibold tracking-[-0.01em] text-foreground">{title}</span>
        {errorCount > 0 && <Badge tone="red">{errorCount} 处待修正</Badge>}
      </span>
      {subline && <span className="mt-0.5 block text-[12px] leading-5 text-muted-foreground">{subline}</span>}
    </span>
  );

  const header = (
    <div className="flex flex-row items-start justify-between gap-3">
      {collapsible ? (
        <button
          type="button"
          aria-expanded={isOpen}
          aria-controls={contentId}
          onClick={() => handleOpenChange(!isOpen)}
          className="flex min-w-0 flex-1 items-start gap-2 rounded-md text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
        >
          <ChevronDownIcon className={cn('mt-0.5 size-4 shrink-0 text-muted-foreground transition-transform', !isOpen && '-rotate-90')} />
          {heading}
        </button>
      ) : (
        <div className="flex min-w-0 flex-1 items-start gap-2">{heading}</div>
      )}
      {action && <div className="flex shrink-0 items-center gap-2 text-muted-foreground">{action}</div>}
    </div>
  );

  const shellClass = cn(
    'rounded-xl border shadow-xs',
    tone === 'primary' ? 'border-primary/20 bg-accent/20' : 'border bg-card',
    density === 'sm' ? 'p-2' : 'p-3',
  );
  const bodyClass = cn('mt-2.5', density === 'sm' && 'mt-2');

  return (
    <div className={shellClass}>
      {collapsible ? (
        <Collapsible open={isOpen} onOpenChange={handleOpenChange}>
          {header}
          <div id={contentId}>
            <CollapsibleContent className={bodyClass}>{children}</CollapsibleContent>
          </div>
        </Collapsible>
      ) : (
        <>
          {header}
          <div id={contentId} className={bodyClass}>{children}</div>
        </>
      )}
    </div>
  );
}

/**
 * 分组工具栏（规范 §3.2）：全部展开 / 全部收起两个动作，放在参数区顶部（第一组之前）。
 *
 * 可用态：`allOpen === true` → 「全部展开」disabled；`allCollapsed === true` → 「全部收起」disabled；
 * 混合态两个都可用。只改折叠态，不触发保存、不重置表单。
 */
export interface SectionToolbarProps {
  /** 传入集合是否已全部展开：为 true 时「全部展开」置灰。 */
  allOpen: boolean;
  onExpandAll: () => void;
  onCollapseAll: () => void;
  /** 可选：传入集合是否已全部收起（不传时「全部收起」保持可用）。 */
  allCollapsed?: boolean;
  /** 可选右侧补充信息（如「13 组 · 6 组已展开」）。 */
  hint?: ReactNode;
  className?: string;
}

export function SectionToolbar({
  allOpen, allCollapsed = false, onExpandAll, onCollapseAll, hint, className,
}: SectionToolbarProps) {
  return (
    <div className={cn('flex flex-wrap items-center gap-2', className)}>
      <div className="flex items-center gap-1.5">
        <Button type="button" variant="outline" size="sm" className="h-8" onClick={onExpandAll} disabled={allOpen}>
          <ChevronsUpDown />全部展开
        </Button>
        <Button type="button" variant="outline" size="sm" className="h-8" onClick={onCollapseAll} disabled={allCollapsed}>
          <ChevronsDownUp />全部收起
        </Button>
      </div>
      {hint && <span className="text-[11px] text-muted-foreground">{hint}</span>}
    </div>
  );
}

export function Field({
  label, hint, error, children, className = '', wide = false, action,
}: {
  label: string;
  hint?: string;
  /** 前端校验错误：存在时优先于 hint 显示为红色提示，避免提交后才发现后端 400。 */
  error?: string;
  children?: ReactNode;
  className?: string;
  /** 名称 / 数据集等需要展示长文本的字段；默认紧凑宽度。 */
  wide?: boolean;
  /** 标签行右侧插槽：用于参数级开关（InlineSwitch），不额外占一行。 */
  action?: ReactNode;
}) {
  return (
    <div className={cn(
      'flex w-full min-w-0 shrink-0 flex-col gap-1 [&_[data-slot=input]]:h-8 [&_[data-slot=select-trigger]]:h-8',
      wide ? 'sm:max-w-[360px]' : 'sm:max-w-[200px]',
      className,
    )}>
      <span className="flex h-5 min-w-0 items-center justify-between gap-2">
        <span className="block truncate text-[13px] font-medium leading-5 text-foreground/80" title={label}>{label}</span>
        {action}
      </span>
      {children}
      {error
        ? <small className="block h-4 truncate text-[10px] leading-4 text-destructive" title={error}>{error}</small>
        : hint
          ? <small className="block h-4 truncate text-[10px] leading-4 text-muted-foreground" title={hint}>{hint}</small>
          : <small className="block h-4" aria-hidden="true" />}
    </div>
  );
}

/** 紧凑型表单栅格：固定宽度字段左对齐排布，不再把每个输入框拉满整列。 */
export function FormGrid({ children, className = '' }: { children: ReactNode; className?: string }) {
  return <div className={cn('flex flex-wrap items-start gap-x-4 gap-y-2', className)}>{children}</div>;
}

/** 模拟交易页参数统一栅格（方案 B）：与 FormGrid 并存的独立契约，不改变既有栅格行为。 */
const PARAM_GRID_COLS = 'grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4';

export interface ParamGridProps {
  children: ReactNode;
  /** 覆盖默认列模板的 Tailwind 类（如 "sm:grid-cols-2 xl:grid-cols-3"）；不传走默认 sm 2 / xl 3 / 2xl 4 列。 */
  cols?: string;
  className?: string;
}

/**
 * 参数面板统一栅格（方案 B）：`grid` 容器，行间距 10px、列间距 20px，
 * 默认响应式 sm 2 列 / xl 3 列 / 2xl 4 列（移动端 1 列）。只负责排布，不渲染外壳。
 */
export function ParamGrid({ children, cols = PARAM_GRID_COLS, className }: ParamGridProps) {
  return <div className={cn('grid gap-x-5 gap-y-2.5', cols, className)}>{children}</div>;
}

export interface SaveInlineProps {
  /** 保存进行中：显示旋转的 Loader2 +「保存中」，并强制 disabled。 */
  saving?: boolean;
  /** 有未保存改动：主色实底白字；否则为浅紫描边常态。 */
  dirty?: boolean;
  onClick: () => void;
  /** 按钮文案，默认「保存」；保存中统一显示「保存中」。 */
  label?: string;
  /** 调用方的可保存条件（校验未通过等）；saving 时无论此值如何都禁用。 */
  disabled?: boolean;
  /** 无障碍名称（如「保存止盈」）；不传时由可见文案提供。 */
  ariaLabel?: string;
}

/**
 * 行内保存按钮（方案 B）：与 32px 输入框同行等高，Check 图标 + 文案，禁止仅图标用法。
 * 常态：描边 #d9d6f5 / 底 #f7f6ff / 文字 #5046d8；dirty：主色实底白字。
 */
export function SaveInline({
  saving = false, dirty = false, onClick, label = '保存', disabled = false, ariaLabel,
}: SaveInlineProps) {
  const text = saving ? '保存中' : label.trim() || '保存';
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled || saving}
      aria-label={ariaLabel}
      aria-busy={saving || undefined}
      className={cn(
        'inline-flex h-8 shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-[7px] border px-2.5 text-[12px] font-medium leading-none outline-none transition-colors select-none focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-60',
        dirty || saving
          ? 'border-primary bg-primary text-primary-foreground hover:bg-primary/90'
          : 'border-[#d9d6f5] bg-[#f7f6ff] text-[#5046d8] hover:border-[#c9c4f0] hover:bg-[#efedff]',
      )}
    >
      {saving
        ? <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden="true" />
        : <Check className="size-3.5 shrink-0" aria-hidden="true" />}
      <span>{text}</span>
    </button>
  );
}

export function Loading({ label = '正在读取数据' }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 px-1 py-4 text-sm text-muted-foreground">
      <Loader2 className="size-4 animate-spin" />
      <span>{label}</span>
    </div>
  );
}

export function EmptyState({
  icon, title, description, action, compact = false,
}: { icon?: ReactNode; title: string; description: string; action?: ReactNode; compact?: boolean }) {
  return (
    <div className={cn('flex flex-col items-center justify-center text-center', compact ? 'gap-2 py-6' : 'gap-3 py-12')}>
      <div className="grid size-11 place-items-center rounded-xl bg-muted text-muted-foreground">{icon || <Inbox className="size-6" />}</div>
      <h3 className="text-[15px] font-semibold text-foreground">{title}</h3>
      <p className="max-w-md text-[13px] leading-6 text-muted-foreground">{description}</p>
      {action}
    </div>
  );
}

export function ErrorBanner({ message, onRetry, onClose }: { message: string; onRetry?: () => void; onClose?: () => void }) {
  return (
    <Alert variant="destructive" className="mb-3">
      <AlertCircle />
      <AlertTitle>操作未完成</AlertTitle>
      <AlertDescription>{message}</AlertDescription>
      {(onRetry || onClose) && (
        <div className="col-start-2 mt-2 flex items-center gap-2">
          {onRetry && <Button variant="outline" size="sm" onClick={onRetry}>重试</Button>}
          {onClose && <Button variant="ghost" size="icon-sm" onClick={onClose} aria-label="关闭提示"><X /></Button>}
        </div>
      )}
    </Alert>
  );
}

export function SyntheticNotice({ compact = false }: { compact?: boolean }) {
  return (
    <span className={cn('inline-flex items-center gap-1 rounded-md border border-warning/25 bg-warning/10 px-1.5 py-0.5 text-[11px] font-medium text-warning', compact && 'text-[11px]')}>
      <FlaskConical className="size-3" />合成行情，仅用于功能验证
    </span>
  );
}

const badgeToneClass: Record<string, string> = {
  neutral: 'border-border bg-muted text-muted-foreground',
  indigo: 'border-primary/20 bg-accent text-accent-foreground',
  red: 'border-destructive/20 bg-destructive/10 text-destructive',
  green: 'border-success/20 bg-success/10 text-success',
  amber: 'border-warning/20 bg-warning/10 text-warning',
};

export function Badge({ children, tone = 'neutral', title, className }: { children: ReactNode; tone?: 'neutral' | 'indigo' | 'red' | 'green' | 'amber'; title?: string; className?: string }) {
  return <ShadcnBadge variant="outline" title={title} className={cn('h-5 rounded-md px-2 font-medium', badgeToneClass[tone], className)}>{children}</ShadcnBadge>;
}

/**
 * 列表里的长文本单元格：宽度封顶 + 省略号截断，真实内容不换行挤压邻列；
 * 悬停时用浮动气泡（portal 渲染，不会被表格横向滚动容器裁剪）显示全文。
 * 只有内容确实被截断时才弹气泡，短文本悬停不打扰。
 */
export function TruncatedText({
  text, className, maxWidthClass = 'max-w-[240px]', side = 'top', align = 'start', tooltipClassName,
}: {
  text?: string | null;
  /** 文本自身的样式（字号 / 字重 / 颜色）。 */
  className?: string;
  /** 截断宽度上限，默认 240px；不同表格按列宽调整。 */
  maxWidthClass?: string;
  side?: 'top' | 'bottom' | 'left' | 'right';
  align?: 'start' | 'center' | 'end';
  tooltipClassName?: string;
}) {
  const value = String(text ?? '').trim();
  const ref = useRef<HTMLSpanElement | null>(null);
  // 是否真被截断（scrollWidth > clientWidth）：决定气泡要不要弹。
  // 用 ResizeObserver 在布局阶段判定，而不是等悬停——悬停时再翻状态，
  // tooltip 会错过那次 enter 事件而不弹（2026-12-18 实测踩坑）。
  const [truncated, setTruncated] = useState(false);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => setTruncated(element.scrollWidth > element.clientWidth + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [value, maxWidthClass]);
  if (!value) return <span className="text-muted-foreground">—</span>;
  return (
    <Tooltip disabled={!truncated}>
      <TooltipTrigger
        // Trigger 的类型按默认渲染的 <button> 推导，这里 render 成 <span>，
        // 所以对 ref 做一次窄化断言（运行时挂到的就是那个 span）。
        ref={ref as Ref<HTMLButtonElement>}
        delay={200}
        render={<span className={cn('block w-full truncate', maxWidthClass, className)} />}
      >
        {value}
      </TooltipTrigger>
      <TooltipContent
        side={side}
        align={align}
        className={cn('max-w-[420px] whitespace-pre-wrap break-words text-left leading-5', tooltipClassName)}
      >
        {value}
      </TooltipContent>
    </Tooltip>
  );
}

/**
 * 分段控件（Segmented）：少量互斥选项的行内切换，风格与模拟盘页一致。
 * 按钮一律 type="button"，避免嵌入 <form> 时误触发表单提交。
 */
export function Segmented({
  options, value, onChange, disabled = false, ariaLabel, className,
}: {
  options: Array<{ value: string; label: string; icon?: ReactNode; title?: string }>;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  ariaLabel?: string;
  className?: string;
}) {
  return (
    <div role="group" aria-label={ariaLabel} className={cn('inline-flex gap-0.5 rounded-lg bg-muted p-0.5', disabled && 'opacity-60', className)}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          disabled={disabled}
          title={option.title}
          aria-pressed={value === option.value}
          onClick={() => onChange(option.value)}
          className={cn(
            'inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] transition-colors',
            value === option.value ? 'bg-card text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground',
            disabled && 'cursor-not-allowed',
          )}
        >
          {option.icon}{option.label}
        </button>
      ))}
    </div>
  );
}

export function TableEmpty({ colSpan, message = '暂无记录', action }: { colSpan: number; message?: string; action?: ReactNode }) {
  return (
    <tr>
      <td colSpan={colSpan}>
        <div className="flex h-24 flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
          <span className="flex items-center gap-2"><Inbox className="size-4" />{message}</span>
          {action && <div className="flex items-center gap-2">{action}</div>}
        </div>
      </td>
    </tr>
  );
}

export function Metric({ label, value, sub, tone = '', icon, title }: { label: string; value: ReactNode; sub?: ReactNode; tone?: 'positive' | 'negative' | ''; icon?: ReactNode; title?: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5 rounded-lg border border-border bg-card px-3 py-2.5 shadow-xs" title={title}>
      <div className="flex items-center justify-between gap-2 text-[11px] font-medium text-muted-foreground">{label}{icon}</div>
      <div className={cn('font-mono text-lg font-medium tracking-tight text-foreground', tone === 'positive' && 'text-destructive', tone === 'negative' && 'text-success')}>{value}</div>
      {sub && <div className="truncate text-[10px] text-muted-foreground">{sub}</div>}
    </div>
  );
}

export function MetricGrid({ children, columns = 4, className = '' }: { children: ReactNode; columns?: 4 | 6; className?: string }) {
  return (
    <div className={cn('mb-2.5 grid gap-2', columns === 6 ? 'grid-cols-1 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-6' : 'grid-cols-1 sm:grid-cols-2 md:grid-cols-4', className)}>
      {children}
    </div>
  );
}

export function StatusBadge({ status }: { status?: string }) {
  const value = String(status || '').toLowerCase();
  const tone = value === 'completed' || value === 'closed' || value === 'active' ? 'green'
    : value === 'failed' || value === 'rejected' ? 'red'
      : value === 'running' || value === 'armed' ? 'indigo'
        : 'neutral';
  return <Badge tone={tone}>{status || '—'}</Badge>;
}

/**
 * 下拉选择框：原生 `<select>`（浏览器/系统渲染弹出菜单，无 portal 定位，
 * 不会出现错位/裁剪/打不开问题）。用于短选项列表（2~5 项）。
 * 保持与 Base UI Select 相同的 props 签名，调用点零改动。
 */
export function SelectField({
  value, onValueChange, options, placeholder = '请选择', className = '', ariaLabel, disabled = false,
}: {
  value: string;
  onValueChange: (value: string) => void;
  options: Array<{ value: string; label: string; disabled?: boolean }>;
  placeholder?: string;
  className?: string;
  ariaLabel?: string;
  disabled?: boolean;
}) {
  return (
    <div className={cn('relative w-full', className)}>
      <select
        value={value}
        onChange={(event) => onValueChange(event.target.value)}
        disabled={disabled}
        aria-label={ariaLabel}
        className={cn(
          'h-8 w-full cursor-pointer appearance-none rounded-lg border border-input bg-transparent pl-2.5 pr-8 text-sm outline-none transition-colors',
          'focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50',
          'disabled:cursor-not-allowed disabled:opacity-50',
          'dark:bg-input/30 dark:hover:bg-input/50',
        )}
      >
        {!value && <option value="" disabled hidden>{placeholder}</option>}
        {options.map((option) => <option key={option.value} value={option.value} disabled={option.disabled}>{option.label}</option>)}
      </select>
      <ChevronDownIcon className="pointer-events-none absolute right-2 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
    </div>
  );
}

/**
 * 下拉筛选：首项固定「全部」，内部用 ``__all__`` 哨兵映射空串。
 * Base UI Select 的 value 需要非空值，故空筛选态用哨兵表示（与全站 ``__none__`` 用法一致）。
 */
export function FilterSelect({
  value, onValueChange, options, allLabel = '全部', ariaLabel, className = '', disabled = false,
}: {
  value: string;
  onValueChange: (value: string) => void;
  options: Array<{ value: string; label: string; disabled?: boolean }>;
  allLabel?: string;
  ariaLabel?: string;
  className?: string;
  disabled?: boolean;
}) {
  return (
    <SelectField
      value={value || '__all__'}
      onValueChange={(next) => onValueChange(next === '__all__' ? '' : next)}
      options={[{ value: '__all__', label: allLabel }, ...options]}
      ariaLabel={ariaLabel}
      className={className}
      disabled={disabled}
    />
  );
}

export function SwitchRow({
  label, description, checked, onCheckedChange, className = '', disabled = false,
}: {
  label: string;
  description?: string;
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  className?: string;
  disabled?: boolean;
}) {
  return (
    <label className={cn('flex cursor-pointer items-center justify-between gap-4 rounded-lg border bg-card px-3 py-2.5', disabled && 'opacity-60', className)}>
      <span className="min-w-0">
        <strong className="block text-[13px] font-medium text-foreground">{label}</strong>
        {description && <small className="mt-0.5 block text-[11px] text-muted-foreground">{description}</small>}
      </span>
      <Switch checked={checked} onCheckedChange={onCheckedChange} disabled={disabled} />
    </label>
  );
}

/** 参数级小开关：贴在 Field 标签行右侧，不占额外高度。
 *
 * 规则：大模块开关（整块功能启停）继续用 SwitchRow；单个参数/条件的开关用本组件。
 * ``label`` 只放极短说明（如「双均线」「并存」），完整语义放 ``title`` 悬停提示。
 */
export function InlineSwitch({
  checked, onCheckedChange, label, title, disabled = false,
}: {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  label?: string;
  title?: string;
  disabled?: boolean;
}) {
  return (
    <span
      className={cn('inline-flex shrink-0 items-center gap-1.5', disabled && 'opacity-60')}
      title={title}
    >
      {label && <span className="text-[10px] leading-4 text-muted-foreground">{label}</span>}
      <Switch
        size="sm"
        checked={checked}
        onCheckedChange={onCheckedChange}
        disabled={disabled}
        aria-label={title || label}
      />
    </span>
  );
}
