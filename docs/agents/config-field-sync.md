# 配置字段同步：模拟盘(paper) ↔ 回测(backtest)

> 何时读我：**新增 / 改动任何 `StrategyConfig` 字段**，或要把某个参数在回测页 / 模拟盘做成可视化可调时。照下面的 checklist 逐项打勾，别靠记忆。

## 为什么有这份文档

回测和模拟盘共用同一个 `StrategyConfig`（`backend/app/domain.py`，单一真相源，架构原则 1），**但「能改哪些字段」在两层是分开暴露的**：

- **回测**：`BacktestPage.tsx` 完整配置面板（几乎全字段可 `updateConfig`）；草稿走 `PUT /api/backtest/config-draft`。
- **模拟盘**：`POST /api/paper/accounts/{id}/config`（`AccountConfigRequest`，`main.py`）只接受一个**字段白名单**做局部更新；前端 `lib/api.ts::updateAccountConfig` 有对应的 `Pick<...>` 白名单；`PaperPage.tsx` 只暴露少量编辑面板。
  参数面板的分组口径（哪个字段属于哪个分组、模拟盘是否渲染）见 `docs/agents/ui-param-sections.md` §1.2。

新加字段时若漏改其中某一处，就会出现「回测能调、模拟盘不能调」的**配置漂移**。完整审计见 `reports/config-parity-audit.md`。

## 现状结论（2026-12-07 审计，v4.2.0 更新）

- **回测是模拟盘的严格超集**：模拟盘可编辑的字段回测全能调（B 类反向不对称 = 0）。
- **A 类不对称 9 条**（回测可调 / 模拟盘不可调），最值得关注的：
  - `stop_loss_mode` + `stop_loss_atr_mult/floor/cap`（4 条）——后端白名单 + api.ts `Pick` 早已放行，**只差 `PaperPage` UI**，实盘用不上 ATR 自适应止损。补齐成本最低。
  - `right_drawdown_max_adds` / `right_drawdown_gap_days`（2 条）——三处齐备，只缺 `PaperPage` UI（现仅 `paper_analytics` 只读展示）。
  - `enable_t`（1 条）——实盘无法一键关做T，只差 UI。
  - `volume_participation` / `slippage_bps`（2 条）——撮合摩擦口径，**建议保持冻结**（实盘由真实盘口决定），文档标注「回测专用」即可。
- **已从 A 类清单移除（v4.2.0）**：`price_take_profit` / `account_take_profit`（原 2 条）——三件套已补齐：
  `AccountConfigRequest` 放行（`ge=0, le=1`）+ `api.ts` `Pick` 白名单 + `PaperPage` 止盈分组内两个独立可编辑字段
  （各自保存按钮，走 `POST /api/paper/accounts/{id}/config`）。两轨语义见
  `docs/agents/ui-param-sections.md` §5 与 `docs/agents/domain-trading.md`「止盈」。
  审计清单的 11 条因此降为 9 条。
- **已发生的真实漂移（机制缺失的后果）**：
  - `frontend/src/types.ts` 的 `StrategyConfig` 接口缺 ~14 个后端字段。
  - `lib/api.ts` 的 `updateAccountConfig` `Pick` 白名单缺 `installment_scale_mode/floor`，被 `PaperPage` 用 `Record<string, unknown>` 传 patch **绕过类型**才跑通——`Pick` 形同虚设，失去「漏改白名单就编译报错」的保护。
  - `configValidation.ts` 有 3 处缺 `CONFIG_FIELD_LABELS` 中文名 + 1 处孤儿 label（`a3_require_new_low`）。

## 新增 `StrategyConfig` 字段 `<field>` 的同步 checklist

策略字段**必做 1 / 3 / 5 / 10 / 12**；要可视化可调再做其余。带 ★ 的是历史上最容易漏、且已实际漂移的点。

| # | 文件 | 做什么 | 何时必做 |
|---|---|---|---|
| 0 | `frontend/src/pages/BacktestPage.tsx` `fallbackConfig` + `types.ts` `StrategyConfig` | ★ 加字段声明与默认值。前端 `mergeKnown` 只拷 `fallbackConfig` 已有键，**漏登记 = 「带入回测 / 应用预设」时该字段被静默丢弃、回落默认**（曾致同参回测 213.6% vs 225.3%）。后端字段集 ⊆ 前端键集由 `backend/tests/test_config_field_sync.py` 守卫 | **必做**（任何 StrategyConfig 字段） |
| 1 | `backend/app/domain.py` | `StrategyConfig` dataclass 加字段 + `__post_init__` 源头校验（非法值 400） | **必做**（单一真相源） |
| 2 | `backend/app/main.py` `AccountConfigRequest` | 加 `Optional` 字段 + Pydantic `Field` 约束（`ge/le/pattern`），模拟盘才能局部更新 | 若模拟盘要可调 |
| 3 | `frontend/src/types.ts` `StrategyConfig` | ★ 加字段声明 + 中文注释 | **必做** |
| 4 | `frontend/src/lib/api.ts` `updateAccountConfig` 的 `Pick<...>` | ★ 加进白名单；**别用 `Record<string,unknown>` 绕过** | 若模拟盘要可调 |
| 5 | `frontend/src/lib/configValidation.ts` `CONFIG_FIELD_LABELS` | 加中文名（避免报错裸显字段名） | **必做** |
| 6 | `frontend/src/lib/configValidation.ts` `validateStrategyConfig` | 加与 `__post_init__` 同口径的前端预校验（tips 先提示、后端 400 兜底） | 若有数值/枚举约束 |
| 7 | `frontend/src/pages/BacktestPage.tsx` | 加控件 + `updateConfig('<field>', …)` | 若回测要可调 |
| 8 | `frontend/src/pages/PaperPage.tsx` | 加编辑控件（`updateAccountConfig`）或明确只读展示 | 若模拟盘要可调 / 可见 |
| 9 | `backend/app/paper_analytics.py` | 若需在模拟盘分析里展示 | 视需求 |
| 10 | `backend/tests/` | ★ 补 pytest：校验边界 + 模拟盘接线（值从哪来，别只加字段不接线） | **必做**（资金/规则类） |
| 11 | `docs/agents/domain-trading.md` | 记一笔「已可视化 / 在哪调」 | 建议做 |
| 12 | 版本号三处 | `backend/app/__init__.py` + `frontend/package.json` + `main.py FastAPI(version=)` | **必做**（AGENTS.md 铁律） |

## 开关控件选型（2026-12-16 约定）

- **大模块开关**（整块功能启停，如「启用做 T」「指数 beta 腿」「补位 ETF 停车场」「闲置资金逆回购」）：继续用 `SwitchRow`。
  **例外（v4.2.0）**：这些开关进了统一 `ParamSection` 分组后，只出现在分组的 **header action 槽**（裸 `Switch`），
  不再用 `SwitchRow`、body 内不得重复；关闭模块用 `<fieldset disabled>` 置灰不隐藏。见
  `docs/agents/ui-param-sections.md` §3.3。
- **单个参数 / 条件开关**（如补位出场均线、补位硬止损、ATR 自适应、与个股并存、当月不盈利不提取）：用 `Field` 的 `action` 插槽 + `InlineSwitch`（参数级小开关），不占额外行高；纯开关行可省略 `Field.children`。
- 关闭时**保留数值并置灰输入框**（`disabled`），不要隐藏，避免布局跳动；完整语义放 `InlineSwitch.title` 悬停提示，`label` 只放极短说明（如「启用」「双均线」）。

## 模拟盘订单 / 成交 / 提现已分页（v4.2.0）

模拟盘的「会随时间变长」的列表不再随账户主状态一起下发，改走后端分页（约定见
`docs/agents/conventions.md`，完整契约见 `docs/agents/ui-param-sections.md` §6）：

- **主状态瘦身**：`GET /api/paper/accounts/{id}`（以及 `current` / 下单 / 撤单 / 推进 / `reset` /
  `fees` / `config` / `apply-config` 等所有返回账户状态的端点）统一走
  `main.py::_paper_state_response`，响应**不再含** `orders` / `trades` / `withdrawals` 三个数组，
  只留计数 `orders_total` / `trades_total` / `withdrawals_total`。落库仍全量
  （`BrokerAccount.to_dict(include_internal=True)` 与 `broker.py` 未改）。
- **三个分页端点**：`GET /api/paper/accounts/{id}/orders`、`/trades`、`/withdrawals`，
  统一 `page_params`（`page>=1`、`1<=page_size<=200`）+ `paginate()` 信封
  `{items,total,page,page_size,total_pages,has_prev,has_next}`，按时间**倒序**；
  账户不存在 404，`page=0` / `page_size>200` 为 422。
- **前端**：`types.ts` 的 `AccountState` 三个数组改可选 + 新增 `*_total`；`lib/api.ts` 的
  `accountOrders` / `accountTrades` / `accountWithdrawals` 把 `pageSize` clamp 到 `MAX_PAGE_SIZE`（200）；
  `PaperPage.tsx` 三列表用 `PaginationBar`，只拉当前 Tab，写操作后回第 1 页。
- **新增字段注意**：若新字段要在列表里展示，字段本身仍按上面的 checklist 同步；
  列表数据一律走分页端点，**别**指望从主状态响应里读数组（那里已经没有）。

## 治本加固（能把「靠 grep」升级成「靠 CI」）

1. ✅ **已落地（2026-12-15）**：`backend/tests/test_config_field_sync.py` 守卫「后端 `StrategyConfig` 字段集 ⊆ 前端 fallbackConfig 键集 ⊆ types.ts 声明」，后端加字段而前端 `fallbackConfig`/`types.ts` 漏登记即 CI 红。起因：`deep_loss_threshold`/`right_drawdown_max_adds` 等 19 个字段漏登记，被 `mergeKnown` 静默丢弃致同参回测结果漂移。仍待办：**`AccountConfigRequest` ↔ api.ts `Pick` ↔ 两页控件** 的对称性断言（模拟盘可编辑字段一致性）。
2. **禁止用 `Record<string, unknown>` 给 `updateAccountConfig` 传 patch**（`PaperPage` 现 3 处这么干），改用 `Partial<StrategyConfig>` 或依赖 `Pick`，让漏改白名单重新变成编译错误。
3. **清理孤儿 label**：`configValidation.ts` 的 `a3_require_new_low` label 无任何控件引用，删掉以免误导后人以为它可调。
