"""日线源 + 复权因子源可切换（quan ↔ 同花顺 dump）单测（TDD 准备）。

不联网、不依赖真实 175MB dump：用 pytest tmp_path + polars 写 mini parquet 样本。
接口契约来自 docs/agents/daily-source-switch-design.md 与
docs/agents/factor-source-switch-design.md：

- 默认（未设 WB_DAILY_SOURCE）：ths dump / _daily_schema == "ths"（2026-12-27 起默认 ths；dump 缺失回落 quan）；
- WB_DAILY_SOURCE=quan：daily.parquet / _daily_schema == "quan"，行为逐字节不变；
- WB_DAILY_SOURCE=ths：daily_path 指向 dump、_daily_schema == "ths"、_daily_lazy() 做 schema 映射；
- dump 不存在：静默回落 quan，不抛异常；
- 因子：has_adj_factor / adjustment_for / factor_anomaly_codes 走事件流口径；
- 事件流按 asof 取前收，step = 前收 / [(前收 - 现金分红 + 配股价×配股比例)
  / (1 + 送股比例 + 配股比例)] 累乘得后复权因子，前复权仍走 _adjust_frame 归一。

每个测试通过 monkeypatch 设置环境变量，teardown 自动恢复（fixture 内 delenv）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pl = pytest.importorskip("polars")

from app.quan_data import QuanStore, daily_source_of
from app.universe import UniverseStore

# ---------------------------------------------------------------------------
# 造数常量 / 工具
# ---------------------------------------------------------------------------

DATES = ["2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]
THS_CLOSE = {
    "600519.SH": [98.0, 100.0, 99.0, 99.5, 100.0],
    "000001.SZ": [11.0, 11.2, 11.1, 11.3, 11.4],
    "688981.SH": [50.0, 51.0, 50.5, 51.5, 52.0],
    "300750.SZ": [105.0, 107.0, 106.5, 107.0, 108.0],
}
QUAN_CLOSE = [10.0 + i for i in range(len(DATES))]
QUAN_AMOUNT = 9_000_000.0
_SHANGHAI = timezone(timedelta(hours=8))

QUAN_DAILY_SCHEMA = {
    "code": pl.String, "date": pl.String, "open": pl.Float64, "high": pl.Float64,
    "low": pl.Float64, "close": pl.Float64, "volume": pl.Int64, "amount": pl.Float64,
}
QUAN_ADJ_SCHEMA = {"code": pl.String, "date": pl.String, "adj_factor": pl.Float64}
BASIC_SCHEMA = {
    "code": pl.String, "name": pl.String, "st": pl.Boolean,
    "list_date": pl.String, "delisted": pl.Boolean,
}
THS_DAILY_SCHEMA = {
    "thscode": pl.String, "currency": pl.String, "interval": pl.String,
    "adjusted": pl.String, "date_ms": pl.Int64,
    "open_price": pl.Float64, "high_price": pl.Float64,
    "low_price": pl.Float64, "close_price": pl.Float64,
    "volume": pl.Int64, "turnover": pl.Float64,
}
EVENT_SCHEMA = {
    "thscode": pl.String, "ticker": pl.String, "ex_date_ms": pl.Int64,
    "dividend_per_share": pl.Float64, "per_share_bonus": pl.Float64,
    "allotment_ratio": pl.Float64, "allotment_price": pl.Float64,
    "currency": pl.String,
}


def _date_ms(day: str) -> int:
    """YYYY-MM-DD → Asia/Shanghai 零点的 epoch 毫秒（不依赖 zoneinfo/tzdata）。"""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=_SHANGHAI).timestamp() * 1000)


def _write(path: Path, rows: list[dict], schema: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema=schema).write_parquet(path)


def _ths_amount(index: int) -> float:
    return 1_000_000.0 + 1000.0 * index


def _event_row(
    thscode: str, ex_date: str, *, dividend: float = 0.0, bonus: float = 0.0,
    allot_ratio: float = 0.0, allot_price: float = 0.0,
) -> dict:
    return {
        "thscode": thscode, "ticker": thscode.split(".")[0],
        "ex_date_ms": _date_ms(ex_date), "dividend_per_share": dividend,
        "per_share_bonus": bonus, "allotment_ratio": allot_ratio,
        "allotment_price": allot_price, "currency": "CNY",
    }


def _enable_ths(monkeypatch, data: dict, ths_path: Path | None = None) -> None:
    monkeypatch.setenv("WB_DAILY_SOURCE", "ths")
    if ths_path is not None:
        monkeypatch.setenv("WB_THS_DAILY_PATH", str(ths_path))


@pytest.fixture()
def mini_data(tmp_path: Path, monkeypatch) -> dict:
    """mini quan 目录 + ths dump + 事件流；monkeypatch 负责测试后恢复环境变量。"""
    for key in ("WB_DAILY_SOURCE", "WB_THS_DAILY_PATH", "WB_QUAN_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)

    root = tmp_path / "quan"
    root.mkdir()
    daily: list[dict] = []
    adj: list[dict] = []
    basic: list[dict] = []
    ths_rows: list[dict] = []

    for thscode, closes in THS_CLOSE.items():
        pure = thscode.split(".")[0]
        basic.append({
            "code": pure, "name": f"样本{pure}", "st": False,
            "list_date": "2010-01-04", "delisted": False,
        })
        for index, (day, ths_close) in enumerate(zip(DATES, closes)):
            daily.append({
                "code": pure, "date": day, "open": QUAN_CLOSE[index] * 0.999,
                "high": QUAN_CLOSE[index] * 1.01, "low": QUAN_CLOSE[index] * 0.99,
                "close": QUAN_CLOSE[index], "volume": 100, "amount": QUAN_AMOUNT,
            })
            # quan 对照：300750 在 2026-11-09 因子腰斩（设计文档中的脏数据场景），其余票恒 1。
            factor = 1.9568 if (pure == "300750" and index < 2) else (
                1.0039 if pure == "300750" else 1.0
            )
            adj.append({"code": pure, "date": day, "adj_factor": factor})
            ths_rows.append({
                "thscode": thscode, "currency": "CNY", "interval": "day",
                "adjusted": "none", "date_ms": _date_ms(day),
                "open_price": ths_close * 0.998, "high_price": ths_close * 1.01,
                "low_price": ths_close * 0.99, "close_price": ths_close,
                "volume": 10_000 + index, "turnover": _ths_amount(index),
            })

    _write(root / "daily.parquet", daily, QUAN_DAILY_SCHEMA)
    _write(root / "adj_factor.parquet", adj, QUAN_ADJ_SCHEMA)
    _write(root / "stock_basic.parquet", basic, BASIC_SCHEMA)
    ths_path = root / "ths_daily_k_full.parquet"
    _write(ths_path, ths_rows, THS_DAILY_SCHEMA)
    event_path = root / "ths_adjustment_factors.parquet"
    # 共享样本：仅 000001 有事件，600519/688981/300750 默认无事件。
    _write(event_path, [_event_row("000001.SZ", "2026-11-09", dividend=0.1)], EVENT_SCHEMA)

    monkeypatch.setenv("WB_QUAN_DATA_DIR", str(root))
    return {
        "root": root, "ths_path": ths_path, "event_path": event_path,
    }


def _store(data: dict) -> QuanStore:
    return QuanStore(Path(data["root"]))


# ---------------------------------------------------------------------------
# a) 默认源：零行为变化
# ---------------------------------------------------------------------------


def test_quan_source_keeps_quan_paths_and_prices(mini_data, monkeypatch):
    """显式 WB_DAILY_SOURCE=quan：走 daily.parquet，行为逐字节不变。"""
    monkeypatch.setenv("WB_DAILY_SOURCE", "quan")
    store = _store(mini_data)
    assert store.daily_path == Path(mini_data["root"]) / "daily.parquet"
    assert store._daily_schema == "quan"
    # 数据血缘标识：日线源 == quan；provider 仍是适配层标签 quan_parquet（不变）。
    assert store.daily_source == "quan"
    assert store.provider == "quan_parquet"
    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert [bar.close for bar in bars] == QUAN_CLOSE
    assert [bar.amount for bar in bars] == [QUAN_AMOUNT] * len(DATES)


def test_default_source_uses_ths_paths(mini_data):
    """未设 WB_DAILY_SOURCE 时默认走 ths dump（2026-12-27 起）。"""
    store = _store(mini_data)
    assert store.daily_path == mini_data["ths_path"]
    assert store._daily_schema == "ths"
    assert store.daily_source == "ths"
    assert store.provider == "quan_parquet"


# ---------------------------------------------------------------------------
# b) ths schema 映射 + load_bars
# ---------------------------------------------------------------------------


def test_ths_schema_mapping_and_load_bars(mini_data, monkeypatch):
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    assert store.daily_path == mini_data["ths_path"]
    assert store._daily_schema == "ths"
    # ths 模式下日线源标识必须跟着变；provider 保持 quan_parquet（多处分支判断依赖它）。
    assert store.daily_source == "ths"
    assert store.provider == "quan_parquet"
    assert store.event_path == Path(mini_data["root"]) / "ths_adjustment_factors.parquet"

    frame = (
        store._daily_lazy()
        .filter(pl.col("code") == "600519")
        .sort("date")
        .collect()
    )
    for column in ("code", "date", "open", "high", "low", "close", "volume", "amount"):
        assert column in frame.columns
    for dropped in ("thscode", "date_ms", "currency", "interval", "adjusted"):
        assert dropped not in frame.columns
    assert frame["code"].to_list() == ["600519"] * len(DATES)
    assert frame["date"].to_list() == DATES
    assert frame["close"].to_list() == THS_CLOSE["600519.SH"]
    assert frame["amount"].to_list() == [_ths_amount(i) for i in range(len(DATES))]

    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert [bar.date for bar in bars] == DATES
    assert [bar.close for bar in bars] == THS_CLOSE["600519.SH"]
    assert [bar.amount for bar in bars] == [_ths_amount(i) for i in range(len(DATES))]
    assert all(bar.symbol == "sh.600519" and bar.timeframe == "daily" for bar in bars)
    assert bars[1].prev_close == bars[0].close


# ---------------------------------------------------------------------------
# c) dump 不存在：静默回落 quan
# ---------------------------------------------------------------------------


def test_ths_missing_explicit_dump_silently_falls_back(mini_data, monkeypatch):
    missing = Path(mini_data["root"]) / "missing-ths-dump.parquet"
    _enable_ths(monkeypatch, mini_data, ths_path=missing)
    store = _store(mini_data)
    assert store.daily_path == Path(mini_data["root"]) / "daily.parquet"
    assert store._daily_schema == "quan"
    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert [bar.close for bar in bars] == QUAN_CLOSE


def test_ths_missing_default_dump_silently_falls_back(mini_data, monkeypatch):
    # 未设 WB_THS_DAILY_PATH，默认 <data_dir>/ths_daily_k_full.parquet 不存在。
    Path(mini_data["ths_path"]).unlink()
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    assert store.daily_path == Path(mini_data["root"]) / "daily.parquet"
    assert store._daily_schema == "quan"
    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert [bar.close for bar in bars] == QUAN_CLOSE


# ---------------------------------------------------------------------------
# d) ths 复权标签：无事件票因子恒 1，不再降级 raw fallback
# ---------------------------------------------------------------------------


def test_ths_factor_labels(mini_data, monkeypatch):
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    # 688981 有日线但无事件：ths 口径应为 True（quan 口径下为 False）。
    assert store.has_adj_factor("688981") is True
    assert store.has_adj_factor("000001") is True
    assert store.adjustment_for("600519") == "qfq"
    # quan adj_factor 里的 300750 腰斩不应污染 ths 口径。
    assert store.factor_anomaly_codes() == set()


# ---------------------------------------------------------------------------
# e) 事件 → 因子公式与手算一致 + 前复权仍按 factor_ref 归一
# ---------------------------------------------------------------------------


def test_ths_factor_step_matches_hand_calculation(mini_data, monkeypatch):
    # 600519 在 2026-11-09 现金分红 1 元；前一交易日 2026-11-06 收盘 100 元。
    # step = 100 / [(100 - 1 + 0) / (1 + 0 + 0)] = 100 / 99。
    _write(
        Path(mini_data["event_path"]),
        [_event_row("600519.SH", "2026-11-09", dividend=1.0)],
        EVENT_SCHEMA,
    )
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)

    frame = store._adj_frame(["600519"], end="2026-11-11")
    rows = {
        str(row["date"]): float(row["adj_factor"])
        for row in frame.iter_rows(named=True)
    }
    assert set(rows) == {"2026-11-09"}
    assert rows["2026-11-09"] == pytest.approx(100.0 / 99.0, abs=1e-4)

    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert bars[0].close == pytest.approx(98.0 / (100.0 / 99.0), abs=1e-4)
    assert bars[2].close == pytest.approx(99.0, abs=1e-4)


# ---------------------------------------------------------------------------
# f) 300750 场景：ths 因子单调不减，与 quan 腰斩对照
# ---------------------------------------------------------------------------


def test_ths_300750_factor_series_is_monotonic(mini_data, monkeypatch):
    # 两次小额现金分红：step1 = 107/(107-0.5)，step2 = 106.5/(106.5-0.5)。
    _write(
        Path(mini_data["event_path"]),
        [
            _event_row("300750.SZ", "2026-11-09", dividend=0.5),
            _event_row("300750.SZ", "2026-11-10", dividend=0.5),
        ],
        EVENT_SCHEMA,
    )
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)

    frame = store._adj_frame(["300750"])
    rows = sorted(
        (str(row["date"]), float(row["adj_factor"]))
        for row in frame.iter_rows(named=True)
    )
    assert [day for day, _ in rows] == ["2026-11-09", "2026-11-10"]
    values = [factor for _, factor in rows]
    assert values[0] == pytest.approx(107.0 / 106.5, abs=1e-4)
    assert values[1] == pytest.approx(values[0] * 106.5 / 106.0, abs=1e-4)
    assert all(later >= earlier - 1e-9 for earlier, later in zip(values, values[1:]))
    assert values[-1] < 1.05  # 不存在 quan 侧的因子腰斩
    assert store.factor_anomaly_codes() == set()
    assert store.has_adj_factor("300750") is True

    # 对照组：显式 quan 模式下，mini adj_factor 的腰斩确实被识别为异常。
    monkeypatch.setenv("WB_DAILY_SOURCE", "quan")
    quan_store = _store(mini_data)
    assert quan_store.factor_anomaly_codes() == {"300750"}


# ---------------------------------------------------------------------------
# g) 覆盖日线摘要 / DailyPanel：不能绕过 _daily_lazy() / _adj_frame()
# ---------------------------------------------------------------------------


def test_ths_daily_summary_uses_mapped_schema(mini_data, monkeypatch):
    """ths dump 没有 code/date 列，摘要必须走 _daily_lazy() 映射后的 schema。"""
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    assert store.daily_summary("sz.300750") == {
        "first_date": DATES[0], "last_date": DATES[-1], "bar_count": len(DATES),
    }
    ranged = store.daily_summary_in_range("sz.300750", DATES[1], DATES[3])
    assert ranged["bar_count"] == 3
    assert ranged["first_date"] == DATES[1]
    assert ranged["last_date"] == DATES[3]


def test_ths_daily_panel_uses_event_factors_not_quan_adj(mini_data, monkeypatch):
    """DailyPanel 必须走 _adj_frame()：ths 模式无事件票因子恒 1，不被 quan 腰斩污染。"""
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    panel = store.load_daily_panel(["sz.300750"], end=DATES[-1])
    assert "300750" not in set(panel._adj["code"].to_list())
    bars = panel.history(["sz.300750"], DATES[-1], max_rows=None)["sz.300750"]
    assert [bar.close for bar in bars] == pytest.approx(THS_CLOSE["300750.SZ"])

    # 对照：quan 模式仍读 adj_factor.parquet 的腰斩因子。
    monkeypatch.setenv("WB_DAILY_SOURCE", "quan")
    quan_panel = _store(mini_data).load_daily_panel(["sz.300750"], end=DATES[-1])
    assert "300750" in set(quan_panel._adj["code"].to_list())
    quan_factors = [
        float(row["adj_factor"])
        for row in quan_panel._adj.iter_rows(named=True)
        if row["code"] == "300750"
    ]
    assert len(quan_factors) == len(DATES)
    assert quan_factors[0] > quan_factors[-1]  # quan 腰斩；ths 侧该票无事件、因子恒 1


def test_ths_future_event_does_not_shift_qfq_baseline(mini_data, monkeypatch):
    """事件流比日线更新时，晚于最后一根日线的事件不得进入因子表。"""
    _write(
        Path(mini_data["event_path"]),
        [_event_row("600519.SH", "2026-11-12", dividend=1.0)],  # 晚于 DATES[-1]
        EVENT_SCHEMA,
    )
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    assert store._adj_frame(["600519"]).height == 0
    bars = store.load_bars(["sh.600519"], max_rows=None)["sh.600519"]
    assert bars[-1].close == pytest.approx(THS_CLOSE["600519.SH"][-1])


def test_ths_factor_cache_full_market_then_filter(mini_data, monkeypatch):
    """全市场因子表只推导一次并缓存；不同 codes/end 只过滤，结果一致。"""
    _write(
        Path(mini_data["event_path"]),
        [_event_row("600519.SH", "2026-11-09", dividend=1.0)],
        EVENT_SCHEMA,
    )
    _enable_ths(monkeypatch, mini_data)
    store = _store(mini_data)
    calls = {"n": 0}
    original = store._build_all_event_factors

    def counted():
        calls["n"] += 1
        return original()

    store._build_all_event_factors = counted
    first = store._adj_frame(["600519"], end="2026-11-11")
    second = store._adj_frame(["600519", "000001"], end="2026-11-10")
    third = store._adj_frame(["600519"])
    assert calls["n"] == 1  # 三次调用只推导一次
    rows1 = [(str(r["date"]), float(r["adj_factor"])) for r in first.iter_rows(named=True)]
    rows2 = [(str(r["date"]), float(r["adj_factor"])) for r in second.iter_rows(named=True)]
    rows3 = [(str(r["date"]), float(r["adj_factor"])) for r in third.iter_rows(named=True)]
    assert rows1 == [("2026-11-09", pytest.approx(100.0 / 99.0, abs=1e-4))]
    assert rows2 == rows1  # end=11-10 也含 11-09 事件
    assert rows3 == rows1


# ---------------------------------------------------------------------------
# h) 报告数据血缘：daily_source / daily_source_of（唯一解析入口）/ describe
# ---------------------------------------------------------------------------


def test_describe_exposes_daily_source(mini_data):
    """数据源摘要带上日线来源，供 /api/health 与页面展示（默认 ths）。"""
    store = _store(mini_data)
    assert store.describe()["daily_source"] == "ths"


def test_daily_source_of_resolves_explicit_then_provider_then_fallback(tmp_path):
    """解析优先级：显式 daily_source → provider → universe_db。"""

    class _ProviderOnly:
        provider = "quan_parquet"

    assert daily_source_of(_ProviderOnly()) == "quan_parquet"
    # 无属性桩数据层（旧 baostock / universe.db 链路）兜底。
    assert daily_source_of(object()) == "universe_db"
    assert daily_source_of(None) == "universe_db"

    universe = UniverseStore(tmp_path / "universe.db")
    assert universe.daily_source == "universe_db"
    assert daily_source_of(universe) == "universe_db"


def test_daily_source_of_follows_quan_store_switch(mini_data, monkeypatch):
    monkeypatch.setenv("WB_DAILY_SOURCE", "quan")
    assert daily_source_of(_store(mini_data)) == "quan"
    _enable_ths(monkeypatch, mini_data)
    assert daily_source_of(_store(mini_data)) == "ths"
