# 数据库结构与 SQL 变动台账

何时读我：要新增/修改表、加列、加索引、改约束；或者排查「线上库缺列」「列表突然变慢」
「老报告字段是空的」这类和库结构有关的问题。

> 本文档是**唯一**的 SQL 变动记录处。改了 schema 就要在这里加一行台账，否则下一个人
> 只能靠读 `_initialize()` 去猜哪次改动、为什么改。

## 0. 铁律

1. **唯一入口**：schema 变更只写在对应的 DDL 常量里（见第 1 节），**禁止**在业务代码
   里随手 `CREATE TABLE` / `ALTER TABLE`。
2. **必须幂等**：DDL 在每次启动时无条件重放。新库、老库、空库、重复启动都要跑通，
   不许出现「第二次启动报错」。
3. **只增不删**（默认）：不 `DROP TABLE`、不删列、不改列类型、不改列顺序。
   确需删除时先在第 4 节台账登记原因 + 备份口径。
4. **老库必须能安全重放**：`ALTER TABLE ADD COLUMN` 一律包在 `try/except
   sqlite3.OperationalError` 里（列已存在就跳过），不许裸奔。
5. **加列要考虑回填**：大表（`backtests` 的 payload 动辄十几 MB）不要一次性全表回填，
   走「按页惰性回填」。
6. **改完补台账**：第 4 节加一行，写清版本、原因、机制、回滚。
7. **涉及资金/撮合/规则判定的变更**必须补 pytest 单测（见 AGENTS.md）。

## 1. 项目里有三个 SQLite 库

| 库 | 本地路径 | 线上路径 | DDL 位置 |
|---|---|---|---|
| 主库 `app.db` | `WB_DB_PATH` 或 `<data_dir>/app.db` | 容器内 `/data/app.db`（命名卷 `layerlab-data`） | `backend/app/storage.py` → `SQLiteStorage._initialize()` |
| 选股/行情库 `universe.db` | `WB_UNIVERSE_DB` 或 `<data_dir>/universe.db` | 同左（容器内 data 目录） | `backend/app/universe.py` → `_SCHEMA` 常量 |
| 财务缓存 `quan_cache.db` | `<data_dir>/quan_cache.db` | 同左 | `backend/app/quan_data.py` → `QuanStore._initialize_cache()` |

`data_dir` = `WB_DATA_DIR` 或 `backend/data`（`main.py`）。

主库承载：回测报告、后台任务与断点、模拟盘账户/委托/成交/净值、数据集、选股运行记录、
全局设置、用户与会话、回测耗时日志、回测配置预设。**改库结构 95% 是改主库。**

## 2. 迁移机制（没有 Alembic，别找）

- 全部迁移靠 `_initialize()` 在**每次启动时幂等重放**：`CREATE TABLE IF NOT EXISTS`、
  `CREATE INDEX IF NOT EXISTS`、`ALTER TABLE ... ADD COLUMN`（捕获异常跳过）。
- 没有版本号表，也没有 `PRAGMA user_version`。**判断某列/某表是否存在的唯一方式是
  实际查询**（见第 5 节）。
- **顺序敏感**：`executescript` 里的建表脚本先跑，然后才是补列循环，最后才是依赖新列的
  索引。加索引/视图如果依赖后补的列，必须放在补列循环**之后**（v4.0.1 的
  `idx_backtests_list` 就依赖 `rolling_3y_return`，踩过一次位置错了就 `no such column`；
  v4.0.4 的 `idx_backtests_list_v2` 同时依赖 `rolling_3y_return` 与 `daily_source`）。
- **回填策略**：`backtests` 的四个摘要列允许为 NULL，由 `query_backtests` 按**当前页**
  惰性解压回填并写回；翻页逐页消化。不要在启动时全表回填——线上库几十 MB，会拖慢启动。

## 3. 当前结构基线（v4.0.4）

### `app.db`

| 表 | 主键 | 用途 |
|---|---|---|
| `datasets` | `id` | 数据集登记（含 parquet 路径） |
| `backtests` | `id` | 回测报告；`payload` 为 zlib 压缩 JSON，另有 4 个列表摘要列 |
| `paper_accounts` | `id` | 模拟盘账户快照 |
| `paper_orders` | `id` | 模拟盘委托（追加式账本，`id=account_id:seq`） |
| `paper_trades` | `id` | 模拟盘成交（同上） |
| `paper_equity` | `(account_id,date,ts)` | 逐日净值快照 |
| `app_settings` | `key` | 全局设置（含 `fee_config_v1` 费率） |
| `screener_runs` | `id` | 选股运行记录 |
| `backtest_jobs` | `id` | 后台回测作业（进度/游标/`result` 批次摘要） |
| `backtest_checkpoints` | `job_id` | 断点续传检查点 |
| `users` | `username` | 应用级登录用户 |
| `sessions` | `token` | 登录会话 |
| `backtest_perf_logs` | `id`（`UNIQUE(backtest_id,operation)`） | 回测耗时日志聚合 |
| `backtest_config_presets` | `id`（`name` UNIQUE COLLATE NOCASE） | 策略参数+费率+选股阈值预设 |
| `optimization_jobs` | `id` | 参数优化任务（`base_params` / `progress` / `summary` / `error`） |
| `optimization_trials` | `id` | 参数优化 trial（metrics 摘要 / 收益统计 / 日收益 / `score` / `is_oos`） |

`backtests` 的**物理列序**（重要，见第 6 节陷阱）：

```
0 id  1 name  2 status  3 created_at  4 payload  5 annualized_return
6 total_return  7 rolling_3y_return  8 daily_source
```

> `daily_source`（`TEXT`）是 `payload` 之后新增的第 9 列：值为真实日线数据源
> `quan` / `ths` / `universe_db`；4.0.4 前的旧报告该列可能为 NULL 或空串哨兵
> `''`（payload 里没有该键），读接口统一映射成 `None`，前端显示「—」。

显式索引：

| 索引 | 列 | 服务对象 |
|---|---|---|
| `idx_paper_orders_account` | `paper_orders(account_id)` | 按账户读委托 |
| `idx_paper_trades_account` | `paper_trades(account_id)` | 按账户读成交 |
| `idx_paper_equity_account_source` | `paper_equity(account_id, source, date)` | 净值曲线按账户/来源 |
| `idx_perf_logs_backtest` | `backtest_perf_logs(backtest_id, total_ms DESC)` | 单报告耗时明细 |
| `idx_perf_logs_total` | `backtest_perf_logs(total_ms DESC)` | 全局耗时排行 |
| `idx_backtests_list_v2` | `backtests(created_at DESC, id, name, status, annualized_return, total_return, rolling_3y_return, daily_source)` | **列表覆盖索引**（v4.0.4，8 列；取代 v4.0.1 的 `idx_backtests_list`） |
| `idx_opt_trials_job` | `optimization_trials(job_id, fold_index, trial_index)` | 优化任务按任务/按折分页取 trial |

> 另有各表 PRIMARY KEY / UNIQUE 产生的 `sqlite_autoindex_*`，属 SQLite 内部索引，不在此登记。

### `universe.db`（基线，未回溯台账）

`universe_codes`、`universe_daily`（+`idx_universe_daily_date`）、`universe_index`、
`universe_fundamentals`、`universe_meta`。见 `universe.py` 的 `_SCHEMA`。

### `quan_cache.db`

仅 `universe_fundamentals(code, checked_at, payload)` —— 纯财务缓存，可随时整库删除重建。

## 4. 变动台账

> 按时间正序。`回滚` 列写可执行的降级动作；写「保留无害」表示旧代码能容忍新结构。
> v4.0.1 之前的条目由 git 历史回溯补齐，依据是 commit 里的 DDL diff。

| 日期 | 版本 | 库/对象 | 变更 | 原因 | 机制 | 回滚 |
|---|---|---|---|---|---|---|
| 2026-11-12 | 1.0.0 | app.db | 初始建表：`datasets` `backtests` `paper_accounts` `paper_orders` `paper_trades` `app_settings` `screener_runs` | 平台初始版本 | `CREATE TABLE IF NOT EXISTS` | 无（基线） |
| 2026-11-14 | 1.6.0 | app.db | 新增 `backtest_jobs`、`backtest_checkpoints` | 回测后台任务化：进度可见/可停止/断点续传 | 同上 | `DROP TABLE`（会丢在途任务） |
| 2026-11-20 | 2.11.1 | app.db | 新增 `paper_equity` + `idx_paper_equity_account_source` | 模拟盘逐日净值落库 | 同上 | `DROP TABLE`（丢历史净值） |
| 2026-11-20 | 2.14.10 | app.db | 新增 `users`、`sessions` | 应用级登录，替代 nginx HTTP Basic | 同上 | `DROP TABLE`（需恢复 Basic 认证） |
| 2026-12-04 | 3.9.0 | `backtest_jobs` | 加列 `result TEXT` | 多账户批次的结果摘要（逐账户报告 id + 指标） | `ALTER TABLE ADD COLUMN` + 捕获 `OperationalError` | 保留无害 |
| 2026-12-06 | 3.12.0 | app.db | 新增 `backtest_perf_logs` + `idx_perf_logs_backtest` + `idx_perf_logs_total` | 回测各阶段耗时入档与独立分析页 | `CREATE TABLE/INDEX IF NOT EXISTS` | `DROP TABLE`（丢耗时数据） |
| 2026-12-09 | 3.15.0 | app.db | 新增 `backtest_config_presets` | 具名保存「策略参数+费率+选股阈值」快照 | 同上 | `DROP TABLE`（丢用户预设） |
| 2026-12-14 | 3.19.1 | `backtests` | 加列 `annualized_return REAL`、`total_return REAL` | 列表直接显示收益，避免解压 payload | `ALTER TABLE` + 捕获异常；旧报告按页惰性回填 | 保留无害 |
| 2026-12-14 | 3.19.4 | `backtests` | 加列 `rolling_3y_return REAL` | 列表显示「当前滚动 3 年收益」(TWR) | 同上 | 保留无害 |
| 2026-12-17 | 4.0.1 | `backtests` | 新增覆盖索引 `idx_backtests_list`（7 列） | 列表查询不再读 payload：存储层 1518ms → 3.3ms | `CREATE INDEX IF NOT EXISTS`，**放在补列循环之后** | `DROP INDEX idx_backtests_list;`（零数据损失，仅列表变慢） |
| 2026-12-18 | 4.0.4 | `backtests` | 加列 `daily_source TEXT` + 换覆盖索引 `idx_backtests_list_v2`（8 列） | 报告与列表显示真实日线源（ths/quan），修 provider 恒为 `quan_parquet` 的误导 | `ALTER TABLE ADD COLUMN` 幂等 + `CREATE INDEX IF NOT EXISTS`（先 `DROP` 旧索引）+ 旧行按页惰性回填（无记录写 `''` 哨兵） | `DROP INDEX idx_backtests_list_v2;` 并重建旧索引；新列保留无害 |
| 2026-12-27 | 4.5.0 | app.db | 新增 `optimization_jobs`、`optimization_trials` + `idx_opt_trials_job` | 参数优化与过拟合防护：任务/进度/结论 + 每 trial 摘要（metrics 摘要 + 收益统计 + 日收益，不落完整 equity_curve） | `CREATE TABLE/INDEX IF NOT EXISTS`（`_initialize` 幂等重放） | `DROP TABLE optimization_trials; DROP TABLE optimization_jobs;`（丢优化记录，不影响回测报告/模拟盘）；旧代码不读这两张表，保留无害 |
| 2027-01-02 | 4.8.0 | `paper_equity` | 加列 `repo_income REAL NOT NULL DEFAULT 0` | 模拟盘闲置资金逆回购收益落库（当日净收益），页面可展示累计收益 `repo_income_total` 与逐日明细 | 新库 `CREATE TABLE` 带列；老库 `PRAGMA table_info` 判缺后 `ALTER TABLE ADD COLUMN`（幂等，重复启动跳过；存量行默认 0 = 未计提） | 保留无害（旧代码不读该列；`paper_equity` 行按列名读取，多一列不影响旧逻辑） |

## 5. 怎么查真实结构（排错第一手段）

本地：

```powershell
backend\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect(r'backend/data/app.db'); print([r[1] for r in c.execute('PRAGMA table_info(backtests)')]); print([r[0] for r in c.execute(\"select name from sqlite_master where type='index' and tbl_name='backtests'\")])"
```

线上（容器内）：

```powershell
$cmd = @'
docker exec layer-lab python -c "import sqlite3; c=sqlite3.connect('/data/app.db'); print([r[1] for r in c.execute('PRAGMA table_info(backtests)')]); print([r[0] for r in c.execute(\"select name from sqlite_master where type='index' and tbl_name='backtests'\")])"
'@
backend\.venv\Scripts\python.exe deploy\ecs_run.py run $cmd
```

> 远程命令里有引号一律用 PowerShell here-string（`@'...'@`），否则单引号会被本机吃掉
> 导致云端脚本语法错误。详见 `docs/agents/deploy.md`。

判断「某次迁移到底生效没有」：直接查结构，**不要看容器日志里的 CREATE 有没有打印**。
`up -d --build` 所有层 CACHED 时容器不会重建，源码可能根本没更新。

## 6. 已知陷阱：列序会决定性能

`backtests` 里 `payload`（单份解压后十几 MB）排在 3 个摘要列**之前**，而 SQLite 的行记录
按物理列序存放、大 BLOB 会跨溢出页。后果：

- **读摘要列 = 顺带读完整个 payload**。399 份报告实测：`SELECT id` 0.25ms，
  加上 `annualized_return` 就变 **180.9ms**。
- 列表里只要出现 `payload` 列，全表就是 **1518ms**。

因此 `query_backtests` 必须满足两条（回归测试已锁死）：

1. 列表 SQL **只 SELECT 那 8 个标量列**，永远不带 `payload`；
2. 查询必须命中覆盖索引 `idx_backtests_list_v2`（`EXPLAIN QUERY PLAN` 里出现
   `USING COVERING INDEX`），否则会回表把 payload 数据页拖进来。

**加列时注意**：新加列物理上排在 `payload` 之后，任何列表要用的新列都要**同时加进覆盖
索引**，否则列表立刻回退到「读一遍 payload」的老路。这条是新增列表字段最容易踩的坑。

另：索引体积很小（428 行实测 60KB），但**建索引那一次要把 payload 读一遍**（列序导致），
线上 22 行秒级完成；若将来 `backtests` 涨到几千行，首次启动建索引会有明显 I/O 尖峰，
届时考虑把摘要列挪到 `payload` 之前（需重建表，属破坏性变更，先在台账登记方案）。
