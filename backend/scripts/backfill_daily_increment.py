"""按需增量回补 daily.parquet / adj_factor.parquet（指定代码 + 指定起止日期）。

背景
----
quan_parquet 是**只读外部数据源**（见 ``backend/app/quan_data.py`` 顶部文档）：本服务不写，
由外部 ``quan_quant`` 更新器刷新后同步到服务器。但该更新器维护的 universe/代码清单若未纳入
新选入轮动池的标的，这些票的日线就会停在入池那天（2026-12 事故：688220/688766/301080/300750
停在 12-03，而老票 301205 到 12-10），导致依赖 ``daily_history`` 的加仓判定冻结。

本脚本是**运维兜底**：对指定代码，从 BaoStock 拉缺失区间的日线，streaming 合并进
daily.parquet + adj_factor.parquet，让新入池标的立刻恢复到最新，不必等外部更新器修好。
它**不是**常规增量链路——常规链路仍是 quan_quant 更新器；本脚本只在「源不推进 / 漏票」时手动跑。

与 ``gen_daily_backfill.py``/``merge_daily_backfill.py`` 的关系
-------------------------------------------------------------
复用同一套「baostock → part → streaming merge」模式，但三点不同：
1. **指定代码 + 指定起止**，而非 2018 起的全量早期回填；
2. **起点自动推断**：不给 ``--start`` 时按每只票在 parquet 里的最后一根 +1 天增量拉，
   无历史的票（新入池）退回 ``--lookback-days``；
3. **单文件 streaming merge**：直接 concat 现有 + 增量、按键去重、``sink_parquet`` 落盘，
   不经中间 part 目录，峰值内存恒定（766MB ECS 安全）。

口径对齐（务必保持，否则复权价会错）
----------------------------------
- daily.parquet 存**不复权原始价**（见 quan_data.py 顶部目录约定），所以 BaoStock 用
  ``adjustflag="3"``（不复权）拉，**不是** gen_daily_backfill 的 adjustflag="2"（前复权）。
  可先跑 ``_bf_probe.py`` 校验：baostock_raw_close 应≈ parquet 现有 close（近期因子≈最新）。
- adj_factor.parquet 存**后复权累计因子**，越早越接近 1。增量行没有因子事件时，
  沿用该票现有**最新因子**（与 gen_daily_backfill 的 ``latest`` 兜底一致）。若增量区间内
  该票发生了分红/拆股，本脚本不会自动算新因子——那需要 quan_quant 的因子重建流程；
  见下方 ``--check-adjust`` 的提示。
- volume/amount 存 BaoStock 原值（股 / 元），不复权；停牌日（OHLC 全空）跳过。

写入口径与只读挂载
------------------
服务器容器把 ``/data/quan`` 以 **:ro** 挂载（``deploy/compose.server.yaml``），容器内**写不了**
daily.parquet。因此本脚本：
- 默认把合并结果写到 ``--out-dir``（默认 ``/data/backfill_out``，容器内可写卷）；
- 再尝试 ``os.replace`` 原子替换目标文件：目标目录可写（如在宿主机 /srv/data/quan/history 直接跑）
  就地生效；只读挂载则捕获 OSError，打印**宿主机侧**的 mv 命令 + 备份/校验步骤，交运维执行。
- 写之前先备份目标为 ``<name>.parquet.bak_<时间戳>``（可写时）。

baostock 串行约束
-----------------
baostock 禁止并发（并发会被封 IP/账号，见 ``docs/agents/domain-trading.md`` baostock 一节）。
本脚本单进程、单 login 复用全部查询、逐票串行拉取，定期重登防会话退化——符合约束。
**不要**多开本脚本，也不要与其它 baostock 调用（universe 回补 / market 指数）并发跑。

用法
----
    # 修 2026-12 事故的 4 只漏票（起点自动 = 各票最后一根 +1 = 12-04）
    python3 scripts/backfill_daily_increment.py \
        --codes 688220,688766,301080,300750

    # 显式区间（含端点）
    python3 scripts/backfill_daily_increment.py \
        --codes sh.688220,sz.301080 --start 2026-12-04 --end 2026-12-11

    # 只落地到 out-dir，不替换目标（先人工核对）
    python3 scripts/backfill_daily_increment.py --codes 688220 --no-replace

    # 指定数据目录（默认读 WB_QUAN_DATA_DIR，回落 /data/quan/history）
    python3 scripts/backfill_daily_increment.py --data-dir /srv/data/quan/history ...

运行前 ``python3 -m scripts._bf_probe``（只读）可先确认 baostock 不复权价与 parquet 尾部吻合。
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

try:
    import polars as pl
except ImportError as exc:  # pragma: no cover - 环境未装 polars
    raise SystemExit("需要 polars>=1.0,<2：pip install 'polars>=1.0,<2'") from exc

DAILY_COLUMNS = ["code", "date", "open", "high", "low", "close", "volume", "amount"]
ADJ_COLUMNS = ["code", "date", "adj_factor"]
DAILY_SCHEMA = {
    "code": pl.String,
    "date": pl.String,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Int64,
    "amount": pl.Float64,
}
ADJ_SCHEMA = {"code": pl.String, "date": pl.String, "adj_factor": pl.Float64}

# BaoStock 字段（不复权原始价 adjustflag=3）：date,open,high,low,close,volume,amount
BS_FIELDS = "date,open,high,low,close,volume,amount"


def pure_code(raw: str) -> str:
    """sh.688220 / 688220 / 688220.SH → 6 位纯代码（与 quan_data.pure_code 同口径）。"""
    import re
    import unicodedata

    text = unicodedata.normalize("NFKC", str(raw or "")).strip().lower().replace(" ", "")
    match = re.fullmatch(r"^(sh|sz|bj)\.?(\d{6})$", text)
    if match:
        return match.group(2)
    if "." in text:
        head, _, tail = text.partition(".")
        if re.fullmatch(r"\d{6}", head):
            return head
        if re.fullmatch(r"\d{6}", tail):
            return tail
    text = text.strip(".")
    if re.fullmatch(r"\d{6}", text):
        return text
    raise ValueError(f"标的代码不合法: {raw}")


def sec_of(pure: str) -> str:
    """6 位纯代码 → baostock 证券代码（688220→sh.688220，301080→sz.301080）。"""
    if pure.startswith("6"):
        return f"sh.{pure}"
    if pure.startswith(("0", "2", "3")):
        return f"sz.{pure}"
    if pure.startswith(("4", "8")):
        return f"bj.{pure}"
    raise ValueError(f"无法识别交易所: {pure}")


def default_data_dir() -> Path:
    env = os.environ.get("WB_QUAN_DATA_DIR")
    if env is not None:
        candidate = Path(env.strip() or "/data/quan/history")
        return candidate
    return Path("/data/quan/history")


# ---------------------------------------------------------------------------
# baostock 会话（单 login 复用 + 串行 + 失败重连，对齐 universe.py / gen_daily_backfill）
# ---------------------------------------------------------------------------


class BaoSession:
    def __init__(self, socket_timeout: float = 20.0) -> None:
        import socket

        import baostock as bs

        self._bs = bs
        self._socket_timeout = socket_timeout
        self._prev_timeout = socket.getdefaulttimeout()
        self._session_started: float | None = None
        # baostock 的 socket 无读超时：偶发卡住单次 recv 会僵死整轮，设全局读超时走重试。
        socket.setdefaulttimeout(socket_timeout)
        self.login()

    def login(self) -> None:
        last_msg = ""
        for _ in range(3):
            try:
                result = self._bs.login()
                if getattr(result, "error_code", "1") == "0":
                    self._session_started = time.monotonic()
                    return
                last_msg = getattr(result, "error_msg", "")
            except Exception as exc:  # noqa: BLE001
                last_msg = str(exc)
            time.sleep(2)
        self.close()
        raise SystemExit(f"baostock 登录失败: {last_msg}")

    def _ensure_session(self) -> None:
        # 长会话会被服务端掐断/降速（实测几分钟后从 ~1.5s/票 退化到 5~40s/票），
        # 每 120s 主动重登一次平滑吞吐。
        if self._session_started is None or time.monotonic() - self._session_started >= 120.0:
            self.relogin()

    def relogin(self) -> None:
        try:
            self._bs.logout()
        except Exception:  # noqa: BLE001
            pass
        self._session_started = None
        self.login()

    def query_daily(self, sec: str, start: str, end: str) -> list[list[str]]:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                self._ensure_session()
                rs = self._bs.query_history_k_data_plus(
                    sec, BS_FIELDS, start_date=start, end_date=end,
                    frequency="d", adjustflag="3",
                )
                if getattr(rs, "error_code", "1") != "0":
                    raise ValueError(
                        f"baostock 日线查询失败: {getattr(rs, 'error_msg', '')}"
                    )
                rows: list[list[str]] = []
                while rs.next():
                    rows.append(list(rs.get_row_data()))
                return rows
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt == 0:
                    try:
                        self.relogin()
                    except SystemExit:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(0.5)
        raise RuntimeError(f"{sec} 日线查询失败: {last_error}")

    def close(self) -> None:
        import socket

        try:
            self._bs.logout()
        except Exception:  # noqa: BLE001
            pass
        socket.setdefaulttimeout(self._prev_timeout)


def rows_to_frames(
    pure: str,
    rows: list[list[str]],
    factor: float,
) -> tuple[list[tuple], list[tuple]]:
    """baostock 行 → (daily_rows, adj_rows)。停牌日（OHLC 全空）跳过。"""
    daily: list[tuple] = []
    adj: list[tuple] = []
    for r in rows:
        if len(r) < 7 or not r[0]:
            continue
        if any(not x for x in r[1:5]):  # open/high/low/close 任一为空 = 停牌/无成交
            continue
        date = str(r[0])[:10]
        try:
            daily.append((
                pure, date,
                float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                int(float(r[5] or 0)), float(r[6] or 0),
            ))
            adj.append((pure, date, factor))
        except (TypeError, ValueError):
            continue
    return daily, adj


def latest_factors(adj_path: Path, pl: Any, codes: list[str]) -> dict[str, float]:
    """每只票现有最新 adj_factor（流式 group_by，避免全表驻留）。"""
    if not adj_path.exists():
        return {}
    try:
        frame = (
            pl.scan_parquet(adj_path)
            .filter(pl.col("code").is_in(codes))
            .sort("date")
            .group_by("code", maintain_order=True)
            .agg(pl.col("adj_factor").last().alias("f"))
            .collect(engine="streaming")
        )
        return {str(c): float(f) for c, f in frame.iter_rows()}
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 读取 adj_factor 最新因子失败（增量行将用 1.0）: {exc}", file=sys.stderr)
        return {}


def last_dates(daily_path: Path, pl: Any, codes: list[str]) -> dict[str, str]:
    """每只票在 daily.parquet 里的最后一根日期（流式）。"""
    try:
        frame = (
            pl.scan_parquet(daily_path)
            .filter(pl.col("code").is_in(codes))
            .group_by("code")
            .agg(pl.col("date").max().alias("last"))
            .collect(engine="streaming")
        )
        return {str(c): str(d)[:10] for c, d in frame.iter_rows()}
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 读取 daily 最后日期失败: {exc}", file=sys.stderr)
        return {}


def streaming_merge(
    target: Path, new_rows: list[tuple], out_path: Path, pl: Any, schema: dict,
    key_codes: list[str],
) -> int:
    """把增量 new_rows 并入 target，streaming 落盘到 out_path（不覆盖 target）。

    内存安全（766MB ECS）：**不做全表 sort/collect**。改为
      1. scan 目标 parquet，anti-filter 掉本轮涉及的代码（列存裁剪 + streaming）；
      2. 增量行先在内存里按 (code,date) 排序去重（仅涉及代码、行数很少）；
      3. concat(保留段, 增量段).sink_parquet(streaming)。
    这样既「增量覆盖同键旧行」，又保证输出整体 (code,date) 有序、峰值内存恒定。
    比 concat+全表 unique(keep=last) 更稳：后者在 polars streaming 下不保证保留末条。
    """
    affected = set(key_codes)
    if new_rows:
        seen: set[tuple[str, str]] = set()
        deduped_new: list[tuple] = []
        for row in sorted(new_rows, key=lambda r: (r[0], r[1])):
            k = (row[0], row[1])
            if k in seen:
                continue
            seen.add(k)
            deduped_new.append(row)
        new_rows = deduped_new
    if not new_rows:
        # 没有增量也要产出完整文件（便于 --no-replace 核对 / 只读挂载下 mv），直接 copy。
        shutil.copy2(target, out_path)
        return int(pl.scan_parquet(target).select(pl.len()).collect(engine="streaming")[0, 0])
    kept = pl.scan_parquet(target).filter(~pl.col("code").is_in(sorted(affected)))
    new_lf = pl.DataFrame(new_rows, schema=schema, orient="row").lazy()
    combined = pl.concat([kept, new_lf], how="vertical_relaxed")
    combined.sink_parquet(out_path, engine="streaming")
    return int(pl.scan_parquet(out_path).select(pl.len()).collect(engine="streaming")[0, 0])


def try_replace(staged: Path, target: Path, backup: bool) -> bool:
    """尝试把 staged 原子替换到 target；只读挂载返回 False 交运维手动 mv。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if backup and target.exists():
        stamp = time.strftime("%Y%m%d%H%M%S")
        try:
            shutil.copy2(target, target.with_name(f"{target.name}.bak_{stamp}"))
        except OSError as exc:
            print(f"[warn] 备份失败（只读挂载？）：{exc}", file=sys.stderr)
    try:
        os.replace(staged, target)
        return True
    except OSError as exc:
        print(
            f"[!!] 无法写入 {target}（容器内 /data/quan 为只读挂载）：{exc}\n"
            f"     合并结果已落在 {staged}，请在**宿主机**执行：\n"
            f"       docker cp layer-lab:{staged} {target}\n"
            f"       # 或：docker exec layer-lab cat {staged} > /srv/data/quan/history/{target.name}\n"
            f"     替换前先在宿主机备份原文件：\n"
            f"       cp {target} {target}.bak_$(date +%Y%m%d%H%M%S)",
            file=sys.stderr,
        )
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按需增量回补 daily/adj_factor parquet（指定代码+起止，streaming）",
    )
    parser.add_argument("--codes", required=True,
                        help="逗号分隔的标的，支持 688220 / sh.688220 / 688220.SH")
    parser.add_argument("--start", default=None,
                        help="起始日 YYYY-MM-DD（含）。缺省=每票 parquet 最后一根 +1 天")
    parser.add_argument("--end", default=None,
                        help="结束日 YYYY-MM-DD（含）。缺省=今天")
    parser.add_argument("--lookback-days", type=int, default=400,
                        help="某票在 parquet 无历史时（新入池）的回看天数，默认 400")
    parser.add_argument("--data-dir", default=None,
                        help=f"quan 数据目录（默认读 WB_QUAN_DATA_DIR，回落 {default_data_dir()}）")
    parser.add_argument("--out-dir", default="/data/backfill_out",
                        help="合并结果落地目录（容器内可写卷），默认 /data/backfill_out")
    parser.add_argument("--no-replace", action="store_true",
                        help="只落地到 out-dir，不替换目标 parquet（先人工核对）")
    parser.add_argument("--no-backup", action="store_true",
                        help="替换前不备份目标（默认会备份 .bak_<时间戳>）")
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()
    daily_path = data_dir / "daily.parquet"
    adj_path = data_dir / "adj_factor.parquet"
    if not daily_path.exists():
        raise SystemExit(f"缺少 daily.parquet: {daily_path}")

    codes: list[str] = []
    for raw in str(args.codes).split(","):
        raw = raw.strip()
        if not raw:
            continue
        codes.append(pure_code(raw))
    codes = list(dict.fromkeys(codes))
    if not codes:
        raise SystemExit("--codes 为空")

    today = dt.date.today()
    end = (dt.date.fromisoformat(args.end) if args.end else today).isoformat()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    last_map = last_dates(daily_path, pl, codes)
    factor_map = latest_factors(adj_path, pl, codes)

    print(f"[plan] codes={len(codes)} end={end} data_dir={data_dir}")
    print(f"[plan] out_dir={out_dir} replace={'no' if args.no_replace else 'yes'}")

    session = BaoSession()
    all_daily: list[tuple] = []
    all_adj: list[tuple] = []
    per_code_rows: dict[str, int] = {}
    n_fail = 0
    t0 = time.time()
    try:
        for i, pure in enumerate(codes, start=1):
            last = last_map.get(pure)
            if args.start:
                start = dt.date.fromisoformat(args.start).isoformat()
            elif last:
                start = (dt.date.fromisoformat(last) + dt.timedelta(days=1)).isoformat()
            else:
                start = (today - dt.timedelta(days=max(60, args.lookback_days))).isoformat()
            if start > end:
                print(f"[{i}/{len(codes)}] {pure}: 已是最新（last={last}），跳过")
                per_code_rows[pure] = 0
                continue
            factor = factor_map.get(pure, 1.0)
            if pure not in factor_map:
                print(f"[warn] {pure}: adj_factor 无历史，增量行因子用 1.0"
                      f"（若区间内有分红/拆股需 quan_quant 重建因子）", file=sys.stderr)
            try:
                rows = session.query_daily(sec_of(pure), start, end)
                daily_rows, adj_rows = rows_to_frames(pure, rows, factor)
                all_daily.extend(daily_rows)
                all_adj.extend(adj_rows)
                per_code_rows[pure] = len(daily_rows)
                print(f"[{i}/{len(codes)}] {pure}: {start}~{end} 拉 {len(daily_rows)} 行"
                      f"（last={last or '无'} factor={factor}）")
            except Exception as exc:  # noqa: BLE001 - 单票失败不终止整轮
                n_fail += 1
                per_code_rows[pure] = -1
                print(f"[{i}/{len(codes)}] {pure}: FAIL {exc}", file=sys.stderr)
            # 定期重登防会话退化（BaoSession._ensure_session 也会兜底）
            if i % 200 == 0:
                session.relogin()
    finally:
        session.close()

    got = [c for c, n in per_code_rows.items() if n > 0]
    print(f"[fetch] ok={len(got)} fail={n_fail} rows={len(all_daily)} "
          f"elapsed={time.time() - t0:.0f}s")
    if not all_daily:
        print("[fetch] 无新增行，nothing to do。")
        return 0

    # streaming merge → out-dir 暂存（只读挂载下 target 不可写，故统一落 out-dir 再替换）
    staged_daily = out_dir / "daily.parquet"
    staged_adj = out_dir / "adj_factor.parquet"
    n_daily = streaming_merge(daily_path, all_daily, staged_daily, pl, DAILY_SCHEMA, codes)
    print(f"[merge] daily -> {staged_daily} rows={n_daily} (+{len(all_daily)} 增量)")
    if adj_path.exists():
        n_adj = streaming_merge(adj_path, all_adj, staged_adj, pl, ADJ_SCHEMA, codes)
        print(f"[merge] adj_factor -> {staged_adj} rows={n_adj} (+{len(all_adj)} 增量)")

    # 校验：每只票在合并结果里的最后一根应 = 本轮拉到的最大日期
    merged_last = last_dates(staged_daily, pl, codes)
    for pure in got:
        expected = max(
            (r[1] for r in all_daily if r[0] == pure), default=None
        )
        actual = merged_last.get(pure)
        flag = "OK" if actual == expected else "MISMATCH"
        print(f"[verify] {pure}: merged_last={actual} expected={expected} {flag}")

    if args.no_replace:
        print(f"[done] 已落地到 {out_dir}（未替换目标）。核对后用 --no-replace 去掉再跑，"
              f"或手动 mv 到 {data_dir}。")
        return 0

    ok_d = try_replace(staged_daily, daily_path, backup=not args.no_backup)
    ok_a = True
    if adj_path.exists() and staged_adj.exists():
        ok_a = try_replace(staged_adj, adj_path, backup=not args.no_backup)
    if ok_d and ok_a:
        print(f"[done] 已替换 {daily_path}" + (f" + {adj_path}" if adj_path.exists() else ""))
        print("[hint] 服务侧 QuanStore 按 daily.parquet 的 mtime 缓存 latest_trade_date，"
              "文件已更新即自动失效，无需重启容器。")
        return 0
    print("[done] 目标只读，请按上方 [!!] 提示在宿主机完成 mv/替换。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())