# P0 方案审查稿：修复 THS 日线停更导致的模拟盘换轮次卡死

> **状态**：审查稿，未实施、未改代码、未动服务器（2026-12-23 12:57 只读取证）。
> **权威设计**：`docs/agents/data-freshness-rotation-design.md`（v4.3.0，1987 行，同日成稿）与证据报告
> `reports/data-freshness-rootcause-4.3.0.md`。本文**不重复**其完整设计，只做范围收敛、线上新证据补充与偏差标注。
>
> **何时读我**：审查「先出 P0、不做上轮回避」这一范围，或核对 2026-12-23 中午线上实测状态时。

---

## 1. 审查结论

模拟盘「换轮次重筛选出同一只」的直接原因不是选股排序或缺少去重，而是**服务实读的 THS 日线源自 2026-12-16 停更**：

- 12-16 及之前：每次重筛 `as_of` 固定在同一天，候选池与第一名必然相同；
- 12-17 起：`_rotation_data_fresh` 持续判陈旧，干脆不重筛，账户卡在 `rotation_waiting`，线上 `screener_runs` 自 12-04 起 0 条新记录。

**P0 = 让服务实读源追上交易日历，并建立有门禁、可告警的维护链**（对应权威设计 §7.1 的 `PR1`：`bugfix/v4.3.0-p0-data-pipeline`）。

## 2. 需求边界（对既有设计的修订，审查重点）

| 项 | 既有 v4.3.0 设计 | 本次审查口径 | 理由 |
|---|---|---|---|
| **P2 轮动去重（PR2）** | 默认排除最近 1 轮已用标的，V2 验收「不重复选票」 | **不纳入；V2 验收项作废** | 用户 2026-12-23 明确：「不是不能重复，是只要它符合条件就行」。P2 的上轮回避与用户意图冲突，不得默认开启 |
| **临时切 `WB_DAILY_SOURCE=quan` 应急** | §D1.1 / §D1.6 已否决 | **撤回该口头建议** | quan 只有 5276 codes（比 THS 少 306 只），且 3159 只停在 12-03、仅 149 只到 12-22；切回去 = 逐票分裂回归，P1 会把 96% 标的判陈旧 |
| **P1 新鲜度门槛（PR3）** | §D9b 不得单独上线，须带 P0 或内置降级 | **维持**；本次只做 P0，P1 留待 P0 验收通过后按 `off → warn → enforce` 打开 | 源停在 12-16 时加严门槛 = 永久不换票 |
| **P0 主线** | THS = 唯一权威主链，由本仓库 `deploy/ths_ingest_daily.py` 维护 | **照准**（§2.8 P0-1…P0-23，§2.7 验收） | 与用户「只要符合条件就允许重复」一致：先让数据真实推进，重复与否由漏斗规则自然决定 |
| **重筛时点口径（模拟盘同 tick vs 回测次日收盘）** | 未覆盖（两份代码现状不一致） | **不纳入 P0**，另列 §6.1 待拍板项 | 属交易规则/撮合口径改动；与 P0 混在一起会让验收同时变两件事 |
| **数据源分工（用户 2026-12-23 15:36 确认）** | 5m 与日线同走 quan 链 | **5m = baostock；日线 = THS**；quan 仅回滚路径 | 用户明确指示。两者都调 baostock，必须**串行 / 共用一把锁**（禁并发），否则触发黑名单 |

## 3. 本轮线上实测证据（2026-12-23 12:57，只读）

| 检查项 | 实测值 | 与权威设计基线 |
|---|---|---|
| `/api/health` | `data_end=2026-12-16`、`data_sources=["quan_parquet","tencent"]` | 一致（`latest_trade_date()=12-16`） |
| `/api/screener/coverage` | `end=2026-12-16`、`updated_at=2026-12-16T16:58:23`、`rows=10458035`、`codes=5582`、`stale_codes=6`、`provider=quan_parquet` | 一致；`stale_codes=6` 是整源停更的**假性变好**，禁作验收（§D5b） |
| `/api/paper/scheduler` | `running=true`、`last_slot=2026-12-23T11:30:00`、`last_tick_at=11:30:39`、`ticks=47`、`failures=0` | 调度器正常，排除「定时器死了」 |
| `/api/screener/runs?limit=10` | 最新 `run_a5168b2043b3`（12-04 14:05，as_of 12-03），**之后 0 条** | 与 §0.1「12-05 起 0 条」一致 |
| 宿主机 crontab | `0 21 * * 1-5 /usr/bin/flock -n /tmp/ll_quan_nightly.cron.lock bash /root/ll-quan/ll_quan_nightly.sh` | 只有 quan 链；**无任何 THS 维护槽**（§D1.2 头号缺口） |
| `nightly.log` | 12-09 ~ 12-22 每晚 `nightly done updater=137 post=0`；12-22 21:08:01 post 打印 `daily dates .. 2026-12-22`、`rolling window 2026-11-11..2026-12-22` | 与 §D1b.1 一致：真凶 `adj_health.check_adj_health()` 全表读 OOM，非 `_flush_daily` |

**线上运维已执行（2026-12-23 15:38，按用户指示）**：已备份 `crontab -l > /root/crontab.bak.2026-12-23_1538`，随后摘除 `0 21 * * 1-5 /root/ll-quan/ll_quan_nightly.sh`（quan 夜跑主槽）；剩余 3 条 cron 均属 dividend-alpha / certbot，与 layer-lab 数据无关。摘除后 `/api/health` 仍 200、内存由 1718 MB 回落至 1087 MB。回滚命令 `crontab /root/crontab.bak.2026-12-23_1538`（但 quan 链有 OOM 与逐票分裂问题，不建议直接恢复）。

**容器与宿主机文件 mtime 对照**（排除挂载不同步）：

| 文件 | 宿主机 `/srv/data/quan/history` | 容器 `/data/quan/history` | 判读 |
|---|---|---|---|
| `ths_daily_k_full.parquet` | 2026-12-16 16:58:23 | 同左 | **实读源，停更** |
| `daily.parquet` | 2026-12-22 21:07:42 | 同左 | quan 链已到 12-22，但服务不读它 |
| `index_daily.parquet` | 2026-12-22 21:00:11 | 同左 | mtime 新 ≠ 全指数新鲜；`000688`/`399006` 末根按 §D1.6 仍须逐指数核对（停在 12-11） |

> **本地库注意**：本机 `backend/data/app.db` 有 12-18 的重筛 run（`as_of=2026-12-18`、指数日 12-11、`eligible_count=1`、唯一候选 `sz.301218` 华是科技），与线上 DB 不同步，**仅作「L3 容量门槛可把候选压到 1 只」的示例**，不可当线上现状。线上判读一律以线上 API 与上表为准。

## 4. 根因链

```
WB_DAILY_SOURCE=ths（compose 默认）
  → QuanStore.__init__ (quan_data.py:172-178) 把 daily_path 换成 ths_daily_k_full.parquet
  → 夜间 cron 只更新 quan 侧 daily.parquet / index_daily.parquet，无 THS 维护槽
  → ths_daily_k_full.parquet 停在 2026-12-16
  → latest_trade_date() / coverage() / run_screener() 全读 12-16 的同一份横截面
  → 12-16 前：as_of 固定 ⇒ first 固定；12-17 起：_rotation_data_fresh 判陈旧 ⇒ 不重筛
```

## 5. P0 实施摘要（对齐 §2.8 / §2.7，细节以权威设计为准）

| 步骤 | 对应条目 | 内容 |
|---|---|---|
| **5.1 一次性补齐 THS 主链** | P0-19 / P0-21 / P0-22 | 新建 `deploy/ths_ingest_daily.py` 与 `deploy/ths_ingest_index.py`：按票缺口增量拉取 → **增量内去重写当日小 parquet** → **流式纵向 `concat(基线, 日增量)` 直接 `sink_parquet`**（全表不做 `unique`/`sort`）→ 六维校验 → `os.replace(tmp, dump)` 原子发布 → 重建精简缓存；把 12-17 起缺口补齐，指数含 `000688`/`399006`。**已在 600M 下实测通过，见下方** |
| **5.2 建立维护链与门禁** | P0-20 / P0-22 / P0-23 / §2.5 | `backend/app/ths_schema.py` 列映射单一真相源；`.publish_state.json` 发布门禁（非 0 退出 / 校验不过不发布）；`deploy/install_cron.sh` 安装 **7 条 cron + 1 个主槽内步骤（共 8 槽，§2.8 P0-16）**：日历 20:50、THS 主链 21:00、补跑、5m、指数、健康、告警补发，THS 兜底派生为主槽尾部步骤；**quan 主槽不装** |
| **5.3 缓存与服务可见性** | P0-1 / P0-2 / P0-4 / §D1.2b | 缓存键 `(size, mtime_ns)` + sidecar；缓存落点由 `WB_THS_DAILY_CACHE` 显式经 `docker volume inspect` 解析（不靠同目录推导）；`/api/health` 增 `daily_source` / `source_end` / `calendar_end` / `source_lag_days` / `ths_*` |
| **5.4 失败可见** | P0-5 / P0-6 / P0-12 / §2.4 | 宿主机独立告警 `data_freshness_alert.py`（容器死也能发）+ `alert_resend.sh` 补发；覆盖 `137`、校验降级、源滞后、指数停更 |

> **⚠️ §5.1 内存风险（审查必看）**：权威设计 §D1.2 声称 THS dump「`sink_parquet` 流式、峰值 <150MB、`MemoryMax=600M` 安全」，但这是**未实测的声明**（P0-19 尚未实现）。本机 polars 1.44.2 实测 `scan→concat→unique(thscode,date_ms)→sort→sink_parquet` 私有内存峰值 **~11.2GB**，去 sort/强制 streaming 仍 ~11GB、投影缓存重写仍 ~1.36GB——`unique`/`sort` 会全量物化，远超 600MB；此外设计代码块 `os.replace(dump, tmp)` 参数写反（应为 `os.replace(tmp, dump)`）。**结论：按现写法上线必 OOM**，须改为「按日期分区追加 / 外部排序去重」等非全量物化方案，并用 `/usr/bin/time -v` 实测 RSS <600M + `MemoryMax=600M` 压测通过后才准进 cron。

**服务器受控实测（2026-12-23 15:28，polars 1.44.0 / baostock 0.9.40）**：在 `MemoryMax=600M, MemorySwapMax=0, OOMScoreAdjust=1000` 下，仅用 100 票 × 5 天 = 500 行增量跑设计原句 `concat → unique(["thscode","date_ms"]) → sink_parquet`，**超过 10 分钟无输出、RSS 顶到 580 MB（逼近 600M 上限）、CPU 9.6%**，未产出文件、被迫手动终止（进程与 unit 已清理，线上服务 200）。同机 baostock 登录与单票拉取正常（可拉到 12-22）。这实证了「<150 MB 流式」声明不成立：即便 cgroup 挡住了 OOM，性能与内存也完全不可用于每晚调度。

**✅ 非全量物化原型实测通过（2026-12-23 15:57–15:58，同机同 600M cgroup，服务器脚本 `/tmp/ths_stream_probe.py`）**：把「全表 `unique+sort`」拆成「① 增量内 `unique(["thscode","date_ms"])` 写当日小 parquet；② `pl.concat([scan(基线), *scan(日增量)], how="vertical").sink_parquet(tmp)` 纯纵向流式拼接；③ `os.replace(tmp, dump)`」：

| 实测场景 | 峰值 RSS | 耗时 | 校验 |
|---|---:|---:|---|
| 小样本（100 票 × 5 天 = 500 行，含 1 条重复） | **7.9 MB** | 2.98 s | 501→500 行去重正确，合并读 10,458,535 行 |
| 真实规模（5582 票 × 5 天 = 27,910 行，含 1 条重复） | **6.3 MB** | **65.77 s**（增量写 1.07 s + 重建 191 MB 单文件 ~64 s） | 10,458,035 + 27,910 = **10,485,945** 行、codes 5582、max `date_ms` = `2026-12-23 00:00:00 UTC+08:00` |

**成立前提**（写进实现约束）：① 基线自身已按 `(thscode, date_ms)` 唯一；② 增量只在自身几千~几万行内去重，内存恒定；③ 增量日期严格大于基线最大日期，无跨文件重复键；④ 同日重跑须先覆盖/移除该日增量文件再重建；⑤ `date_ms` 统一上海零点，避免同日双 bar。产物仍是单文件 `ths_daily_k_full.parquet`，**`QuanStore` 与缓存代码零改动**；临时大文件已清理，线上服务 200。注意：合并只是 ~1 分钟，真正的夜间耗时大头仍是 baostock 逐票拉取（设计 §2.5 估全量 ~6 h/晚）。

**「quan 主槽摘除」是什么意思**（权威设计 §2.5「为什么摘掉 quan 主槽」）：
指把当前线上 `0 21 * * 1-5 /root/ll-quan/ll_quan_nightly.sh` 这条夜间定时任务**从 crontab 中移除、不再每晚自动跑 quan 日线增量**，而不是删数据或删脚本。三个理由：
1. 线上实读的是 THS 源（`WB_DAILY_SOURCE=ths`），quan 链已停用、仅保留为回滚路径（§D1.6）；
2. quan 夜跑每晚约 6.19 h，持续独占 `/tmp/baostock.lock`（baostock 禁并发），新加的 THS 主链槽用 `flock -n` 会被直接 skip → 等于把「饿死 5m」换成「饿死 THS 主链」；
3. 错开时间窗或改等锁都不解决，因为 quan 本身已非权威源。

保留**手工回滚入口** `deploy/quan_rollback.sh`（改 `WB_DAILY_SOURCE=quan` + 手动跑一次），**不进 crontab**；`install_cron.sh` 带 `--with-quan-rollback` 开关供回滚期临时加装。并有结构守卫单测 `test_only_one_long_baostock_slot` 断言「长占用 baostock 锁的槽 ≤ 1」，防止有人把 quan 夜跑加回来。

**一次性补齐排期**（§2.5 基准）：日线 6.19 h + 5m 3.46 h ≈ 9.7 h，须拆两夜，不塞同一窗口；baostock 禁并发、单 login 串行。

## 6. 验收口径（按 §2.7，V2 作废）

**主口径**：服务实读源 `latest_trade_date() == trade_calendar.parquet` 最新 `is_open=1` 交易日（0 滞后）。

| # | 并列口径 | 修前基线 | 达标线 |
|---|---|---|---|
| 1 | 源末根追上日历 | 12-16 vs 12-22（落后 4 个交易日） | 相等 |
| 2 | `codes` | 5582（quan 仅 5276） | `>= 5582 × 0.99` |
| 3 | `rows` / 末根分布 | 10,458,035；5576/5582 = 99.89% | `rows >= 10,458,035 × 0.99`；`share(last==source_end) >= 0.99` |
| 4 | 5m / 指数同链 | 5m 停 12-03；`000688`/`399006` 停 12-11 | `minute5_end == source_end`；`index_end[board] == source_end` |

**禁止指标**：`coverage.stale_codes` 变小、`updater=0` 出现、顶层窗口 mtime 变新。

**换票侧观察（不验去重）**：`screener_runs` 复增新记录；账户 `rotation_waiting=false`、`last_screen.as_of` 为最新交易日；若重筛仍选回原票且满足 L0–L4 条件，属**规则正常结果**，不是缺陷。

**重筛触发语义（避免误读为「每天无条件重筛」）**：`rotation_pending_advance` 是一次性门票——仅由清仓归零置位（`main.py:1685` / `:1698`），`apply_rescreen` 一旦选出第一名（无论换票 `rotation.py:199-203` 还是同票重建 `:186-191`）立即清零，账户转入建仓/持仓，直到下一次清仓才再筛。仅当「L0 关门/无候选」「数据陈旧」「选股异常」时 pending 保留、次日重试；每天最多一次（`rotation_last_attempt_date`）且要求 tick 标的 == 当前轮动标的（`should_rescreen`, `rotation.py:129`）。**时点**：模拟盘在清仓成交的**同一个 tick** 内先置 pending（`apply_bar`, `main.py:1681-1685`），随后 `perform_live_tick` 紧接着调 `maybe_advance_rotation`（`main.py:2146`）即完成重筛；但建仓要等下一轮 tick 推进新标的，并按 `NEXT_BAR`（尾盘 14:30–14:50）或 `NEXT_OPEN`（日终 `on_daily`）成交。注意回测口径不同：`backtest.py:3205` 明确「清仓当日不再建仓，次日收盘重筛」。

### 6.1 口径统一建议（待拍板，独立于 P0）

**结论：统一到「清仓→次日收盘重筛」，即把模拟盘对齐回测，而不是反过来改回测。**

| 理由 | 说明 |
|---|---|
| 信息口径 | THS 日线每晚更新，模拟盘盘中重筛的 `as_of` 仍是昨收，拿不到新信息，只是把换票提前几小时；L0–L4 指标本就是收盘日线口径 |
| 竞态 | 15:00 日终清仓时，`on_daily` 已给旧标的挂 `NEXT_OPEN` 买单（`strategy.py:916-928`），同 tick 换票后旧单仍在 `account.orders`，次日开盘可能先成交旧标的 → 换完票又买回旧票 |
| 架构原则 1 | `.workbuddy/screener-contract.md` 与 `backtest.py:3205` 定义的语义本来就是次日收盘重筛；现有 1494 份回测报告全在此口径上，改回测则全库失对照 |
| 语义 | 清仓当日只平仓不建仓 → 次日收盘重筛一次 → 再次日 `NEXT_OPEN` 成交，一条链无分叉 |

**最小改法**（若拍板采纳，作为 P0 之后的独立小改）：
1. `rotation.py` `should_rescreen` 加「当日不是清仓日」条件：账户记 `rotation_last_clear_date`，清仓归零时写入，要求 `today > rotation_last_clear_date`；
2. `main.py:1683` / `:1698` 清仓时不要把 `last_daily_signal_date` 置 None（或加当日禁止首仓守卫），避免 15:00 `on_daily` 给旧标的挂 `NEXT_OPEN`；
3. `maybe_advance_rotation` 收紧到「次日日终 bar」，保留「L0 关门/无候选/数据陈旧则 pending 保留、逐日重试」；
4. 补 pytest：清仓当日不重筛不挂单、次日日终重筛一次、选不出票时继续逐日重试。

涉及交易规则/撮合口径，按铁律需补 pytest、版本三处 bump、合 `main` 再部署；**不混进 P0**。

## 7. 拍板结果（2026-12-23 16:46）与实施落点

1. **范围**：✅ **先最小止血**（补 12-17 起缺口 + cron）；PR1 其余 P0-1…P0-18 / P0-23 暂缓。
2. **P2 不纳入**：✅ 允许符合条件时重复，不实施上轮回避、不启用 `WB_ROTATION_EXCLUDE`。
3. **一次性补齐**：✅ **拆两夜**（日线夜 + 5m 夜）；5m baostock 与日线 THS **调度解耦、可并行推进**，但因 baostock 禁并发，实际共享 `/tmp/baostock.lock` 非阻塞互斥（拿不到锁写 pending 次日优先补），不排队饿死、不物理并发拉黑。
4. **版本与顺序**：本轮运维脚本先于镜像落地，版本三处同改 **4.2.3 → 4.2.4**（`b21357f` 已合 `main` 并部署）；`4.3.0` 留给后续 PR1。
5. **§6.1 重筛时点口径**：✅ **采纳**，已随 v4.2.4 独立 commit 实施：`BrokerAccount.rotation_pending_date` 持久化、`rotation.should_rescreen` 次日收盘门禁、`main.apply_bar` 等待重筛期间禁 `on_daily` 给旧标的挂 `NEXT_OPEN` 首仓单，补 7 个单测。
6. **元数据与因子**：✅ `stock_basic.parquet`、`index_daily.parquet`（399006 baostock / 000688 腾讯兜底）、`ths_adjustment_factors.parquet`（新鲜度校验 + 仅接外部 THS dump 幂等合并，**禁用 baostock 分红覆写**）纳入日线夜 `--scope all`。

**已落地文件**：`backend/app/ths_schema.py`、`deploy/ths_ingest_daily.py` / `.sh`、`deploy/ll_quan_minute5.py` / `.sh`、`deploy/install_p0_cron.sh`；线上 cron 已装（备份 `/root/crontab.bak.2026-12-23_1704`）。

### 7.1 线上验收（2026-12-23 17:40–）

**日线夜（已完成，`publish_state=ok`）**：`/srv/data/quan/.ths_ingest_state.json` 记录 `target_end=2026-12-22`、新增 20,911 行、5223 个非 BJ 票 100% 到位、failed_codes=0、耗时 764.7s、600M cgroup 内无 OOM。

| 数据 | 补齐前 | 补齐后 |
|---|---|---|
| `ths_daily_k_full.parquet` | 10,458,035 行 / 末日 12-16 | **10,478,946 行 / 5582 codes / 末日 12-22**（末日 5223 行） |
| 精简缓存 `ths_daily_quan.parquet` | 末日 12-16 | **10,478,946 行 / 5582 codes / 末日 12-22** |
| `/api/health` `data_end` | 12-16 | **12-22** |
| `index_daily.parquet` | 000688 / 399006 停 12-11 | **000300 / 000905 / 000688 / 399006 全部 12-22** |
| `stock_basic.parquet` | 343 退市、停更 | **5559 行 / 5240 在市 / 319 退市 / 196 ST**（`.bak-p0` 备份） |
| `ths_adjustment_factors.parquet` | 57,989 行 / 末事件 12-23 | **57,989 行 / 末事件 12-23**（source=unchanged，禁 baostock 覆写） |

容器内 `_rotation_data_fresh("2026-12-23", store=QuanStore("/data/quan/history"))` = **True**（实读 `/data/quan/history/ths_daily_k_full.parquet`，latest=12-22）。现役模拟账户 `rotation_pending_advance=False`，不会凭空重筛；下一次清仓后按 §6.1 于次日收盘重筛一次。

线上实测踩坑与修复（均已合 `main`）：① baostock `rs.fields` 返回 list（非 str）→ 兼容两种形态；② 停牌/退市票 `amount/volume` 空串 → 按 0.0 落盘；③ `query_all_stock` 代码格式 `sh.000001` 数字在 `split(".").last()`，误用 `first()` 致 5559 只全标退市 → 修正并加 `<4000` 行截断门禁；④ 旧 5m 文件 `volume` 为 Int64 → 合并前统一 cast 到 `M5_SCHEMA`。

**5m 夜（已完成）**：`ll-minute5-p0.service`（600M cgroup）17:52 启动、20:33:48 正常结束（rc=0），目标 12-22、5266 只缺口、新增 **3,248,057** 根 5m bar、failed=0、耗时 9630s（~2h40m，单会话约 1.8s/票）。全目录扫描 5271 个文件：**5212 只**末根 `2026-12-22 15:00`；其余 59 只中 53 只 `delisted=True`，另 6 只为停牌/退市过程（如 301073 君亭酒店停 12-18、301611 珂玛科技停 12-10、688121/688496 *ST 已退市）；无 `.tmp` 残留，断点游标已清除。日后每日增量只补 1 天，远快于本次历史补齐。两夜 cron 为 `0 21-23 * * 1-5`（日线）与 `0 1,2 * * 2-6`（5m），共享 `/tmp/baostock.lock` 非阻塞互斥。

### 7.2 12-25 停更故障复盘与修复（v4.4.1）

**症状（2026-12-25 上午核查发现）**：12-24、12-25 两夜数据没有推进，`/api/health` 的 `data_end` 停在 `2026-12-22`。
`ths_daily.log` 每晚整点都是「同目标日 2026-12-22 已完整发布，跳过（不连 baostock）」；`minute5.log` 每晚都是
`target_end=2026-12-22 gaps=59 added=0 failed=0`（rc=0，所以 cron 看起来一切正常）。

**根因**：`/srv/data/quan/history/trade_calendar.parquet` 只有 43 行、`max(date)=2026-12-22`。该文件原由 quan 夜跑维护，
quan 夜跑摘除后没人续更。两夜脚本都用 `prev_trading_day(open_days, today)`（严格 `< today` 的最近交易日）算目标日 →
永远得到 12-22 → 日线 `_already_completed(12-22)` 命中跳过，5m 同目标日也跳过。数据停更但退出码 0、无告警。

**为什么 12-23 最小止血没拦住**：设计 §2.5 的日历维护槽 `50 20 * * 1-5` 不在当天安装的 cron 里（只装了日线与 5m 两槽），
且两脚本启动时不检查「日历是否已过期」。

**修复（v4.4.1，`b6778a5` → 合 main `6c5f089`，LF 还原 `a69e6e6` / `99db868`）**：

- 新增 `deploy/ingest_calendar.py`（日线 / 5m 共享单实现，纯函数可单测）：
  - `ensure_trade_calendar`：已覆盖「今天 + 7 天」不联网直接返回；否则依次 fuyao 交易日历（权威、含未来，key 取
    `FUYAO_API_KEY` / `THS_API_KEY` / 数据卷 `fuyao_api_key`）→ baostock `query_trade_dates`；两源都失败才用
    「工作日近似」临时兜底且不落盘（避免永久卡死，同时不污染校准日历）。
  - `resolve_target_end`：交易日在 15:05 之后即算已收盘返回当日（21:00 夜跑取当天）；盘中/盘前/周末取上一交易日。
- `ths_ingest_daily.py` / `ll_quan_minute5.py`：启动即 `ensure_trade_calendar`，目标日统一走 `resolve_target_end`；
  日线「有缺口但零新增」改写 `publish_state=empty` 并 `return 1`（不写 `completed_target`，下一整点重试，防「源未发布被当已完成永久跳过」）；
  5m 同目标日跳过条件收紧为 `STATE.exists() and not CURSOR.exists()`（断点续跑不被误跳）。
- 补 `backend/tests/test_ingest_calendar.py`（6 纯函数单测 + 1 结构守卫；含 12-25 故障复现：日历停在 12-22 → 自动刷到
  `2027-01-04`，`resolve_target_end(12-25 21:00)=12-25`、`10:09 → 12-24`）。
- 版本 4.4.0 → 4.4.1 三处同改；全量 pytest 通过（1 skipped），前端 build OK。

**线上验收（2026-12-25 10:26–10:45）**：

- 容器重建 **v4.4.1** healthy、HTTPS 200；`/api/health` `trading_calendar.last_day=2027-03-25`。
- 日历刷新：`+22` 开市日，覆盖 `2026-10-23..2027-01-22`（65 个开市日）。
- 日线夜手动 `--target-end 2026-12-24`（一次补回 12-23、12-24）：缺口 5223 票、新增 **10,446 行**（2 交易日 × 5223）、
  `failed_codes=0`、584.3s、`non_bj_at_target=5223 / share=1.0`；dump `10,489,392` 行 / 5582 codes / 末日 **12-24**；
  精简缓存同步重建；`index_daily` +4 行（399006、000688 从 12-22 推到 12-24）；`stock_basic` 刷新（5559 行 / 5240 在市 /
  319 退市 / 196 ST）；因子表 unchanged（57,989 行 / 末事件 12-23，无外部事件流 dump，口径不变）。
- `/api/health data_end=2026-12-24`；容器内 `_rotation_data_fresh("2026-12-24")=True`。
- 5m 夜手动 `--target-end 2026-12-24` 于 10:41:47 启动、11:19:21 正常结束（rc=0，2180s，~0.41s/票）：`codes=5271 gaps=5271`、
  新增 **499,597** 根 5m bar、failed=0。全目录 5271 个文件：**5210 只**末根 `2026-12-24 15:00`；余 61 只中 53 只 `delisted=True`、
  4 个是指数文件、4 只停牌/ST（301611 珂玛科技停 12-10、002382 蓝帆医疗 / 000656 金科股份停 12-22、002689 ST远智停 12-23）；
  无 `.tmp` 残留，断点游标已清除。

**教训**：
1. 「最小止血包」漏了设计 §2.5 的日历槽；cron 安装清单要对照设计逐条勾，不能只装主链两条。
2. 依赖上游维护的共享 parquet（交易日历）必须有新鲜度自检 + 失效联网刷新，否则上游一摘就静默停更。
3. 「跳过」分支必须打印目标日与日历覆盖；停更表现成 rc=0 的「一切正常」是最危险形态。

## 8. 参考

- `docs/agents/data-freshness-rotation-design.md` §0 / §2 / §2.7 / §2.8 / §7
- `reports/data-freshness-rootcause-4.3.0.md`（取证 M1–M17）
- `backend/app/quan_data.py:162-199`（源切换）、`backend/app/main.py:1004-1046`（`_rotation_data_fresh`）、`backend/app/main.py:1580-1635`（`maybe_advance_rotation`）
