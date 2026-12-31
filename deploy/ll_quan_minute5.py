#!/usr/bin/env python3
"""5 分钟线增量补齐（独立「5m 夜」槽，宿主机 python3.11）。

增量缺口（≤6 个交易日）走**腾讯 mkline m5**（显式 15s 超时、不依赖 baostock、
不会挂起/被封 IP）；超深缺口（>6 个交易日）仍回落 baostock（一次性深度历史回填，
包 query_timeout 看门狗）。两槽各自独立 flock 防重入，不共用长会话锁；若同窗重叠
则由后启动者快速退出并写 pending 文件，次日优先补。

单 parquet 文件 ``minute5/{code}.parquet`` 的 schema：
    code,date("YYYY-MM-DD HH:mm"),open,high,low,close,volume,amount
（腾讯无成交额，amount 按实时路径同口径 close*volume；bar 按结束时刻标注，
首根 09:35/末根 15:00，与 baostock 标签约定一致。）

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
from datetime import date, datetime, timedelta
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

# 腾讯 mkline m5：单次最多返回 320 根（≈6 个交易日），无起始参数；bar 按结束时刻标注
# （首根 09:35、末根 15:00，与 baostock 标签约定一致，实测核对过）。
# 增量缺口（≤6 个交易日）走腾讯，彻底摆脱 baostock 挂起/拉黑；深缺口仍回落 baostock。
TENCENT_M5_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},m5,,{count}"
TENCENT_M5_TIMEOUT = float(os.environ.get("WB_TENCENT_M5_TIMEOUT", "15"))
TENCENT_M5_MAX_BARS = 320
BARS_PER_DAY = 48  # 09:35..11:30 + 13:05..15:00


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


def tencent_symbol(code6: str) -> str | None:
    """6 位代码 → 腾讯 symbol（sh688220 / sz000001）；北交所不支持返回 None。"""
    bs_code = to_bs_code(code6)
    return bs_code.replace(".", "") if bs_code else None


def parse_tencent_row(row: list, code6: str) -> dict[str, Any] | None:
    """腾讯 mkline m5 行 → 单文件 schema。

    腾讯行约定：row[0]=时间"YYYYMMDDHHMM"（结束时刻，首根 09:35/末根 15:00）、
    row[1]=open、row[2]=close、row[3]=high、row[4]=low、row[5]=volume。
    无成交额，按实时路径同口径 amount=close*volume（backend/app/market.py:647）。
    """
    try:
        ts = datetime.strptime(str(row[0]), "%Y%m%d%H%M")
    except ValueError:
        return None
    try:
        open_ = float(row[1]); close = float(row[2])
        high = float(row[3]); low = float(row[4]); volume = float(row[5])
    except (TypeError, ValueError, IndexError):
        return None
    if min(open_, high, low, close) <= 0:
        return None
    return {
        "code": code6, "date": ts.strftime("%Y-%m-%d %H:%M"),
        "open": open_, "high": high, "low": low, "close": close,
        "volume": volume, "amount": close * volume,
    }


def fetch_tencent_5m(code6: str) -> list[dict[str, Any]]:
    """拉最近 320 根 5m（腾讯 mkline m5，显式 15s 超时不挂），解析为单文件 schema。"""
    import urllib.request
    symbol = tencent_symbol(code6)
    if symbol is None:
        raise ValueError(f"腾讯 5m 不支持 {code6}")
    url = TENCENT_M5_URL.format(symbol=symbol, count=TENCENT_M5_MAX_BARS)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=TENCENT_M5_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise ValueError(f"腾讯5分钟K线返回错误: {payload.get('msg')}")
    rows = payload.get("data", {}).get(symbol, {}).get("m5", [])
    out = []
    for row in rows:
        parsed = parse_tencent_row(row, code6)
        if parsed is not None:
            out.append(parsed)
    return out


def gap_bar_count(start: str, end: str, open_days: list[str]) -> int:
    """缺口覆盖的 5 分钟 bar 数（交易日 × 48 根粗算，判腾讯窗口够不够）。"""
    return sum(1 for d in open_days if start <= d <= end) * BARS_PER_DAY


def tencent_covers(start: str, end: str, open_days: list[str]) -> bool:
    """增量缺口是否落在腾讯 320 根窗口内（≤6 个交易日）；深缺口回落 baostock。

    前提：``end`` 为最近已收盘交易日（resolve_target_end），故 [start,end] ≤6 个
    交易日必然落在腾讯返回的「最近 320 根」内。
    """
    return gap_bar_count(start, end, open_days) <= TENCENT_M5_MAX_BARS


def _baostock_login(pending: Path):
    """登录 baostock；失败写 pending 并抛错（仅深缺口才需要，纯腾讯增量完全不碰）。"""
    import baostock as bs
    lg = bs.login()
    if lg.error_code != "0":
        pending.write_text(json.dumps({"reason": "login_failed", "error": lg.error_msg}, ensure_ascii=False), encoding="utf-8")
        raise RuntimeError(f"baostock 登录失败: {lg.error_msg}")
    return bs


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
        tc = sum(1 for _, _, s, e in gaps if tencent_covers(s, e, open_days))
        log(f"dry-run: gaps={len(gaps)} tencent(增量≤6日)={tc} baostock(深缺口)={len(gaps) - tc}")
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
            cur = json.loads(cursor.read_text(encoding="utf-8"))
            # 仅当缺口列表未变（同一轮中断续跑）才按位置跳过；跨轮 gaps 已按最新
            # max_dates 重算（已补齐的票不再是缺口），此时从 0 起，否则会把上一轮
            # INCOMPLETE 的剩余缺口全部误跳过（永久丢失）。
            if cur.get("total") == len(gaps):
                start_at = int(cur.get("processed", 0))
        except (OSError, ValueError, TypeError):
            start_at = 0

    # baostock 一次性可用性探测：深缺口需要 baostock，但 baostock 反复连接/挂起会被临时
    # 封 IP（实测「黑名单用户」），且单次 login 失败可耗时 ~70s。若探测失败，本轮深缺口
    # 全部快速跳过并计入 failed（→ INCOMPLETE，保留待 baostock 恢复），避免 58 个深缺口
    # 逐个慢登录拖垮/撞上整轮超时。
    has_baostock_gaps = any(not tencent_covers(s, e, open_days) for _, _, s, e in gaps)
    baostock_ok = True
    if has_baostock_gaps:
        try:
            with query_timeout(60):
                _probe = _baostock_login(pending)
            _probe.logout()
            log("baostock 可用，深缺口走 baostock")
        except Exception as exc:  # noqa: BLE001 - 探测失败即不可用
            baostock_ok = False
            log(f"baostock 不可用（{exc}），本轮深缺口全部跳过（保留待 baostock 恢复）")

    t0 = time.perf_counter()
    processed = 0
    added = 0
    failed = 0
    consecutive_failures = 0
    tencent_used = 0
    baostock_used = 0
    bs = None  # 懒登录：仅当有需要 baostock 的深缺口才登录（纯增量缺口全走腾讯时完全不碰 baostock）
    try:
        for code, bs_code, start, end in gaps:
            processed += 1
            if args.resume and processed <= start_at:
                continue
            use_tencent = tencent_covers(start, end, open_days)
            rows: list[dict[str, Any]] = []
            if use_tencent:
                # 增量缺口（≤6 个交易日）：腾讯 mkline m5，显式 15s 超时不挂，不依赖 baostock。
                try:
                    rows = [r for r in fetch_tencent_5m(code) if start <= r["date"][:10] <= end]
                    tencent_used += 1
                except Exception as exc:  # noqa: BLE001 - 腾讯单票失败只计数；保留 cursor 供 --resume 重试
                    failed += 1
                    log(f"腾讯 {code} 拉取失败: {exc}")
                    continue
            else:
                if not baostock_ok:
                    failed += 1
                    continue  # 探测已确认 baostock 不可用：快速跳过（计入 failed，保留待恢复）
                # 深缺口（>6 个交易日）：仍走 baostock（一次性深度历史回填）。
                # query_timeout 超时直接向上抛 → 进程退出，释放 /tmp/baostock.lock；
                # 登录失败/会话异常只记数（baostock 被封时不拖垮腾讯增量部分）。
                try:
                    if bs is None:
                        with query_timeout():
                            bs = _baostock_login(pending)
                    with query_timeout():
                        rs = bs.query_history_k_data_plus(
                            bs_code, M5_FIELDS,
                            start_date=start, end_date=end, frequency="5", adjustflag="3",
                        )
                except TimeoutError:
                    raise  # 挂起：进程退出释放锁，下一整点槽自动重试
                except Exception as exc:  # noqa: BLE001 - 登录失败/会话失效只计数
                    failed += 1
                    log(f"baostock {code} 查询失败: {exc}")
                    continue
                if rs.error_code != "0":
                    failed += 1
                    consecutive_failures += 1
                    if consecutive_failures >= 5:
                        log(f"连续 {consecutive_failures} 次查询失败（{rs.error_msg}），重新登录 baostock")
                        try:
                            bs.logout()
                        except Exception:  # noqa: BLE001 - 旧会话可能已失效
                            pass
                        bs = _baostock_login(pending)
                        consecutive_failures = 0
                    continue  # 保留 cursor → --resume 重试
                consecutive_failures = 0
                baostock_used += 1
                fields = rs.fields.split(",") if isinstance(rs.fields, str) else list(rs.fields)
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
                    f"elapsed={time.perf_counter() - t0:.0f}s (tencent={tencent_used} baostock={baostock_used})")
    finally:
        if bs is not None:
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
