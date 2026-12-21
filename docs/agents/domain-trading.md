# 领域要点：交易撮合 / 做T / 止盈 / 加仓

> **何时读我：改交易撮合/做T/止盈/加仓/strategy_state/baostock时**
>
> 本文是从 `AGENTS.md` 抽出的领域要点留档，收录每条的结论、关键约束、参数默认值、涉及文件/函数名与关联单测名。长篇事故复盘压缩为一行结论 + 指向对应单测，不复述故事。改这些逻辑前先对照本页，避免重复踩坑。

## 撮合与申报

- **T+1 可卖**：`broker.new_day` 只在真正跨交易日时清零 `today_*_buy_qty`；撮合每根 K 线都会调它，别无条件 reset。
- **分板块申报口径**：股数计算必须走 `trading_rules.rules_for(symbol)` 的 `min_qty`/`step`（科创板 200/1，创业板·主板 100/100），不要写死 100 股整手。
- **16 笔序列**：高价股按「方案 2」——金额不足最小申报也按最小申报建仓（`board_buy_quantity`），宁可略微透支该笔预算也不跳过。

## 止盈

- **两轨各自独立阈值（v4.2.0 起）**：价格轨用 `price_take_profit`（默认 15%），账户轨用 `account_take_profit`（默认 15%），
  各自比较、互不影响。此前账户轨比较也读 `price_take_profit`，`account_take_profit` 是**死旋钮**（后端白名单都不收）。
  实现：`strategy._effective_take_profits(holding_days) -> (price_tp, account_tp, overridden)`，
  `_effective_take_profit(holding_days)` 保留为兼容包装（返回价格轨），既有调用点零改动。
- **两轨口径**：`price_return` = 个股腿浮动盈亏 / 成本锚（`stop_loss_anchor`，默认 `avg_cost`）；
  `account_return` = `price_return` 再加本轮做T/逆T净贡献 `t_net_profit`（分母不变）。
  账户轨（含做T净利）通常先于价格轨到点，这是两条轨都存在的意义。
- **判定顺序不变（自上而下）**：事件熔断 → **价格轨** → **账户轨** → 硬止损 → 超期未 arm 即清
  （`unarmed_clear`）→ 最大持仓天数强平（已 arm 豁免）→ trailing 峰值回撤 → Armed 量价背离 / VWAP 回撤辅助清仓。
  第 2、3 步共用 `_take_profit_hit` 单一真相源（arm / 清仓 / 超期降阈三个分支不复制）。
- **超期降阈对两轨同时生效**：`max_holding_mode="tp_override"` 且持有 ≥ `max_holding_days` 时，
  两轨各自取 `min(自身基准, holding_tp_override)`；降阈命中且未 arm → **直接清仓**（不叠加移动止盈），
  已 arm → 继续按 trailing 追踪（赢家不被强平打断）。`close_reason` 文案沿用
  `超期持仓N日_止盈降至X%` / `超期持仓N日_账户轨止盈降至X%`。
- **trailing 交互**：任一轨先到点、`trailing_take_profit_enabled` 开、未 arm、且未超期降阈 → 只 **arm** 不清仓；
  arm 后按账户浮盈峰值回撤判清仓（`_effective_trailing_drawdown`）。
- **迁移兜底**：`StrategyConfig.from_dict` / `from_snapshot` 在入参**缺 `account_take_profit` 且存在
  `price_take_profit`** 时回填 `account_take_profit = price_take_profit`（显式传值不回填，方向单向）。
  目的：老账户存储 / 旧报告快照 / 旧预设只带 `price_take_profit`，回落默认 15% 会把曾设 10% 的老账户悄悄放宽；
  回填后与旧行为逐字等价。
- **接口**：`AccountConfigRequest` 放行 `price_take_profit` / `account_take_profit`（`ge=0, le=1`）——
  `1.5` 由 Pydantic 拦成 422，`0` 由 `__post_init__` 拦成 400（单一真相源），下一根 K 线起生效。
  可视化：回测页与模拟盘「止盈」分组各两个独立可编辑字段（各自保存按钮，无一致性提示、无自动同步）；
  `STRATEGY_RULES` 文案已改为「账户轨按 `account_take_profit` 独立判定」。
- **Armed 区间**：价格轨浮盈 **10%~15%** 进 Armed 区间（`price_armed` / `price_disarm`），
  内含**量价背离**、**VWAP 回撤 4%** 两个辅助清仓点。
- ⚠️ **历史结论口径提示（2026-12-21 之前）**：该日期之前产出的任何「账户轨」结论 / 报告 / 调参复盘，
  都建立在「账户轨复用 `price_take_profit`、`account_take_profit` 不生效」的旧实现上——等价于「价格轨结论」，
  **不能**用来评价 `account_take_profit` 的独立效果；引用旧数据必须标注「旧口径（账户轨复用价格轨）」，
  评价新语义需重跑。要复现旧结论：令 `price_take_profit == account_take_profit`（默认即如此，行为逐字等价）。
- 单测：`backend/tests/test_account_take_profit_track.py`（两轨语义）、
  `backend/tests/test_paper_config_take_profit.py`（`/config` 边界）。

## ETF beta / 补位（cash_parking）

- **两条腿**：主腿 `etf_beta_enabled`（创业板 ETF，指数均线择时）；补位腿 `etf_defensive_enabled`（双空仓停车场：个股与 159915 都空仓、且当日未选出个股时，T+1 开盘按预算等权买入勾选的 ETF）。
- **补位腿出场**：让位优先（159915 恢复入场 / 个股买入现金不足）。自身技术出场有两条，各有显式开关：
  - `etf_defensive_exit_ma_enabled`（默认开）：跌破 `etf_defensive_exit_ma_days` 日线卖出；
  - `etf_defensive_hard_stop_enabled`（默认开）：较建仓成本回撤 `etf_defensive_hard_stop_pct` 卖出。
  - 关掉开关只是停用该条出场，数值保留可随时重开，让位卖出不受影响；回测页在 cash_parking 块内可视化。
- 回测与模拟盘共用 `beta_sleeve.py` 的判定（架构原则 1）；cash_parking 的入场/自身技术出场在回测引擎接线。
- 单测：`backend/tests/test_dual_etf.py`。

## 做T

- **做 T 退出（净利止盈 + T+1 硬截止）**
  - 平 T 目标价 = T 仓均价 ×(1 + `t_target_net_spread` + `_t_roundtrip_cost()`)，即**扣完成本后净赚 `t_target_net_spread`（默认 3%）**才平，不是毛价差。
  - 成本率由 `_t_roundtrip_cost()` 统一估算（双边佣金/经手费/证管费/过户费 + 卖出印花税 + 双边滑点 ≈0.1%）；准入门槛 `_t_eligible` 复用同一口径。
  - 资金硬截止：**截止日 `t_exit_cutoff_day`（默认 `T+1`，下拉可选 `T+0`）到 `t_exit_cutoff`（默认 14:50）仍未止盈则无条件强平**（reason「T+1尾盘截止平T」/「T日尾盘截止平T」）。
  - 用 `position.t_qty > today_t_buy_qty` 区分隔夜仓（T1）与当日仓（T0）——**`T+1` 口径下 T0 当日不强平**可留到 T1，保证做 T 资金最迟 T+1 收盘前了结；`T+0` 口径不看隔夜与否、当日到点必平。
  - 三个参数（`t_target_net_spread` / `t_exit_cutoff_day` / `t_exit_cutoff`）都在模拟盘做 T 面板与回测页可视化编辑。
- **做T每日次数可配置（`t_daily_count`，默认 1，3.6.1 起）**
  - 一个交易日内最多允许的做T完整回合数（一次 T 建仓→平仓 = 1 回合）；默认 1 = 旧行为（每日一次），可配置放大到每天多次（1~20）。
  - 计数走 `strategy.t_traded_today_count`（T BUY 成交时 +1，`start_day` 清零；取代旧 bool `t_traded_today`，`load_state` 自动迁移旧 bool）。
  - `_t_eligible` 以「当日已达 `t_daily_count` 上限」拦截；每回合先平掉上一回合 T 仓才能再开（`position.t_qty` 天然互斥），T SELL 成交时复位 `t_order_submitted` 允许下一回合。
  - 已在 `AccountConfigRequest`（可局部更新）+ 回测页 FormGrid + 模拟盘「做 T 面板」可视化编辑。
  - 单测：`backend/tests/test_t_daily_count.py`。
- **做T准入的四阈值已可视化（2.5.0 起）**
  - `t_min_amplitude`(4%) / `t_min_turnover`(3%) / `t_max_turnover`(12%) / `t_min_expected_net_spread`(3%)。
  - 已进 `AccountConfigRequest`（可局部更新）+ 回测页 FormGrid + 模拟盘「做 T 准入门槛」块。
  - `StrategyConfig.__post_init__` 校验 `0 <= t_min_turnover <= t_max_turnover <= 1`、振幅/期望净利在 (0,1]——自相矛盾的值必须在源头 400，而不是让做T准入悄悄恒 False。
  - 单测：`backend/tests/test_paper_t_live_wiring.py`。
- ⚠️ **做T准入的换手率/盘口只有回测与模拟盘两条喂法，别再加第三条**
  - 回测：`quan_data.load_minute5` 的代理值（bid/ask = close±0.1%、换手取当日日线）+ `backtest.py` 显式传 `daily_amplitude`/`daily_turnover_rate`。
  - 模拟盘 live-tick：`main.apply_bar` 把**实时快照** bar 的 `turnover_rate`/`bid`/`ask` 经 `live_turnover`/`live_bid`/`live_ask` 传下去（腾讯只把快照挂在最后一根未完成 5 分钟 bar 上，那根会被 `recent_bars` 的 timestamp 过滤丢掉，所以**已收盘 bar 上恒无**这两个值）。
  - 事故一行结论：`40f24d6` 加了这三个入参 + 单测却没接 `apply_bar` 的调用点，导致模拟盘做T准入恒 False（架构原则 1 的隐性违背）——改做T准入前务必确认「这条路径的值从哪来」。
- **深跌幅当日做T（`t_deep_drop_pct`，默认 0.10）**
  - 当日盘中跌幅（相对前收）**≥ 阈值**时绕过底仓笔数门槛（`sequence_index ≥ t_min_base_entries`，默认 1 笔 = 首笔建仓后即可做T）允许做T（20cm 板极端恐慌日抢反弹，退出仍走净利止盈 + T+1 尾盘强平）。
  - 阈值**大于 0 即可开启**（2026-11-22 起取消原「必须 ≥10%」下限，可设 10% 以下低门槛回测）；None/0 = 关闭；`__post_init__` 校验开启时须 (0,1]。模拟盘做T面板与回测页均可视化编辑。
- **逆T（Reverse-T，先卖后买，3.17.0 起）**
  - **方向**：与正T（先买后卖）相反——高位**高抛**部分底仓建「缺口」，低位/尾盘**回补**还原底仓，赚高抛低吸价差。独立账本（`Position.reverse_t_qty`/`reverse_t_cost`/`today_reverse_t_buy_qty`），**不复用** `t_qty`。
  - **净利口径**：逆T realized 同时累加进统一 `t_net_profit`（一个「做T净贡献」）与独立 `BrokerAccount.reverse_t_net_profit`（单独归因）。回补（BUY RT）时才实现 `realized = reverse_t_cost − 回补成本`；高抛（SELL RT）只建缺口、`realized=0`，不重复计入。`t_net_profit`/`t_trade_count` 口径**已含逆T**（purpose ∈ {T, RT}）；`reverse_t_*` 是其子集，不额外计权益（避免双重计算）。
  - **准入**：复用正T四阈值（`t_min_amplitude`/`t_min_turnover`/`t_max_turnover`/`t_min_expected_net_spread`）、底仓笔数 `t_min_base_entries`、`_t_roundtrip_cost()`、`_t_order_amount()`，**不设独立阈值**。`_t_eligible_reverse` 叠加逆T专属闸：`enable_reverse_t` 总开关、每日次数 `reverse_t_daily_count`、`add_submitted_date==bar.date→False`（永久仓优先）、硬前置 `permanent_sellable_qty ≥ board_sell_threshold`、`one_sided_up` 过滤（连续 3 收涨达标不做逆T防卖飞）、亏损熔断 `reverse_t_daily_loss_cap`。
  - ⚠️ **振幅/换手/盘口必须从 `apply_bar` 同样接线**（与 `_t_eligible` 逐字一致），否则重蹈「准入恒 False」事故。单测 `test_reverse_t_eligibility_wiring_amplitude_turnover_from_apply_bar` 是逆T版回归防线。
  - **高位触发（v1 只做当日涨幅）**：`bar.close/bar.prev_close − 1 ≥ reverse_t_rally_pct`（默认 2%，0 = 关闭）时高抛；VWAP 偏离触发留 v2。时间窗 `[reverse_t_entry_start, 14:00)`。缺口体量 `min(目标金额折股, permanent_sellable_qty × reverse_t_max_gap_ratio)`（默认 0.5 = 最多高抛一半可卖底仓防卖飞）且 ≥ 板块最小申报。
  - **退出三档（优先级）**：尾盘硬截止 `reverse_t_exit_cutoff`（默认 14:50，无条件回补、**不留隔夜裸缺口**）> 止损卖飞 `reverse_t_stop_loss_pct`（默认 −1.5%，`bar.close ≥ 净卖价×(1+|stop|)` 强制回补）> 净利回补（`bar.close ≤ 净卖价×(1−spread−cost)`）。每股净卖价基准 `reverse_t_cost / reverse_t_qty`（开仓即定格，改配置不回填在途缺口，架构原则 3）。
  - **正逆T同日互斥**：`reverse_t_qty>0 → _t_eligible False`（做了逆T当天不做正T）；`t_qty>0 → _t_eligible_reverse False`（反之亦然）。
  - **清仓守卫**：`_liquidation_requests` 在有缺口（`reverse_t_qty>0`）时**先发 BUY RT 回补还原底仓**，再发清仓卖单——否则永久裸缺口无法通过轮动买回。回补不占 `today_permanent_buy_qty`，保证次日底仓可卖数量完全恢复（T+1 资金：卖出所得当日即可回补）。
  - **状态字段**（`STRATEGY_STATE_FIELDS`，4 个）：`reverse_t_order_submitted`/`reverse_t_exit_submitted`/`reverse_t_traded_today_count`/`reverse_t_realized_today`，`start_day`/`reset_round` 清零。
  - **手工下单不开放 RT**（`PaperOrderRequest.purpose` 仅 `PERMANENT`/`T`）——逆T 仅由自动策略驱动。
  - **参数默认**：`enable_reverse_t=False` / `reverse_t_target_net_spread=0.012` / `reverse_t_stop_loss_pct=-0.015` / `reverse_t_exit_cutoff="14:50"` / `reverse_t_entry_start=None` / `reverse_t_rally_pct=0.02` / `reverse_t_daily_count=1` / `reverse_t_max_gap_ratio=0.5` / `reverse_t_daily_loss_cap=None`。均进 `AccountConfigRequest` + 前端做T分组（回测页 + 模拟盘做T面板）可视化编辑，`__post_init__` 与前端 `configValidation.ts` 两处同口径校验。
  - 单测：`backend/tests/test_reverse_t.py`。

## 配置校验

- **「前端 tips 先提示，后端 400 兜底」**：前端 `frontend/src/lib/configValidation.ts` 与 `domain.py::StrategyConfig.__post_init__` 同口径预校验——字段下方红字 tips + 有错时**暂停自动保存**并阻止运行/应用到模拟盘，真出 400 时把后端 detail 原样显示。改约束时两处同步（后端仍是唯一真相源）。
- ⚠️ **幽灵配置键**：服务器历史回测报告（如 P5-base 00e01918）的 config 里可能含 `add_tier_strict`/`t_deep_drop_pct` 键——2026-11-16 起它们已是合法字段；更早的报告若还带其他未知键，`StrategyConfig.from_dict` 会拒绝（400），导入前需剥离。

## 加仓

- **16 笔加仓模式（`installment_pattern`，v3.19）**
  - 四选一替代旧开关，金额曲线 + A3 严格度一次设定：`tier_increasing`=少到多（10/20/30/40 万各 4 笔，现行默认）/ `tier_decreasing`=多到少（40/30/20/10 万各 4 笔）/ `tier_flat`=平均（25 万×16）/ `uniform`=全档统一旧 A3（含破新低前置，金额沿用少到多）。总投入均 400 万。
  - **真相源与派生**：`installment_pattern`（`strategy.py` 预设表 `installment_pattern_presets()`）显式指定时，在 `StrategyConfig.__post_init__` 覆盖 `installment_amounts` + `add_tier_strict`；`None`（老账户/旧报告/旧预设）保持原字段不动，零行为变化。前端 `effectivePattern()` 从老 config 推断展示模式，点选即迁移。
  - **缩放继承**：所有模式共用同一套 `installment_scale_mode`（fixed/equity）+ `installment_scale_floor` 口径，走 `_installment_amount()` 单一真相源（首仓/加仓/尾盘首笔/做T 四处）。
  - **轮次定格（架构原则 3）**：`STRATEGY_STATE_FIELDS::round_installment_snapshot`（json）在首仓成交时快照 `installment_pattern`/金额序列/严格度/规模口径，轮次内切模式**不影响在途交易**（`_installment_amount` 与 `_add_signal` 均优先读快照），下一轮首仓重新取当前 config；`reset_round` 清零；老账户无快照自动回落 config，不崩、不回填。
  - 可视化：回测页「加仓」分组四卡选择器（替代 SwitchRow）、模拟盘「16 笔加仓模式」面板点选即保存；`AccountConfigRequest.installment_pattern` 白名单 + 正则约束；`paper_analytics` 开关面板展示模式中文名。单测 `test_installment_pattern.py`（15 项：派生/覆盖/旧配置/非法值/缩放继承/轮次定格/API 接线）。

- **最大个股持仓金额（`max_stock_position_amount`，v4.1.0）**
  - **字段与单位**：`StrategyConfig.max_stock_position_amount: float`，单位**元**；**`0` = 不限**（字段非空、默认 `0.0`；老配置/显式 `null` 在 `__post_init__` 映射为 `0.0`，存储/接口/UI 三处统一以 0 为准）。负数抛 `ValueError`，直接 `from_dict` 路径 → 400，模拟盘白名单 `ge=0` 在 Pydantic 层先拦为 422。
  - **生效范围**：**仅** `installment_scale_mode="equity"` 生效；`fixed` 口径零行为变化（16 档金额与越界收敛完全不变）。封顶口径 = `min(等比缩放金额, 上限 − account.permanent_cost)`，在 `strategy._installment_amount()` 单一真相源内实现（首仓/加仓/尾盘首笔/做T 同一入口）。
  - **成本口径**：`account.permanent_cost`（本轮累计永久投入，**含买入费用**），不是当前市值；做T/逆T/ETF 腿（`t_cost`/`beta_cost`）**不计入**上限——做T 独立账本，`_t_order_amount` 传 `apply_position_cap=False`，底仓满额时做T 也不缩量。
  - **先到先停**：剩余额度为 0 时 `_installment_amount` 返回 0；四条永久仓发单路径（`on_daily` 首仓/加仓、`_tail_entry_requests`、`_tail_add_requests`）在 `amount <= 0` 时直接 `return []`，不产出 `quantity=0` 的废单、也不触发 ETF 让位卖单。允许最后一手按板块最小申报（`board_buy_quantity`）略微透支上限（≤1 手），不因「买不起最小申报」跳过该笔。
  - **轮次定格（架构原则 3）**：首仓成交时写入 `strategy_state.round_installment_snapshot["max_stock_position_amount"]`，轮内改全局 config 不回填在途轮次；`reset_round` 清零，老账户无快照回落 config。
  - **可视化**：回测页「加仓」分组「缩放下限（倍）」之后的金额输入（单位万，常显数字、`0 = 不限`）、模拟盘「最大个股持仓」面板（留空 = 沿用当前值，显式 0 清回不限）；`AccountConfigRequest.max_stock_position_amount` 白名单（`ge=0`，负数 422）、`/api/strategy/defaults` 顶层返回 `0.0`、`paper_analytics.paper_strategy_switches` 加仓分组展示（`enabled` 仅在 equity 且 cap>0 时 True，`value` 形如「50万」/「不限」）。
  - 单测：`backend/tests/test_max_stock_position_amount.py`（domain 默认 0.0/0 保持/None 映射/负数、fixed 全档回归、equity cap=0 不封顶/封顶/剩余额度/达上限、四条发单路径无废单、做T 不受限、快照定格、API 接线、开关面板）。

- **加仓按档位「先松后紧」（`add_tier_strict`，默认开；新配置由 `installment_pattern` 派生）**
  - A3 浮亏加仓信号按 `sequence_index // 4` 分 4 档逐级叠加条件：档1 最松（浮亏+缩量<5日均量）→ 档2 +收盘站回前3日低点 → 档3 +此前破过新低（`a3_require_new_low`，**默认 `true` = 要求**，让档3 真正区别于档2；设 `false` 时不要求，此时 `new_low_ok` 恒真、**档3 与档2 条件相同**）→ 档4 最严（缩量须 < 5日均量×`oversold_volume_ratio`，默认 **0.80**；原 0.50，2026-11-27 放宽）。
  - 浮盈右侧回撤 5% 加仓不受档位影响，但有专属节流：单轮最多 `right_drawdown_max_adds`（默认 3）次、两次回撤加仓至少隔 `right_drawdown_gap_days`（默认 2 = 相邻交易日不能连加）个交易日；从本轮成交记录推导（`_right_drawdown_blocked`），A3 浮亏加仓不受这两条闸。关闭（`add_tier_strict=false`）= 全档统一原始 A3（含「必须破过新低」前置，向后兼容）。
  - **执行口径**：有 5 分钟数据时，T 日 14:30–14:50 用当日合成日线判定，下一根 5 分钟 K 开盘执行（同日 14:35 起，**不是次日开盘**）；无盘中数据时走 `on_daily`，按日线收盘信号次日开盘执行。
  - **缩量口径**：盘中路径的「当日量」是 14:30 累计量（实测约全天 77%~94%，中位 88.7%），却与前 5 日**全天**均量比较，系统性偏松；日线路径才是全天量对全天量。两条路径严格度不同，改动时注意。
  - 哨兵单测：`test_tiered_a3_spec_progression`（规范是「档4 才收紧 ×0.5」，不是 reflog 恢复的 3d91e4a 旧实现）。
- **加仓间隔按成交日期动态换算**
  - 「间隔 ≥ `min_add_gap_days` 交易日」判定用 `_add_gap_blocked`——以最近一笔永久仓成交日为基准，按 `history ∪ {bar}` 中 (成交日, bar.date] 的交易日数计算；旧行序号口径（`session_index − last_add_session`）仅在账户无成交记录时兜底。
  - 事故一行结论：2026-11-16 第二次联特误拦——数据集刷新去重/补数让行序号整体移位（当日 session_index=240 vs 存储值 241 → gap=−1 误拦），日期口径天然免疫。

## strategy_state

- **单一来源 + 不变式自愈**
  - 策略状态字段清单收敛在 `strategy.py` 的 `STRATEGY_STATE_FIELDS`（`state_dict`/`load_state` 由它生成，新增字段漏登记会被 `test_strategy_state.py` 拦下）；落库结构带 `state_version`。
  - `ensure_round_state` 在每个 live-tick 载入状态后校验不变式「sequence_index>0 ⇒ last_add_price / last_add_session / round_entry_date 非空」，违反时从最近 sequence_index 笔永久仓买入自愈并打 `[strategy-state]` 日志；无法自愈（无成交记录）时告警。
  - 事故一行结论：2026-11-16 的 64f692bb 卡死（有持仓但 last_add_price=null，加仓永远不发）就是缺这道防线的教训。
  - 另：关闭自动策略只暂停调度、不清状态（`/reset` 才是重开一轮）。

## baostock

- **禁止并发**：baostock 数据源不能并发访问，并发会被服务端拉黑（封 IP/账号）。任何调用 baostock 的路径必须串行化。
  - `universe.py` 已做对：单 login 复用全部查询 + `threading.RLock` 串行 + 后台单线程回补（`_relogin` 定时轮换）。
  - ⚠️ `market.py` 是隐患：`fetch_baostock_daily` / 两处 `fetch_*_index` 各自独立 `bs.login()`（约 317/378/431 行），**没有全局锁**；调度线程（paper-scheduler）与用户触发请求并发打 baostock 会撞车。新增任何 baostock 调用前，先确认已被全局锁串行化，或复用 `universe.py` 的会话，别再各开 login。
  - 默认数据源已是 quan_parquet（只读本地 parquet，无并发限制），只有回落旧链路时才真正打 baostock——回落路径同样要串行。

## 飞书通知（模拟盘成交推送，3.5.0 起）

- **模块**：`backend/app/notifier.py`（`FeishuNotifier` + `gen_sign` + `build_card`），配置存 `app_settings` key=`feishu_notify_v1`（`webhook_url` / `sign_secret` / `enabled`）；模拟盘页「飞书通知」面板可视化编辑；环境变量 `WB_FEISHU_WEBHOOK` / `WB_FEISHU_SIGN_SECRET` 可作默认值（页面未配置时生效）。
- **触发点两个**（都在 `main.apply_bar` + 手工挂单端点，均带 `notify=` 开关）：
  - **信号**：策略/手工**新挂委托**即推「拟买入/拟卖出」卡片（`feishu.notify_orders`，turquoise/orange 头 + 待撮合说明），让用户第一时间知道出了买卖信号；
  - **成交**：`process_bar` 实际**成交**后再推「已成交」确认卡片（`feishu.notify_fills`，绿/红头）。信号→成交通常隔一根 5 分钟 K 线（委托 `NEXT_BAR`/`NEXT_OPEN`）。
  - **`/advance` 数据集回放传 `notify=False`**（一次推多根 bar，开了会刷群），两个触发点都跳过。回测路径不接通知。
- **签名校验**（机器人开了「签名校验」时必填密钥）：把 `timestamp + "\n" + 密钥` 当 HMAC-SHA256 的 key，对**空字符串**求签名再 Base64；`timestamp`（秒级）与 `sign` 放请求体最外层。飞书 `code=19021` = 签名不过或时间戳超出 1 小时。
- **旁路降级**：通知失败只打 `[feishu]` 日志，绝不抛到撮合主流程；未配置地址时不发请求。卡片 schema 用 `msg_type=interactive` + `card.elements`/`header`（schema 1.0，已用真实 webhook 验证 `code=0`）。飞书限流 100 次/分钟、5 次/秒、单条 ≤20KB。
- 单测：`backend/tests/test_feishu_notify.py`（签名黄金向量、卡片结构、降级、API 契约、成交→推送接线）。
