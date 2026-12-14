"""腾讯行情 volume 单位分流单测：个股原始是股，ETF 原始是手。

实测口径（2026-12-14）：
- 个股（如 688220 / 301205）：腾讯快照 fields[36]、m5 row[5]、qfqday row[5]
  返回的 volume 已经是「股」，数据入口不能再 ×100。
- ETF（如 159915）：同字段返回「手」（1 手=100 股），数据入口必须 ×100 转成「股」。

入口统一输出「股」后，quan parquet、回测和撮合容量口径才能一致；``amount``
字段本身是金额（快照为万元），不随量纲换算改变。本文件 mock 腾讯响应，不联网。
"""

from datetime import datetime

import pytest
import requests

import app.market as market_module
from app.domain import Bar
from app.market import MarketDataService


STOCK = "301205"
STOCK_TENCENT = "sz301205"
STOCK_STANDARD = "sz.301205"
STOCK_VOLUME_SHARES = 129_600.0

# 裸 1 开头 ETF 代码无法判交易所，真实调用传标准代码（见 main.py perform_live_tick）。
ETF = "sz.159915"
ETF_TENCENT = "sz159915"
ETF_STANDARD = "sz.159915"
ETF_VOLUME_LOTS = 328_872.0
ETF_VOLUME_SHARES = ETF_VOLUME_LOTS * 100

CLOSE = 146.05
AMOUNT_WAN = "18900"


def _snapshot_line(
    tencent_symbol: str,
    raw_volume: float,
    *,
    amount_wan: str = AMOUNT_WAN,
    close: float = CLOSE,
) -> str:
    """构造快照文本：fields[3]=close、[36]=原始 volume、[37]=amount(万元)、[38]=换手率。"""
    fields = [""] * 50
    fields[1] = "测试标的"
    fields[3] = f"{close}"
    fields[4] = "145.00"
    fields[30] = "20261113143500"
    fields[36] = f"{raw_volume}"
    fields[37] = amount_wan
    fields[38] = "2.5"
    return f'v_{tencent_symbol}="' + "~".join(fields) + '";'


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.encoding = "gbk"

    def raise_for_status(self) -> None:
        return None


def _fake_current(symbol: str, volume: float, close: float = CLOSE) -> Bar:
    return Bar(
        timestamp=datetime(2026, 11, 13, 14, 35), symbol=symbol,
        open=close, high=close, low=close, close=close,
        volume=volume, amount=close * volume, timeframe="5m",
    )


# ---------------- 快照：个股不乘，ETF 乘 100 ----------------

def test_fetch_quote_stock_volume_is_raw_shares(monkeypatch, tmp_path):
    """个股快照 volume 已是股，入口不放大；amount 仍按万元×1e4。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(
        market_module.requests, "get",
        lambda *a, **k: _FakeResponse(_snapshot_line(STOCK_TENCENT, STOCK_VOLUME_SHARES)),
    )
    quote, bar = service.fetch_quote(STOCK)

    assert bar.volume == pytest.approx(STOCK_VOLUME_SHARES), "个股快照 volume 不应 ×100"
    assert quote["volume"] == pytest.approx(STOCK_VOLUME_SHARES)
    assert bar.amount == pytest.approx(float(AMOUNT_WAN) * 10_000)


def test_fetch_quote_etf_volume_converts_lots_to_shares(monkeypatch, tmp_path):
    """ETF 快照 volume 是手，入口 ×100 转股。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(
        market_module.requests, "get",
        lambda *a, **k: _FakeResponse(_snapshot_line(ETF_TENCENT, ETF_VOLUME_LOTS)),
    )
    quote, bar = service.fetch_quote(ETF)

    assert bar.volume == pytest.approx(ETF_VOLUME_SHARES), "ETF 快照 volume 应 ×100 转股"
    assert quote["volume"] == pytest.approx(ETF_VOLUME_SHARES)


def test_fetch_quote_stock_amount_fallback_uses_raw_share_volume(monkeypatch, tmp_path):
    """个股成交额字段缺失时，回退 close×原始股量，不额外 ×100。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(
        market_module.requests, "get",
        lambda *a, **k: _FakeResponse(
            _snapshot_line(STOCK_TENCENT, STOCK_VOLUME_SHARES, amount_wan="0")
        ),
    )
    _, bar = service.fetch_quote(STOCK)
    assert bar.amount == pytest.approx(CLOSE * STOCK_VOLUME_SHARES)


def test_parse_tencent_batch_splits_stock_and_etf_volume_units():
    """批量快照同一响应中，个股保持股、ETF 手转股。"""
    text = (
        _snapshot_line(STOCK_TENCENT, STOCK_VOLUME_SHARES)
        + _snapshot_line(ETF_TENCENT, ETF_VOLUME_LOTS)
    )
    result = market_module._parse_tencent_batch(text)

    assert result[STOCK_STANDARD]["volume"] == pytest.approx(STOCK_VOLUME_SHARES)
    assert result[ETF_STANDARD]["volume"] == pytest.approx(ETF_VOLUME_SHARES)


# ---------------- 5 分钟 K 线：个股不乘，ETF 乘 100 ----------------

def _m5_payload(tencent_symbol: str, raw_volume: float) -> dict:
    return {
        "code": 0,
        "data": {tencent_symbol: {"m5": [
            # row: [时间, open, close, high, low, volume, {}, ...]
            ["202611131435", "146.00", f"{CLOSE}", "146.10", "145.90",
             f"{raw_volume}", {}, "7.10"],
        ]}},
    }


def test_fetch_tencent_intraday_stock_volume_is_raw_shares(monkeypatch, tmp_path):
    """个股 m5 volume 已是股；amount=close×股量。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(service, "fetch_quote", lambda symbol: (
        {"turnover_rate": 0.025, "prev_close": 145.0, "bid": None, "ask": None},
        _fake_current(STOCK_STANDARD, STOCK_VOLUME_SHARES),
    ))
    monkeypatch.setattr(
        market_module, "_get_json",
        lambda url: _m5_payload(STOCK_TENCENT, STOCK_VOLUME_SHARES),
    )

    bars, _ = service.fetch_tencent_intraday(STOCK)
    assert len(bars) == 1
    assert bars[0].volume == pytest.approx(STOCK_VOLUME_SHARES), "个股 m5 volume 不应 ×100"
    assert bars[0].amount == pytest.approx(CLOSE * STOCK_VOLUME_SHARES)


def test_fetch_tencent_intraday_etf_volume_converts_lots_to_shares(monkeypatch, tmp_path):
    """ETF m5 volume 是手，入口 ×100 转股。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(service, "fetch_quote", lambda symbol: (
        {"turnover_rate": 0.025, "prev_close": 145.0, "bid": None, "ask": None},
        _fake_current(ETF_STANDARD, ETF_VOLUME_SHARES),
    ))
    monkeypatch.setattr(
        market_module, "_get_json",
        lambda url: _m5_payload(ETF_TENCENT, ETF_VOLUME_LOTS),
    )

    bars, _ = service.fetch_tencent_intraday(ETF)
    assert len(bars) == 1
    assert bars[0].volume == pytest.approx(ETF_VOLUME_SHARES), "ETF m5 volume 应 ×100"
    assert bars[0].amount == pytest.approx(CLOSE * ETF_VOLUME_SHARES)


# ---------------- 日线兜底：个股不乘，ETF 乘 100 ----------------

def _daily_payload(tencent_symbol: str, raw_volume: float, close: float = 2.23) -> dict:
    return {
        "code": 0,
        "data": {tencent_symbol: {"qfqday": [
            ["2026-11-19", "2.220", f"{close}", "2.240", "2.210",
             f"{raw_volume}", "0", "0"],
        ]}},
    }


def test_fetch_tencent_daily_etf_volume_converts_lots_to_shares(monkeypatch, tmp_path):
    """ETF 日线 volume 是手；455,647 手 → 45,564,700 股。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(market_module, "_get_json", lambda url: _daily_payload(ETF_TENCENT, 455_647))

    bars = service.fetch_tencent_daily(ETF_TENCENT, "2026-11-19", "2026-11-19")
    assert len(bars) == 1
    assert bars[0].volume == pytest.approx(45_564_700)
    assert bars[0].amount == pytest.approx(2.230 * 45_564_700)


def test_fetch_tencent_daily_stock_volume_is_raw_shares(monkeypatch, tmp_path):
    """个股日线兜底 volume 已是股；13,114,950 不再放大。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(
        market_module, "_get_json",
        lambda url: _daily_payload("sh688220", 13_114_950, close=75.70),
    )

    bars = service.fetch_tencent_daily("sh688220", "2026-11-19", "2026-11-19")
    assert len(bars) == 1
    assert bars[0].volume == pytest.approx(13_114_950)
    assert bars[0].amount == pytest.approx(75.70 * 13_114_950)


def test_fetch_quote_raises_on_bad_payload(monkeypatch, tmp_path):
    """无效快照应报错，不静默返回错单位数据。"""
    service = MarketDataService(tmp_path)
    monkeypatch.setattr(
        market_module.requests, "get",
        lambda *a, **k: _FakeResponse('v_sz301205="";'),
    )
    with pytest.raises((ValueError, requests.RequestException)):
        service.fetch_quote(STOCK)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
