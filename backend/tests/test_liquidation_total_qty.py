"""清仓整笔卖单（含 T 仓零头）回归测试。

背景（REPORT 死锁）：旧口径把清仓拆成「T 仓卖单 + 永久仓卖单」两笔，且各自卡板块最小
申报阈值（科创板 200 股）。于是「持仓只剩 1 股」时两笔都发不出去：

- 2020-03-26 做T单被现金缩量，成交 257 股 + 补成交 1 股，T 止损只卖 257 股 → T 仓留 1 股；
- 2020-04-08 价格轨止盈卖 44,866 股（持仓 44,867）→ 永久仓/T 仓剩 1 股。

而 ``backtest._handle_fills`` 的轮次闭合判据是 ``position.total_qty == 0``，于是 R001
永不闭合 → ``current_symbol`` 永不清空 → 选股停在 2020-03-06（38 次），6 年半不再轮动。

用户指定口径：**清仓时永久仓卖单数量直接用 position.total_qty（含 T 仓），按可卖裁剪，
不留尾巴**——清仓只发一笔 ``PERMANENT`` 卖单，broker 侧跨账本扣账。

覆盖：
1. T 仓零头并入清仓（t_qty=1 + permanent_qty=29,098 → 一笔 29,099，卖完全平）。
2. 常规 T 仓 + 永久仓合并成一笔（不再单独发 T 卖单）。
3. 零股整笔（可卖 1 股 < 板块最小申报仍要发单，broker 不拒单并成交）。
4. T+1 锁定裁剪（当日买入份额不卖，次日解锁后再清）。
5. 逆T 回补优先（BUY RT 回补单排在清仓卖单之前）。
6. broker 跨账本扣账：T 部分 realized 进 t_net_profit、永久部分进 realized_pnl；
   普通永久仓卖出（数量 ≤ 永久仓可卖）时 T 账本完全不动（既有口径不变）。
"""

from datetime import datetime

from app.broker import BrokerAccount
from app.domain import Bar, Position, StrategyConfig, money
from app.strategy import LayeredTStrategy

KCB = "sh.688981"   # 科创板：min_qty=200 / step=1（1 股递增，零头可以出现在任意股数）
GEM = "sz.301205"   # 创业板：min_qty=100 / step=100（整手申报）


def _account(symbol: str = KCB, **position_fields) -> tuple[BrokerAccount, LayeredTStrategy, Position]:
    """建一个持仓账户 + 策略；持仓按 position_fields 摆好。"""
    config = StrategyConfig()
    account = BrokerAccount(initial_cash=5_000_000.0, config=config, name="清仓整笔")
    account.positions[symbol] = Position(symbol=symbol, last_price=10.0, **position_fields)
    strategy = LayeredTStrategy(config)
    strategy.close_reason = "价格轨收益达到30%"
    return account, strategy, account.position(symbol)


def _bar(symbol: str = KCB, price: float = 10.0, ts: datetime | None = None) -> Bar:
    """一根放量日线：成交量足够大，保证撮合不被参与度额度截断。"""
    return Bar(
        timestamp=ts or datetime(2020, 4, 8, 15, 0), symbol=symbol,
        open=price, high=price * 1.01, low=price * 0.99, close=price,
        volume=20_000_000, amount=price * 20_000_000, timeframe="daily",
        prev_close=price,
    )


# ---------------------------------------------------------------------------
# 1. T 仓零头并入清仓
# ---------------------------------------------------------------------------

def test_t_tail_is_folded_into_single_liquidation_sell():
    """T 仓只剩 1 股零头：清仓只发一笔 29,099 股的 PERMANENT 卖单，成交后持仓归零。

    这正是 REPORT 的死锁形态：1 股 T 仓低于科创板最小申报 200 股，旧口径永远发不出去。
    """
    account, strategy, position = _account(
        permanent_qty=29_098, permanent_cost=290_980.0, t_qty=1, t_cost=10.5,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert len(requests) == 1
    request = requests[0]
    assert (request.side, request.purpose, request.quantity) == ("SELL", "PERMANENT", 29_099)
    assert request.quantity == min(position.total_qty, position.sellable_qty)

    order = account.submit(request)
    assert order.status == "PENDING", order.message
    account.process_bar(_bar(KCB))

    # 轮次闭合判据（backtest._handle_fills）：total_qty == 0
    assert position.total_qty == 0
    assert position.permanent_qty == 0 and position.t_qty == 0


# ---------------------------------------------------------------------------
# 2. 常规 T 仓 + 永久仓合并成一笔
# ---------------------------------------------------------------------------

def test_regular_t_and_permanent_merge_into_one_sell():
    """T 仓与永久仓都在：清仓仍只发一笔卖单，不再单独发 T 卖单。"""
    account, strategy, position = _account(
        permanent_qty=29_098, permanent_cost=290_980.0, t_qty=1_000, t_cost=10_500.0,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert len(requests) == 1
    assert requests[0].side == "SELL" and requests[0].purpose == "PERMANENT"
    assert requests[0].quantity == 30_098
    assert all(request.purpose != "T" for request in requests)

    assert account.submit(requests[0]).status == "PENDING"
    account.process_bar(_bar(KCB))
    assert position.total_qty == 0


def test_t_and_permanent_merge_on_gem_board():
    """创业板同样合并成一笔（3,000 + 500 = 3,500 股，整手合规）。"""
    account, strategy, position = _account(
        GEM, permanent_qty=3_000, permanent_cost=30_000.0, t_qty=500, t_cost=5_100.0,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert len(requests) == 1
    assert requests[0].quantity == 3_500 and requests[0].purpose == "PERMANENT"
    assert account.submit(requests[0]).status == "PENDING"
    account.process_bar(_bar(GEM))
    assert position.total_qty == 0


# ---------------------------------------------------------------------------
# 3. 零股整笔：可卖数量 < 板块最小申报仍要发单
# ---------------------------------------------------------------------------

def test_odd_lot_only_position_still_emits_sell():
    """持仓只剩 1 股（可卖 1 股 < 板块最小申报）也必须发整笔卖单，不得因阈值跳过。

    broker 的零股整笔卖出通道（validate_quantity 对 sellable < min_qty 放行）负责成交。
    """
    account, strategy, position = _account(t_qty=1, t_cost=10.5)  # 永久仓已卖光，只剩 T 零头
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert len(requests) == 1
    assert requests[0].side == "SELL" and requests[0].quantity == 1

    order = account.submit(requests[0])
    assert order.status == "PENDING", order.message  # 1 股 < 科创板 200 股，零股通道放行
    account.process_bar(_bar(KCB))
    assert position.total_qty == 0


def test_odd_lot_only_position_still_emits_sell_on_gem_board():
    """创业板同理：1 股零头整笔卖出通道放行。"""
    account, strategy, position = _account(GEM, permanent_qty=1, permanent_cost=10.0)
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert len(requests) == 1 and requests[0].quantity == 1
    order = account.submit(requests[0])
    assert order.status == "PENDING", order.message
    account.process_bar(_bar(GEM))
    assert position.total_qty == 0


# ---------------------------------------------------------------------------
# 4. T+1 锁定裁剪
# ---------------------------------------------------------------------------

def test_t_plus_one_lock_clips_liquidation_and_clears_next_day():
    """当日买入的份额受 T+1 锁定：清仓单按 sellable_qty 裁剪，次日解锁后再整笔清。"""
    account, strategy, position = _account(
        permanent_qty=10_000, permanent_cost=100_000.0, today_permanent_buy_qty=4_000,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")
    assert len(requests) == 1 and requests[0].quantity == 6_000

    # 当日买入份额当日不卖：6,000 ≤ 可卖，成交后仍留 4,000（次日再清）。
    assert account.submit(requests[0]).status == "PENDING"
    account.process_bar(_bar(KCB))
    assert position.total_qty == 4_000

    # 次日 new_day 清零 today_*_buy_qty → 剩余份额整笔清仓。
    position.today_permanent_buy_qty = 0
    next_requests = strategy._liquidation_requests(position, "NEXT_BAR")
    assert len(next_requests) == 1 and next_requests[0].quantity == 4_000
    assert account.submit(next_requests[0]).status == "PENDING"
    account.process_bar(_bar(KCB, ts=datetime(2020, 4, 9, 15, 0)))
    assert position.total_qty == 0


def test_t_plus_one_lock_on_t_ledger_clips_liquidation():
    """T 账本当买入的份额同样受 T+1 锁定：只卖已解锁的永久仓 + 旧 T 仓。"""
    account, strategy, position = _account(
        permanent_qty=1_000, permanent_cost=10_000.0, t_qty=500, t_cost=5_100.0,
        today_t_buy_qty=500,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")
    assert len(requests) == 1 and requests[0].quantity == 1_000  # 当日买入的 500 股 T 仓被裁掉


# ---------------------------------------------------------------------------
# 5. 逆T 回补优先
# ---------------------------------------------------------------------------

def test_reverse_t_buyback_precedes_liquidation_sell():
    """有未回补逆T缺口：先发 BUY RT 回补还原底仓，清仓卖单排在其后。"""
    account, strategy, position = _account(
        permanent_qty=5_000, permanent_cost=50_000.0,
        reverse_t_qty=1_000, reverse_t_cost=10_500.0,
    )
    requests = strategy._liquidation_requests(position, "NEXT_BAR")

    assert [(request.side, request.purpose) for request in requests] == [
        ("BUY", "RT"), ("SELL", "PERMANENT"),
    ]
    assert requests[0].quantity == 1_000
    assert requests[0].reason == "清仓前回补逆T缺口"
    # 缺口不是实际持有份额，回补成交前不计入可卖：卖单只覆盖当前底仓 5,000 股。
    assert requests[1].quantity == 5_000

    for request in requests:
        assert account.submit(request).status == "PENDING"
    account.process_bar(_bar(KCB))
    # 回补还原的 1,000 股下一根 bar 的清仓单再卖（liquidating 闩锁每根 bar 重发清仓单）。
    assert position.reverse_t_qty == 0
    assert position.total_qty == 1_000
    follow_up = strategy._liquidation_requests(position, "NEXT_BAR")
    assert len(follow_up) == 1 and follow_up[0].purpose == "PERMANENT"
    assert account.submit(follow_up[0]).status == "PENDING"
    account.process_bar(_bar(KCB, ts=datetime(2020, 4, 9, 15, 0)))
    assert position.total_qty == 0


# ---------------------------------------------------------------------------
# 6. broker 跨账本扣账：成本/盈亏归属不变
# ---------------------------------------------------------------------------

def test_broker_permanent_sell_spans_t_ledger_and_keeps_attribution():
    """PERMANENT 卖出超过永久仓数量：先扣 T 账本再扣永久仓账本，realized 分别归属。"""
    account, _strategy, position = _account(
        permanent_qty=1_000, permanent_cost=10_000.0, t_qty=1, t_cost=20.0,
    )
    from app.domain import OrderRequest

    order = account.submit(OrderRequest(
        symbol=KCB, side="SELL", quantity=1_001, purpose="PERMANENT", execution_mode="NEXT_BAR",
        reason="整体止盈_永久仓",
    ))
    assert order.status == "PENDING", order.message
    fills = account.process_bar(_bar(KCB, price=12.0))

    assert len(fills) == 1 and fills[0].quantity == 1_001
    assert position.total_qty == 0
    assert position.permanent_cost == 0.0 and position.t_cost == 0.0

    # 成交净所得按股数比例拆：永久仓 1,000 股 / T 仓 1 股，余数归 T。
    net = money(fills[0].amount - fills[0].total_fee)
    net_permanent = money(net * 1_000 / 1_001)
    net_t = money(net - net_permanent)
    t_realized = money(net_t - 20.0)          # t_cost=20（1 股全部分摊）
    permanent_realized = money(net_permanent - 10_000.0)
    assert account.t_net_profit == t_realized
    assert account.realized_pnl == money(t_realized + permanent_realized)


def test_broker_permanent_sell_within_ledger_leaves_t_untouched():
    """普通永久仓卖出（数量 ≤ 永久仓可卖）时 T 账本完全不动：既有口径不变。"""
    account, _strategy, position = _account(
        permanent_qty=1_000, permanent_cost=10_000.0, t_qty=500, t_cost=6_000.0,
    )
    from app.domain import OrderRequest

    order = account.submit(OrderRequest(
        symbol=KCB, side="SELL", quantity=400, purpose="PERMANENT", execution_mode="NEXT_BAR",
        reason="减仓",
    ))
    assert order.status == "PENDING", order.message
    fills = account.process_bar(_bar(KCB, price=12.0))

    assert fills[0].quantity == 400
    assert position.permanent_qty == 600
    assert position.t_qty == 500 and position.t_cost == 6_000.0
    assert account.t_net_profit == 0.0
    net = money(fills[0].amount - fills[0].total_fee)
    assert account.realized_pnl == money(net - money(10_000.0 * 400 / 1_000))


def test_broker_t_sell_semantics_unchanged():
    """purpose=T 卖出（正T）的既有口径不变：卖旧仓同时把等量当日 T 买入转入永久仓。"""
    account, _strategy, position = _account(
        permanent_qty=1_000, permanent_cost=10_000.0, t_qty=500, t_cost=6_000.0,
        today_t_buy_qty=500,
    )
    from app.domain import OrderRequest

    order = account.submit(OrderRequest(
        symbol=KCB, side="SELL", quantity=500, purpose="T", execution_mode="NEXT_BAR", reason="T止损",
    ))
    assert order.status == "PENDING", order.message
    fills = account.process_bar(_bar(KCB, price=12.0))

    assert fills[0].quantity == 500
    assert position.permanent_qty == 1_000 and position.permanent_cost == 10_000.0
    assert position.t_qty == 0
    net = money(fills[0].amount - fills[0].total_fee)
    assert account.t_net_profit == money(net - 6_000.0)
