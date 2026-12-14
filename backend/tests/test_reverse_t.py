"""逆T（Reverse-T，先卖后买）功能回归测试。

覆盖：
1. 准入各闸：总开关 enable_reverse_t / 底仓笔数 / 加仓互斥（add_submitted_date）/
   每日次数 / one_sided_up / 盘口缺失 / 与正T互斥（t_qty>0）。
2. 高抛入场：涨幅触发（bar.close/prev_close−1 ≥ reverse_t_rally_pct）+ 体量封顶
   （permanent_sellable_qty × reverse_t_max_gap_ratio）。
3. 退出三档：净利回补 / 止损卖飞 / 尾盘硬截止（不留隔夜缺口）。
4. broker 台账：SELL RT 建缺口 → BUY RT 还原 + 盈亏累加 + total_qty 守恒；
   T+1 资金（卖出所得当日可回补 + 回补不加 today_permanent_buy_qty → 次日可卖恢复）。
5. 清仓守卫：_liquidation_requests 在有缺口时先发 BUY RT 回补还原底仓。
6. 配置校验边界。
7. 状态持久化：STRATEGY_STATE_FIELDS 登记的 4 个逆T字段经 state_dict/load_state 往返。
8. 接线：振幅/换手从 apply_bar 同口径传入（防「准入恒 False」事故）。
"""

from datetime import datetime, timedelta

import pytest

from app.broker import BrokerAccount
from app.domain import Bar, Fill, OrderRequest, Position, StrategyConfig
from app.strategy import LayeredTStrategy, STRATEGY_STATE_FIELDS

SYM = "sz.301205"  # 创业板：min_qty=100 / step=100


def _daily(ts: datetime, close: float) -> Bar:
    """日线：振幅约 6%（满足做T ≥3.5% 门槛），prev_close=close 便于涨幅折算。"""
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=close * 1.03, low=close * 0.97,
        close=close, volume=500_000, amount=close * 500_000, timeframe="daily",
        prev_close=close,
    )


def _m5(ts: datetime, close: float, prev_close: float | None = None,
        bid: float | None = None, ask: float | None = None) -> Bar:
    """5 分钟 bar：带盘口（逆T准入需要 bid/ask）。prev_close 控制当日涨幅触发。"""
    pc = prev_close if prev_close is not None else close
    return Bar(
        timestamp=ts, symbol=SYM, open=close, high=close * 1.01, low=close * 0.99,
        close=close, volume=500_000, amount=close * 500_000, timeframe="5m",
        prev_close=pc,
        bid=bid if bid is not None else close - 0.01,
        ask=ask if ask is not None else close + 0.01,
    )


def _history() -> list[Bar]:
    """5 根日线，涨跌交替避免 one_sided_up/down 过滤；末根 close=100 便于折算。"""
    base = datetime(2026, 11, 2, 15, 0)
    closes = [98.0, 100.5, 99.0, 101.0, 100.0]
    return [_daily(base + timedelta(days=i), c) for i, c in enumerate(closes)]


def _funded(**cfg_over) -> tuple[BrokerAccount, LayeredTStrategy, list[Bar]]:
    """建满底仓 + 现金充裕的账户；sequence_index=5 ≥ t_min_base_entries(1)。"""
    cfg = StrategyConfig(enable_reverse_t=True, **cfg_over)
    acct = BrokerAccount(initial_cash=2_000_000.0, config=cfg, name="rt")
    acct.sequence_index = 5
    acct.positions[SYM] = Position(
        symbol=SYM, permanent_qty=6_000, permanent_cost=600_000.0, last_price=100.0,
    )
    return acct, LayeredTStrategy(cfg), _history()


def _rally_bar(minute: int = 40, close: float = 103.0, prev_close: float = 100.0) -> Bar:
    """逆T高抛时段（09:35–14:00）内、当日涨幅 3%（≥ 默认 rally 2%）的 5 分钟 bar。"""
    return _m5(datetime(2026, 11, 10, 10, minute), close, prev_close=prev_close)


def _eligible_reverse(acct, strat, hist, bar=None) -> bool:
    """逆T准入：显式传当日至今累计振幅/换手（与 _t_eligible 同口径，防恒 False）。"""
    return strat._t_eligible_reverse(
        history=hist, bar=bar or _rally_bar(), account=acct,
        daily_amplitude=0.05, daily_turnover_rate=0.08,
    )


# ---------------------------------------------------------------------------
# 1. 准入各闸
# ---------------------------------------------------------------------------

def test_reverse_t_eligible_requires_enable_switch():
    """总开关 enable_reverse_t=False → 准入恒 False；True 才放行。"""
    acct, strat, hist = _funded()
    assert _eligible_reverse(acct, strat, hist) is True
    strat.config.enable_reverse_t = False
    assert _eligible_reverse(acct, strat, hist) is False


def test_reverse_t_eligible_requires_base_entries():
    """底仓笔数门槛：sequence_index < t_min_base_entries → 准入 False（复用正T门槛）。"""
    acct, strat, hist = _funded()
    acct.sequence_index = 0  # 未建仓
    acct.position(SYM).permanent_qty = 0  # 同时去掉底仓，让「可卖≥最小申报」硬前置也不满足
    assert _eligible_reverse(acct, strat, hist) is False


def test_reverse_t_eligible_blocked_when_add_submitted_today():
    """加仓互斥（永久仓优先）：当日已发永久仓加仓（add_submitted_date==bar.date）→ False。"""
    acct, strat, hist = _funded()
    strat.add_submitted_date = _rally_bar().date
    assert _eligible_reverse(acct, strat, hist) is False


def test_reverse_t_eligible_daily_count_cap():
    """每日次数上限：reverse_t_traded_today_count 达 reverse_t_daily_count → False。"""
    acct, strat, hist = _funded(reverse_t_daily_count=1)
    strat.reverse_t_traded_today_count = 1
    assert _eligible_reverse(acct, strat, hist) is False
    strat.config.reverse_t_daily_count = 2
    assert _eligible_reverse(acct, strat, hist) is True


def test_reverse_t_eligible_one_sided_up_filter():
    """one_sided_up 过滤：连续 3 根收涨且涨幅达标 → 不做逆T（防卖飞踏空）。"""
    acct, strat, hist = _funded()
    # 构造连续 3 根收涨且累计 >3%/5% 的日线（覆盖 recent[-3:] 的判定窗口）。
    base = datetime(2026, 11, 2, 15, 0)
    up_closes = [90.0, 95.0, 99.0, 105.0, 112.0]  # 末 3 根持续收涨且 >3%
    up_hist = [_daily(base + timedelta(days=i), c) for i, c in enumerate(up_closes)]
    assert _eligible_reverse(acct, strat, hist=up_hist) is False


def test_reverse_t_eligible_requires_orderbook():
    """盘口缺失（bid/ask 缺失）→ 准入 False（复用正T盘口闸，防恒 False 需从 apply_bar 接线）。"""
    acct, strat, hist = _funded()
    # 直接构造无盘口 bar（绕过 _m5 的 bid/ask 兜底），模拟腾讯快照缺失。
    no_book = Bar(
        timestamp=datetime(2026, 11, 10, 10, 40), symbol=SYM, open=103.0,
        high=103.0 * 1.01, low=103.0 * 0.99, close=103.0, volume=500_000,
        amount=103.0 * 500_000, timeframe="5m", prev_close=100.0,
        bid=None, ask=None,
    )
    assert _eligible_reverse(acct, strat, hist, bar=no_book) is False


def test_reverse_t_and_forward_t_mutually_exclusive():
    """正逆T互斥：t_qty>0 → 逆T准入 False；reverse_t_qty>0 → 正T准入 False。"""
    acct, strat, hist = _funded()
    # 正T仓在途 → 逆T准入 False
    acct.position(SYM).t_qty = 1000
    assert _eligible_reverse(acct, strat, hist) is False
    acct.position(SYM).t_qty = 0
    # 逆T缺口在途 → 正T准入 False
    acct.position(SYM).reverse_t_qty = 1000
    assert strat._t_eligible(
        history=hist, bar=_rally_bar(), account=acct,
        daily_amplitude=0.05, daily_turnover_rate=0.08,
    ) is False


def test_reverse_t_eligible_daily_loss_cap_circuit_breaker():
    """当日亏损熔断：reverse_t_realized_today 达 reverse_t_daily_loss_cap → False。"""
    acct, strat, hist = _funded(reverse_t_daily_loss_cap=-0.02)
    strat.reverse_t_realized_today = -0.05  # 已亏穿熔断线
    assert _eligible_reverse(acct, strat, hist) is False


# ---------------------------------------------------------------------------
# 2. 高抛入场（涨幅触发 + 体量封顶）
# ---------------------------------------------------------------------------

def test_reverse_t_entry_rally_trigger_and_gap_cap():
    """涨幅触发建缺口：涨幅 ≥ rally_pct 才高抛；缺口 ≤ permanent_sellable × max_gap_ratio。"""
    acct, strat, hist = _funded(reverse_t_rally_pct=0.02, reverse_t_max_gap_ratio=0.5)
    strat.start_day(True)
    # 涨幅 3% ≥ 2% → 高抛。可卖底仓 6000 × 0.5 = 3000 缺口上限。
    requests = strat.on_intraday(hist, [_rally_bar()], _rally_bar(), acct,
                                 live_turnover=0.08, daily_amplitude=0.05,
                                 daily_turnover_rate=0.08)
    assert len(requests) == 1
    req = requests[0]
    assert req.purpose == "RT" and req.side == "SELL"
    assert req.reason == "逆T高抛_涨幅触发"
    assert req.quantity <= 3000  # 缺口封顶
    assert req.quantity >= 100   # ≥ 创业板最小申报


def test_reverse_t_no_entry_below_rally_threshold():
    """涨幅未达 rally_pct → 不高抛（无 RT 入场）。"""
    acct, strat, hist = _funded(reverse_t_rally_pct=0.05)
    strat.start_day(True)
    flat_bar = _m5(datetime(2026, 11, 10, 10, 40), 102.0, prev_close=100.0)  # 涨幅 2% < 5%
    requests = strat.on_intraday(hist, [flat_bar], flat_bar, acct,
                                 live_turnover=0.08, daily_amplitude=0.05,
                                 daily_turnover_rate=0.08)
    assert all(r.purpose != "RT" for r in requests)


def test_reverse_t_no_overnight_gap_entry_blocked_after_cutoff():
    """尾盘（≥14:00）不开新缺口（入场窗口上界 14:00 硬编码）。"""
    acct, strat, hist = _funded()
    strat.start_day(True)
    late_bar = _m5(datetime(2026, 11, 10, 14, 5), 103.0, prev_close=100.0)
    requests = strat.on_intraday(hist, [late_bar], late_bar, acct,
                                 live_turnover=0.08, daily_amplitude=0.05,
                                 daily_turnover_rate=0.08)
    assert all(r.purpose != "RT" for r in requests)


# ---------------------------------------------------------------------------
# 3. 退出三档
# ---------------------------------------------------------------------------

def _with_gap(reverse_t_cost_per_share: float = 10.0, gap: int = 1000):
    """构造一个已建缺口的账户+策略：reverse_t_qty=gap，reverse_t_cost=gap×单股净卖价。"""
    acct, strat, hist = _funded()
    pos = acct.position(SYM)
    pos.permanent_qty = 6000 - gap
    pos.reverse_t_qty = gap
    pos.reverse_t_cost = reverse_t_cost_per_share * gap  # 每股净卖价 10.0
    return acct, strat, hist, pos


def test_reverse_t_exit_net_profit_buyback():
    """净利回补：当前价 ≤ 净卖价×(1 − spread − cost) 时回补锁定利润（reason=逆T净利回补）。"""
    acct, strat, hist, pos = _with_gap(reverse_t_cost_per_share=10.0)
    strat.start_day(True)
    target = 10.0 * (1 - strat.config.reverse_t_target_net_spread - strat._t_roundtrip_cost())
    low_bar = _m5(datetime(2026, 11, 10, 10, 40), round(target, 2) - 0.05,
                  prev_close=round(target, 2))
    requests = strat.on_intraday(hist, [low_bar], low_bar, acct, live_turnover=0.08)
    assert len(requests) == 1
    assert requests[0].purpose == "RT" and requests[0].side == "BUY"
    assert requests[0].reason == "逆T净利回补"
    assert requests[0].quantity == 1000


def test_reverse_t_exit_stop_loss_sell_away():
    """止损卖飞：当前价 ≥ 净卖价×(1+|stop_loss|) 强制回补（reason=逆T止损卖飞）。"""
    acct, strat, hist, pos = _with_gap(reverse_t_cost_per_share=10.0)
    strat.start_day(True)
    stop_price = 10.0 * (1 + abs(strat.config.reverse_t_stop_loss_pct))
    high_bar = _m5(datetime(2026, 11, 10, 10, 40), round(stop_price, 2) + 0.05,
                   prev_close=round(stop_price, 2))
    requests = strat.on_intraday(hist, [high_bar], high_bar, acct, live_turnover=0.08)
    assert len(requests) == 1
    assert requests[0].purpose == "RT" and requests[0].side == "BUY"
    assert requests[0].reason.startswith("逆T止损卖飞")


def test_reverse_t_exit_cutoff_forces_buyback_no_overnight_gap():
    """尾盘硬截止：到 reverse_t_exit_cutoff 无条件回补（不留隔夜裸缺口）。"""
    acct, strat, hist, pos = _with_gap(reverse_t_cost_per_share=10.0)
    strat.start_day(True)
    # 价格既未达净利回补、也未触发止损（横在中间），但时间到 14:50 → 仍须回补。
    mid_bar = _m5(datetime(2026, 11, 10, 14, 50), 10.0, prev_close=10.0)
    requests = strat.on_intraday(hist, [mid_bar], mid_bar, acct, live_turnover=0.08)
    assert len(requests) == 1
    assert requests[0].purpose == "RT" and requests[0].side == "BUY"
    assert requests[0].reason == "逆T尾盘截止回补"
    assert requests[0].quantity == 1000


# ---------------------------------------------------------------------------
# 4. broker 台账 + T+1 资金
# ---------------------------------------------------------------------------

def _fill_from_order(acct, order, execution, bar_ts):
    """用 broker 撮合逻辑之外的轻量方式生成一笔成交（仅用于驱动 on_fill 的单元测试）。"""
    return Fill(
        id="F-RT", order_id=order.id, symbol=order.symbol, side=order.side,
        quantity=order.quantity, price=execution,
        amount=execution * order.quantity, commission=1.0, stamp_tax=0.0,
        transfer_fee=0.3, total_fee=1.3, slippage=0.0,
        timestamp=bar_ts, purpose=order.purpose,
        cash_flow=0.0, realized_pnl=0.0,
    )


def test_broker_reverse_t_ledger_roundtrip_and_qty_conservation():
    """broker 台账：SELL RT 建缺口 → BUY RT 还原，盈亏累加，total_qty 全程守恒。"""
    acct = BrokerAccount(initial_cash=1_000_000.0, config=StrategyConfig())
    acct.positions[SYM] = Position(symbol=SYM, permanent_qty=1000, permanent_cost=10000.0)
    acct.new_day("2026-01-01")
    ts = datetime(2026, 1, 1, 10, 0)
    pos = acct.position(SYM)
    assert pos.total_qty == 1000

    # SELL RT 500 股 @20 → 建缺口，permanent_qty 500、reverse_t_qty 500、cost=净所得。
    acct.submit_split(OrderRequest_rt_sell(500), ts)
    bar = Bar(timestamp=ts, symbol=SYM, open=20.0, high=20.0, low=20.0, close=20.0,
              volume=100_000, amount=2_000_000, prev_close=19.0)
    acct.process_bar(bar)
    assert pos.permanent_qty == 500
    assert pos.reverse_t_qty == 500
    gap_cost = pos.reverse_t_cost
    assert gap_cost > 0
    assert pos.total_qty == 500  # 守恒：永久仓减少
    assert acct.t_net_profit == 0.0  # 半个往返不实现盈亏
    # 成本被借走（冻结），待回补原样归还——不能凭空消失
    assert pos.reverse_t_cost_basis > 0
    assert pos.permanent_cost < 10000.0

    # BUY RT 500 股 @19 → 还原底仓，实现盈亏 = 缺口成本 − 回补成本。
    acct.submit_split(OrderRequest_rt_buy(500), ts)
    bar2 = Bar(timestamp=ts.replace(hour=10, minute=5), symbol=SYM, open=19.0,
               high=19.0, low=19.0, close=19.0, volume=100_000, amount=1_900_000,
               prev_close=19.0)
    acct.process_bar(bar2)
    assert pos.permanent_qty == 1000  # 底仓还原
    assert pos.reverse_t_qty == 0     # 缺口闭合
    assert pos.total_qty == 1000      # 守恒
    assert pos.today_permanent_buy_qty == 0  # 回补不占 T+1 锁定
    # 盈亏 = 缺口成本 − 回补成本 > 0（高价卖、低价买回）
    assert acct.t_net_profit > 0
    assert acct.reverse_t_net_profit == acct.t_net_profit > 0
    # 成本账本守恒：回补把 SELL RT 借走的成本原样还回（修复成本腰斩 bug）
    assert pos.permanent_cost == pytest.approx(10000.0, abs=0.01)
    assert pos.reverse_t_cost_basis == pytest.approx(0.0, abs=0.01)
    assert pos.reverse_t_fee_basis == pytest.approx(0.0, abs=0.01)


def test_broker_reverse_t_cost_restored_when_buyback_price_higher():
    """回补价高于卖出价（逆T亏损）时成本仍守恒，最终卖出 realized_pnl 不含虚增。

    回归 bug：BUY RT 只还原 permanent_qty 未加回成本 → 成本腰斩 → 后续
    SELL PERMANENT 的 realized_pnl 虚高、price_return 分母变小误触发止盈。
    """
    acct = BrokerAccount(initial_cash=1_000_000.0, config=StrategyConfig())
    acct.positions[SYM] = Position(symbol=SYM, permanent_qty=1000, permanent_cost=10000.0)
    acct.new_day("2026-01-01")
    ts = datetime(2026, 1, 1, 10, 0)
    pos = acct.position(SYM)

    def bar_at(t: datetime, px: float) -> Bar:
        return Bar(timestamp=t, symbol=SYM, open=px, high=px, low=px, close=px,
                   volume=100_000, amount=px * 100_000, prev_close=px)

    # SELL RT 500 @20 → 成本按比例借走一半
    acct.submit_split(OrderRequest_rt_sell(500), ts)
    acct.process_bar(bar_at(ts, 20.0))
    assert pos.permanent_cost == pytest.approx(5000.0, abs=1.0)
    assert pos.reverse_t_cost_basis == pytest.approx(5000.0, abs=1.0)

    # BUY RT 500 @21（买回更贵，逆T亏钱）→ 成本必须原样归还到 10000
    acct.submit_split(OrderRequest_rt_buy(500), ts.replace(hour=10, minute=5))
    acct.process_bar(bar_at(ts.replace(hour=10, minute=5), 21.0))
    assert pos.permanent_qty == 1000
    assert pos.permanent_cost == pytest.approx(10000.0, abs=1.0)
    assert acct.reverse_t_net_profit < 0  # 亏损的逆T独立账本为负

    # 随后清仓：realized_pnl 应基于完整成本，不含腰斩虚增。
    # 用「不做逆T、一路持有到 21 元清仓」的对照账户校验总盈亏一致性：
    # 逆T组 = 对照盈亏 + 逆T净利（−518），不该多出约 5000 的腰斩虚增。
    ctrl = BrokerAccount(initial_cash=1_000_000.0, config=StrategyConfig())
    ctrl.positions[SYM] = Position(symbol=SYM, permanent_qty=1000, permanent_cost=10000.0)
    ctrl.new_day("2026-01-01")
    ctrl.submit_split(OrderRequest(
        symbol=SYM, side="SELL", quantity=1000, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="清仓",
    ), ts.replace(hour=11, minute=0))
    ctrl.process_bar(bar_at(ts.replace(hour=11, minute=0), 21.0))

    acct.submit_split(OrderRequest(
        symbol=SYM, side="SELL", quantity=1000, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="清仓",
    ), ts.replace(hour=11, minute=0))
    acct.process_bar(bar_at(ts.replace(hour=11, minute=0), 21.0))
    # 逆T组总 realized ≈ 对照组 + 逆T净利（费用口径略有差异，放宽到 100 元）
    expected = ctrl.realized_pnl + acct.reverse_t_net_profit
    assert abs(acct.realized_pnl - expected) < 100.0, (
        f"成本未守恒导致 realized 虚增: 实际 {acct.realized_pnl:.2f}, 期望 {expected:.2f}"
    )


def OrderRequest_rt_sell(quantity: int):
    from app.domain import OrderRequest
    return OrderRequest(symbol=SYM, side="SELL", quantity=quantity, purpose="RT",
                        execution_mode="NEXT_BAR", reason="逆T高抛")


def OrderRequest_rt_buy(quantity: int):
    from app.domain import OrderRequest
    return OrderRequest(symbol=SYM, side="BUY", quantity=quantity, purpose="RT",
                        execution_mode="NEXT_BAR", reason="逆T回补")


def test_broker_t_plus1_sell_proceeds_available_same_day_and_next_day_sellable_restored():
    """T+1 资金：卖出所得当日即可回补；回补不加 today_permanent_buy_qty → 次日可卖完全恢复。"""
    acct = BrokerAccount(initial_cash=100.0, config=StrategyConfig())
    acct.positions[SYM] = Position(symbol=SYM, permanent_qty=1000, permanent_cost=10000.0)
    acct.new_day("2026-01-01")
    pos = acct.position(SYM)
    ts = datetime(2026, 1, 1, 10, 0)
    # SELL RT 500 股 @20 → 卖出净所得到账（现金大增），建 500 缺口。
    acct.submit_split(OrderRequest_rt_sell(500), ts)
    bar = Bar(timestamp=ts, symbol=SYM, open=20.0, high=20.0, low=20.0, close=20.0,
              volume=100_000, amount=2_000_000, prev_close=19.0)
    acct.process_bar(bar)
    assert acct.cash > 100.0           # 卖出净所得当日到账
    assert pos.reverse_t_qty == 500

    # 卖出所得当日可回补：BUY RT 500 股 @19 不因资金不足被拒（可用现金已够）。
    order = acct.submit(OrderRequest_rt_buy(500), ts)
    assert order.status != "REJECTED"
    bar2 = Bar(timestamp=ts.replace(hour=10, minute=5), symbol=SYM, open=19.0,
               high=19.0, low=19.0, close=19.0, volume=100_000, amount=1_900_000,
               prev_close=19.0)
    acct.process_bar(bar2)
    assert pos.permanent_qty == 1000
    assert pos.today_permanent_buy_qty == 0  # 关键：回补不占 T+1 锁定
    # 当日可卖数量立即恢复（回补不锁定）；new_day 后同样完全恢复。
    assert pos.permanent_sellable_qty == 1000
    acct.new_day("2026-01-02")
    assert pos.permanent_sellable_qty == 1000  # 次日底仓可卖完全恢复


def test_broker_reverse_t_total_qty_zero_clears_reverse_ledger():
    """total_qty==0 清零时连带清 reverse_t_* 账本（防御性复位残留成本）。

    注：策略从不满仓逆T（缺口被 max_gap_ratio 封顶 ≤50%），此处人为 RT 卖光以
    触发 total_qty==0 清零路径，验证 reverse_t_* 连带复位（spec 明确要求）。
    """
    acct = BrokerAccount(initial_cash=1_000_000.0, config=StrategyConfig())
    acct.positions[SYM] = Position(symbol=SYM, permanent_qty=1000, permanent_cost=10000.0)
    acct.new_day("2026-01-01")
    pos = acct.position(SYM)
    ts = datetime(2026, 1, 1, 10, 0)
    acct.submit_split(OrderRequest_rt_sell(1000), ts)
    bar = Bar(timestamp=ts, symbol=SYM, open=20.0, high=20.0, low=20.0, close=20.0,
              volume=100_000, amount=2_000_000, prev_close=19.0)
    acct.process_bar(bar)
    # RT 卖光 → total_qty==0 → 清零路径连带清 reverse_t_*（含缺口与成本）。
    assert pos.total_qty == 0
    assert pos.permanent_qty == 0
    assert pos.reverse_t_qty == 0
    assert pos.reverse_t_cost == 0.0
    assert pos.today_reverse_t_buy_qty == 0


# ---------------------------------------------------------------------------
# 5. 清仓守卫
# ---------------------------------------------------------------------------

def test_liquidation_guard_buys_back_gap_before_clearing():
    """清仓守卫：_liquidation_requests 在有缺口时先发 BUY RT 回补还原底仓，再清仓。"""
    acct, strat, hist, pos = _with_gap(reverse_t_cost_per_share=10.0, gap=1000)
    requests = strat._liquidation_requests(pos, "NEXT_BAR")
    purposes = [(r.purpose, r.side) for r in requests]
    # 第一笔必须是 BUY RT（回补还原底仓），随后才是 PERMANENT 清仓卖单。
    assert purposes[0] == ("RT", "BUY")
    assert ("PERMANENT", "SELL") in purposes


def test_liquidation_guard_no_buyback_without_gap():
    """无缺口时清仓不发 BUY RT（向后兼容旧行为）。"""
    acct, strat, hist = _funded()
    pos = acct.position(SYM)
    requests = strat._liquidation_requests(pos, "NEXT_BAR")
    assert all(r.purpose != "RT" for r in requests)


# ---------------------------------------------------------------------------
# 6. 配置校验边界
# ---------------------------------------------------------------------------

def test_reverse_t_config_validation_boundaries():
    """配置校验：非法值抛 ValueError，合法边界正常构造。"""
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_target_net_spread=0.0)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_target_net_spread=1.0)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_stop_loss_pct=-1.5)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_exit_cutoff="25:00")
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_entry_start="abc")
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_rally_pct=1.5)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_daily_count=0)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_daily_count=21)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_max_gap_ratio=0.0)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_max_gap_ratio=1.5)
    with pytest.raises(ValueError):
        StrategyConfig(reverse_t_daily_loss_cap=0.5)
    # 合法边界（含 0 = 关闭语义）
    ok = StrategyConfig(
        enable_reverse_t=True, reverse_t_target_net_spread=0.012,
        reverse_t_stop_loss_pct=0.0, reverse_t_exit_cutoff="14:50",
        reverse_t_entry_start=None, reverse_t_rally_pct=0.0,
        reverse_t_daily_count=1, reverse_t_max_gap_ratio=1.0,
        reverse_t_daily_loss_cap=None,
    )
    assert ok.reverse_t_rally_pct == 0.0
    assert ok.reverse_t_daily_loss_cap is None


# ---------------------------------------------------------------------------
# 7. 状态持久化
# ---------------------------------------------------------------------------

def test_reverse_t_state_persistence_roundtrip():
    """4 个逆T状态字段经 state_dict/load_state 往返一致（漏登记会被 test_strategy_state 拦）。"""
    for name in ("reverse_t_order_submitted", "reverse_t_exit_submitted",
                 "reverse_t_traded_today_count", "reverse_t_realized_today"):
        assert any(f[0] == name for f in STRATEGY_STATE_FIELDS), f"未登记状态字段 {name}"
    acct, strat, hist = _funded()
    strat.reverse_t_order_submitted = True
    strat.reverse_t_exit_submitted = False
    strat.reverse_t_traded_today_count = 2
    strat.reverse_t_realized_today = -0.03
    dump = strat.state_dict()
    restored = LayeredTStrategy(strat.config)
    restored.load_state(dump)
    assert restored.reverse_t_order_submitted is True
    assert restored.reverse_t_exit_submitted is False
    assert restored.reverse_t_traded_today_count == 2
    assert restored.reverse_t_realized_today == pytest.approx(-0.03)
    # start_day 清零每日运行态
    strat.start_day(True)
    assert strat.reverse_t_traded_today_count == 0
    assert strat.reverse_t_realized_today == 0.0
    assert strat.reverse_t_order_submitted is False


# ---------------------------------------------------------------------------
# 8. on_fill 计数/闩锁联动
# ---------------------------------------------------------------------------

def test_on_fill_reverse_t_round_lifecycle():
    """SELL RT 成交置入场闩锁；BUY RT 成交 +1 回合、复位闩锁、累加当日已实现盈亏。"""
    acct, strat, hist = _funded()
    ts = "2026-11-10T10:40:00"
    sell_fill = Fill(id="F1", order_id="O1", symbol=SYM, side="SELL", quantity=1000,
                     price=10.0, amount=10000.0, commission=1.0, stamp_tax=5.0,
                     transfer_fee=0.3, total_fee=6.3, slippage=0.0, timestamp=ts,
                     purpose="RT", cash_flow=9993.7, realized_pnl=0.0)
    strat.on_fill(sell_fill, 0)
    assert strat.reverse_t_order_submitted is True
    assert strat.reverse_t_exit_submitted is False
    assert strat.reverse_t_traded_today_count == 0  # 高抛不算完整回合

    buy_fill = Fill(id="F2", order_id="O2", symbol=SYM, side="BUY", quantity=1000,
                    price=9.8, amount=9800.0, commission=1.0, stamp_tax=0.0,
                    transfer_fee=0.3, total_fee=1.3, slippage=0.0, timestamp=ts,
                    purpose="RT", cash_flow=-9801.3, realized_pnl=192.4)
    strat.on_fill(buy_fill, 0)
    assert strat.reverse_t_traded_today_count == 1
    assert strat.reverse_t_order_submitted is False
    assert strat.reverse_t_exit_submitted is True
    assert strat.reverse_t_realized_today == pytest.approx(192.4)


# ---------------------------------------------------------------------------
# 9. 接线：振幅/换手从 apply_bar 传入（防「准入恒 False」）
# ---------------------------------------------------------------------------

def test_reverse_t_eligibility_wiring_amplitude_turnover_from_apply_bar():
    """接线测试：振幅/换手/盘口按 apply_bar 同口径传入时准入通过；
    若漏传（振幅走 recent 回退 ~局部振幅 <门槛、换手 None）则准入 False——
    证明逆T准入依赖 apply_bar 显式接线（40f24d6 教训的逆T版回归防线）。"""
    acct, strat, hist = _funded()
    bar = _rally_bar()
    # 同口径显式传入 → 通过
    wired = strat._t_eligible_reverse(history=hist, bar=bar, account=acct,
                                      daily_amplitude=0.05, daily_turnover_rate=0.08)
    assert wired is True
    # 模拟「漏接 apply_bar」：不传振幅/换手，且 recent 局部振幅/换手不足 → False
    flat_hist = [_daily(datetime(2026, 11, 2, 15, 0) + timedelta(days=i), 100.0)
                 for i in range(5)]  # 振幅 ~0%（high=low=close）
    not_wired = strat._t_eligible_reverse(history=flat_hist, bar=bar, account=acct)
    assert not_wired is False