from __future__ import annotations

import csv
import io
import json
import os
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import requests
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import auth
from .backtest import (
    FunnelRotationBacktest, L1MetricsCacheSlot, ScreenCache,
    apply_repo_income, cashflow_adjusted_series,
    decompose_round_pnl, exposure_breakdown, monthly_breakdown, rolling_3y_returns,
    performance_metrics, repo_rate_for_date, run_funnel_backtest,
)
from .backtest_jobs import BacktestBusyError, BacktestJobManager, Execution, multi_states
from .backtest_process import build_funnel_engine, process_workers
from .beta_sleeve import (
    entry_allowed, exit_reason, rebalance_buy_quantity, reentry_cooldown_ready, target_quantity,
)
from .broker import BrokerAccount
from .calendar_api import FuyaoCalendar
from .data import dataset_from_bars, read_csv_bars, save_demo_datasets
from .domain import (
    FEE_RATE_FIELDS, PAPER_DEFAULT_CONFIG_PATCH, Bar, FeeConfig, OrderRequest, STRATEGY_RULES,
    StrategyConfig, money, price, utc_now,
)
from .market import (
    INTRADAY_BAR_MINUTES,
    INTRADAY_TIMEFRAME,
    REALTIME_INTERVAL_SECONDS,
    TENCENT_INTRADAY_MAX_BARS,
    MarketDataService,
    normalize_symbol,
)
from .notifier import ENV_SIGN_SECRET_KEY, ENV_WEBHOOK_KEY, FeishuNotifier
from .optimization import param_schema as optimization_param_schema
from .optimization import validate_param_space
from .optimization_jobs import (
    OptimizationBusyError, OptimizationJobManager, build_optimization_engine,
    run_optimization_trial_child,
)
from .pagination import paginate, page_params
from .paper_analytics import (
    paper_account_metrics,
    paper_beta_summary,
    paper_rounds,
    paper_strategy_metrics,
    paper_strategy_switches,
)
from .quan_data import QuanRefresher, QuanStore, quan_data_dir
from .report_source import resolve_daily_source
from .rotation import (
    rescreen_and_advance, should_rescreen, _current_symbol, NOTE_STALE_DATA,
    NOTE_BLOCKED_STOP_REENTRY, NOTE_STALE_QUOTE, blocked_by_stop_reentry,
    classify_exit_kind,
    set_from_run as set_rotation_from_run, set_pool as set_rotation_pool,
)
from .rotation_trail import (
    TRAIL_CSV_FIELDS,
    aggregate_trail,
    collapse_waiting_spans,
    enrich_trail,
    flatten_for_csv,
)
from .screener import ScreenerConfig, ScreenerService, ScreeningResult
from .storage import BacktestPresetNameConflict, SQLiteStorage
from .strategy import LayeredTStrategy, ensure_round_state
from .trading_rules import NOT_MODELED, all_board_rules, board_of, price_cage_bounds, rules_for
from .universe import SUPPORTED_BOARDS


BASE_DIR = Path(__file__).resolve().parents[1]
FEE_SETTING_KEY = "fee_config_v1"
FEE_CONFIG_VERSION = "v1"
# 回测页表单草稿：用户改过的策略参数 / 费率 / 选股阈值等，落 app_settings 持久化，
# 下次进入回测页（或换浏览器）自动恢复，不再被 /strategy/defaults 重置。
BACKTEST_DRAFT_SETTING_KEY = "backtest_config_draft_v1"

# 回测配置预设（具名保存的「策略参数 + 费率 + 选股阈值」）：
# 条数上限与草稿 name 上限（120）保持一致；schema_version 供后续字段迁移用。
MAX_BACKTEST_CONFIG_PRESETS = 50
BACKTEST_PRESET_SCHEMA_VERSION = 1
# 预设里不属于「配置」而属于「一次实验」的字段：从报告带入预设时剔除。
_PRESET_EXCLUDED_REPORT_FIELDS = frozenset({"initial_cash", "start_date", "end_date", "screener"})

# 可复用的日线数据集来源：quan_parquet（当前）与 baostock（旧链路）。
DAILY_DATASET_SOURCES = ("quan_parquet", "baostock")


def is_daily_dataset(dataset, symbol: str | None = None) -> bool:
    if dataset is None or dataset.timeframe != "daily":
        return False
    if symbol is not None and dataset.symbol != symbol:
        return False
    return dataset.source in DAILY_DATASET_SOURCES


def build_strategy_config(
    base_fees: FeeConfig, raw_fees: dict | None, raw_config: dict | None,
) -> StrategyConfig:
    """策略配置的合并口径（纯函数）：全局费用打底 → 本次 fees 覆盖 → 显式 config 最高。

    fees 为万分之口径（FeeConfig.to_strategy_patch 负责转小数）；回测请求 / 模拟盘 /
    表单草稿校验共用同一份实现，避免各入口各写一套。
    """
    merged = base_fees.to_dict()
    if raw_fees:
        merged.update(raw_fees)
    return StrategyConfig.from_dict({**FeeConfig.from_dict(merged).to_strategy_patch(), **(raw_config or {})})


# ---------------------------------------------------------------------------
# 回测配置预设：写入严格校验 / 读取宽松归一 / 从报告快照带入
# ---------------------------------------------------------------------------


def normalize_preset_payload(
    raw_config: dict | None, raw_fees: dict | None, raw_screener: dict | None,
) -> dict:
    """预设写入前的严格校验与归一（纯函数）。

    - config 里若混入 6 个费率键（前端整份表单回传时常见），先剥掉再校验，
      费率以 ``fees`` 为唯一来源；校验用 ``FeeConfig()`` 默认值打底而不是全局费率，
      保证预设自洽（不随保存时刻的系统费率漂移）。
    - screener 强制 ``enable_fundamental_veto=False``（与回测请求同口径）。
    - 返回的 config 已是 ``StrategyConfig`` 全量字段，且再次剥掉费率键。
    """
    config = {key: value for key, value in (raw_config or {}).items() if key not in FEE_RATE_FIELDS}
    resolved = build_strategy_config(FeeConfig(), raw_fees, config)
    fees = FeeConfig.from_dict({**FeeConfig().to_dict(), **(raw_fees or {})})
    screener = ScreenerConfig.from_dict({
        **(raw_screener or {}), "enable_fundamental_veto": False,
    })
    return {
        "config": {key: value for key, value in resolved.to_dict().items() if key not in FEE_RATE_FIELDS},
        "fees": fees.to_dict(),
        "screener": screener.to_dict(),
    }


def _lenient_screener(raw: dict | None) -> ScreenerConfig:
    """读取路径的宽松选股配置：丢弃未知键、强制 veto=False；脏值回落默认。"""
    known = {
        key: value for key, value in (raw or {}).items()
        if key in ScreenerConfig.__dataclass_fields__
    }
    known["enable_fundamental_veto"] = False
    try:
        return ScreenerConfig.from_dict(known)
    except (TypeError, ValueError):
        return ScreenerConfig(enable_fundamental_veto=False)


def normalized_preset_response(preset: dict) -> dict:
    """读取/写入响应的统一口径：旧字段不炸、新字段不丢、费率从 config 拆回 fees。

    用 ``StrategyConfig.from_snapshot``（而非严格 from_dict）读取 config：历史预设
    可能带着已删除字段或未来新增字段，读取时丢弃而不是让整个列表 500。
    """
    config = StrategyConfig.from_snapshot(preset.get("config") or {})
    raw_fees = {
        key: value for key, value in (preset.get("fees") or {}).items()
        if key in FEE_RATE_FIELDS
    }
    try:
        fees = FeeConfig.from_dict({**FeeConfig().to_dict(), **raw_fees})
    except (TypeError, ValueError):
        fees = FeeConfig()
    payload = {
        "config": {key: value for key, value in config.to_dict().items() if key not in FEE_RATE_FIELDS},
        "fees": fees.to_dict(),
        "screener": _lenient_screener(preset.get("screener")).to_dict(),
    }
    return {**preset, **payload}


def preset_payload_from_report(report: dict, name: str, report_id: str) -> dict:
    """从回测报告里的配置快照构造预设载荷（宽松合并，缺字段取默认）。

    报告 config 是「一次实验」的完整快照：策略参数 + 费率（小数）+ 资金 / 日期 /
    选股阈值。预设只要策略参数（剥离费率键）与费率（换算回万分之）与选股阈值；
    initial_cash / start_date / end_date / 账户属于一次实验，剔除。
    """
    raw = report.get("config") or {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("该报告没有可用的配置快照，无法创建预设。")
    snapshot = {key: value for key, value in raw.items() if key not in _PRESET_EXCLUDED_REPORT_FIELDS}
    config = StrategyConfig.from_snapshot(snapshot)
    fees = FeeConfig.from_strategy(config)
    screener = ScreenerConfig.from_dict({
        **(raw.get("screener") if isinstance(raw.get("screener"), dict) else {}),
        "enable_fundamental_veto": False,
    })
    return {
        "name": name,
        "config": {key: value for key, value in config.to_dict().items() if key not in FEE_RATE_FIELDS},
        "fees": fees.to_dict(),
        "screener": screener.to_dict(),
        "source_report_id": report_id,
    }


def make_backtest_preset(payload: dict) -> dict:
    """把归一后的载荷组装成 storage 行 dict（id / schema_version / 时间戳）。"""
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("配置名称不能为空")
    now = utc_now()
    return {
        "id": str(uuid.uuid4()),
        "name": name,
        "config": payload.get("config") or {},
        "fees": payload.get("fees") or {},
        "screener": payload.get("screener") or {},
        "source_report_id": payload.get("source_report_id"),
        "schema_version": BACKTEST_PRESET_SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
    }


def next_updated_at(previous: str | None) -> str:
    """更新预设时的 updated_at：至少比旧值新 1 秒（同秒内更新也要体现「变新」）。

    列表按 updated_at DESC 排序、前端据此判断脏/新，时间戳相同会让顺序与提示
    失去意义；所以这里做单调递增兜底（只影响展示字段，不影响业务语义）。
    """
    now = utc_now()
    if not previous:
        return now
    try:
        if datetime.fromisoformat(now) > datetime.fromisoformat(previous):
            return now
        bumped = datetime.fromisoformat(previous) + timedelta(seconds=1)
        return bumped.isoformat(timespec="seconds")
    except ValueError:
        return now


def trading_minutes_elapsed(timestamp: datetime) -> int:
    """当日已开盘分钟数（9:30-11:30 / 13:00-15:00），用于把当日累计量折算为盘中当量。"""
    clock = timestamp.hour * 60 + timestamp.minute
    morning = min(120, max(0, clock - 9 * 60 - 30))
    afternoon = min(120, max(0, clock - 13 * 60)) if clock >= 13 * 60 else 0
    return max(1, morning + afternoon)


def trading_intraday_bars_elapsed(timestamp: datetime) -> int:
    """当日已收盘的 5 分钟 K 线数量，用于把当日累计量折算为 5 分钟当量。"""
    return max(1, (trading_minutes_elapsed(timestamp) + INTRADAY_BAR_MINUTES - 1) // INTRADAY_BAR_MINUTES)


def intraday_bucket(timestamp: datetime, minutes: int = INTRADAY_BAR_MINUTES) -> datetime:
    """把时间向下取整到盘中 K 线边界（腾讯 5 分钟 bar 的 timestamp 是区间结束时间）。"""
    return timestamp.replace(minute=timestamp.minute - timestamp.minute % minutes, second=0, microsecond=0)


def latest_closed_intraday_bar(bars: list[Bar], now: datetime) -> Bar | None:
    """返回截至 ``now`` 已收盘的最后一根盘中 K 线；不含仍在形成的当前 bar。"""
    cutoff = intraday_bucket(now)
    closed = [bar for bar in bars if bar.timestamp <= cutoff]
    return closed[-1] if closed else None


def is_daily_close_bar(bar: Bar) -> bool:
    """是否日终 bar：日线数据集一律算；盘中 bar 以 15:00 收盘后为界。

    模拟盘净值快照只在日终写一条（同日多次由 ts 区分、读取取最后一条），
    live-tick 与 /ticks 共用这个口径，避免两处各写一个收盘判定。
    """
    if bar.timeframe == "daily":
        return True
    return bar.timestamp.hour >= 15


def snapshot_execution_bar(
    bar: Bar, bar_volume: float | None = None, bar_amount: float | None = None,
) -> Bar:
    """把腾讯实时快照转换成**仅用于撮合**的 5 分钟 bar。

    快照的 open/high/low 是全天口径（今开 / 当日最高 / 当日最低），volume/amount
    是当日累计值。直接交给 process_bar 会让市价单按今日开盘价成交、限价单按全天
    区间判定、成交量参与度额度被全天量放大。策略信号使用已收盘的 5 分钟 bar，
    这里的 ``bar_volume`` / ``bar_amount`` 应是最近一根已收盘 5 分钟 bar 的量额。
    """
    reference = bar.close
    bid = bar.bid if bar.bid and bar.bid > 0 else reference
    ask = bar.ask if bar.ask and bar.ask > 0 else reference
    elapsed = trading_intraday_bars_elapsed(bar.timestamp)
    volume = bar_volume if bar_volume and bar_volume > 0 else bar.volume / elapsed
    amount = bar_amount if bar_amount and bar_amount > 0 else bar.amount / elapsed
    return Bar(
        timestamp=bar.timestamp, symbol=bar.symbol, open=reference,
        high=max(reference, ask, bid), low=min(reference, ask, bid), close=reference,
        volume=volume, amount=money(amount), timeframe=INTRADAY_TIMEFRAME,
        turnover_rate=bar.turnover_rate, prev_close=bar.prev_close,
        bid=bar.bid, ask=bar.ask,
    )


class FunnelBacktestRequest(BaseModel):
    """选股漏斗轮动回测请求；screener 为 ScreenerConfig 局部覆盖（未知键→400）。

    同步端点 ``/api/backtests/funnel`` 只跑漏斗轮动，手工模式请走后台任务
    ``/api/backtests/jobs``（mode="manual"）。这里保留 symbols/index_gate/
    first_day_entry 与后台任务同名同义，避免两处请求模型漂移。
    """

    name: str = "选股漏斗轮动回测"
    initial_cash: float = Field(default=4_000_000.0, gt=0)
    start_date: str | None = None
    end_date: str | None = None
    config: dict = Field(default_factory=dict)
    fees: dict | None = None
    screener: dict | None = None
    symbols: list[str] = Field(default_factory=list, max_length=10)
    index_gate: Literal["auto", "off"] = "auto"
    first_day_entry: bool = True


class BacktestAccountRequest(BaseModel):
    """多账户并行回测里的单个账户（一个作业可同时跑 1–5 个）。

    每个账户独立初始资金与选股名次：``pick_index`` 是重筛后 eligible 列表（L0→L4 通过者，
    按 Chg20D 升序）里的第几个，1 即现行为（取第一名）；eligible 不足时引擎回退第一名，
    实际名次记录在报告各轮的 ``pick_rank``。

    手工模式（``mode="manual"``）下 ``pick_index`` 变为手工标的池里的第几只
    （``symbols[pick_index-1]``），上限由标的数量决定。
    """

    name: str = Field(default="账户", max_length=40)
    initial_cash: float = Field(default=4_000_000.0, gt=0)
    pick_index: int = Field(default=1, ge=1)


class BacktestJobRequest(BaseModel):
    """后台回测任务请求：漏斗轮动（funnel）与手工选股（manual）两种模式。

    - ``mode="funnel"``：每次清仓后跑 L0→L4 重筛换票；必须选板块，``symbols`` 必须为空。
    - ``mode="manual"``：用户手工指定 1–10 只双创标的（按代码规范化+去重），策略/撮合/
      费用等其余逻辑与漏斗模式完全一致；``index_gate`` 控制大盘门（auto/off），
      ``first_day_entry`` 控制是否在回测起始日强制建首仓（该笔不过大盘门）。
    - ``mode="random"``：随机选股——范围 = ``boards`` 多选（创业板/科创板），每次清仓后
      从范围内随机选一只换票；``symbols`` 必须为空，``random_seed`` 可选（固定随机种子，
      便于复现；不传则每次随机）。
    ``accounts`` 为空时用顶层 ``initial_cash`` 跑单账户（旧请求兼容）；
    非空时逐账户并行跑（最多 5 个），每账户一份独立报告 + 作业行留批次摘要。
    """

    mode: Literal["funnel", "manual", "random"] = "funnel"
    name: str = "选股漏斗轮动回测"
    initial_cash: float = Field(default=4_000_000.0, gt=0)
    start_date: str | None = None
    end_date: str | None = None
    config: dict = Field(default_factory=dict)
    fees: dict | None = None
    screener: dict | None = None
    accounts: list[BacktestAccountRequest] = Field(default_factory=list, max_length=5)
    symbols: list[str] = Field(default_factory=list, max_length=10)
    # 随机选股（mode="random"）：板块多选（创业板/科创板）+ 可选随机种子（复现用）。
    boards: list[str] = Field(default_factory=list)
    random_seed: int | None = None
    index_gate: Literal["auto", "off"] = "auto"
    first_day_entry: bool = True


class OptimizationRequest(BaseModel):
    """POST /api/optimizations：参数优化任务请求。

    ``base`` 与回测作业同口径（mode/initial_cash/start_date/end_date/config/fees/
    screener/symbols/boards/index_gate/first_day_entry），每个 trial = 该基线配置
    打上本 trial 的参数组合后跑一次完整回测。
    ``param_space`` 字段必须在白名单内（见 ``optimization.OPTIMIZABLE_FIELDS``）。
    """

    name: str = "参数优化"
    method: Literal["grid", "random", "holdout", "walk_forward"] = "grid"
    score: Literal["sharpe_ratio", "calmar_ratio", "annualized_return", "total_return"] = "sharpe_ratio"
    base: dict = Field(default_factory=dict)
    param_space: dict = Field(default_factory=dict)
    method_config: dict = Field(default_factory=dict)


class BacktestConfigDraftRequest(BaseModel):
    """PUT /api/backtest/config-draft：回测页表单草稿（整份覆盖保存）。

    只做「表单记忆」，不驱动交易。``config`` 与回测请求同口径（前端已剥离费率字段），
    服务端用 ``resolve_config`` 做同样校验，避免把非法参数存进草稿、下次恢复时才炸。
    ``mode="manual"`` 时 ``symbols`` 允许为空（表单还没填完），非空才校验代码格式；
    ``preset_id`` 只记录「当前选中哪个配置预设」，不校验存在性（预设可能已被删）。
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["single", "funnel", "manual", "random"] | None = None
    name: str | None = Field(default=None, max_length=120)
    initial_cash: float | None = Field(default=None, gt=0)
    start_date: str | None = None
    end_date: str | None = None
    dataset_id: str | None = None
    intraday_dataset_id: str | None = None
    index_dataset_id: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    fees: dict[str, Any] | None = None
    screener: dict[str, Any] | None = None
    accounts: list[BacktestAccountRequest] | None = None
    symbols: list[str] | None = None
    # 随机选股草稿字段：manual/random 允许为空（草稿只做「表单记忆」，不阻断）。
    boards: list[str] | None = None
    random_seed: int | None = None
    index_gate: Literal["auto", "off"] | None = None
    first_day_entry: bool | None = None
    preset_id: str | None = Field(default=None, max_length=64)


# -- 回测配置预设（具名保存「策略参数 + 费率 + 选股阈值」）请求模型 ----------


class BacktestConfigPresetPayload(BaseModel):
    """预设的配置部分：config 与回测请求同口径（费率键可混入，写入时剥离）。

    ``fees`` 为界面口径「万分之」；``screener`` 为选股阈值（后端强制 veto=False）。
    initial_cash / 日期 / 账户 / 实验名属于「一次实验」，不进预设。
    """

    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] = Field(default_factory=dict)
    fees: dict[str, Any] = Field(default_factory=dict)
    screener: dict[str, Any] = Field(default_factory=dict)


class BacktestConfigPresetCreate(BacktestConfigPresetPayload):
    """POST /api/backtest/config-presets：新建预设。"""

    name: str = Field(min_length=1, max_length=120)


class BacktestConfigPresetUpdate(BacktestConfigPresetCreate):
    """PUT /api/backtest/config-presets/{id}：整套覆盖（name + config + fees + screener）。"""


class BacktestConfigPresetRename(BaseModel):
    """PATCH /api/backtest/config-presets/{id}：仅改名。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)


class BacktestConfigPresetFromReport(BaseModel):
    """POST /api/backtest/config-presets/from-report：从已有回测报告的配置快照创建预设。"""

    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=120)


class PaperAccountRequest(BaseModel):
    name: str = "默认模拟账户"
    initial_cash: float = Field(default=4_000_000.0, gt=0)
    dataset_id: str | None = None
    auto_strategy: bool = False
    config: dict = Field(default_factory=dict)
    fees: dict | None = None


class FeeConfigRequest(BaseModel):
    """PUT /api/fees 的局部更新：未提供的字段保留当前值。"""

    model_config = ConfigDict(extra="forbid")

    commission_rate: float | None = Field(default=None, ge=0, le=100)
    min_commission: float | None = Field(default=None, ge=0, le=10_000)
    stamp_tax_rate: float | None = Field(default=None, ge=0, le=100)
    handling_fee_rate: float | None = Field(default=None, ge=0, le=100)
    regulatory_fee_rate: float | None = Field(default=None, ge=0, le=100)
    transfer_fee_rate: float | None = Field(default=None, ge=0, le=100)


class AccountFeesRequest(BaseModel):
    fees: dict | None = None


class AutoStrategyRequest(BaseModel):
    enabled: bool


# 补位 ETF（cash_parking）标的代码：与主 ETF 同格式（sh./sz. + 6 位数字），逐元素校验。
EtfDefensiveSymbol = Annotated[str, Field(pattern=r"^(sh|sz)\.\d{6}$")]


class AccountConfigRequest(BaseModel):
    """POST /api/paper/accounts/{id}/config 的局部更新：只接受策略（非费率）字段。

    费率字段（commission_rate 等）归 /fees 端点管，这里显式拒绝，避免两处写同一
    状态打架。改完立刻生效：策略每根 K 线都从 account.config 读取（如做T净利止盈
    t_target_net_spread、T+1截止 t_exit_cutoff / t_exit_cutoff_day），下一根 K 的操作即用新值。
    """

    model_config = ConfigDict(extra="forbid")

    enable_t: bool | None = None
    t_target_net_spread: float | None = Field(default=None, ge=0, le=1)
    t_exit_cutoff: str | None = Field(default=None, pattern=r"^\d{1,2}:\d{2}$")
    # 做T硬截止的截止日：T+0 = 建仓当日到点强平 / T+1 = 次日尾盘截止（默认）。
    # 后端 __post_init__ 同口径兜底（拼错写法直接 400）。
    t_exit_cutoff_day: str | None = Field(default=None, pattern=r"^T\+[01]$")
    # 超期降阈：持有 ≥N 交易日后止盈降到 override。两项需同时配置才生效
    # （strategy._effective_take_profits 任一为 None 即维持原止盈，价格轨/账户轨各自降阈）。
    max_holding_days: int | None = Field(default=None, ge=1, le=250)
    # 超期未 arm 处理模式：unarmed_clear（持有 ≥N 日未arm即清，默认）/ tp_override（超期降阈止盈）。
    # 与 max_holding_days 配套；拼错写法在源头 400（同 __post_init__ 口径）。
    max_holding_mode: str | None = Field(default=None, pattern=r"^(unarmed_clear|tp_override)$")
    # 降阈后止盈：须为 (0,1] 小数（0 会让 min(base,0)=0 触发「任意微利即清」，无意义，源头拦下）。
    holding_tp_override: float | None = Field(default=None, gt=0, le=1)
    # 价格轨/账户轨止盈阈值（(0,1] 小数，默认 15%）：两轨各用自身阈值独立判定
    # （strategy._effective_take_profits）。下界用 ge=0 而非 gt=0：0 是「合法浮点、业务非法」，
    # 交给单一真相源 StrategyConfig.__post_init__ 拦成 ValueError → 端点 400（与 /config
    # 既有路径一致）；>1 由 Pydantic le=1 直接 422。两值相等时与旧实现逐字等价。
    price_take_profit: float | None = Field(default=None, ge=0, le=1)
    account_take_profit: float | None = Field(default=None, ge=0, le=1)
    # 硬性最大持仓天数：持有 ≥N 个交易日后无条件强平；0 = 不限/关闭。
    force_exit_holding_days: int | None = Field(default=None, ge=0, le=250)
    # 硬止损（开关：0 = 关闭，负值 = 启用）。持仓价格收益 ≤ 止损线即立即清仓，
    # 不等 force_exit_holding_days 强平。与 deep_loss_threshold（只记录不触发）不同。
    stop_loss_pct: float | None = Field(default=None, ge=-1, le=0)
    # 止损模式（fixed=固定 / atr=ATR 自适应）+ ATR 三参数；回测与模拟盘共用（架构原则 1）。
    stop_loss_mode: str | None = Field(default=None, pattern=r"^(fixed|atr)$")
    stop_loss_atr_mult: float | None = Field(default=None, gt=0)
    stop_loss_atr_floor: float | None = Field(default=None, gt=0, le=1)
    stop_loss_atr_cap: float | None = Field(default=None, gt=0, le=1)
    # 加仓按档位先松后紧（A3 浮亏信号逐档加严）；false = 全档统一原始 A3。
    # 保留字段以兼容旧调用；新 UI 用 installment_pattern 一次设定金额曲线+严格度。
    add_tier_strict: bool | None = None
    # 16 笔加仓模式（v3.19）：tier_increasing=少到多 / tier_decreasing=多到少 /
    # tier_flat=平均 / uniform=全档统一旧行为。传入后由 StrategyConfig 派生金额序列与
    # add_tier_strict；null = 不改用模式（保持账户原配置）。
    installment_pattern: str | None = Field(
        default=None,
        pattern=r"^(tier_increasing|tier_decreasing|tier_flat|uniform)$",
    )
    # 浮盈右侧回撤加仓节流（仅回撤信号，A3 浮亏加仓不受限）：
    # 单轮最多 right_drawdown_max_adds 次；两次回撤加仓至少隔 right_drawdown_gap_days 个
    # 交易日（默认 2 = 相邻交易日不能连加）。由 StrategyConfig.__post_init__ 校验须 >=1（非法值 400）。
    right_drawdown_max_adds: int | None = Field(default=None, ge=1)
    right_drawdown_gap_days: int | None = Field(default=None, ge=1)
    # 16 笔金额的规模口径：fixed=绝对金额（默认，向后兼容）/
    # equity=按「当前权益/初始本金」等比缩放（不含已提现），避免账户增长后相对仓位被稀释。
    # 配套 scale_floor（默认 0.5）为放大倍数下限，防止权益大幅回撤时压出尘粒单。
    installment_scale_mode: str | None = Field(default=None, pattern=r"^(fixed|equity)$")
    installment_scale_floor: float | None = Field(default=None, gt=0, le=1)
    # 单只个股累计永久投入上限（元；null/0 = 不限，v4.1.0）：仅 equity 口径生效。
    # 达上限后先到先停、不再加仓；成本口径 account.permanent_cost（含买入费用），
    # 做T/逆T/ETF 腿不计入。ge=0：负数在 Pydantic 层拒绝（422，同其它资金字段）。
    max_stock_position_amount: float | None = Field(default=None, ge=0)
    # 深跌幅当日做T：日内跌幅（相对前收）≥ 该值绕过底仓笔数门槛；传 0 = 关闭
    # （__post_init__ 归一化为 None），开启时必须 >= 0.10（20cm 板极端恐慌线）。
    t_deep_drop_pct: float | None = Field(default=None, ge=0, le=1)
    # 做T准入四阈值（0~1 小数）：最小平均振幅 / 换手率上下限 / 期望净利（振幅扣掉
    # 一次往返成本后仍需达到）。之前只在 domain.py 有默认值、前端与接口都不可见，
    # 导致面板上「原来的做T逻辑」只剩净利止盈与截止时间。现在可局部更新。
    t_min_amplitude: float | None = Field(default=None, gt=0, le=1)
    t_min_turnover: float | None = Field(default=None, ge=0, le=1)
    t_max_turnover: float | None = Field(default=None, gt=0, le=1)
    t_min_expected_net_spread: float | None = Field(default=None, gt=0, le=1)
    # 做T底仓笔数门槛：累计底仓（sequence_index）达到该笔数才允许做T准入（1~16 笔）。
    # 深跌幅当日做T（t_deep_drop_pct）仍可绕过。之前硬编码为 4，现可视化可调。
    t_min_base_entries: int | None = Field(default=None, ge=1, le=16)
    # 做T每日次数上限：一个交易日内最多允许的做T完整回合数（1~20，默认 1 = 旧行为）。
    # 改完立刻生效：下一根 K 的 _t_eligible 即按新上限拦截。
    t_daily_count: int | None = Field(default=None, ge=1, le=20)
    # 指数 beta 腿（ETF）：空仓期间用创业板 ETF 承接 beta，选到个股后卖出换股。
    etf_beta_enabled: bool | None = None
    etf_symbol: str | None = Field(default=None, pattern=r"^(sh|sz)\.\d{6}$")
    etf_position_pct: float | None = Field(default=None, gt=0, le=1.0)
    etf_entry_ma_days: int | None = Field(default=None, ge=2, le=250)
    etf_exit_ma_days: int | None = Field(default=None, ge=2, le=250)
    etf_hard_stop_pct: float | None = Field(default=None, gt=0, lt=1)
    # 入场保护：不追高（相对入场均线偏离上限，0 关闭）+ 清仓后冷却（交易日，0 关闭）。
    etf_entry_max_deviation: float | None = Field(default=None, ge=0, lt=1)
    etf_reentry_cooldown_days: int | None = Field(default=None, ge=0, le=60)
    # beta 腿是否与个股并存（True=同持，额度按可用现金封顶；False=互斥换股）。
    etf_beta_coexist: bool | None = None
    # 入场是否额外要求「同时站上出场均线」（默认 True=要，防 T+1 隔日空转；False=只看入场均线）。
    etf_entry_require_exit_ma: bool | None = None
    # 持仓期再平衡补仓（默认关）：持有主腿期间按缺口补回 etf_position_pct 目标。
    etf_rebalance_enabled: bool | None = None
    etf_rebalance_tolerance_pct: float | None = Field(default=None, ge=0, lt=1)
    # 个股买入现金不足时是否允许卖 159915 主腿补流动性（默认 True=旧行为）。
    etf_funding_sell_enabled: bool | None = None
    # 补位 ETF（cash_parking）：闲置资金停车场（与主腿 ETF beta 独立，可与个股并存）。
    # 字段与校验口径对齐 StrategyConfig：开启时须至少一只标的、预算 ∈ (0,0.70]，
    # 由 StrategyConfig.__post_init__ 兜底（非法值 400）；数值越界由 Pydantic 直接 422。
    etf_defensive_enabled: bool | None = None
    etf_defensive_symbols: list[EtfDefensiveSymbol] | None = None
    etf_defensive_budget_pct: float | None = Field(default=None, ge=0, le=0.7)
    etf_defensive_exit_ma_days: int | None = Field(default=None, ge=2, le=250)
    etf_defensive_exit_ma_enabled: bool | None = None
    etf_defensive_hard_stop_enabled: bool | None = None
    etf_defensive_hard_stop_pct: float | None = Field(default=None, gt=0, lt=1)
    # 盈利提现：把已落袋盈利从账户现金中取出（模拟真实提现，减少可买资金与权益）。
    # mode: none=关闭 / monthly=每月提现 / per_trade=每笔提现；method: ratio=按盈利比例 / fixed=按固定金额。
    withdraw_mode: Literal["none", "monthly", "per_trade"] | None = None
    withdraw_method: Literal["ratio", "fixed"] | None = None
    withdraw_ratio: float | None = Field(default=None, gt=0, le=1)
    withdraw_fixed_amount: float | None = Field(default=None, ge=0)
    # 每月提现开关：当月不盈利（已实现盈亏 <= 0）则不提取。仅 monthly 模式生效。
    withdraw_skip_when_no_profit: bool | None = None
    # Armed 量价背离缩量项口径：annualized=线性年化（默认）/debiased=实测去偏/cumulative=旧口径（回滚）。
    risk_volume_caliber: str | None = None
    # 缩量阈值：折算后的当日量能低于「前 5 日全天均量 × 本比例」即视为缩量（0~1 小数）。
    risk_volume_ratio: float | None = Field(default=None, gt=0, le=1)
    # 实时重筛（模拟盘换轮次口径修复）：True = 重筛叠加实时快照并按实时价重判 L1；
    # False = 回退纯 T-1 日线重筛（一键回滚）。默认 True（见 StrategyConfig 同名字段）。
    realtime_rescreen: bool | None = None
    # 止损/时间止损当日不重入（同一标的当日止损后不在同一交易日重选回来）。
    block_same_day_stop_reentry: bool | None = None
    # 盘中 L3 当日额口径：avg_only=只判 20 日均额 / prorate_after_tail=14:30 后按进度折算。
    l3_intraday_mode: str | None = Field(
        default=None, pattern=r"^(avg_only|prorate_after_tail)$",
    )
    # 滑点模型：fixed=固定 slippage_bps（默认，旧行为）/ impact=平方根冲击成本模型。
    # impact_coefficient 为冲击系数 k（>=0），impact 模式下 rate = k * sqrt(本笔量/bar.volume)。
    # 合并进 StrategyConfig 后由 __post_init__ 校验 model ∈ {fixed,impact} 且 k >= 0，非法值 400。
    slippage_model: str | None = None
    impact_coefficient: float | None = Field(default=None, ge=0)
    # 方案A 两段式止盈：达标转移动止盈开关 + 从浮盈峰值回撤的清仓比例（激活点复用 price_take_profit）。
    trailing_take_profit_enabled: bool | None = None
    trailing_drawdown_pct: float | None = Field(default=None, gt=0, le=1)
    # trailing 回撤阈值是否用 ATR 自适应（实验 M5）：True 时每根 bar 用
    # clamp(trailing_drawdown_pct, 2×ATR/价格, trailing_atr_cap) 作生效阈值，False 固定
    # trailing_drawdown_pct。trailing_atr_cap 为 clamp 上限（须 > 下限 trailing_drawdown_pct，
    # 由 StrategyConfig.__post_init__ 校验，非法值 400）。
    trailing_atr_adaptive: bool | None = None
    trailing_atr_cap: float | None = Field(default=None, gt=0, le=1)
    # 闲置资金逆回购：空仓/未占用现金每日盘后结算模拟国债逆回购收益。
    # repo_yield_min/max 为年化小数（0.010=1.00%）；合并进 StrategyConfig 后由
    # __post_init__ 校验 0 <= min <= max 且都在 [0, 0.1]（年化最多 10%），非法值 400。
    idle_cash_repo_enabled: bool | None = None
    repo_yield_min: float | None = Field(default=None, ge=0, le=0.1)
    repo_yield_max: float | None = Field(default=None, ge=0, le=0.1)
    # 逆T（先卖后买）：总开关 + 参数。准入复用正T四阈值/底仓笔数（不另设独立阈值）。
    # 各字段约束与 StrategyConfig.__post_init__ 同口径，非法值在后端 400（前端 tips 先提示）。
    enable_reverse_t: bool | None = None
    # 逆T净利回补阈值：(0,1) 小数（严格大于0且小于1）。
    reverse_t_target_net_spread: float | None = Field(default=None, gt=0, lt=1)
    # 逆T缺口腿止损：[-1,0]，0 = 关闭，负值 = 启用（如 -0.015 = -1.5%）。
    reverse_t_stop_loss_pct: float | None = Field(default=None, ge=-1, le=0)
    # 逆T尾盘硬截止时刻（HH:MM）：到点无条件回补还原底仓，不留隔夜裸缺口。
    reverse_t_exit_cutoff: str | None = Field(default=None, pattern=r"^\d{1,2}:\d{2}$")
    # 逆T高抛入场窗口下限（HH:MM 或 null = 不限制）；上界硬编码 14:00。
    reverse_t_entry_start: str | None = Field(default=None, pattern=r"^\d{1,2}:\d{2}$")
    # 高位触发阈值：0 = 关闭，开启时 (0,1]（当日涨幅 bar.close/prev_close − 1 ≥ 此值时高抛）。
    reverse_t_rally_pct: float | None = Field(default=None, ge=0, le=1)
    # 逆T每日次数上限：一个交易日内最多逆T完整回合数（1~20，默认 1）。
    reverse_t_daily_count: int | None = Field(default=None, ge=1, le=20)
    # 单次缺口体量封顶比例：(0,1] 小数，缺口股数 ≤ permanent_sellable_qty × 此比例（默认 0.5）。
    reverse_t_max_gap_ratio: float | None = Field(default=None, gt=0, le=1)
    # 逆T当日已实现亏损熔断线：null/0 = 关闭；[-1,0) 负值 = 启用（如 -0.02）。
    reverse_t_daily_loss_cap: float | None = Field(default=None, ge=-1, le=0)


class ApplyConfigRequest(BaseModel):
    """POST /api/paper/accounts/{id}/apply-config：把回测配置整套应用到模拟账户。

    回测页调参验证后，一键把同一套配置（策略字段 + 费率）同步到模拟盘当前账户，
    免去在模拟盘手动重配一遍。数据结构与回测提交一致：
    - ``config``：策略字段（前端已 stripFeeFields 剥离费率，避免两处写同一费率键打架）。
    - ``fees``：费率（万分之口径），走 merge_fees 统一换算成小数比例。
    两者合并后整体覆盖账户 config，作为「下一根 K 起的新操作」口径（与既有 config/fees
    端点一致，不追溯历史记账）。
    """

    config: dict[str, Any] = Field(default_factory=dict)
    fees: dict[str, Any] | None = None


class PaperOrderRequest(BaseModel):
    symbol: str
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    quantity: int = Field(gt=0)
    limit_price: float | None = Field(default=None, gt=0)
    purpose: Literal["PERMANENT", "T"] = "PERMANENT"


class TickRequest(BaseModel):
    symbol: str
    timestamp: str
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    amount: float | None = Field(default=None, ge=0)
    turnover_rate: float | None = None
    prev_close: float | None = Field(default=None, gt=0)
    bid: float | None = Field(default=None, gt=0)
    ask: float | None = Field(default=None, gt=0)


class AdvanceRequest(BaseModel):
    bars: int = Field(default=1, ge=1, le=1000)


class FeishuConfigRequest(BaseModel):
    """PUT /api/feishu：只更新显式给出的字段（None = 保留当前值，空串 = 清空签名密钥）。"""

    enabled: bool | None = None
    webhook_url: str | None = None
    sign_secret: str | None = None


class MarketFetchRequest(BaseModel):
    symbol: str
    start_date: str | None = None
    end_date: str | None = None
    include_intraday: bool = True


class LiveTickRequest(BaseModel):
    symbol: str


class ScreenerRefreshRequest(BaseModel):
    boards: list[str] | None = None
    codes: list[str] | None = None
    lookback_days: int = Field(default=400, ge=60, le=2000)
    force: bool = False


class ScreenerRunRequest(BaseModel):
    as_of: str | None = None
    include_realtime: bool = False
    config: dict | None = None


class ScreenerPrepareRequest(BaseModel):
    target: Literal["paper", "backtest"]
    candidate_code: str | None = None
    account_id: str | None = None
    auto_strategy: bool = True
    rotation: bool = True


class RotationRequest(BaseModel):
    enabled: bool
    run_id: str | None = None
    pool: list[dict] | None = None


class LoginRequest(BaseModel):
    """POST /api/auth/login 请求体：用户名 / 密码 + 是否「记住我」（7 天）。"""

    username: str
    password: str
    remember_me: bool = False


class ChangePasswordRequest(BaseModel):
    """POST /api/auth/change-password 请求体：当前密码 + 新密码。"""

    current_password: str
    new_password: str


def _slim_rotation_trail(report: dict) -> dict:
    """把主报告里的大体积 ``rotation_trail`` 抽走，只留条数。

    换票轨迹改由 ``GET /api/backtests/{id}/rotation-trail`` 分页下发，
    主报告（创建 / 读取）不再一次性携带全量轨迹，避免序列化 / 传输 / 渲染膨胀，
    也避免 data_info 概览网格把整条轨迹 JSON.stringify 进 DOM。
    全量数据仍完整落库（save_backtest 在瘦身处之前调用）。
    """
    info = report.get("data_info")
    if isinstance(info, dict):
        trail = info.get("rotation_trail")
        if isinstance(trail, list) and trail:
            info["rotation_trail_total"] = len(trail)
            info["rotation_trail"] = []
    return report


# 主报告里随数据量变长的大数组（成交 / 委托 / 轮次 / 事件）。
# 读取 / 创建响应只保留条数，全量改由 /records/{kind} 分页下发，
# 避免长回测一次性序列化 / 传输 / 渲染成千上万行导致 REPORT 卡顿。
# 实测 4ecfe242 报告 payload 19MB：orders 13MB + events 5.9MB，其余字段均 <0.15MB。
_RECORD_FIELDS = {
    "trades": "trades_total",
    "orders": "orders_total",
    "rounds": "rounds_total",
    "events": "events_total",
    "withdrawals": "withdrawals_total",
}


def _slim_records(report: dict) -> dict:
    """把主报告里的全量 ``trades`` / ``orders`` / ``rounds`` / ``events`` 抽走，只留条数。

    全量数据仍完整落库（save_backtest 在瘦身处之前调用），分页端点从库里读全量再切片。
    events 前端当前不渲染，但同样可能上万条，一并瘦身避免白白下发。
    """
    for field, total_key in _RECORD_FIELDS.items():
        rows = report.get(field)
        if isinstance(rows, list) and rows:
            report[total_key] = len(rows)
            report[field] = []
    return report


def _ensure_monthly(report: dict) -> dict:
    """旧报告没有 ``metrics.monthly``：读取时按权益曲线补算，让历史报告也有「每月盈亏」。

    新报告在 ``performance_metrics`` 里已算好并随 payload 落库；这里只兜底旧 payload，
    避免为了一个派生统计去批量重写数据库。初始资金优先取 metrics，缺失时回退配置快照。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict) or "monthly" in metrics:
        return report
    base = metrics.get("initial_cash") or (report.get("config") or {}).get("initial_cash") or 0.0
    withdrawals = report.get("withdrawals")
    monthly = monthly_breakdown(
        report.get("equity_curve") or [], float(base),
        withdrawals if isinstance(withdrawals, list) else None,
    )
    if monthly:
        metrics["monthly"] = monthly
    return report


def _ensure_extended_metrics(report: dict) -> dict:
    """旧报告没有 XIRR / 水下时长 / 选股胜率：读取时按权益曲线补算，历史报告同样可见。

    新报告在 ``performance_metrics`` 里已算好；这里只兜底旧 payload。缺 equity_curve /
    initial_cash 时跳过（无法派生）。
    xirr_annualized 与 robustness 一律重算并整体替换：口径随版本演进——
    robustness 现为「剔 top3 盈利 + top3 亏损」；XIRR 有逐笔提现明细时期末现金流
    改用剩余权益 final_equity（旧口径误用 adjusted_final，提现被计两次）——
    旧报告读取时按当前口径刷新，保证全库一致、不残留旧口径数值。
    其余键仍 setdefault 不覆盖。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        return report
    equity_curve = report.get("equity_curve") or []
    if not equity_curve:
        return report
    base = metrics.get("initial_cash") or (report.get("config") or {}).get("initial_cash") or 0.0
    if not base:
        return report
    withdrawals = report.get("withdrawals") if isinstance(report.get("withdrawals"), list) else None
    rounds = report.get("rounds") if isinstance(report.get("rounds"), list) else []
    trades = report.get("trades") if isinstance(report.get("trades"), list) else []
    full = performance_metrics(
        [dict(point) for point in equity_curve], float(base), rounds, trades,
        float(metrics.get("total_fees") or 0.0), float(metrics.get("t_net_profit") or 0.0),
        float(metrics.get("max_invested") or 0.0), float(metrics.get("max_float_loss") or 0.0),
        float(metrics.get("buy_hold_return") or 0.0),
        total_withdrawn=float(metrics.get("total_withdrawn") or 0.0),
        withdrawn_count=int(metrics.get("withdrawn_count") or 0),
        withdrawals=withdrawals,
    )
    # stock_win_rate 依赖 rounds 已补好 stock_pnl（_decompose_report_rounds 先跑）。
    for key in ("underwater", "stock_win_rate"):
        metrics.setdefault(key, full.get(key))
    # xirr_annualized：一律用重算结果整体替换（直接赋值，不能用 setdefault——旧报告
    # xirr 键已存在，setdefault 见键存在会跳过，旧口径数值永远刷不成新口径）。
    # full 里已按当前 XIRR 口径算好（有逐笔提现明细 → 期末用剩余权益 final_equity）。
    metrics["xirr_annualized"] = full.get("xirr_annualized")
    # robustness：一律用重算结果整体替换（直接赋值，不能用 setdefault——旧报告
    # robustness 键已存在，setdefault 见键存在会跳过、永远刷不成新口径）。
    # performance_metrics 由同一 equity_curve+rounds 派生，口径与全库一致。
    metrics["robustness"] = full.get("robustness")
    return report


def _ensure_exposure_breakdown(report: dict) -> dict:
    """旧报告没有敞口拆分字段：读取时按权益曲线补算（只读派生、不写库）。

    新报告在 ``performance_metrics`` 已算好并随 payload 落库；这里兜底旧 payload：
    - 缺 ``exposure_total/stock/beta/idle_ratio`` → 按当前口径补算；
    - 缺分腿字段：有 ``beta_primary_value/beta_defensive_value`` 用精确值；否则在
      存在 ``beta_value + beta_symbol`` 时按 ``beta_symbol`` 归属主腿
      （``config.etf_symbol``）、其余归补位（近似口径，现有 56 份报告因此也能看到
      159915 拆分）；都没有则保持缺失，不伪造 0；
    - 缺持有天数占比 → 按 ``beta_qty/beta_value`` 补算。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        return report
    equity_curve = report.get("equity_curve") or []
    if not equity_curve:
        return report
    parts = exposure_breakdown(equity_curve)
    for key in ("exposure_total", "exposure_stock", "exposure_beta", "idle_ratio"):
        if metrics.get(key) is None:
            metrics[key] = parts.get(key)
    if metrics.get("exposure_beta_primary") is None or metrics.get("exposure_beta_defensive") is None:
        has_primary = any("beta_primary_value" in item for item in equity_curve)
        has_defensive = any("beta_defensive_value" in item for item in equity_curve)
        if has_primary and has_defensive:
            if metrics.get("exposure_beta_primary") is None:
                metrics["exposure_beta_primary"] = parts.get("exposure_beta_primary")
            if metrics.get("exposure_beta_defensive") is None:
                metrics["exposure_beta_defensive"] = parts.get("exposure_beta_defensive")
        elif any("beta_value" in item and "beta_symbol" in item for item in equity_curve):
            primary_symbol = str(
                (report.get("config") or {}).get("etf_symbol") or "sz.159915"
            ).lower()
            n = len(equity_curve)
            primary_sum = 0.0
            defensive_sum = 0.0
            primary_days = 0
            for item in equity_curve:
                equity = float(item.get("equity") or 0.0)
                if equity <= 0:
                    continue
                value = float(item.get("beta_value") or 0.0)
                if value <= 0:
                    continue
                if str(item.get("beta_symbol") or "").lower() == primary_symbol:
                    primary_sum += value / equity
                    primary_days += 1
                else:
                    defensive_sum += value / equity
            if metrics.get("exposure_beta_primary") is None:
                metrics["exposure_beta_primary"] = primary_sum / n
            if metrics.get("exposure_beta_defensive") is None:
                metrics["exposure_beta_defensive"] = defensive_sum / n
            if metrics.get("beta_primary_holding_ratio") is None:
                metrics["beta_primary_holding_ratio"] = primary_days / n
    # 无任何 beta 数据时明确返回 null（不伪造 0），前端据此隐藏分腿展示。
    for key in ("exposure_beta_primary", "exposure_beta_defensive"):
        if key not in metrics:
            metrics[key] = None
    if metrics.get("beta_holding_ratio") is None:
        metrics["beta_holding_ratio"] = parts.get("beta_holding_ratio")
    if metrics.get("beta_primary_holding_ratio") is None:
        metrics["beta_primary_holding_ratio"] = parts.get("beta_primary_holding_ratio")
    return report


def _ensure_equity_incl_withdrawal(report: dict) -> dict:
    """旧报告 equity_curve 没有「含出金权益」：读取时按累计提现离线补齐。

    新报告在 ``performance_metrics`` 里逐点写好了 ``equity_incl_withdrawal``（= 当日 equity
    + 截至当日的累计提现，TWR 口径同源）；这里只兜底存量报告——它们落库时还没有该字段，
    但主报告的 ``withdrawals``（含 date/amount）完整持久化，据此离线补齐即可，不重跑回测。
    累计口径复用共用的 ``cashflow_adjusted_series``，与指标块的 TWR 序列同一套算法（铁律 1）。

    必须在 ``_slim_records`` 抽走 withdrawals 之前调用。
    """
    equity_curve = report.get("equity_curve")
    if not isinstance(equity_curve, list) or not equity_curve:
        return report
    if all("equity_incl_withdrawal" in point for point in equity_curve):
        return report
    withdrawals = report.get("withdrawals") if isinstance(report.get("withdrawals"), list) else []
    adjusted, _ = cashflow_adjusted_series([dict(point) for point in equity_curve], withdrawals)
    for point, equity_incl in zip(equity_curve, adjusted):
        point["equity_incl_withdrawal"] = equity_incl
    return report


def _ensure_beta_win_rate(report: dict) -> dict:
    """旧报告没有 ETF 交易回合胜率：读取时从已持久化的 ``data_info.beta.fills`` 重算。

    新报告由 ``_beta_summary`` 在跑回测时算好 ``beta_win_rate``；这里只兜底存量报告——
    它们落库时还没有该字段，但 ``beta.fills`` 里每笔卖出（含 ``realized_pnl``）早已持久化，
    据此离线重算即可，无需重跑回测。已有值则不覆盖（setdefault）。缺 beta/fills 时跳过。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict) or "beta_win_rate" in metrics:
        return report
    beta = (report.get("data_info") or {}).get("beta") or {}
    fills = beta.get("fills") if isinstance(beta.get("fills"), list) else None
    if not fills:
        return report
    sells = [item for item in fills if item.get("side") == "SELL"]
    if not sells:
        return report
    wins = sum(1 for item in sells if float(item.get("realized_pnl") or 0.0) > 0)
    metrics.setdefault("beta_sell_rounds", len(sells))
    metrics.setdefault("beta_sell_wins", wins)
    metrics.setdefault("beta_win_rate", wins / len(sells))
    return report


def _decompose_report_rounds(report: dict) -> list[dict]:
    """按需给轮次补齐盈亏分腿字段（个股腿 / ETF 腿 / 轮内提现）。

    历史报告没有 ``stock_pnl`` 等字段：读取时用报告自带的 ``equity_curve`` +
    ``withdrawals`` + ``data_info.beta.fills`` 离线重算（``decompose_round_pnl``
    幂等，新报告已写好的轮次直接跳过）。调用方拿到的就是报告里的 ``rounds`` 列表。
    """
    rounds = report.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        return []
    beta = (report.get("data_info") or {}).get("beta") or {}
    withdrawals = report.get("withdrawals")
    return decompose_round_pnl(
        rounds,
        report.get("equity_curve") or [],
        withdrawals if isinstance(withdrawals, list) else [],
        beta.get("fills") or [],
    )


# 用途（purpose）的中文展示标签，与前端 lib/format.ts purposeLabel 口径一致；
# 用途过滤既接受原始枚举值（PERMANENT/T/BETA/RT，大小写不敏感），也接受这里的中文标签。
_PURPOSE_LABELS: dict[str, str] = {
    "permanent": "永久仓",
    "t": "t仓",
    "beta": "etf对冲",
    "rt": "逆t",
    "t_buy": "t仓买入",
    "t_sell": "t仓卖出",
    "open": "建仓",
    "close": "清仓",
    "take_profit": "止盈",
}

# 回测成交实际出现的用途枚举（小写）；purpose 过滤只认这四种，避免 't' 误命中 permanent/beta/rt。
_PURPOSE_ENUMS = {"permanent", "t", "beta", "rt"}

# 标签 → 枚举（小写）反查表：把「永久仓 / T仓 / ETF对冲」规范化为枚举值。
_PURPOSE_LABEL_TO_ENUM = {label: enum for enum, label in _PURPOSE_LABELS.items()}


def _normalize_purpose(value: str) -> str | None:
    """把用途参数规范化为小写枚举值：接受原始枚举或中文标签；无法识别返回 None。"""
    query = (value or "").strip().lower()
    if not query:
        return None
    if query in _PURPOSE_ENUMS:
        return query
    return _PURPOSE_LABEL_TO_ENUM.get(query)


def _normalize_side(value: str) -> str | None:
    """把方向参数规范化为大写 BUY/SELL；无法识别返回 None。"""
    side = (value or "").strip().upper()
    return side if side in {"BUY", "SELL"} else None


def _record_matches(
    row: dict, *, symbol_q: str, purpose_q: str, side_q: str, round_q: str = "", reason_q: str = ""
) -> bool:
    """单行是否命中成交明细筛选：symbol/reason 子串 + purpose/side/round 全等（AND）。

    ``purpose_q`` / ``side_q`` 须已由 :func:`_normalize_purpose` /
    :func:`_normalize_side` 规范化；``round_q`` 直接与 ``row["round_id"]`` 全等
    （大小写敏感，如 ``R001``）。空字符串表示该条件不生效。
    ``reason_q`` 为退出/操作原因子串（小写化，如 ``最大持仓`` / ``止盈降至``），
    与 ``symbol_q`` 同款子串匹配，命中 ``row["reason"]`` 即通过。
    前端旧报告本地回退路径 lib/recordFilters.ts 与此口径保持一致。
    """
    if symbol_q and symbol_q not in str(row.get("symbol") or "").lower():
        return False
    if reason_q and reason_q not in str(row.get("reason") or "").lower():
        return False
    if purpose_q and str(row.get("purpose") or "").strip().lower() != purpose_q:
        return False
    if side_q and str(row.get("side") or "").strip().upper() != side_q:
        return False
    if round_q and str(row.get("round_id") or "").strip() != round_q:
        return False
    return True


def _filter_records(
    rows: list[dict],
    *,
    symbol_q: str = "",
    purpose_q: str = "",
    side_q: str = "",
    round_q: str = "",
    reason_q: str = "",
) -> list[dict]:
    """按成交明细筛选条件过滤全量行（条件间为 AND，空条件不生效）。"""
    return [
        row for row in rows
        if _record_matches(
            row, symbol_q=symbol_q, purpose_q=purpose_q, side_q=side_q, round_q=round_q, reason_q=reason_q
        )
    ]


def _facet_counts(
    rows: list[dict], *, symbol_q: str, purpose_q: str, side_q: str, reason_q: str = ""
) -> dict[str, dict[str, int]]:
    """成交明细分面计数：各 facet 剔除自身条件、其余条件生效。

    供前端筛选下拉展示「永久仓 (101) / T仓 (48) / ETF对冲 (0)」并禁用 0 条选项。
    ``reason`` facet 计数时 ``reason_q`` 置空剔除自身（与 purpose/side 同款）。
    复杂度 O(n)，n 为报告成交条数；仅在 trades 明细端点按请求计算，不做缓存。
    """
    purpose_counts: dict[str, int] = {}
    for row in _filter_records(rows, symbol_q=symbol_q, purpose_q="", side_q=side_q, reason_q=reason_q):
        key = str(row.get("purpose") or "").strip().upper()
        if key:
            purpose_counts[key] = purpose_counts.get(key, 0) + 1
    side_counts: dict[str, int] = {}
    for row in _filter_records(rows, symbol_q=symbol_q, purpose_q=purpose_q, side_q="", reason_q=reason_q):
        key = str(row.get("side") or "").strip().upper()
        if key:
            side_counts[key] = side_counts.get(key, 0) + 1
    reason_counts: dict[str, int] = {}
    for row in _filter_records(
        rows, symbol_q=symbol_q, purpose_q=purpose_q, side_q=side_q, reason_q=""
    ):
        key = str(row.get("reason") or "")
        if key:
            reason_counts[key] = reason_counts.get(key, 0) + 1
    return {"purpose": purpose_counts, "side": side_counts, "reason": reason_counts}


def _parse_snapshot_dt(value) -> "datetime | None":
    """把快照时间戳（datetime / ISO 串）解析为 datetime；失败返回 None。"""
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


# 实时快照新鲜度硬门槛：快照必须是「今天」且距 now ≤ 10 分钟（设计 §2.5）。
SNAPSHOT_MAX_AGE_SECONDS = 600.0


def _snapshot_quote_fresh(
    snapshot_time,
    *,
    now: "datetime | None" = None,
    max_age_seconds: float = SNAPSHOT_MAX_AGE_SECONDS,
) -> bool:
    """实时快照是否新鲜：日期 == now 当天 且 |now - 快照时间| ≤ max_age_seconds。

    纯函数（now 可注入便于单测）。非今天 / 超龄 / 无法解析 → False（不重筛、
    保留 pending、note 说明，见 NOTE_STALE_QUOTE）。
    """
    ts = _parse_snapshot_dt(snapshot_time)
    if ts is None:
        return False
    reference = now or datetime.now()
    if ts.date() != reference.date():
        return False
    return abs((reference - ts).total_seconds()) <= float(max_age_seconds)


def _rotation_data_lag(
    bar_date: str,
    *,
    store: "QuanStore | None",
    calendar: "FuyaoCalendar | None",
) -> int | None:
    """行情日线落后 ``bar_date`` 的交易日数（0 = 已到最新；None = 无法判定/无数据/异常）。

    判定优先级：fuyao 交易日历（逐日 next_trading_day 前推，最权威）→ store 本地日历
    （``trade_days(latest, bar_date)`` 内严格大于 latest 的天数）→ 无法判定返回 None
    （调用方按自然日启发式兜底）。
    """
    try:
        latest = store.latest_trade_date() if store is not None else None
    except Exception:  # noqa: BLE001 - 数据源异常按「无数据」处理
        return None
    if latest is None:
        return None
    if latest >= bar_date:
        return 0
    if calendar is not None and getattr(calendar, "enabled", False):
        try:
            current = latest
            lag = 0
            for _ in range(12):  # 防御：异常日历（返回同日/回退）不无限循环
                nxt = calendar.next_trading_day(current)
                if not nxt or str(nxt) <= str(current):
                    break
                lag += 1
                current = str(nxt)
                if current >= bar_date:
                    return lag
        except Exception:  # noqa: BLE001 - 日历异常回落下一级
            pass
    if store is not None:
        try:
            days = store.trade_days(latest, bar_date)
            if days:
                return sum(1 for day in days if str(day) > str(latest))
        except Exception:  # noqa: BLE001 - 日历异常回落启发式
            pass
    return None


# 日线陈旧容忍上限（交易日）：≤5 交易日仍可选（降级为 warning），>5 才拦。
ROTATION_DAILY_MAX_LAG_DAYS = 5
# 无交易日历时退化为自然日粗判（5 交易日 ≈ 7 自然日，覆盖周末）。
ROTATION_DAILY_MAX_LAG_CALENDAR_DAYS = 7


def _rotation_data_fresh(
    bar_date: str,
    *,
    store: "QuanStore | None",
    calendar: "FuyaoCalendar | None",
) -> bool:
    """重筛前日线新鲜度门槛（实时口径下陈旧只降级为 warning）。

    实时重筛用实时价算 chg20d 的当日部分，日线陈旧只影响基线（52 周高 / 均额 / base），
    因此把阈值从「落后 ≥2 交易日即拦」放宽为 **落后 >5 交易日才拦**；落后 1~5 个交易日
    由调用方降级为 warning（见 ``_rotation_data_lag``）。

    判定优先级：fuyao 交易日历（含未来日期，最权威）→ store 本地日历 →
    自然日启发式（覆盖周末，保守宁可多等勿误判）。``store``/``calendar`` 可注入便于单测。
    """
    lag = _rotation_data_lag(bar_date, store=store, calendar=calendar)
    if lag is not None:
        return lag <= ROTATION_DAILY_MAX_LAG_DAYS
    # 无法给出交易日滞后（无日历）：自然日粗判。数据缺失/异常也走这里 → 保守拦截。
    try:
        latest = store.latest_trade_date() if store is not None else None
        if latest is None:
            return False
        if latest >= bar_date:
            return True
        return (
            date.fromisoformat(bar_date) - date.fromisoformat(latest)
        ).days <= ROTATION_DAILY_MAX_LAG_CALENDAR_DAYS
    except Exception:  # noqa: BLE001 - 日期解析异常按「不新鲜」处理
        return False


def _daily_stale_note(
    dataset_end: str | None,
    bar_date: str,
    symbol: str,
    *,
    store: "QuanStore | None" = None,
) -> str | None:
    """绑定日线数据集陈旧告警文案（纯函数，便于单测）：落后 >2 个交易日返回文案，否则 None。

    背景：live-tick 每天会刷新日线数据集，但刷新来自本地 parquet 源——若源数据本身
    不推进（如 sh.688220 只到 12-03），刷新在跑而 ``end`` 永远停在旧日期，加仓判定
    ``_add_signal`` 用的 ``daily_history`` 因此冻结，尾盘加仓窗口每天静默落空。本函数
    把这类「刷新在跑但源数据不推进」显式暴露成告警日志。

    判定口径（复用现有能力，不自造交易日历）：
    - 优先 ``store.trade_days``：取 (dataset_end, bar_date] 内的交易日数 = 落后交易日数，
      >2 才告警（≤2 属正常未开盘/节假日滞后，不打以免刷屏）。
    - 日历无法可靠给出交易日数（store 缺失 / trade_days 返回 None，即无可用日历）时，
      退化为自然日粗判：落后 >5 个自然日才告警（5 自然日通常 ≥3 交易日，保守不误报）。
    - 不抛异常：store 异常一律回落自然日，文案生成永不打断调用方（旁路降级）。
    """
    try:
        end_text = str(dataset_end or "")[:10]
        if not end_text or end_text >= bar_date:
            return None
        trade_lag: int | None = None
        if store is not None:
            try:
                days = store.trade_days(end_text, bar_date)
            except Exception:  # noqa: BLE001 - 日历异常回落自然日
                days = None
            if days:  # 非空列表：日历覆盖该区间，滞后天数 = 区间内交易日数（不含 end 自身）
                trade_lag = sum(1 for day in days if day > end_text)
        if trade_lag is not None:
            if trade_lag <= 2:
                return None
            return (
                f"绑定日线数据集陈旧: symbol={symbol} end={end_text} "
                f"bar={bar_date} 落后{trade_lag}个交易日(阈值2) 刷新在跑但源数据未推进?"
            )
        # 自然日粗判回落（日历缺失/异常）：>5 自然日才告警，注释见函数头。
        natural_lag = (date.fromisoformat(bar_date) - date.fromisoformat(end_text)).days
        if natural_lag <= 5:
            return None
        return (
            f"绑定日线数据集陈旧: symbol={symbol} end={end_text} "
            f"bar={bar_date} 落后约{natural_lag}个自然日(无交易日历粗判,阈值5) "
            f"刷新在跑但源数据未推进?"
        )
    except Exception:  # noqa: BLE001 - 告警路径任何异常都吞掉，绝不影响撮合主流程
        return None


def create_app() -> FastAPI:
    data_dir = Path(os.environ.get("WB_DATA_DIR", str(BASE_DIR / "data")))
    upload_dir = data_dir / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    storage = SQLiteStorage(os.environ.get("WB_DB_PATH", str(data_dir / "app.db")))
    application = FastAPI(
        title="A股分层加仓做T回测与模拟交易",
        version="4.8.0",
        description="历史行情来自 quan_quant parquet 数据目录（前复权），实时快照与5分钟K线来自腾讯行情；本地撮合，不连接券商。",
    )
    application.state.storage = storage
    # 飞书群机器人通知：配置落 app_settings，环境变量可作默认 webhook / 签名密钥。
    feishu = FeishuNotifier(
        storage,
        default_webhook=os.environ.get(ENV_WEBHOOK_KEY, ""),
        default_sign_secret=os.environ.get(ENV_SIGN_SECRET_KEY, ""),
    )
    application.state.feishu = feishu
    application.state.data_dir = data_dir
    # 交易日历（同花顺 fuyao，含未来交易日）：周末/节假日不轮询的权威来源。
    application.state.fuyao_calendar = FuyaoCalendar(data_dir)

    # 行情数据源选择：
    # - 默认接入 quan_quant 的 parquet 数据目录（WB_QUAN_DATA_DIR 覆盖；空串=关闭）；
    # - quan 源只读历史数据，实时快照仍走腾讯；数据目录不可用时回落旧的 baostock/universe.db 链路。
    quan_dir = quan_data_dir()
    quan_store: QuanStore | None = None
    if quan_dir is not None:
        try:
            quan_store = QuanStore(quan_dir, cache_db=data_dir / "quan_cache.db")
        except ImportError as exc:
            raise RuntimeError(str(exc)) from exc
        except ValueError:
            quan_store = None
    application.state.quan_store = quan_store
    application.state.market_service = MarketDataService(data_dir / "cache", quan=quan_store)
    # 选股服务挂在 application.state，数据目录、行情服务与数据源由 create_app 统一注入。
    application.state.screener_service = ScreenerService(
        data_dir,
        application.state.market_service,
        store=quan_store,
        refresher=QuanRefresher(quan_store) if quan_store is not None else None,
    )

    def build_backtest_execution(params, hooks, resume_state, checkpoint):
        """按任务参数重建引擎（断点续传时同样走此工厂，保证口径一致）。

        ``params["accounts"]`` 为空 → 单账户（旧口径，job_id 即报告 id）；非空 → 逐账户各建
        一个引擎，一个作业并发跑 N 个账户，每账户一份独立报告，作业行留批次摘要。

        ``mode="manual"``：手工标的池随作业参数透传给引擎（symbols/index_gate/
        first_day_entry），并强制走线程路径 + 不建作业级选股/L1 缓存——手工模式
        不选股，缓存无意义，且避免多进程下重复加载（T1 引擎侧同样跳过 L1 指标表）。

        ``mode="random"``：随机选股——API 层已按 boards 解析出随机池（universe），
        这里把 random_pick/seed/universe 逐字透传给引擎；与手工模式一样不跑选股漏斗，
        同样强制线程路径 + 不建 ScreenCache/L1 指标槽（无缓存收益）。
        """
        mode = params.get("mode", "funnel")
        manual = mode == "manual"
        random_pick = mode == "random"
        config = resolve_config(params.get("config") or {}, params.get("fees"))
        name = params.get("name") or "回测"
        if mode not in {"funnel", "manual", "random"}:
            raise ValueError(f"不支持的回测模式: {mode}")
        # 手工标的池（API 层已规范化/去重）；漏斗模式必须为 None，保持引擎旧分支。
        symbols = [str(item) for item in (params.get("symbols") or [])] if manual else None
        index_gate = params.get("index_gate") or "auto"
        first_day_entry = bool(params.get("first_day_entry", True))
        # 随机选股种子（开关/随机池在 service 就绪后解析）：逐字透传给引擎。
        seed = params.get("random_seed") if random_pick else None
        screener = ScreenerConfig.from_dict({**(params.get("screener") or {}), "enable_fundamental_veto": False})
        service = screener_service()
        universe: list[str] | None = None
        if random_pick:
            from .symbols import resolve_random_universe  # noqa: PLC0415
            # 随机池按 boards 现场解析（与提交时同口径，断点续传也一致）。
            universe = resolve_random_universe(service.store, [
                str(item) for item in (params.get("boards") or [])
            ])
            if not universe:
                raise ValueError("所选板块在本地日线库中没有可用标的。")
        accounts = params.get("accounts") or [
            {"name": name, "initial_cash": params["initial_cash"], "pick_index": 1}
        ]
        # 各账户统一注入作业级日期区间 + 手工模式三参数 + 随机模式三参数
        # （进程级并行时子进程从 spec 取）；多账户共享按日选股缓存（仅漏斗模式）。
        account_specs = [
            {
                **account,
                "start_date": params.get("start_date"),
                "end_date": params.get("end_date"),
                "symbols": symbols,
                "index_gate": index_gate,
                "first_day_entry": first_day_entry,
                "random_pick": random_pick,
                "seed": seed,
                "universe": universe,
            }
            for account in accounts
        ]
        # 进程级并行开关：默认关闭（服务器无资源，走线程路径）。仅当数据源为 quan
        # parquet 只读源时启用——UniverseStore 是 sqlite + WAL，多子进程同时初始化会
        # 在 Windows 上锁死（DDL 跨进程争锁），而 quan 主链路是 parquet 只读，无此问题。
        # 手工/随机模式强制 0（不选股，无 L1 大表收益，且标的池小，进程启动开销不划算）。
        process_specs: list[dict] = []
        _process_workers = 0 if (manual or random_pick) else process_workers(len(account_specs))
        if _process_workers > 0 and getattr(service.store, "provider", "") == "quan_parquet":
            resume_slots = multi_states(resume_state)
            process_specs = [
                {
                    "data_dir": str(application.state.data_dir),
                    "config": config, "screener": screener,
                    "account": spec,
                    "symbols": symbols,
                    "index_gate": index_gate,
                    "first_day_entry": first_day_entry,
                    # 随机模式契约参数（随机模式不走进程路径，但保持 spec 契约一致）。
                    "random_pick": random_pick,
                    "seed": seed,
                    "universe": universe,
                    "resume_slot": (
                        resume_slots[index]
                        if resume_slots and index < len(resume_slots) else None
                    ),
                    # 进程级并行下 L1MetricsCache 无法跨进程共享（各子进程独立地址空间），
                    # 每个子进程各建一份 → 总内存约 子进程数×。把并发份数带进子进程，
                    # 让自动内存门控按 N 倍门槛判断（见 l1_metrics.resolve_l1_cache_enabled）。
                    "l1_cache_concurrency": _process_workers,
                }
                for index, spec in enumerate(account_specs)
            ]
        if process_specs:
            # 进程级并行：引擎在子进程内重建并运行，父进程不建引擎（建了也不用，
            # 反而会在父进程里白做一遍数据准备 + 一份 L1 指标表，纯浪费内存）。
            engines = []
        else:
            # 线程路径：作业级共享按日选股缓存（同交易日 L0→L4 只算一次）与 L1 向量化
            # 指标表（同源同区间只构建/驻留一份，内存不随账户数放大；5 账户不 OOM）。
            # 槽的生命周期挂在本 builder 的闭包上，作业结束引擎释放即被 GC，不跨作业泄漏。
            # 手工/随机模式不选股、不建 L1 指标表 → 显式传 None，避免白白建一份大缓存。
            screen_cache = None if (manual or random_pick) else ScreenCache()
            l1_cache_slot = None if (manual or random_pick) else L1MetricsCacheSlot()
            engines = [
                build_funnel_engine(
                    service.store, application.state.market_service, screener, config,
                    spec, getattr(application.state, "quan_store", None), screen_cache,
                    l1_cache_slot,
                    symbols=symbols,
                    index_gate=index_gate,
                    first_day_entry=first_day_entry,
                    random_pick=random_pick,
                    seed=seed,
                    universe=universe,
                )
                for spec in account_specs
            ]

        def _store_report(report, index, account):
            report.setdefault("id", str(uuid.uuid4()))
            report["name"] = account["name"]
            data_info = report.setdefault("data_info", {})
            # daily_source 由引擎按数据层自身声明（quan_data.daily_source_of）写入，
            # 这里不再用 provider 覆盖——provider 恒为 quan_parquet，ths 回测会被标错。
            data_info["universe_db"] = str(service.store.path)
            data_info["account_index"] = index
            data_info["account_name"] = account["name"]
            data_info["pick_index"] = int(account.get("pick_index") or 1)
            # 先取出耗时聚合，避免它混进 backtests.payload（压缩存储）；再落报告 + 落耗时行。
            perf_timings = data_info.pop("perf_timings", None)
            storage.save_backtest(report)
            if perf_timings:
                storage.save_perf_logs(report["id"], perf_timings)
            return report

        def on_complete(reports):
            tagged = [
                _store_report(report, index, account)
                for index, (report, account) in enumerate(zip(reports, accounts))
            ]
            if len(tagged) <= 1:
                # 单账户作业沿用旧口径：前端据 job_id 取报告，作业行不必再留摘要。
                return None
            metrics_key = ("total_return", "annualized_return", "max_drawdown",
                           "final_equity", "net_profit", "win_rate", "total_rounds")
            return {
                "batch": True,
                "name": name,
                "start_date": params.get("start_date"),
                "end_date": params.get("end_date"),
                "accounts": [
                    {
                        "id": report["id"], "index": index, "name": account["name"],
                        "initial_cash": money(account["initial_cash"]),
                        "pick_index": int(account.get("pick_index") or 1),
                        "status": report.get("status"),
                        **{key: report.get("metrics", {}).get(key) for key in metrics_key},
                    }
                    for index, (report, account) in enumerate(zip(tagged, accounts))
                ],
            }

        return Execution(engines, on_complete, process_specs=process_specs)

    backtest_jobs = BacktestJobManager(storage, build_backtest_execution)
    application.state.backtest_jobs = backtest_jobs

    def build_optimization_trial(base, config, hooks, context):
        """参数优化单 trial 工厂：复用同一套漏斗回测引擎（架构原则 1/3）。

        每个 trial 用「基线配置 + 本 trial 参数」构造一份独立的 ``StrategyConfig`` 快照，
        在独立引擎上跑完整回测；优化层不做任何交易判定，只负责调度与汇总。
        """
        screener = ScreenerConfig.from_dict({
            **(base.get("screener") or {}), "enable_fundamental_veto": False,
        })
        engine = build_optimization_engine(
            screener_service().store, application.state.market_service, screener, config,
            base, getattr(application.state, "quan_store", None),
            screen_cache=(context or {}).get("screen_cache"),
            l1_metrics_slot=(context or {}).get("l1_metrics_slot"),
            start_date=base.get("start_date"), end_date=base.get("end_date"),
        )
        engine.hooks = hooks
        return engine.run()

    optimization_jobs = OptimizationJobManager(
        storage, build_optimization_trial,
        # 作业级共享缓存：同一作业的 trial 共用一份按日选股缓存 / L1 指标表
        # （逐 trial 重建会白做一遍数据准备；生命周期随作业结束释放）。
        context_factory=lambda: {"screen_cache": ScreenCache(), "l1_metrics_slot": L1MetricsCacheSlot()},
        # 进程级并行入口（仅当 LAYERLAB_BACKTEST_PROCESS_POOL 打开时启用，默认顺序跑）。
        trial_runner=run_optimization_trial_child,
    )
    application.state.optimization_jobs = optimization_jobs
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5175", "http://127.0.0.1:5175",
            "http://localhost:5180", "http://127.0.0.1:5180",
            "http://localhost:5173", "http://127.0.0.1:5173",
        ],
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
    )

    @application.exception_handler(ValueError)
    async def value_error_handler(_, exc: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    # ------------------------------------------------------------------
    # 统一鉴权中间件：除豁免名单外，全部 /api 路由要求有效 Bearer 令牌。
    # 替代原先的 nginx HTTP Basic；豁免 /api/health（探活）与 /api/auth/login（登录本身）。
    # LAYERLAB_DISABLE_AUTH=1（单测环境）时整体跳过，避免存量用例全部 401。
    # ------------------------------------------------------------------
    AUTH_EXEMPT_PATHS = {"/api/health", "/api/auth/login"}

    @application.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if os.environ.get("LAYERLAB_DISABLE_AUTH") == "1":
            return await call_next(request)
        path = request.url.path
        if path.startswith("/api") and path not in AUTH_EXEMPT_PATHS:
            storage = request.app.state.storage
            header = request.headers.get("Authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            username = storage.get_session_username(token)
            if not username:
                return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期"})
            request.state.username = username
        return await call_next(request)

    # -- 应用级登录：登录 / 登出 / 校验 / 改密 ----------------------------
    def _bearer_token(request: Request) -> str:
        header = request.headers.get("Authorization", "")
        return header[7:].strip() if header.lower().startswith("bearer ") else ""

    @application.post("/api/auth/login")
    def auth_login(payload: LoginRequest):
        user = storage.get_user(payload.username.strip())
        if user is None or not auth.verify_password(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        expires_at = (
            auth.remember_expiry() if payload.remember_me else auth.default_expiry()
        )
        token = storage.create_session(user["username"], expires_at)
        return {"token": token, "username": user["username"], "expires_at": expires_at}

    @application.post("/api/auth/logout")
    def auth_logout(request: Request):
        storage.delete_session(_bearer_token(request))
        return {"ok": True}

    @application.get("/api/auth/me")
    def auth_me(request: Request):
        return {"username": request.state.username}

    @application.post("/api/auth/change-password")
    def auth_change_password(payload: ChangePasswordRequest, request: Request):
        username = request.state.username
        user = storage.get_user(username)
        if user is None or not auth.verify_password(payload.current_password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="当前密码错误")
        if not payload.new_password:
            raise ValueError("新密码不能为空")
        storage.change_password(username, auth.hash_password(payload.new_password))
        return {"ok": True}

    def seed_default_admin() -> None:
        """users 表为空时播种默认管理员（环境变量可覆盖用户名 / 密码）。"""
        if storage.count_users() > 0:
            return
        username = os.environ.get("LAYERLAB_ADMIN_USER", "owner")
        password = os.environ.get("LAYERLAB_ADMIN_PASSWORD", "owner123")
        storage.create_user(username, auth.hash_password(password))

    seed_default_admin()
    storage.purge_expired_sessions()

    def get_dataset(dataset_id: str):
        dataset = storage.get_dataset(dataset_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="数据集不存在")
        return dataset

    def load_dataset(dataset_id: str, expected: set[str] | None = None) -> list[Bar]:
        dataset = get_dataset(dataset_id)
        if expected and dataset.timeframe not in expected:
            raise ValueError(f"数据集{dataset.name}粒度{dataset.timeframe}不符合要求{sorted(expected)}")
        if not dataset.file_path or not Path(dataset.file_path).exists():
            raise HTTPException(status_code=410, detail="数据集CSV文件已丢失")
        return read_csv_bars(dataset.file_path, dataset.timeframe, dataset.symbol)

    def _paper_state_response(account: BrokerAccount) -> dict:
        """模拟账户主状态响应（出站瘦身）：抽走三个随时间增长的明细数组，只留条数。

        全量明细仍完整落库（``save_paper`` 落库前调用 ``to_dict(include_internal=True)``）；
        这里只在出站时抽字段——15s 轮询的账户 payload 不再随成交数量线性增长。
        明细改由 ``GET /api/paper/accounts/{id}/orders|trades|withdrawals`` 分页读取。
        """
        payload = account.to_dict()
        for field in ("orders", "trades", "withdrawals"):
            rows = payload.pop(field, [])
            payload[f"{field}_total"] = len(rows) if isinstance(rows, list) else 0
        return payload

    def save_paper(account: BrokerAccount) -> dict:
        # 落库路径不变：存储侧保留全量明细（include_internal=True），仅响应瘦身。
        internal = account.to_dict(include_internal=True)
        storage.save_paper(internal)
        return _paper_state_response(account)

    def get_paper(account_id: str) -> BrokerAccount:
        state = storage.get_paper(account_id)
        if state is None:
            raise HTTPException(status_code=404, detail="模拟账户不存在")
        return BrokerAccount.from_dict(state)

    def clear_paper_history(account_id: str) -> None:
        """清空账户的委托/成交账本与净值快照（重建同一 account_id 账户前必须先调）。

        新账户单号从 O00000001 / F00000001 重算，旧行主键 ``{account_id}:{本地单号}`` 若残留，
        ``save_paper`` 的 ``INSERT OR IGNORE`` 会静默吞掉同号新订单/新成交；轮次由成交重建，
        账本与净值删干净后轮次与回撤指标自然归零。
        """
        storage.delete_paper_equity(account_id)
        storage.delete_paper_ledger(account_id)

    def record_paper_equity(
        account: BrokerAccount, when: datetime | str, *, source: str = "live",
    ) -> None:
        """日终/收盘落一条权益快照（字段与回测 ``equity_curve`` 对齐）。

        ``when`` 是行情时间（bar.timestamp 或 ISO 字符串）：``date`` 取交易日、
        ``ts`` 取行情时间戳。同一 ``(account_id,date,ts)`` 幂等覆盖；同一天多次写入
        由 ts 区分，读取端用 ``list_paper_equity_daily`` 取当日最后一条。
        ``source`` 默认 live；``/advance`` 数据集回放同样走 live 序列（它是真实的账户
        状态推进，净值随状态落库，与 live-tick 一致），不再单独区分 replay。

        字段口径：``invested`` = 全部永久仓成本（与回测单标的 ``permanent_cost`` 同义），
        ``position_qty`` = 个股总持仓（永久+T，用于 exposure/均值），
        ``beta_value``/``beta_qty`` = ETF beta 腿当日市值/股数。
        """
        timestamp = when if isinstance(when, str) else when.isoformat(timespec="seconds")
        day = str(timestamp)[:10]
        # 闲置资金逆回购（盘后结算，模拟盘与回测共用 apply_repo_income 同一套算法）：
        # 收益加进 account.cash（随下方快照的 cash 字段落库），同时把当日净收益写入
        # 快照的 repo_income 列（v4.8.0），页面据此展示累计收益与逐日明细。
        # 按 day 去重：同一天多次日终只计提一次。``source="replay"``（/advance 缓存回放）
        # 绝不计提，避免污染真实净值。
        repo_income = 0.0
        if source != "replay" and account.repo_accrued_date != day \
                and bool(getattr(account.config, "idle_cash_repo_enabled", False)):
            # 计提当日闲置资金逆回购收益（盘后结算，进 cash）。按 repo_accrued_date 去重：
            # 同一天多次日终只结算一次（收盘快照幂等覆盖，但现金计提不能重复）。
            # ``source="replay"``（/advance 缓存回放）绝不计提，避免污染真实净值。
            # 该字段随账户落库（include_internal），进程重启后同样去重。
            repo_income, _idle = apply_repo_income(account, account.config, day)
            account.repo_accrued_date = day
            storage.save_paper(account.to_dict(include_internal=True))
        elif source != "replay" and account.repo_accrued_date == day:
            # 同日重复日终（已计提）：不再进 cash，但快照沿用当日已落库的 repo_income，
            # 保证逐日口径（取当日最后一条）与「当日合计」一致——否则当日最后一次快照
            # 会把当天收益显示成 0，轮次分腿（repo_in_round）也会漏算。
            previous = storage.list_paper_equity(account.id, start=day, end=day)
            repo_income = float(previous[-1].get("repo_income") or 0.0) if previous else 0.0
        positions = list(account.positions.values())
        storage.save_paper_equity(account.id, {
            "date": day,
            "ts": str(timestamp),
            "equity": account.equity,
            "cash": account.cash,
            "market_value": account.market_value,
            "beta_value": account.beta_market_value,
            "invested": account.permanent_cost,
            "position_qty": sum(position.total_qty for position in positions),
            "beta_qty": sum(position.beta_qty for position in positions),
            "repo_income": repo_income,
        }, source=source)

    def load_fee_config() -> FeeConfig:
        raw = storage.get_setting(FEE_SETTING_KEY)
        if not raw:
            return FeeConfig()
        try:
            return FeeConfig.from_dict(json.loads(raw))
        except (ValueError, TypeError):
            return FeeConfig()

    def save_fee_config(fees: FeeConfig) -> None:
        storage.set_setting(FEE_SETTING_KEY, json.dumps(fees.to_dict(), ensure_ascii=False))
        storage.set_setting(FEE_SETTING_KEY + "_at", utc_now())

    def load_backtest_draft() -> dict | None:
        raw = storage.get_setting(BACKTEST_DRAFT_SETTING_KEY)
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def backtest_draft_response() -> dict:
        return {
            "draft": load_backtest_draft(),
            "updated_at": storage.get_setting(BACKTEST_DRAFT_SETTING_KEY + "_at"),
        }

    def fee_response(fees: FeeConfig) -> dict:
        return {
            "version": FEE_CONFIG_VERSION,
            "fees": fees.to_dict(),
            "defaults": FeeConfig().to_dict(),
            "strategy_patch": fees.to_strategy_patch(),
            "note": "费率按万分之输入，分项相加；最低佣金仅适用于佣金项。",
            "updated_at": storage.get_setting(FEE_SETTING_KEY + "_at"),
        }

    def merge_fees(raw_fees: dict | None) -> FeeConfig:
        """以全局配置为基准做局部覆盖；未提供的项不会被系统默认值悄悄替换。"""
        merged = load_fee_config().to_dict()
        if raw_fees:
            merged.update(raw_fees)
        return FeeConfig.from_dict(merged)

    def resolve_config(raw_config: dict | None, raw_fees: dict | None) -> StrategyConfig:
        """全局费用配置打底 → 本次请求 fees 覆盖 → 显式 config 字段最高优先级。"""
        return build_strategy_config(load_fee_config(), raw_fees, raw_config)

    def standard_symbol(raw: str) -> str:
        try:
            return normalize_symbol(raw).standard
        except ValueError:
            # 单元测试和本地合成数据使用 SYNTH001 等非真实代码；保留原样。
            return raw.strip().upper()

    def screener_service() -> ScreenerService:
        """选股服务句柄；测试可直接替换 application.state.screener_service。"""
        return application.state.screener_service

    def normalize_rotation_pool(raw_pool: list[dict]) -> list[dict]:
        pool: list[dict] = []
        for position, item in enumerate(raw_pool or []):
            if not isinstance(item, dict):
                raise ValueError(f"轮动池第 {position} 项不是对象")
            raw_symbol = item.get("symbol") or item.get("code")
            if not raw_symbol:
                raise ValueError(f"轮动池第 {position} 项缺少 symbol")
            entry = dict(item)
            entry["symbol"] = standard_symbol(str(raw_symbol))
            entry.setdefault("name", "")
            entry.setdefault("chg20d", None)
            entry.setdefault("board", "")
            pool.append(entry)
        return pool

    def ensure_daily_dataset(symbol: str) -> str | None:
        """换票后保证新标的有可回放的日线数据集，返回 dataset_id。"""
        for dataset in storage.list_datasets():
            if (
                dataset.timeframe == "daily" and dataset.symbol == symbol
                and dataset.file_path and Path(dataset.file_path).exists()
            ):
                return dataset.id
        try:
            bundle = application.state.market_service.fetch_history_bundle(
                symbol, include_intraday=False,
            )
        except (requests.RequestException, ValueError):
            return None
        if not bundle.get("daily"):
            return None
        for key in ("daily", "index"):
            dataset = bundle.get(key)
            if dataset is not None:
                storage.save_dataset(dataset)
        return bundle["daily"].id

    def rotation_screener_config(account: BrokerAccount) -> ScreenerConfig | None:
        """账户轮动配置 → 本轮重筛配置；旧账户/脏配置回落到默认配置。"""
        try:
            return ScreenerConfig.from_dict(account.rotation_config)
        except (ValueError, TypeError):
            return None

    def maybe_advance_rotation(
        account: BrokerAccount, bar: Bar, *, now: datetime | None = None,
    ) -> dict | None:
        """live-tick 轮动接线：清仓后重新运行五层选股，取当时第一名。

        只有「刚结束一轮」（apply_bar 里清仓归零时置 rotation_pending_advance）
        且空仓、tick 的正好是当前轮动标的时处理，每个交易日最多重筛一次。
        重筛前依次过三道闸（实时重筛设计 §2.5/§2.6）：
        1. 止损当日不重入（``block_same_day_stop_reentry``）——当日止损/强平的同标的
           不重筛、保留 pending，次日正常重筛；
        2. 日线新鲜度（落后 >5 交易日才拦，≤5 降级为 warning）；
        3. 实时快照新鲜度（当日 tick 的快照必须是今天且 ≤10 分钟）——过期则不重筛、
           保留 pending、note=NOTE_STALE_QUOTE，快照刷新后当日可重试。
        ``now`` 可注入便于单测（默认 ``datetime.now()``）。
        """
        if not (account.auto_strategy and account.rotation_enabled):
            return None
        if not account.rotation_pending_advance:
            return None
        # §6.1 口径统一：清仓当日不重筛、次日 15:00 收盘后用最新已收盘日线重筛
        # （门禁在 rotation.should_rescreen，与回测 backtest.py:3205 一致）。
        config = rotation_screener_config(account)
        is_close = is_daily_close_bar(bar)
        reference_now = now or datetime.now()
        # 重筛口径由配置开关控制（PR1：include_realtime=False → True）。
        realtime_enabled = bool(account.config.realtime_rescreen)
        # 预检闸门只在「今天的 tick」启用（历史日期 tick 由测试/补跑构造，不按墙钟误判；
        # 真正的硬门槛是 runner 之后的 accept 复核，见下）。
        tick_is_today = bar.date == reference_now.date().isoformat()
        daily_lag: int | None = None

        # A：闸门——只在真正会触发重筛（should_rescreen 成立）时检查。
        if should_rescreen(account, today=bar.date, current_symbol=bar.symbol, is_close=is_close):
            # PR3 止损当日不重入：同一标的当日止损/时间止损平仓后不重筛回来（次日允许）。
            if blocked_by_stop_reentry(
                account, today=bar.date, current_symbol=bar.symbol,
                enabled=bool(account.config.block_same_day_stop_reentry),
            ):
                account.rotation_waiting = True
                account.rotation_note = NOTE_BLOCKED_STOP_REENTRY
                return {
                    "rescreened": False, "advanced": False, "waiting": True,
                    "blocked": "same_day_stop_reentry",
                    "symbol": _current_symbol(account), "run_id": None,
                    "note": account.rotation_note,
                }
            store = screener_service().store
            daily_lag = _rotation_data_lag(
                bar.date,
                store=store,
                calendar=application.state.fuyao_calendar,
            )
            if not _rotation_data_fresh(
                bar.date,
                store=store,
                calendar=application.state.fuyao_calendar,
            ):
                latest = None
                try:
                    latest = store.latest_trade_date()
                except Exception:  # noqa: BLE001 - 仅用于提示，失败不阻塞
                    pass
                account.rotation_waiting = True
                account.rotation_note = NOTE_STALE_DATA.format(latest=latest, as_of=bar.date)
                return {
                    "rescreened": False, "advanced": False, "waiting": True,
                    "stale": True, "data_latest": latest, "as_of": bar.date,
                    "symbol": _current_symbol(account), "run_id": None,
                    "note": account.rotation_note,
                }
            # 实时快照新鲜度硬门槛：当日 tick 的快照必须今天且 ≤10 分钟，否则不重筛
            # （快照过期时用旧价重筛会选出错的票；保留 pending 等下一次刷新）。
            if realtime_enabled and tick_is_today and not _snapshot_quote_fresh(bar.timestamp, now=reference_now):
                account.rotation_waiting = True
                account.rotation_note = NOTE_STALE_QUOTE.format(
                    time=bar.timestamp.strftime("%H:%M")
                )
                return {
                    "rescreened": False, "advanced": False, "waiting": True,
                    "stale_quote": True, "snapshot_time": bar.timestamp.isoformat(timespec="seconds"),
                    "symbol": _current_symbol(account), "run_id": None,
                    "note": account.rotation_note,
                }

        # 日线陈旧降级为 warning：落后 1~5 个交易日仍可选（实时价补当日部分），
        # 写进本次 run 的 warnings 便于复盘，并打一条日志。
        stale_warning: str | None = None
        if daily_lag is not None and daily_lag > 1:
            stale_warning = (
                f"日线数据落后 {daily_lag} 个交易日（≤{ROTATION_DAILY_MAX_LAG_DAYS} 仍可选），"
                "已用实时快照补当日部分"
            )
            print(f"[rotation-stale] {account.id[:8]}: {stale_warning}")

        def runner() -> dict:
            # 重筛口径：实时重筛开启时叠加腾讯快照 + 实时重判 L1（PR1/PR2）；
            # 关闭时回退旧行为（纯 T-1 日线）。结果落库供历史回看。
            result = screener_service().run(
                config=config,
                include_realtime=realtime_enabled,
                snapshot_time=bar.timestamp if realtime_enabled else None,
                l3_intraday_mode=account.config.l3_intraday_mode,
            )
            payload = result.to_dict()
            if stale_warning:
                payload.setdefault("warnings", []).insert(0, stale_warning)
            storage.save_screener_run(payload)
            return payload

        def accept(run: dict) -> str | None:
            """快照新鲜度复核：本次 run 实际用的快照若已过期 → 不采用（保留 pending）。"""
            if not realtime_enabled:
                return None
            info = run.get("data_info") if isinstance(run.get("data_info"), dict) else {}
            if not info.get("realtime"):
                return None  # 快照失败已回落日线口径（runner 已带 warning），不拦
            snapshot_raw = info.get("snapshot_time")
            if snapshot_raw and _snapshot_quote_fresh(snapshot_raw, now=reference_now):
                return None
            parsed = _parse_snapshot_dt(snapshot_raw)
            label = parsed.strftime("%H:%M") if parsed is not None else bar.timestamp.strftime("%H:%M")
            return NOTE_STALE_QUOTE.format(time=label)

        event = rescreen_and_advance(
            account, runner, today=bar.date, current_symbol=bar.symbol, is_close=is_close,
            accept=accept,
        )
        if event and event.get("advanced"):
            dataset_id = ensure_daily_dataset(event["symbol"])
            if dataset_id and dataset_id != account.dataset_id:
                account.dataset_id = dataset_id
                account.cursor = 0
        return event

    def apply_bar(
        account: BrokerAccount, bar: Bar, daily_history: list[Bar] | None = None,
        index_history: list[Bar] | None = None, recent_bars: list[Bar] | None = None,
        daily_close: bool = False, execution_bar: Bar | None = None,
        signal_bar: Bar | None = None, detect_intraday: bool = True,
        source: str = "live", notify: bool = True,
    ) -> None:
        """推进一根行情。

        live-tick 路径把「最近一根已收盘 5 分钟 bar」作为 ``signal_bar`` 交给策略，
        快照 ``bar`` 只负责撮合与日终信号；``detect_intraday=False`` 时（当日还没有
        已收盘 5 分钟 bar）跳过盘中检测，避免用未完成 bar 反复计数。

        ``daily_close=True`` 的日终分支会额外落一条净值快照；``source`` 默认 live，
        /advance 数据集回放同样写 live 序列（与 live-tick 一致）。

        每笔成交（买入/卖出）都会推一条飞书卡片；``notify=False`` 时跳过
        （/advance 数据集回放会一次推进多根 bar，推送只会刷群）。
        """
        strategy: LayeredTStrategy | None = None
        is_new_day = account.current_date != bar.date
        if account.auto_strategy:
            strategy = LayeredTStrategy(account.config)
            strategy.load_state(account.strategy_state)
            repair_note = ensure_round_state(strategy, account, daily_history or [])
            if repair_note:
                # 提示/告警打到应用日志（docker logs 可见）；已修复版本 tick 内 save_paper 持久化。
                print(f"[strategy-state] {account.id[:8]}: {repair_note}")
            if is_new_day:
                strategy.start_day(bar.timeframe != "daily")

        account.new_day(bar.date)
        # 本根行情开始前已挂委托数：策略/手工单在本根新增的委托 = 信号，成交卡片单独推。
        orders_before = len(account.orders)
        fills = account.process_bar(execution_bar or bar, modes={"NEXT_BAR", "NEXT_OPEN"})
        # 每笔买卖成交各推一条飞书卡片（旁路：通知失败只打日志，不影响撮合）。
        feishu.notify_fills(account, fills, notify=notify)
        account.mark(bar.symbol, bar.close)
        position = account.position(bar.symbol)

        if strategy is not None:
            session_index = max(0, len([item for item in (daily_history or []) if item.date <= bar.date]) - 1)
            for fill in fills:
                strategy.on_fill(fill, session_index)
            if position.total_qty == 0 and strategy.liquidating:
                # 实时重筛「止损当日不重入」数据源：轮次归零时 close_reason 仍有效，
                # 必须在 reset_round（会清空 close_reason）之前落账户四字段。
                exit_reason = str(getattr(strategy, "close_reason", "") or "")
                account.last_exit_symbol = bar.symbol
                account.last_exit_date = bar.date
                account.last_exit_reason = exit_reason
                account.last_exit_kind = classify_exit_kind(exit_reason)
                strategy.reset_round(account)
                account.last_daily_signal_date = None
                # 一轮刚结束：次日收盘重筛（§6.1），当日不重筛、不挂旧标的单。
                account.rotation_pending_advance = True
                account.rotation_pending_date = bar.date
            elif (
                position.total_qty == 0 and account.sequence_index != 0
                and not strategy.liquidating
                and not any(o.status in {"PENDING", "PARTIALLY_FILLED"} for o in account.orders)
            ):
                # 兜底：持仓已平但清仓标志（liquidating）未置位的路径（尾盘轧平/手动卖/
                # 外部清仓等），会让 reset_round 永不触发，sequence_index 卡死在中间值，
                # on_daily 的首仓条件（total_qty==0 AND sequence_index==0）永不满足，
                # 账户再也建不起仓。这里在「确认空仓 + 无在途委托」时强制收尾一轮，
                # 让序列归零、账户恢复建仓能力。不等 liquidating 是因为它可能永不到来。
                # 该分支没有 close_reason（手动平仓/外部清仓）→ kind=other → 不拦当日重入。
                account.last_exit_symbol = bar.symbol
                account.last_exit_date = bar.date
                account.last_exit_reason = ""
                account.last_exit_kind = classify_exit_kind("")
                strategy.reset_round(account)
                account.last_daily_signal_date = None
                account.rotation_pending_advance = True
                account.rotation_pending_date = bar.date

            if bar.timeframe != "daily" and detect_intraday:
                previous_daily = [item for item in (daily_history or []) if item.date < bar.date]
                detection_bar = signal_bar or bar
                recent = list(recent_bars or [])
                if not recent or recent[-1].timestamp != detection_bar.timestamp:
                    recent.append(detection_bar)
                # 做T准入的当日换手率/盘口必须来自实时快照：``bar`` 是腾讯快照（带 turnover_rate/
                # bid/ask），而 detection_bar 是已收盘 5 分钟 bar（腾讯只把快照挂在最后一根
                # 未完成 bar 上，且那根会被 recent_bars 的 timestamp 过滤丢掉）。不传下去
                # _t_eligible 的换手/盘口恒缺失 → 做T准入恒 False（40f24d6 加了 live_* 入参
                # 但当时漏接了本调用点）。
                intraday_requests = strategy.on_intraday(
                    previous_daily, recent, detection_bar, account,
                    index_history=index_history, session_index=session_index,
                    live_turnover=bar.turnover_rate, live_bid=bar.bid,
                    live_ask=bar.ask,
                )
                for request in intraday_requests:
                    if request.quantity > 0:
                        account.submit_split(request, bar.timestamp)

            if daily_close:
                daily_close_history = [item for item in (daily_history or []) if item.date <= bar.date]
                if daily_close_history and daily_close_history[-1].date != bar.date and bar.timeframe != "daily":
                    daily_close_history.append(Bar(
                        timestamp=bar.timestamp, symbol=bar.symbol, open=bar.open, high=bar.high,
                        low=bar.low, close=bar.close, volume=bar.volume, amount=bar.amount,
                        timeframe="daily", turnover_rate=bar.turnover_rate, prev_close=bar.prev_close,
                    ))
                if daily_close_history and account.last_daily_signal_date != bar.date:
                    # §6.1：等待次日收盘重筛期间，禁止 on_daily 给刚清仓的旧标的挂
                    # NEXT_OPEN 首仓单（否则次日开盘又买回旧票，重筛形同虚设）。
                    if not (account.rotation_pending_advance and account.rotation_pending_date):
                        index_close_history = [
                            item for item in (index_history or []) if item.date <= bar.date
                        ]
                        daily_requests = strategy.on_daily(
                            daily_close_history, index_close_history, account, session_index,
                            bar.timeframe != "daily",
                        )
                        for request in daily_requests:
                            if request.quantity > 0:
                                account.submit_split(request, bar.timestamp)
                    account.last_daily_signal_date = bar.date
            if daily_close:
                # 日终净值快照：策略信号已出、委托已挂（尚未成交，不改权益），
                # 记录的是当日收盘后的账户状态。
                record_paper_equity(account, bar.timestamp, source=source)
            account.strategy_state = strategy.state_dict()
            account.armed_state = "ARMED" if strategy.armed else ("EXIT" if strategy.liquidating else "OFF")
            # 本根新挂的委托（策略信号）：每条推一张「拟买入/拟卖出」，成交后另有确认卡片。
            feishu.notify_orders(account, account.orders[orders_before:], notify=notify)
            return

        if position.permanent_cost > 0:
            permanent_return = (
                position.permanent_qty * bar.close - position.permanent_cost
            ) / position.permanent_cost
            if permanent_return >= account.config.price_armed:
                account.armed_state = "ARMED"
            elif permanent_return < account.config.price_disarm:
                account.armed_state = "OFF"
        if daily_close:
            record_paper_equity(account, bar.timestamp, source=source)
        feishu.notify_orders(account, account.orders[orders_before:], notify=notify)

    # ------------------------------------------------------------------
    # 后端定时驱动：live-tick 由进程内调度器推进，不再依赖前端定时器
    # ------------------------------------------------------------------
    SCHEDULER_INTERVAL_SECONDS = REALTIME_INTERVAL_SECONDS
    scheduler_enabled = os.environ.get("WB_SCHEDULER", "1") != "0"
    scheduler_state: dict = {
        "enabled": scheduler_enabled,
        "running": False,
        "interval_seconds": SCHEDULER_INTERVAL_SECONDS,
        "last_slot": None,
        "last_tick_at": None,
        "last_error": None,
        "ticks": 0,
        "failures": 0,
        "last_result": {},
    }
    scheduler_stop = threading.Event()
    tick_lock = threading.Lock()
    daily_refresh_marks: dict[str, str] = {}
    # 日线数据集陈旧告警节流：同一 symbol 同一天只打一次 [daily-stale] 日志。
    daily_stale_marks: dict[str, str] = {}

    def is_trading_session(moment: datetime) -> bool:
        if moment.weekday() >= 5:
            return False
        clock = moment.hour * 60 + moment.minute
        return (9 * 60 + 30) <= clock <= (11 * 60 + 30) or (13 * 60) <= clock <= (15 * 60)

    def trading_day_info(today_text: str | None = None) -> dict:
        """今天是否交易日 + 下一个交易日：quan 交易日历优先，其次行情探测，最后工作日回落。

        quan 的 trade_calendar 只记录「开市日」且通常滞后到上一交易日，覆盖不到今天；
        节假日当天它无法判定。因此日历未覆盖今天时，在 09:35 之后用一笔实时快照探测：
        快照日期 == 今天 → 今天开市；快照仍是上一交易日 → 今天休市（节假日）。
        探测结果按天缓存，每天最多一次。
        """
        today_text = today_text or date.today().isoformat()
        is_today = today_text == date.today().isoformat()
        # 1) fuyao 交易日历（含未来日期，能提前识别长假）——最权威，优先。
        provider = application.state.fuyao_calendar
        if provider is not None and provider.enabled:
            opened = provider.is_trading_day(today_text)
            if opened is not None:
                return {
                    "today": today_text, "is_trading_day": opened,
                    "next_trading_day": provider.next_trading_day(today_text),
                    "source": "fuyao_calendar",
                }
        # 2) 本地 quan 日历：覆盖当天时以 is_open 为准。
        store = application.state.quan_store
        if store is not None:
            try:
                span = store.calendar_span()
                if span is not None and span[0] <= today_text <= span[1]:
                    open_today = bool(store.trade_days(today_text, today_text))
                    horizon = (date.fromisoformat(today_text) + timedelta(days=31)).isoformat()
                    future = store.trade_days(today_text, horizon) or []
                    next_day = next((day for day in future if day > today_text), None)
                    return {
                        "today": today_text, "is_trading_day": open_today,
                        "next_trading_day": next_day, "source": "quan_calendar",
                    }
            except Exception:  # noqa: BLE001 - 日历异常回落工作日
                pass

        cursor = date.fromisoformat(today_text)
        if is_today and cursor.weekday() < 5 and probe_trading_day_enabled():
            probed = probe_trading_day(today_text)
            if probed is not None:
                # 行情探测无法预知未来节假日，下一个候选先给「下一个工作日」；
                # 到那天若仍是节假日，会再次被探测判为休市。
                return {
                    "today": today_text, "is_trading_day": probed,
                    "next_trading_day": _next_weekday(today_text), "source": "quote_probe",
                }

        nxt = date.fromisoformat(today_text) + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return {
            "today": today_text, "is_trading_day": cursor.weekday() < 5,
            "next_trading_day": nxt.isoformat(), "source": "weekday_fallback",
        }

    probe_enabled = os.environ.get("WB_TRADING_PROBE", "1") != "0"
    day_probe_cache: dict[str, bool] = {}

    def probe_trading_day_enabled() -> bool:
        return bool(probe_enabled)

    def _next_weekday(today_text: str) -> str:
        nxt = date.fromisoformat(today_text) + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt.isoformat()

    def probe_trading_day(today_text: str) -> bool | None:
        """用一笔实时快照判断今天是否开市；09:35 前行情仍是上一交易日，不做判断。

        返回 None 表示无法判断（未到探测时间/网络失败），调用方回落工作日启发式。
        """
        now = datetime.now()
        if (now.hour * 60 + now.minute) < (9 * 60 + 35):
            return None
        cached = day_probe_cache.get(today_text)
        if cached is not None:
            return cached
        try:
            _, bar = application.state.market_service.fetch_quote("000001")
        except Exception:  # noqa: BLE001 - 探测失败不能误伤交易日
            return None
        opened = bar.date == today_text
        day_probe_cache.clear()
        day_probe_cache[today_text] = opened
        return opened

    def _rotation_target(account: BrokerAccount) -> str | None:
        """轮动当前目标标的（已选出、可能尚未建仓）；无目标返回 None。"""
        if not account.rotation_enabled:
            return None
        index = int(account.rotation_index)
        if 0 <= index < len(account.rotation_pool):
            return str(account.rotation_pool[index].get("symbol") or "") or None
        return None

    def _beta_last_exit_date(account: BrokerAccount) -> str | None:
        """最近一次 ETF 清仓日：取 BETA 账本卖出成交日期的最大值。

        beta 持仓清空后才会进入再入场分支，因此「最近一笔 BETA 卖出」就是最近
        一次清仓（ETF 只做整仓进出，不会在空仓状态下卖出）。
        """
        dates = [
            str(fill.timestamp)[:10] for fill in account.trades
            if fill.purpose == "BETA" and fill.side == "SELL"
        ]
        return max(dates) if dates else None

    def _beta_cooldown_ready(account: BrokerAccount, today: str) -> bool:
        """清仓后冷却（交易日）：日历不可用时放行，避免因数据缺失永久空仓。"""
        cooldown = int(account.config.etf_reentry_cooldown_days or 0)
        exit_date = _beta_last_exit_date(account)
        if cooldown <= 0 or not exit_date:
            return True
        quan = application.state.quan_store
        trade_days = None
        if quan is not None:
            try:
                trade_days = quan.trade_days(exit_date, today)
            except Exception:  # noqa: BLE001 - 日历异常按「已满足冷却」降级
                trade_days = None
        return reentry_cooldown_ready(exit_date, today, cooldown, trade_days)

    def apply_beta_bar(
        account: BrokerAccount, bar: Bar, index_history: list[Bar] | None = None,
    ) -> None:
        """ETF beta 腿的模拟盘 tick：撮合 → 标记 → 出场/换股 → 空仓入场。

        与回测共用 beta_sleeve 的判定（架构原则 1）；差别只在行情来源：
        回测读本地 ETF 日线，模拟盘用腾讯快照，指数趋势用本地指数日线。
        """
        account.new_day(bar.date)
        account.process_bar(bar, modes={"NEXT_BAR", "NEXT_OPEN"})
        account.mark(bar.symbol, bar.close)
        if is_daily_close_bar(bar):
            # beta 腿日终快照（与个股 apply_bar 的日终钩子同口径）：先 tick ETF 再 tick
            # 个股时，后一条（同日更晚 ts 或覆盖同 ts）会带上完整账户状态。
            record_paper_equity(account, bar.timestamp)
        if not account.config.etf_beta_enabled:
            return
        config = account.config
        position = account.position(bar.symbol)
        series = list(index_history or [])
        target = _rotation_target(account)
        if position.beta_qty > 0:
            entry_cost = position.beta_cost / position.beta_qty
            reason = exit_reason(
                series, entry_cost, bar.close,
                exit_ma_days=config.etf_exit_ma_days,
                hard_stop_pct=config.etf_hard_stop_pct,
            )
            if reason is None and not config.etf_beta_coexist \
                and (account.has_stock_position or target):
                # 个股与 ETF 不允许同时持有（互斥模式）：一旦选出个股，ETF 先清仓。
                reason = "选到个股换仓"
            pending = any(
                order.symbol == bar.symbol and order.purpose == "BETA" and order.side == "SELL"
                and order.status in {"PENDING", "PARTIALLY_FILLED"}
                for order in account.orders
            )
            if reason and not pending:
                account.submit_split(OrderRequest(
                    symbol=bar.symbol, side="SELL", quantity=position.beta_qty,
                    execution_mode="NEXT_BAR", purpose="BETA", reason=reason,
                ), bar.timestamp)
            # 持仓期再平衡补仓（默认关）：趋势仍成立、无出场信号/在途卖单/在途个股买单时，
            # 用可用现金把敞口补回目标（只补不减、不卖个股）。
            if (
                reason is None
                and not pending
                and config.etf_rebalance_enabled
                and entry_allowed(
                    series, config.etf_entry_ma_days, config.etf_exit_ma_days,
                    max_deviation=config.etf_entry_max_deviation,
                    require_exit_ma=config.etf_entry_require_exit_ma,
                )
                and not any(
                    order.purpose != "BETA" and order.side == "BUY"
                    and order.status in {"PENDING", "PARTIALLY_FILLED"}
                    for order in account.orders
                )
            ):
                rules = rules_for(bar.symbol)
                current_beta = sum(
                    p.beta_qty * p.last_price
                    for p in account.positions.values() if p.beta_qty > 0
                )
                qty = rebalance_buy_quantity(
                    account.equity, config.etf_position_pct, current_beta, bar.close,
                    tolerance_pct=config.etf_rebalance_tolerance_pct,
                    available_cash=account.available_cash,
                    min_qty=rules.min_qty, step=rules.step,
                )
                pending_buy = any(
                    order.symbol == bar.symbol and order.purpose == "BETA" and order.side == "BUY"
                    and order.status in {"PENDING", "PARTIALLY_FILLED"}
                    for order in account.orders
                )
                if qty > 0 and not pending_buy:
                    account.submit_split(OrderRequest(
                        symbol=bar.symbol, side="BUY", quantity=qty,
                        execution_mode="NEXT_BAR", purpose="BETA",
                        reason="持仓再平衡补足 ETF 仓位",
                    ), bar.timestamp)
            return
        if not config.etf_beta_coexist and (account.has_stock_position or target):
            return
        pending_buy = any(
            order.symbol == bar.symbol and order.purpose == "BETA" and order.side == "BUY"
            and order.status in {"PENDING", "PARTIALLY_FILLED"}
            for order in account.orders
        )
        if pending_buy or not _beta_cooldown_ready(account, bar.date):
            return
        if not entry_allowed(
            series, config.etf_entry_ma_days, config.etf_exit_ma_days,
            max_deviation=config.etf_entry_max_deviation,
            require_exit_ma=config.etf_entry_require_exit_ma,
        ):
            return
        rules = rules_for(bar.symbol)
        equity = account.equity
        # 并存模式：个股与 ETF 分摊同一笔现金，以可用现金（留 0.2% 费用缓冲）封顶。
        if config.etf_beta_coexist:
            equity = min(equity, account.available_cash / 1.002)
        quantity = target_quantity(
            equity, config.etf_position_pct, bar.close,
            min_qty=rules.min_qty, step=rules.step,
        )
        if quantity <= 0:
            return
        account.submit_split(OrderRequest(
            symbol=bar.symbol, side="BUY", quantity=quantity,
            execution_mode="NEXT_BAR", purpose="BETA",
            reason="指数趋势向上，空仓建 beta 腿",
        ), bar.timestamp)

    def scheduled_symbol(account: BrokerAccount) -> str | None:
        """定时器选标的：轮动当前标的优先，其次账户绑定的日线数据集，最后 beta 腿 ETF。

        注意 ETF 在 scheduler_run_once 里已经单独先 tick 一次；这里把数据集标的放在
        ETF 之前，保证「自动策略 + 绑定日线数据集」的单标的账户在默认开启 beta 腿后
        仍会推进个股（ETF 持有时由 perform_live_tick 的互斥守卫挡住个股，不会双持）。
        """
        if account.rotation_enabled:
            index = int(account.rotation_index)
            if 0 <= index < len(account.rotation_pool):
                symbol = str(account.rotation_pool[index].get("symbol") or "")
                if symbol:
                    return symbol
        if account.dataset_id:
            dataset = storage.get_dataset(account.dataset_id)
            if dataset is not None and dataset.symbol:
                return dataset.symbol
        if account.config.etf_beta_enabled:
            return account.config.etf_symbol
        return None

    def _beta_qty(account: BrokerAccount) -> int:
        position = account.positions.get(account.config.etf_symbol)
        return position.beta_qty if position else 0

    def _beta_index_history() -> list[Bar]:
        """ETF beta 腿的趋势序列：创业板指日线（本地 quan 缓存，收盘后含当日）。"""
        quan = application.state.quan_store
        if quan is None:
            return []
        try:
            return quan.load_index("sz.399006", max_rows=320)
        except Exception:  # noqa: BLE001 - 数据缺失时按「不建仓」降级，不影响个股 tick
            return []

    def perform_live_tick(
        account: BrokerAccount, raw_symbol: str, *, require_today: bool = False,
    ) -> BrokerAccount | None:
        """拉一次实时快照并推进账户；手动 live-tick 与后端定时器共用同一实现。

        ``require_today=True`` 时若快照不属于当天（休市/节假日）直接返回 None，不做任何推进。
        """
        symbol_info = normalize_symbol(raw_symbol)
        # 用标准代码（sz.159915）取行情：ETF 纯 6 位代码以 1 开头，无法自动判交易所。
        _, bar = application.state.market_service.fetch_quote(symbol_info.standard)
        if require_today and bar.date != date.today().isoformat():
            # 休市/节假日腾讯返回的是上一交易日快照，定时器不能把它当新交易日推进。
            return None
        # ETF beta 腿：独立 tick，不参与个股策略/轮动状态机。
        if (
            account.config.etf_beta_enabled
            and symbol_info.standard == account.config.etf_symbol
        ):
            apply_beta_bar(account, bar, index_history=_beta_index_history())
            save_paper(account)
            return account
        # 个股与 ETF 互斥：ETF 没清完之前不推进个股，避免同一账户同时持有两者。
        # 并存模式（etf_beta_coexist）下个股与 ETF 可同持，不挡个股推进。
        if (
            account.config.etf_beta_enabled and not account.config.etf_beta_coexist
            and _beta_qty(account) > 0
        ):
            return None

        daily_history: list[Bar] = []
        index_history: list[Bar] = []
        recent_bars: list[Bar] = []
        if account.auto_strategy:
            symbol = symbol_info.standard
            registered = storage.list_datasets()
            daily_dataset = next(
                (item for item in registered if is_daily_dataset(item, symbol)), None
            )
            index_dataset = next((
                item for item in registered
                if item.timeframe == "daily" and item.symbol in {"sh.000688", "sz.399006"}
            ), None)
            # 日线数据集落后于当日 → 每个标的每天最多刷新一次。
            # session_index（加仓「间隔≥1交易日」判定）取自日线数据集长度，不刷新会永久冻结。
            if (
                daily_dataset is not None
                and str(daily_dataset.end)[:10] < bar.date
                and daily_refresh_marks.get(symbol) != bar.date
            ):
                daily_refresh_marks[symbol] = bar.date
                try:
                    bundle = application.state.market_service.fetch_history_bundle(
                        raw_symbol, include_intraday=False,
                    )
                    for key in ("daily", "index"):
                        dataset = bundle.get(key)
                        if dataset is not None:
                            storage.save_dataset(dataset)
                    new_daily = bundle.get("daily")
                    if new_daily is not None:
                        daily_dataset = new_daily
                        # 账户已绑定数据集时，把指针挪到新数据集并落库：否则指针永远停在
                        # 旧 CSV，每天重复拉取+堆积孤儿数据集，且容器重启后第一次 tick 仍
                        # 用旧日线算 previous_three_low/previous_five_volume 等历史指标。
                        # 仅在「本已绑定」时前进——未绑定（None，如轮动待换票）保持 None，
                        # 由换票流程负责绑定，不在此越界赋值。
                        if account.dataset_id and account.dataset_id != new_daily.id:
                            account.dataset_id = new_daily.id
                            save_paper(account)
                    index_dataset = bundle.get("index") or index_dataset
                except (requests.RequestException, ValueError):
                    pass  # 刷新失败保持旧数据集，次日再试
            # 日线数据集陈旧告警（旁路降级）：数据集 end 落后 bar.date 超过 2 个交易日时
            # 打一条 [daily-stale] 日志。线上事故——本地 parquet 源里 sh.688220 只到 12-03，
            # 每天刷新虽跑但内容永远停在 12-03，加仓判定用的 daily_history 冻结，尾盘加仓
            # 每天静默落空。本告警把这类「刷新在跑但源数据不推进」显式暴露出来。
            # 硬约束：只打日志，绝不抛异常 / 绝不影响撮合主流程；同 symbol 同天只打一次。
            if daily_stale_marks.get(symbol) != bar.date:
                note = _daily_stale_note(
                    getattr(daily_dataset, "end", None), bar.date, symbol,
                    store=getattr(application.state, "quan_store", None),
                )
                if note:
                    daily_stale_marks[symbol] = bar.date
                    print(f"[daily-stale] {account.id[:8]}: {note}")
            if daily_dataset is None or index_dataset is None:
                bundle = application.state.market_service.fetch_history_bundle(
                    raw_symbol, include_intraday=False,
                )
                storage.save_dataset(bundle["daily"])
                storage.save_dataset(bundle["index"])
                daily_dataset = bundle["daily"]
                index_dataset = bundle["index"]
            daily_history = read_csv_bars(daily_dataset.file_path, "daily", daily_dataset.symbol)
            index_history = read_csv_bars(index_dataset.file_path, "daily", index_dataset.symbol)
            try:
                intraday_bars, _ = application.state.market_service.fetch_tencent_intraday(
                    symbol, count=TENCENT_INTRADAY_MAX_BARS,
                )
                # 只保留截至当前快照的 K 线，并收敛到当日；VWAP/背离只在当日盘中计算。
                recent_bars = [
                    item for item in intraday_bars
                    if item.timestamp <= bar.timestamp and item.date == bar.date
                ]
            except (requests.RequestException, ValueError):
                recent_bars = []

        daily_close = is_daily_close_bar(bar)
        # 盘中检测只看最近一根**已收盘**的 5 分钟 K 线；当日尚无收盘 bar 时跳过检测。
        closed_bar = latest_closed_intraday_bar(recent_bars, bar.timestamp)
        execution_bar = snapshot_execution_bar(
            bar,
            bar_volume=closed_bar.volume if closed_bar else None,
            bar_amount=closed_bar.amount if closed_bar else None,
        )
        apply_bar(
            account, bar, daily_history=daily_history, index_history=index_history,
            recent_bars=recent_bars, daily_close=daily_close, execution_bar=execution_bar,
            signal_bar=closed_bar, detect_intraday=closed_bar is not None,
        )
        # 池内轮动：空仓且 tick 标的 == 池内当前标的时，按 L4 顺序检查 L0 后换票。
        maybe_advance_rotation(account, bar)
        save_paper(account)
        return account

    def scheduler_run_once() -> dict:
        """驱动所有「开启自动策略且状态 ACTIVE」的模拟账户各跑一次 live-tick。"""
        result: dict = {"ticked": [], "skipped": [], "errors": []}
        if not tick_lock.acquire(blocking=False):
            result["skipped"].append("busy")
            return result
        try:
            for state in storage.list_paper():
                account = BrokerAccount.from_dict(state)
                if account.status != "ACTIVE" or not account.auto_strategy:
                    continue
                try:
                    symbol = scheduled_symbol(account)
                    etf_symbol = account.config.etf_symbol
                    # beta 腿先 tick：先把 ETF 出场/换股单挂出去，再推进个股；
                    # 个股路径在 ETF 未清完时会直接跳过（互斥）。
                    if account.config.etf_beta_enabled:
                        etf_ticked = perform_live_tick(account, etf_symbol, require_today=True)
                        if etf_ticked is not None:
                            result["ticked"].append(f"{account.id}:{etf_symbol}")
                    if not symbol:
                        result["skipped"].append(f"{account.id}:no-symbol")
                        continue
                    if symbol == etf_symbol:
                        continue
                    ticked = perform_live_tick(account, symbol, require_today=True)
                    if ticked is None:
                        result["skipped"].append(f"{account.id}:not-today")
                    else:
                        result["ticked"].append(f"{account.id}:{symbol}")
                except (ValueError, requests.RequestException) as exc:
                    result["errors"].append(f"{account.id}:{exc}")
                except Exception as exc:  # noqa: BLE001 - 单账户失败不能拖垮整轮
                    result["errors"].append(f"{account.id}:{exc.__class__.__name__}: {exc}")
            scheduler_state["last_tick_at"] = utc_now()
            scheduler_state["ticks"] += 1
        finally:
            tick_lock.release()
        return result

    def scheduler_loop() -> None:
        """每 20 秒醒一次；交易时段内每个 5 分钟整点的 +30s 跑一轮。"""
        scheduler_state["running"] = True
        try:
            while not scheduler_stop.is_set():
                try:
                    now = datetime.now()
                    # 交易日历门：周末/节假日直接跳过，连行情请求都不发。
                    trading = trading_day_info(now.date().isoformat())
                    if trading["is_trading_day"] and is_trading_session(now):
                        slot = now.replace(
                            minute=now.minute - now.minute % 5, second=0, microsecond=0
                        )
                        if (
                            scheduler_state["last_slot"] != slot.isoformat()
                            and (now - slot).total_seconds() >= 30
                        ):
                            scheduler_state["last_slot"] = slot.isoformat()
                            scheduler_state["last_result"] = scheduler_run_once()
                except Exception as exc:  # noqa: BLE001 - 调度线程不能退出
                    scheduler_state["failures"] += 1
                    scheduler_state["last_error"] = str(exc) or exc.__class__.__name__
                scheduler_stop.wait(20)
        finally:
            scheduler_state["running"] = False

    @application.on_event("startup")
    def start_paper_scheduler() -> None:
        # 进程启动：把上次遗留的 RUNNING 回测标记为 INTERRUPTED（容器重启=被打断），可续传。
        backtest_jobs.recover_interrupted()
        # 参数优化同理：RUNNING → INTERRUPTED（续传会跳过已落库 trial）。
        optimization_jobs.recover_interrupted()
        if not scheduler_enabled or scheduler_state["running"]:
            return
        threading.Thread(target=scheduler_loop, name="paper-scheduler", daemon=True).start()

    @application.get("/api/paper/scheduler")
    def paper_scheduler_status():
        return {**scheduler_state, "trading": trading_day_info()}

    @application.get("/api/trading/session")
    def trading_session_status():
        """交易日/交易时段判定：供前端决定是否自动轮询（周末、节假日不轮询）。"""
        info = trading_day_info()
        info["in_session"] = bool(info["is_trading_day"] and is_trading_session(datetime.now()))
        info["session_windows"] = ["09:30-11:30", "13:00-15:00"]
        return info

    @application.post("/api/paper/scheduler/run")
    def paper_scheduler_run_once():
        """立即跑一轮定时 tick（运维/调试用；交易时段由后台线程自动调用）。"""
        return scheduler_run_once()

    @application.get("/api/health")
    def health():
        sources = ["quan_parquet", "tencent"] if quan_store is not None else ["baostock", "tencent"]
        return {
            "status": "ok", "service": "layered-t-backtest", "broker_connected": False,
            "database": "sqlite", "data_sources": sources,
            "quan_data_dir": str(quan_store.path) if quan_store is not None else None,
            "data_end": quan_store.latest_trade_date() if quan_store is not None else None,
            "trading_calendar": application.state.fuyao_calendar.status(),
            "realtime_interval_seconds": REALTIME_INTERVAL_SECONDS,
        }

    @application.get("/api/data/{filename}")
    def download_data(filename: str):
        """下载 quan 数据文件（daily.parquet / adj_factor.parquet 等），供本地回测复用。

        只允许访问 quan 数据目录内的单个文件（``Path(name).name`` 防路径穿越）。
        """
        if quan_store is None:
            raise HTTPException(404, "quan 数据源未启用")
        name = Path(filename).name
        if not name:
            raise HTTPException(400, "非法文件名")
        file = quan_store.path / name
        if not file.is_file():
            raise HTTPException(404, f"文件不存在: {name}")
        return FileResponse(file, filename=name, media_type="application/octet-stream")

    @application.get("/api/strategy/defaults")
    def strategy_defaults():
        fees = load_fee_config()
        # 全局费率打底 → E75 基线策略 patch（与回测同口径，见 PAPER_DEFAULT_CONFIG_PATCH）。
        # patch 不含费率字段，费率仍只由全局 fee_config 决定。只影响新建默认值，
        # 已有账户 config 快照按架构原则 3 定格、不回填。
        config = StrategyConfig.from_dict({
            **fees.to_strategy_patch(), **PAPER_DEFAULT_CONFIG_PATCH,
        })
        return {
            "config": config.to_dict(),
            "fees": fees.to_dict(),
            "installment_amounts": config.installment_amounts,
            "installment_scale_mode": config.installment_scale_mode,
            "installment_scale_floor": config.installment_scale_floor,
            "max_stock_position_amount": config.max_stock_position_amount,
            "initial_cash": 4_000_000.0,
            "rules": STRATEGY_RULES,
        }

    # -- 回测页表单草稿：修改即保存，下次进入自动恢复 --------------------------

    @application.get("/api/backtest/config-draft")
    def get_backtest_config_draft():
        """读取回测页表单草稿；从未保存过时 ``draft`` 为 null。"""
        return backtest_draft_response()

    @application.put("/api/backtest/config-draft")
    def save_backtest_config_draft(request: BacktestConfigDraftRequest):
        """整份保存回测页表单草稿。参数校验与真正跑回测同口径（fail fast）。

        手工模式（mode=manual）的 symbols 允许为空（表单还没填完），非空才逐码校验
        格式；这里**不**校验日线存在性/是否双创——草稿只是「上次填写值」的记忆，
        不能被当前数据状态阻断，真正的标的数据校验在提交回测时做。
        """
        draft = request.model_dump(exclude_none=True)
        start_date, end_date = draft.get("start_date"), draft.get("end_date")
        if start_date and end_date and start_date > end_date:
            raise ValueError("开始日期不能晚于结束日期")
        # 与 /backtests/jobs 相同的合并与校验：全局费率打底 → 草稿 fees → 草稿 config。
        resolve_config(draft.get("config") or {}, draft.get("fees"))
        if draft.get("screener"):
            ScreenerConfig.from_dict({**draft["screener"], "enable_fundamental_veto": False})
        for raw in draft.get("symbols") or []:
            try:
                normalize_symbol(str(raw))
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"草稿标的代码不合法：{raw}（{exc}）",
                ) from exc
        storage.set_setting(BACKTEST_DRAFT_SETTING_KEY, json.dumps(draft, ensure_ascii=False))
        storage.set_setting(BACKTEST_DRAFT_SETTING_KEY + "_at", utc_now())
        return backtest_draft_response()

    @application.delete("/api/backtest/config-draft")
    def reset_backtest_config_draft():
        """清除草稿：回测页下次进入回到 /strategy/defaults 的默认配置。"""
        storage.delete_setting(BACKTEST_DRAFT_SETTING_KEY)
        storage.delete_setting(BACKTEST_DRAFT_SETTING_KEY + "_at")
        return backtest_draft_response()

    # -- 回测配置预设：具名保存「策略参数 + 费率 + 选股阈值」 ------------------

    def preset_or_404(preset_id: str) -> dict:
        preset = storage.get_backtest_config_preset(preset_id)
        if preset is None:
            raise HTTPException(status_code=404, detail="回测配置预设不存在")
        return preset

    def create_preset(
        name: str, config: dict, fees: dict | None, screener: dict | None,
        source_report_id: str | None = None,
    ) -> dict:
        """写入前严格校验 → 上限/重名检查 → 落库 → 统一口径返回。"""
        normalized = normalize_preset_payload(config, fees, screener)
        if storage.count_backtest_config_presets() >= MAX_BACKTEST_CONFIG_PRESETS:
            raise HTTPException(
                status_code=409,
                detail=f"配置预设数量已达上限（{MAX_BACKTEST_CONFIG_PRESETS} 个），请先删除不用的预设。",
            )
        preset = make_backtest_preset({
            **normalized, "name": name, "source_report_id": source_report_id,
        })
        try:
            storage.save_backtest_config_preset(preset)
        except BacktestPresetNameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return normalized_preset_response(storage.get_backtest_config_preset(preset["id"]) or preset)

    @application.get("/api/backtest/config-presets")
    def list_backtest_config_presets():
        """预设列表（最近更新的在前）：{items, total, max_presets}，不分页。"""
        presets = [normalized_preset_response(item) for item in storage.list_backtest_config_presets()]
        return {
            "items": presets,
            "total": len(presets),
            "max_presets": MAX_BACKTEST_CONFIG_PRESETS,
        }

    @application.post("/api/backtest/config-presets", status_code=201)
    def create_backtest_config_preset(request: BacktestConfigPresetCreate):
        """新建预设：config 可混入费率键（写入时剥离），fees 单独存、screener 强制 veto=False。"""
        return create_preset(
            request.name, request.config, request.fees, request.screener,
        )

    @application.post("/api/backtest/config-presets/from-report", status_code=201)
    def create_backtest_config_preset_from_report(request: BacktestConfigPresetFromReport):
        """从已有回测报告的配置快照创建预设（资金/日期/账户等实验字段不进预设）。"""
        report = storage.get_backtest(request.report_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测报告不存在")
        name = (request.name or "").strip() or f"基于{request.report_id[:8]}"
        payload = preset_payload_from_report(report, name, request.report_id)
        try:
            return create_preset(
                payload["name"], payload["config"], payload["fees"],
                payload["screener"], source_report_id=request.report_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/backtest/config-presets/{preset_id}")
    def get_backtest_config_preset(preset_id: str):
        return normalized_preset_response(preset_or_404(preset_id))

    @application.put("/api/backtest/config-presets/{preset_id}")
    def update_backtest_config_preset(preset_id: str, request: BacktestConfigPresetUpdate):
        """整套覆盖（PUT）：name/config/fees/screener 全量替换，created_at 不变。"""
        existing = preset_or_404(preset_id)
        normalized = normalize_preset_payload(request.config, request.fees, request.screener)
        updated = make_backtest_preset({
            **normalized,
            "name": request.name,
            "source_report_id": existing.get("source_report_id"),
        })
        updated["id"] = preset_id
        updated["created_at"] = existing["created_at"]
        updated["updated_at"] = next_updated_at(existing.get("updated_at"))
        try:
            found = storage.update_backtest_config_preset(preset_id, updated)
        except BacktestPresetNameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not found:
            raise HTTPException(status_code=404, detail="回测配置预设不存在")
        return normalized_preset_response(
            storage.get_backtest_config_preset(preset_id) or updated
        )

    @application.patch("/api/backtest/config-presets/{preset_id}")
    def rename_backtest_config_preset(preset_id: str, request: BacktestConfigPresetRename):
        """仅改名（PATCH）；重名 409，不存在 404。"""
        existing = preset_or_404(preset_id)
        name = request.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="配置名称不能为空")
        try:
            found = storage.rename_backtest_config_preset(preset_id, name)
        except BacktestPresetNameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not found:
            raise HTTPException(status_code=404, detail="回测配置预设不存在")
        # 改名后 updated_at 至少前进 1 秒，保持「最近更新的在前」与 dirty 判断可读。
        bumped = next_updated_at(existing.get("updated_at"))
        storage.update_backtest_config_preset(
            preset_id, {**preset_or_404(preset_id), "updated_at": bumped},
        )
        return normalized_preset_response(storage.get_backtest_config_preset(preset_id))

    @application.delete("/api/backtest/config-presets/{preset_id}")
    def delete_backtest_config_preset(preset_id: str):
        preset_or_404(preset_id)
        if not storage.delete_backtest_config_preset(preset_id):
            raise HTTPException(status_code=404, detail="回测配置预设不存在")
        return {"deleted": True, "id": preset_id}

    @application.get("/api/fees")
    def get_fees():
        return fee_response(load_fee_config())

    @application.put("/api/fees")
    def update_fees(request: FeeConfigRequest):
        current = load_fee_config().to_dict()
        current.update({key: value for key, value in request.model_dump().items() if value is not None})
        fees = FeeConfig.from_dict(current)
        save_fee_config(fees)
        return fee_response(fees)

    @application.post("/api/fees/reset")
    def reset_fees():
        storage.delete_setting(FEE_SETTING_KEY)
        storage.delete_setting(FEE_SETTING_KEY + "_at")
        return fee_response(FeeConfig())

    # -- 飞书群机器人通知：模拟盘每笔买卖成交推一条卡片 ----------------------

    @application.get("/api/feishu")
    def feishu_status():
        """当前通知配置；webhook 与签名密钥脱敏返回。"""
        return feishu.status()

    @application.put("/api/feishu")
    def update_feishu(request: FeishuConfigRequest):
        """局部更新：未给出的字段保留当前值；签名密钥清空用空串（合并逻辑在 notifier.save）。"""
        return feishu.save(request.model_dump())

    @application.post("/api/feishu/test")
    def feishu_test():
        """发一条测试卡片到当前配置的群，验证连通性与签名；不改任何账户状态。"""
        return feishu.send_test()

    @application.get("/api/datasets")
    def datasets():
        return [item.to_dict() for item in storage.list_datasets()]

    @application.get("/api/market/sources")
    def market_sources():
        return application.state.market_service.source_status()

    @application.post("/api/market/fetch")
    def fetch_market_data(request: MarketFetchRequest):
        try:
            # 前端只传 6 位代码，交易所/板块/数据源符号全部由后端适配。
            info = normalize_symbol(request.symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            bundle = application.state.market_service.fetch_history_bundle(
                info.code, request.start_date, request.end_date, request.include_intraday,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except requests.RequestException:
            raise HTTPException(status_code=502, detail="行情源网络请求失败，请稍后重试")
        for key in ("daily", "index", "intraday"):
            dataset = bundle.get(key)
            if dataset is not None:
                storage.save_dataset(dataset)
        return {
            "symbol": bundle["symbol"], "code": bundle["code"],
            "exchange": bundle["exchange"], "board": bundle["board"],
            "name": bundle["name"], "index_symbol": bundle["index_symbol"],
            "daily": bundle["daily"].to_dict(), "index": bundle["index"].to_dict(),
            "intraday": bundle["intraday"].to_dict() if bundle.get("intraday") else None,
            "quote": bundle["quote"], "source_info": bundle["source_info"],
        }

    @application.get("/api/market/quote/{symbol}")
    def market_quote(symbol: str):
        try:
            quote, _ = application.state.market_service.fetch_quote(symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except requests.RequestException:
            raise HTTPException(status_code=502, detail="腾讯实时行情请求失败")
        return quote

    @application.get("/api/screener/defaults")
    def screener_defaults():
        return screener_service().defaults()

    @application.get("/api/screener/coverage")
    def screener_coverage():
        return screener_service().coverage()

    @application.post("/api/screener/refresh")
    def screener_refresh(request: ScreenerRefreshRequest):
        try:
            return screener_service().refresh(**request.model_dump())
        except ValueError as exc:
            if "已在运行" in str(exc):
                raise HTTPException(status_code=409, detail="刷新任务已在运行") from exc
            raise

    @application.get("/api/screener/refresh")
    def screener_refresh_status():
        return screener_service().refresh_status()

    @application.post("/api/screener/run")
    def run_screener(request: ScreenerRunRequest):
        config = ScreenerConfig.from_dict(request.config) if request.config is not None else None
        result: ScreeningResult = screener_service().run(
            config=config, as_of=request.as_of, include_realtime=request.include_realtime,
        )
        payload = result.to_dict()
        storage.save_screener_run(payload)
        return payload

    @application.get("/api/screener/runs")
    def screener_runs(limit: int = Query(default=20, ge=1, le=200)):
        return storage.list_screener_runs(limit=limit)

    @application.get("/api/screener/runs/{run_id}")
    def screener_run_detail(run_id: str):
        run = storage.get_screener_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="选股运行不存在")
        return run

    @application.delete("/api/screener/runs/{run_id}")
    def delete_screener_run(run_id: str):
        return {"deleted": storage.delete_screener_run(run_id)}

    @application.post("/api/screener/runs/{run_id}/prepare")
    def prepare_screener_run(run_id: str, request: ScreenerPrepareRequest):
        run = storage.get_screener_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="选股运行不存在")
        first = run.get("first") or {}
        candidates = run.get("eligible") or run.get("pool") or []
        if request.candidate_code:
            wanted = standard_symbol(request.candidate_code)
            candidate = next(
                (item for item in candidates
                 if standard_symbol(str(item.get("code") or item.get("symbol") or "")) == wanted),
                None,
            )
            if candidate is None:
                raise ValueError(f"候选标的 {wanted} 不在本次选股结果中")
        else:
            wanted = standard_symbol(str(first.get("code") or "")) if first.get("code") else ""
            if not wanted:
                raise ValueError("本次选股结果没有可用候选标的")
            candidate = next(
                (item for item in candidates
                 if standard_symbol(str(item.get("code") or item.get("symbol") or "")) == wanted),
                first,
            )
        code = standard_symbol(str(candidate.get("code") or wanted))
        # 一键带入优先复用本地已注册数据集：行情源限速时仍然可用，也避免重复拉取。
        # 只有本地缺失或数据未覆盖最新交易日时才走行情服务；行情失败再回落本地，最后才 502。
        index_symbol = "sh.000688" if code.split(".", 1)[-1].startswith(("688", "689")) else "sz.399006"
        datasets = storage.list_datasets()
        cached_daily = next(
            (item for item in datasets if is_daily_dataset(item, code)),
            None,
        )
        cached_index = next(
            (item for item in datasets
             if item.timeframe == "daily" and item.symbol == index_symbol),
            None,
        )
        cached_intraday = next(
            (item for item in datasets
             if item.timeframe == INTRADAY_TIMEFRAME and item.symbol == code),
            None,
        )
        try:
            latest_trade = screener_service().store.latest_trade_date()
        except Exception:  # noqa: BLE001 - 元数据不可用时不阻塞带入
            latest_trade = None
        cache_fresh = bool(
            cached_daily and cached_index and latest_trade and cached_daily.end >= latest_trade
        )
        saved: dict = {}
        if cache_fresh:
            saved = {
                "daily": cached_daily.to_dict(),
                "index": cached_index.to_dict(),
                "intraday": cached_intraday.to_dict() if cached_intraday else None,
            }
            bundle = None
        else:
            try:
                bundle = application.state.market_service.fetch_history_bundle(code)
            except requests.RequestException:
                if cached_daily and cached_index:
                    saved = {
                        "daily": cached_daily.to_dict(),
                        "index": cached_index.to_dict(),
                        "intraday": cached_intraday.to_dict() if cached_intraday else None,
                    }
                    bundle = None
                else:
                    raise HTTPException(status_code=502, detail="行情源网络请求失败，请稍后重试")
        if bundle is not None:
            for key in ("daily", "index", "intraday"):
                dataset = bundle.get(key)
                if dataset is not None:
                    storage.save_dataset(dataset)
                    saved[key] = dataset.to_dict()
                else:
                    saved[key] = None
        candidate_info = {
            "code": code,
            "name": candidate.get("name") or first.get("name") or "",
            "board": candidate.get("board") or "",
            "chg20d": candidate.get("chg20d"),
        }
        if request.target == "backtest":
            return {
                "target": "backtest", "candidate": candidate_info,
                "datasets": saved, "account": None,
            }

        # 单账户收敛：未显式指定 account_id 时也优先复用库里已有的模拟账户，
        # 不再每次「一键带入」都新建一个同名的隐藏自动策略账户。
        if request.account_id:
            previous = get_paper(request.account_id)
        else:
            latest_state = storage.latest_paper()
            previous = BrokerAccount.from_dict(latest_state) if latest_state is not None else None
        if previous is not None:
            # 复用 = 重开同一账户：与 /reset 一样先清空旧账本与旧净值快照再重建，
            # 否则新单号 O00000001/F00000001 会被旧行 INSERT OR IGNORE 静默吞掉、旧净值混入。
            clear_paper_history(previous.id)
        account = BrokerAccount(
            initial_cash=previous.initial_cash if previous else 4_000_000.0,
            name=previous.name if previous else "选股带入模拟盘",
            # 无旧账户时用「全局费率 + StrategyConfig 默认」打底（resolve_config({}, None)），
            # 不再落到 StrategyConfig() 硬编码默认（万0.5 / 5元）——新建账户默认费率 = 全局费率。
            config=previous.config if previous else resolve_config({}, None),
            account_id=previous.id if previous else None,
            dataset_id=saved["daily"]["id"],
        )
        account.auto_strategy = request.auto_strategy
        if request.rotation:
            # 轮动 v2：记录该次选股的参数/快照，池=最新候选，序号指向本次带入的候选。
            set_rotation_from_run(
                account, run, enabled=True,
                note=f"换票→{code}", current_symbol=code,
            )
        else:
            account.rotation_enabled = False
            account.rotation_pool = []
            account.rotation_index = -1
            account.rotation_waiting = False
            account.rotation_pending_advance = False
            account.rotation_note = ""
            account.rotation_run_id = None
            account.rotation_config = {}
            account.rotation_last_run_id = None
            account.rotation_last_screen = {}
            account.rotation_last_attempt_date = None
        return {
            "target": "paper", "candidate": candidate_info,
            "datasets": saved, "account": save_paper(account),
        }

    # -- 标的档案 / 搜索：手工选股回测的代码→名称/板块/数据可用性回显 ----------

    @application.get("/api/symbols/{symbol}/profile")
    def symbol_profile(
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        include_quote: bool = False,
    ):
        """单标的档案：代码规范化、名称/板块、日线/指数/5分钟覆盖与可回测性。

        ``include_quote=true`` 时才联网取腾讯实时快照（默认 false，离线可用）。
        档案组装逻辑在 ``app.symbols.build_symbol_profile``（T1 实现），这里只做
        参数透传与异常→HTTP 码映射：非法代码/非双创 400，无任何本地记录 404。
        延迟导入：模块由 T1 并行提供，避免 app 导入期硬依赖造成循环/时序问题。
        """
        from .symbols import build_symbol_profile  # noqa: PLC0415

        try:
            return build_symbol_profile(
                screener_service().store, application.state.market_service, symbol,
                start_date=start_date, end_date=end_date, include_quote=include_quote,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/symbols/search")
    def search_symbols(
        q: str = Query(..., min_length=1, max_length=40),
        params: tuple[int, int] = Depends(page_params),
    ):
        """标的模糊搜索：6 位代码前缀 或 名称子串，服务端分页（page_size 上限 200）。

        数据源是本地双创代码表（store.list_codes()），内存过滤后走统一 paginate 信封；
        不做模糊拼音/跨市场搜索——手工回测只支持创业板/科创板。
        """
        keyword = q.strip()
        if not keyword:
            raise HTTPException(status_code=400, detail="请输入代码或名称关键字")
        lowered = keyword.lower()
        rows = screener_service().store.list_codes()
        items: list[dict] = []
        for row in rows:
            code = str(row.code)
            pure = code.split(".", 1)[-1]
            if pure.startswith(keyword) or code.lower().startswith(lowered) \
                    or lowered in str(row.name or "").lower():
                items.append({
                    "symbol": code,
                    "code": pure,
                    "name": row.name,
                    "board": row.board,
                    "exchange": code.split(".", 1)[0],
                })
        page, page_size = params
        return paginate(items, page=page, page_size=page_size)

    @application.post("/api/datasets/demo")
    def demo_datasets():
        daily, intraday, index = save_demo_datasets(data_dir)
        for item in (daily, intraday, index):
            storage.save_dataset(item)
        return {"daily": daily.to_dict(), "intraday": intraday.to_dict(), "index": index.to_dict()}

    @application.post("/api/datasets/upload")
    async def upload_dataset(
        file: UploadFile = File(...), symbol: str = Query(""),
        name: str | None = Query(None), timeframe: str = Query("daily"),
    ):
        suffix = Path(file.filename or "upload.csv").suffix.lower() or ".csv"
        if suffix != ".csv":
            raise ValueError("仅支持CSV文件")
        destination = upload_dir / f"{uuid.uuid4().hex}.csv"
        destination.write_bytes(await file.read())
        try:
            bars = read_csv_bars(destination, timeframe, symbol)
            actual_symbol = symbol or bars[0].symbol
            dataset = dataset_from_bars(
                bars, name or Path(file.filename or "upload.csv").stem,
                actual_symbol, timeframe, "upload", False, str(destination),
            )
            storage.save_dataset(dataset)
            return dataset.to_dict()
        except Exception:
            destination.unlink(missing_ok=True)
            raise

    @application.post("/api/backtests/funnel")
    def create_funnel_backtest(request: FunnelBacktestRequest):
        """选股漏斗轮动回测：每次清仓后重跑 L0→L4 取当时第一名换票（不联网）。

        同步端点只跑漏斗轮动；手工标的请走 ``POST /api/backtests/jobs``（mode=manual），
        这里显式拒绝 symbols，避免前端把手工请求误投到同步端点后静默忽略标的。
        """
        if request.symbols:
            raise HTTPException(
                status_code=400,
                detail="同步漏斗回测不支持手工指定标的；请使用后台任务模式 manual。",
            )
        config = resolve_config(request.config, request.fees)
        screener = ScreenerConfig.from_dict({
            **(request.screener or {}), "enable_fundamental_veto": False,
        })
        service = screener_service()
        report = run_funnel_backtest(
            store=service.store, market=application.state.market_service,
            screener_config=screener, initial_cash=request.initial_cash,
            config=config, start_date=request.start_date, end_date=request.end_date,
            name=request.name,
            quan=getattr(application.state, "quan_store", None),
        )
        report["data_info"]["universe_db"] = str(service.store.path)
        # 同 _store_report 口径：先 pop 出耗时聚合再落报告，避免混进 payload。
        perf_timings = (report.get("data_info") or {}).pop("perf_timings", None)
        storage.save_backtest(report)
        if perf_timings:
            storage.save_perf_logs(report["id"], perf_timings)
        return _slim_records(_slim_rotation_trail(report))

    # -- 后台回测任务：进度可见 / 可停止 / 断点续传 ----------------------

    def normalize_manual_symbols(raw_symbols: list[str] | None) -> list[str]:
        """手工标的校验与规范化（供 /api/backtests/jobs 复用）。

        逐码 normalize_symbol（格式错→ValueError→400）→ 标准代码 → 去重保序；
        再校验本地代码表存在且属双创（手工回测只支持创业板/科创板）、有日线。
        数据集层面无代码 → 400，不把「未知标的」放进作业参数。
        """
        raw = [str(item).strip() for item in (raw_symbols or []) if str(item).strip()]
        if not raw:
            raise HTTPException(status_code=400, detail="手工回测至少需要选择 1 只标的。")
        symbols: list[str] = []
        for item in raw:
            standard = normalize_symbol(item).standard
            if standard not in symbols:
                symbols.append(standard)
        if len(symbols) > 10:
            raise HTTPException(status_code=400, detail="手工回测最多支持 10 只标的。")
        store = screener_service().store
        for standard in symbols:
            row = store.get_code(standard)
            board = getattr(row, "board", "") if row is not None else board_of(standard)
            if row is None or board not in SUPPORTED_BOARDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"手工回测仅支持创业板/科创板标的：{standard}（{board or '未知板块'}）",
                )
        # 逐只校验日线覆盖：只校验「合计 > 0」会放过「2 只里 1 只无数据」的情况，
        # 引擎构造期才炸成 FAILED 作业；这里提前 400 并点名缺数据的标的。
        missing = [code for code in symbols if store.count_codes_with_daily([code]) <= 0]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"标的 {', '.join(missing)} 在本地日线库中没有可用数据，无法回测。",
            )
        return symbols

    def resolve_random_universe_or_400(raw_boards: list[str] | None) -> list[str]:
        """随机选股：板块多选校验 + 解析随机池（供 /api/backtests/jobs 复用）。

        去重保序 → 逐板块校验在 SUPPORTED_BOARDS（非法 → 400）→ 解析板块内有日线的
        标准代码列表（空 → 400）。返回随机池（去重保序，作为引擎 universe）。
        """
        from .symbols import resolve_random_universe  # noqa: PLC0415

        boards: list[str] = []
        for item in (raw_boards or []):
            board = str(item).strip()
            if board and board not in boards:
                boards.append(board)
        if not boards:
            raise HTTPException(status_code=400, detail="随机选股至少需要选择一个板块。")
        invalid = [board for board in boards if board not in SUPPORTED_BOARDS]
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=(
                    "随机选股仅支持板块："
                    f"{'、'.join(SUPPORTED_BOARDS)}；收到非法板块：{'、'.join(invalid)}"
                ),
            )
        universe = resolve_random_universe(screener_service().store, boards)
        if not universe:
            raise HTTPException(
                status_code=400, detail="所选板块在本地日线库中没有可用标的。",
            )
        return universe

    @application.post("/api/backtests/jobs", status_code=202)
    def create_backtest_job(request: BacktestJobRequest):
        """提交后台回测任务，立即返回 job_id；串行不排队，忙时返回 409。

        两种模式共用一套作业/断点/报告链路：
        - funnel：必须选板块，symbols 必须为空；
        - manual：手工标的 1–10 只（规范化+去重+双创+有日线校验），不要求板块，
          每账户 pick_index 不能超过标的数量（pick_index=第几只手工标的）；
        - random：随机选股，范围 = boards 多选（创业板/科创板），symbols 必须为空，
          每轮平仓后从随机池随机选一只；pick_index 不适用（≠1 → 400）。
        ``accounts`` 非空时逐账户并行跑（1–5 个），每账户一份独立报告；
        为空则按顶层 ``initial_cash`` 跑单账户（旧口径，job_id 即报告 id）。
        """
        params = request.model_dump()
        if request.mode == "manual":
            symbols = normalize_manual_symbols(request.symbols)
            for account in params.get("accounts") or []:
                if int(account.get("pick_index") or 1) > len(symbols):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"账户「{account.get('name') or '账户'}」的选股名次 "
                            f"{account.get('pick_index')} 超过手工标的数量 {len(symbols)}。"
                        ),
                    )
            # 规范化后的标准代码回写 params：引擎/断点续传/报告都以这份为准。
            params["symbols"] = symbols
        elif request.mode == "random":
            if request.symbols:
                raise HTTPException(
                    status_code=400,
                    detail="随机选股模式不支持手工指定标的（symbols 必须为空）。",
                )
            # pick_index 是漏斗重筛/手工池的名次，随机模式每轮只随机取一只，名次无意义。
            for account in params.get("accounts") or []:
                if int(account.get("pick_index") or 1) != 1:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"账户「{account.get('name') or '账户'}」传了 pick_index="
                            f"{account.get('pick_index')}，随机选股每轮只随机取一只，"
                            "选股名次不适用（请去掉或保持为 1）。"
                        ),
                    )
            params["symbols"] = []
            # 提交期校验板块合法性与随机池非空（非法板块/空池 → 400）；
            # 随机池本身由 build_backtest_execution 按 boards 现场解析（断点续传也一致）。
            resolve_random_universe_or_400(request.boards)
        else:
            if request.symbols:
                raise HTTPException(
                    status_code=400,
                    detail="漏斗轮动模式不支持手工指定标的（symbols 必须为空）。",
                )
            params["symbols"] = []
            if not (request.screener or {}).get("boards"):
                raise HTTPException(status_code=400, detail="漏斗轮动模式必须至少选择一个板块。")
        # 账户名留空的补默认（账户1…账户N），避免报告名出现空串
        params["accounts"] = [
            {**account, "name": account["name"].strip() or f"账户{index + 1}"}
            for index, account in enumerate(params.get("accounts") or [])
        ]
        try:
            return backtest_jobs.submit(params, request.name)
        except BacktestBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @application.get("/api/backtests/jobs")
    def list_backtest_jobs(limit: int = 20):
        return {"jobs": backtest_jobs.list_jobs(limit=limit)}

    @application.get("/api/backtests/jobs/{job_id}")
    def backtest_job_progress(job_id: str):
        progress = backtest_jobs.get_progress(job_id)
        if progress is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return progress

    @application.post("/api/backtests/jobs/{job_id}/cancel")
    def cancel_backtest_job(job_id: str):
        try:
            return backtest_jobs.cancel(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="任务不存在")

    @application.delete("/api/backtests/jobs/{job_id}")
    def delete_backtest_job(job_id: str):
        """放弃并彻底删除一个已到终态的作业（作业行 + 检查点）。

        前端「放弃」按钮调用。只允许删 CANCELLED/FAILED/INTERRUPTED 终态作业；
        RUNNING/CANCELLING 一律 409（RUNNING 可能真有 worker 在跑，CANCELLING 应等
        它落到终态再删）。删掉后 list_jobs 不再返回，刷新页面不会再弹「可续传」横幅。
        """
        try:
            return backtest_jobs.delete(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="任务不存在")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @application.delete("/api/backtests/jobs/{job_id}/batch")
    def delete_backtest_batch(job_id: str):
        """删除一个已完成的多账户批次作业及其全部逐账户报告。

        批次作业逐账户报告 id 存在 result.accounts 里，删批次连带清掉这 N 份报告
        （含各自的后台任务行 / 断点）。运行中 409；非批次作业 400（应走单报告删除）；
        不存在 404。
        """
        try:
            return backtest_jobs.delete_batch(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="任务不存在")
        except ValueError as exc:
            message = str(exc)
            status = 400 if "不是多账户批次" in message else 409
            raise HTTPException(status_code=status, detail=message)

    @application.post("/api/backtests/batch-delete")
    def batch_delete_backtests(body: dict):
        """批量删除回测报告，并级联清理同 ID 的后台任务与断点。

        逐个校验：报告不存在、或其同 id 后台任务正在运行（RUNNING/CANCELLING）的
        计入 skipped 跳过；其余一次性删掉。空 / 全无效 ids 容错返回 {deleted:0, skipped:0}。
        """
        ids = body.get("ids")
        if not isinstance(ids, list):
            raise HTTPException(status_code=400, detail="ids 必须是报告 id 数组。")
        ids = [str(i) for i in ids if i]
        if not ids:
            return {"deleted": 0, "skipped": 0}
        deletable: list[str] = []
        skipped = 0
        for report_id in ids:
            job = storage.get_job(report_id)
            if job is not None and job["status"] in {"RUNNING", "CANCELLING"}:
                skipped += 1
                continue
            if storage.get_backtest(report_id) is None:
                skipped += 1
                continue
            deletable.append(report_id)
        deleted = storage.delete_backtests(deletable) if deletable else 0
        return {"deleted": deleted, "skipped": skipped}

    @application.post("/api/backtests/jobs/{job_id}/resume", status_code=202)
    def resume_backtest_job(job_id: str):
        try:
            return backtest_jobs.resume(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="任务不存在")
        except BacktestBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # -- 参数优化与过拟合防护（优化任务 / trial / 导出） ----------------------

    def optimization_jobs_service() -> OptimizationJobManager:
        """优化任务管理器句柄；测试可直接替换 ``application.state.optimization_jobs``。"""
        return application.state.optimization_jobs

    def _optimization_trial_view(trial: dict[str, Any], include_returns: bool = False) -> dict:
        """trial 出站视图：列表默认不带 daily_returns（体量大，仅导出/分析需要）。"""
        view = {
            "id": trial["id"], "fold_index": trial["fold_index"],
            "trial_index": trial["trial_index"], "params": trial["params"],
            "metrics": trial["metrics"], "returns_stats": trial["returns_stats"],
            "score": trial["score"], "is_oos": trial["is_oos"], "error": trial["error"],
        }
        if include_returns:
            view["daily_returns"] = trial["daily_returns"]
        return view

    @application.get("/api/optimizations/param-schema")
    def optimization_schema():
        """可优化字段清单（分组 / 类型 / 默认值 / 可选值与范围），供前端参数面板渲染。"""
        return optimization_param_schema()

    @application.post("/api/optimizations", status_code=202)
    def create_optimization(request: OptimizationRequest):
        """提交参数优化任务（异步），立即返回 job 视图；忙时 409，参数非法 400。"""
        base = dict(request.base or {})
        mode = str(base.get("mode") or "funnel")
        if mode == "manual":
            base["symbols"] = normalize_manual_symbols(base.get("symbols") or [])
        elif mode == "random":
            if base.get("symbols"):
                raise HTTPException(
                    status_code=400, detail="随机选股模式不支持手工指定标的（symbols 必须为空）。",
                )
            base["symbols"] = []
            resolve_random_universe_or_400(base.get("boards"))  # 非法板块/空池 → 400
        else:
            if base.get("symbols"):
                raise HTTPException(
                    status_code=400, detail="漏斗轮动模式不支持手工指定标的（symbols 必须为空）。",
                )
            base["symbols"] = []
            if not (base.get("screener") or {}).get("boards"):
                raise HTTPException(status_code=400, detail="漏斗轮动模式必须至少选择一个板块。")
        if not base.get("start_date") or not base.get("end_date"):
            raise HTTPException(status_code=400, detail="base.start_date / base.end_date 必填（优化区间）。")
        # 基线配置按回测同口径解析：全局费率打底 → 请求 fees 覆盖 → 显式 config 最高优先。
        resolved = resolve_config(base.get("config") or {}, base.get("fees"))
        base["config"] = resolved.to_dict()
        base["fees"] = None
        # 进程池并行时子进程要靠它重建 store/market（服务端注入，不接受客户端指定）。
        base["data_dir"] = str(application.state.data_dir)
        max_trials = int((request.method_config or {}).get("max_trials") or 2000)
        # 提交前完整校验：字段白名单 + 组合数上限 + 每个候选值都能构造合法 StrategyConfig。
        validate_param_space(request.param_space, base["config"], max_trials)
        params = {
            "method": request.method, "score": request.score, "base": base,
            "param_space": request.param_space, "method_config": request.method_config or {},
        }
        try:
            return optimization_jobs_service().submit(params, request.name)
        except OptimizationBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @application.get("/api/optimizations")
    def list_optimizations(params: tuple[int, int] = Depends(page_params)):
        """优化任务列表（分页信封，新建在前）。"""
        page, page_size = params
        return paginate(optimization_jobs_service().list(), page, page_size)

    @application.get("/api/optimizations/{job_id}")
    def optimization_detail(job_id: str):
        job = optimization_jobs_service().get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="优化任务不存在")
        return job

    @application.get("/api/optimizations/{job_id}/trials")
    def optimization_trials(
        job_id: str,
        fold_index: int | None = Query(None, description="只看某一折（可选）"),
        params: tuple[int, int] = Depends(page_params),
    ):
        if storage.get_optimization_job(job_id) is None:
            raise HTTPException(status_code=404, detail="优化任务不存在")
        page, page_size = params
        rows = storage.list_optimization_trials(job_id, fold_index=fold_index)
        return paginate([_optimization_trial_view(row) for row in rows], page, page_size)

    @application.post("/api/optimizations/{job_id}/cancel")
    def cancel_optimization(job_id: str):
        try:
            return optimization_jobs_service().cancel(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="优化任务不存在")

    @application.post("/api/optimizations/{job_id}/resume", status_code=202)
    def resume_optimization(job_id: str):
        try:
            return optimization_jobs_service().resume(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="优化任务不存在")
        except OptimizationBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @application.delete("/api/optimizations/{job_id}")
    def delete_optimization(job_id: str):
        try:
            return optimization_jobs_service().delete(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="优化任务不存在")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @application.get("/api/optimizations/{job_id}/export")
    def export_optimization(
        job_id: str,
        format: Literal["csv", "json"] = "csv",
    ):
        """导出某任务的 trial 明细：csv（一行一 trial）/ json（任务 + 全量 trial）。"""
        job = optimization_jobs_service().get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="优化任务不存在")
        rows = storage.list_optimization_trials(job_id)
        if format == "json":
            payload = {
                "job": job,
                "trials": [_optimization_trial_view(row, include_returns=True) for row in rows],
            }
            return JSONResponse(
                content=payload,
                headers={
                    "Content-Disposition": f'attachment; filename="optimization_{job_id}.json"',
                },
            )
        fields = [
            "fold_index", "trial_index", "is_oos", "score", "params", "sharpe_ratio",
            "calmar_ratio", "annualized_return", "total_return", "max_drawdown",
            "win_rate", "profit_factor", "returns_n", "returns_mean", "returns_std",
            "error",
        ]
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            metrics = row.get("metrics") or {}
            stats = row.get("returns_stats") or {}
            writer.writerow({
                "fold_index": row["fold_index"], "trial_index": row["trial_index"],
                "is_oos": int(bool(row["is_oos"])), "score": row["score"],
                "params": json.dumps(row["params"], ensure_ascii=False),
                **{key: metrics.get(key) for key in (
                    "sharpe_ratio", "calmar_ratio", "annualized_return", "total_return",
                    "max_drawdown", "win_rate", "profit_factor",
                )},
                "returns_n": stats.get("n"), "returns_mean": stats.get("mean"),
                "returns_std": stats.get("std"), "error": row.get("error") or "",
            })
        return Response(
            content=output.getvalue().encode("utf-8-sig"), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="optimization_{job_id}.csv"'},
        )

    @application.get("/api/backtests")
    def backtests(
        q: str | None = Query(None, max_length=200),
        params: tuple[int, int] = Depends(page_params),
    ):
        """回测报告列表：支持按 Report ID / 名称搜索，后台分页返回轻量摘要。"""
        page, page_size = params
        return storage.query_backtests((q or "").strip() or None, page, page_size)

    @application.delete("/api/backtests/{backtest_id}")
    def delete_backtest(backtest_id: str):
        """删除回测报告，并级联清理同 ID 的后台任务与断点。运行中的任务禁止删除。"""
        job = storage.get_job(backtest_id)
        if job is not None and job["status"] in {"RUNNING", "CANCELLING"}:
            raise HTTPException(status_code=409, detail="回测正在运行，不能删除；请先停止或等待完成。")
        if storage.get_backtest(backtest_id) is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        if not storage.delete_backtest(backtest_id):
            raise HTTPException(status_code=404, detail="回测不存在")
        return {"deleted": True, "id": backtest_id}

    @application.patch("/api/backtests/{backtest_id}")
    def rename_backtest(backtest_id: str, body: dict):
        """重命名回测报告：只改展示名称，不影响报告数据。返回 {id, name}。"""
        name = str(body.get("name", "")).strip()
        if not name:
            raise HTTPException(status_code=400, detail="报告名称不能为空。")
        if len(name) > 200:
            raise HTTPException(status_code=400, detail="报告名称过长（最多 200 字）。")
        if storage.get_backtest(backtest_id) is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        if not storage.rename_backtest(backtest_id, name):
            raise HTTPException(status_code=404, detail="回测不存在")
        return {"id": backtest_id, "name": name}

    @application.get("/api/backtests/{backtest_id}")
    def backtest(backtest_id: str):
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        # 旧报告离线补齐轮次盈亏分腿（幂等）；必须在 _slim_records 抽走 rounds 之前。
        _decompose_report_rounds(report)
        # v4.0.4 前的 data_info.daily_source 是适配层标签（quan_parquet），不区分
        # quan / ths。注入修正值供详情页展示；原始字段保留不动以便追溯历史快照。
        data_info = report.get("data_info")
        if isinstance(data_info, dict):
            data_info["daily_source_resolved"] = resolve_daily_source(report)
        return _slim_records(
            _slim_rotation_trail(
                _ensure_exposure_breakdown(
                    _ensure_equity_incl_withdrawal(
                        _ensure_beta_win_rate(_ensure_extended_metrics(_ensure_monthly(report)))
                    )
                )
            )
        )

    @application.get("/api/backtests/{backtest_id}/rolling-3y")
    def backtest_rolling_3y(
        backtest_id: str,
        years: int = Query(3, ge=1, le=20, description="滚动窗口年数，默认 3 年"),
    ):
        """滚动 N 年收益率序列（默认 3 年，TWR 口径）：点开报告查看详情时按此展示。

        从报告已持久化的 equity_curve + withdrawals 离线派生，不重跑回测；与列表
        「当前滚动3年」列共用 ``rolling_3y_returns``（单一真相源，口径一致）。
        TWR 口径把提现加回，避免提现日负台阶压低滚动收益。窗口按自然年回溯到最近交易日。
        """
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        equity_curve = report.get("equity_curve") or []
        withdrawals = report.get("withdrawals") if isinstance(report.get("withdrawals"), list) else None
        items = rolling_3y_returns(equity_curve, withdrawals, years=years)
        return {
            "years": years,
            "caliber": "TWR",
            "items": items,
            "current_return": items[-1]["return_rate"] if items else None,
        }

    @application.get("/api/backtests/{backtest_id}/perf-logs")
    def backtest_perf_logs(backtest_id: str):
        """回测耗时日志：逐 operation 聚合 + 慢样本明细，按 total_ms 降序。

        旧报告（埋点上线前跑的）没有耗时行，返回 ``{logs: [], total_ms: 0}`` 而非 404，
        前端独立页面据此展示空态。
        """
        logs = storage.list_perf_logs(backtest_id)
        total_ms = sum(float(item.get("total_ms") or 0.0) for item in logs)
        return {"logs": logs, "total_ms": total_ms}

    @application.get("/api/backtests/{backtest_id}/rotation-trail")
    def backtest_rotation_trail(
        backtest_id: str,
        params: tuple[int, int] = Depends(page_params),
        collapse_waiting: bool = Query(
            False, description="是否把连续同因的空仓日合并成区间行（前端表格默认 true，原始逐日传 false）",
        ),
    ):
        """换票轨迹分页：后台切片返回，支持上下页 / 跳转 / 自定义页大小。

        读时派生（不落库）：用报告里的 rounds 补轮次收益 / 持有交易日 / 建仓延迟 /
        退出原因；``collapse_waiting=true`` 时把连续同因空仓合并成区间（线上 5 年报告
        278 条 → 48 行）。响应附带 ``summary`` 汇总块，供面板顶部统计。
        """
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        info = report.get("data_info") or {}
        raw = info.get("rotation_trail") or []
        trading_dates = [str(point.get("date")) for point in (report.get("equity_curve") or [])]
        # 明细页/轨迹共用：旧报告先离线补齐轮次分腿，再派生轨迹行。
        rounds = _decompose_report_rounds(report) or (report.get("rounds") or [])
        enriched = enrich_trail(raw, rounds, trading_dates)
        # 传 beta 汇总（含逐笔 fills）+ equity_curve 的 {date: beta_value}：给 BETA_SPAN
        # 区间行按「资本账户法」补「本轮收益率 / 净盈亏」（段初前收市值 + 段内买卖 +
        # 段末市值），不再只算已实现 pnl。旧报告 equity_curve 没有 beta_value 字段时
        # mapping 留空 → 回退原来的已实现口径，向后兼容。
        curve_points = report.get("equity_curve") or []
        has_beta_value = any(point.get("beta_value") is not None for point in curve_points)
        beta_values = {
            str(point.get("date"))[:10]: float(point.get("beta_value") or 0.0)
            for point in curve_points
        } if has_beta_value else {}
        items = (
            collapse_waiting_spans(
                enriched, beta=info.get("beta"), beta_values=beta_values,
            )
            if collapse_waiting else enriched
        )
        page, page_size = params
        body = paginate(items, page=page, page_size=page_size)
        body["summary"] = aggregate_trail(
            enriched, len(trading_dates), beta=info.get("beta"),
        )
        return body

    @application.get("/api/backtests/{backtest_id}/repo-daily")
    def backtest_repo_daily(
        backtest_id: str,
        params: tuple[int, int] = Depends(page_params),
        month: str | None = Query(
            None, description="按自然月过滤，格式 YYYY-MM（如 2026-03）；不传返回全部计提日",
        ),
    ):
        """闲置资金逆回购逐日计提明细（分页）：从报告 ``equity_curve`` 取 ``repo_income``
        有值的交易日，返回 ``{date, idle_cash, rate, income}``。

        仅开启逆回购的回测才有计提日；关闭时（或旧报告）返回空列表。``month`` 为
        YYYY-MM 时只下发该自然月。旧报告 equity_curve 无 ``repo_income`` 键 → 空，
        向后兼容。404 当回测不存在；page/page_size 非法 422（``page_params`` 校验）。
        """
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        month_filter = (month or "").strip()
        if month_filter and (len(month_filter) != 7 or month_filter[4] != "-"):
            raise HTTPException(status_code=422, detail="month 需为 YYYY-MM 格式（如 2026-03）")
        rows: list[dict[str, Any]] = []
        for point in (report.get("equity_curve") or []):
            income = point.get("repo_income")
            if income is None:
                continue
            day = str(point.get("date") or "")[:10]
            if month_filter and not day.startswith(month_filter):
                continue
            rows.append({
                "date": day,
                "idle_cash": money(point.get("repo_idle") or 0.0),
                "rate": float(point.get("repo_rate") or 0.0),
                "income": money(income),
            })
        page, page_size = params
        return paginate(rows, page=page, page_size=page_size)

    @application.get("/api/backtests/{backtest_id}/records/{kind}")
    def backtest_records(
        backtest_id: str,
        kind: Literal["trades", "orders", "rounds", "events", "withdrawals"],
        params: tuple[int, int] = Depends(page_params),
        symbol: str | None = Query(None, description="按标的过滤：子串匹配，如 688200 / sh.688200"),
        purpose: str | None = Query(None, description="按用途过滤：枚举（PERMANENT/T/BETA/RT）或中文标签（永久仓/T仓/ETF对冲/逆T），全等匹配"),
        side: str | None = Query(None, description="按方向过滤：BUY / SELL（大小写不敏感）"),
        round: str | None = Query(None, description="按轮次过滤：成交行 round_id 全等匹配，如 R001"),
        reason: str | None = Query(None, description="按退出/操作原因过滤：子串匹配，如 最大持仓 / 止盈降至"),
    ):
        """成交明细 / 委托记录 / 已结束轮次 / 事件 分页：后台切片返回。

        主报告已瘦身不含全量明细（只留 ``*_total``），这里按页下发，
        避免长回测一次性传输 / 渲染成千上万行导致 REPORT 卡顿。

        支持可选 ``symbol``（子串）/ ``purpose``（枚举或中文标签，全等）/
        ``side``（BUY/SELL，全等）/ ``round``（round_id 全等，如 R001）/
        ``reason``（退出/操作原因子串）组合过滤
        （条件间 AND），过滤在切片前完成，``total`` 反映过滤后条数。
        ``kind=trades`` 时额外返回 ``facets``
        （各用途 / 方向 / 退出原因条数，按「剔除自身条件、其余条件生效」口径计算），
        供前端筛选下拉展示条数并禁用 0 条选项。
        """
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        if kind == "rounds":
            # 轮次卡片/明细展示盈亏分腿：旧报告读取时离线补齐（幂等）。
            rows = _decompose_report_rounds(report)
        else:
            rows = report.get(kind) or []
        symbol_q = (symbol or "").strip().lower()
        purpose_q = ""
        if (purpose or "").strip():
            normalized_purpose = _normalize_purpose(purpose)
            if normalized_purpose is None:
                raise HTTPException(
                    status_code=422,
                    detail="purpose 需为 PERMANENT/T/BETA/RT 或中文标签（永久仓/T仓/ETF对冲/逆T）",
                )
            purpose_q = normalized_purpose
        side_q = ""
        if (side or "").strip():
            normalized_side = _normalize_side(side)
            if normalized_side is None:
                raise HTTPException(status_code=422, detail="side 需为 BUY 或 SELL")
            side_q = normalized_side
        round_q = (round or "").strip()
        reason_q = (reason or "").strip().lower()
        filtered = _filter_records(
            rows, symbol_q=symbol_q, purpose_q=purpose_q, side_q=side_q, round_q=round_q, reason_q=reason_q,
        )
        page, page_size = params
        body = paginate(filtered, page=page, page_size=page_size)
        if kind == "trades":
            body["facets"] = _facet_counts(
                rows, symbol_q=symbol_q, purpose_q=purpose_q, side_q=side_q, reason_q=reason_q,
            )
        return body

    @application.get("/api/backtests/{backtest_id}/export")
    def export_backtest(backtest_id: str, kind: Literal["trades", "orders", "trail"]):
        report = storage.get_backtest(backtest_id)
        if report is None:
            raise HTTPException(status_code=404, detail="回测不存在")
        if kind == "trail":
            # 轨迹导出与面板同口径派生（轮次收益 / 持有交易日 / 建仓延迟），
            # 但保留原始逐日粒度（便于 Excel 透视空仓天数），不合并区间。
            info = report.get("data_info") or {}
            trading_dates = [str(point.get("date")) for point in (report.get("equity_curve") or [])]
            rounds = _decompose_report_rounds(report) or (report.get("rounds") or [])
            rows = flatten_for_csv(enrich_trail(
                info.get("rotation_trail") or [], rounds, trading_dates,
            ))
            fields = list(TRAIL_CSV_FIELDS)
        else:
            rows = report[kind]
            fields = list(rows[0].keys()) if rows else (["id", "order_id", "symbol", "side", "quantity", "price"] if kind == "trades" else ["id", "symbol", "side", "quantity", "status"])
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            content=output.getvalue().encode("utf-8-sig"), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{backtest_id}_{kind}.csv"'},
        )

    @application.post("/api/paper/accounts")
    def create_paper_account(request: PaperAccountRequest):
        # 单账户收敛：API 层禁止再建第二个模拟账户，避免产生前端看不见的后台自动策略账户。
        # 底层 storage / BrokerAccount 仍支持多账户隔离（存量账户在途不受影响）。
        existing = storage.list_paper()
        if existing:
            first = existing[0]
            name = str(first.get("name") or "") or str(first.get("id") or "")[:8]
            raise HTTPException(
                status_code=409,
                detail=(
                    f"单账户模式：当前已有模拟账户「{name}」，不能新建第二个账户。"
                    "请使用「重置虚拟账户」，或在选股页点「一键带入」更新当前账户。"
                ),
            )
        if request.dataset_id:
            get_dataset(request.dataset_id)
        # E75 基线 patch 打底，显式 config 优先覆盖（前端整份表单回传时以其为准）；
        # 无显式 config 的 API 直调也拿到回测同口径默认值。
        raw = {**PAPER_DEFAULT_CONFIG_PATCH, **(request.config or {})}
        account = BrokerAccount(
            initial_cash=request.initial_cash, name=request.name,
            config=resolve_config(raw, request.fees), dataset_id=request.dataset_id,
        )
        account.auto_strategy = request.auto_strategy
        return save_paper(account)

    @application.get("/api/paper/accounts/current")
    def current_paper_account():
        state = storage.latest_paper()
        if state is None:
            account = BrokerAccount(config=StrategyConfig.from_dict({
                **load_fee_config().to_strategy_patch(), **PAPER_DEFAULT_CONFIG_PATCH,
            }))
            return save_paper(account)
        return _paper_state_response(BrokerAccount.from_dict(state))

    @application.get("/api/paper/accounts/{account_id}")
    def paper_account(account_id: str):
        return _paper_state_response(get_paper(account_id))

    # -- 读时派生指标（阶段 1） ------------------------------------------
    # 刻意不放进轮询用的 to_dict()：账户 payload 每 15 秒全量拉一次，指标
    # （尤其 max_invested 要重放成交流水）只在用户查看时按需计算，避免轮询变重。
    @application.get("/api/paper/accounts/{account_id}/metrics")
    def paper_account_metrics_endpoint(account_id: str):
        account = get_paper(account_id)
        # 逆回购累计收益 repo_income_total 取自逐日净值（当日最后一条）的 repo_income 合计；
        # 无净值快照时为空曲线 → 0.0（与回测 performance_metrics 同口径）。
        equity_curve = storage.list_paper_equity_daily(account_id)
        return {
            "metrics": paper_account_metrics(account, equity_curve),
            "derived_from": "cashflow",
            "note": "除逆回购累计收益 repo_income_total（取逐日净值）外，不含依赖逐日净值的指标（回撤/夏普/波动/Calmar/水下/敞口/空仓占比/每月盈亏），待净值落库后补齐",
        }

    @application.get("/api/paper/accounts/{account_id}/beta")
    def paper_account_beta_endpoint(account_id: str):
        """ETF beta 腿摘要：与回测 data_info.beta 同键名同口径（不含覆盖区间字段）。"""
        account = get_paper(account_id)
        return {"beta": paper_beta_summary(account), "derived_from": "cashflow"}

    # -- 轮次明细 / 策略指标 / 策略开关（阶段 3） --------------------------
    def _paper_round_trading_dates(
        account: BrokerAccount, equity_curve: list[dict[str, Any]],
    ) -> list[str] | None:
        """构造覆盖各轮次区间的升序交易日历，供 ``paper_rounds`` 按交易日计持有天数。

        区间 = 各轮最早成交日（≈建仓日）→ 最后净值日（无净值时今天）。日历不可用
        （quan_store 缺失 / 无候选日 / trade_days 异常）时返回 None，由 ``paper_rounds``
        内部降级为按净值快照日期计数（旧行为）。
        """
        quan = application.state.quan_store
        if quan is None:
            return None
        fill_dates = [
            str(fill.timestamp)[:10] for fill in (account.trades or [])
            if fill.purpose != "BETA" and fill.timestamp
        ]
        curve_dates = [str(p.get("date")) for p in (equity_curve or []) if p.get("date")]
        candidates = [d for d in fill_dates + curve_dates if d]
        if not candidates:
            return None
        start = min(candidates)
        end = max(curve_dates) if curve_dates else datetime.now().strftime("%Y-%m-%d")
        # 兜底：OPEN 轮 as_of 可能晚于最后净值日（盘后新成交、日历未更新），end 取两者较大值
        end = max(end, datetime.now().strftime("%Y-%m-%d"))
        try:
            return quan.trade_days(start, end)
        except Exception:  # noqa: BLE001 - 日历异常按不可用降级
            return None

    @application.get("/api/paper/accounts/{account_id}/rounds")
    def paper_rounds_endpoint(
        account_id: str, params: tuple[int, int] = Depends(page_params),
    ):
        """轮次明细（后台分页）：字段与回测 ``rounds`` 同构（含三腿分拆与执行诊断）。

        ``equity_curve`` 取逐日净值（源 live）；无净值快照时 ``pnl=null``，不会被
        现金流口径硬算成假收益。轮次按「净个股持仓 0→正→0」读时重建，BETA 不切轮。
        """
        account = get_paper(account_id)
        page, page_size = params
        equity_curve = storage.list_paper_equity_daily(account_id)
        rows = paper_rounds(
            account, equity_curve,
            trading_dates=_paper_round_trading_dates(account, equity_curve),
        )
        return paginate(rows, page=page, page_size=page_size)

    @application.get("/api/paper/accounts/{account_id}/rounds/summary")
    def paper_rounds_summary_endpoint(account_id: str):
        """策略指标汇总：胜率 / 盈亏比 / 平均单轮收益 / 加仓与退出原因分布。

        只聚合轮次 + 成交能精确算出的字段，不含任何依赖净值曲线的统计风险指标。
        """
        account = get_paper(account_id)
        equity_curve = storage.list_paper_equity_daily(account_id)
        rows = paper_rounds(
            account, equity_curve,
            trading_dates=_paper_round_trading_dates(account, equity_curve),
        )
        return {
            "strategy_metrics": paper_strategy_metrics(account, rows),
            "derived_from": "rounds",
        }

    @application.get("/api/paper/accounts/{account_id}/switches")
    def paper_switches_endpoint(account_id: str):
        """账户配置快照里的策略开关（架构原则 3：在途账户不回读全局配置）。"""
        return paper_strategy_switches(get_paper(account_id))

    def _paper_records_desc(rows: list[dict], key: str) -> list[dict]:
        """按时间字段倒序；同一时间戳按落库顺序逆序（稳定排序后整体反转）。"""
        return sorted(rows, key=lambda item: str(item.get(key) or ""))[::-1]

    @application.get("/api/paper/accounts/{account_id}/orders")
    def paper_account_orders(
        account_id: str, params: tuple[int, int] = Depends(page_params),
    ):
        """委托记录（后台分页，按 created_at 倒序）。"""
        account = get_paper(account_id)
        page, page_size = params
        rows = _paper_records_desc([order.to_dict() for order in account.orders], "created_at")
        return paginate(rows, page=page, page_size=page_size)

    @application.get("/api/paper/accounts/{account_id}/trades")
    def paper_account_trades(
        account_id: str, params: tuple[int, int] = Depends(page_params),
    ):
        """成交记录（后台分页，按 timestamp 倒序）。"""
        account = get_paper(account_id)
        page, page_size = params
        rows = _paper_records_desc([fill.to_dict() for fill in account.trades], "timestamp")
        return paginate(rows, page=page, page_size=page_size)

    @application.get("/api/paper/accounts/{account_id}/withdrawals")
    def paper_account_withdrawals(
        account_id: str, params: tuple[int, int] = Depends(page_params),
    ):
        """提现记录（后台分页，按 date 倒序；同日多笔按落库顺序逆序）。"""
        account = get_paper(account_id)
        page, page_size = params
        rows = _paper_records_desc([item.to_dict() for item in account.withdrawals], "date")
        return paginate(rows, page=page, page_size=page_size)

    @application.get("/api/paper/accounts/{account_id}/equity")
    def paper_equity_history(
        account_id: str,
        source: Literal["live", "replay"] = "live",
        start: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        end: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    ):
        """模拟盘逐日净值（字段与回测 ``equity_curve`` 对齐）。

        - ``items``：每交易日取当日最后一条快照（date 升序），不是逐笔原始行；
        - ``coverage``：该 source 已落库的**完整**覆盖区间 ``{start, end, count}``
          （按交易日），前端可标注「自 YYYY-MM-DD 起，样本 N 天」。历史账户不回补，
          区间从第一次落库那天开始；跨日首条不补齐，由消费方决定是否 forward-fill；
        - ``source=replay`` 只返回 /advance 缓存回放行，默认 live 序列不含回放数据。

        账户不存在 → 404；source 非法 / start、end 格式非法 / start > end → 422。
        """
        get_paper(account_id)  # 账户不存在时抛 404
        if start and end and start > end:
            raise HTTPException(status_code=422, detail="start 不能晚于 end")
        items = storage.list_paper_equity_daily(
            account_id, source=source, start=start, end=end,
        )
        return {
            "items": items,
            "source": source,
            "count": len(items),
            "coverage": storage.paper_equity_coverage(account_id, source=source),
        }

    @application.post("/api/paper/accounts/{account_id}/reset")
    def reset_paper_account(account_id: str):
        previous = get_paper(account_id)
        # reset = 重开账户（同一 account_id、初始资金归位）：旧订单/成交/轮次与旧净值
        # 序列对当前账户都无意义，一并清空。轮次没有独立表，由成交流水读时重建
        # （paper_analytics.paper_rounds），所以删账本 + 删净值后轮次（含 R001/R002
        # 这类已结束轮次）自然消失，无需归档。
        # 账本必须删而不是只做显示层过滤：新账户 _next_order_number 从 1 重新开始，
        # 旧行主键 f"{account_id}:{order_id}" 还在会让 save_paper 的 INSERT OR IGNORE
        # 静默吞掉重置后同号的新订单/新成交，账本从此丢数据。
        # reset 本身不写快照，先删后建不会误删新账户数据。
        clear_paper_history(account_id)
        account = BrokerAccount(
            initial_cash=previous.initial_cash, name=previous.name,
            config=previous.config, account_id=previous.id, dataset_id=previous.dataset_id,
        )
        account.auto_strategy = previous.auto_strategy
        # 重置账户保留轮动配置与最近一次筛选快照，但回到「未开始」状态。
        account.rotation_enabled = previous.rotation_enabled
        account.rotation_pool = [dict(item) for item in previous.rotation_pool]
        account.rotation_run_id = previous.rotation_run_id
        account.rotation_config = dict(previous.rotation_config)
        account.rotation_last_run_id = previous.rotation_last_run_id
        account.rotation_last_screen = dict(previous.rotation_last_screen)
        account.rotation_last_attempt_date = None  # 重置后同一天也能重新筛选
        account.rotation_index = -1
        account.rotation_waiting = False
        account.rotation_pending_advance = False
        account.rotation_note = ""
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/fees")
    def apply_paper_fees(account_id: str, request: AccountFeesRequest):
        """把费用配置同步到已存在的账户；仅影响此后成交，不追溯历史记账。"""
        account = get_paper(account_id)
        fees = merge_fees(request.fees)
        for key, value in fees.to_strategy_patch().items():
            setattr(account.config, key, value)
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/config")
    def apply_paper_config(account_id: str, request: AccountConfigRequest):
        """局部更新模拟账户的策略配置（非费率）；下一根 K 线起的新操作立刻生效。

        策略每根 K 线都从 account.config 读取（如做T净利止盈 t_target_net_spread、
        T+1截止 t_exit_cutoff），因此改完无需重启或重建账户。费率字段请走 /fees 端点，这里不收。
        """
        account = get_paper(account_id)
        patch = request.model_dump(exclude_none=True)
        if not patch:
            raise HTTPException(status_code=400, detail="没有要更新的配置字段")
        # 补位 ETF 开启但标的为空：显式拒绝（400）。注意 StrategyConfig.from_dict 为兼容
        # 旧 weak_trend 快照会把该组合静默归一为「关闭」，这里在合并后、from_dict 之前
        # 先拦下，避免用户「开了开关却没选标的」被悄悄关掉而无感知。
        if patch.get("etf_defensive_enabled") and not (
            patch.get("etf_defensive_symbols")
            if "etf_defensive_symbols" in patch
            else account.config.etf_defensive_symbols
        ):
            raise HTTPException(
                status_code=400,
                detail="cash_parking 模式必须至少勾选一只补位 ETF（etf_defensive_symbols）",
            )
        # 只放行策略字段：AccountConfigRequest 已 extra="forbid" 且不含费率键，
        # 这里再过一遍 from_dict 兜底（未知键会抛 ValueError → 400）。
        try:
            updated = StrategyConfig.from_dict({**account.config.to_dict(), **patch})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        account.config = updated
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/apply-config")
    def apply_backtest_config(account_id: str, request: ApplyConfigRequest):
        """把回测配置整套应用到模拟账户（策略字段 + 费率）；下一根 K 起的新操作生效。

        回测页调参验证后一键同步到模拟盘当前账户，免去手动重配。数据结构与回测提交
        一致：config（策略字段，前端已 strip 费率）+ fees（万分之）。两者合并成完整
        StrategyConfig 整体覆盖账户 config；不追溯历史记账，与既有 config/fees 端点
        口径一致。空 config 且空 fees → 400。

        合并基准是「账户当前 config」，不是 StrategyConfig() 硬编码默认：未提交的字段
        保留账户原值（否则 enable_t / 滑点模型 / 序列金额等会被悄悄重置成默认值）。
        费率在账户当前费率上覆盖本次 fees（万分之 → 小数比例），缺省项保留账户原值。
        """
        account = get_paper(account_id)
        if not request.config and not request.fees:
            raise HTTPException(status_code=400, detail="没有要应用的配置字段")
        base = account.config.to_dict()
        fee_patch: dict = {}
        if request.fees:
            current_fees = FeeConfig.from_strategy(account.config).to_dict()
            current_fees.update(request.fees)
            fee_patch = FeeConfig.from_dict(current_fees).to_strategy_patch()
        # 账户当前配置打底 → 本次策略字段覆盖 → 本次费率最高优先级（与回测「fees 单独覆盖费率」一致）。
        merged = {**base, **request.config, **fee_patch}
        try:
            updated = StrategyConfig.from_dict(merged)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        account.config = updated
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/auto-strategy")
    def set_paper_auto_strategy(account_id: str, request: AutoStrategyRequest):
        account = get_paper(account_id)
        account.auto_strategy = request.enabled
        if not request.enabled:
            # 关闭=暂停调度，不是「结束本轮」：strategy_state 是「本轮进行到哪一步」
            # 的事实记录，清空会让有持仓的账户重开后永远无法加仓/触发 A3/超期降阈
            # 止盈（64f692bb 卡死事故，回归测试 test_auto_strategy_toggle_keeps_round_state）。
            # 要重新开一轮：平仓归零后自动 reset_round，或 POST /reset 整账户重置。
            account.armed_state = "OFF"
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/rotation")
    def set_paper_rotation(account_id: str, request: RotationRequest):
        account = get_paper(account_id)
        if request.run_id:
            run = storage.get_screener_run(request.run_id)
            if run is None:
                raise HTTPException(status_code=404, detail="选股运行不存在")
            # 轮动 v2：启用时记录该次选股配置/快照，池=最新候选，序号=first。
            # 若账户已持有某标的（尚未清仓），当前轮动标的必须指向它，
            # 否则该持仓清仓后的 tick 标的不等于 current_symbol，永远不会触发重筛。
            held_symbol = next(
                (symbol for symbol, position in account.positions.items() if position.stock_qty > 0),
                None,
            )
            set_rotation_from_run(
                account, run, enabled=request.enabled, current_symbol=held_symbol,
            )
            if request.pool is not None:
                # pool 显式给出时优先用它覆盖候选摘要（保留上面记录的配置/快照）。
                set_rotation_pool(
                    account, normalize_rotation_pool(request.pool),
                    run_id=request.run_id, enabled=request.enabled,
                )
        elif request.pool is not None:
            set_rotation_pool(
                account, normalize_rotation_pool(request.pool),
                run_id=account.rotation_run_id,
                enabled=request.enabled,
            )
        else:
            account.rotation_enabled = request.enabled
            account.rotation_pending_advance = False
            if not request.enabled:
                account.rotation_waiting = False
                account.rotation_note = ""
            # 仅开关：保留旋转配置与最近筛选快照（disabled 也保留）。
        return save_paper(account)

    @application.get("/api/trading-rules")
    def trading_rules_all():
        """六板块规则全表 + 未建模清单，供规则面板与选股带入参考。"""
        return {
            "boards": [item.to_dict() for item in all_board_rules()],
            "not_modeled": list(NOT_MODELED),
        }

    @application.get("/api/trading-rules/{symbol}")
    def trading_rules(symbol: str):
        """按标的返回其板块交易规则；合成标的回退旧口径并显式标注。"""
        try:
            code = standard_symbol(symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        board = board_of(code)
        rules = rules_for(code)
        reference = 0.0
        try:
            _, bar = application.state.market_service.fetch_quote(code)
            reference = bar.close
        except (ValueError, requests.RequestException):
            reference = 0.0
        cage = price_cage_bounds(code, reference) if reference > 0 else None
        return {
            "symbol": code,
            "board": board or rules.board,
            "is_modeled_board": bool(board),
            "rules": rules.to_dict(),
            "price_cage": {"lower": cage[0], "upper": cage[1], "reference_price": price(reference)} if cage else None,
            "not_modeled": list(NOT_MODELED),
        }

    @application.post("/api/paper/accounts/{account_id}/orders")
    def create_paper_order(account_id: str, request: PaperOrderRequest):
        account = get_paper(account_id)
        order = account.submit(OrderRequest(
            symbol=standard_symbol(request.symbol), side=request.side,
            order_type=request.order_type, quantity=request.quantity,
            limit_price=request.limit_price, purpose=request.purpose,
            execution_mode="NEXT_BAR", reason="模拟手工单",
        ), utc_now())
        # 不合规申报（板块数量/单笔上限/T+1 可卖）转 400 + 具体原因，且不落库，
        # 避免前端把被拒单误当成已挂单。合法订单才持久化账户。
        if order.status == "REJECTED":
            raise HTTPException(status_code=400, detail=order.message or "委托被拒绝")
        save_paper(account)
        # 手工委托同样是一条信号：推「拟买入/拟卖出」，成交后由 apply_bar 推确认卡片。
        feishu.notify_orders(account, [order], notify=True)
        return {"order": order.to_dict(), "account": _paper_state_response(account)}

    @application.post("/api/paper/accounts/{account_id}/orders/{order_id}/cancel")
    def cancel_paper_order(account_id: str, order_id: str):
        state = storage.find_paper_by_order(order_id, account_id)
        if state is None:
            raise HTTPException(status_code=404, detail="订单不存在或不属于该账户")
        account = BrokerAccount.from_dict(state)
        if not account.cancel(order_id):
            raise HTTPException(status_code=400, detail="订单已结束，无法撤销")
        return save_paper(account)

    @application.post("/api/paper/orders/{order_id}/cancel")
    def cancel_paper_order_without_account(order_id: str):
        """旧端点不再接受无账户撤单；本地单号跨账户重复时无法判断归属。"""
        raise HTTPException(
            status_code=400,
            detail=f"撤单必须指定账户：/api/paper/accounts/{{account_id}}/orders/{order_id}/cancel",
        )

    @application.post("/api/paper/accounts/{account_id}/ticks")
    def paper_tick(account_id: str, request: TickRequest):
        account = get_paper(account_id)
        timestamp = request.timestamp.replace("Z", "+00:00")
        parsed = __import__("datetime").datetime.fromisoformat(timestamp)
        if parsed.tzinfo is not None:
            parsed = parsed.replace(tzinfo=None)
        bar = Bar(
            timestamp=parsed, symbol=standard_symbol(request.symbol), open=request.open,
            high=request.high, low=request.low, close=request.close,
            volume=request.volume, amount=money(request.amount if request.amount is not None else request.close * request.volume),
            timeframe="tick", turnover_rate=request.turnover_rate,
            prev_close=request.prev_close, bid=request.bid, ask=request.ask,
        )
        if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(bar.open, bar.close, bar.high):
            raise ValueError("tick OHLC关系不合法")
        # 手工 tick 与 live-tick 同一日终口径：15:00 后（或日线 bar）视为日终，
        # 由 apply_bar 的日终分支落一条 live 净值快照。
        apply_bar(account, bar, daily_close=is_daily_close_bar(bar), source="live")
        return save_paper(account)

    @application.post("/api/paper/accounts/{account_id}/live-tick")
    def paper_live_tick(account_id: str, request: LiveTickRequest):
        account = get_paper(account_id)
        with tick_lock:
            try:
                perform_live_tick(account, request.symbol)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except requests.RequestException:
                raise HTTPException(status_code=502, detail="腾讯实时行情请求失败")
            return _paper_state_response(account)

    @application.post("/api/paper/accounts/{account_id}/advance")
    def advance_paper(account_id: str, request: AdvanceRequest):
        account = get_paper(account_id)
        if not account.dataset_id:
            raise ValueError("账户未绑定dataset_id")
        bars = load_dataset(account.dataset_id)
        bound_dataset = get_dataset(account.dataset_id)
        daily_history: list[Bar] = []
        index_history: list[Bar] = []
        if account.auto_strategy:
            if bound_dataset.timeframe == "daily":
                daily_history = bars
                index_dataset = next((
                    item for item in storage.list_datasets()
                    if item.timeframe == "daily" and item.symbol in {"sh.000688", "sz.399006"}
                ), None)
                if index_dataset is not None:
                    index_history = read_csv_bars(index_dataset.file_path, "daily", index_dataset.symbol)
            else:
                daily_dataset = next(
                    (item for item in storage.list_datasets()
                     if is_daily_dataset(item, bound_dataset.symbol)),
                    None,
                )
                index_dataset = next((
                    item for item in storage.list_datasets()
                    if item.timeframe == "daily" and item.symbol in {"sh.000688", "sz.399006"}
                ), None)
                if daily_dataset is not None:
                    daily_history = read_csv_bars(daily_dataset.file_path, "daily", daily_dataset.symbol)
                if index_dataset is not None:
                    index_history = read_csv_bars(index_dataset.file_path, "daily", index_dataset.symbol)
        for _ in range(request.bars):
            if account.cursor >= len(bars):
                account.status = "COMPLETED"
                break
            bar = bars[account.cursor]
            next_bar = bars[account.cursor + 1] if account.cursor + 1 < len(bars) else None
            daily_close = next_bar is None or next_bar.date != bar.date
            # 盘中上下文只取当日 K 线，与回测引擎逐日回放的 recent 口径一致。
            session_start = account.cursor
            while session_start > 0 and bars[session_start - 1].date == bar.date:
                session_start -= 1
            recent = bars[session_start:account.cursor + 1]
            # /advance 是真实的账户状态推进（会改并持久化 positions/cash/cursor），
            # 日终净值随状态落 live 序列，与 live-tick 路径一致；否则「选股带入」这类
            # 只靠 advance 驱动的账户，live 净值序列永远为空，pnl/持有交易日全废。
            # 回放一次可推多根 bar，成交卡片只按真实 live 信号推送，这里不推。
            apply_bar(
                account, bar, daily_history=daily_history, index_history=index_history,
                recent_bars=recent, daily_close=daily_close, source="live",
                notify=False,
            )
            account.cursor += 1
            account.status = "ACTIVE" if account.cursor < len(bars) else "COMPLETED"
        return save_paper(account)

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8010, reload=False)
