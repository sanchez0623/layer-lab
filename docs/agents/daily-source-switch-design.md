# 日线数据源可切换设计（quan ↔ 同花顺 dump）

状态：**设计稿，未实现**（2026-12-16）。目标：日线主源从 quan `daily.parquet` 切到同花顺全市场 dump，且**一个配置即可切回**，不改业务代码、不动 minute5/index/calendar/turnover 链路。遵循架构原则 1（单一真相源：全系统只读一个 `QuanStore` 接口）、原则 3（配置定格）。

**配套文档**：复权因子源切换见 `docs/agents/factor-source-switch-design.md`（与日线共用一个 `WB_DAILY_SOURCE` 开关，一起切、一起切回）。

> **2026-12-27 变更**：代码默认源由 `quan` 改为 `ths`（`WB_DAILY_SOURCE` 未设时走 ths；显式 `quan` 或 ths dump 缺失时回落 quan）。下方 §3.1 的「默认 quan」表述为设计初稿，**现以实现为准**（`backend/app/quan_data.py` 默认 `ths`）。

## 1. 为什么能收敛到一个点

`QuanStore`（`backend/app/quan_data.py`）是全系统唯一的日线只读数据层：`main.py:1062` / `backtest_process.py:64` 各实例化一次，`backtest.py` 通过 `DailyPanel` 逐日切片，`screener.py` 走 `load_history`。**所有日线读取都经过 `self.daily_path` 这一个属性**（16 处引用：load_bars / load_daily_panel / daily_summary / coverage / latest_trade_date / _recent_cutoff / chg20d_asof …），minute5/index/calendar/turnover 走各自路径、与日线解耦。

因此切换面 = **给 `QuanStore` 的 `daily_path` 加一层"源适配器"**，把同花顺 dump 在读取时映射成 quan schema，上层全部复用原有复权/建 Bar 管线，一行不改。

## 2. 两源 schema 差异与映射

| 维度 | quan `daily.parquet` | 同花顺 `ths_daily_k_full.parquet` | 适配 |
|---|---|---|---|
| 代码列 | `code` = `600519` 纯码 | `thscode` = `600519.SH` | `thscode.str.split(".").list[0].alias("code")` |
| 日期列 | `date` = `2020-01-02` 字符串 | `date_ms` = 毫秒时间戳（Asia/Shanghai 零点） | `to_datetime(date_ms,unit="ms",time_zone="Asia/Shanghai").dt.strftime("%Y-%m-%d").alias("date")` |
| OHLC | `open/high/low/close` | `open_price/high_price/low_price/close_price` | `rename` |
| 成交额 | `amount`（元） | `turnover`（元） | `rename` |
| 成交量 | `volume`（股） | `volume`（股） | 一致，无需换算（POC 已验证差 ≤6.7e-5 浮点量级） |
| 复权 | 未复权 + 独立 `adj_factor.parquet` | 未复权（`adjusted=none`），复权事件需另拉 | **继续用 quan 的 `adj_factor.parquet`**，_adjust_frame 完全不动 |

映射后列序保持 `code,date,open,high,low,close,volume,amount`，与 quan 一致，所有 `scan_parquet` 下游无需感知来源。

## 3. 配置设计（切回只改配置）

### 3.1 环境变量（默认 ths，可显式切回 quan）

| 变量 | 取值 | 作用 |
|---|---|---|
| `WB_DAILY_SOURCE` | `ths`（默认）/ `quan` | 选择日线主源 |
| `WB_THS_DAILY_PATH` | 绝对路径 | ths dump 位置；默认 `<quan_data_dir>/ths_daily_k_full.parquet`（用户已放此处） |
| `WB_QUAN_DATA_DIR` | 路径 | 保持原义；thm 模式下仍提供 `adj_factor`/`stock_basic`/`index`/`minute5`/`turnover` |

- 未设 `WB_DAILY_SOURCE` 或设为 `ths`：走 ths dump；dump 不存在时静默回落 `daily.parquet`。
- 设为 `quan`：`daily_path` 指向 `daily.parquet`，行为与切换前逐字节一致。
- 设为 `ths`：只在 `QuanStore.__init__` 把 `self.daily_path` 换成 dump 路径，并置 `self._daily_schema = "ths"`；`_daily_lazy()` 按 schema 决定是否套映射。
- 切回：`WB_DAILY_SOURCE=quan`（或删掉该变量）+ 重启进程。本地重启 uvicorn；**服务器必须重建容器**（见 3.3）。配置在启动时读取，符合"配置定格"，运行中改环境变量不影响本次回测/模拟盘。

### 3.3 Linux 服务器（Docker）专项 — 三个必须处理的障碍

本地是裸进程读 `os.environ`，服务器是容器，**同一个配置在 Linux 上会直接失效**，必须配套：

| 障碍 | 事实 | 处理 |
|---|---|---|
| ① 环境变量进不了容器 | `deploy/compose.server.yaml` 的 `environment:` 是白名单，未列出的变量容器内不可见 | 在 `compose.server.yaml` 的 `environment:` 显式加 `WB_DAILY_SOURCE: ${WB_DAILY_SOURCE:-quan}` 与 `WB_THS_DAILY_PATH: ${WB_THS_DAILY_PATH:-}`；用 `--env-file .env` 或宿主环境变量注入。**不写进 compose 则配置无效** |
| ② 路径是另一套（**数据已就位，无需上传**） | 宿主 `/srv/data/quan` → 容器 `/data/quan:ro`；`WB_QUAN_DATA_DIR=/data/quan/history`。dump 已于 2026-12-16 从服务器 `/tmp` 挪到 `/srv/data/quan/history/ths_daily_k_full.parquet`（176M，sha256 `a6029ae7…280b`，与本地完全一致），容器内 `/data/quan/history/ths_daily_k_full.parquet` 已确认可见。`:ro` 只影响写入，读取正常 | 无需 scp/上传；默认路径在容器里自然解析到该文件，无需硬编码 Linux 路径 |
| ③ 改配置需重建容器 | `start.sh` 里 uvicorn `reload=False`、由监督循环拉起；环境变量在进程启动时读一次 | 改变量后必须 `docker compose -f deploy/compose.server.yaml up -d --force-recreate`，**挑非交易时段**（会中断盘中服务）；不是本地那样重启 uvicorn 就行 |

**服务器切换步骤**（最终形态）：
1. ~~传 dump~~ **已完成**：`/srv/data/quan/history/ths_daily_k_full.parquet` 已就位（从服务器 `/tmp` 挪入，哈希校验通过，容器内可见）。
2. compose 增加两行：`WB_DAILY_SOURCE: ${WB_DAILY_SOURCE:-quan}`、`WB_THS_DAILY_PATH: /data/quan/history/ths_daily_k_full.parquet`（或只加 source，path 用默认）。
   注意：默认路径改成**同时兼容**——本地 `<data_dir>/ths_daily_k_full.parquet`，容器里因为 `:ro` 挂在 `/data/quan`，`WB_QUAN_DATA_DIR=/data/quan/history`，默认值自然解析到 `/data/quan/history/ths_daily_k_full.parquet`，两边一致，无需为 Linux 特判硬编码路径。
3. `.env`（不入库）加 `WB_DAILY_SOURCE=ths`，`docker compose up -d --force-recreate layer-lab`。
- 切回：宿主机 `.env` 改回 `quan` 或删掉 → 同样 `--force-recreate`。**数据文件不用删、不用重传**，留在原地即可。

## Linux 部署侧验证清单（追加）

- [ ] 容器内 `docker exec layer-lab printenv WB_DAILY_SOURCE` 确认变量透传
- [ ] `GET /api/health` 的 `data_source` 显示 `ths`，且 `quan_data_dir` 指向含 dump 的目录
- [ ] `docker exec layer-lab python -c "..."` 读一只票确认 schema 映射在容器内生效（date 字符串/纯码正确）
- [ ] 服务器仅 1.8G 内存：切源后跑一次小样本，`coverage()` 流式扫描不能 OOM（此前已因全量 parquet OOM 改过流式）
- [ ] 切回 `quan` 后 `--force-recreate` 验证逐字节一致
- [ ] **部署内容必须来自 main 分支**（项目铁律），未合 main 的分支不得上线

## 3.1 修正后的结论

原方案"默认 quan、零行为变化"的**代码侧**判断不变；服务器切换**不是"改个环境变量重启后端"那么轻**，而是"改 compose 环境变量 + `--force-recreate` 重建容器"两步（dump 数据已就位，无需再传）。切回同理，数据文件留原地。这条约束需写进部署文档 `docs/agents/deploy.md`，避免盘中误操作。

### 3.2 实现要点（仅 `quan_data.py` 一处新增）

```python
# 新增：QuanStore.__init__ 在 self.daily_path 解析后
self._daily_schema = "quan"
if os.environ.get("WB_DAILY_SOURCE", "quan").strip().lower() == "ths":
    ths = Path(os.environ.get("WB_THS_DAILY_PATH") or (self.path / "ths_daily_k_full.parquet"))
    if ths.exists():
        self.daily_path = ths
        self._daily_schema = "ths"
    # 不存在 → 静默回落 quan（与现有"目录不可用回落"同口径，不抛异常）

# 新增：所有 16 处 pl.scan_parquet(self.daily_path) 统一走这里
def _daily_lazy(self):
    lf = self._pl.scan_parquet(self.daily_path)
    if self._daily_schema == "ths":
        lf = lf.rename({
            "open_price": "open", "high_price": "high",
            "low_price": "low", "close_price": "close", "turnover": "amount",
        }).with_columns([
            self._pl.col("thscode").str.split(".").list.first().alias("code"),
            self._pl.col("date_ms").cast(self._pl.Datetime("ms", time_zone="Asia/Shanghai"))
                .dt.strftime("%Y-%m-%d").alias("date"),
        ]).drop("thscode", "date_ms", "currency", "interval", "adjusted")
    return lf
```

- `describe()` 增补 `daily_source` / `daily_schema` 字段，供 `/api/health` 与页面显示当前源（透明可观测）。
- `provider` 保持 `quan_parquet` 不变——`main.py:1144` / `screener.py:479,492` / `backtest.py:3660` 用 `provider == "quan_parquet"` 判断启用 quan 分支，改它会导致整条链路失活。**切换只换数据文件，不换 provider 身份。**

## 4. 复权与数据质量

- **~~复权因子继续用 quan `adj_factor.parquet`~~ → 已修正：改用同花顺事件流推导**（2026-12-16 复权 POC 后）。原判断被证伪：quan 因子有 **1,387/5,276 只（26%）回退票**，000001 在 2026-12-10/11 出现无事件支撑的 +28% 塌陷再还原，且 1991–2021 的 30 年分红完全没进因子；300750 的 2022-01-04 因子腰斩正是日线 55.05 脏数据的源头。同花顺事件流 57,989 条 / 5,442 只、完整干净。详见 `reports/ths-factor-poc-verdict-20261216.md`。实现时新增 `ths_factor_lazy()` 从事件推导因子，quan 因子仅作对照/回退。
- **推导口径已验证通过（2026-12-16，`reports/ths-factor-calibration-verdict-20261216.md`）**：`step = 前收 / [(前收 - 现金分红 + 配股价×配股比例)/(1+送股比例+配股比例)]` 按事件累乘得后复权因子，前复权以区间末日归一。4 只样本事件日 100% 对齐服务端隐含因子跳变，创业板差异 0.01%~0.1%（quan 污染是 7.5%~96%，差 2~3 个数量级）；主板个别分红 0.82% 差异（税前/税后口径）可接受。前收取自同花顺 dump 不复权价，不依赖逐只 REST。
- **双创专项结论（`reports/ths-factor-gem-verdict-20261216.md`）**：创业板 300 开头 83% 票因子回退（中位 7.5%、P90 56.6%，集中在 2022-01-04），301 开头 26%；科创板 688 回退中位仅 0.1%（浮点噪音）、基本可用。统一切源不做板块特判。
- **300750 脏数据自动修复**：quan daily 2020-01-02=55.05（混入复权价），ths dump 同日=107.52（真实价）→ 切源后该异常消失。
- **覆盖增益**：+306 只（920 北交所新股等）、主板早期 489 天缺口补齐、时效到当天。
- **未验证项**：ths dump 覆盖 5582 只 vs quan 5276 只，多出的标的在 `stock_basic.parquet` 里可能无记录 → `list_codes` 仍以 quan 基础表为准，多出的代码不会进入候选池（安全，但需实测确认不报错）。

## 5. 风险与红线

1. **不动 quan 源**：`D:\...\quan_quant\data` 属上游项目、只读红线（只追加不覆盖）。本次只让它多一个 `ths_daily_k_full.parquet` 文件供读取，不写不改任何既有文件。
2. **minute5 不动**：同花顺无分钟 K，盘中检测/回测继续用 quan minute5 + 腾讯 m5 兜底。
3. **实时快照不动**：仍走腾讯。
4. **schema 映射性能**：`_daily_lazy()` 的 `rename/with_columns` 是 lazy 表达式，polars 会下推过滤；内存峰值与现口径相当。需在本地实测一次 `load_bars`/`DailyPanel` 全路径。
5. **配置定格**：回测启动后读一次环境，运行中改环境变量不影响本次回测；模拟盘同理。

## 6. 验证清单（实现后本地跑，不碰盘中 8010）

验收口径统一为 **2020-01-01 ~ 2026-11-30**（与 E75 基准一致）。

- [x] 全量 `pytest backend/tests -q`：1156 用例通过（1 skipped），`lastfailed` 为空
- [x] 源切换专项 `test_daily_source_switch.py` + L1 parity：15 passed / 1 skipped
- [x] 默认 quan 与 HEAD 旧代码逐 Bar 一致：`reports/ths_source_integration_check.py` 的 tail260 / full / window / asof / DailyPanel / `daily_summary` 六项全 true → **切回零行为变化**
- [x] `WB_DAILY_SOURCE=ths` 下 schema 映射生效、5 只样本票 Bar 与摘要可正常读出，末日复权价 == 不复权收盘
- [x] 300750 原始价 107.52 不被 quan 55.05 脏数据污染；ths 因子 11 个事件点、单调不减
- [x] `DailyPanel` / `daily_summary` / `l1_metrics` 三处绕过 wrapper 的直读已修（见 6.1）
- [ ] 回测 E75 两源结果对比（2020-01-01 ~ 2026-11-30，脚本 `reports/ths_backtest_compare.py`）
- [ ] 服务器：事件流 dump 放到 `/srv/data/quan/history/`、compose 环境变量透传、容器内验证（部署阶段，等用户确认上线）

### 6.1 实现期发现并修复的三个遗漏

1. `DailyPanel.__init__` 原样直扫 `store.adj_path` → ths 模式回测会继续吃 quan 污染因子；改为 `store._adj_frame()`。
2. `daily_summary` / `daily_summary_in_range` 直扫 `store.daily_path`（ths dump 无 `code/date` 列）→ 改走 `_daily_lazy()`。
3. `l1_metrics.py` 四处日线扫描 + 因子直读同样绕过切换 → 全部改走 `_daily_lazy()` / `_adj_frame()`；既有 L1 parity 测试保持通过。

另修 **未来事件边界**：同花顺事件流（至 12-18）比日线 dump（至 12-16）新，600519 的 12-18 分红若进入因子表会把整段历史前复权价额外缩放 1.7%。`_factor_from_events()` 现按每只票日线末日截断事件，末日复权价归一已逐票验证。

## 7. 调研完成状态

- ✅ 日线 dump 对拍（覆盖/时效/价格一致性）
- ✅ 复权事件流下载 + quan 因子污染取证（双创专项）
- ✅ 因子推导口径验证（事件公式 vs 服务端隐含因子）
- ✅ 接线实现完成（分支 `feat/daily-factor-source-switch`，版本 4.0.0）；本地验证通过，合 main / 部署由用户决定
