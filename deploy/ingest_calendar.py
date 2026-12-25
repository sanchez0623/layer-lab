#!/usr/bin/env python3
"""交易日历补全与目标交易日判定（THS 日线 / 5m 两槽共享，宿主机 standalone）。

2026-12-25 故障复盘
-------------------
``trade_calendar.parquet`` 只到 2026-12-22（原 quan 夜跑维护，摘除后无人更新）。
两夜脚本用 ``prev_trading_day(open_days, today)`` 算目标日 → 永远得到 12-22，
于是 12-24 / 12-25 每晚都命中「同目标日已发布，跳过」，数据停更两天。

职责
----
1. ``ensure_trade_calendar``：保证 parquet 覆盖「今天 + 未来若干天」。
   - 已覆盖（max >= today + min_future_days）→ 不联网直接返回；
   - 否则依次刷新：fuyao 交易日历（权威、含未来，key 取环境变量或数据卷文件）
     → baostock ``query_trade_dates``（只覆盖当年）；
   - 两源都失败 → 不落盘，用「工作日近似」临时补到 today 并打 WARN，避免永远卡死。
2. ``resolve_target_end``：最近一个**已收盘**交易日——交易日在 15:05 之后算已收盘
   （当天夜跑 21:00 取当天），盘中/盘前取上一交易日，周末节假日自动顺延。
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

import polars as pl

DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"
TRADING_DAYS_PATH = "/api/a-share/calendar/trading-days"
KEY_ENV_NAMES = ("FUYAO_API_KEY", "THS_API_KEY")
KEY_FILE_CANDIDATES = (
    "/var/lib/docker/volumes/deploy_layerlab-data/_data/fuyao_api_key",
)
MIN_FUTURE_DAYS = 7      # 只要覆盖到 today+7 就不联网，避免每小时 cron 都打 API
HORIZON_DAYS = 30        # 刷新时向后取 30 天（覆盖长假）
REQUEST_TIMEOUT = 8.0


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------------------
# 读 / 写 parquet（只存开市日，is_open 恒为 1）
# ---------------------------------------------------------------------------


def read_open_days(calendar: Path) -> list[str]:
    if not calendar.exists():
        return []
    df = (pl.scan_parquet(calendar)
          .filter(pl.col("is_open") == 1)
          .select("date").collect())
    return sorted({str(d)[:10] for d in df["date"].to_list()})


def write_open_days(calendar: Path, days: Sequence[str]) -> None:
    ordered = sorted({str(d)[:10] for d in days})
    frame = pl.DataFrame({"date": ordered, "is_open": [1] * len(ordered)},
                         schema={"date": pl.String, "is_open": pl.Int64})
    tmp = calendar.with_name(calendar.name + f".tmp.{os.getpid()}")
    frame.write_parquet(tmp)
    os.replace(tmp, calendar)


# ---------------------------------------------------------------------------
# 交易日历外部源
# ---------------------------------------------------------------------------


def parse_fuyao_open_days(payload: Any) -> list[str]:
    """fuyao 响应 ``{"code":0,"data":{"item":[{"date":"20261223"},...]}}`` → ISO 日期。"""
    if not isinstance(payload, dict):
        raise ValueError("fuyao 响应不是 JSON 对象")
    if int(payload.get("code", -1)) != 0:
        raise ValueError(f"fuyao 返回错误: code={payload.get('code')} "
                         f"message={payload.get('message')}")
    items = (payload.get("data") or {}).get("item") or []
    out: list[str] = []
    for item in items:
        raw = str((item or {}).get("date") or "").strip()
        if len(raw) == 8 and raw.isdigit():
            out.append(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    return sorted(set(out))


def resolve_api_key(data_dir: Path | str | None = None) -> str:
    for name in KEY_ENV_NAMES:
        value = str(os.environ.get(name, "") or "").strip()
        if value:
            return value
    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(Path(data_dir) / "fuyao_api_key")
    candidates.extend(Path(p) for p in KEY_FILE_CANDIDATES)
    for path in candidates:
        try:
            if path.exists():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError:
            continue
    return ""


def fetch_fuyao_open_days(
    start: str, end: str, *, data_dir: Path | str | None = None, timeout: float = REQUEST_TIMEOUT,
) -> list[str]:
    key = resolve_api_key(data_dir)
    if not key:
        raise RuntimeError("缺少 fuyao API Key（FUYAO_API_KEY / THS_API_KEY / fuyao_api_key 文件）")
    base = os.environ.get("FUYAO_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    query = urllib.parse.urlencode({
        "start_date": start.replace("-", ""),
        "end_date": end.replace("-", ""),
    })
    req = urllib.request.Request(f"{base}{TRADING_DAYS_PATH}?{query}",
                                 headers={"X-api-key": key})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 域名
        payload = json.loads(resp.read().decode("utf-8"))
    days = parse_fuyao_open_days(payload)
    if not days:
        raise ValueError("fuyao 返回空交易日序列")
    return days


def fetch_baostock_open_days(start: str, end: str) -> list[str]:
    import baostock as bs  # noqa: PLC0415 - 仅刷新日才加载

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock 登录失败: {lg.error_msg}")
    try:
        rs = bs.query_trade_dates(start_date=start, end_date=end)
        if rs.error_code != "0":
            raise RuntimeError(f"query_trade_dates 失败: {rs.error_msg}")
        out: list[str] = []
        while rs.next():
            row = rs.get_row_data()
            if len(row) >= 2 and str(row[1]) == "1":
                out.append(str(row[0])[:10])
        if not out:
            raise ValueError("baostock 返回空交易日序列")
        return sorted(set(out))
    finally:
        bs.logout()


# ---------------------------------------------------------------------------
# 补全与目标日
# ---------------------------------------------------------------------------


def weekday_fallback_days(last: str, today: str) -> list[str]:
    """``last`` 之后到 ``today``（含）的周一~周五（近似，源都不可用时才用）。"""
    try:
        cursor = date.fromisoformat(last) + timedelta(days=1)
        end = date.fromisoformat(today)
    except ValueError:
        return []
    out: list[str] = []
    while cursor <= end:
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return out


def ensure_trade_calendar(
    calendar: Path,
    *,
    today: str | None = None,
    data_dir: Path | str | None = None,
    min_future_days: int = MIN_FUTURE_DAYS,
    horizon_days: int = HORIZON_DAYS,
    fetchers: Sequence[Callable[[str, str], list[str]]] | None = None,
) -> list[str]:
    """保证日历覆盖今天与未来；返回升序开市日列表。"""
    today_text = today or date.today().isoformat()
    existing = read_open_days(calendar)
    need_until = (date.fromisoformat(today_text) + timedelta(days=min_future_days)).isoformat()
    if existing and existing[-1] >= need_until:
        return existing

    start = ((date.fromisoformat(existing[-1]) - timedelta(days=3)).isoformat()
             if existing else (date.fromisoformat(today_text) - timedelta(days=30)).isoformat())
    end = (date.fromisoformat(today_text) + timedelta(days=horizon_days)).isoformat()
    if fetchers is None:
        ddir = Path(data_dir) if data_dir is not None else calendar.parent
        fetchers = (
            lambda s, e: fetch_fuyao_open_days(s, e, data_dir=ddir),
            fetch_baostock_open_days,
        )
    for fetch in fetchers:
        try:
            got = [str(d)[:10] for d in fetch(start, end)]
            if not got:
                raise ValueError("返回空序列")
        except Exception as exc:  # noqa: BLE001 - 逐源降级
            log(f"WARN 交易日历刷新失败（{getattr(fetch, '__name__', 'fetcher')}）: {exc}")
            continue
        merged = sorted(set(existing) | set(got))
        write_open_days(calendar, merged)
        log(f"trade_calendar 已刷新: +{len(merged) - len(existing)} 开市日, "
            f"覆盖 {merged[0]}..{merged[-1]}")
        return merged

    if existing and existing[-1] < today_text:
        extra = weekday_fallback_days(existing[-1], today_text)
        log(f"WARN 日历源均不可用，临时按工作日近似追加 {len(extra)} 天（不落盘）")
        return sorted(set(existing) | set(extra))
    return existing


def resolve_target_end(
    open_days: Sequence[str],
    now: datetime | None = None,
    *,
    close_hour: int = 15,
    close_minute: int = 5,
) -> str:
    """最近一个**已收盘**交易日（本地时间）。

    - 今天是交易日且已过收盘（默认 15:05）→ 返回今天（21:00 夜跑取当日数据）；
    - 否则返回今天之前最近的交易日（盘中/盘前/周末）。
    """
    current = now or datetime.now()
    today_text = current.date().isoformat()
    if today_text in set(open_days) and (current.hour, current.minute) >= (close_hour, close_minute):
        return today_text
    prior = [d for d in open_days if d < today_text]
    if prior:
        return prior[-1]
    return (current.date() - timedelta(days=1)).isoformat()
