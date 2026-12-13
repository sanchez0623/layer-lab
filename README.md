<p align="center">
  <img src="docs/images/banner.png" alt="layer-lab" width="100%"/>
</p>

# layer-lab

> **Strategy backtesting & paper trading platform** — FastAPI engine with async backtest jobs, paper analytics, rotation & beta-sleeve strategies. React + Vite frontend, deployed on a single Docker container with same-origin nginx. Research only — no live trading.

![Architecture](docs/images/architecture.png)

## ✨ 核心特性

- **策略引擎**：screener 选股 → universe / symbols 标的池 → strategy / rotation（含 trail 追踪）→ beta_sleeve 对冲贝塔 → trading_rules 交易规则校验
- **回测中心**：backtest 引擎以**独立子进程**异步运行（不阻塞 API），backtest_jobs 管理任务生命周期，结果经 paper_analytics / l1_metrics / perf_timing 出绩效分析
- **模拟盘分析**：paper trading 全链路指标，策略研究闭环
- **数据层**：baostock 日线接入（market / etf_data / quan_data），pandas + polars 双引擎处理，文件化存储（data/），scripts 提供回补/迁移/基准工具
- **应用内鉴权**：登录 + Bearer 令牌（记住密码 7 天 / 默认 12 小时），首次启动自动播种管理员，支持改密接口
- **一键部署**：多阶段 Docker 构建（Node 构建前端 → python:3.11-slim + nginx 同源网关），容器内 nginx 静态资源 + `/api` 反代 uvicorn，从根上规避 CORS 与混合内容问题

## 🚀 快速开始

### Docker 部署（推荐）

```bash
docker compose -f deploy/compose.server.yaml up -d --build
# 应用: http://localhost:3011   HTTPS: https://localhost:3444（需挂载证书）
```

默认管理员 `owner / owner123`（可用 `LAYERLAB_ADMIN_USER` / `LAYERLAB_ADMIN_PASSWORD` 覆盖播种），首次登录后请改密。

### 本地开发

```bash
# 后端
cd backend && pip install -r requirements.txt
uvicorn app.main:app --reload --port 8010

# 前端
cd frontend && npm install && npm run dev
```

## 📂 目录结构

```
backend/app/          FastAPI 应用（auth · strategy · backtest · paper_analytics · rotation · beta_sleeve · data ...）
backend/scripts/      数据回补 / 迁移 / 回测基准脚本
backend/tests/        pytest + httpx API 测试
frontend/             React 18 + Vite + TypeScript（pages / components / context / lib）
deploy/               Docker 编排 · nginx 同源配置 · 阿里云一键部署脚本
docs/                 设计文档
reports/              分析报告导出
```

## 🔧 部署细节

- 阿里云 ECS 单机部署：应用容器 `3011→3000`，HTTPS 反代容器 `3444→443`（复用同机 Let's Encrypt IP 证书，只读挂载，certbot cron 自动续期）
- 前端固定相对路径 `/api`，由应用容器内 nginx 同源反代，浏览器全程同源
- 详见 [deploy/README.md](deploy/README.md)

## ⚠️ 免责声明

本项目仅供个人策略研究与学习，不构成任何投资建议，不接入实盘交易。投资有风险，入市需谨慎。
