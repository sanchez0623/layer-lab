# 回测耗时日志方案（设计稿，未实现）

> 目标：记录回测过程中各操作的耗时，存入数据库；删除回测时级联删除相关日志；为后续性能优化提供数据。
> 状态：**仅设计，未写码**。待需求讨论定稿后再走 `feat/` 分支实现。

## 0. 已确认的决策

| 决策点 | 结论 |
|---|---|
| 落库粒度 | **每 operation 一行聚合 + 慢样本存 JSON**（防逐日明细撑表） |
| 记录口径 | **双口径**：无条件累计聚合（count/total/max）+ 单次≥阈值慢样本明细 |
| 查询入口 | **后端接口 + 前端独立界面** |
| 慢阈值 | 单次样本默认 5s；**高频操作（`screen_daily` 等）样本阈值单独降到 1s**（已确认）；聚合累计不受阈值影响 |
| `save_checkpoint` 埋点 | **第一期即纳入**（已确认）：断点落盘随逐日快照膨胀，可能是后期拖慢元凶 |
| 展示位置 | **不在回测结果页内嵌**，做成**独立界面**（独立路由页面），从回测详情页一个入口进入，不影响回测结果阅读（已确认） |
| 本次范围 | 方案已定稿，待用户发话再切 `feat/` 分支实现 |

---

## 1. 数据量估算（每 operation 一行聚合）

行数只跟**操作种类数**相关，与调用次数无关 —— `_screen` 7 年调 ~300–800 次也只落 1 行。

| 类型 | 操作 | 行数 |
|---|---|---|
| 构造期/收尾（单次） | prepare_data、load_daily_panel、prepare_index_history、load_index_series、prepare_etf、finalize_metrics | ~6 |
| 逐日/换票（累积，各 1 行） | screen_daily、load_bars、load_intraday_m5、run_intraday_loop、save_checkpoint | ~5 |
| **合计** | | **≈ 10–15 行/次回测** |

体积：每行 `slow_samples` 封顶 20 条 ≈ 2KB → 单次回测 **≈ 20–60KB**。几百次回测总量几 MB，SQLite 无压力，**无需聚合上限兜底**。

---

## 2. 表结构

追加进 `storage.py _initialize` 的 `executescript`（L102-155）。

```sql
CREATE TABLE IF NOT EXISTS backtest_perf_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    backtest_id  TEXT NOT NULL,   -- = 报告 id = 单账户 job id；多账户为逐账户报告 id
    operation    TEXT NOT NULL,   -- 如 screen_daily / prepare_data / load_bars
    count        INTEGER NOT NULL,-- 调用次数
    total_ms     REAL NOT NULL,   -- 累计耗时（发现瓶颈的钥匙）
    max_ms       REAL NOT NULL,   -- 单次最慢
    slow_samples TEXT,            -- JSON：[{ms, started_at, detail{...}}] 封顶 20 条，降序
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_perf_logs_backtest ON backtest_perf_logs(backtest_id, total_ms DESC);
CREATE INDEX IF NOT EXISTS idx_perf_logs_total    ON backtest_perf_logs(total_ms DESC);
```

- `backtest_id` 不加外键（与全库一致，级联靠手工 DELETE）。
- 每回测每 operation 一行，`backtest_id + operation` 唯一（插入用 `INSERT OR REPLACE`）。

### 典型查询

```sql
-- 某回测最耗时操作（命中 idx_perf_logs_backtest）
SELECT operation, count, total_ms, max_ms, slow_samples
FROM backtest_perf_logs WHERE backtest_id=? ORDER BY total_ms DESC;

-- 全局最耗时操作 Top-N（跨回测，命中 idx_perf_logs_total）
SELECT backtest_id, operation, total_ms, max_ms FROM backtest_perf_logs
ORDER BY total_ms DESC LIMIT 50;
```

---

## 3. 埋点清单（按优先级）

### P0（覆盖最大累积 + 最大单次 + 收尾）
| operation | 位置 | 说明 |
|---|---|---|
| `screen_daily` | backtest.py:1793 `_screen` | **头号累积瓶颈**，样本阈值降到 1s |
| `prepare_data` | backtest.py:1395 | 构造期数据准备总入口 |
| `finalize_metrics` | backtest.py:2230→592 | 收尾统计 `performance_metrics` 全套 |

### P1（单次就可能 ≥5s）
| operation | 位置 | 说明 |
|---|---|---|
| `load_daily_panel` | backtest.py:1428 | 驻留 0.5–0.8GB，parquet 全量扫描 |
| `prepare_index_history` | backtest.py:1452 | 逐板块指数加载 |
| `load_index_series` | backtest.py:1481 | 三基准指数，可能联网 |
| `prepare_etf` | backtest.py:1107 | ETF 日线，可能联网补采 |
| `load_bars` | backtest.py:1503 | 换票按需单标的加载 |
| `load_intraday_m5` | backtest.py:1566 | 单只全区间分钟 ≈2 万根 |

### P2（作业层/诊断，第一期纳入 `save_checkpoint`）
| operation | 位置 | 说明 |
|---|---|---|
| `run_intraday_loop` | backtest.py:2002 | 5 分钟做 T，**按日包块不逐 bar** |
| `save_checkpoint` | backtest_jobs.py:322 | **第一期纳入**：断点落盘，`engine_state` 含全量 equity_curve/events/trail，越到后期越大，逐日累积，可能是后期拖慢元凶 |

> **高频操作阈值**：`screen_daily` 是逐日高频调用（7 年≈数百次），单次常 <5s，样本阈值**单独降到 1s** 才采得到「哪天最慢」的分布；聚合累计（count/total/max）始终无条件、不受阈值影响。其它 P1 单次型操作维持 5s。

> 线程模式：多账户共享 `ScreenCache`，`_screen` 墙钟含等锁时间。只对 cache-miss（真算）累计 `screen_daily`，hit 不计或另记 `screen_cache_wait`。

---

## 4. 计时工具（新建 `backend/app/perf_timing.py`）

纯标准库、无依赖、易单测。

- `PerfTimingsCollector` + `record(operation, threshold=None, detail=None)` context manager。
- **热路径开销极低**：2 次 `time.perf_counter()` + 内存 dict 自增，无锁无 IO 无序列化（单次 <1µs）。
- **线程安全**：`threading.local` 每线程独立 slot；slot 创建时登记进受锁列表，`drain()` 收尾一次性合并（热路径仍无锁）。
- **进程安全**：计时器是引擎实例字段，随引擎活在各自进程；产物走报告 payload 回父进程。**引擎从不直接写主进程 sqlite**。
- `_OpStats`：`count/total/max` 无条件累计 + 慢样本 ring buffer（封顶 20，满则替换最慢）。
- `drain()`：合并所有线程 slot，按 `total` 降序产出可 JSON 化 dict。

### 接入示意（backtest.py）

```python
# __init__
self.perf = PerfTimingsCollector()

# _screen —— 只对真算（cache-miss）累计
def _compute():
    with self.perf.record("screen_daily", threshold=1.0, detail={"as_of": as_of}):
        return run_screener(...)
result = self.screen_cache.get(as_of, _compute) if self.screen_cache else _compute()

# _finalize 末尾把聚合结果挂进 data_info（引擎内暂存，随报告走）
data_info["perf_timings"] = self.perf.drain()
```

---

## 5. 数据流转与落库时机

| 模式 | 引擎碰 sqlite？ | 最终写库者 |
|---|---|---|
| 单账户同步 | 否 | `main.py:2176` `save_backtest` |
| 多账户线程 | 否 | worker → `on_complete` → `_store_report` → `save_backtest` |
| 多账户进程 | 否（子进程无主进程 DB） | 子进程经 Pipe 回传 report → 父进程 `_store_report` |

**落库点**：`main.py _store_report`（L857-867）`save_backtest` 之后：

```python
perf_timings = report.get("data_info", {}).pop("perf_timings", None)  # 取出，不混进压缩 payload
storage.save_backtest(report)
if perf_timings:
    storage.save_perf_logs(report["id"], perf_timings)  # backtest_id = report["id"]
```

- `report["id"]` 在 `_store_report` 内已确定（单账户=job_id、多账户=逐账户 uuid），三种模式自动对齐级联键。
- 同步漏斗路径（`main.py:2176` 之后）同样补一次 `save_perf_logs`。

### storage 新增方法

- `save_perf_logs(backtest_id, timings: dict) -> int`：把 `drain()` 结果（operation→聚合）逐行 `INSERT OR REPLACE`，`slow_samples` 存 JSON，存储层再过滤一次阈值（双保险）。
- `list_perf_logs(backtest_id) -> list[dict]`：供查询接口。

---

## 6. 级联删除全覆盖（核心需求）

凡是删 `backtests` 行 / `backtest_jobs` 行的地方，同事务补删 `backtest_perf_logs`。

| 路径 | 方法 | 级联改动 |
|---|---|---|
| D1 单报告删 | storage.py:245-255 `delete_backtest` | 补 `DELETE FROM backtest_perf_logs WHERE backtest_id=?` |
| D2 批报告删 | storage.py:257-279 `delete_backtests` | 补 IN 批删（**自动覆盖 D3**） |
| D3 批次作业删 | backtest_jobs.py:214-249 `delete_batch` | 经 D2 自动覆盖，无需改 |
| D4 放弃作业 | storage.py:691-694 `delete_job` | 补 `DELETE ... WHERE backtest_id=?`（一处补全，D3/D4 都调它） |

覆盖矩阵确认无孤儿日志。写入（`on_complete` 期间）先于任何删除入口开放（作业须到终态才可删），无「边写边删」竞态。

---

## 7. 展示设计（后端接口 + 前端独立界面）

**关键：不在回测结果页内嵌**。回测详情页保持干净、只加一个「耗时分析」入口（按钮/链接）；点进去是**独立路由页面**（如 `/backtests/{id}/perf`），专门看耗时，互不干扰阅读。

### 后端
`GET /api/backtests/{backtest_id}/perf-logs` → `{logs: [{operation, count, total_ms, max_ms, slow_samples}], total_ms}`（按 total_ms 降序）。

### 前端独立界面（`/backtests/{id}/perf`）
1. **顶部汇总条**：本次回测总耗时（各 op total 之和）、最慢操作、记录条数。
2. **横向条形图（核心）**：每 operation 的 `total_ms` 降序，条长=累计耗时，条尾标 `次数 × 均值`。一眼看出时间花在哪（预期 `_screen` 遥遥领先）。
3. **单次最慢 Top-N 表格**：展开各 op 的 `slow_samples`，带日期/标的上下文，定位「哪几天/哪只票慢」。
4. **占比环形图（可选）**：各 op `total_ms` 占比。
5. **阶段瀑布图（可选）**：构造期 → 逐日循环 → 收尾（含 `save_checkpoint` 作业层）三阶段宏观分布。

> 入口与页面分离的好处：回测结果页（净值曲线/轮次/成交明细）不被性能数据打扰；性能分析需要时才进独立页，后续还能加「跨回测对比最慢操作」等更重的分析而不挤占详情页。

---

## 8. 实施清单（定稿后照做）

1. `perf_timing.py` 新建计时工具 + 单测（单次/累计/线程合并/阈值裁剪/JSON 可序列化）。
2. `storage.py`：建表 + `save_perf_logs` / `list_perf_logs`；`delete_backtest`/`delete_backtests`/`delete_job` 补级联。
3. `backtest.py`：P0+P1 埋点，`_finalize` 挂 `data_info["perf_timings"]`。
4. `main.py`：`_store_report` 与同步漏斗路径落库；新增 `perf-logs` 查询端点。
5. 前端：**独立耗时分析界面**（独立路由 `/backtests/{id}/perf`，条形图 + Top-N 表格 + 汇总条），回测详情页只加一个入口。
6. 补 pytest（落库后 D1/D2/D3/D4 各删一遍，断言无残留行）。
7. bump 三处版本号，`feat/` 分支过测合回 `main` 再部署。

> 测试边界：计时工具纯标准库易测；级联删除对齐 AGENTS.md「重要功能必须有单测」。
