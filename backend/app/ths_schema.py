"""THS 日线 schema 列映射的单一真相源（架构原则 1）。

服务侧 ``quan_data.QuanStore._ensure_ths_cache`` 与宿主机补数脚本
``deploy/ths_ingest_daily.py`` 都必须 import 本模块，不得各自维护一份映射。

两个方向：
- ``build_cache_frame``：THS dump → 精简缓存（quan schema：code/date/...）；
- ``build_ths_frame``：baostock 不复权日线（quan schema）→ THS dump schema。

THS ``date_ms`` 是**上海零点**毫秒（不是 UTC 零点）：
``2026-12-16 00:00:00+08:00`` = ``1797350400000`` = ``2026-12-15 16:00 UTC``。
因此把 quan ``date``（UTC 零点的 naive datetime）转成 THS ``date_ms`` 需要减 8 小时。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import polars as pl

SH_TZ = timezone(timedelta(hours=8))
SH_OFFSET_MS = 8 * 3600 * 1000

THS_DAILY_COLUMNS = (
    "thscode", "currency", "interval", "adjusted",
    "date_ms", "open_price", "high_price", "low_price", "close_price",
    "volume", "turnover",
)

CACHE_COLUMNS = (
    "code", "date", "open", "high", "low", "close", "volume", "amount",
)

# 供文档/验收脚本引用的列名字典（THS → 精简缓存）
THS_COLUMN_MAP = {
    "thscode": "code",
    "date_ms": "date",
    "open_price": "open",
    "high_price": "high",
    "low_price": "low",
    "close_price": "close",
    "volume": "volume",
    "turnover": "amount",
}


def sh_ms(day: str) -> int:
    """``YYYY-MM-DD`` → 上海零点毫秒时间戳。"""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=SH_TZ).timestamp() * 1000)


def ms_to_day(ms: int) -> str:
    """上海零点毫秒 → ``YYYY-MM-DD``。"""
    return datetime.fromtimestamp(ms / 1000, SH_TZ).strftime("%Y-%m-%d")


def to_thscode(bs_code: str) -> str:
    """baostock 代码 ``sz.300750`` → THS 代码 ``300750.SZ``。"""
    exch, num = bs_code.split(".", 1)
    return f"{num}.{exch.upper()}"


def to_bs_code(thscode: str) -> str | None:
    """THS 代码 ``300750.SZ`` → baostock 代码 ``sz.300750``；baostock 不支持 .BJ 返回 None。"""
    num, _, exch = thscode.partition(".")
    if not num or exch.upper() == "BJ":
        return None
    return f"{exch.lower()}.{num}"


def build_cache_frame(lf: pl.LazyFrame) -> pl.LazyFrame:
    """THS dump → 精简缓存 LazyFrame（与 ``QuanStore._ensure_ths_cache`` 逐列等价）。"""
    return lf.select([
        pl.col("thscode").str.split(".", literal=True).list.first().alias("code"),
        pl.col("date_ms")
        .cast(pl.Datetime("ms", time_zone="Asia/Shanghai"))
        .dt.strftime("%Y-%m-%d").alias("date"),
        pl.col("open_price").alias("open"),
        pl.col("high_price").alias("high"),
        pl.col("low_price").alias("low"),
        pl.col("close_price").alias("close"),
        pl.col("volume"),
        pl.col("turnover").alias("amount"),
    ])


def _map_thscode(raw: str) -> str:
    """6 位纯代码或 baostock 代码 → THS ``NNNNNN.EXCH``。"""
    code = str(raw or "").strip()
    if "." in code:
        left, _, right = code.partition(".")
        if left.lower() in ("sh", "sz", "bj"):
            return f"{right}.{left.upper()}"
        return f"{left}.{right.upper()}"
    if code.startswith("6"):
        return code + ".SH"
    if code.startswith(("4", "8", "9")):
        return code + ".BJ"
    return code + ".SZ"


def build_ths_frame(lf: pl.LazyFrame) -> pl.LazyFrame:
    """baostock 不复权日线（quan schema）→ THS dump schema。

    输入列：``code``（6 位纯代码或 ``sz.300750``）、``date``、``open/high/low/close``、
    ``volume``、``amount``。输出列顺序与线上 ``ths_daily_k_full.parquet`` 一致。
    """
    return lf.select([
        pl.col("code").alias("raw_code"),
        pl.col("date"),
        # baostock 停牌/退市票可能返回空字符串（amount/volume），按 0.0 落盘，
        # 与 THS dump 停牌日的 0 成交口径一致，不因单字段空值中断全量补数。
        pl.col("open").cast(pl.Float64, strict=False).fill_null(0.0).alias("open_price"),
        pl.col("high").cast(pl.Float64, strict=False).fill_null(0.0).alias("high_price"),
        pl.col("low").cast(pl.Float64, strict=False).fill_null(0.0).alias("low_price"),
        pl.col("close").cast(pl.Float64, strict=False).fill_null(0.0).alias("close_price"),
        pl.col("volume").cast(pl.Float64, strict=False).fill_null(0.0),
        pl.col("amount").cast(pl.Float64, strict=False).fill_null(0.0).alias("turnover"),
    ]).with_columns([
        pl.col("raw_code").map_elements(_map_thscode, return_dtype=pl.String).alias("thscode"),
        pl.lit("CNY").alias("currency"),
        pl.lit("1d").alias("interval"),
        pl.lit("none").alias("adjusted"),
        (pl.col("date").str.to_date().cast(pl.Datetime("ms"))
         .dt.epoch("ms") - SH_OFFSET_MS).alias("date_ms"),
    ]).select(list(THS_DAILY_COLUMNS))
