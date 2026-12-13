import type { ExitReasonBreakdown } from '@/types';

/**
 * 退出原因的「模板归并」工具：策略的 close_reason 文案带逐轮数字
 * （如「移动止盈回撤5%_峰值14%」「超期持仓22日_止盈降至3%」），同一模板会
 * 派生出几十种文字变体。这里把数字归并为 N 聚合成族，族内保留逐变体明细，
 * 供回测换票轨迹 / 模拟盘策略指标共用（后端 exit_reason_detail /
 * close_reason_detail 的展示层分组，不改后端口径）。
 */

export interface ExitReasonVariant {
  /** 原始原因文案（后端聚合键）。 */
  reason: string;
  /** 展示标签：族内跨变体有差异的分段（_ 分隔），无差异时回退全文。 */
  label: string;
  detail: ExitReasonBreakdown;
}

export interface ExitReasonFamily {
  /** 数字归并后的模板键（React key / 去重用）。 */
  key: string;
  /** 族展示标签：成员间共享不变的数字保留原值，逐轮变化的数字归并为 N。 */
  label: string;
  variants: ExitReasonVariant[];
  /** 族合计（笔数累加；金额求和；avg_return 按笔数加权合并）。 */
  detail: ExitReasonBreakdown;
}

const EMPTY_DETAIL: ExitReasonBreakdown = {
  total: 0, wins: 0, losses: 0, flat: 0,
  win_pnl: 0, loss_pnl: 0, net_pnl: 0, avg_return: null,
};

const round2 = (value: number): number => Math.round(value * 100) / 100;

/** 涨红跌绿口径：盈利/正值 destructive（红）、亏损/负值 success（绿），与全站一致。 */
export const pnlToneClass = (value: number): string => (value >= 0 ? 'text-destructive' : 'text-success');

/** 模板键：所有数字 → N。「移动止盈回撤5%_峰值14%」→「移动止盈回撤N%_峰值N%」。 */
export const reasonFamilyKey = (reason: string): string => reason.replace(/\d+/g, 'N');

/** 族展示标签：同位置数字全成员一致则保留原值，否则归并为 N。 */
function familyLabel(reasons: string[]): string {
  const tokens = reasons.map((reason) => reason.split(/(\d+)/));
  const first = tokens[0];
  return first
    .map((token, index) => {
      if (!/^\d+$/.test(token)) return token;
      const values = new Set(
        tokens.filter((parts) => parts.length === first.length).map((parts) => parts[index]),
      );
      return values.size === 1 ? token : 'N';
    })
    .join('');
}

/** 变体展示标签：取族内「跨变体有差异」的分段；单一成员 / 无差异时回退全文。 */
function variantLabels(reasons: string[]): string[] {
  if (reasons.length <= 1) return reasons;
  const segments = reasons.map((reason) => reason.split('_'));
  return reasons.map((reason, index) => {
    const varying = segments[index].filter(
      (segment, i) => new Set(segments.map((parts) => parts[i] ?? '')).size > 1,
    );
    return varying.length > 0 ? varying.join('_') : reason;
  });
}

/** 族合计：金额求和；avg_return 按笔数加权（各成员均值 × 笔数 / 总笔数）。 */
function sumDetail(items: ExitReasonBreakdown[]): ExitReasonBreakdown {
  const detail = { ...EMPTY_DETAIL };
  for (const item of items) {
    detail.total += item.total;
    detail.wins += item.wins;
    detail.losses += item.losses;
    detail.flat += item.flat;
    detail.win_pnl = round2(detail.win_pnl + item.win_pnl);
    detail.loss_pnl = round2(detail.loss_pnl + item.loss_pnl);
    detail.net_pnl = round2(detail.net_pnl + item.net_pnl);
  }
  const weight = items.reduce((acc, item) => acc + (item.avg_return != null ? item.total : 0), 0);
  detail.avg_return = weight > 0
    ? items.reduce(
        (acc, item) => acc + (item.avg_return != null ? item.avg_return * item.total : 0),
        0,
      ) / weight
    : null;
  return detail;
}

/**
 * 把逐原因盈亏分解聚合成模板族：族内按笔数降序（并列按净额绝对值），
 * 族间按笔数降序。detail 为空 / 旧后端未返回时返回 []。
 */
export function groupExitReasonDetail(
  detail?: Record<string, ExitReasonBreakdown> | null,
): ExitReasonFamily[] {
  if (!detail) return [];
  const groups = new Map<string, ExitReasonVariant[]>();
  for (const [reason, item] of Object.entries(detail)) {
    const key = reasonFamilyKey(reason);
    const members = groups.get(key) ?? [];
    members.push({ reason, label: reason, detail: item });
    groups.set(key, members);
  }
  const families: ExitReasonFamily[] = [];
  for (const [key, members] of groups) {
    members.sort((a, b) =>
      b.detail.total - a.detail.total || Math.abs(b.detail.net_pnl) - Math.abs(a.detail.net_pnl),
    );
    const labels = variantLabels(members.map((member) => member.reason));
    members.forEach((member, index) => { member.label = labels[index]; });
    families.push({
      key,
      label: familyLabel(members.map((member) => member.reason)),
      variants: members,
      detail: sumDetail(members.map((member) => member.detail)),
    });
  }
  families.sort((a, b) =>
    b.detail.total - a.detail.total || Math.abs(b.detail.net_pnl) - Math.abs(a.detail.net_pnl),
  );
  return families;
}
