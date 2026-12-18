"""回测报告「真实日线数据源」解析——列表、详情与存量迁移的唯一真相源。

历史包袱
--------
v4.0.4 (2026-12-18 17:12) 之前，``data_info.daily_source`` 写的是
``store.provider`` 或 ``market.QUAN_DAILY_SOURCE``，两者都是**适配层标识**
``quan_parquet``，在 ths 模式下也不变。所以旧报告里这个字段：

* 168 份是 ``quan_parquet``（其中 53 份实际跑的是 ths）；
* 450 份根本没有这个键。

直接拿它做列表「数据源」列会把大半报告标错或显示「—」。

判据优先级
----------
1. ``data_info.daily_source`` 取值为 ``quan`` / ``ths`` / ``universe_db``
   —— v4.0.4 起由 ``daily_source_of(store)`` 写入，是真值；
2. ``data_info.codes_with_daily`` 全库标的数指纹（仅存量报告）：
   2026-12-18 审计实测 ths=2023 / quan=2031，两源与配置、回测区间无关，
   502+117 份全库报告无一例外。上游数据变更后新报告走第 1 条真值，
   本指纹只用于修复历史快照，不会污染新报告；
3. 无法判定返回 ``None``（前端显示「—」）。

``quan_parquet`` / 空串**绝不作为有效源返回**，避免错误标签继续扩散。
"""
from __future__ import annotations

from typing import Any

# 存量报告的全库有日线标的数指纹（2026-12-18 审计；见
# reports/backtest-data-source-audit-20261218.md）。
_CODES_WITH_DAILY_FINGERPRINT: dict[int, str] = {2023: "ths", 2031: "quan"}

# v4.0.4 起 data_info.daily_source 允许的真值。
_RESOLVED_SOURCES = frozenset({"quan", "ths", "universe_db"})


def resolve_daily_source(report: dict[str, Any] | None) -> str | None:
    """解析报告真实日线数据源；无法判定返回 ``None``。

    只读，不改入参。供 ``storage`` 列表摘要、详情接口注入与存量迁移脚本共用。
    """
    if not isinstance(report, dict):
        return None
    info = report.get("data_info")
    if not isinstance(info, dict):
        return None

    declared = info.get("daily_source")
    if isinstance(declared, str) and declared.strip().lower() in _RESOLVED_SOURCES:
        return declared.strip().lower()

    codes = info.get("codes_with_daily")
    if isinstance(codes, int) and not isinstance(codes, bool):
        source = _CODES_WITH_DAILY_FINGERPRINT.get(codes)
        if source:
            return source

    return None
