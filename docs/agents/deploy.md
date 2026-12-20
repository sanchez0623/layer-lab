<!-- 拆分自 AGENTS.md（原 5-63、151-156、158-175 行），内容原样保留 -->

何时读我：部署/改配置/碰服务器/HTTPS证书/数据库时

## 部署铁律：本地改完必须同步部署到服务器

**每一次代码改动（后端 / 前端 / 配置）都要同时做两件事：**

1. **改本地**：在工作区 `D:\Sanchez\AI\GithubProjects\layer-lab` 改代码、跑测试。
2. **部署到服务器**：本地验证通过后，部署到阿里云 ECS，让线上生效。

不要只改本地就收工——用户的实际使用环境是服务器，本地和服务器必须保持一致。
用户明确说「只改本地先验证」时才可暂缓部署，否则默认每次都部署。

## 部署分支铁律：上线内容必须来自 `main`

**部署到服务器的代码必须来自 `main` 分支**，这是硬约束：

1. 改动先在 `feat/` / `bugfix/` / `ui/` 分支开发、本地验证。
2. 验证通过后合回 `main`（merge / PR 均可），确保 `main` 是最新状态。
3. **部署前确认当前要打包/上传的内容就是 `main`**（`git checkout main` + `git pull` 后再 `pack_deploy.py`）。
4. 禁止把未合回 `main` 的开发分支直接打包部署上线——线上跑的必须是 `main` 的代码。

一句话：**线上 = `main`**。任何绕过 `main` 直接部署其他分支的做法都算违规。

**并行任务上线完整性**：若同时有多个并行开发任务（各自在独立 worktree / 分支上），
部署前必须确认**所有并行任务的功能都已合回 `main`**，再统一部署。
线上跑的 `main` 应当是这一批并行研发功能的**全集**，不能只合了一个分支就发版、
把其他并行任务的功能漏在线下。部署前逐个核对：每个并行分支是否已 merge 进 `main`，
`main` 的 log/diff 是否包含全部改动。

## 服务器信息

- 阿里云 ECS：实例 `i-wz95p1n73tl4oraq1xmi`，公网 IP `47.119.50.139`（cn-shenzhen）
- 远程执行：`python deploy/ecs_run.py run "<命令>"`（读取本机 `C:\Users\zsq23\.workbench\config.json` 的 AK，不在日志回显 secret）
- 上传文件：`python deploy/ecs_run.py upload <本地> <远端>`
- 应用跑在 Docker 容器 `layer-lab` 内，SQLite 数据库在容器 `/data/app.db`（命名卷 `layerlab-data`）
- 一键部署脚本：`bash deploy/deploy_aliyun.sh`（详见 `deploy/README.md`）

## 增量部署速查（每次改完代码）

前提：本机 `C:\Users\zsq23\.workbench\config.json` 已配好阿里云 AK（`ecs_run.py` 依赖）。

> **⚠️ 不要再用 OSS 中转（`deploy/oss_upload.py`）**：阿里云 OSS 账号已被禁用，
> 上传一律返回 `403 UserDisable`（2026-11-14 实测确认）。
>
> **⚠️ 大包（>50MB）不要走 `ecs_run.py upload`**（2026-12-13 实测：82MB 跑了
> 22 分钟都没传完）——它是云助手 base64 分块 + 每块一次 run 调用，大包等于
> 几小时起步。**部署 tar 包一律走下节「临时公钥 + scp 直传」**；
> `ecs_run.py upload` 只适合零散小文件（单脚本 / 单配置 / 数据文件 ≤50MB）。
>
> **⚠️ 若 scp / ssh 通道被重置（连临时公钥也进不去），走再下一节「兜底路径：ECS 侧拉取 main 源码」**
> ——让 ECS 自己从 GitHub 拉 `main` 源码，完全绕开本机 → 服务器的上传通道。

1. 本地验证通过后打包：`python deploy/pack_deploy.py`（产出 `layer-lab-deploy.tar.gz`）
2. 上传：
   - **部署 tar 包（通常 >50MB）→ 走下节 scp 直传，不要用本条**
   - 零散小文件：`python deploy/ecs_run.py upload <本地> <远端>`
3. ECS 下载解包：`python deploy/ecs_run.py run "mkdir -p /root/layer-lab && tar -xzf /root/layer-lab.tar.gz -C /root/layer-lab"`
   - ⚠️ **必须用 `-C /root/layer-lab`**：tar 包内路径无前缀（`backend/app/...`），写成
     `cd /root && tar -xzf layer-lab.tar.gz` 会解到 `/root/backend`、`/root/frontend`，
     部署脚本仍读 `/root/layer-lab` 的旧代码 → health 200 却是旧版本（2026-12-15 踩坑，假成功）。
4. 一键部署（幂等，重建镜像 + 重启容器）：`python deploy/ecs_run.py run "cd /root/layer-lab && bash deploy/deploy_aliyun.sh"`
   - ⚠️ **部署后必须验证容器内版本**：`docker exec layer-lab grep __version__ /app/backend/app/__init__.py`。
     若源码没真更新，`up -d --build` 所有层 CACHED、容器不重建、版本不变；先核对第 3 步解包落点，
     再 `docker compose -f deploy/compose.server.yaml up -d --build --force-recreate --no-deps layer-lab`。

> 注意：第 4 步会**重建容器**，之前 `docker cp` 进容器的临时文件会丢，别依赖容器内残留文件。

### 大包直传标准流程：临时公钥 + scp（2026-12-13 沉淀）

> 需要：本机 ssh/scp（Git Bash 自带）；`ecs_run.py` 依赖 httpx，系统 python 没有，
> 用 `backend/.venv/Scripts/python.exe` 跑。全程 ~2 分钟（82MB 实测）。

1. 生成临时密钥（放 `.tmp/`，勿入库）：
   `ssh-keygen -t ed25519 -N "" -f .tmp/deploy_key -C layerlab-deploy-<日期>`
2. 云助手写公钥（`<公钥内容>` 用反引号/变量代入，不手抄）：
   `backend/.venv/Scripts/python.exe deploy/ecs_run.py run "mkdir -p /root/.ssh && echo <公钥内容> >> /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys"`
3. 本地记 sha256：`sha256sum layer-lab-deploy.tar.gz`，然后直传：
   `scp -i .tmp/deploy_key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null layer-lab-deploy.tar.gz root@47.119.50.139:/root/layer-lab.tar.gz`
4. 远端校验一致：`ecs_run.py run "sha256sum /root/layer-lab.tar.gz"`
5. 解包 + 一键部署（见上面第 3、4 步）
6. **传完立即删公钥**：`ecs_run.py run "sed -i /<key注释>/d /root/.ssh/authorized_keys && wc -l /root/.ssh/authorized_keys"`（应回到原有行数）
7. 部署后版本验证：`ecs_run.py run "docker exec layer-lab grep -r __version__ /app/backend/app/__init__.py"`（容器代码路径是 `/app/backend`，`docker exec -w /app/backend` 才能 `import app`）

> 注意：第 4 步会**重建容器**，之前 `docker cp` 进容器的临时文件会丢，别依赖容器内残留文件。

- 改后端/前端代码走上面全量重打包；只改配置/脚本可直接 `python deploy/ecs_run.py upload <本地> <远端>` 覆盖单个文件再重启容器。
- 部署后自检：`docker compose -f deploy/compose.server.yaml ps` + `docker logs layer-lab --tail 50`；访问 `https://47.119.50.139:3444`。
- 完整手册（端口/证书/Basic 认证/排错）：`deploy/README.md`。

### 兜底路径：ECS 侧拉取 main 源码（2026-12-20 沉淀）

> 适用：**本机 → ECS 的上传通道整体不可用**（ssh 认证被重置、scp 传不动、`ecs_run.py upload` 反复断）。
> 思路：仓库是 public，ECS 自己能直连 GitHub，于是**跳过上传**，让服务器侧拉 `main` 源码覆盖 `/root/layer-lab` 再跑部署脚本。
> 2026-12-20 v4.1.0 上线即用此路径（实测记录见 `reports/v4.1.0-release-notes.md` §5.1）。

**触发症状**（出现其一即不要再硬刚 scp）：

- `ssh -i <key> root@47.119.50.139` 在**认证阶段**被重置：
  客户端 `Permission denied (publickey)`，服务端日志 `Connection reset by authenticating user root [preauth]`
  ——公钥是刚写进去的也一样，属通道侧问题，不是公钥本身错。
- `python deploy/ecs_run.py upload` 分块 base64 上传 1.5MB 的包也多次连接重置（连小包都过不去）。

**命令序列**（ECS 上执行，可直接复制）：

```bash
# ECS 上执行（仓库为 public，可直连 GitHub）
rm -rf /root/ll-src-tmp
git clone --depth 1 https://github.com/sanchez0623/layer-lab.git /root/ll-src-tmp
cd /root/ll-src-tmp && git rev-parse HEAD     # 必须 == origin/main 的最新 commit，否则停止
git archive HEAD backend frontend deploy Dockerfile .dockerignore | tar -x -C /root/layer-lab
cd /root/layer-lab && bash deploy/deploy_aliyun.sh   # 期望 exit 0
rm -rf /root/ll-src-tmp
```

- `git archive` 只导出**部署所需**的路径，`tar -x -C /root/layer-lab` 是覆盖到既有工作目录（不删库、不删卷）。
- ⚠️ **`tar -x` 是覆盖语义**：`git archive | tar -x` 只覆盖同名文件，
  **不删除** ECS 上 `main` 里已经没有的旧文件。
  若本次 `main` 有**删除或重命名**，`/root/layer-lab/backend/app` 等目录里的陈旧文件会残留，并被
  `Dockerfile` 的 `COPY backend/app ./backend/app`、`COPY backend/scripts ./backend/scripts`（整目录复制）
  一并打进镜像——已删除的模块会「复活」进线上。（v4.1.0 纯新增未触发，2026-12-20 t3 验证发现，记为 R2。）
- 想省事可用 here-string 整段下发：`$cmd = @'...'@` 后 `ecs_run.py run $cmd`（见下文「远程命令引号转义」）。
  但**认证被重置时 `ecs_run.py run` 同样会断**，此时只能靠云助手控制台 / VNC 登录 ECS 手动粘贴执行。

**强制校验点（不可跳过）**：

- **clone 出来的 `HEAD` 必须等于 `main`**：部署前先在本地 `git rev-parse origin/main` 记下 commit，
  再和 ECS 上的 `git rev-parse HEAD` 逐字符比对，**不一致就停止**，别部署。
  这是「线上 = `main`」铁律的落地校验——兜底路径绕过了本机打包，`main` 的正确性只能靠这一步守住。
- `git archive` 后确认 `/root/layer-lab/backend/app/__init__.py` 里的 `__version__` 是预期版本，再跑部署脚本。

**安全约束**：

- **仓库是 public 才能直连 GitHub**：此路径依赖 ECS 免凭据访问公开仓库。若仓库改为 private，
  本路径失效，必须回到「临时公钥 + scp」并在 ECS 上配部署凭据（凭据只落 ECS，**禁止**入仓）。
- **禁止**把任何密钥 / token / 密码写进仓库或 `docs/`：兜底路径全程不需要本机凭据，不要为了「方便」往里塞。
- ECS 侧操作**只碰 `/root/layer-lab` 与临时目录**（`/root/ll-src-tmp`），不要动 `/data`、命名卷 `layerlab-data`、
  `/root/.ssh`、其他项目目录。
- **含删除/重命名的版本，解包前必须先清理**：先备份 `cp -a /root/layer-lab /root/layer-lab.bak-<日期>`，
  再**只清 `main` 已删除/重命名的那部分路径**，然后才 `tar -x`（例：`rm -rf /root/layer-lab/backend/app` 再解包）。
  **禁止整目录清空** `/root/layer-lab` 或 `/root/layer-lab/backend`——`.env`、`backend/data/` 下的库/缓存/上传等
  **未入库**内容会一起被删掉，且无法从 GitHub 恢复。
- 收尾清理：**删临时克隆** `rm -rf /root/ll-src-tmp`；若本次为排障临时加过公钥，
  必须 `sed -i /<key注释>/d /root/.ssh/authorized_keys` 删除，并 `wc -l /root/.ssh/authorized_keys` 核对**恢复到原行数**。

**部署后核对**：

```bash
docker exec layer-lab grep __version__ /app/backend/app/__init__.py   # 容器内代码根是 /app/backend，不是 /app/app
docker ps --filter name=layer-lab --format '{{.Names}} {{.Status}}'   # layer-lab Up (healthy) / layer-lab-https Up
curl -k -o /dev/null -w '%{http_code}\n' https://47.119.50.139:3444/          # 期望 200
curl -k -o /dev/null -w '%{http_code}\n' https://47.119.50.139:3444/api/health # 期望 200
```

**部署输出里「看似异常但正常」的现象**：

| 输出 | 含义 | 处理 |
|---|---|---|
| `[2/7]` 端口 3011 / 3444 已被占用 | 旧容器仍在前台运行，部署脚本随后会重建 | 忽略，继续看后续步骤 |
| `[7/8]` 健康检查首次返回 `000000` | 容器仍在启动，健康检查太早 | 等十几秒重试；`/api/health` 应回到 200 |

**参考**：`reports/v4.1.0-release-notes.md` §5.1（2026-12-20 本次实测输出摘要：`DEPLOY_EXIT=0`、
`[7/8]` 首次 `000000` 后 `/api/health` 200；§5.2 为上线后只读冒烟）。

## 内存相关环境变量（按机器内存决定，不是「越开越好」）

服务器可用内存只有 ~766MB（总 1.87G、无 swap），**两个提速开关都默认自动/关闭**，
不要为了「更快」在小内存机器上硬开，开了会被 OOM killer 杀（表现为容器反复重启/502）。

| 变量 | 默认 | 作用 | 32G 本地 | 2G 服务器 |
|---|---|---|---|---|
| `LAYERLAB_L1_CACHE` | 未设置=自动（可用内存 ≥512MB 才启用） | L1 向量化指标表（回测选股提速 ~4–6×，单份常驻 +246MB/峰值 +285MB） | 自动即启用，可显式 `=1` | 保持**不设置**（自动判断，内存不够时自动回落旧路径并写 warning） |
| `LAYERLAB_DAILY_PANEL` | 未设置=关闭 | 日线面板预加载（驻留 0.5–0.8GB，只省 I/O，实测仅 ~10% 收益） | 可 `=1` | **保持不设置** |

- 进程级并行（`LAYERLAB_BACKTEST_PROCESS_POOL`）下 L1 指标表**无法跨进程共享**，
  总内存约 = 子进程数 × 单份；门控会按并发份数放大门槛，内存不足时自动回落旧路径。
  小内存机器建议保持默认线程模式。
- 排查「回测为什么没变快」：看报告 `warnings` 里是否有
  「可用内存不足…已跳过 L1 向量化缓存」；或强制 `LAYERLAB_L1_CACHE=0` 对照。

## ⚠️ 远程命令引号转义（2026-11-17 第 N 次踩坑，写成硬规则）

`python deploy/ecs_run.py run "..."` 的命令串里**不能再嵌单引号**（比如
`grep 'x'`、`python -c '...'`）——PowerShell 会把内层单引号吃掉/错配，云端生成的
`.sh` 直接报 `unexpected EOF while looking for matching` / `syntax error`，
status Failed exit 2，白跑一轮。**可靠写法：用 PowerShell here-string 整段传参**，
远程命令内部随便用单/双引号都不会被本机解析：

```powershell
$cmd = @'
cd /root/layer-lab
grep -n "__version__" backend/app/__init__.py
bash deploy/deploy_aliyun.sh
'@
python deploy/ecs_run.py run $cmd
```

判断规律：外层 `run "..."` 是**双引号**定界，里面只要出现单引号就崩；改成
`$cmd = @'...'@` 后内层随便写。凡涉及引号/管道/重定向/heredoc 的远程命令一律
here-string，别拼字符串。同理，PowerShell 里 `git -c http.sslbackend=openssl ...`
的 `-c` 必须放在 `git` 之后、子命令之前（`git fetch -c ...` 是错的，`-c` 不是
fetch 的选项）。

## 数据库改动注意

- **改库结构（建表/加列/加索引）先读 `docs/agents/sql-changes.md`**：那里有幂等铁律、
  三个 SQLite 库的 DDL 位置、当前全量结构与变动台账；改完必须补一行台账。
- 服务器真实数据在容器内 `/data/app.db`，查询/修正要走 `docker exec layer-lab python ...`。
- 费率等全局设置存在 `app_settings` 表（key=`fee_config_v1`，万分之口径）。
- 已存在模拟账户会把创建时的费率/配置**快照**进自己的 `config`，改全局不会回填老账户。
- 持仓「买入费用」列来自 `_positions_internal` 的 `permanent_fee`（已含在 `permanent_cost` 内），重算手续费时别漏改，也别重复扣成本。

## HTTPS 证书依赖（dividend-alpha 共享，避免重复踩坑）

- **本项目的 HTTPS 证书不归自己管**：`layer-lab-https`(3444) 只**只读挂载** dividend-alpha 的 IP 证书
  （Let's Encrypt `shortlived` profile，约 6 天有效），**不签发、不续期**。续期入口在 dividend-alpha：
  crontab `17 */12 * * *` 跑 `certbot renew`（docker run），日志在 `/root/dividend-alpha/logs/certbot_renew.log`。
  证书加载靠两个 cron：certbot 续成后 reload `infra-web-1`；`23 */6 * * * /root/ll_https_reload.sh` 每 6 小时
  reload `layer-lab-https`（兜底，手动续期后要立即 reload 两个容器，否则 6 小时内浏览器仍看旧证书）。
- **续期静默失败的典型形态**：浏览器报证书失效、`archive/` 里始终只有 `cert1.pem`、
  `certbot_renew.log` 反复报 `unauthorized / reader size limit exceeded`。
- **2026-11-17 踩坑与修复**：infra-web 的 `infra/nginx.conf` 把 HTTP→HTTPS 的 `return 307` 写在
  **server 级**（`if (-f https.conf)` 守卫）。nginx 的 server 级 `return` 在 **location 匹配之前**执行，
  导致 `/.well-known/acme-challenge/` 也被 307 跳到 https，Boulder 跟随跳转发到 SPA `index.html`（大响应体）→
  `reader size limit exceeded` → HTTP-01 挑战必然失败 → 续期从 11/13 起全挂，11/16 22:26 UTC 证书过期无新接上。
  **修复**：把 `return 307`（含 `if (-f ...)` 守卫）从 server 级挪进 `location /`（catch-all），
  让更具体的 `location ^~ /.well-known/acme-challenge/` 优先 serve token 文件；改完 `nginx -t` 再 reload。
  已验证：改后 challenge 路径返回 200 + token 内容，`/` 仍 307 跳 https、`/da/v1/` 仍走 api 代理。
- **改这一类共享配置要小心**：`infra/nginx.conf` 属 dividend-alpha，是同一 IP 上所有 IP 证书项目的续期入口，
  改它会连带影响 dividend-alpha 自身的 HTTPS。动手前先备份（`nginx.conf.bak-<时间戳>`）+ `nginx -t`。
