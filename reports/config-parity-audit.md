# 模拟盘（paper）vs 回测（backtest）配置字段级差异审计

> 只读排查报告。对比两套配置对同一 `StrategyConfig`（`backend/app/domain.py`，单一真相源）的字段覆盖与同步状态。
> 生成时间口径：`main` 分支当前工作区。未改动任何源码。

## 0. 结论速览

- **A 类（回测可调 / 模拟盘不可调）：11 条**——其中 4 条尤其值得补齐（`stop_loss_mode` + 3 个 ATR 止损参数、`right_drawdown_max_adds`/`gap_days`、`enable_t`、`price_take_profit`/`account_take_profit`）。
- **B 类（模拟盘可调 / 回测反而没有）：0 条**——回测页是事实上的超集。
- **C 类（两边都能调但校验/文案缺失）：3 条（轻微）**——`add_tier_strict`、`installment_scale_mode`、`installment_scale_floor` 缺 `CONFIG_FIELD_LABELS` 中文名。
- **D 类（故意只读 / 兼容保留）：2 条**——`a3_require_new_low`（到处只读）、`t_order_amount`（废弃兼容）。
- **另有 ~15 个「两边都只读」的冻结字段**（内部/实验口径，非不对称，但一并列出以免误判为遗漏）。
- **同步机制现状：靠记忆 + grep，无 checklist、无守卫测试。** 已发现两处真实漂移证据（`types.ts` 接口缺 ~14 个后端字段；`api.ts` 的 `Pick` 白名单缺 `installment_scale_*`，被 `PaperPage` 用 `Record<string, unknown>` 绕过类型勉强跑通）。

**一处对任务前提的更正**：任务背景称「`a3_require_new_low` 在回测页可调」，实测**回测页也没有它的编辑控件**——`BacktestPage.tsx:1430` 仅在 `add_tier_strict` 开关的 description 文案里提到它，并无 `updateConfig('a3_require_new_low', …)`。它实际是「两边都只读」，而非「回测可调 / 模拟盘只读」的不对称。详见 §3 D 类。

---

## 1. `StrategyConfig` 全字段枚举

来源：`backend/app/domain.py:113-367`（dataclass 定义）+ `:41-44 FEE_RATE_FIELDS`。

### 1.1 费率字段（6 个，**不走配置白名单**）

`commission_rate`、`min_commission`、`stamp_tax_rate`、`handling_fee_rate`、`regulatory_fee_rate`、`transfer_fee_rate`。
- 这 6 个字段同时存在于 `StrategyConfig` 与独立 `FeeConfig`，但**归 `/fees` 系列端点管**（`FeeConfigRequest` / `AccountFeesRequest`），`AccountConfigRequest` 显式拒绝它们（`main.py:259-264` 注释：避免两处写同一状态打架）。
- 前端走 `FeeConfigPanel` / `applyAccountFees`，**不进 `updateAccountConfig`**。
- → 本审计将其**排除在差异表之外**（口径统一，无不对称）。

### 1.2 已废弃 / 兼容字段（2 个）

| 字段 | 状态 | 说明 |
|---|---|---|
| `t_order_amount` | **废弃** | 旧做T金额，现跟随 `installment_amounts[sequence_index]`；仅为兼容老账户快照保留，`from_dict` 不报未知键。两边都无 UI。 |
| `t_target_spread` | **废弃别名** | `_LEGACY_FIELD_ALIASES`（`domain.py:120-122`）把它归一到 `t_target_net_spread`，不是实例字段。 |

### 1.3 现役策略字段（71 个）

去除费率与废弃项后，`StrategyConfig` 共 **71 个现役策略字段**。其中：
- **43 个**：回测 + 模拟盘**都可编辑**（对称，健康）。
- **11 个**：仅回测可编辑（**A 类不对称**）。
- **1 个**：故意两边只读（**D 类**）。
- **~16 个**：两边都只读的冻结/内部字段（见 §4）。

---

## 2. 差异表（不对称字段 + 关键对照）

判定依据（全部 grep 精确核对，非推测）：
- **回测可编辑** = `BacktestPage.tsx` 出现 `updateConfig('<field>', …)`。
- **模拟盘可编辑** = `PaperPage.tsx` 出现 `api.updateAccountConfig(account.id, { <field>… })`。
- **后端白名单** = `AccountConfigRequest`（`main.py:268-365`）含该字段。
- **前端 Pick 白名单** = `api.ts:334` 的 `Partial<Pick<StrategyConfig, …>>` 含该字段。
- **校验/文案** = `configValidation.ts` 的 `validateStrategyConfig`（:85）或 `CONFIG_FIELD_LABELS`（:20）含该字段。

### 2.1 A 类：回测可调，模拟盘不可调

| 字段 | 回测可编辑 | 模拟盘可编辑 | 后端白名单 | api.ts Pick | 校验/文案 | 差异根因 | 影响 + 建议 |
|---|:-:|:-:|:-:|:-:|:-:|---|---|
| `stop_loss_mode` | ✅(1502) | ❌ | ✅(288) | ✅ | ✅ | PaperPage 无 UI | **高**。实盘账户无法把止损切到 ATR 自适应，尽管后端白名单已放行。**建议**：PaperPage 止损面板加 `fixed/atr` 下拉 + 3 个 ATR 参数输入（后端已支持，纯前端补 UI）。 |
| `stop_loss_atr_mult` | ✅(1510) | ❌ | ✅(289) | ✅ | ✅ | 同上 | 同上，配套补。 |
| `stop_loss_atr_floor` | ✅(1513) | ❌ | ✅(290) | ✅ | ✅ | 同上 | 同上。 |
| `stop_loss_atr_cap` | ✅(1516) | ❌ | ✅(291) | ✅ | ✅ | 同上 | 同上。 |
| `right_drawdown_max_adds` | ✅(1446) | ❌（仅 `paper_analytics` 展示） | ✅(297) | ✅ | ⚠️仅 label(64) | PaperPage 无编辑入口 | **中高**。浮盈回撤加仓节流直接影响实盘加仓节奏，回测能调、实盘不能。**建议**：PaperPage 加仓块补两个数字输入（后端 + api.ts 白名单均已就绪，只差 UI）。 |
| `right_drawdown_gap_days` | ✅(1449) | ❌（仅 analytics 展示） | ✅(298) | ✅ | ⚠️仅 label(65) | 同上 | 同上。 |
| `enable_t` | ✅(1387) | ❌ | ✅(268) | ✅ | ❌无（bool） | PaperPage 无做T总开关 | **中**。实盘账户无法从 UI 关闭做T（只能改 `t_daily_count`/准入门槛间接限制）。**建议**：PaperPage 做 T 面板顶部加「启用做 T」`SwitchRow`。 |
| `price_take_profit` | ✅(1479) | ❌ | ❌**不在白名单** | ❌ | ✅ | 后端白名单本身缺失 | **高**。价格轨止盈=trailing 激活点，是核心阈值；创建账户后**连后端都无法局部改**（只能靠 `apply-config` 整套覆盖）。**建议**：若要实盘可调，需同时补 `AccountConfigRequest` + api.ts Pick + PaperPage UI；若刻意冻结则移出回测页或在文档标注「仅创建时定」。 |
| `account_take_profit` | ✅(1482) | ❌ | ❌**不在白名单** | ❌ | ✅ | 同上 | 同上。 |
| `volume_participation` | ✅(1717) | ❌ | ❌ | ❌ | ✅ | 后端白名单缺失 | **低**。成交量参与上限属撮合摩擦口径，实盘由真实盘口决定，冻结合理。**建议**：保持现状，文档标注「回测专用」。 |
| `slippage_bps` | ✅(1715) | ❌ | ❌ | ❌ | ✅ | 同上 | **低**。同上（实盘滑点走 `slippage_model`/`impact_coefficient`，那两个两边都可调）。 |

### 2.2 B 类：模拟盘可调，回测反而没有

**无。** 模拟盘可编辑的全部 43 个字段在回测页都有对应控件——回测页是严格超集。

### 2.3 C 类：两边都能调，但校验/文案缺失（轻微）

| 字段 | 回测 | 模拟盘 | `validateStrategyConfig` | `CONFIG_FIELD_LABELS` | 影响 + 建议 |
|---|:-:|:-:|:-:|:-:|---|
| `add_tier_strict` | ✅(1430) | ✅(656) | ❌无（bool） | ❌无 | 低。bool 开关无需区间校验，但报错/汇总时会裸显字段名。**建议**：补 label `加仓档位分级`。 |
| `installment_scale_mode` | ✅(1434) | ✅(689) | ✅(288) | ❌**缺** | 低。有校验但无中文名，equity 口径填错时 tips 显示 `installment_scale_mode：…`。**建议**：补 label `16笔规模口径`。 |
| `installment_scale_floor` | ✅(1440) | ✅(689) | ✅(292) | ❌**缺** | 低。同上。**建议**：补 label `缩放下限`。 |

### 2.4 D 类：故意不对称 / 兼容保留

| 字段 | 回测 | 模拟盘 | 白名单 | 说明 |
|---|---|---|---|---|
| `a3_require_new_low` | ❌只读（仅 1430 文案提及） | ❌只读（仅 1668 说明文字） | ❌ | **故意只读**。`domain.py:174-177`：默认 `True`，让 A3 档3 靠「此前破过新低」区别于档2。**理由成立**：它是「档位分级」语义的一部分，跟着 `add_tier_strict` 开关整体生效即可，单独暴露易与档位逻辑打架。⚠️ 但 `configValidation.ts:66` 留了一个**孤儿 label**（无任何编辑控件用它），属死代码，建议删除以免误导后人以为它可调。 |
| `t_order_amount` | ❌ | ❌ | ❌ | **废弃兼容**（`domain.py:138-141`）。两边无 UI、不在白名单，仅 `from_dict` 容忍旧键。正常。 |

### 2.5 两边都只读的冻结字段（非不对称，列出备查）

这些字段**回测页和模拟盘都没有编辑控件**（grep 无 `updateConfig`/`updateAccountConfig` 命中），属「代码内定 / 实验口径 / 由别的开关间接控制」，两边一致，**不构成不对称**，但新增字段时容易和「漏加 UI」混淆：

`installment_amounts`（16 笔金额，只暴露 scale_mode/floor）、`limit_pct`（仅合成标的涨跌幅回退）、`right_drawdown`（基线 5%）、`min_add_gap_days`、`oversold_volume_ratio`（档4 缩量阈值，固定 0.80）、`price_armed`、`price_disarm`、`atr_period`、`divergence_ticks`、`vwap_drawdown`、`deep_loss_threshold`、`stop_loss_anchor`、`t_stop_loss_pct`（T 腿专属止损）、`max_invested_pct`、`t_entry_start`。

> ⚠️ 其中 `t_stop_loss_pct`（T 腿专属硬止损，默认 -1.5%）、`max_invested_pct`（单轮个股腿敞口上限）、`stop_loss_anchor`（止损分母锚 first_entry/avg_cost）都是有实盘语义的可调参数，目前**两边都只读**。若产品上希望可调，属「新增可视化」需求而非「补不对称」；但它们同样一个都没进 `AccountConfigRequest`/api.ts 白名单，是潜在的下一批 A 类候选。

---

## 3. 关键不对称字段逐条小结（影响 + 补齐）

1. **`stop_loss_mode` / `stop_loss_atr_mult` / `stop_loss_atr_floor` / `stop_loss_atr_cap`** —— 后端 `AccountConfigRequest` 与 api.ts `Pick` 早已放行，唯独 `PaperPage` 没做 UI，导致实盘账户只能用固定止损、享受不到 ATR 自适应（回测验证过的功能无法在实盘复用）。**补齐成本最低**：纯前端加一个下拉 + 3 个数字输入，复用回测页 1502-1521 的现成逻辑与 `configValidation` 152-173 的现成校验。
2. **`right_drawdown_max_adds` / `right_drawdown_gap_days`** —— 同样「后端 + api.ts 白名单 + 回测页」三处齐备、`PaperPage` 缺 UI，只在 `paper_analytics` 只读展示。加仓节流是实盘风控参数，建议在 PaperPage 加仓块补两个数字输入。
3. **`price_take_profit` / `account_take_profit`** —— **唯一两个「回测可调但连后端白名单都没有」的核心止盈阈值**。实盘账户创建后这两个值被冻结（除非用 `apply-config` 整套覆盖）。需要产品决策：要么补全后端白名单 + api.ts + UI 三件套让实盘可调，要么明确「仅创建时定」并从文档层面固定。
4. **`enable_t`** —— 实盘无法一键关做T。后端 + api.ts 白名单已支持，建议 PaperPage 做 T 面板加总开关。
5. **`volume_participation` / `slippage_bps`** —— 撮合摩擦口径，实盘由真实盘口决定，**建议保持冻结**，但在文档标注「回测专用」，避免后人误当遗漏去补。

---

## 4. 同步更新机制现状

### 4.1 结论：靠记忆 + grep，无 checklist、无守卫机制

新增/改一个 `StrategyConfig` 字段时，**没有任何一份文档或机制**明确列出「要同步改哪几处」。实测证据：

- **唯一的「两处同步」约定**只覆盖校验口径：`configValidation.ts:14` 注释 + `docs/agents/domain-trading.md:46` 都只说「`configValidation.ts` 与 `domain.py::__post_init__` 改约束时两处同步」。**没有**提到 `AccountConfigRequest`、api.ts `Pick`、`BacktestPage`、`PaperPage`、`CONFIG_FIELD_LABELS`、`types.ts`、`paper_analytics`。
- **`domain-trading.md` 对「某字段已可视化」的描述是逐字段、事后追加的散文**（如 :29、:33 各写一句「已在 AccountConfigRequest + 回测页 + 模拟盘面板」），不是一个可对照的字段清单。
- **配置字段没有守卫测试**。对比之下，`strategy_state` 有真正的机制：`strategy.py::STRATEGY_STATE_FIELDS` + `test_strategy_state.py`（`domain-trading.md:64`）——新增状态字段漏登记会被测试拦下。**配置字段缺一个等价的「字段登记清单 + 漏登记即红」的测试**。
- **已有两处真实漂移，证明机制缺失已造成后果**：
  1. **`frontend/src/types.ts` 的 `StrategyConfig` 接口（:40-160）缺 ~14 个后端字段**：`t_entry_start`、`stop_loss_anchor`、`max_invested_pct`、`price_armed`、`price_disarm`、`atr_period`、`divergence_ticks`、`vwap_drawdown`、`deep_loss_threshold`、`limit_pct`、`right_drawdown`、`min_add_gap_days`、`installment_amounts`、`t_stop_loss_pct`。接口已落后于 `domain.py`。
  2. **`api.ts:334` 的 `Pick` 白名单缺 `installment_scale_mode` / `installment_scale_floor`**，但后端 `AccountConfigRequest`（:302-303）和 `PaperPage`（:676/683）都支持这两字段——`PaperPage` 靠把 patch 声明成 `Record<string, unknown>`（:675/1189/1251）**绕过了 `Pick` 的类型约束**才跑通。即：`Pick` 白名单已和后端白名单不同步，且类型层被 `Record` 旁路架空，失去「改字段漏改 Pick 就编译报错」的保护。
- **孤儿 label**：`configValidation.ts:66` 的 `a3_require_new_low` label 没有任何编辑控件引用它，是「加过又撤 UI、label 没清」的残留。

### 4.2 最容易漏的点（按漏改概率排序）

1. **`api.ts:334` 的 `Pick` 白名单** —— 已被 `Record<string, unknown>` 旁路架空，漏改不报错，最隐蔽。**已实际漂移**。
2. **`frontend/src/types.ts` 的 `StrategyConfig` 接口** —— 已实际漂移（缺 ~14 字段）。
3. **`PaperPage.tsx` 编辑面板** —— A 类不对称的主因（11 个字段都是这里缺 UI）。
4. **`main.py::AccountConfigRequest` 白名单** —— `price_take_profit`/`account_take_profit`/`volume_participation`/`slippage_bps` 在此缺失。
5. **`configValidation.ts` 的 `CONFIG_FIELD_LABELS`** —— 已有 3 处缺 label（C 类）+ 1 处孤儿 label。
6. **`paper_analytics` 展示** —— `right_drawdown_*` 只在这里出现、无编辑入口，是「展示了但不可调」的典型漏点。

---

## 5. 建议：新增配置字段同步 checklist

> 把下面这张表落到 `docs/agents/`（建议新建 `docs/agents/config-field-sync.md`），并在新增字段时逐项打勾。带 ★ 的是**当前最容易漏、且已发生漂移**的点。

新增一个 `StrategyConfig` 字段 `<field>` 时，按需同步（策略字段必做 1、5；要可视化再做其余）：

| # | 文件 | 位置 | 做什么 | 何时必做 |
|---|---|---|---|---|
| 1 | `backend/app/domain.py` | `StrategyConfig` dataclass + `__post_init__` | 加字段 + 源头校验（非法值 400） | **必做**（单一真相源） |
| 2 | `backend/app/main.py` | `AccountConfigRequest`（~:258） | 加 `Optional` 字段 + Pydantic `Field` 约束（`ge/le/pattern`），让模拟盘可局部更新 | 若要模拟盘可调 |
| 3 | `frontend/src/types.ts` | `StrategyConfig`（:40） | ★ 加字段声明 + 中文注释 | **必做**（否则前端类型缺字段） |
| 4 | `frontend/src/lib/api.ts` | `updateAccountConfig` 的 `Pick<...>`（:334） | ★ 加进白名单 | 若要模拟盘可调（**别再用 `Record<string,unknown>` 绕过**） |
| 5 | `frontend/src/lib/configValidation.ts` | `CONFIG_FIELD_LABELS`（:20） | 加中文名（避免报错裸显字段名） | **必做** |
| 6 | `frontend/src/lib/configValidation.ts` | `validateStrategyConfig`（:85） | 加与 `__post_init__` 同口径的前端预校验（tips 先提示、后端 400 兜底） | 若有数值/枚举约束 |
| 7 | `frontend/src/pages/BacktestPage.tsx` | FormGrid | 加控件 + `updateConfig('<field>', …)` | 若回测要可调 |
| 8 | `frontend/src/pages/PaperPage.tsx` | 对应面板 | 加编辑控件（`updateAccountConfig`）**或**只读展示 | 若模拟盘要可调/可见 |
| 9 | `backend/app/paper_analytics.py` | 分析输出 | 若需在模拟盘分析里展示 | 视需求 |
| 10 | `backend/tests/` | 如 `test_paper_t_live_wiring.py` | ★ 补 pytest：校验边界 + 模拟盘接线（值从哪来） | **必做**（资金/规则类） |
| 11 | `docs/agents/domain-trading.md` | 对应章节 | 记一笔「已可视化 / 在哪调」 | 建议做 |
| 12 | 版本号 | `backend/app/__init__.py` + `frontend/package.json` + `main.py FastAPI(version=)` | 三处同步 bump | 必做（AGENTS.md 铁律） |

### 5.1 可选的机制加固（治本）

- **仿照 `STRATEGY_STATE_FIELDS` 做一个配置字段登记清单 + 守卫测试**：在 `domain.py` 或单独模块维护「可视化字段 → 是否进 AccountConfigRequest / api.ts Pick / BacktestPage / PaperPage」的映射，写一个测试断言「凡 `AccountConfigRequest` 有的字段，api.ts `Pick` 也得有；凡两边都该可调的字段，两页都得有控件」，漏登记即红。这能把「靠 grep」升级成「靠 CI」。
- **禁止用 `Record<string, unknown>` 给 `updateAccountConfig` 传 patch**（现在 `PaperPage` 3 处这么干），否则 `Pick` 白名单形同虚设。改为 `Partial<StrategyConfig>` 或直接依赖 `Pick` 类型，让漏改 `Pick` 重新变成编译错误。
- **清理 `configValidation.ts:66` 的孤儿 label**（`a3_require_new_low`），并删除已确认冻结字段的误导性 label。

---

## 6. 附：判定方法与可复现命令

本报告全部结论由 grep 精确核对得出，可复现：

```bash
# 回测页可编辑字段（取 updateConfig 的第一个参数）
grep -oE "updateConfig\('\w+'" frontend/src/pages/BacktestPage.tsx | sort -u

# 模拟盘可编辑字段（逐个 updateAccountConfig 调用点的 patch 键）
grep -n "updateAccountConfig" frontend/src/pages/PaperPage.tsx

# 后端白名单
sed -n '258,366p' backend/app/main.py            # AccountConfigRequest

# 前端 Pick 白名单
sed -n '334p' frontend/src/lib/api.ts

# 校验/文案覆盖
grep -nE "issue\('|^\s+\w+:" frontend/src/lib/configValidation.ts
```

**统计口径核对**：回测 `updateConfig` 共 55 处调用（含 `slippage_bps`/`volume_participation` 两个摩擦字段）；模拟盘 `updateAccountConfig` 共 26 处调用、覆盖 43 个字段；`AccountConfigRequest` 50 个字段；api.ts `Pick` 49 个字段（**缺 `installment_scale_mode`/`installment_scale_floor`**）。