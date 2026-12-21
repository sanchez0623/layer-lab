"""轮次收益率分母含两腿（个股腿 + ETF beta 腿）的回归测试。

修复的 bug：轮次收益率原为 ``pnl / max_invested``，分子 ``pnl`` 含两腿（个股 + ETF beta），
分母 ``max_invested`` 只有**个股腿**峰值投入，导致 ETF 腿利润被个股腿-only 的分母放大
（报告 f028e218 的 R006：ETF 赚 77 万 / 个股腿峰值 20 万 → 虚高到 401%）。

修复口径（单一真相源 :func:`app.backtest.round_return_rate`）：分母 = 个股腿峰值投入
（``max_invested``）+ ETF 腿峰值占用资金（``max_beta_invested``，见
:func:`app.backtest.beta_peak_capital`）。ETF 关闭 / 无 ETF 腿时 ``max_beta_invested=0``，
退化为原口径（向后兼容，既有单腿行为与测试不变）。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.backtest import (
    FunnelRotationBacktest,
    beta_peak_capital,
    round_return_rate,
)
from app.broker import BrokerAccount
from app.domain import Bar, FeeConfig, OrderRequest, StrategyConfig
from app.paper_analytics import paper_rounds
from app.rotation_trail import _round_return_rate

# 报告 f028e218 / R006 的量级锚点：个股腿峰值 205,773.76 + ETF 腿峰值占用 2,051,566，
# 两腿合计 pnl 825,665.6 → 修正后 ≈ +36.6%（原 401% 是 ETF 利润除个股腿分母的虚高）。
R006_PNL = 825_665.6
R006_STOCK_PEAK = 205_773.76
R006_BETA_PEAK = 2_051_566.0


# ---------------------------------------------------------------------------
# 1. 单一真相源 round_return_rate
# ---------------------------------------------------------------------------


def test_two_leg_round_return_not_inflated():
    """两腿轮：ETF 利润不再被个股腿-only 分母放大（R006 量级 401% → ≈36.6%）。"""
    inflated = R006_PNL / R006_STOCK_PEAK
    assert inflated == pytest.approx(4.0125, abs=1e-3)  # 旧口径虚高到 401%

    rate = round_return_rate(R006_PNL, R006_STOCK_PEAK, R006_BETA_PEAK)
    assert rate == pytest.approx(R006_PNL / (R006_STOCK_PEAK + R006_BETA_PEAK))
    assert rate == pytest.approx(0.3658, abs=1e-3)  # 修正后 ≈ +36.6%
    assert rate < 0.40


def test_single_leg_return_unchanged_when_no_beta():
    """单腿（无 ETF）：max_beta_invested=0 / 缺省 → 完全退化为旧 pnl/max_invested。"""
    assert round_return_rate(2_700.0, 15_000.0, 0.0) == pytest.approx(2_700.0 / 15_000.0)
    # 缺省（旧报告 / 旧调用不传 max_beta_invested）同样退化为原口径。
    assert round_return_rate(2_700.0, 15_000.0) == pytest.approx(2_700.0 / 15_000.0)
    # 显式 None 与 0 等价。
    assert round_return_rate(2_700.0, 15_000.0, None) == pytest.approx(2_700.0 / 15_000.0)


def test_return_rate_fallback_and_none():
    """两腿峰值投入合计为 0 时回退期初权益；无有效分母 / pnl 缺失返回 None。"""
    assert round_return_rate(
        100.0, 0.0, 0.0, start_equity=1_000_000.0,
    ) == pytest.approx(100.0 / 1_000_000.0)
    assert round_return_rate(None, 100.0, 0.0) is None
    assert round_return_rate(100.0, 0.0, 0.0, start_equity=0.0) is None


# ---------------------------------------------------------------------------
# 2. beta_peak_capital：ETF 腿峰值占用资金（成本口径）
# ---------------------------------------------------------------------------


def test_beta_peak_capital_coexist_buy_in_window():
    """并存模式：ETF 在轮内买入，峰值占用 = 买入成本（含费）。"""
    fills = [{"date": "2025-01-05", "side": "BUY", "quantity": 1000, "price": 2.5, "fee": 0.0}]
    assert beta_peak_capital(
        fills, "2025-01-02", "2025-01-10", previous_day="2025-01-01",
    ) == pytest.approx(2_500.0)


def test_beta_peak_capital_mutual_exclusive_carry_in():
    """互斥模式：窗口前建仓、建仓日开盘卖出换股——占用发生在窗口前，须并入峰值。

    若只看窗口内的卖出残值，峰值会漏成 0，分母退回个股腿-only（正是被修复的 bug）。
    """
    fills = [
        {"date": "2024-12-20", "side": "BUY", "quantity": 1000, "price": 2.5, "fee": 0.0},
        {"date": "2025-01-02", "side": "SELL", "quantity": 1000, "price": 2.6, "fee": 0.0},
    ]
    peak = beta_peak_capital(fills, "2025-01-02", "2025-01-10", previous_day="2025-01-01")
    assert peak == pytest.approx(2_500.0)


def test_beta_peak_capital_cross_round_holding_without_in_window_fill():
    """跨轮持有：上一轮之前买入的补位 ETF 在本轮窗口内零成交 → 峰值 = 持仓成本（含费）。

    回归报告 1bd2419b 的 R001/R003/R004/R005/R013/R024/R026：cash_parking 的补位 ETF
    常跨轮持有（上一轮之前买入、本轮窗口内零成交），旧实现只在窗口内有 ETF 成交时才记
    峰值 → 返回 0.0，``max_beta_invested`` 漏计整条 ETF 腿成本，轮次收益率被个股腿-only
    分母放大（R003 显示 22.50%，应为 5.24%）。修复后峰值取窗口开始时的持仓成本。
    """
    fills = [
        {"date": "2024-12-16", "side": "BUY", "quantity": 1_000, "price": 2.5, "fee": 1.25},
    ]
    peak = beta_peak_capital(fills, "2025-01-02", "2025-01-10", previous_day="2025-01-01")
    assert peak == pytest.approx(2_501.25)  # 买入金额 2,500 + 买入费 1.25
    assert peak > 0.0  # 不再是 0.0（旧 bug）


def test_beta_peak_capital_cross_round_holding_sold_after_window():
    """跨轮持有、窗口后才卖出：窗口内零成交仍按窗口开始时成本计峰值。

    回放遇到窗口后第一笔成交（``day > end_date``）即停止，卖出发生在窗口后不影响
    「本轮窗口内占用过这条 ETF 腿成本」的事实。
    """
    fills = [
        {"date": "2024-12-16", "side": "BUY", "quantity": 1_000, "price": 2.5, "fee": 0.0},
        {"date": "2025-02-03", "side": "SELL", "quantity": 1_000, "price": 2.7, "fee": 0.0},
    ]
    peak = beta_peak_capital(fills, "2025-01-02", "2025-01-10", previous_day="2025-01-01")
    assert peak == pytest.approx(2_500.0)


def test_beta_peak_capital_tracks_adds_then_trims():
    """轮内加仓推高峰值、减仓回落：峰值取窗口内成本账本的最高点。"""
    fills = [
        {"date": "2025-01-03", "side": "BUY", "quantity": 1000, "price": 2.5, "fee": 0.0},
        {"date": "2025-01-06", "side": "BUY", "quantity": 1000, "price": 2.5, "fee": 0.0},
        {"date": "2025-01-08", "side": "SELL", "quantity": 1000, "price": 2.6, "fee": 0.0},
    ]
    assert beta_peak_capital(fills, "2025-01-02", "2025-01-10") == pytest.approx(5_000.0)


def test_beta_peak_capital_no_beta_is_zero():
    """无 ETF 腿（关闭 / 空 fills）→ 0.0，分母退回个股腿-only（向后兼容）。"""
    assert beta_peak_capital([], "2025-01-02", "2025-01-10") == 0.0
    assert beta_peak_capital(None, "2025-01-02", "2025-01-10") == 0.0


def test_beta_peak_capital_ignores_non_beta_fills():
    """传入 account.trades（含非 BETA）时按 purpose==BETA 过滤（Fill 对象形态，用 stub）。"""
    def make(purpose, side, qty, price, day):
        return SimpleNamespace(
            purpose=purpose, side=side, quantity=qty, price=price,
            amount=qty * price, total_fee=0.0, timestamp=f"{day}T09:30:00",
        )

    fills = [
        make("PERMANENT", "BUY", 1500, 10.0, "2025-01-03"),  # 个股腿，应被忽略
        make("BETA", "BUY", 1000, 2.5, "2025-01-04"),        # ETF 腿 → 2500
    ]
    assert beta_peak_capital(fills, "2025-01-02", "2025-01-10") == pytest.approx(2_500.0)


# ---------------------------------------------------------------------------
# 3. 回测引擎闭合路径：_decompose_round 写入 max_beta_invested、诊断分母含两腿
# ---------------------------------------------------------------------------


def _bare_engine() -> FunnelRotationBacktest:
    """绕过 __init__ 的最小引擎（不加载数据 / 不联网），仅用于单测轮次闭合记账。"""
    engine = FunnelRotationBacktest.__new__(FunnelRotationBacktest)
    engine.account = BrokerAccount(1_000_000.0, StrategyConfig(), name="收益率测试")
    engine.timeline = ["2025-01-01", "2025-01-02", "2025-01-10"]
    engine._timeline_index = {"2025-01-01": 0, "2025-01-02": 1, "2025-01-10": 2}
    engine._beta_value_by_date = {"2025-01-01": 0.0, "2025-01-10": 120_000.0}
    engine._beta_fills = [
        {"date": "2025-01-02", "side": "BUY", "quantity": 40_000, "price": 2.5,
         "fee": 0.0, "realized_pnl": 0.0},
    ]
    return engine


def test_engine_decompose_round_writes_beta_peak_and_caps_return():
    """闭合时写入 max_beta_invested；收益率分母含两腿，ETF 利润不被个股腿分母放大。"""
    engine = _bare_engine()
    item = {
        "start_date": "2025-01-02", "end_date": "2025-01-10",
        "pnl": 50_000.0, "max_invested": 200_000.0,
    }
    engine._decompose_round(item, "2025-01-10")
    assert item["max_beta_invested"] == pytest.approx(100_000.0)  # 40_000 × 2.5

    rate = round_return_rate(
        item["pnl"], item["max_invested"], item["max_beta_invested"],
    )
    assert rate == pytest.approx(50_000.0 / 300_000.0)   # 两腿合计 300,000
    assert rate < item["pnl"] / item["max_invested"]      # 不再虚高


def test_engine_decompose_round_counts_cross_round_holding_into_denominator():
    """跨轮持有、轮内零 ETF 成交：max_beta_invested = 持仓成本，收益率不被个股腿分母放大。"""
    engine = _bare_engine()
    engine._beta_fills = [
        {"date": "2024-12-16", "side": "BUY", "quantity": 40_000, "price": 2.5,
         "fee": 0.0, "realized_pnl": 0.0},
    ]
    item = {
        "start_date": "2025-01-02", "end_date": "2025-01-10",
        "pnl": 50_000.0, "max_invested": 200_000.0,
    }
    engine._decompose_round(item, "2025-01-10")
    # 窗口 [2025-01-01, 2025-01-10] 内无 ETF 成交，但窗口开始时持有 40_000 × 2.5。
    assert item["max_beta_invested"] == pytest.approx(100_000.0)

    rate = round_return_rate(
        item["pnl"], item["max_invested"], item["max_beta_invested"],
    )
    assert rate == pytest.approx(50_000.0 / 300_000.0)   # 两腿合计 300,000
    assert rate < item["pnl"] / item["max_invested"]      # 不再虚高


def test_engine_close_diagnostic_round_return_uses_both_legs():
    """close_diagnostic.round_return 分母含两腿（与轮次行 return_rate 同口径）。"""
    engine = _bare_engine()
    engine.strategy = SimpleNamespace(_close_signal=None)
    bar = Bar(
        timestamp=datetime(2025, 1, 10, 15, 0), symbol="TEST",
        open=12.0, high=12.0, low=12.0, close=12.0,
        volume=1.0, amount=12.0, prev_close=11.0,
    )
    engine.current_round = {
        "id": "R001", "start_date": "2025-01-02", "end_date": "2025-01-10",
        "pnl": 50_000.0, "max_invested": 200_000.0, "max_beta_invested": 100_000.0,
    }
    diagnostic = engine._build_close_diagnostic(None, bar)
    assert diagnostic["round_return"] == pytest.approx(50_000.0 / 300_000.0)


# ---------------------------------------------------------------------------
# 4. 换票轨迹 rotation_trail._round_return_rate
# ---------------------------------------------------------------------------


def test_trail_round_return_two_leg_not_inflated():
    row = {
        "pnl": R006_PNL, "max_invested": R006_STOCK_PEAK,
        "max_beta_invested": R006_BETA_PEAK,
    }
    assert _round_return_rate(row) == pytest.approx(0.3658, abs=1e-3)


def test_trail_round_return_single_leg_unchanged():
    """旧报告 / 单腿轮：缺 max_beta_invested → 退化为 pnl/max_invested（向后兼容）。"""
    assert _round_return_rate({"pnl": 9_500.0, "max_invested": 100_000.0}) == pytest.approx(0.095)
    # max_invested=0 时回退期初权益（原口径行为保留）。
    row = {"pnl": 9_500.0, "max_invested": 0.0, "start_equity": 4_000_000.0}
    assert _round_return_rate(row) == pytest.approx(9_500.0 / 4_000_000.0)
    assert _round_return_rate({"max_invested": 100_000.0}) is None


# ---------------------------------------------------------------------------
# 5. 模拟盘 paper_rounds 端到端：两腿轮收益率不被放大
# ---------------------------------------------------------------------------

ETF = "sz.159915"
STOCK = "TEST"


def _zero_fee_config() -> StrategyConfig:
    """零费率 + 零滑点：让 max_invested / max_beta_invested 的手算断言不受费用噪声影响。"""
    patch = FeeConfig(
        commission_rate=0, min_commission=0, stamp_tax_rate=0,
        handling_fee_rate=0, regulatory_fee_rate=0, transfer_fee_rate=0,
    ).to_strategy_patch()
    return StrategyConfig(slippage_bps=0, volume_participation=1.0, **patch)


def _run_fill(account, *, date, symbol, side, quantity, price, purpose="PERMANENT"):
    account.new_day(date)
    account.submit(OrderRequest(
        symbol=symbol, side=side, quantity=quantity, purpose=purpose,
        execution_mode="NEXT_BAR", order_type="MARKET", reason="测试",
    ), f"{date}T15:00:00")
    bar = Bar(
        timestamp=datetime.fromisoformat(f"{date}T15:00:00"), symbol=symbol,
        open=price, high=price, low=price, close=price,
        volume=10_000_000.0, amount=price * 10_000_000.0, prev_close=price,
    )
    fills = account.process_bar(bar)
    assert len(fills) == 1
    return fills[0]


def test_paper_two_leg_round_return_not_inflated():
    """模拟盘两腿轮：ETF 腿大额利润 / 大额占用资金计入分母，收益率不被放大。"""
    config = _zero_fee_config()
    account = BrokerAccount(1_000_000.0, config, name="两腿收益率")
    # 个股腿：建仓 10,000 → 15,000 峰值；清仓 +3,000。
    _run_fill(account, date="2025-01-02", symbol=STOCK, side="BUY", quantity=1000, price=10.0)
    _run_fill(account, date="2025-01-03", symbol=STOCK, side="BUY", quantity=500, price=10.0)
    # ETF 腿：买 40,000@2.5 = 100,000 占用；卖 @3.0 → +20,000（大额利润）。
    _run_fill(account, date="2025-01-06", symbol=ETF, side="BUY", quantity=40_000,
              price=2.5, purpose="BETA")
    _run_fill(account, date="2025-01-08", symbol=ETF, side="SELL", quantity=40_000,
              price=3.0, purpose="BETA")
    account.mark(STOCK, 12.0)
    _run_fill(account, date="2025-01-10", symbol=STOCK, side="SELL", quantity=1500, price=12.0)

    curve = [
        {"date": "2024-12-31", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-02", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-03", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-06", "equity": 900_000.0, "beta_value": 100_000.0},
        {"date": "2025-01-08", "equity": 1_020_000.0, "beta_value": 0.0},
        {"date": "2025-01-10", "equity": 1_023_000.0, "beta_value": 0.0},
    ]
    rows = paper_rounds(account, curve)
    first = rows[0]
    assert first["max_invested"] == pytest.approx(15_000.0)       # 个股腿峰值
    assert first["max_beta_invested"] == pytest.approx(100_000.0)  # ETF 腿峰值占用
    # 分母含两腿 → 收益率明显低于「只除个股腿」的虚高值。
    assert first["round_return"] == pytest.approx(
        first["pnl"] / (first["max_invested"] + first["max_beta_invested"]),
    )
    assert first["round_return"] < first["pnl"] / first["max_invested"]


def test_paper_single_leg_round_return_unchanged():
    """模拟盘单腿（无 ETF 成交）：round_return 退化为 pnl/max_invested（旧行为）。"""
    config = _zero_fee_config()
    account = BrokerAccount(1_000_000.0, config, name="单腿收益率")
    _run_fill(account, date="2025-01-02", symbol=STOCK, side="BUY", quantity=1000, price=10.0)
    _run_fill(account, date="2025-01-03", symbol=STOCK, side="BUY", quantity=500, price=10.0)
    account.mark(STOCK, 12.0)
    _run_fill(account, date="2025-01-10", symbol=STOCK, side="SELL", quantity=1500, price=12.0)

    curve = [
        {"date": "2024-12-31", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-02", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-03", "equity": 1_000_000.0, "beta_value": 0.0},
        {"date": "2025-01-10", "equity": 1_003_000.0, "beta_value": 0.0},
    ]
    first = paper_rounds(account, curve)[0]
    assert first["max_invested"] == pytest.approx(15_000.0)
    assert first["max_beta_invested"] == pytest.approx(0.0)  # 无 ETF 腿
    assert first["round_return"] == pytest.approx(first["pnl"] / first["max_invested"])