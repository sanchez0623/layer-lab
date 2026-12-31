#!/usr/bin/env python3
"""5 分钟线 baostock 增量补齐（独立「5m 夜」槽，宿主机 python3.11）。

与 ``deploy/ths_ingest_daily.py``（日线 THS 主链）解耦：两槽各自独立 flock 防重入，
不共用长会话锁；若同窗重叠则由后启动者快速退出并写 pending 文件，次日优先补。
baostock 本身禁止并发 login，故本脚本内部仍全程单会话串行。

单 parquet 文件 ``minute5/{code}.parquet`` 的 schema：
    code,date("YYYY-MM-DD HH:mm"),open,high,low,close,volume,amount

用法：
    /usr/bin/python3.11 deploy/ll_quan_minute5.py --dry-run
    /usr/bin/python3.11 deploy/ll_quan_minute5.py --target-end 2026-12-22
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

# 交易日历补全与「已收盘交易日」判定（与 THS 日线槽共用同一实现）
_DEPLOY_DIR = Path(__file__).resolve().parent
if str(_DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(_DEPLOY_DIR))
from ingest_calendar import ensure_trade_calendar, resolve_target_end  # noqa: E402

HISTORY_DIR = Path("/srv/data/quan/history")
M5_DIR = HISTORY_DIR / "minute5"
CURSOR = HISTORY_DIR.parent / ".ll_quan_minute5_cursor.json"
PENDING = HISTORY_DIR.parent / ".minute5_pending.json"
STATE = HISTORY_DIR.parent / ".ll_quan_minute5_state.json"

M5_FIELDS = "date,time,code,open,high,low,close,volume,amount"
M5_SCHEMA = {
    "code": pl.String, "date": pl.String,
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Float64, "amount": pl.Float64,
}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# 单次 baostock 查询超时（秒），可用环境变量覆盖，默认 120s。
# 2026-12-31 事故根因（与日线 ingest 相同漏洞）：某只票的查询永久挂起，进程占住
# /tmp/baostock.lock 数天，日线与 5m 槽全部被挡。超时后抛 TimeoutError，进程退出
# 释放锁（配合 .sh 的整轮 timeout 兜底，任何挂起最多占锁 RUN_TIMEOUT）。
QUERY_TIMEOUT_SECONDS = int(os.environ.get("WB_QUAN5_QUERY_TIMEOUT", "120"))


@contextmanager
def query_timeout(seconds: int = QUERY_TIMEOUT_SECONDS):
    """Linux 主线程超时守卫：``seconds`` 秒内未完成则抛 ``TimeoutError``。

    仅在支持 ``SIGALRM`` 且处于主线程时启用；Windows / 子线程退化为无超时。
    超时中断的是 baostock 的阻塞查询；调用方不捕获时异常向上传播、进程退出释放锁。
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


def publish_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def parse_baostock_row(row: dict[str, str]) -> dict[str, Any] | None:
    """baostock 5m 行 → 单文件 schema；time=YYYYMMDDHHmmsssss → YYYY-MM-DD HH:mm。"""
    raw_time = str(row.get("time") or "")
    raw_date = str(row.get("date") or "")
    close = row.get("close") or ""
    if len(raw_time) < 12 or not close or float(close) <= 0:
        return None
    code = str(row.get("code") or "").split(".")[-1]
    stamp = f"{raw_date} {raw_time[8:10]}:{raw_time[10:12]}"
    return {
        "code": code, "date": stamp,
        "open": float(row["open"]), "high": float(row["high"]),
        "low": float(row["low"]), "close": float(close),
        "volume": float(row["volume"] or 0), "amount": float(row["amount"] or 0),
    }


def merge_code_file(path: Path, inc: pl.DataFrame) -> int:
    """单票文件增量合并（只在单票内 unique，不碰全局），原子替换。"""
    old = pl.read_parquet(path) if path.exists() else pl.DataFrame(schema=M5_SCHEMA)
    # 旧文件 volume 为 Int64、baostock 拉取按 Float64，统一 schema 后纵向拼接
    casts = [pl.col(c).cast(t) for c, t in M5_SCHEMA.items()]
    merged = (pl.concat([old.lazy().select(casts), inc.lazy().select(casts)], how="vertical")
              .unique(subset=["code", "date"], keep="last")
              .sort("date")
              .collect())
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    merged.lazy().sink_parquet(tmp)
    os.replace(tmp, path)
    return merged.height - old.height


def list_codes(m5_dir: Path) -> list[str]:
    return sorted(p.stem for p in m5_dir.glob("*.parquet") if len(p.stem) == 6)


def read_code_max_dates(m5_dir: Path) -> dict[str, str]:
    """流式扫全目录，拿到每票末根日期（17MB / ~70s）。"""
    df = (pl.scan_parquet(str(m5_dir / "*.parquet"))
          .select(["code", "date"])
          .group_by("code").agg(pl.col("date").max().alias("max_date"))
          .collect(engine="streaming"))
    return {str(r["code"]): str(r["max_date"])[:10] for r in df.iter_rows(named=True)}


def read_open_days(calendar: Path) -> list[str]:
    if not calendar.exists():
        return []
    df = pl.scan_parquet(calendar).filter(pl.col("is_open") == 1).select("date").collect()
    return sorted(str(d)[:10] for d in df["date"].to_list())


def prev_trading_day(open_days: list[str], today: str) -> str:
    days = [d for d in open_days if d < today]
    return days[-1] if days else (date.fromisoformat(today) - timedelta(days=1)).isoformat()


def next_trading_day_after(last: str, open_days: list[str]) -> str:
    for d in open_days:
        if d > last:
            return d
    return (date.fromisoformat(last) + timedelta(days=1)).isoformat()


def to_bs_code(code6: str) -> str | None:
    if code6.startswith("6"):
        return "sh." + code6
    if code6.startswith(("4", "8", "9")):
        return None  # .BJ baostock 不支持
    return "sz." + code6


def main() -> int:
    p = argparse.ArgumentParser(description="5 分钟线 baostock 增量补齐")
    p.add_argument("--history-dir", default=str(HISTORY_DIR))
    p.add_argument("--target-end", default="")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()

    history_dir = Path(args.history_dir)
    m5_dir = history_dir / "minute5"
    # 状态文件跟随 --history-dir（服务器上 history_dir.parent == /srv/data/quan，与原常量一致）
    cursor = history_dir.parent / ".ll_quan_minute5_cursor.json"
    pending = history_dir.parent / ".minute5_pending.json"
    state = history_dir.parent / ".ll_quan_minute5_state.json"
    open_days = ensure_trade_calendar(
        history_dir / "trade_calendar.parquet", data_dir=history_dir.parent)
    target_end = args.target_end or resolve_target_end(open_days)
    max_dates = read_code_max_dates(m5_dir)
    codes = list_codes(m5_dir)
    gaps = []
    for code in codes:
        bs_code = to_bs_code(code)
        if bs_code is None:
            continue
        last = max_dates.get(code, "")
        start = next_trading_day_after(last, open_days) if last else "2026-12-04"
        if start > target_end:
            continue
        gaps.append((code, bs_code, start, target_end))
        if args.limit and len(gaps) >= args.limit:
            break
    span = f"{open_days[0]}..{open_days[-1]}" if open_days else "空"
    log(f"target_end={target_end}（日历覆盖 {span}）codes={len(codes)} gaps={len(gaps)}")
    if args.dry_run:
        return 0
    if state.exists() and not cursor.exists():
        try:
            if json.loads(state.read_text(encoding="utf-8")).get("target_end") == target_end:
                log("同目标日已补齐，跳过（不连 baostock）")
                return 0
        except (OSError, ValueError):
            pass

    start_at = 0
    if args.resume and cursor.exists():
        try:
            start_at = int(json.loads(cursor.read_text(encoding="utf-8")).get("processed", 0))
        except (OSError, ValueError, TypeError):
            start_at = 0

    import baostock as bs  # noqa: PLC0415
    lg = bs.login()
    if lg.error_code != "0":
        pending.write_text(json.dumps({"reason": "login_failed", "error": lg.error_msg}, ensure_ascii=False), encoding="utf-8")
        raise RuntimeError(f"baostock 登录失败: {lg.error_msg}")

    t0 = time.perf_counter()
    processed = 0
    added = 0
    failed = 0
    consecutive_failures = 0
    try:
        for code, bs_code, start, end in gaps:
            processed += 1
            if args.resume and processed <= start_at:
                continue
            with query_timeout():
                rs = bs.query_history_k_data_plus(
                    bs_code, M5_FIELDS,
                    start_date=start, end_date=end, frequency="5", adjustflag="3",
                )
            if rs.error_code != "0":
                failed += 1
                consecutive_failures += 1
                if consecutive_failures >= 5:
                    log(f"连续 {consecutive_failures} 次查询失败（{rs.error_msg}），重新登录 baostock")
                    try:
                        bs.logout()
                    except Exception:  # noqa: BLE001 - 旧会话可能已失效
                        pass
                    lg = bs.login()
                    if lg.error_code != "0":
                        pending.write_text(json.dumps({"reason": "relogin_failed", "error": lg.error_msg}, ensure_ascii=False), encoding="utf-8")
                        raise RuntimeError(f"baostock 重新登录失败: {lg.error_msg}")
                    consecutive_failures = 0
                continue
            consecutive_failures = 0
            fields = rs.fields.split(",") if isinstance(rs.fields, str) else list(rs.fields)
            rows = []
            while rs.next():
                parsed = parse_baostock_row(dict(zip(fields, rs.get_row_data())))
                if parsed is not None:
                    rows.append(parsed)
            if rows:
                inc = pl.DataFrame(rows, schema=M5_SCHEMA)
                added += merge_code_file(m5_dir / f"{code}.parquet", inc)
            if processed % 50 == 0 or processed == len(gaps):
                publish_json(cursor, {"processed": processed, "total": len(gaps),
                                      "added": added, "target_end": target_end,
                                      "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                log(f"processed={processed}/{len(gaps)} added={added} failed={failed} "
                    f"elapsed={time.perf_counter() - t0:.0f}s")
    finally:
        bs.logout()

    if failed == 0:
        cursor.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
        publish_json(state, {
            "target_end": target_end, "codes": len(codes), "gaps": len(gaps),
            "added": added, "failed": failed,
            "elapsed_s": round(time.perf_counter() - t0, 1),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        log(f"DONE added={added} failed={failed} elapsed={time.perf_counter() - t0:.0f}s")
    else:
        # 有失败：不写完成态（下次自动重跑）；保留 cursor 供 --resume 续跑
        publish_json(cursor, {"processed": processed, "total": len(gaps), "added": added,
                              "failed": failed, "target_end": target_end,
                              "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        pending.write_text(json.dumps({"reason": "query_failed", "failed": failed,
                                       "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                      ensure_ascii=False), encoding="utf-8")
        log(f"INCOMPLETE added={added} failed={failed} elapsed={time.perf_counter() - t0:.0f}s（未写完成态，下次重跑）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
