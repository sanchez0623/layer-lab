# 参数优化与过拟合防护（后端设计）

何时读我：要改优化模块（`optimization.py` / `optimization_jobs.py`）、加可优化字段、
调过拟合判定阈值，或排查「优化任务没跑 / 结论判错 / trial 落库不对」。

> 本文件是**设计说明**；SQL 变更登记在 `sql-changes.md` 第 4 节台账。
> 相关约定：`conventions.md`（架构原则）、`config-field-sync.md`（新增配置字段）。

## 1. 目标与边界

**目标**：在「回测工作台」之外，用同一套回测引擎批量试参数，并给出**可解释的过拟合判定**，
避免「挑出来的最优参数只是运气」。

**边界（硬约束）**：

| 约束 | 落点 |
|---|---|
| 单一真相源：复用现有回测引擎，不复制交易逻辑 | `optimization_jobs.build_optimization_engine` → `backtest_process.build_funnel_engine` |
| 交易中逻辑定格：每个 trial 是独立回测 | 每 trial 构造独立 `StrategyConfig` 快照（架构原则 3） |
| 配置源头校验：非法配置不进队列 | `optimization.validate_param_space` 用 `StrategyConfig.from_dict` 校验每个候选值 |
| 纯计算与 IO 分离 | `optimization.py` 无 IO；任务/线程/数据库在 `optimization_jobs.py` |
| 列表接口必须分页 | `GET /api/optimizations`、`/trials` 走 `pagination.paginate` |

**不做**：不优化费率/滑点（`FEE_RATE_FIELDS` 与全局费率单一真相源冲突，优化结果无法复现到模拟盘），
不优化标的代码、成交量参与度、涨跌幅限制、ATR 周期等「资金成本/市场结构」字段（见 `FORBIDDEN_FIELDS`）。

## 2. 模块划分

```
backend/app/optimization.py        纯计算：参数空间 / 切分 / DSR / PBO / 稳定性 / 结论
backend/app/optimization_jobs.py   任务管理：串行队列 / 取消 / 续传 / 进程池 / 引擎装配
backend/app/storage.py             3 张表 + CRUD（optimization_jobs / optimization_trials）
backend/app/main.py                7 个 HTTP 端点 + 请求模型 + 测试可替换的 manager 句柄
backend/tests/test_optimization_*.py
```

## 3. 参数空间

### 3.1 白名单

`OPTIMIZABLE_FIELDS: dict[分组, tuple[字段]]`，四个分组：**做T / 加仓 / 止盈止损 / ETF**。
字段一律是 `StrategyConfig` 的真实字段名，**不另设别名**。

`FORBIDDEN_FIELDS` = `FEE_RATE_FIELDS` + `slippage_bps / volume_participation / slippage_model /
impact_coefficient / limit_pct / atr_period / divergence_ticks / vwap_drawdown /
installment_amounts / etf_symbol / etf_defensive_symbols`。

不在白名单的字段一律 400（`parse_param_space` 抛 `ValueError`，全局异常处理器转 400）。

### 3.2 字段格式

```jsonc
// 枚举 / 列表
{"price_take_profit": {"type": "float", "values": [0.1, 0.15, 0.2]}}
{"installment_pattern": {"type": "choice", "values": ["tier_increasing", "tier_flat"]}}
// 区间（含端点）
{"max_holding_days": {"range": [10, 30], "step": 10}}
```

- `type` 省略时按值推断（全 bool → bool，全 int → int，全数值 → float，其余 → choice）。
- `range` 形式：整数型 `step` 必须为整数；浮点型 `step` 默认 `(上限-下限)/10`。
- 候选值去重（保序）。

### 3.3 校验链（提交期，全部 400）

1. `parse_param_space`：字段白名单 / 禁止字段 / 格式 / 类型 / 去重；
2. `validate_param_space`：
   - 组合数 `product(len(values))` ≤ `method_config.max_trials`（默认 2000）；
   - **每个候选值**用 `StrategyConfig.from_dict({**基线配置, 字段: 值})` 试构造，失败即 400
     （如 `price_take_profit=5.0`、`max_holding_days=0`）。

组合之间的交叉约束（如 `trailing_drawdown_pct < trailing_atr_cap`）在提交期不做穷举，
非法组合会在 trial 运行时被 `StrategyConfig.from_dict` 拦下并记为失败 trial（`error` 字段），
不拖垮整批。

## 4. 优化方法

`POST /api/optimizations` 的 `method`：

| method | 行为 | trial 数 |
|---|---|---|
| `grid` | `expand_grid(space)` 全组合，在 `[start_date, end_date]` 上跑 | 组合数 |
| `random` | `sample_random(space, n, seed)`，`n = min(max_trials, 组合数)` | n |
| `holdout` | 按 `split_date` 切 IS/OOS：IS 上跑全部组合选最优，最优参数再跑一次 OOS | 组合数 + 1 |
| `walk_forward` | `make_walk_forward_folds` 切折；每折在 train 上跑全部组合选最优，再用最优参数跑 test（OOS） | 折数 × (组合数 + 1) |

- `sample_random` 的 `seed` 可复现；`n ≥ 组合数` 时直接返回完整网格（顺序确定）。
- `make_walk_forward_folds`：
  - `rolling`：训练窗长度固定 `train_days`，每折前移 `test_days`；
  - `expanding`：训练起点固定为 `start`，训练窗每折累加 `test_days`；
  - 始终保证 `train_end < test_start`，且相邻折首尾相接（测试段不重叠、不留空档）。
- 日期按**自然日**计算（与回测区间口径一致，不做交易日历换算）。

## 5. trial 执行与落库

每个 trial：

```
variant_config = StrategyConfig.from_dict({**基线配置, **本 trial 参数})
engine = build_funnel_engine(store, market, screener, variant_config, account, quan, ...)
report = engine.run()          # 与回测工作台完全同一套引擎
```

落库只保留**摘要**（2000 个 trial 不落完整 `equity_curve`）：

| 列 | 内容 |
|---|---|
| `params` | 本 trial 的参数组合 |
| `metrics` | `SUMMARY_METRIC_KEYS` 白名单标量（total_return / sharpe_ratio / max_drawdown …） |
| `returns_stats` | 日收益的 `n / mean / std / skew / kurt`（kurt 为**非超额**峰度，正态 = 3） |
| `daily_returns` | 由 `equity_curve` 相邻权益比值算出的日收益（round 6 位） |
| `score` | 取 `metrics[score]`（`sharpe_ratio` / `calmar_ratio` / `annualized_return` / `total_return`） |
| `is_oos` | 该行是否为 OOS 验证跑（holdout / walk_forward 的 test 段） |

失败 trial（配置非法或引擎抛错）同样落一行，`error` 记录原因、`score` 为 NULL；
`summarize` 只在**成功且非 OOS**的 trial 里选最优。

### 5.1 任务生命周期

- 状态：`RUNNING → COMPLETED / CANCELLED / FAILED`，进程重启遗留 `RUNNING` → `INTERRUPTED`（可续传）。
- **单作业串行、不排队**：运行期间再提交返回 409（与回测作业同口径）。
- 取消：`threading.Event`，在 trial 边界生效；引擎侧也通过 `hooks["should_cancel"]` 感知，
  正在跑的 trial 会以 `CANCELLED` 报告结束，该 trial 不落库。
- 续传：`POST /api/optimizations/{id}/resume` 按「(fold_index, trial_index) 已落库则跳过」补跑，
  已完成的 trial 直接复用（含 OOS 最优参数的选择）。
- 进度：`progress = 100 * done / total`，`cursor = "done/total"`（`total` 在提交时算好，
  存在 `base_params._total_trials`）。
- 进程池（可选）：设置 `LAYERLAB_BACKTEST_PROCESS_POOL` 后，**同一折内的 IS 组合**走
  `multiprocessing` spawn 子进程并行（子进程按 `base.data_dir` 重建服务、按同口径建引擎）；
  默认关闭，走线程顺序执行。

## 6. 过拟合防护指标

### 6.1 DSR（Deflated Sharpe Ratio）

Bailey & López de Prado (2014)，把「试了 N 次挑最好」的选择偏差扣掉：

```
SR̂  = mean / std                                   （日频，逐期）
SR0 = (1-γ)·Z⁻¹(1-1/N) + γ·Z⁻¹(1-1/(N·e))            γ=0.5772156649, e=2.718281828
DSR = Z( (SR̂-SR0)·√(T-1) / √(1 - γ3·SR̂ + (γ4-1)/4·SR̂²) )
```

- `T = returns_stats.n`，`γ3 = skew`，`γ4 = kurt`（非超额，正态 = 3）。
- `Z` 用 `math.erf` 实现，`Z⁻¹` 用二分法求逆，**不引入 scipy**。
- `n_trials` 为参与选择的配置总数（越多，SR0 越高，DSR 越低）。
- 边界：`n < 2` 或 `std <= 0` → 0.0；`n_trials < 2` → 1.0（只试一次，不存在挑选偏差）。

### 6.2 PBO（Probability of Backtest Overfitting，CSCV）

Bailey et al. (2015)：

1. 把时间轴等分 `S = 10` 段（`T` 不足 10 时取 `T` 内最大偶数）；
2. 枚举全部 `C(S, S/2) = 252` 种「一半 IS、一半 OOS」划分；
3. 每种划分在 IS 上挑 Sharpe 最高的策略，看它在 OOS 上的名次
   `ω = rank/(N+1)`（**rank 1 = OOS 最差**），`λ = ln(ω/(1-ω))`；
4. `PBO = mean(λ < 0)`：IS 冠军在 OOS 落到后半区的比例。

返回 `{'pbo', 'n_combos', 'n_strategies', 'logits'}`。为性能起见，逐策略逐段预计算
`sum / sumsq`，每种划分只用段聚合值算 Sharpe（O(N·S)），不做逐日重算。

### 6.3 稳定性

`compute_stability(space, trials)`：

- `marginal`：每个字段按候选值分组的平均评分（其余字段取平均）——用来肉眼判断「参数方向是否单调」；
- `neighbor_mean_ratio`：最优参数在各字段 **±1 步邻域**的边际均值 ÷ 最优评分；
- `plateau`：`neighbor_mean_ratio >= 0.8`（邻域平坦 = 稳健；尖峰 = 脆弱）。
- 单点空间（没有邻域可比）时 `ratio = 1.0`，不构成「尖峰参数」证据。

### 6.4 结论判定（`OVERFIT_THRESHOLDS`，单一真相源）

| 级别 | 触发条件（任一） |
|---|---|
| `overfit` | `oos_score <= 0`；`decay < 0.3`；`DSR < 0.9`；`PBO > 0.5` |
| `fragile` | `decay ∈ [0.3, 0.5)`；`DSR ∈ [0.9, 0.95)`；`PBO ∈ (0.3, 0.5]`；`neighbor_mean_ratio < 0.8` |
| `robust` | 以上都不触发 |

- `decay = oos_score / is_score`（`is_score > 0` 时；否则 0.0）。`grid` / `random` 没有 OOS，
  跳过 decay 两项，只由 DSR / PBO / 稳定性判定。
- `verdict_reasons` 给出触发原因的可读文本（前端直接展示）。

## 7. HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/optimizations/param-schema` | `{fields:[{name,label,group,type,default,options?,min?,max?}], groups:[...]}`，`default` 直接取 `StrategyConfig` 当前默认值 |
| POST | `/api/optimizations` | 提交异步任务，返回 job view（202）；忙 409；参数非法 400 |
| GET | `/api/optimizations?page&page_size` | 任务列表（分页信封） |
| GET | `/api/optimizations/{id}` | 任务详情（`summary` 已解析为 dict） |
| GET | `/api/optimizations/{id}/trials?fold_index&page&page_size` | trial 列表（分页；不含 `daily_returns`） |
| POST | `/api/optimizations/{id}/cancel` | 取消（job view / `cancelled`） |
| POST | `/api/optimizations/{id}/resume` | 续传（202） |
| DELETE | `/api/optimizations/{id}` | 删除（含 trial）；运行中 409；`{deleted:true, id}` |
| GET | `/api/optimizations/{id}/export?format=csv\|json` | 导出 trial 明细 |

**请求体**：

```jsonc
{
  "name": "优化实验",
  "method": "grid | random | holdout | walk_forward",
  "score": "sharpe_ratio | calmar_ratio | annualized_return | total_return",
  "base": {"mode": "funnel|manual|random", "initial_cash": 4000000,
           "start_date": "2023-01-01", "end_date": "2024-12-31",
           "config": {}, "fees": null, "screener": {"boards": ["创业板"]},
           "symbols": [], "boards": [], "index_gate": "auto", "first_day_entry": true},
  "param_space": {...},
  "method_config": {"max_trials": 2000, "seed": 42, "train_days": 250,
                    "test_days": 60, "window": "rolling", "folds": null,
                    "split_date": "2024-01-01"}
}
```

- `base` 与回测作业同口径：`resolve_config(config, fees)` 解析成完整 `StrategyConfig` 快照后落库；
  `base.data_dir` 由服务端注入（进程池并行时子进程靠它重建服务，不接受客户端指定）。
- 漏斗模式必须给 `screener.boards` 且 `symbols` 为空；手工模式走 `normalize_manual_symbols`；
  随机模式校验 `boards` 随机池非空。
- `holdout` 必须给 `split_date`（落在 `(start_date, end_date]`）；`walk_forward` 必须给
  `train_days` / `test_days`。

**job view**：`{id, name, status, method, progress, cursor, created_at, updated_at, error, summary}`。

**summary**：

```jsonc
{
  "method": "walk_forward", "score": "sharpe_ratio", "n_trials": 12,
  "best": {"trial_index": 3, "params": {...}, "score": 1.2, "metrics": {...}},
  "verdict": "robust | fragile | overfit", "verdict_reasons": ["decay=0.12 < 0.3"],
  "is_oos": {"is_sharpe": 1.1, "oos_sharpe": 0.8, "decay": 0.72},
  "dsr": 0.98, "pbo": {"pbo": 0.21, "n_combos": 252, "n_strategies": 12, "logits": [...]},
  "stability": {"neighbor_mean_ratio": 0.93, "plateau": true, "marginal": {...}},
  "thresholds": {...}, "folds": [{"fold": 0, "train": [s, e], "test": [s, e],
                                  "best_params": {...}, "is_score": 1.1, "oos_score": 0.8}]
}
```

## 8. 存储

3 张表（DDL 与台账见 `sql-changes.md`）：

- `optimization_jobs`：任务（`base_params` / `progress` / `summary` / `error`）；
- `optimization_trials`：每 trial 一行，`idx_opt_trials_job(job_id, fold_index, trial_index)` 服务
  按任务/按折分页；
- 删除任务时级联删 trial（`delete_optimization_job`），避免孤儿行。

## 9. 测试地图

| 文件 | 覆盖 |
|---|---|
| `test_optimization_space.py` | 白名单/禁止字段/非法候选值/组合上限、grid 数量与顺序、random 可复现、walk-forward 折边界 |
| `test_optimization_metrics.py` | DSR 与 `statistics.NormalDist` 独立实现逐值一致、PBO 方向（过拟合高 / 干净低）、稳定性、summarize 三种结论 |
| `test_optimization_jobs.py` | grid/holdout/walk_forward 调度、取消、续传跳过已完成、删除、并发拒绝、恢复、进程池 |
| `test_optimization_api.py` | 端到端：param-schema / 提交 / 详情 / 分页 / 导出 / 取消 / 删除 / 400·409·404 |

## 10. 扩展指引

- **加可优化字段**：① 确认字段在 `StrategyConfig` 里且不属于 `FORBIDDEN_FIELDS`；
  ② 加进 `OPTIMIZABLE_FIELDS` 对应分组；③ 在 `FIELD_META` 补 `label/type/min/max/options`；
  ④ 单测里 `param_schema()` 的字段清单断言会自动覆盖。默认值不用手抄（取自 `StrategyConfig()`）。
- **调阈值**：只改 `OVERFIT_THRESHOLDS`（前端展示的 `thresholds` 同步更新）。
- **换评分**：加进 `SCORE_FIELDS` 并同步 `OptimizationRequest.score` 的 `Literal`。
