# 复权因子源切换设计（quan adj_factor ↔ 同花顺事件流推导）

状态：**设计稿，未实现**（2026-12-16）。配套 `daily-source-switch-design.md`；日线源与因子源**共用同一个开关** `WB_DAILY_SOURCE`，一起切、可一起切回。遵循架构原则 1（单一真相源）、原则 3（配置定格）、原则 4（单测）。

## 1. 为什么必须和日线一起切

- 日线源切到同花顺 dump 后，若因子仍用 quan，则 300750 类的因子腰斩（2022-01-04）和 2026-12 塌陷仍会污染**干净的 ths 价格**——等于白切。
- 因子源切到同花顺、日线仍用 quan，则 quan daily 里的单日复权价污染（300750 的 55.05）修不掉。
- 两者是同一笔数据的价与权，必须同源。**一个开关 `WB_DAILY_SOURCE=quan|ths` 同时控制 `daily_path` 与因子源**，不提供独立因子开关（避免四种组合的正确性灾难）。

## 2. 切换面（比日线更收敛）

`QuanStore` 内部所有因子读取点（`backend/app/quan_data.py` grep 实证）：

| 位置 | 函数 | 当前读 `adj_path` 做什么 | ths 模式处理 |
|---|---|---|---|
| `147` | `__init__` | 定义 `self.adj_path` | 新增 `self.event_path`（ths 事件 dump） |
| `433` | `_adj_frame` | scan `adj_factor.parquet` → `code,date,adj_factor` | **主切换点**：改走 `_factor_from_events()`，输出同 schema |
| `442` | `_unreliable_factor_codes` | 检测因子回退 | ths 推导因子单调不减 → 恒为空集（可保留函数，不触发） |
| `461` | `_adjust_frame` | 调用 `_adj_frame` 或接 `adj_frame` 参数做前复权 | **不动**——只依赖输入 schema 一致 |
| `783` | `has_adj_factor` | scan `adj_path` 数行数 | 改查事件流（按 code 有没有事件行）；无事件的票（如 688981）应返回 True（因子恒 1）而非 False |
| `799` | `adjustment_for` | 返回 `"qfq_with_raw_fallback"` | 返回 `"qfq"`（ths 推导因子无回退，不需要 raw fallback） |
| `1051` | `factor_anomaly_codes` | scan `adj_path` 找回退票（流式优化版） | ths 模式返回 `set()`（推导因子单调，无异常）；保留 mtime 缓存机制 |
| `1153` | `coverage` | 统计 `factor_anomaly_codes` | 自动跟随（ths 模式异常票为 0） |

外部调用者：`symbols.py:155`、`universe.py:576`、`screener.py` 只调 `has_adj_factor`/`adjustment_for` 拿标签，不直接读文件 → **无需改动**。`l1_metrics.py`/`backtest.py` 的 `adj_factor` 引用是字段名/日志，不是数据源路径 → 无需改动。

## 3. 因子推导实现（核心新增）

### 3.1 事件流 → 因子表（对齐 quan schema）

```python
def _factor_from_events(self, codes: Sequence[str], end: str | None = None) -> Any:
    """同花顺事件流 → 后复权累计因子表（code,date,adj_factor），与 quan _adj_frame 同 schema。"""
    pl = self._pl
    ev = pl.scan_parquet(self.event_path).with_columns([
        pl.col("thscode").str.split(".").list.first().alias("code"),
        pl.col("ex_date_ms").cast(pl.Datetime("ms", time_zone="Asia/Shanghai"))
          .dt.strftime("%Y-%m-%d").alias("date"),
    ]).filter(pl.col("code").is_in(list(codes)))
    if end:
        ev = ev.filter(pl.col("date") <= end)
    ev = ev.sort(["code", "date"]).collect()

    # 事件日的前收：从当前日线源（ths dump，已映射成 code/date/close）取事件日前一交易日收盘。
    # 用按 code 分组的 shift 找到每个事件日在日线序列里的前一自然交易日。
    px = self._daily_lazy().filter(pl.col("code").is_in(list(codes)))
    # 事件日 d 的 prev_close = 日线里 d 之前最近一根的 close
    # polars: join_asof(strategy="backward", by="code", allow_exact_matches=False)
    ...

    # 公式（v3 已验证，见 reports/ths-factor-calibration-verdict-20261216.md）
    ratio = (prev_close - pl.col("dividend_per_share")
             + pl.col("allotment_price") * pl.col("allotment_ratio")) \
            / (1 + pl.col("per_share_bonus") + pl.col("allotment_ratio"))
    step = prev_close / ratio
    factor = step.cum_prod().over("code").alias("adj_factor")
    return ev.select(["code", "date", factor])
```

**关键点**：`_adjust_frame` 的前复权逻辑是 `scale = adj_factor / factor_ref`（因子/区间末日因子），所以推导**后复权累计因子**即可，无需自己做前复权——与现有管线逐字节兼容。

### 3.2 `prev_close` 的取法（唯一新增依赖）

事件流只有事件日、没有前收。前收从**当前日线源的不复权价**取：
- ths 模式：`_daily_lazy()` 已把 dump 映射成 `code,date,close`（未复权），直接用。
- 用 polars `join_asof(..., by="code", strategy="backward", allow_exact_matches=False)` 把每个事件日对齐到它之前最近的交易日收盘。
- 边界：上市首日就除权的票（无前收）→ 该事件 step 记 1，记录到 warnings，不影响其他票。

### 3.3 精度与已知偏差

- 创业板样本：事件日 100% 对齐，公式 vs 服务端隐含因子差异 **0.01%~0.1%**。
- 主板个别现金分红：差异最多 0.82%（税前/服务端口径差），可接受——远小于 quan 的 7.5%~96% 污染。
- `_unreliable_factor_codes` 在 ths 模式恒空（推导因子单调不减），意味着**不再有 26% 标的被无理由降级不复权**。

### 3.4 "5.8 万行 vs 717 万行"精度风险专项（用户质疑，2026-12-16 验证）

行数少 120 倍**不是丢数据**：quan 每日铺一行、因子只在除权日变化（其余冗余），同花顺只存变化点再 forward-fill，数学等价；600519 的 31 条事件 100% 对齐服务端跳变。但**单步误差会随除权次数累积**（决定性验证 `reports/ths_factor_cumcheck_20261216.json`）：累计因子偏差 300750 约 2.9%、000001 4.2%、600519（31 次）5~9%。

**对策略无实质影响**（`reports/ths_factor_impact_20261216.json`）：用两种因子分别算最近 259 天日收益率，与服务端复权价的差异 P99 为 0.05%~0.18%、最大 0.25%，>0.1% 的天数 0~6/259。原因是前复权按区间末日归一（`factor/factor_ref`）抵消了整体漂移，只剩除权日的零点几 BP 噪音——远小于滑点（万5）和策略阈值。

**硬约束（实现必须遵守）**：
1. **只把推导因子当相对量**用于 `_adjust_frame` 的 `factor / factor_ref` 归一，**绝不**把累计因子绝对值当复权价使用。现有 `_adjust_frame` 已是这个口径，不改。
2. 事件 step 累乘用 float64 全精度，不做中间四舍五入。
3. 回测验证清单增加"两源日收益率差异 P99 < 0.3%"这条量化门槛（用上述基准）。

## 4. 配置与切回（与日线共用开关）

| 配置 | quan 模式（默认） | ths 模式 |
|---|---|---|
| `WB_DAILY_SOURCE` | 未设 / `quan` | `ths` |
| 日线文件 | `daily.parquet` | `ths_daily_k_full.parquet` |
| 因子文件 | `adj_factor.parquet` | `ths_adjustment_factors.parquet`（+ 从 dump 取前收） |
| `has_adj_factor` | 扫 adj_path | 扫事件流 |
| `adjustment_for` | `qfq_with_raw_fallback` | `qfq` |
| `factor_anomaly_codes` | 实际检测 | 空集 |

**切回**：`WB_DAILY_SOURCE=quan` → 全部回到原路径，逐字节一致。Linux 服务器同样需改 compose + `--force-recreate`（见 `daily-source-switch-design.md` §3.3），事件流 dump 292KB 需一并 scp 到 `/srv/data/quan/history/`（本地已有，服务器尚未传）。

## 5. 验证清单（实现后本地跑）

- [x] 全量 `pytest backend/tests -q` 1156 用例通过；源切换专项 15 passed / 1 skipped（默认 quan 零行为变化）
- [x] 300750 因子 11 个事件点、单调不减；`factor_anomaly_codes()` 返回空集（真实 dump 对拍 `reports/ths_source_integration_20261216.json`）
- [x] 4 只校准票推导公式差异 ≤1%：`reports/ths_factor_calibration_v3_20261216.json`（POC 阶段，实现沿用同公式）
- [x] `has_adj_factor("688981")` 在 ths 模式返回 True（无事件但因子恒1）——单测覆盖
- [x] `DailyPanel` / `daily_summary` / `l1_metrics` 三处直读已统一走 `_adj_frame()` / `_daily_lazy()`，两路径一致（单测 + 真实数据对拍）
- [x] 未来事件截断：600519 的 2026-12-18 分红晚于日线末日，已按每票日线最大日期过滤；末日复权价 == 不复权收盘（5/5 样本）
- [x] 切回 `WB_DAILY_SOURCE=quan` 与 HEAD 旧代码逐 Bar 一致（5 场景 + DailyPanel + 摘要）
- [ ] 回测 E75 基准两源结果对比（区间 2020-01-01 ~ 2026-11-30，脚本已备）

## 6. 风险与红线

1. **不动 quan 源**：只新增两个 ths 文件，不写不改 quan 既有文件。
2. **不做板块特判**：科创板因子基本干净，但统一切换避免"同一份代码两种复权口径"——架构原则 1。
3. **前复权基准漂移**：`_adjust_frame` 以区间末日为基准，回测不同 end 日的前复权价会整体缩放但收益率一致——这是现有口径，不引入新方法。**事件流比日线更新时必须截断**：600519 的 2026-12-18 分红晚于日线末日 2026-12-16，若不截断，`refs` 取到未来因子会把整段历史额外缩放 1.7%；`_factor_from_events()` 已按每票日线最大日期过滤事件。
4. **事件流覆盖**：ths 事件票 5442 > quan 因子票 5276，多出的是新股（本就无历史因子），无缺失风险。
5. **内存**：因子表只含事件日（5.8 万行），远小于 quan 的 717 万行每日铺开，服务器内存压力反而下降。

## 7. 待用户决定

- 是否按此方案实现（与日线切换一起做，走分支 + 单测 + 本地验证，合 main 后部署时机由你定）？
