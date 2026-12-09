"""单标的档案接口（app.symbols.build_symbol_profile）与 store 摘要方法单测。

覆盖：
- 异常语义：非法代码 / 非双创（主板/ETF/北交所）→ ValueError；双创但本地无记录 → LookupError；
- 有记录但不可回测（无日线 / 区间 0 根 / 不足 21 根）→ 正常返回 dict + reasons；
- 区间裁剪、warnings（无换手 / 无 5 分钟 / 指数滞后）、data_freshness；
- include_quote=False 零网络调用；include_quote=True 失败只加 warning 不抛；
- UniverseStore / QuanStore 两套 store 新方法（daily_summary / daily_summary_in_range /
  minute5_summary / turnover_summary / index_summary / has_adj_factor / adjustment_for）。

不联网：market 用替身，include_quote=False 时绝不会调 fetch_quote。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.domain import Bar
from app.market import normalize_symbol
from app.symbols import build_symbol_profile
from app.trading_rules import board_of
from app.universe import BOARD_GEM, BOARD_INDEX, UniverseRow, UniverseStore

START = datetime(2025, 1, 1)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _QuoteMarket:
    """market 替身：normalize_symbol 委托真实实现，fetch_quote 计数/可配置行为。"""

    def __init__(self, *, quote: dict | None = None, error: Exception | None = None) -> None:
        self.quote = quote or {
            "symbol": "sz.300750", "name": "宁德时代", "price": 200.0,
            "change_pct": 0.01, "source": "tencent",
        }
        self.error = error
        self.fetch_calls = 0
        self.normalize_calls = 0

    def normalize_symbol(self, raw: str):
        self.normalize_calls += 1
        return normalize_symbol(raw)

    def fetch_quote(self, raw: str):
        self.fetch_calls += 1
        if self.error is not None:
            raise self.error
        return self.quote, None


def _bars(
    code: str, count: int, *, start: datetime = START, price: float = 100.0,
    turnover: float | None = 0.05,
) -> list[Bar]:
    result: list[Bar] = []
    previous: float | None = None
    for index in range(count):
        close = price + index * 0.1
        result.append(Bar(
            timestamp=start + timedelta(days=index), symbol=code,
            open=close, high=close * 1.01, low=close * 0.99, close=close,
            volume=1e6, amount=6e8, timeframe="daily",
            turnover_rate=turnover,
            prev_close=previous if previous is not None else close,
        ))
        previous = close
    return result


def _store_with_symbol(
    path, *, count: int = 80, code: str = "sz.300750", name: str = "宁德时代",
    with_daily: bool = True, with_index: bool = True, index_count: int | None = None,
    turnover: float | None = 0.05,
) -> UniverseStore:
    store = UniverseStore(path)
    store.upsert_rows([UniverseRow(code=code, board=board_of(code), name=name)])
    if with_daily:
        store.upsert_daily(code, _bars(code, count, turnover=turnover))
    if with_index:
        index_code = BOARD_INDEX[BOARD_GEM]
        store.upsert_index(index_code, _bars(index_code, index_count or count))
    return store


# ---------------------------------------------------------------------------
# 异常语义：400 / 404
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["sh.600519", "600519", "sz.159915", "159915",
                                 "830799", "sh.900901", "sz.200002"])
def test_profile_rejects_non_gem_star(tmp_path, raw):
    """主板 / ETF / 北交所 / B 股 → ValueError（API 层 400）。"""
    store = UniverseStore(tmp_path / "u.db")
    with pytest.raises(ValueError):
        build_symbol_profile(store, _QuoteMarket(), raw)


@pytest.mark.parametrize("raw", ["", "abc", "12", "sz.12345", "xx.300750"])
def test_profile_rejects_invalid_code(tmp_path, raw):
    """空/非法格式/不可识别交易所 → ValueError（API 层 400）。"""
    store = UniverseStore(tmp_path / "u.db")
    with pytest.raises(ValueError):
        build_symbol_profile(store, _QuoteMarket(), raw)


def test_profile_unknown_double_innovation_raises_lookup(tmp_path):
    """是双创代码但本地数据源完全无记录 → LookupError（API 层 404）。"""
    store = UniverseStore(tmp_path / "u.db")
    with pytest.raises(LookupError):
        build_symbol_profile(store, _QuoteMarket(), "300750")


# ---------------------------------------------------------------------------
# 有记录但不可回测 / 区间裁剪 / warnings
# ---------------------------------------------------------------------------


def test_profile_no_daily_is_not_backtestable(tmp_path):
    """只有代码表记录、没有日线：正常返回 dict，backtestable=false + reasons。"""
    store = _store_with_symbol(tmp_path / "u.db", with_daily=False, with_index=False)
    profile = build_symbol_profile(store, _QuoteMarket(), "300750")

    assert profile["symbol"] == "sz.300750"
    assert profile["code"] == "300750"
    assert profile["exchange"] == "sz"
    assert profile["board"] == BOARD_GEM
    assert profile["name"] == "宁德时代"
    assert profile["has_daily"] is False
    assert profile["first_date"] is None and profile["last_date"] is None
    assert profile["bar_count"] == 0
    assert profile["backtestable"] is False
    assert profile["reasons"], "不可回测必须给出原因"
    assert any("日线" in reason for reason in profile["reasons"])
    assert profile["quote"] is None


def test_profile_range_clip_and_backtestable(tmp_path):
    """start_date/end_date 裁剪 range（区间根数），全量 first/last 保持不变。"""
    store = _store_with_symbol(tmp_path / "u.db", count=80)
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(80)]

    # 区间 40 根 → 可回测
    profile = build_symbol_profile(
        store, _QuoteMarket(), "300750",
        start_date=dates[20], end_date=dates[59],
    )
    assert profile["bar_count"] == 80
    assert profile["first_date"] == dates[0]
    assert profile["last_date"] == dates[-1]
    assert profile["range"] == {
        "start_date": dates[20], "end_date": dates[59], "bar_count": 40,
    }
    assert profile["backtestable"] is True
    assert profile["reasons"] == []

    # 区间 10 根 → 不足 21 根，不可回测
    short = build_symbol_profile(
        store, _QuoteMarket(), "300750",
        start_date=dates[70], end_date=dates[79],
    )
    assert short["range"]["bar_count"] == 10
    assert short["backtestable"] is False
    assert any("21" in reason for reason in short["reasons"])

    # 区间外（end 早于数据起点）→ 0 根
    outside = build_symbol_profile(
        store, _QuoteMarket(), "300750",
        start_date="2020-01-01", end_date="2020-02-01",
    )
    assert outside["range"]["bar_count"] == 0
    assert outside["backtestable"] is False


def test_profile_warnings_for_missing_data(tmp_path):
    """无换手 / 无 5 分钟 / 无板块指数 → 三条 warning（code 与前端契约一致）。"""
    store = _store_with_symbol(
        tmp_path / "u.db", count=80, with_index=False, turnover=None,
    )
    profile = build_symbol_profile(store, _QuoteMarket(), "300750")

    codes = {warning["code"] for warning in profile["warnings"]}
    assert "t_unavailable_no_turnover" in codes
    assert "minute5_missing" in codes
    assert "index_stale" in codes
    assert all(warning.get("message") for warning in profile["warnings"])
    assert profile["has_minute5"] is False
    assert profile["turnover_last_date"] is None
    assert profile["has_index"] is False
    assert profile["index_stale_days"] == 0


def test_profile_index_stale_days(tmp_path):
    """板块指数日线落后于标的 → index_stale_days > 0 且带 index_stale warning。"""
    store = UniverseStore(tmp_path / "u.db")
    code = "sz.300750"
    store.upsert_rows([UniverseRow(code=code, board=BOARD_GEM, name="宁德时代")])
    store.upsert_daily(code, _bars(code, 80))
    # 指数只有前 60 根
    store.upsert_index(BOARD_INDEX[BOARD_GEM], _bars(BOARD_INDEX[BOARD_GEM], 60))

    profile = build_symbol_profile(store, _QuoteMarket(), "300750")
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(80)]
    assert profile["has_index"] is True
    assert profile["index_last_date"] == dates[59]
    assert profile["index_stale_days"] == (START + timedelta(days=79)).date().toordinal() - \
        (START + timedelta(days=59)).date().toordinal()
    assert any(
        warning["code"] == "index_stale" and dates[59] in warning["message"]
        for warning in profile["warnings"]
    )


def test_profile_data_freshness(tmp_path):
    """data_freshness：标的最后一根日线 vs 全库最新交易日的滞后天数。"""
    store = _store_with_symbol(tmp_path / "u.db", count=80)
    profile = build_symbol_profile(store, _QuoteMarket(), "300750")
    freshness = profile["data_freshness"]
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(80)]
    assert freshness["last_date"] == dates[-1]
    assert freshness["latest_trade_date"] == dates[-1]
    assert freshness["lag_days"] == 0
    assert freshness["is_stale"] is False


# ---------------------------------------------------------------------------
# 实时行情：默认零网络调用
# ---------------------------------------------------------------------------


def test_profile_without_quote_never_calls_fetch_quote(tmp_path):
    """include_quote=False（默认）时 fetch_quote 必须零调用。"""
    store = _store_with_symbol(tmp_path / "u.db", count=80)
    market = _QuoteMarket()
    profile = build_symbol_profile(store, market, "300750")
    assert market.fetch_calls == 0
    assert profile["quote"] is None


def test_profile_with_quote_failure_only_warns(tmp_path):
    """include_quote=True 且网络失败：不抛错，quote=None + realtime_unavailable warning。"""
    store = _store_with_symbol(tmp_path / "u.db", count=80)
    market = _QuoteMarket(error=RuntimeError("network down"))
    profile = build_symbol_profile(
        store, market, "300750", include_quote=True,
    )
    assert market.fetch_calls == 1
    assert profile["quote"] is None
    assert any(
        warning["code"] == "realtime_unavailable" for warning in profile["warnings"]
    )


def test_profile_with_quote_success(tmp_path):
    """include_quote=True 成功：quote 透传，名称可回填（代码表无名称时 name_source=quote）。"""
    store = _store_with_symbol(tmp_path / "u.db", count=80, name="")
    market = _QuoteMarket()
    profile = build_symbol_profile(store, market, "300750", include_quote=True)
    assert market.fetch_calls == 1
    assert profile["quote"]["price"] == 200.0
    assert profile["name"] == "宁德时代"
    assert profile["name_source"] == "tencent_quote"


# ---------------------------------------------------------------------------
# store 摘要方法：UniverseStore
# ---------------------------------------------------------------------------


def test_universe_store_summary_methods(tmp_path):
    store = _store_with_symbol(tmp_path / "u.db", count=40)
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(40)]

    daily = store.daily_summary("sz.300750")
    assert daily == {"first_date": dates[0], "last_date": dates[-1], "bar_count": 40}
    assert store.daily_summary("sz.300799") is None

    ranged = store.daily_summary_in_range("sz.300750", dates[10], dates[19])
    assert ranged == {"first_date": dates[10], "last_date": dates[19], "bar_count": 10}
    assert store.daily_summary_in_range("sz.300750", "2020-01-01", "2020-02-01") is None

    assert store.minute5_summary("sz.300750") is None
    turnover = store.turnover_summary("sz.300750")
    assert turnover["last_date"] == dates[-1] and turnover["bar_count"] == 40
    assert store.turnover_summary("sz.300799") is None

    index = store.index_summary(BOARD_INDEX[BOARD_GEM])
    assert index["bar_count"] == 40 and index["last_date"] == dates[-1]
    assert store.index_summary("sh.000300") is None

    assert store.has_adj_factor("sz.300750") is False
    assert store.adjustment_for("sz.300750") == "qfq_baostock"


def test_universe_store_turnover_summary_none_without_turnover(tmp_path):
    store = _store_with_symbol(tmp_path / "u.db", count=20, turnover=None)
    assert store.turnover_summary("sz.300750") is None


# ---------------------------------------------------------------------------
# store 摘要方法 / profile：QuanStore（polars parquet 小数据集）
# ---------------------------------------------------------------------------


def _write_quan_dataset(root) -> None:
    pl = pytest.importorskip("polars")
    root.mkdir(parents=True, exist_ok=True)
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(80)]
    count = len(dates)
    pl.DataFrame({
        "code": ["300750"] * count, "date": dates,
        "open": [100.0] * count, "high": [101.0] * count,
        "low": [99.0] * count, "close": [100.0] * count,
        "volume": [1_000_000] * count, "amount": [1e8] * count,
    }).write_parquet(root / "daily.parquet")
    pl.DataFrame({
        "code": ["300750"], "name": ["宁德时代"], "st": [False],
        "list_date": ["2018-06-11"], "delisted": [False],
    }).write_parquet(root / "stock_basic.parquet")
    pl.DataFrame({
        "code": ["300750"] * count, "date": dates, "adj_factor": [1.0] * count,
    }).write_parquet(root / "adj_factor.parquet")
    pl.DataFrame({
        "index_key": ["399006"] * count, "date": dates,
        "open": [6000.0] * count, "high": [6010.0] * count,
        "low": [5990.0] * count, "close": [6000.0] * count,
        "volume": [1e9] * count, "amount": [1e11] * count,
    }).write_parquet(root / "index_daily.parquet")
    pl.DataFrame({
        "code": ["300750"] * count, "date": dates, "turnover": [0.05] * count,
    }).write_parquet(root / "turnover_daily.parquet")
    minute5 = root / "minute5"
    minute5.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "date": [f"{day} 09:35" for day in dates],
        "open": [100.0] * count, "high": [101.0] * count,
        "low": [99.0] * count, "close": [100.0] * count,
        "volume": [1000] * count, "amount": [1e5] * count,
    }).write_parquet(minute5 / "300750.parquet")


def test_quan_store_summary_methods_and_profile(tmp_path):
    from app.quan_data import QuanStore

    root = tmp_path / "quan"
    _write_quan_dataset(root)
    store = QuanStore(root)
    # 固定 turnover 路径，避免读取宿主 /data 下的真实数据。
    store.turnover_path = root / "turnover_daily.parquet"
    dates = [(START + timedelta(days=index)).date().isoformat() for index in range(80)]

    daily = store.daily_summary("sz.300750")
    assert daily == {"first_date": dates[0], "last_date": dates[-1], "bar_count": 80}
    assert store.daily_summary("sz.399999") is None
    assert store.daily_summary_in_range("sz.300750", dates[10], dates[29]) == {
        "first_date": dates[10], "last_date": dates[29], "bar_count": 20,
    }
    minute5 = store.minute5_summary("sz.300750")
    assert minute5["bar_count"] == 80 and minute5["first_date"] == dates[0]
    turnover = store.turnover_summary("sz.300750")
    assert turnover["last_date"] == dates[-1] and turnover["bar_count"] == 80
    index = store.index_summary("sz.399006")
    assert index["bar_count"] == 80 and index["last_date"] == dates[-1]
    assert store.has_adj_factor("sz.300750") is True
    assert store.adjustment_for("sz.300750") == "qfq_with_raw_fallback"

    market = _QuoteMarket()
    profile = build_symbol_profile(store, market, "300750")
    assert market.fetch_calls == 0
    assert profile["symbol"] == "sz.300750"
    assert profile["board"] == BOARD_GEM
    assert profile["name"] == "宁德时代"
    assert profile["has_daily"] is True
    assert profile["has_minute5"] is True
    assert profile["has_adj"] is True
    assert profile["adjustment"] == "qfq_with_raw_fallback"
    assert profile["turnover_last_date"] == dates[-1]
    assert profile["index_code"] == "sz.399006"
    assert profile["has_index"] is True
    assert profile["backtestable"] is True
    assert profile["warnings"] == []
    assert profile["data_freshness"]["latest_trade_date"] == dates[-1]
