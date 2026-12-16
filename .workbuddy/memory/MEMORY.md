# LayerLab 项目长期记忆

## 项目与版本
- A股分层加仓做T模拟交易与回测系统；仅本地仿真，不接券商。当前 **v3.21.4**（3.21.4 补位候选换 510880；3.21.3 存量；3.21.1 修主腿重复建仓 bug；3.21.0 cash_parking 双空仓停车场；3.20.1 带入回测丢字段；3.19.7 新回测抢占旧报告页；3.19.2 逆T成本腰斩）。

## 交易口径
- **16 笔加仓模式（v3.19.0）**：`installment_pattern` = tier_increasing（10/20/30/40万各4）/ tier_decreasing（40/30/20/10万各4）/ tier_flat（25万×16）/ uniform（全档 A3）；`None`=零行为变化。单一真相源 `domain.py::installment_pattern_presets()`；首仓快照 `round_installment_snapshot`，切模式只影响下一轮（架构原则 3）；前端 `InstallmentPatternPicker.tsx`。同步 checklist 见 `docs/agents/config-field-sync.md`。
- 首仓尾盘 14:30–14:50 `on_intraday` 发 NEXT_BAR 市价单；无 5m/非尾盘走 on_daily、NEXT_OPEN。加仓同窗口用「当日 5m 合成日线」判定、当日成交（`_tail_add_requests`）；同日去重 + pending 守卫。
- live-tick 由 `scheduler_loop` 驱动（交易时段每 5 分钟+30s；`WB_SCHEDULER=0` 关）。交易日历门 09:25–15:30：fuyao 同花顺→quan trade_calendar→000001 快照探测→工作日回落（key `/data/fuyao_api_key`；`GET /api/trading/session`）。**门口径不对称是设计**：盘中门用「严格早于当日」指数日线，on_daily 门含当日收盘。
- 模拟盘复用 LayeredTStrategy，状态持久化 `strategy_state`；大盘门=指数20日跌幅<0。
- 选股漏斗：L0 板块指数20日收益<0 → L1 chg20d<-15% 且 close<250日高×0.7 → L2 ST/退市/-U/上市<6日/当日涨>5%/黑名单+财务 → L3 当日与20日均成交额≥5亿 → L4 按 chg20d 升序深筛。轮动门 `rotation_pending_advance` 只有「刚清仓归零」才推进。

## cash_parking 补位 ETF：研究定案（默认关闭）
- 语义：个股与 159915 双空仓 + 当日未选股 → T+1 开盘按「可用现金×`etf_defensive_budget_pct`(0,0.7]」在未持仓候选中等权买；卖出=159915 恢复入场/个股资金不足→整体清空全部补位腿（`_beta_funding_requests` 排在个股 BUY 前），或自身硬止损/跌破均线。可与个股共存，主腿仍互斥。纯判定 `beta_sleeve.cash_parking_entry_allowed`/`cash_parking_exit_reason`；报告 `data_info.beta.by_symbol`。
- **三条路全部证伪**（详见 `reports/cash-parking-verdict-20261216.md`、`reports/cp-510880-verdict-20261216.md`、`reports/cp-no-exit-verdict-20261216.md`）：
  1. **资金型（512890）10/10 跑输基准**：最好国债40% 181.1% vs 基准 213.6%。机制三层：权益缩水非挤占（买入额/权益 27.6%→28.0% 不变）；**流动性不足→让位排队**（512890 日成交额中位 2020=87万，容量 17万/天，160万仓位需 9.2 天；25 段让位 83 个交易日在卖货，`_has_pending_beta("SELL")` 挡住建仓，主腿买入 74→58 天）；标的自身负收益+高频摩擦（398 回合亏 72.9 万）。横向证据：让位天数 vs 总收益 r=-0.938、vs 主腿笔数 r=-0.971。
  2. **换标的（510880 上证红利）在开退出时也输**：流动性假说成立（排队 83→25 天、主腿 97→100 笔）但收益更差（142.1%→121.8%）。中位持有 9 天→**1 天**，隔日空转；滑点+费用≈50 万（260 倍换手）；**红利是股票资产，双空仓时买入=换个方式接跌**。（关掉退出后结论反转，见下条「换 510880 + 关退出」。）
  3. **关闭补位退出（5a43569a 245.3%）也归因不到机制**：回测干净（主腿 103:103 配平、跨日连续 BUY=0），前半期也赢（30.2%→44.0%），但拆账后补位 +61.3 万中 64 万是期末未平仓浮盈、主腿 -12.7 万、**个股腿 +91.3 万（摆幅 ±90万≈±22pct）**、repo -13.3 万。消融：仅红利 231.8% / 仅黄金 217.5%（补位打平）/ 仅国债 194.0%；预算 35% 209.2% **不单调**。
- **唯一稳健结论：低波动资产不能上趋势止损**（512890 回合 356→153、中位持有 7→20 天、短回合 147→17 笔、盈亏 -44.7万→+37.2万）。
- **换 510880 + 关退出：补位第一次净赚（2026-12-16 第四批，报告 `reports/cp-510880-no-exit-20261216.md`）**：510880+518880+511010 70% 全期 **209.9%**（基准 213.6%，−3.7pct 在噪声底内）、**DD −19.4% vs −25.1%**、**2023 差年份 −6.1% vs −14.8%**；补位腿 +17.7/+8.3/+5.1 万**三只全正**（合计 +31.1 万）。去掉红利只留黄金+国债更好：212.6%/−19.1%/−5.3%。每只 34 个卖出日、均 136 万/日 → **一次让位一天清完**（512890 要 9.2 天）。主腿 110:110 配平、买入日 74→67。**解读：不创造收益（0.11%/年），只降波动**；红利仍是股票资产、双空仓时同向接跌，只是流动性好+持有期长才没亏。建议默认仍关闭、把「黄金+国债 70% + 关退出」写成推荐档。
- **口径铁律**：补位盈亏一律 `Σ卖出−Σ买入+期末市值−费用`；`beta_rounds` 的 FIFO/费用分摊有偏差（黄金 +179.7 万 vs 真值 -1.6 万）。
- 本质=资产配置算术：策略平均只用 8% 权益买股票、现金长期 47~76%，篮子 7 年年化约 9.1% vs repo 1.3%。**低相关≠正收益，空仓是有效风控不是浪费**；再做停车场必须过「正期望 + 仓位≤日成交额×参与度（1天能清空）」两道门槛。
- **候选池（v3.21.4）**：只有 `sh.510880 上证红利 / sh.518880 黄金 / sh.511010 国债`；512890、510300、588000 已移除。**唯一列表源是 `frontend/src/pages/BacktestPage.tsx::DEFENSIVE_ETF_OPTIONS`，后端无白名单**（只校验 sh/sz+6位）；历史配置里已下线的代码会在 UI 显示成「已下线（点击取消）」虚线标签，防静默沿用。
- 模拟盘未接线（live 只 tick 主 ETF、PaperPage 无补位 UI），实盘用需另立任务。

## 主腿重复建仓 bug（v3.21.1）
cash_parking 改造误删 `backtest._manage_beta` 里「主腿出场分支后 return」，导致主腿持仓期仍走 `if primary_entry_ok: BUY`，每天按剩余现金重复满仓（93万→185万股），制造虚假收益（219~259%）。修复=入场前加 `if primary_qty>0: return`。**识别法：分腿归因——买卖笔数配平 + 逐日持仓曲线 + 跨日连续 BUY 计数**，只看总收益会被骗。**以后每次改 `_manage_beta` 必须核对买卖配平**。

## 数据链路与口径
- **历史日线/指数/5m 读 quan_quant parquet**（`D:\Sanchez\AI\TraeProjects\quan_quant\data`，`WB_QUAN_DATA_DIR` 覆盖，空串=关闭）；本地 backend/data 的 baostock/universe.db 行情不再用；实时快照与盘中 K 线走腾讯；科创50 指数日线腾讯 `fqkline/get` 兜底。quan 只读，`python -m scripts.quan_migrate index` 只追加不覆盖。
- 盘中：实时检测用 5 分钟 K 线、刷新 300s、去抖连续 3 根；回测盘中统一 5m（quan minute5 或腾讯 m5，单次≤320 根≈6~7 日，长周期精度有限须在 warnings 明示）。
- 快照：腾讯实时 Bar 是**全天口径**，撮合必须经 `snapshot_execution_bar()` 转按现价 5m bar；只喂最近一根已收盘 5m bar，strategy 按 timestamp 去重。
- API 契约：枚举大写（BUY/SELL/MARKET/LIMIT/FILLED/ACTIVE），前端 UI 小写（上行归一化、下行 `format.ts` lower()）；订单键 `account_id:order_id`；`to_dict().positions` 只含 total_qty>0；市值/浮盈用 `total_cost`/`market_value`/`float_pnl`，`average_cost` 仅展示。
- 费用：五项相加（佣金+印花税仅卖+经手+证管+过户，双边），UI 单位「万分之」，最低佣金只兜底佣金项，滑点进成交价不计 total_fees。全局 `app_settings.fee_config_v1`（GET/PUT /api/fees），账户级 `POST /api/paper/accounts/{id}/fees` 仅对此后成交生效。优先级 全局 < 本次 fees < 显式 config。
- quan 数据质量（上游待修）：个股日线滞后、trade_calendar 滞后、adj_factor 有回退票（自动降级原始价 + coverage 暴露）；**迁移红线=只追加不覆盖**；腾讯前复权个股日线禁止写入 quan。
- baostock：**禁止并发**（10~40s/票甚至僵死）；本机出口 IP 已封，不要本机拉（服务器 47.119.50.139 正常）；`query_all_stock` 挂死，用 `query_stock_basic`；大窗口必须校验 error_code + 日级天数（`rs.next()` 异常会静默截断）。
- minute5 覆盖（2026-12-14 全量核验）：双创全覆盖（创业板 1417 只 2020-01-02 起，302132 缺 2022-01~2024-08；科创 619 只同理）；主板分批回补、起点 P50=2024-01-02，2020–2022 需腾讯 m5 兜底。对比覆盖必须用 `stock_basic.list_date` 判存量/新股。

## 运维与部署
- 端口铁律：后端 `127.0.0.1:8010`、前端 `127.0.0.1:5180`；旧会话占用时可临时 8020/5190 + `VITE_API_BASE`。不擅自重启盘中服务，需提示用户。
- 阿里云 ECS `47.119.50.139`（cn-shenzhen），容器 3011、HTTPS 3444（Basic owner，密码 `/root/layer-lab-auth.txt`），卷 `deploy_layerlab-data`→/data；OSS 中转已废（403）。**>50MB 大包走「临时公钥+scp 直传+sha256+传完删公钥」，禁 ecs_run.py upload**（见 `docs/agents/deploy.md`）。服务器 1.8G 内存，`QuanStore.coverage()` 已流式防 OOM，`deploy/start.sh` 2s 监督重启。挂载 `/srv/data/quan:/data/quan:ro`、`WB_QUAN_DATA_DIR=/data/quan/history`。
- 打包 `deploy/pack_deploy.py` 必须排除 `.venv`/`.venv-test`/`.pytest-tmp*`（否则 164MB）。
- 前端 pnpm 12.29.0（package.json + lockfile 双锁）；**v11 专属设置不能留 pnpm-workspace.yaml**（v12 报 ERR_PNPM_UNRECOGNIZED_WORKSPACE_SETTINGS）；CI 用 pnpm，Dockerfile 用 npm ci。
- Python：建/修 venv **全程只用 uv**（`uv venv --python 3.12` + `uv pip install --python`），禁止 `python -m venv` 混搭（曾装进 cp312 导致 pydantic_core `ArgsKwargs` 失败）。
- 环境坑：后端改动须重启 uvicorn（reload=False）；`uv pip install` 沙箱内被 SIGTERM（沙箱外+清华镜像）；baostock 脚本不能接 grep 管道；`git reset --hard` 前先 `git status`。
- **新功能测试/POC 一律本地跑**（2026-12-16 用户指示）：服务器只用于部署上线，不用于分析验证。

## 数据库操作
- `backtests.payload` 是 **zlib 压缩 JSON**：`json.loads(zlib.decompress(payload).decode())`，直接 loads 报 UnicodeDecodeError。
- **本地库 payload 是 BLOB（bytes），服务器库多为 TEXT（str）**（2026-12-16 实测：服务器 22 条里 21 text / 1 blob）。写清理脚本必须两种都兼容，且**不要用 `except Exception: continue` 兜住解析**——那会把「全部解析失败」伪装成「没有命中、删除 0 条」。正确做法是先打印 `typeof(payload)` 分布。
- 删报告要连带 `backtest_perf_logs.backtest_id` 与引用它的 `backtest_jobs`；`backtest_config_presets` 单独看。删除前用 sqlite `backup()` 落盘备份。
- **2026-12-16 512890 清理**：本地删 16 个「enabled=True 且 symbols 含 512890」的报告 + 192 perf + 3 jobs（备份 `app.db.bak-before-512890-cleanup-20261216-204201`）；剩 123 个。**4 个报告仅残留已废弃字段 `etf_defensive_symbol`（enabled=False，从未真买）故保留**：BASEv2-H1/H2 两段、082c5238（基准 213.6%）、20112765。**服务器库是另一份旧快照（只有 22 条「版本三」系列老报告），不含任何 512890，无需清理**。
- 5a43569a 已随清理删除，其配置快照存 `.workbuddy/cpy-base-config.json`（新回测从快照取，不依赖 DB）。`reports/cp-*.md` 里引用的已删 id 属历史记录。

## 分析方法论（2026-12-16 教训）
- **不要把「结果相关」当「机制」**：先做归一化对比（如「买入额/当日权益」而非绝对额），并显式检查撮合层约束（流动性/参与度会把「瞬时」资金调配变成多日排队）。结论被证伪时在报告顶部留更正记录，不静默改。
- **补位/对冲资产的筛选维度是「入场条件语境下的资产属性」**，不是统计相关性或流动性：红利 ETF 长期正收益、相关性不高，但在「双空仓」那一刻就是同向下跌资产；只有避险资产能逆势。看回合**中位持有天数**——1~2 天的高频回合必被摩擦吃掉。
- **配置对比必须先估噪声底**：`installment_scale_mode=equity` + 让位改变加仓日期 → 个股腿摆幅 ±22pct。**<10pct 的差异一律当噪声**。
- 涨红跌绿；金额 CNY；演示/真实来源必须在 UI 和报告标注。
