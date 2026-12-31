# daily.parquet 增量同步链路：调查结论与根治方案

> 何时读我：模拟盘/回测「日线不新鲜」「某标的日线停在 X 日」「新入池标的没数据」时。
>
> **当前线上生产路径（2026-12 起）**：宿主机 P0 cron（`0 21-23 * * 1-5`）跑
> `deploy/ths_ingest_daily.sh` → `deploy/ths_ingest_daily.py`，写入
> `/srv/data/quan/history/ths_daily_k_full.parquet` 并重建服务实读缓存
> `ths_daily_quan.parquet`。2026-12-31 起日线抓取由 **baostock 改为 fuyao 行情 API**
> （`/api/a-share/prices/historical-batch`，≤10 代码/请求，`adjust=none`，同
> `X-api-key`），原因是 baostock 单票查询可无限挂起、占住 `/tmp/baostock.lock` 数天
> （12-29 事故），而 fuyao 走 HTTPS + 显式超时、批量更快、且与既有 fuyao 交易日历
> 同源。meta（index/stock_basic）仍用 baostock，但已加 `query_timeout` 看门狗；
> `ths_ingest_daily.sh` 另有整轮 `timeout` 兜底（默认 50 分钟）。
>
> 事故：2026-12 阿里云 ECS 上，`/data/quan/history/daily.parquet` 里新入轮动池的 4 只票
> （sh.688220 / sh.688766 / sz.301080 / sz.300750，均为 2026-12-02 选股新选入）日线**停在 12-03**，
> 12-04 起缺失；而较早标的 sz.301205 日线完整到 12-10。依赖 `daily_history` 的策略加仓判定因此
> 冻结 7 个交易日。

## 1. 现象（线上实测）

| 标的 | 入池时间 | daily.parquet 最后有数据的交易日 |
|---|---|---|
| sz.301205 | 较早 | **2026-12-10**（完整） |
| sh.688220 | 2026-12-02 选股新选入 | **2026-12-03** |
| sh.688766 | 2026-12-02 选股新选入 | **2026-12-03** |
| sz.301080 | 2026-12-02 选股新选入 | **2026-12-03** |
| sz.300750 | 2026-12-02 选股新选入 | **2026-12-03** |

- 用 baostock 直接拉 688220，**12-04~12-11 日线齐全** → 数据源存在，不是标的停牌/退市。
- `daily.parquet` 的 mtime = **2026-12-10 21:14** → 12-10 那次更新**确实发生且推进了老票**，
  但**没有覆盖这 4 只新票**（它们停在 12-03，比 mtime 落后 5 个交易日）。
- 结论：这是「**增量同步按某份代码清单推进，而这 4 只新票不在清单里**」的典型形态——
  老票照常推进到 12-10，新票被整体跳过。

## 2. 写入口梳理：谁在写 daily.parquet

### 2.1 本仓库内：**没有任何** daily.parquet 的自动增量写入者

- `backend/app/quan_data.py` 顶部文档 + 第 1399 行明确：**quan_parquet 是只读外部源，
  本服务不写数据**。`QuanRefresher`（1403 行）只是 status stub，`start()`/`run_once()` 恒返回
  `skipped`，不触发任何网络拉取或写盘。
- `QuanStore` 全部方法都是 `scan_parquet`/`read_parquet` **只读**，无任何 `sink_parquet`/
  `write_parquet` 指向 `daily.parquet`。
- `backend/app/universe.py` 的 `UniverseRefresher` 是**另一条链路**：用 baostock 增量回补到
  **universe.db（SQLite）**，不是 parquet。线上 `/data/universe.db` 为空
  （`latest_trade_date()=None`、`last_refresh=None`）→ 这条链**线上没在用/没数据**，
  不是 daily.parquet 的写入者。
- 历史回填脚本 `backend/scripts/gen_daily_backfill.py`（baostock→part parquet，回填 2018 起
  早期数据）+ `merge_daily_backfill.py`（concat 进 daily/adj_factor）是**一次性手工**脚本，
  不是自动增量。`_server_repair*.py`/`_repair_*.py`/`_local_repair.py`/`_build_raw_from_m5.py`
  等同理，都是 untracked 的一次性修复产物。

**判定：仓库内不存在 daily.parquet 的自动增量同步器。** 增量写入完全依赖**仓库外**的
`quan_quant` 数据更新器（位于 `D:\Sanchez\AI\TraeProjects\quan_quant`，不在本仓库）。

### 2.2 真正的写入者：外部 `quan_quant` 更新器（不在本仓库）

- 职责：维护 `daily.parquet`（不复权原始价 + `adj_factor.parquet` 后复权累计因子）、
  `index_daily.parquet`、`stock_basic.parquet`、`trade_calendar.parquet`、`minute5/{code}.parquet`。
- 目录约定见 `quan_data.py` 顶部文档；本地路径 `D:\Sanchez\AI\TraeProjects\quan_quant\data`，
  服务器路径 `/srv/data/quan/history`（容器以 **:ro** 只读挂载为 `/data/quan/history`，
  见 `deploy/compose.server.yaml`）。
- 同步到服务器的链路（历史产物在 `deploy/`，均为一次性）：
  `deploy/_merge_local.py` 把 `deploy/_inc/inc_*.parquet` 增量合并进本地 quan_quant 数据目录
  （`deploy/_extract_inc.py`/`_fetch_chunks.py` 从 ECS 回抽、`_gen_oss.py`/OSS 中转——
  OSS 账号 2026-11 已被禁用，现走 `ecs_run.py upload` 直传）。
- **关键**：这些 `quan_quant` 更新器 / 同步脚本的**代码不在本仓库**，所以「它维护的代码清单/
  universe 白名单如何生成、是否纳入新入池标的」**无法在本仓库内直接验证**——这是根因判定的
  主要不确定性来源，需在 `quan_quant` 仓库侧确认。

### 2.3 列格式约定（增量回补必须对齐）

| 文件 | 列 | 口径 |
|---|---|---|
| `daily.parquet` | `code,date,open,high,low,close,volume,amount` | **不复权原始价**；code 为 6 位纯代码，date 为 `YYYY-MM-DD` 字符串；volume=股、amount=元，不复权 |
| `adj_factor.parquet` | `code,date,adj_factor` | **后复权累计因子**，越早越接近 1；最新一根的复权价 = 原始价 |

读取侧：`QuanStore._adjust_frame`（quan_data.py:461）用 `原始价 × 当日 factor ÷ 区间末 factor`
算前复权，`turnover_rate` 恒 None（quan 无换手率字段）。**增量行若用错价口径（如误存前复权价）
会污染复权序列**——务必用 baostock `adjustflag="3"`（不复权），见 §5。

## 3. 根因：为什么新入池的 4 只票停在 12-03，而老的 301205 到了 12-10

**最可能解释（基于代码/数据的推断，quan_quant 侧待确认）**：
外部 `quan_quant` 更新器的增量同步**按一份静态/半静态的代码清单（universe 白名单）推进**，
而这份清单**没有感知 12-02 轮动池新选入的标的**。证据链：

1. **增量写入者只在仓库外**（§2.1），且 12-10 的更新推进了老票（mtime 12-10 21:14）却没碰新票
   → 增量是「按代码清单逐票推进」，不是「整表刷新」。
2. **分界线正好是入池动作**：4 只停在 12-03 = 入池（12-02）后第一次同步（12-03）拿到的最后一根；
   之后 12-04~12-10 的每次增量都跳过它们 → 符合「代码清单里没有 → 追加时被 skip」。
3. **baostock 源正常**（12-04~12-11 齐全）→ 排除数据源缺数据、标的停牌/退市。
4. **301205 是老票**，在清单里 → 每次增量都覆盖到 12-10。

三个候选机制，按可能性排序：

- **(A) 最可能**：`quan_quant` 更新器维护一份 universe/代码白名单（可能来自它自己的选股结果或
  一次性的 stock_basic 快照），**12-02 新选入的票未纳入该清单**，增量按「清单内已有 code」逐票
  追加，新票不在清单 → 永远被跳过。→ 与「停在哪天 = 入池后首次同步日」完全吻合。
- **(B)** 增量按「parquet 里**已有**的 code 列表」追加（`group_by(code)` 后逐票 tail 追加），
  新票若在 12-03 那次被一次性写入过、但后续增量只 `group_by` 现有 code → 若新票那次写入不完整 /
  未提交，后续就再也不会补。→ 也能解释，但需要 12-03 那次写入对这 4 票半途失败。
- **(C)** 12-10 21:14 那次更新只覆盖了「部分票」（如只跑了老票、或新票拉取失败被静默 skip）。
  → 与 mtime 单一时间戳 + 老票到 12-10 一致，但无法解释「连续多日都恰好漏同一批新票」，
  除非每次都失败 → 可能性低于 (A)。

**无论 (A)/(B)/(C)，共同根因都是「增量同步的代码集合是静态的，感知不到轮动池新入标的」。**
要 100% 锁定是 (A) 还是 (B)/(C)，需在 `quan_quant` 仓库侧确认其更新器的代码清单来源与
「是否按已有 code 追加」——本仓库内无法验证，这是已知的不确定性。

## 4. 推荐方案

原则：**尊重现有架构（parquet 只读源 + 外部 quan_quant 更新器分工）**，不把 parquet 写入塞进
FastAPI 服务；但在「源不推进/漏票」时提供一条**可定时跑、能感知轮动池新标的**的兜底增量回补路径。

### 方案对比

| 方案 | 做法 | 利 | 弊 | 结论 |
|---|---|---|---|---|
| **A. 只修 quan_quant 更新器** | 在 quan_quant 侧让代码清单动态纳入轮动池/持仓新标的 | 治本、单点 | quan_quant 不在本仓库，改它超出本次范围；且无法自证「池子变了」 | 长期正解，**需在 quan_quant 侧做** |
| **B. 服务内自动回补** | 在 FastAPI 里检测某标的落后就用 baostock 拉增量写 parquet | 全自动 | 违背「服务只读 parquet」架构；baostock 禁并发、766MB 内存、容器 `/data/quan` **:ro 写不了**；与外部更新器双写冲突 | **否决**（架构 + 只读挂载 + 并发三重冲突） |
| **C. 运维兜底脚本 + 定时/按需触发**（**推荐**） | 独立脚本 `backfill_daily_increment.py`：指定代码+起止，baostock（串行）→ streaming merge 进 parquet；宿主机定时跑，代码集合**动态取自轮动池/持仓** | 尊重架构、内存安全、串行合规、能覆盖新入池标的、不依赖 quan_quant 修好 | 需人工/定时触发，非全自动；需能联网 baostock 且在**宿主机**跑（容器 :ro） | **采用**，并配 §6 触发时机 |

### 推荐方案 C 要点

1. **在服务外、宿主机层补可靠增量**：`backend/scripts/backfill_daily_increment.py`
   （详见 §5）。它**不改服务代码**、不违背「服务只读」、baostock 单 login 串行、streaming 合并
   峰值内存恒定，符合 `docs/agents/domain-trading.md` baostock 禁并发与 `deploy.md` 内存约束。
2. **代码集合动态感知轮动池**：不要写死代码列表。触发时从**模拟盘账户的轮动池/持仓**
   （`app.db` 的 `broker_accounts` / `rotation_pool`）取当前在用的 code 集合，喂给脚本 `--codes`。
   这样「任何进入轮动池/被模拟盘使用的标的」都能被覆盖，而不是依赖一份静态白名单——
   正是本次事故的根因（§3）。
3. **长期仍应在 quan_quant 侧修**（方案 A）：让它的 universe 动态纳入轮动池。脚本 C 是
   **不依赖 quan_quant 改动的即时兜底**，两者不冲突。

## 5. 新增脚本：`backend/scripts/backfill_daily_increment.py`

参考 `gen_daily_backfill.py`/`merge_daily_backfill.py` 的「baostock→part→streaming merge」模式，
但改为**指定代码 + 指定起止的增量**（非 2018 全量），并支持起点自动推断。

### 用法

```bash
# 修 2026-12 事故的 4 只漏票（起点自动 = 各票 parquet 最后一根 +1 = 12-04，终点默认今天）
python3 scripts/backfill_daily_increment.py --codes 688220,688766,301080,300750

# 显式区间（含端点）
python3 scripts/backfill_daily_increment.py --codes sh.688220,sz.301080 --start 2026-12-04 --end 2026-12-11

# 只落地到 --out-dir，不替换目标（先人工核对）
python3 scripts/backfill_daily_increment.py --codes 688220 --no-replace

# 某票在 parquet 无历史（全新入池）时回看天数，默认 400
python3 scripts/backfill_daily_increment.py --codes 688220 --lookback-days 400

# 指定数据目录（默认读 WB_QUAN_DATA_DIR，回落 /data/quan/history）
python3 scripts/backfill_daily_increment.py --codes 688220 --data-dir /srv/data/quan/history
```

### 关键行为

- **价口径**：baostock `adjustflag="3"`（不复权原始价），对齐 `daily.parquet` 的不复权约定
  （`gen_daily_backfill.py` 用的是 `adjustflag="2"` 前复权，**那是给早期回填用的，别照搬**）。
  跑之前可用只读探针 `python3 -m scripts._bf_probe` 校验 baostock 不复权价 ≈ parquet 现有尾部。
- **因子**：增量行沿用该票现有**最新 adj_factor**（与 gen_daily_backfill 的 `latest` 兜底一致）。
  若增量区间内该票发生分红/拆股，本脚本**不会**自动算新因子——那需 quan_quant 的因子重建流程，
  脚本会打 `[warn]` 提示。
- **streaming merge**：不做全表 sort/collect；改为「scan 目标 → anti-filter 掉本轮涉及代码 →
  concat 排序去重后的增量 → `sink_parquet(engine="streaming")`」，峰值内存恒定，766MB ECS 安全。
- **只读挂载处理**：容器内 `/data/quan` 是 **:ro**，脚本默认把合并结果落到 `--out-dir`
  （默认 `/data/backfill_out`，容器可写卷），再尝试 `os.replace` 原子替换目标；
  若目标只读则捕获 OSError，打印**宿主机侧**的 `docker cp`/`mv` + 备份命令交运维执行。
- **baostock 串行**：单进程、单 login 复用、逐票串行、每 120s 主动重登、失败重连，
  符合禁并发约束。**不要**多开本脚本或与其它 baostock 调用并发跑。
- **替换后无需重启容器**：`QuanStore` 按 `daily.parquet` 的 mtime 缓存 `latest_trade_date`，
  文件一更新缓存自动失效。

## 6. 运维步骤（服务器上执行，本次未授权我运行）

> ⚠️ 以下命令需**你**在 ECS 上执行（宿主机或 `docker exec layer-lab`）。我未运行任何会写
> parquet 的命令、未 SSH 到服务器（本次任务明确禁止）。

**一次性修复当前 4 只漏票：**

```bash
# 宿主机（能联网 baostock、且对 /srv/data/quan/history 可写时最简）：
cd /root/layer-lab
python3 backend/scripts/backfill_daily_increment.py \
    --codes 688220,688766,301080,300750 \
    --data-dir /srv/data/quan/history

# 若在容器内跑（/data/quan 为 :ro，脚本会落到 /data/backfill_out 并提示宿主机 mv）：
docker exec layer-lab python3 scripts/backfill_daily_increment.py \
    --codes 688220,688766,301080,300750
# 然后按脚本打印的 [!!] 提示在宿主机 docker cp + 备份 + 替换
```

**核验：**

```bash
# 确认 4 只票 daily 推进到最新
docker exec layer-lab python3 -c "import polars as pl; d=pl.scan_parquet('/data/quan/history/daily.parquet').filter(pl.col('code').is_in(['688220','688766','301080','300750'])).group_by('code').agg(pl.col('date').max()).collect(); print(d)"
# 访问模拟盘页确认加仓判定恢复（不再冻结）
```

**防复发（定时兜底，代码集合动态取自轮动池）：**

1. 写一个薄包装（可放 `deploy/`，**需你确认后再加**）：从 `app.db` 读当前所有模拟盘账户的
   轮动池/持仓 code 去重 → 拼成 `--codes` → 调 `backfill_daily_increment.py`。
2. 宿主机 crontab 每交易日收盘后（如 20:30）跑一次，串行、单实例（用 `flock` 防重入）。
3. 这样即使 quan_quant 更新器漏票，池内标的日线也会被兜底补到最新。

## 7. 风险与注意事项

- **价口径必须是不复权**：误用前复权价会污染 `daily.parquet` 复权序列（历史上 `_repair_adj_batch.py`
  修过一次这类「误存前复权价 + 因子倒挂」事故）。脚本已固定 `adjustflag="3"`，改动前务必再看 §2.3。
- **分红/拆股因子**：增量行沿用最新因子，区间内有公司行为时因子不准（脚本会 `[warn]`）。
  这类票最终仍需 quan_quant 的因子重建；兜底只保证「有日线、能推进」，不保证因子精确。
- **只读挂载**：容器内写不了 `/data/quan`，必须走 out-dir + 宿主机 mv；替换前**务必备份**
  （脚本可写时会自动 `.bak_<时间戳>`，只读时打印宿主机备份命令）。
- **baostock 限流/封禁**：必须串行、单 login；并发会被封 IP。定时任务用 `flock` 保证单实例。
- **内存**：streaming merge 峰值恒定，但**不要**在同机同时跑全量回填/回测；766MB 下避免叠加。
- **根因不确定性**：§3 的 (A)/(B)/(C) 需在 `quan_quant` 仓库侧确认；本脚本治「症状」
  （漏票补数据），**真正的防复发**要么在 quan_quant 侧让 universe 动态化，要么靠 §6 的
  「代码集合动态取自轮动池」的定时兜底。
- **不碰 main / 不 push / 不部署**：本次改动仅新增脚本 + 本文档，未改服务代码、未运行任何
  写 parquet 命令、未 SSH 服务器。部署需先合回 `main`（见 `docs/agents/deploy.md`）。
