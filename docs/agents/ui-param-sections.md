# 参数面板统一规范（分组 / ParamSection / 折叠持久化 / 账户轨止盈 / 模拟盘分页）

> **何时读我：改「回测工作台」或「模拟交易」页的参数面板、新增/调整参数分组、改折叠行为、
> 改账户轨止盈口径、改模拟盘订单/成交/提现列表，或评审以上改动时。**
>
> 本文是 **v4.2.0「参数面板统一」重构的唯一规范来源**：实现（T2~T6）与评审（T8~T10）
> 都按本文逐条对表，本文不含待定项。与本文冲突的旧注释/旧任务描述，一律以本文为准。

## 0. 适用范围与落地文件

| 层 | 文件 | 规范条目 |
|---|---|---|
| 后端 | `backend/app/strategy.py`（`_effective_take_profits` / `_risk_requests`） | §5 |
| 后端 | `backend/app/domain.py`（`StrategyConfig.from_dict` / `from_snapshot`） | §5.5 |
| 后端 | `backend/app/main.py`（`AccountConfigRequest` / `_paper_state_response` / 三个分页端点） | §5.6、§6 |
| 前端共享 | `frontend/src/components/Ui.tsx`（`ParamSection` / `SectionToolbar`） | §3 |
| 前端共享 | `frontend/src/lib/paramSections.ts`（分组注册表）、`frontend/src/lib/sectionState.ts`（折叠持久化） | §1、§2、§4 |
| 前端页面 | `frontend/src/pages/BacktestPage.tsx`（回测工作台）、`frontend/src/pages/PaperPage.tsx`（模拟交易） | §2、§6.5 |
| 前端页面 | `frontend/src/lib/api.ts`、`frontend/src/types.ts`（分页方法与类型） | §6.5 |

术语：**分组（section）** = 一个可折叠的参数块；**注册表** = `paramSections.ts` 里的
`SECTION_META` / `BACKTEST_SECTIONS` / `PAPER_SECTIONS`；**折叠态** = 展开/收起（纯前端 UI 状态，
不写后端、不影响参数值）。

---

## 1. 统一分组清单（13 组）

分组 id 是**跨页共享的语义键**（回测与模拟盘同一语义用同一 id），不是页面前缀；两页的差异
只体现在「渲染哪些组、按什么顺序渲染」。

### 1.1 分组概览（id / 中文标题 / 默认折叠 / 两页渲染）

| 序 | id | 中文标题 | 默认态 | 回测工作台 | 模拟交易 |
|---|---|---|---|---|---|
| 1 | `t` | 做 T（日内做差价） | 展开 | ✅ | ✅ |
| 2 | `reverse-t` | 逆 T（先卖后买） | 收起 | ✅ | ✅ |
| 3 | `installment` | 加仓（16 笔） | 展开 | ✅ | ✅ |
| 4 | `take-profit` | 止盈（价格轨 / 账户轨 / Trailing） | 展开 | ✅ | ✅ |
| 5 | `holding` | 超期与最大持仓 | 收起 | ✅ | ✅ |
| 6 | `stop-loss` | 止损 | 收起 | ✅ | ✅ |
| 7 | `risk-volume` | 量价背离（缩量口径） | 收起 | ✅ | ✅ |
| 8 | `etf-beta` | ETF beta 腿 | 展开 | ✅ | ✅ |
| 9 | `repo` | 闲置资金逆回购 | 收起 | ✅ | ✅ |
| 10 | `withdraw` | 盈利提现 | 收起 | ✅ | ✅ |
| 11 | `friction` | 交易摩擦与撮合 | 收起 | ✅ | ✅ |
| 12 | `screener` | 选股漏斗 | 展开 | ✅（仅自动选股） | — |
| 13 | `accounts` | 多账户并行 | 展开 | ✅（仅自动选股） | — |

**默认折叠集合（硬口径）**

- **核心展开（6 组）**：`t` / `installment` / `take-profit` / `etf-beta` / `screener` / `accounts`。
- **次要收起（7 组）**：`reverse-t` / `holding` / `stop-loss` / `risk-volume` / `repo` / `withdraw` / `friction`。

实现上就是 `SECTION_META[id].defaultCollapsed`：核心组为 `false`，次要组为 `true`；
`defaultSectionState()` 与「新增/已删分组回落」都只认这个字段（见 §4.2）。

> ⚠️ 分组总数以本文 **13 组**为准。T5 任务描述里的「12 个 ParamSection」是笔误，
> 回测页按 13 组渲染（`screener` / `accounts` 仅自动选股模式渲染，见 §2）。

### 1.2 每个分组覆盖的字段清单

「UI 字段」= 该分组在页面上可编辑的字段；「同组内部字段」= 语义属于该分组、但当前不暴露控件
（仍必须登记在 `fallbackConfig` / `types.ts`，见 `config-field-sync.md`）。

#### 1.2.1 `t` — 做 T（日内做差价）

- **UI 字段**：`enable_t`（模块开关）、`t_target_net_spread`、`t_exit_cutoff`、`t_exit_cutoff_day`、
  `t_min_amplitude`、`t_min_turnover`、`t_max_turnover`、`t_min_expected_net_spread`、
  `t_min_base_entries`、`t_daily_count`、`t_deep_drop_pct`
- **同组内部字段**：`t_entry_start`、`t_stop_loss_pct`、`t_order_amount`、`limit_pct`

#### 1.2.2 `reverse-t` — 逆 T（先卖后买）

- **UI 字段**：`enable_reverse_t`（模块开关）、`reverse_t_target_net_spread`、`reverse_t_stop_loss_pct`、
  `reverse_t_exit_cutoff`、`reverse_t_entry_start`、`reverse_t_rally_pct`、`reverse_t_daily_count`、
  `reverse_t_max_gap_ratio`、`reverse_t_daily_loss_cap`

#### 1.2.3 `installment` — 加仓（16 笔）

- **UI 字段**：`installment_pattern`（四选一卡片）、`installment_scale_mode`、`installment_scale_floor`、
  `max_stock_position_amount`（仅 `equity` 口径渲染）、`right_drawdown_max_adds`、`right_drawdown_gap_days`
- **同组内部字段**：`installment_amounts`、`add_tier_strict`（由 `installment_pattern` 派生）、
  `oversold_volume_ratio`、`a3_require_new_low`、`min_add_gap_days`、`right_drawdown`、`max_invested_pct`

#### 1.2.4 `take-profit` — 止盈（价格轨 / 账户轨 / Trailing）

- **UI 字段**：`price_take_profit`、`account_take_profit`、`trailing_take_profit_enabled`（模块开关）、
  `trailing_drawdown_pct`、`trailing_atr_adaptive`（参数级 `InlineSwitch`）、`trailing_atr_cap`
- **同组内部字段**：`price_armed`、`price_disarm`
- **注意**：模拟盘侧「达标转 Trailing」整块并入本组（原独立面板取消），两个止盈字段各自带保存按钮。

#### 1.2.5 `holding` — 超期与最大持仓

- **UI 字段**：`max_holding_mode`、`max_holding_days`、`holding_tp_override`（仅 `tp_override` 模式渲染）、
  `force_exit_holding_days`
- **合并口径**：模拟盘原「超期未 arm 处理」与「最大持仓天数（强制清仓）」两个面板合并为本组，
  两个子块各自保留原有保存按钮与后端调用（语义零改动）。

#### 1.2.6 `stop-loss` — 止损

- **UI 字段**：`stop_loss_mode`、`stop_loss_pct`（`fixed` 模式）、`stop_loss_atr_mult` /
  `stop_loss_atr_floor` / `stop_loss_atr_cap`（`atr` 模式）
- **同组内部字段**：`stop_loss_anchor`、`deep_loss_threshold`、`atr_period`（与 trailing 共用）

#### 1.2.7 `risk-volume` — 量价背离（缩量口径）

- **UI 字段**：`risk_volume_caliber`、`risk_volume_ratio`
- **同组内部字段**：`divergence_ticks`、`vwap_drawdown`（Armed 区间辅助清仓的两个阈值）

#### 1.2.8 `etf-beta` — ETF beta 腿

- **UI 字段**：`etf_beta_enabled`（模块开关）、`etf_symbol`、`etf_position_pct`、`etf_entry_ma_days`、
  `etf_exit_ma_days`、`etf_hard_stop_pct`、`etf_entry_max_deviation`、`etf_reentry_cooldown_days`、
  `etf_beta_coexist`、`etf_entry_require_exit_ma`、`etf_defensive_enabled`、`etf_defensive_exit_ma_days`、
  `etf_defensive_exit_ma_enabled`、`etf_defensive_hard_stop_pct`、`etf_defensive_hard_stop_enabled`、
  `etf_defensive_symbols`、`etf_defensive_budget_pct`
- **模拟盘差异**：补位腿（`etf_defensive_*`）当前只在回测页可调；模拟盘本组只渲染主腿字段。

#### 1.2.9 `repo` — 闲置资金逆回购

- **UI 字段**：`idle_cash_repo_enabled`（模块开关）、`repo_yield_min`、`repo_yield_max`

#### 1.2.10 `withdraw` — 盈利提现

- **UI 字段**：`withdraw_mode`、`withdraw_method`、`withdraw_ratio`、`withdraw_fixed_amount`、
  `withdraw_skip_when_no_profit`

#### 1.2.11 `friction` — 交易摩擦与撮合

- **UI 字段**：`commission_rate`、`min_commission`、`stamp_tax_rate`、`handling_fee_rate`、
  `regulatory_fee_rate`、`transfer_fee_rate`、`slippage_bps`、`volume_participation`、
  `slippage_model`、`impact_coefficient`
- **模拟盘差异**：本组在模拟盘 = 原「交易费用配置」面板 + 从做 T 面板拆出的滑点模型/冲击系数。
  模拟盘页的 `FeeConfigPanel` 传 `scope="account"`（v4.7.0 起）：面板读写的是**当前模拟账户自己的**
  费率（账户 config 快照，跟随账户切换 / 回测导入覆盖 / 重置同步），只有「保存到当前账户」按钮；
  回测/选股页仍是 `scope="global"`（默认）的全局费率编辑 + 「保存为全局默认 / 恢复默认 / 应用到当前账户」。

#### 1.2.12 `screener` — 选股漏斗

- **字段来源**：`ScreenerConfig`（`boards` / `chg20_max` / `week52_drawdown` / `l1_above_ma20` /
  `l1_stabilize_days` / `l1_min_rebound` / `day_change_max` / `min_amount` / `min_avg_amount_20d` /
  `min_listing_sessions` / `exclude_st` / `exclude_delisting` / `exclude_unprofitable_u` /
  `enable_fundamental_veto` / `max_deep_checks` / `blacklist`），由 `ScreenerConfigPanel` 渲染。
- **附带的 `StrategyConfig` 字段（实时重筛口径，v4.3.0 起）**：`realtime_rescreen`（`InlineSwitch`）、
  `block_same_day_stop_reentry`（`InlineSwitch`）、`l3_intraday_mode`（`SelectField`）——
  由 `BacktestPage` 在 `ScreenerConfigPanel` 之后额外渲染，并登记在 `SECTION_META.screener.fields`
  （`errorCount` 照常按 `fields` 统计）；模拟盘无 `screener` 分组，这三个字段在模拟盘挂在「池内轮动」卡片上。
- **归属**：`SECTION_META.fields` 只登记上面三个 `StrategyConfig` 字段；`ScreenerConfig` 字段不进
  `fields`（不走 `configIssues`）。
- **渲染条件**：仅回测「自动选股（漏斗轮动）」模式渲染；手工选股模式不渲染。

#### 1.2.13 `accounts` — 多账户并行（**非 `StrategyConfig`**）

- **字段来源**：请求级数组 `BacktestAccountInput { name, initial_cash, pick_index }`（1~5 个），
  不是策略字段；`SECTION_META.fields` 留空数组，`errorCount` 恒为 0。
- **渲染条件**：仅回测「自动选股（漏斗轮动）」模式渲染；模拟盘不渲染。

---

## 2. 两页渲染顺序

两页都必须**按注册表顺序渲染**，不得各写一套顺序（评审按本节逐条对表）。

### 2.1 回测工作台（`BacktestPage.tsx`）

- 顺序：`1 t` → `2 reverse-t` → `3 installment` → `4 take-profit` → `5 holding` → `6 stop-loss`
  → `7 risk-volume` → `8 etf-beta` → `9 repo` → `10 withdraw` → `11 friction` → `12 screener`
  → `13 accounts`。
- 自动选股模式：13 组全渲染（`screener` / `accounts` 位于参数区尾部）。
- 手工选股模式：渲染 1~11 组 + 手工选股卡（§3.5），`screener` / `accounts` 不渲染。
- 参数区顶部（第一组之前）渲染 `SectionToolbar`（全部展开 / 全部收起）。
- 外壳：`Panel` 带 `title="实验配置"` + 模式说明文案 + `action={<Segmented 选股方式>}`；
  原「01 实验配置」编号头与手写「策略参数」折叠按钮全部删除。

### 2.2 模拟交易（`PaperPage.tsx`）

- 顺序：`1 t` → `2 reverse-t` → `3 installment` → `4 take-profit` → `5 holding` → `6 stop-loss`
  → `7 risk-volume` → `8 etf-beta` → `9 repo` → `10 withdraw` → `11 friction`
  （即 `PAPER_SECTIONS`，共 11 组，`screener` / `accounts` 不适用）。
- **渲染条件**：前 9 个策略分组（`t` / `reverse-t` / `installment` / `take-profit` / `holding` /
  `stop-loss` / `risk-volume` / `etf-beta` / `repo`）及配置区顶部的 `SectionToolbar` 仅在
  `account.auto_strategy` 为 `true` 时渲染；`withdraw` 与 `friction` 常显（与旧版「盈利提现」
  「交易费用配置」面板始终可见一致），`friction` 内的滑点模型 / 冲击系数子块受同一
  `auto_strategy` 门控。
- 配置区顶部渲染 `SectionToolbar`。
- 巨型「做 T 止盈与截止」面板**必须拆开**：`t_target_net_spread` / `t_exit_cutoff` /
  `t_exit_cutoff_day` / 四阈值 / `t_min_base_entries` / `t_daily_count` / `t_deep_drop_pct` 留在 `t`；
  `risk_volume_caliber` / `risk_volume_ratio` 进 `risk-volume`；`slippage_model` /
  `impact_coefficient` 进 `friction`；`idle_cash_repo_*` / `repo_yield_*` 进 `repo`。
- 「超期未 arm 处理」+「最大持仓天数」合并为 `holding`；「达标转 Trailing」并入 `take-profit`。
- `take-profit` 内新增「价格轨止盈（%）」「账户轨止盈（%）」两个独立可编辑字段
  （`NumberInput` + 各自保存按钮，走 `POST /api/paper/accounts/{id}/config`）。

---

## 3. `ParamSection` 与 `SectionToolbar` 组件 API

### 3.1 `ParamSection`（`frontend/src/components/Ui.tsx`）

```ts
export interface ParamSectionProps {
  /** 分组 id（与 paramSections.ts 的 SectionId 对齐；手工选股卡用 'manual'）。 */
  id: string;
  /** 中文标题（与 SECTION_META.title 完全一致）。 */
  title: string;
  icon?: ReactNode;
  /** 一句语义说明；不写参数默认值（默认值写在 summary / hint 里）。 */
  description?: ReactNode;
  /** 收起态显示的「当前值摘要」，见 §3.3 第 4 条。 */
  summary?: ReactNode;
  /** header 右侧动作槽：模块开关 / 只读 Badge，见 §3.3 第 1 条。 */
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
```

渲染要求：

- header 左侧（`icon` + `title` + `description`）**整体是一个 `type="button"` 的折叠按钮**，
  带 `aria-expanded={open}` 与 `aria-controls={内容区 id}`；箭头（`ChevronDownIcon`）随开合旋转
  （收起时 `-rotate-90`）。
- `action` 渲染在该按钮**之外**（同一行右侧），可独立点击；点开关不触发折叠。
- 内容区复用 `@/components/ui/collapsible` 的 `Collapsible` / `CollapsibleContent`；
  收起时**不渲染** body（不是 CSS 隐藏），且不销毁页面状态（参数值由父级 state 持有）。
- `tone="primary"` 外壳：`border-primary/20 bg-accent/20`；`tone="default"`：`border bg-card`。
- `density="sm"`：内边距收紧（`p-2` 级），供 `bare` 子面板（§3.4）嵌入。
- 组件本身**不做持久化**、不读 `localStorage`、不感知页面语义；折叠态一律由调用方通过
  `open` / `onOpenChange` 托管（§4）。
- `Panel` 组件（含其 `collapsible` / `defaultCollapsed`）保持原有 API 与行为**不变**：
  `ParamSection` 是新增组件，不改写也不复用 `Panel` 的折叠实现；其他页面
  （DataPage / ScreenerPage / StrategyPage / 报告详情等）的 `Panel` 调用点零改动。

### 3.2 `SectionToolbar`

```ts
export interface SectionToolbarProps {
  /** 传入集合是否已全部展开：为 true 时「全部展开」置灰。 */
  allOpen: boolean;
  /** 附加可选：传入集合是否已全部收起（为 true 时「全部收起」置灰）；不传时由组件按 allOpen 与混合态推断。 */
  allCollapsed?: boolean;
  onExpandAll: () => void;
  onCollapseAll: () => void;
  /** 可选右侧补充信息（如「13 组 · 6 组已展开」）。 */
  hint?: ReactNode;
  className?: string;
}
```

- 两个动作按钮固定文案：「全部展开」「全部收起」，`type="button"`。
- 可用态：`allOpen === true` → 「全部展开」`disabled`；传入集合全部收起 → 「全部收起」`disabled`；
  混合态两个都可用。判空逻辑用 `aria-pressed` 之外的纯 `disabled`，不做二次推断。
- v4.2.0 实现附加了可选字段 `allCollapsed`（`SectionToolbar` 与 `SectionStateHandle` 各一处）：
  不传/不用不影响上述规范行为，属对规范的**向后兼容扩展**。
- 工具栏只改折叠态，不触发保存、不重置表单。

### 3.3 交互规则（逐条）

1. **模块开关只出现在 header action 槽**：整块功能启停（`enable_t`、`enable_reverse_t`、
   `etf_beta_enabled`、`idle_cash_repo_enabled`、`trailing_take_profit_enabled`）在 header 右侧
   放**裸 `<Switch>`**（可配 ≤6 字极短标签，如「启用」），**不再用 `SwitchRow`**（它自带整行边框）。
   一个分组内同一个开关只出现一次；body 内不得再出现同义 `SwitchRow`（评审会 grep 重复开关）。
2. **关闭模块用 `fieldset` 置灰，不隐藏**：页面在 body 内包一层
   `<fieldset disabled={!moduleEnabled} className="m-0 min-w-0 border-0 p-0">`。
   关闭后：参数值保留、控件置灰、布局不跳动、summary 仍显示当前值、header 开关仍可点击。
   **禁止**用 `{enabled && (...)}` 条件渲染 body（旧实现就是这么写的，必须改掉）。
3. **`errorCount` 显示「N 处待修正」**：`N = SECTION_META[id].fields.filter((f) => f in configIssues).length`
   （`configIssues` 来自 `validateStrategyConfig(config)`）。`N > 0` 时 header 显示红色
   `Badge tone="red"`，文案 `N 处待修正`；`N === 0` 不渲染该 Badge。
4. **收起态显示 `summary` 当前值**：收起时在标题下方（`description` 位置）显示当前值摘要，
   例：`t` → 「净利 1.2% · T+1 14:50 · 振幅 ≥ 3.5%」；`take-profit` → 「价格轨 15% / 账户轨 15% ·
   Trailing 关」；`holding` → 「未 arm 即清 · 22 日 · 强平不限」；`friction` → 「佣金万0.5 ·
   滑点 1bps」；`etf-beta` → 「sz.159915 · 20% · 60/20 日线」。展开时该摘要不显示（避免重复）。
5. **提交校验失败自动展开出错分组**：`run()` / `applyToPaper()` 因 `configInvalid` 提前返回时，
   除现有报错文案外，必须 `expand([...出错分组 id])` 并滚动到首个错误字段
   （`element.scrollIntoView({ block: 'center' })`）。展开后焦点不强制移动。
6. **默认折叠集合**：见 §1.1；首次进入按 `SECTION_META.defaultCollapsed`，之后按持久化态（§4）。
7. **折叠是纯 UI 状态**：不写后端、不触发 `updateConfig`、不重置表单、不改变已填值。
8. **模式切换不再联动折叠**：删除 `strategyOpen` / `strategyTouchedRef` / `advanced` 及其 15 处联动；
   切换自动/手工选股不再自动收起或展开任何分组（旧的「手工模式默认收起」行为取消）。
9. **无障碍**：折叠按钮 `type="button"`；`aria-expanded`；`aria-controls` 指向内容区 `id`；
   内容区 `id = \`param-section-${id}\``。header 内嵌套按钮（如帮助图标）需 `type="button"` 且
   不冒泡触发折叠。
10. **两页复用同一组件**：`ParamSection` 不得内嵌任何页面语义（回测/模拟盘分支），
    差异只能通过 props（`summary` / `action` / `density` / `tone`）表达。

### 3.4 子面板 `bare` 化

- `FeeConfigPanel`、`ScreenerConfigPanel` 新增可选 `bare?: boolean`；`FeeConfigPanel` 另有 `scope?: 'global' | 'account'`（v4.7.0）：
  `account` 时隐藏全局保存/恢复按钮、只保留「保存到当前账户」，`global`（默认）行为不变。
  `bare` 口径：
  - `bare !== true`（默认）：保持现状，渲染自带外壳 `rounded-xl border bg-muted/25 p-3`，调用点零改动。
  - `bare === true`：不渲染该外壳（只渲染内部栅格/按钮），由外层 `ParamSection` 提供外壳。
- `ScreenerConfigPanel` 的板块 chips（`BOARD_OPTIONS` 按钮组）必须能被父级放进
  `ParamSection.action`：为此把「板块 chips」抽成可复用片段（`renderBoardChips()` 或
  `boardChips?: ReactNode` 插槽），父级传入 `action={boardChips}`；`bare` 模式下默认位置不重复渲染。
- 两个子面板的保存/重置/应用按钮与提示文案**不变**。

### 3.5 手工选股卡（`ManualSymbolCard`）

- 外壳从 `rounded-xl border border-primary/20 bg-accent/20 p-3` 改为 `ParamSection tone="primary"`，
  标题保持「手工选股 · 快速开始」，`description` 沿用「仅支持创业板 / 科创板 · 起始日按开盘价建首仓」。
- 该卡 `id="manual"`、`collapsible={false}`：**不进入** `SECTION_META` / `BACKTEST_SECTIONS` /
  `PAPER_SECTIONS`，不参与折叠持久化，`errorCount` 恒 0。
- 卡内布局、日期联动、随机种子、大盘门等逻辑与现状完全一致。

### 3.6 保存按钮与栅格约定（方案 A，v4.2.2 起）

> 适用于参数分组 body 的行内保存动作与栅格排布。当前由 `PaperPage.tsx` 落地，`BacktestPage.tsx`
> 后续对齐时照此执行。共享件在 `frontend/src/components/Ui.tsx`（`SaveInline` / `ParamGrid`）；
> 模拟交易页的字段外壳 `ParamField` 是 `PaperPage.tsx` 的本地组件（标签行 22px + 下留 7px + 32px 控件行 + 10px 单行 hint）。
>
> ⚠️ v4.2.1 曾采用方案 B（保存按钮与输入框同行）。上线后发现**同组字段宽度不一致**：带按钮的字段输入框被
> 按钮挤窄、不带按钮的占满列宽（例：逆回购的年化下限/上限一长一短）。v4.2.2 起回退为方案 A——按钮回标签行，
> 控件行只放输入框，同组字段一律等分。**不要再改回同行方案。**

**① `SaveInline` 规格**

- 32px 高（`h-8`）、圆角 7px（`rounded-[7px]`）、`Check` 图标 + 文字（`label` 默认「保存」，`saving` 时显示「保存中」）。
- 常态：描边 `#d9d6f5` / 底 `#f7f6ff` / 文字 `#5046d8`；`dirty`：主色实底白字；`saving`：`Loader2` 旋转且 `disabled`。
- **位于字段标签行右侧**（标签行 22px、下留 7px 再接输入框），**不得放进控件行**：控件行必须让输入框独占整列宽度，
  否则同一分组内带按钮的字段会被挤窄，出现「一长一短」。
- 文案统一为「保存」（不写「保存金额口径」这类后缀），具体语义放 `aria-label`（「保存 + 字段名」）。
- **禁止仅图标无文字；禁止用加号（`Plus`）当保存图标。**
- 调用方传 `disabled` 时须保持与改造前相同的门控：例 Trailing 关闭时「保存回撤 / 保存上限」仍禁用——
  `fieldsetDisabled` 只把输入框包进 fieldset，两个 `SaveInline` 在 fieldset 外并显式 `disabled={!trailingEnabled || draft === ''}`。

**② `ParamGrid` 列模板**

- ≥640px 用 `repeat(auto-fill, minmax(220px, 1fr))`（常量为 `PAPER_GRID_COLS`：`grid-cols-1 min-[640px]:grid-cols-[repeat(auto-fill,minmax(220px,1fr))]`），
  <640px 仍单列 `grid-cols-1`；行距 `gap-y-2.5`、列距 `gap-x-5`（`ParamGrid` 自带）。不再使用固定 `xl:grid-cols-3 / 2xl:grid-cols-4`
  或 `w-*` 固定宽度；1520px 下每组排 5 列。
- **字段数恰好等于列数时（如止盈 4 字段），改用等分列填满整行**（如 `grid-cols-1 sm:grid-cols-2 xl:grid-cols-4`），
  避免 auto-fill 仍生成空轨道、右侧留白。
- 语义独立的小子块可保留独立栅格 / 分隔线 + 小标题（如 holding 的「超期未 arm 处理」与「最大持仓天数（强制清仓）」）。

**③ 保存按钮位置**

- 单字段保存：按钮放该字段**标签行右侧**（`ParamField` 的标签行右槽，与 `action` 同槽、gap 6px）。
- 多字段共同保存（如金额口径 / ATR 参数 / 超期规则 / 触发与限额）：按钮挂在**承载该口径的那个字段的标签行右侧**
  （如 `scaleSave` fixed 口径挂「16 笔金额口径」、equity 口径挂「最大个股持仓金额」），与所辖字段同屏，不单独成行。
- 多字段共同保存只渲染一个按钮：按口径 / 条件分支只在一处挂载（如 `scaleSave` 在 fixed 口径由「16 笔金额口径」承载、
  equity 口径由「最大个股持仓金额」承载），不得重复渲染。

**④ 计数口径（模拟交易页，v4.2.1 现状）**

- 全页渲染的 `SaveInline` **恒为 28**（equity/fixed × 固定止损/ATR 止损 四种模式均一致；源码 `<SaveInline` JSX 29 处，
  含共享常量与条件分支，金额口径 fixed/equity、止损固定/ATR 各二选一，任一时刻实际渲染 28 个）。
- 页面内含「保存」文案的按钮总数 = `SaveInline` 28 + `FeeConfigPanel` 的普通 `Button`（模拟盘页 `scope="account"` 文案为
  「保存到当前账户」，v4.7.0 起）1 = **29**，与改造前逐模式一致。
- **禁止为凑数新增 `SaveInline`**；保存能力以既有 `save*` / `api.*` 调用为准，语义一一对应。

**⑤ 参数区外独立卡片**

- 飞书通知 / 池内轮动 / 行情卡片等参数区外独立卡片保持各自原有动作行布局，**不强制套 `ParamGrid` / `ParamField`**。
- 其保存按钮可沿用 `SaveInline` 以保持全站样式一致（当前飞书通知的「保存」即为 `SaveInline`，不回退）。

**本次改造的两个已决策例外**

1. **止盈 4 字段组用等分列（而非 auto-fill）**：价格轨止盈 / 账户轨止盈 / 回撤清仓 / 回撤上限合并为单个 `ParamGrid`
   （`grid-cols-1 sm:grid-cols-2 xl:grid-cols-4`）。auto-fill 220px 在 1520px 下生成 5 条轨道只占 4 条、留 1 条空轨，
   故用 4 列等分填满整行；回撤两字段用 `ParamField` 的 `fieldsetDisabled` 只锁输入，按钮在 fieldset 外。
2. **飞书保存按钮保留 `SaveInline`**：不回退为普通 `Button`（它计入全页 `SaveInline` 28 的渲染数；
   `FeeConfigPanel` 的「保存为全局默认」仍是 `Button`，计入 29 的另一个）。

---

## 4. 折叠状态持久化契约（`frontend/src/lib/sectionState.ts`）

### 4.1 存储键与值

- 键格式：**`layerlab:ui:param-sections:v1:<scope>`**，`scope ∈ {'backtest', 'paper'}`。
  - 回测页：`layerlab:ui:param-sections:v1:backtest`
  - 模拟盘页：`layerlab:ui:param-sections:v1:paper`
  - 版本段 `v1` 固定；值结构不兼容时**升 v2**，不要就地改语义。
- 值：JSON 对象，`{ [sectionId]: boolean }`，`true = 展开`。例：
  `{"t":true,"reverse-t":false,"installment":true}`。
- 只写布尔值；其它类型（数字/字符串/null）按「无记录」处理。

### 4.2 纯函数

```ts
/** 键为分组 id，true = 展开；缺省键按 SECTION_META.defaultCollapsed 回落（见 §4.3）。 */
export type SectionState = Partial<Record<SectionId, boolean>>;

/** 按注册表默认折叠态构造（对传入 ids 逐个给键）：展开态 = !defaultCollapsed。 */
export function defaultSectionState(ids: readonly SectionId[]): SectionState;

/**
 * 把 localStorage 读到的任意值合并成完整状态（纯函数，不读写存储）。
 * 规则见 §4.3。
 */
export function mergeSectionState(ids: readonly SectionId[], stored: unknown): SectionState;
```

### 4.3 `mergeSectionState` 对新增 / 改名 / 已删分组的处理

| 情况 | 处理 |
|---|---|
| **新增分组**（注册表有、存储里没有） | 用 `SECTION_META[id].defaultCollapsed` 决定（核心展开 / 次要收起）。**不要**沿用上一次「全部展开」的结果。 |
| **改名**（只改中文 `title`，`id` 不变） | 状态**原样保留**（键是 `id`，与标题无关）。改名不得换 `id`。 |
| **已删分组**（存储里有、注册表没有） | `mergeSectionState` 丢弃该键；下次保存只写当前 `ids` 的键集，存储里的孤儿键被自然清除。 |
| **id 语义变更**（必须换 `id`） | 视为「删旧 + 增新」：旧状态不迁移，新 id 回落默认折叠态；PR 说明里写清「折叠态重置」。 |
| **存储值非布尔 / 值不是对象 / JSON 解析失败** | 该键按「无记录」处理（回落默认）；整体解析失败则整体回落默认。 |

### 4.4 读写与 Hook

```ts
/** 读：失败一律降级（§4.5），不抛错。 */
export function loadSectionState(scope: SectionScope, ids: readonly SectionId[]): SectionState;

/** 写：try/catch 静默失败（隐私模式 / 配额 / 被禁用）。 */
export function saveSectionState(scope: SectionScope, state: SectionState): void;

export interface SectionStateHandle {
  state: SectionState;
  /** state[id] 缺省时回落 !SECTION_META[id].defaultCollapsed。 */
  isOpen: (id: SectionId) => boolean;
  setOpen: (id: SectionId, open: boolean) => void;
  toggle: (id: SectionId) => void;
  /** 批量展开（提交校验失败时用，§3.3 第 5 条）。 */
  expand: (ids: readonly SectionId[]) => void;
  expandAll: () => void;
  collapseAll: () => void;
  /** 传入集合是否已全部展开（给 SectionToolbar 用）。 */
  allOpen: boolean;
  /** 附加可选：传入集合是否已全部收起（v4.2.0 实现扩展）。 */
  allCollapsed: boolean;
}

export function useSectionState(scope: SectionScope, ids: readonly SectionId[]): SectionStateHandle;
```

- `useSectionState` 的 `ids` 传**页面注册表全集**（回测传 `BACKTEST_SECTIONS`，模拟盘传
  `PAPER_SECTIONS`）。条件渲染（手工选股模式不渲染 `screener` / `accounts`）只影响显示，
  不影响状态集合与 `allOpen` 计算，避免「切模式后折叠态丢失」。
- 每次 `setOpen` / `toggle` / `expand*` 之后立即 `saveSectionState`（同步写，不 debounce）。
- 挂载时 `loadSectionState` 一次；不在渲染期间读写 `localStorage`（用 `useState` 初始化函数）。
- 不监听 `storage` 事件（多标签不同步是已知且可接受的取舍），不做跨页共享（`scope` 隔离）。

### 4.5 异常降级为内存态

- 触发场景：`localStorage` 不存在（SSR/测试）、`getItem`/`setItem` 抛错（Safari 隐私模式、
  配额超限、浏览器禁用）、`JSON.parse` 抛错。
- 行为：**静默降级为内存态** —— 本次会话内用 `defaultSectionState(ids)` 起手，
  会话内开合照常生效（内存副本），写回失败不再重试、不弹 toast、不 `console.error`
  （最多 `console.warn` 一次）。
- 禁止：因存储异常阻塞页面渲染、抛到 ErrorBoundary、或把异常显示成用户可见报错。

---

## 5. 账户轨止盈新语义与迁移兜底

### 5.1 两轨各自独立阈值

| 轨 | 阈值字段 | 默认 | 判定用的收益口径 |
|---|---|---|---|
| 价格轨 | `price_take_profit` | `0.15` | `price_return`（个股腿浮动盈亏 / 成本锚，成本锚见 `stop_loss_anchor`） |
| 账户轨 | `account_take_profit` | `0.15` | `account_return`（`price_return` 加上本轮做T/逆T净贡献 `t_net_profit`） |

- **旧语义**：账户轨比较也用 `price_take_profit`，`account_take_profit` 是**死旋钮**
  （`AccountConfigRequest` 不收、回测页 hint 写「当前清仓判定沿用价格轨阈值」）。
- **新语义**：两轨各用自己的阈值，互不影响；两值相等时与旧实现**逐字等价**（默认配置零回归）。

### 5.2 判定顺序不变（`strategy._risk_requests`）

顺序**保持**为（改动的只是每处用的阈值，不是顺序）：

1. 事件熔断；
2. 价格轨：`price_return >= price_tp`；
3. 账户轨：`account_return >= account_tp`；
4. 硬止损（`fixed` 的 `stop_loss_pct < 0` 或 `atr` 模式）；
5. 超期未 arm 即清（`max_holding_mode == 'unarmed_clear'`）；
6. 最大持仓天数强平（`force_exit_holding_days`，已 arm 的赢家豁免）；
7. trailing（已 arm：峰值回撤判定）；
8. Armed 量价背离 / VWAP 回撤辅助清仓。

第 2、3 步都走同一个 `_take_profit_hit(trigger, ...)` 单一真相源（trailing 激活 / 清仓 /
超期降阈三个分支不复制）。

### 5.3 实现形状

```python
def _effective_take_profits(self, holding_days: int) -> tuple[float, float, bool]:
    """返回 (价格轨生效阈值, 账户轨生效阈值, 是否因超期降阈)。"""

def _effective_take_profit(self, holding_days: int) -> tuple[float, bool]:
    """兼容包装：返回 (价格轨生效阈值, 是否降阈)。既有调用点零改动。"""
```

- 基准：`base_price = config.price_take_profit`、`base_account = config.account_take_profit`。
- `max_holding_mode != 'tp_override'`，或 `max_holding_days is None`，或 `holding_tp_override is None`，
  或 `holding_days < max_holding_days` → 两轨都取基准，`overridden=False`。
- 否则 → `(min(base_price, override), min(base_account, override), True)`。

### 5.4 超期降阈（`tp_override`）对两轨同时生效

- 超期后**两轨各自**取 `min(自身基准, holding_tp_override)`，不是只降价格轨。
- 降阈命中且 `trailing` 尚未 arm → **直接清仓**（不叠加移动止盈，沿用 `_take_profit_hit` 现有分支）。
- 降阈命中但已 arm → 继续按 trailing 追踪（已 arm 的赢家不被强平打断）。
- `close_reason` 文案口径不变：
  - 价格轨：`超期持仓{N}日_止盈降至{X}%`
  - 账户轨：`超期持仓{N}日_账户轨止盈降至{X}%`
  - 非降阈：`价格轨收益达到{X}%` / `账户轨收益达到{X}%`

### 5.5 迁移兜底：`from_dict` / `from_snapshot`

- 规则：**入参缺 `account_take_profit` 且存在 `price_take_profit` 时，回填
  `account_take_profit = price_take_profit`**（在 `__post_init__` 之前、在未知键校验之后完成）。
- 目的：老账户存储的 config、旧回测报告快照、旧配置预设只带 `price_take_profit`；
  若回落到 dataclass 默认 `0.15`，会把「曾经 price_tp=10%」的老账户悄悄放宽到 15%。
  回填后与旧行为逐字等价。
- 边界（必须与实现一致）：
  - 显式传了 `account_take_profit` → 不回填（即使与 `price_take_profit` 不等）。
  - 只传 `account_take_profit` 不传 `price_take_profit` → 不回填 `price_take_profit`（方向是单向的）。
  - `from_snapshot` 先丢弃未知键、再回填；非法值仍由 `__post_init__` 抛 `ValueError`（旧路径不变）。
  - 空入参（`None` / `{}`）→ 保持 `cls()` 默认（15% / 15%），不触发回填。

### 5.6 接口：`AccountConfigRequest` 放行两字段

- `backend/app/main.py::AccountConfigRequest` 新增：

```python
price_take_profit: float | None = Field(default=None, ge=0, le=1)
account_take_profit: float | None = Field(default=None, ge=0, le=1)
```

- **为什么下界是 `ge=0` 而不是 `gt=0`**：`>1` 属于请求模型层的粗边界（Pydantic → 422）；
  `0` 是「合法浮点、业务非法」，交给单一真相源 `StrategyConfig.__post_init__` 拦成
  `ValueError` → 端点 `from_dict` 兜底转 **400**（与 `/config` 端点既有路径一致）。
- 端点行为（`POST /api/paper/accounts/{id}/config`）：

| 请求体 | 结果 |
|---|---|
| `{"price_take_profit": 0.1, "account_take_profit": 0.12}` | **200**，`account.config` 两字段更新并落库 |
| `{"account_take_profit": 0}` | **400**（domain 校验，detail 含字段中文说明） |
| `{"price_take_profit": 1.5}` | **422**（Pydantic `le=1`） |
| `{"unknown_field": 1}` | **422**（`extra="forbid"`） |
| `{}` | **400**（「没有要更新的配置字段」，既有行为） |

- 生效时点：下一根 K 线起生效（策略每根 K 线都读 `account.config`）；不追溯历史、不回填在途持仓。
- 前端 `lib/api.ts::updateAccountConfig` 的 `Pick` 白名单必须加入这两个字段。

### 5.7 历史结论口径提示（2026-12-21 之前）

- **2026-12-21 之前**产出的任何结论/报告/分析，只要涉及「账户轨止盈」，都建立在
  **「账户轨复用 `price_take_profit`、`account_take_profit` 不生效」** 的旧实现上。
- 因此：旧报告里「账户轨 15%」= 价格轨 15%，与账户轨自身配置无关；凡是以
  「调 `account_take_profit` 无效果」「账户轨与价格轨恒等」为依据的结论（含
  `reports/` 下的调参复盘），**不能用来评价新语义**，需重跑或在新口径下重新解读。
- 新语义下若要复现旧结论：保持 `price_take_profit == account_take_profit`（默认即如此），
  行为与旧实现逐字等价。
- 评审/文档引用旧数据时必须标注「旧口径（账户轨复用价格轨）」以免误导。

### 5.8 文案与测试要求

- `STRATEGY_RULES` 中账户轨文案改为「按 `account_take_profit` 独立判定」，
  不得再出现「沿用价格轨阈值」。
- 回测页 `account_take_profit` 的 hint 改为「账户轨独立按本阈值判定（默认 15%）」；
  **不加**一致性提示、**不做**两值自动同步（两者独立是产品口径）。
- pytest 必补（`backend/tests/test_account_take_profit_track.py`）：账户轨先到点清仓且
  `close_reason` 含「账户轨」、价格轨优先、两轨都未达不清仓、`tp_override` 两轨同时降阈、
  trailing 开启时账户轨先到点只 arm 不清仓、两阈值相等时与旧实现等价。
- 另补 `backend/tests/test_paper_config_take_profit.py`：`/config` 的 200 / 400 / 422 / 未知字段。

---

## 6. 模拟盘分页契约

### 6.1 三个端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/paper/accounts/{account_id}/orders` | 委托记录 |
| GET | `/api/paper/accounts/{account_id}/trades` | 成交记录 |
| GET | `/api/paper/accounts/{account_id}/withdrawals` | 提现记录 |

- 查询参数统一 `Depends(page_params)`：`page`（默认 1，`ge=1`）、`page_size`（默认 20，`ge=1, le=200`）。
- 响应统一 `paginate()` 信封：`{items, total, page, page_size, total_pages, has_prev, has_next}`。
- 数据源是账户落库的全量明细（`BrokerAccount.orders/trades/withdrawals`），**落库路径不变**。

### 6.2 排序

- 一律**时间倒序**（最新在前）：
  - `orders`：按 `created_at` 倒序（该字段为必填字符串，YYYY-MM-DDTHH:MM:SS 口径，可直接字典序比较）；
  - `trades`：按 `timestamp` 倒序；
  - `withdrawals`：按 `date` 倒序（同一天的多笔再按落库顺序逆序）。
- 同一时间戳的元素按落库顺序**逆序**排列（同一账户两次请求结果稳定，不抖动）。

### 6.3 边界与错误码

| 情况 | 结果 |
|---|---|
| `page_size=99999` 或 `page_size=0` | **422**（`le=200` / `ge=1`） |
| `page=0` | **422**（`ge=1`） |
| `page` 超过总页数 | 收敛到最后一页，`has_next=false` |
| 空集合 | `total=0`、`items=[]`、`page=1`、`total_pages=0`、`has_prev=false`、`has_next=false` |
| 账户不存在 | **404**（`get_paper` 抛 `HTTPException(404)`） |

### 6.4 主状态响应瘦身

- 新增 `main.py::_paper_state_response(account) -> dict`：取 `account.to_dict()` 后
  **移除** `orders` / `trades` / `withdrawals` 三个数组，**补上**
  `orders_total` / `trades_total` / `withdrawals_total`（= 三个列表的 `len`）。
- **所有返回账户状态的端点统一走它**（逐个核对，不得遗漏）：
  `POST /api/paper/accounts`（create）、`GET .../current`、`GET .../{id}`、
  `POST .../orders`（下单，返回 `{order, account}` 的 account 部分）、`POST .../orders/{oid}/cancel`、
  `POST .../ticks`、`POST .../live-tick`、`POST .../advance`、`POST .../reset`、`POST .../fees`、
  `POST .../config`、`POST .../apply-config`、`POST .../auto-strategy`、`POST .../rotation`。
- 存储侧不变：`BrokerAccount.to_dict(include_internal=True)` 与 `broker.py` 一行不改，
  明细仍完整落库（`_paper_state_response` 只在出站时抽字段）。
- 收益：15s 轮询 payload 不再随成交数量线性增长（此前账户 payload 会到数 MB 级）。

### 6.5 前端消费契约

- `types.ts::AccountState`：`orders` / `trades` / `withdrawals` 改为**可选**（`orders?: Order[]` 等），
  并新增 `orders_total?: number` / `trades_total?: number` / `withdrawals_total?: number`。
- `lib/api.ts`：新增 `accountOrders(id, page?, pageSize?)`、`accountTrades(...)`、
  `accountWithdrawals(...)`，返回 `Paginated<Order | Trade | Withdrawal>`；
  内部把 `pageSize` **clamp 到 `MAX_PAGE_SIZE`（200）**（本地常量，与 `backend/app/pagination.py` 同值），
  避免任何调用点无意超限。
- `PaperPage.tsx`：
  - 订单 / 成交 / 提现三个列表走上面三个端点 + `PaginationBar`，`page` / `pageSize` 默认 1 / 20；
  - **只拉当前 Tab** 的数据（切 Tab / 翻页 / 换账户时拉取）；
  - Tab 计数与表头统计一律用 `*_total`；
  - 提现面板仅在 `withdrawals_total > 0` 时渲染；
  - 下单 / 撤单 / 推进 / 自动推进成功后：当前 Tab **回到第 1 页并重拉**；
  - `derivedKey`（表格重渲染依赖）从 `account.trades.length` 改为 `account.trades_total`。
- 兼容兜底：旧后端不返回 `*_total` 时按 0 处理（表格显示空态），不做前端本地截断。

### 6.6 测试要求

- 新增 `backend/tests/test_paper_records_pagination.py`，覆盖：三个端点的信封字段、时间倒序、
  切片正确、页码越界收敛、`page_size=99999` / `page=0` 的 422、账户不存在 404、
  以及主状态响应「三个数组都消失 + 三个 `*_total` 等于原长度」。
- 既有断言 HTTP 数组的测试（至少 `test_live_tick_volume_unit.py` 的 `body['orders']` / `body['trades']`）
  必须**同步改造**为走分页端点或断言 `*_total`；不得删除测试意图、不得弱化断言。

---

## 7. 新增分组的操作步骤

1. **定 id 与语义**：`frontend/src/lib/paramSections.ts` 的 `SectionId` 联合类型加 id；
   id 一旦发布不得改名（改名 = 折叠态重置，见 §4.3）。
2. **登记 `SECTION_META`**：`{ id, title（中文）, icon, defaultCollapsed, fields }`。
   `fields` 写该组覆盖的 `keyof StrategyConfig`（非策略组写空数组并在注释里说明来源）。
3. **维护 `sectionOfField`**：为新字段补映射。约束：**每个字段只能属于一个分组**
   （重复即评审不通过；`fields` 并集必须覆盖两页参数面板出现的全部 `StrategyConfig` 字段）。
4. **决定默认折叠**：核心组 `defaultCollapsed=false`（展开），次要组 `true`（收起）；
   判据：改一次要动很多次/是主链路 → 展开；偶发调优/高级项 → 收起。
5. **加入页面注册表**：`BACKTEST_SECTIONS` / `PAPER_SECTIONS` 按 §2 顺序插入（决定渲染顺序）。
6. **搬迁字段**：把字段从旧面板搬进新 `ParamSection`，**保留原 hint / 校验 / 保存按钮 / 后端调用**；
   模块开关搬到 header action 槽（§3.3 第 1 条），body 包 `fieldset disabled`（§3.3 第 2 条）。
7. **补 `summary`**：写收起态当前值摘要（示例见 §3.3 第 4 条），两页各自给（口径可以不同）。
8. **接错误可见**：`errorCount` 由 `configIssues` + `sectionOfField` 计算；提交失败自动展开（§3.3 第 5 条）。
9. **若是新 `StrategyConfig` 字段**：另按 `docs/agents/config-field-sync.md` 的 checklist 全过
   （`domain.py` / `types.ts` / `fallbackConfig` / `CONFIG_FIELD_LABELS` / `AccountConfigRequest` /
   `api.ts Pick` / 两页控件 / pytest / 版本号）。
10. **验证**：`cd frontend && pnpm build` 全绿；后端涉及则 `cd backend && pytest -q` 全绿。
11. **评审对表**：§8 QA 清单逐条 + T7 静态不变量（两页 `ParamSection` id 集合 == 注册表）。

---

## 8. QA 清单（实现自检 / 评审逐条对表）

**分组与注册表**

- [ ] `SECTION_META` 恰好 13 组，id / 中文标题 / `defaultCollapsed` 与 §1.1 完全一致。
- [ ] `BACKTEST_SECTIONS` = 13 组、`PAPER_SECTIONS` = 11 组，顺序与 §2 一致。
- [ ] 两页 `ParamSection` 的 id 集合分别等于 `BACKTEST_SECTIONS` / `PAPER_SECTIONS`（无遗漏、无额外）。
- [ ] `sectionOfField` 无重复归属；`SECTION_META.fields` 并集覆盖参数面板全部 `StrategyConfig` 字段。
- [ ] 手工选股卡 `id="manual"` 未混入注册表。

**组件与交互**

- [ ] `ParamSection` props 与 §3.1 签名一致（含 `open` / `onOpenChange` 受控 + `defaultCollapsed` 非受控）。
- [ ] 折叠按钮是 `type="button"`，带 `aria-expanded` / `aria-controls`；`action` 在按钮外可独立点击。
- [ ] 模块开关只在 header action 出现**一次**；body 内无重复 `SwitchRow`（`enable_t` / `enable_reverse_t` /
      `etf_beta_enabled` / `idle_cash_repo_enabled` / `trailing_take_profit_enabled` 逐个 grep）。
- [ ] 关闭模块用 `<fieldset disabled>` 置灰，参数值保留、布局不跳动、summary 仍显示当前值。
- [ ] 收起态显示 `summary`；`errorCount>0` 显示红色「N 处待修正」。
- [ ] `run()` / `applyToPaper()` 校验失败自动展开出错分组并滚动到首个错误。
- [ ] `SectionToolbar` 两个动作 + `allOpen` 置灰逻辑正确；两页配置区顶部都有。
- [ ] `strategyOpen` / `strategyTouchedRef` / `const [advanced` / `setAdvanced` 全文件无残留；
      模式切换不再联动折叠。
- [ ] `FeeConfigPanel` / `ScreenerConfigPanel` 的 `bare` 默认行为与现状完全一致（不传 = 旧外壳）。
- [ ] 报告详情 / 批次结果 / 成交明细 / 换票轨迹 / 配置预设区域零改动。

**折叠持久化**

- [ ] 键名 `layerlab:ui:param-sections:v1:<scope>`，`scope` 取 `backtest` / `paper`，两页互不干扰。
- [ ] 新增分组回落 `defaultCollapsed`；改名（title）保留状态；已删分组键被丢弃且不再写回。
- [ ] `localStorage` 抛错 / JSON 损坏时静默降级为内存态，不阻塞渲染、不弹错。
- [ ] 刷新页面后折叠态保持；「全部展开 / 全部收起」结果可持久化。

**账户轨止盈**

- [ ] `_effective_take_profits` 返回两轨阈值 + 降阈标记；`_effective_take_profit` 兼容包装仍返回价格轨。
- [ ] `_risk_requests` 价格轨用 `price_take_profit`、账户轨用 `account_take_profit`，判定顺序未变。
- [ ] `tp_override` 超期降阈对两轨同时生效；降阈未 arm 直接清仓、已 arm 继续 trailing。
- [ ] `from_dict` / `from_snapshot` 缺 `account_take_profit` 且存在 `price_take_profit` 时回填；
      显式传值路径不变。
- [ ] `AccountConfigRequest` 放行两字段（`ge=0, le=1`）：合法值 200 / 0 → 400 / 1.5 → 422 / 未知字段 422。
- [ ] 模拟盘 `take-profit` 组有「价格轨止盈（%）」「账户轨止盈（%）」两个独立可编辑字段 + 各自保存按钮；
      hint 写「下一根 K 线起生效」；无一致性提示、无自动同步。
- [ ] `STRATEGY_RULES` 文案已更新为「按 `account_take_profit` 独立判定」。
- [ ] 两阈值相等时行为与旧实现等价（既有测试零改动通过）。

**模拟盘分页**

- [ ] 三个端点路径 / `page_params` / `paginate` 信封 / 时间倒序 / 越界收敛 / 404 / 422 全部符合 §6。
- [ ] 所有返回账户状态的端点都走 `_paper_state_response`，响应无三个明细数组、有 `*_total`。
- [ ] `BrokerAccount.to_dict(include_internal=True)` 与 `broker.py` 未被修改（明细仍落库）。
- [ ] `types.ts` 三个数组改可选 + 新增 `*_total`；`api.ts` 三个方法且 `pageSize` clamp 到 200。
- [ ] `PaperPage` 三列表走分页 + `PaginationBar`，只拉当前 Tab，写操作后回第 1 页，
      计数用 `*_total`，提现面板按 `withdrawals_total>0` 渲染，`derivedKey` 用 `trades_total`。

**通用**

- [ ] 未引入 `any` / `@ts-ignore` / 新依赖；`pnpm-lock.yaml` 与 `package.json` 未被改动。
- [ ] `cd frontend && pnpm build` 全绿；`cd backend && pytest -q` 全绿（不低于基线 1262 passed）。
- [ ] 版本号三处同步 bump 到 v4.2.0（`backend/app/__init__.py` / `frontend/package.json` /
      `main.py` 的 `FastAPI(version=)`）。

---

## 9. 与其他文档的关系

- 字段新增/改动 → `docs/agents/config-field-sync.md`（checklist 与「模拟盘可调字段」现状）。
- 账户轨止盈的领域语义、历史口径提示 → `docs/agents/domain-trading.md`「止盈」一节。
- 分页约定与架构原则 → `docs/agents/conventions.md`（本文 §6 是其在模拟盘列表上的具体落地）。
- 索引 → `AGENTS.md`「按需加载索引」。
