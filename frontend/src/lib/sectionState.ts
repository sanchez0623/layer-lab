import { useCallback, useEffect, useMemo, useState } from 'react';
import { SECTION_META, type SectionId } from './paramSections';

/**
 * 参数分组的折叠状态持久化（v4.2.0「参数面板统一」）。
 *
 * 规范见 `docs/agents/ui-param-sections.md` §4：
 * - 键格式固定为 `layerlab:ui:param-sections:v1:<scope>`，两页互不干扰；
 * - 值是 `{ [sectionId]: boolean }`，`true = 展开`，只认布尔值；
 * - 缺省键按 `SECTION_META[id].defaultCollapsed` 回落（新增分组回落默认，已删分组键自然丢弃）；
 * - localStorage 任何异常（隐私模式 / 配额 / 被禁用 / JSON 损坏）一律静默降级为内存态。
 *
 * 折叠是**纯 UI 状态**：不写后端、不触发配置保存、不重置表单。
 */
export type SectionScope = 'backtest' | 'paper';

/** 键为分组 id，true = 展开；缺省键按 `SECTION_META.defaultCollapsed` 回落。 */
export type SectionState = Partial<Record<SectionId, boolean>>;

const STORAGE_PREFIX = 'layerlab:ui:param-sections:v1';

/** 存储键：`layerlab:ui:param-sections:v1:<scope>`。 */
export const sectionStateKey = (scope: SectionScope): string => `${STORAGE_PREFIX}:${scope}`;

let warnedStorageFailure = false;

/** 存储不可用只提示一次（不弹 toast、不抛错、不阻塞渲染）。 */
function warnStorageFailureOnce(): void {
  if (warnedStorageFailure) return;
  warnedStorageFailure = true;
  console.warn('[sectionState] 折叠状态无法读写 localStorage，已降级为内存态（本次会话内照常生效）。');
}

/** 取 localStorage：SSR / 测试环境或浏览器禁用时返回 null（不抛错）。 */
function safeStorage(): Storage | null {
  try {
    if (typeof window === 'undefined') return null;
    return window.localStorage ?? null;
  } catch {
    warnStorageFailureOnce();
    return null;
  }
}

/** 按注册表默认折叠态构造：展开态 = `!defaultCollapsed`（纯函数）。 */
export function defaultSectionState(ids: readonly SectionId[]): SectionState {
  const state: SectionState = {};
  for (const id of ids) state[id] = !SECTION_META[id].defaultCollapsed;
  return state;
}

/**
 * 把 localStorage 读到的任意值合并成完整状态（纯函数，不读写存储）：
 * - 缺省键 / 非布尔值 / 非对象入参 → 回落 `defaultCollapsed`；
 * - 存储里有但本次 `ids` 没有的孤儿键 → 丢弃（下次保存只写当前 ids 的键集）。
 */
export function mergeSectionState(ids: readonly SectionId[], stored: unknown): SectionState {
  const state = defaultSectionState(ids);
  if (!stored || typeof stored !== 'object' || Array.isArray(stored)) return state;
  const record = stored as Record<string, unknown>;
  for (const id of ids) {
    const value = record[id];
    if (typeof value === 'boolean') state[id] = value;
  }
  return state;
}

/** 读：解析失败 / 存储不可用一律回落默认态，不抛错。 */
export function loadSectionState(scope: SectionScope, ids: readonly SectionId[]): SectionState {
  const storage = safeStorage();
  if (!storage) return defaultSectionState(ids);
  try {
    const raw = storage.getItem(sectionStateKey(scope));
    if (!raw) return defaultSectionState(ids);
    return mergeSectionState(ids, JSON.parse(raw) as unknown);
  } catch {
    warnStorageFailureOnce();
    return defaultSectionState(ids);
  }
}

/** 写：try/catch 静默失败（隐私模式 / 配额 / 被禁用）。 */
export function saveSectionState(scope: SectionScope, state: SectionState): void {
  const storage = safeStorage();
  if (!storage) return;
  try {
    storage.setItem(sectionStateKey(scope), JSON.stringify(state));
  } catch {
    warnStorageFailureOnce();
  }
}

export interface SectionStateHandle {
  state: SectionState;
  /** `state[id]` 缺省时回落 `!SECTION_META[id].defaultCollapsed`。 */
  isOpen: (id: SectionId) => boolean;
  setOpen: (id: SectionId, open: boolean) => void;
  toggle: (id: SectionId) => void;
  /** 批量展开（提交校验失败时展开出错分组）。 */
  expand: (ids: readonly SectionId[]) => void;
  expandAll: () => void;
  collapseAll: () => void;
  /** 传入集合是否已全部展开（给 `SectionToolbar` 的 `allOpen` 用）。 */
  allOpen: boolean;
  /** 传入集合是否已全部收起（给 `SectionToolbar` 的 `allCollapsed` 用）。 */
  allCollapsed: boolean;
}

/**
 * 折叠状态 Hook：挂载时读一次 localStorage，之后每次变更立即写回。
 *
 * `ids` 传**页面注册表全集**（回测 `BACKTEST_SECTIONS` / 模拟盘 `PAPER_SECTIONS`）：
 * 条件渲染只影响显示，不影响状态集合与 `allOpen` 计算，避免切模式后折叠态丢失。
 */
export function useSectionState(scope: SectionScope, ids: readonly SectionId[]): SectionStateHandle {
  const [state, setState] = useState<SectionState>(() => loadSectionState(scope, ids));
  // ids 是模块级常量数组，用字符串键做依赖，避免调用方每次传新数组导致重复合并。
  const idsKey = ids.join('|');

  // scope / 注册表变化时与已有状态合并：新增分组回落默认，孤儿键丢弃。
  useEffect(() => {
    setState((previous) => mergeSectionState(ids, previous));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- ids 的语义由 idsKey 表达
  }, [scope, idsKey]);

  // 每次变更立即同步写回（不 debounce）；首帧写回的是刚读到的状态，语义上是无操作。
  useEffect(() => {
    saveSectionState(scope, state);
  }, [scope, state]);

  const isOpen = useCallback(
    (id: SectionId) => state[id] ?? !SECTION_META[id].defaultCollapsed,
    [state],
  );

  const setOpen = useCallback((id: SectionId, open: boolean) => {
    setState((previous) => (previous[id] === open ? previous : { ...previous, [id]: open }));
  }, []);

  const toggle = useCallback((id: SectionId) => {
    setState((previous) => ({ ...previous, [id]: !(previous[id] ?? !SECTION_META[id].defaultCollapsed) }));
  }, []);

  const expand = useCallback((targets: readonly SectionId[]) => {
    setState((previous) => {
      const next: SectionState = { ...previous };
      for (const id of targets) next[id] = true;
      return next;
    });
  }, []);

  const expandAll = useCallback(() => {
    setState((previous) => {
      const next: SectionState = { ...previous };
      for (const id of ids) next[id] = true;
      return next;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- ids 的语义由 idsKey 表达
  }, [idsKey]);

  const collapseAll = useCallback(() => {
    setState((previous) => {
      const next: SectionState = { ...previous };
      for (const id of ids) next[id] = false;
      return next;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- ids 的语义由 idsKey 表达
  }, [idsKey]);

  const allOpen = useMemo(() => ids.every((id) => state[id] ?? !SECTION_META[id].defaultCollapsed), [ids, state]);
  const allCollapsed = useMemo(() => ids.every((id) => !(state[id] ?? !SECTION_META[id].defaultCollapsed)), [ids, state]);

  return { state, isOpen, setOpen, toggle, expand, expandAll, collapseAll, allOpen, allCollapsed };
}
