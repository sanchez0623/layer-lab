#!/usr/bin/env python3
"""THS 日线权威主链增量补数（宿主机 python3.11，standalone：polars + baostock）。

职责
----
把 ``/srv/data/quan/history/ths_daily_k_full.parquet`` 按每票缺口增量推进到
最近一个已收盘交易日，并重建服务实读的精简缓存；同时维护 ``stock_basic.parquet``、
``index_daily.parquet`` 与 ``ths_adjustment_factors.parquet`` 的新鲜度/增量。

内存铁律（2026-12-23 服务器 600M cgroup 实测通过）
--------------------------------------------------
**不做全表 unique / sort**。polars 的 ``unique(["thscode","date_ms"])`` 会全量物化
（600M 下 500 行增量也 >10 min 卡死、RSS 580 MB），因此采用：

1. 每块（默认 150 票）拉完缺口后，只在**块内**做 ``unique(["thscode","date_ms"])``，
   写当日小块 parquet；
2. ``pl.concat([scan(基线), *scan(块增量)], how="vertical").sink_parquet(tmp)``
   纯纵向流式重建（不 unique、不 sort）；
3. 在 ``tmp`` 上做六维完整性校验，通过后才 ``os.replace(tmp, dump)`` 原子发布。

成立前提：基线自身按 (thscode, date_ms) 唯一；每票缺口从该票最后日期的**下一个
交易日**开始 ⇒ 基线与增量无重复键；同日重跑先清空旧块目录；date_ms 统一上海零点。

用法
----
    /usr/bin/python3.11 deploy/ths_ingest_daily.py --dry-run
    /usr/bin/python3.11 deploy/ths_ingest_daily.py --scope all
    /usr/bin/python3.11 deploy/ths_ingest_daily.py --scope meta
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

import polars as pl

# 单一真相源：与 backend/app/quan_data.py 共用同一套列映射与上海零点口径。
_REPO_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if _REPO_BACKEND.is_dir() and str(_REPO_BACKEND) not in sys.path:
    sys.path.insert(0, str(_REPO_BACKEND))
from app.ths_schema import (  # noqa: E402
    CACHE_COLUMNS,
    THS_DAILY_COLUMNS,
    build_cache_frame,
    build_ths_frame,
    ms_to_day,
    sh_ms,
    to_bs_code,
)

# 交易日历补全与「已收盘交易日」判定（与 5m 槽共用的单一实现）
_DEPLOY_DIR = Path(__file__).resolve().parent
if str(_DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(_DEPLOY_DIR))
from ingest_calendar import ensure_trade_calendar, resolve_api_key, resolve_target_end  # noqa: E402

HISTORY_DIR = Path("/srv/data/quan/history")
DUMP = HISTORY_DIR / "ths_daily_k_full.parquet"
CACHE_ENV = "WB_THS_DAILY_CACHE"
APPEND_DIR = HISTORY_DIR.parent / ".ths_ingest_append"
STATE_PATH = HISTORY_DIR.parent / ".ths_ingest_state.json"
CURSOR_PATH = HISTORY_DIR.parent / ".ths_ingest_cursor.json"
FACTORS = HISTORY_DIR / "ths_adjustment_factors.parquet"
STOCK_BASIC = HISTORY_DIR / "stock_basic.parquet"
INDEX_DAILY = HISTORY_DIR / "index_daily.parquet"
CALENDAR = HISTORY_DIR / "trade_calendar.parquet"

INDEX_FIELDS = "date,code,open,high,low,close,volume,amount"
TENCENT_DAILY_URL = (
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get"
    "?param={symbol},day,{start},{end},640,qfq"
)

# fuyao 行情 API（与 calendar_api / ingest_calendar 同一 key 源，见 resolve_api_key）。
# 历史 K 线（单标的）与批量（≤10 代码）均走 HTTPS + 显式超时，adjust=none 与 THS
# dump 的 adjusted=none 口径一致，不会像 baostock 那样阻塞挂起占锁（2026-12-31 事故）。
FUYAO_HISTORICAL_URL = (
    "https://fuyao.aicubes.cn/api/a-share/prices/historical"
    "?thscode={thscode}&interval=1d&start={start}&end={end}&adjust=none"
)
FUYAO_BATCH_URL = (
    "https://fuyao.aicubes.cn/api/a-share/prices/historical-batch"
    "?thscodes={thscodes}&interval=1d&start={start}&end={end}&adjust=none"
)
FUYAO_HTTP_TIMEOUT = float(os.environ.get("WB_FUYAO_HTTP_TIMEOUT", "20"))
FUYAO_BATCH_SIZE = 10  # fuyao 批量端点单次上限


def _fuyao_headers() -> dict[str, str]:
    key = resolve_api_key()
    if not key:
        raise RuntimeError("缺少 fuyao API Key（FUYAO_API_KEY / THS_API_KEY / fuyao_api_key 文件）")
    return {"X-api-key": key}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# 单次 baostock 查询超时（秒），可用环境变量覆盖，默认 120s。
# 2026-12-31 事故根因：某只票的查询永久挂起，整轮 ingest 卡死并占住 /tmp/baostock.lock
# 数天，后续所有日线/5m 槽全部被挡（只打「会话锁被占」）。超时后抛 TimeoutError，
# 主循环捕获、标记该票失败、重登并继续——单票挂起不再拖垮整轮、不再占锁数天。
QUERY_TIMEOUT_SECONDS = int(os.environ.get("WB_THS_QUERY_TIMEOUT", "120"))


@contextmanager
def query_timeout(seconds: int = QUERY_TIMEOUT_SECONDS):
    """Linux 主线程超时守卫：``seconds`` 秒内未完成则抛 ``TimeoutError``。

    仅在支持 ``SIGALRM`` 且处于主线程时启用；Windows / 子线程退化为无超时，
    不阻断脚本其它运行方式。超时中断的是 baostock 的阻塞查询（meta 路径仍用
    baostock）；调用方不捕获时异常向上传播、进程退出释放锁，下一整点槽重试。
    """
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_timeout(signum, frame):  # noqa: ARG001
        raise TimeoutError(f"baostock 查询超过 {seconds}s（疑似网络/服务端挂起）")

    previous = signal.signal(signal.SIGALRM, _on_timeout)
    try:
        signal.alarm(seconds)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@dataclass(frozen=True)
class Gap:
    thscode: str
    bs_code: str
    start: str
    end: str
    last_date: str


# ---------------------------------------------------------------------------
# 纯函数（可单测，不依赖 baostock / 网络）
# ---------------------------------------------------------------------------


def read_last_by_code(dump: Path) -> dict[str, str]:
    """只扫两列，拿每票最后一根的日期（上海零点 ms → YYYY-MM-DD）。"""
    lf = pl.scan_parquet(dump).select(["thscode", "date_ms"])
    df = lf.group_by("thscode").agg(pl.col("date_ms").max().alias("max_ms")).collect(engine="streaming")
    return {str(row["thscode"]): ms_to_day(int(row["max_ms"]))
            for row in df.iter_rows(named=True)}


def read_open_days(calendar: Path) -> list[str]:
    if not calendar.exists():
        return []
    df = (pl.scan_parquet(calendar)
          .filter(pl.col("is_open") == 1)
          .select("date").collect())
    return sorted(str(d)[:10] for d in df["date"].to_list())


def prev_trading_day(open_days: Sequence[str], today: str) -> str:
    """最近一个**已收盘**交易日（严格 < today）。"""
    days = [d for d in open_days if d < today]
    return days[-1] if days else (date.fromisoformat(today) - timedelta(days=1)).isoformat()


def next_trading_day_after(last: str, open_days: Sequence[str]) -> str:
    """``last`` 之后第一个交易日；日历缺失时回落到 last + 1 自然日。"""
    for d in open_days:
        if d > last:
            return d
    return (date.fromisoformat(last) + timedelta(days=1)).isoformat()


def plan_gaps(
    last_by_code: dict[str, str],
    target_end: str,
    open_days: Sequence[str],
    *,
    limit: int | None = None,
) -> list[Gap]:
    """按 (last_date asc, thscode asc) 确定性排序；跳过 .BJ（baostock 不支持）与已到末日的票。"""
    ordered = sorted(last_by_code.items(), key=lambda kv: (kv[1], kv[0]))
    gaps: list[Gap] = []
    for thscode, last in ordered:
        bs_code = to_bs_code(thscode)
        if bs_code is None or last >= target_end:
            continue
        start = next_trading_day_after(last, open_days)
        if start > target_end:
            continue
        gaps.append(Gap(thscode, bs_code, start, target_end, last))
        if limit is not None and len(gaps) >= limit:
            break
    return gaps


def build_ths_chunk(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """baostock 原始行 → THS dump schema，块内按 (thscode, date_ms) 去重。"""
    if not rows:
        return pl.DataFrame(schema={c: pl.String for c in ("code", "date", "open", "high", "low", "close", "volume", "amount")})
    raw = pl.DataFrame(rows)
    return (build_ths_frame(raw.lazy())
            .unique(subset=["thscode", "date_ms"], keep="last")
            .sort(["thscode", "date_ms"])
            .collect())


def write_chunk_part(frame: pl.DataFrame, append_dir: Path, chunk_idx: int) -> Path | None:
    """把单块增量写成独立小块 parquet（原子发布，重跑先覆盖）。"""
    if frame.is_empty():
        return None
    append_dir.mkdir(parents=True, exist_ok=True)
    out = append_dir / f"chunk_{chunk_idx:05d}.parquet"
    tmp = out.with_name(out.name + f".tmp.{os.getpid()}")
    frame.lazy().sink_parquet(tmp)
    os.replace(tmp, out)
    return out


def merge_into_dump(dump: Path, parts: Sequence[Path], tmp: Path) -> None:
    """纯纵向流式拼接（全表不 unique / 不 sort），直接 sink_parquet 到 tmp。"""
    lfs = [pl.scan_parquet(dump)] + [pl.scan_parquet(p) for p in parts]
    pl.concat(lfs, how="vertical").sink_parquet(tmp)


def assert_cache_target(cache: Path) -> None:
    """缓存落点父目录必须存在且可写；否则 fail-fast，不允许「写失败但脚本成功」。"""
    if not cache.parent.is_dir() or not os.access(cache.parent, os.W_OK):
        raise RuntimeError(
            f"THS 缓存落点不可写: {cache}（parent={cache.parent}）；"
            "请通过 WB_THS_DAILY_CACHE 显式指向容器实读 volume 的 Mountpoint"
        )


def rebuild_cache(dump: Path, cache: Path, tmp: Path) -> None:
    """用单一真相源映射重建精简缓存，流式写出 + 原子替换。"""
    assert_cache_target(cache)
    build_cache_frame(pl.scan_parquet(dump)).sink_parquet(tmp)
    os.replace(tmp, cache)


def check_candidate(
    candidate: Path,
    *,
    before: dict[str, Any],
    added_rows: int,
    target_end: str,
    cache: Path,
    require_cache: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """六维完整性校验；不过则不发布。返回 (errors, after_stats)。"""
    errors: list[str] = []
    lf = pl.scan_parquet(candidate)
    schema = lf.collect_schema().names()
    if tuple(schema) != THS_DAILY_COLUMNS:
        errors.append(f"schema 不匹配: {schema} != {THS_DAILY_COLUMNS}")
        return errors, {}

    stats = lf.select([
        pl.len().alias("rows"),
        pl.col("thscode").n_unique().alias("codes"),
        pl.col("date_ms").max().alias("max_ms"),
    ]).collect().to_dicts()[0]
    after = {
        "rows": int(stats["rows"]),
        "codes": int(stats["codes"]),
        "max_date": ms_to_day(int(stats["max_ms"])),
    }
    if after["rows"] != before["rows"] + added_rows:
        errors.append(f"行数不守恒: {before['rows']} + {added_rows} != {after['rows']}")
    if after["codes"] < before["codes"]:
        errors.append(f"codes 减少: {before['codes']} -> {after['codes']}")
    if after["max_date"] < target_end:
        errors.append(f"末根日期未达目标: {after['max_date']} < {target_end}")

    # 末根分布：.BJ 359 只 baostock 不支持 + 永久停牌/退市票，理论上限 ~93.6%，
    # 因此记录真实覆盖率、只设防大面积失败的下限，不做 99% 硬门禁。
    tail = (lf.group_by("thscode").agg(pl.col("date_ms").max().alias("max_ms"))
            .collect(engine="streaming"))
    non_bj = tail.filter(~pl.col("thscode").str.ends_with(".BJ"))
    total_nb = non_bj.height
    at_target = non_bj.filter(pl.col("max_ms") == sh_ms(target_end)).height
    share = at_target / total_nb if total_nb else 0.0
    after["non_bj_codes"] = total_nb
    after["non_bj_at_target"] = at_target
    after["non_bj_share_at_target"] = round(share, 4)
    if share < 0.80:
        errors.append(f"非 BJ 末根覆盖率过低: {share:.2%} < 80%")

    if require_cache and cache.exists():
        if cache.stat().st_mtime < candidate.stat().st_mtime:
            errors.append("缓存 mtime 早于 dump（缓存未重建）")
    after["cache_mtime"] = cache.stat().st_mtime if cache.exists() else 0.0
    return errors, after


def publish_state(state_path: Path, payload: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(state_path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def read_cursor(cursor: Path) -> int:
    if not cursor.exists():
        return 0
    try:
        return int(json.loads(cursor.read_text(encoding="utf-8")).get("processed", 0))
    except (OSError, ValueError, TypeError):
        return 0


def write_cursor(cursor: Path, processed: int, **extra: Any) -> None:
    publish_state(cursor, {"processed": processed, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), **extra})


# ---------------------------------------------------------------------------
# baostock / 网络 IO（懒加载，便于纯函数单测）
# ---------------------------------------------------------------------------


def _bs():
    import baostock as bs  # noqa: PLC0415
    return bs


def bs_login(retries: int = 3, backoff: int = 20):
    """baostock 登录（服务端偶发「网络接收错误」，退避重试）。"""
    bs = _bs()
    last_msg = ""
    for attempt in range(1, retries + 1):
        lg = bs.login()
        if lg.error_code == "0":
            return bs
        last_msg = lg.error_msg
        log(f"baostock 登录第 {attempt} 次失败: {lg.error_msg}")
        if attempt < retries:
            time.sleep(backoff * attempt)
    raise RuntimeError(f"baostock 登录失败（重试 {retries} 次）: {last_msg}")


def bs_logout(bs) -> None:
    try:
        bs.logout()
    except Exception:  # noqa: BLE001
        pass


def fetch_fuyao_batch(
    thscodes: list[str], start_ms: int, end_ms: int,
) -> dict[str, list[dict[str, Any]]]:
    """fuyao 批量历史 K 线（≤10 代码，adjust=none 不复权）→ {thscode: [item]}。

    HTTP 自带超时（``FUYAO_HTTP_TIMEOUT``），不会像 baostock 那样永久挂起占住会话锁
    （2026-12-31 事故根因）；单组失败/无记录返回空列表，由调用方按缺口过滤。
    """
    url = FUYAO_BATCH_URL.format(
        thscodes=",".join(thscodes), start=start_ms, end=end_ms,
    )
    req = urllib.request.Request(url, headers=_fuyao_headers())
    with urllib.request.urlopen(req, timeout=FUYAO_HTTP_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if int(payload.get("code", -1)) != 0:
        raise RuntimeError(
            f"fuyao 批量历史 K 线失败: code={payload.get('code')} message={payload.get('message')}"
        )
    out: dict[str, list[dict[str, Any]]] = {}
    for group in (payload.get("data") or {}).get("item") or []:
        out[str(group.get("thscode"))] = list(group.get("item") or [])
    return out


def _fuyao_window(gaps: Sequence[Gap]) -> tuple[int, int]:
    """fuyao 闭区间窗口 ``[start, end]``（date_ms，含端点）。

    fuyao 按 ``date_ms`` 闭区间精确匹配：``end`` 取缺口终点当天零点即可含当日 bar，
    若再加 1 天跨到次日零点，fuyao 会返回 ``code=5003 Data source unavailable``
    （2026-12-31 验证：end=sh_ms(12-31)+86400000 → 5003；end=sh_ms(12-31) → 成功）。
    单票与批量共用，保证口径一致。
    """
    return min(sh_ms(g.start) for g in gaps), max(sh_ms(g.end) for g in gaps)


def fetch_fuyao_single(gap: Gap) -> list[dict[str, Any]]:
    """单标的 fuyao 日线（批量失败时逐票降级）→ baostock-row 形状（复用 build_ths_frame）。"""
    start_ms, end_ms = _fuyao_window([gap])
    url = FUYAO_HISTORICAL_URL.format(
        thscode=gap.thscode,
        start=start_ms,
        end=end_ms,
    )
    req = urllib.request.Request(url, headers=_fuyao_headers())
    with urllib.request.urlopen(req, timeout=FUYAO_HTTP_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if int(payload.get("code", -1)) != 0:
        raise RuntimeError(
            f"fuyao 历史 K 线 {gap.thscode} 失败: code={payload.get('code')} message={payload.get('message')}"
        )
    items = (payload.get("data") or {}).get("item") or []
    return _fuyao_items_to_rows(gap.thscode, items)


def _filter_gap_items(gap: Gap, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留 ``gap.start`` 起（含）的增量行。

    批量端点共享窗口会取到各票缺口起点之前（已入库）的日期；这里按自身缺口起点过滤，
    避免把已入库日期重复写入，破坏 ``(thscode, date_ms)`` 唯一与行数守恒校验。
    """
    start_ms = sh_ms(gap.start)
    return [it for it in items if int(it["date_ms"]) >= start_ms]


def _fuyao_items_to_rows(thscode: str, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """fuyao K 线项（date_ms/open_price/...）→ baostock-row 形状。

    复用 ``build_ths_frame``（quan schema → THS schema），保证与 baostock 增量走同一
    列映射（架构原则 1）；``adjust=none`` 与 THS dump ``adjusted=none`` 口径一致。
    """
    rows: list[dict[str, Any]] = []
    for it in items:
        if not it.get("close_price") or float(it["close_price"]) <= 0:
            continue
        rows.append({
            "code": thscode,
            "date": ms_to_day(int(it["date_ms"])),
            "open": str(it.get("open_price") or 0),
            "high": str(it.get("high_price") or 0),
            "low": str(it.get("low_price") or 0),
            "close": str(it.get("close_price") or 0),
            "volume": str(it.get("volume") or 0),
            "amount": str(it.get("turnover") or 0),
        })
    return rows


def fetch_index_baostock(bs, standard: str, start: str, end: str) -> list[dict[str, Any]]:
    with query_timeout():
        rs = bs.query_history_k_data_plus(
            standard, INDEX_FIELDS,
            start_date=start, end_date=end, frequency="d", adjustflag="3",
        )
        if rs.error_code != "0":
            raise RuntimeError(f"baostock 指数 {standard} 失败: {rs.error_msg}")
        fields = rs.fields.split(",") if isinstance(rs.fields, str) else list(rs.fields)
        rows: list[dict[str, Any]] = []
        while rs.next():
            row = dict(zip(fields, rs.get_row_data()))
            if not row.get("close") or float(row["close"]) <= 0:
                continue
            rows.append(row)
        return rows


def fetch_index_tencent(symbol: str, start: str, end: str) -> list[list[Any]]:
    url = TENCENT_DAILY_URL.format(symbol=symbol, start=start, end=end)
    with urllib.request.urlopen(url, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"腾讯指数 {symbol} 返回错误: {payload.get('msg')}")
    node = payload.get("data", {}).get(symbol, {})
    return list(node.get("qfqday") or node.get("day") or [])


def update_index_daily(bs, history_dir: Path, target_end: str) -> dict[str, Any]:
    """补 399006（baostock）与 000688（腾讯兜底，amount 沿用历史 0.0 口径）。"""
    old = pl.scan_parquet(history_dir / "index_daily.parquet").collect()
    keys = old.group_by("index_key").agg(pl.col("date").max().alias("last")).rows()
    last_by_key = {str(k): str(d) for k, d in keys}
    new_rows: list[dict[str, Any]] = []

    for key, standard, symbol, source in (
        ("399006", "sz.399006", None, "baostock"),
        ("000688", None, "sh000688", "tencent"),
    ):
        last = last_by_key.get(key, "")
        start = next_trading_day_after(last, read_open_days(history_dir / "trade_calendar.parquet")) if last else "2018-01-01"
        if start > target_end:
            continue
        if source == "baostock":
            for r in fetch_index_baostock(bs, standard, start, target_end):
                new_rows.append({
                    "index_key": key, "date": str(r["date"])[:10],
                    "open": float(r["open"]), "high": float(r["high"]),
                    "low": float(r["low"]), "close": float(r["close"]),
                    "volume": float(r["volume"] or 0), "amount": float(r["amount"] or 0),
                })
        else:
            for r in fetch_index_tencent(symbol, start, target_end):
                new_rows.append({
                    "index_key": key, "date": str(r[0])[:10],
                    "open": float(r[1]), "high": float(r[3]),
                    "low": float(r[4]), "close": float(r[2]),
                    "volume": float(r[5] or 0), "amount": 0.0,
                })

    if not new_rows:
        return {"added": 0, "keys": last_by_key}
    inc = (pl.DataFrame(new_rows, schema=old.schema)
           .unique(subset=["index_key", "date"], keep="last"))
    tmp = (history_dir / "index_daily.parquet").with_name("index_daily.parquet.tmp")
    pl.concat([old.lazy(), inc.lazy()], how="vertical").sink_parquet(tmp)
    os.replace(tmp, history_dir / "index_daily.parquet")
    log(f"index_daily 追加 {inc.height} 行: {new_rows[0]['date']}..{new_rows[-1]['date']}")
    return {"added": inc.height, "keys": last_by_key}


def update_stock_basic(bs, history_dir: Path, target_end: str) -> dict[str, Any]:
    """刷新 stock_basic：query_all_stock 在市快照 → 保留 list_date、刷新 name/st、标 delisted。"""
    path = history_dir / "stock_basic.parquet"
    old = pl.read_parquet(path)
    with query_timeout():
        rs = bs.query_all_stock(day=target_end)
    if rs.error_code != "0":
        raise RuntimeError(f"baostock query_all_stock 失败: {rs.error_msg}")
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    # 质量门禁：全市场在市证券约 5000~7500 只；返回过少说明 baostock 瞬断/截断，
    # 绝不能据此把所有票标成 delisted（2026-12-23 实测踩坑）。
    if len(rows) < 4000:
        raise RuntimeError(f"query_all_stock({target_end}) 仅返回 {len(rows)} 行（异常截断），拒绝刷新 stock_basic")
    in_market = pl.DataFrame(rows, schema=["code", "tradeStatus", "code_name"], orient="row").select([
        # baostock 格式是 "sh.000001"，数字在 last() 而不是 first()
        pl.col("code").str.split(".", literal=True).list.last().alias("code"),
        pl.col("code_name").alias("name"),
        pl.col("code_name").str.contains("ST", literal=True).alias("st"),
    ]).unique(subset=["code"], keep="last")
    in_codes = set(in_market["code"].to_list())
    merged = (old.with_columns(pl.col("code").cast(pl.String))
              .join(in_market, on="code", how="left", suffix="_new")
              .with_columns([
                  pl.col("name_new").fill_null(pl.col("name")).alias("name"),
                  pl.col("st_new").fill_null(pl.col("st")).alias("st"),
                  (~pl.col("code").is_in(sorted(in_codes))).alias("delisted"),
              ])
              .select(["code", "name", "st", "list_date", "delisted"])
              .sort("code"))
    import shutil  # noqa: PLC0415
    backup = path.with_name(path.name + ".bak-p0")
    if not backup.exists():
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    merged.lazy().sink_parquet(tmp)
    os.replace(tmp, path)
    stats = {"total": merged.height,
             "in_market": int(merged.filter(~pl.col("delisted")).height),
             "snapshot_codes": len(in_codes),
             "st": int(merged.filter(pl.col("st")).height),
             "delisted": int(merged.filter(pl.col("delisted")).height)}
    log(f"stock_basic 已刷新: {stats}")
    return stats


def check_factors(history_dir: Path, source: Path | None = None, target_end: str = "") -> dict[str, Any]:
    """校验 THS 事件流新鲜度；提供外部 THS dump 时按事件键幂等增量合并。

    注意：baostock query_dividend_data 与 THS 事件流口径不一致（实证 000001.SZ
    2026-06-12 的 0.36 分红只在 baostock 出现），**禁止**用 baostock 覆写因子表。
    """
    path = history_dir / "ths_adjustment_factors.parquet"
    old = pl.scan_parquet(path)
    before = old.select([pl.len().alias("rows"), pl.col("ex_date_ms").max().alias("max_ms")]).collect().to_dicts()[0]
    stats: dict[str, Any] = {
        "rows": int(before["rows"]),
        "max_ex_date": ms_to_day(int(before["max_ms"])),
        "source": "unchanged",
    }
    if source is not None:
        inc = pl.scan_parquet(source)
        keys = ["thscode", "ex_date_ms", "dividend_per_share", "per_share_bonus",
                "allotment_ratio", "allotment_price"]
        merged = (pl.concat([old, inc], how="vertical")
                  .unique(subset=keys, keep="last"))
        tmp = path.with_name(path.name + ".tmp")
        merged.sink_parquet(tmp)
        os.replace(tmp, path)
        after = pl.scan_parquet(path).select([pl.len().alias("rows"), pl.col("ex_date_ms").max().alias("max_ms")]).collect().to_dicts()[0]
        stats.update({"rows": int(after["rows"]), "max_ex_date": ms_to_day(int(after["max_ms"])),
                      "source": str(source)})
    if target_end and stats["max_ex_date"] < target_end:
        stats["warning"] = f"因子事件落后目标日 {target_end}（需外部 THS 事件流 dump 更新）"
    return stats


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def run_daily(args: argparse.Namespace) -> int:
    dump = Path(args.dump)
    history_dir = Path(args.history_dir)
    cache = Path(args.cache) if args.cache else None
    if cache is None:
        raise RuntimeError(f"必须显式设置 {CACHE_ENV} 指向服务实读的精简缓存路径")
    assert_cache_target(cache)
    append_dir = Path(args.append_dir)
    open_days = getattr(args, "open_days", None) or ensure_trade_calendar(
        history_dir / "trade_calendar.parquet", data_dir=history_dir.parent)
    target_end = args.target_end or resolve_target_end(open_days)
    log(f"target_end={target_end}, open_days={len(open_days)}, dump={dump}, cache={cache}")

    last_by_code = read_last_by_code(dump)
    before = {
        "rows": int(pl.scan_parquet(dump).select(pl.len()).collect().item()),
        "codes": len(last_by_code),
        "max_date": max(last_by_code.values()),
    }
    gaps = plan_gaps(last_by_code, target_end, open_days, limit=args.limit)
    log(f"基线 rows={before['rows']} codes={before['codes']} max={before['max_date']}；缺口票={len(gaps)}")

    if args.dry_run:
        log("dry-run 结束，不写任何文件")
        return 0

    # 同日重跑先清空旧块目录，避免重复键
    append_dir.mkdir(parents=True, exist_ok=True)
    for old in append_dir.glob("chunk_*.parquet"):
        old.unlink()
    start_at = read_cursor(Path(args.cursor)) if args.resume else 0
    if start_at:
        log(f"从游标续跑，跳过前 {start_at} 只")

    parts: list[Path] = []
    added_rows = 0
    processed = 0
    failed = 0
    t0 = time.perf_counter()
    for idx in range(0, len(gaps), args.chunk):
        chunk = gaps[idx:idx + args.chunk]
        rows: list[dict[str, Any]] = []
        for j in range(0, len(chunk), FUYAO_BATCH_SIZE):
            batch = chunk[j:j + FUYAO_BATCH_SIZE]
            # 批量共享窗口：各票缺口起点不同，取批内最小；逐票再按自身 gap.start 过滤，
            # 只保留真正增量（避免把已入库日期重复写入，破坏 (thscode,date_ms) 唯一）。
            # _fuyao_window 返回 fuyao 闭区间（end 不加 1 天，见函数注释）。
            start_ms, end_ms = _fuyao_window(batch)
            try:
                by_code = fetch_fuyao_batch([g.thscode for g in batch], start_ms, end_ms)
            except Exception as exc:  # noqa: BLE001 - 批失败逐票降级为单请求
                if failed <= 10:
                    log(f"WARN fuyao 批量失败（{len(batch)} 票）: {exc}，降级逐票")
                for gap in batch:
                    processed += 1
                    if args.resume and processed <= start_at:
                        continue
                    try:
                        rows.extend(fetch_fuyao_single(gap))
                    except Exception as exc2:  # noqa: BLE001 - 单票失败不拖垮整轮
                        failed += 1
                        if failed <= 10:
                            log(f"WARN 拉取失败 {gap.thscode}: {exc2}")
                continue
            for gap in batch:
                processed += 1
                if args.resume and processed <= start_at:
                    continue
                items = _filter_gap_items(gap, by_code.get(gap.thscode, []))
                rows.extend(_fuyao_items_to_rows(gap.thscode, items))
        frame = build_ths_chunk(rows)
        part = write_chunk_part(frame, append_dir, idx // args.chunk)
        if part is not None:
            parts.append(part)
            added_rows += frame.height
        write_cursor(Path(args.cursor), processed, target_end=target_end, added_rows=added_rows)
        log(f"chunk {idx // args.chunk + 1}/{(len(gaps) + args.chunk - 1) // args.chunk}: "
            f"processed={processed}/{len(gaps)} added={added_rows} elapsed={time.perf_counter() - t0:.0f}s")

    if failed:
        log(f"WARN 共 {failed} 票拉取失败（停牌/退市/接口瞬断），已跳过")

    state: dict[str, Any] = {
        "target_end": target_end, "before": before, "added_rows": added_rows,
        "gaps": len(gaps), "failed_codes": failed, "elapsed_s": round(time.perf_counter() - t0, 1),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "publish_state": "ok",
    }
    if parts:
        tmp = dump.with_name(dump.name + ".tmp")
        merge_into_dump(dump, parts, tmp)
        errors, after = check_candidate(tmp, before=before, added_rows=added_rows,
                                        target_end=target_end, cache=cache, require_cache=False)
        if errors:
            tmp.unlink(missing_ok=True)
            state.update({"publish_state": "degraded", "errors": errors})
            publish_state(Path(args.state), state)
            log("校验未通过，拒绝发布: " + "; ".join(errors))
            return 1
        os.replace(tmp, dump)
        rebuild_cache(dump, cache, cache.with_name(cache.name + ".tmp"))
        errors, after = check_candidate(dump, before=before, added_rows=added_rows,
                                        target_end=target_end, cache=cache, require_cache=True)
        state["after"] = after
        if errors:
            state.update({"publish_state": "degraded", "errors": errors})
            log("缓存校验告警: " + "; ".join(errors))
    else:
        state["after"] = before
        prev: dict[str, Any] = {}
        try:
            prev = json.loads(Path(args.state).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
        if gaps and added_rows == 0:
            # 有缺口却一行没拉到：多半是数据源尚未发布当日数据。不可标 ok，
            # 保留待下一个整点重试（否则 completed_target 会把缺口永久跳过）。
            state["publish_state"] = "empty"
            state["errors"] = [f"目标日 {target_end} 缺口 {len(gaps)} 只但零新增"]
        elif prev.get("publish_state") == "ok" and prev.get("target_end") == target_end:
            state["publish_state"] = "ok"
            state["after"] = prev.get("after", before)
        else:
            state["publish_state"] = "no_gap"

    Path(args.cursor).unlink(missing_ok=True)
    publish_state(Path(args.state), state)
    log(f"DONE {state['publish_state']} after={state['after']}")
    if state["publish_state"] == "empty":
        log(f"WARN 目标日 {target_end} 零新增，下次整点重试")
        return 1
    return 0


def _already_completed(state_path: Path, target_end: str) -> bool:
    """同目标日 daily + meta 已完整发布 ⇒ 后续小时级 cron 秒退，不连 baostock。"""
    if not state_path.exists():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (state.get("completed_target") == target_end
            and state.get("publish_state") == "ok"
            and state.get("meta", {}).get("target_end") == target_end)


def run_meta(args: argparse.Namespace) -> int:
    history_dir = Path(args.history_dir)
    open_days = getattr(args, "open_days", None) or ensure_trade_calendar(
        history_dir / "trade_calendar.parquet", data_dir=history_dir.parent)
    target_end = args.target_end or resolve_target_end(open_days)
    bs = None
    try:
        # meta 仍走 baostock（fuyao 的 stock-basics 端点在「敬请期待」）；baostock 在
        # 当日收盘后可能尚未发布全市场快照（实测 query_all_stock(当日)=0 行、前一日
        # 挂起），且反复连接会被临时封 IP（实测「黑名单用户」），导致整轮 rc=1。
        # daily 数据已独立发布，这里把 login/index/stock_basic 的失败降级为 WARN
        # （保留上次数据），不让 baostock 不稳拖垮整轮。
        bs = bs_login()
        idx = update_index_daily(bs, history_dir, target_end)
        basic = update_stock_basic(bs, history_dir, target_end)
    except Exception as exc:  # noqa: BLE001 - meta 失败不拖垮 daily
        log(f"WARN meta（login/index/stock_basic）刷新失败，保留上次数据: {exc}")
        return 0
    finally:
        if bs is not None:
            bs_logout(bs)
    factors = check_factors(history_dir, Path(args.factors_source) if args.factors_source else None, target_end)
    state_path = Path(args.state)
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    state["meta"] = {"target_end": target_end, "index": idx, "stock_basic": basic,
                     "factors": factors, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    publish_state(state_path, state)
    log(f"META DONE factors={factors}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="THS 日线权威主链增量补数")
    p.add_argument("--scope", choices=("daily", "meta", "all"), default="daily")
    p.add_argument("--history-dir", default=str(HISTORY_DIR))
    p.add_argument("--dump", default=str(DUMP))
    p.add_argument("--cache", default=os.environ.get(CACHE_ENV, ""))
    p.add_argument("--append-dir", default=str(APPEND_DIR))
    p.add_argument("--state", default=str(STATE_PATH))
    p.add_argument("--cursor", default=str(CURSOR_PATH))
    p.add_argument("--target-end", default="")
    p.add_argument("--factors-source", default="")
    p.add_argument("--chunk", type=int, default=150)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()
    if args.scope in ("daily", "all") and not args.cache:
        p.error(f"缺少 {CACHE_ENV}（须指向服务实读的 ths_daily_quan.parquet）")
    state_path = Path(args.state)
    history_dir = Path(args.history_dir)
    open_days = ensure_trade_calendar(
        history_dir / "trade_calendar.parquet", data_dir=history_dir.parent)
    args.open_days = open_days
    target_end = args.target_end or resolve_target_end(open_days)
    args.target_end = target_end
    span = f"{open_days[0]}..{open_days[-1]}" if open_days else "空"
    log(f"目标交易日 target_end={target_end}（日历覆盖 {span}）")
    if args.scope == "all" and _already_completed(state_path, target_end):
        log(f"同目标日 {target_end} 已完整发布，跳过（不连 baostock）")
        return 0
    if args.scope in ("daily", "all"):
        rc = run_daily(args)
        if rc != 0:
            return rc
    if args.scope in ("meta", "all"):
        rc = run_meta(args)
        if rc != 0:
            return rc
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    state["completed_target"] = target_end
    publish_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
