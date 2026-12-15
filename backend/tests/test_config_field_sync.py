"""守卫：后端 StrategyConfig 字段集必须与前端「带入回测」白名单对齐。

背景（2026-12-15）：前端 BacktestPage.tsx 的 fallbackConfig 同时承担两职——
1) 表单默认值；2) mergeKnown 的「只拷 base 已有键」白名单。后者意味着任何后端有、
fallbackConfig 没登记的字段，在「带入回测 / 应用预设」时都会被静默丢弃、回落默认值。
曾因 deep_loss_threshold / right_drawdown_max_adds 漏登记，同参回测出现 213.6% vs 225.3%
的结果漂移。本测试把「后端字段集 ⊆ 前端白名单」变成 CI 断言，杜绝再次靠人工记忆同步。

同时守卫 types.ts::StrategyConfig 接口声明的字段覆盖（checklist 第 3 项），避免补齐了
fallbackConfig 却漏了类型声明导致 tsc 报错。
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from app.domain import StrategyConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKTEST_PAGE = _REPO_ROOT / "frontend" / "src" / "pages" / "BacktestPage.tsx"
_TYPES_TS = _REPO_ROOT / "frontend" / "src" / "types.ts"

# 顶层键：行首两个空格 + 标识符 + 冒号。注释行（//）与嵌套对象不会误命中。
_TOP_LEVEL_KEY = re.compile(r"^\s{2}([A-Za-z_][A-Za-z0-9_]*)\s*[?]?\s*:", re.MULTILINE)


def _top_level_keys(source: str, start_marker: str, end_marker: str) -> set[str]:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return set(_TOP_LEVEL_KEY.findall(source[start:end]))


def _fallback_keys() -> set[str]:
    text = _BACKTEST_PAGE.read_text(encoding="utf-8")
    return _top_level_keys(text, "const fallbackConfig: StrategyConfig = {", "\n};")


def _types_keys() -> set[str]:
    text = _TYPES_TS.read_text(encoding="utf-8")
    return _top_level_keys(text, "export interface StrategyConfig {", "\n}")


def test_backend_fields_all_registered_in_fallback_config() -> None:
    """后端每个 StrategyConfig 字段都必须在 fallbackConfig 里登记，否则带入回测会丢。"""
    backend_fields = {f.name for f in dataclasses.fields(StrategyConfig)}
    missing = backend_fields - _fallback_keys()
    assert not missing, (
        "后端 StrategyConfig 字段未在前端 fallbackConfig 登记，"
        f"「带入回测」会静默丢弃这些值并回落默认：{sorted(missing)}"
    )


def test_backend_fields_all_declared_in_types() -> None:
    """后端每个 StrategyConfig 字段都应在 types.ts 的 StrategyConfig 接口声明。"""
    backend_fields = {f.name for f in dataclasses.fields(StrategyConfig)}
    missing = backend_fields - _types_keys()
    assert not missing, (
        "后端 StrategyConfig 字段未在前端 types.ts 声明类型，"
        f"补齐 fallbackConfig 后会 tsc 报错：{sorted(missing)}"
    )
