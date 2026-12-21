"""轮次盈亏分腿（个股腿 / ETF beta 腿 / 轮内提现 / 轮内逆回购）单测。

口径恒等式（已用真实报告 6ceb50df 的 R001 与成交明细互相验证；6e650042 的
R001/R002 验证逆回购项；E63 的 R015/R037 验证 ETF 起点时点）：

    rounds[].pnl = stock_pnl + beta_pnl - withdraw_in_round + repo_in_round
    beta_pnl = beta_value_end - beta_value_start
               - Σ(买入金额 + 买入费用) + Σ(卖出金额 - 卖出费用)
    stock_pnl = pnl + withdraw_in_round - beta_pnl - repo_in_round

**beta_value_start 时点（关键）**：``start_equity`` 是首笔个股买入成交后的权益，
已含建仓日 09:30 的 ETF 持仓市值。故起点取**建仓日当日收盘** beta 市值（非前一日），
且建仓日当天的 ETF 成交不计入现金流（否则重复扣减，把 ETF 日内盈亏误记到个股腿）。
_equity_curve() 里建仓日 01-02 与前一日 01-01 的 beta 都是 0，两种口径等价；
本文件新增的 test_decompose_round_beta_start_at_entry_day_* 用非零差异锁住新口径。

覆盖：
- 含 ETF 腿交易 + 轮内提现：恒等式成立（含提现区间左开右闭的口径）；
- 轮内逆回购利息：从个股腿残差中剔除（否则个股腿被利息抬高，与成交明细对不上）；
- 无 ETF、无提现、无逆回购：stock_pnl == pnl、其余分腿归零；
- ETF 起点时点：建仓日当天建仓（R015 情景）/ 前一日已持有且建仓日无成交（R037 情景）
  两种口径都让个股腿与成交明细的个股已实现盈亏闭合；
- decompose_round_pnl 幂等：重复调用不改值；已带 stock_pnl 与 repo_in_round 的
  轮次不覆盖（旧报告缺 repo_in_round / 版本低于当前 PNL_SPLIT_VERSION 时重算修正）；
- 多补位 ETF 同持（cash_parking）：轮次盘中闭合时 beta_end 取**全部 beta 腿**市值
  合计，不再只按「活跃腿」估值（v3 修复，报告 1bd2419b 的 R003/R004/R005）；
- 真实报告 6ceb50df-da91-414b-94ed-851b604b3280 的 5 个轮次回归：
  R001 个股腿 -161772.62 / ETF 腿 -30339.71 / 轮内提现 0，与成交明细完全吻合。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.backtest import (
    PNL_SPLIT_VERSION,
    FunnelRotationBacktest,
    _beta_fill_cash_flows,
    decompose_round_pnl,
)
from app.broker import BrokerAccount
from app.domain import Position, StrategyConfig
from app.main import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "round_pnl_decomposition_6ceb50df.json"


def _round(**overrides) -> dict:
    row = {
        "id": "R001", "symbol": "sh.688012", "start_date": "2024-01-02",
        "end_date": "2024-01-10", "status": "CLOSED", "pnl": 6000.0,
        "max_invested": 100000.0,
    }
    row.update(overrides)
    return row


def _equity_curve() -> list[dict]:
    """轮次前一日 beta 0 → 轮内买入持有 → 轮内清仓，末日 beta 归 0。"""
    return [
        {"date": "2024-01-01", "beta_value": 0.0},
        {"date": "2024-01-02", "beta_value": 0.0},
        {"date": "2024-01-03", "beta_value": 40200.0},
        {"date": "2024-01-08", "beta_value": 0.0},
        {"date": "2024-01-09", "beta_value": 0.0},
        {"date": "2024-01-10", "beta_value": 0.0},
    ]


def test_decompose_round_with_etf_leg_and_withdrawal_keeps_identity():
    """轮内 ETF 买入/卖出 + 提现：ETF 腿按资本账户法，恒等式成立。

    构造：买入 40000 元（费 10）→ 卖出 45000 元（费 11.25），ETF 腿净盈亏
    = 0 - 0 - 40010 + 44988.75 = 4978.75。提现 300（建仓日，属上一轮，不计）、
    500（轮内，计入）、100（轮后，不计）→ 轮内提现 500。
    个股腿 = 6000 + 500 - 4978.75 = 1521.25。
    """
    rounds = [_round()]
    equity_curve = _equity_curve()
    beta_fills = [
        {"date": "2024-01-03", "side": "BUY", "quantity": 40000, "price": 1.0, "fee": 10.0},
        {"date": "2024-01-08", "side": "SELL", "quantity": 45000, "price": 1.0, "fee": 11.25},
    ]
    withdrawals = [
        {"date": "2024-01-02", "amount": 300.0},
        {"date": "2024-01-09", "amount": 500.0},
        {"date": "2024-01-11", "amount": 100.0},
    ]

    out = decompose_round_pnl(rounds, equity_curve, withdrawals, beta_fills)
    row = out[0]

    assert row["withdraw_in_round"] == pytest.approx(500.0, abs=0.01)
    assert row["beta_pnl"] == pytest.approx(4978.75, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(1521.25, abs=0.01)
    assert row["repo_in_round"] == pytest.approx(0.0, abs=0.01)
    assert row["stock_pnl"] + row["beta_pnl"] - row["withdraw_in_round"] \
        + row["repo_in_round"] == pytest.approx(row["pnl"], abs=0.01)


def test_decompose_round_without_etf_or_withdrawal_collapses_to_pnl():
    """无 ETF 腿、无提现、无逆回购：个股腿 == 原 pnl，其余分腿归零（向后兼容）。"""
    rounds = [_round(pnl=-1234.56)]
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0},
        {"date": "2024-01-10", "beta_value": 0.0},
    ]

    row = decompose_round_pnl(rounds, equity_curve, [], [])[0]

    assert row["withdraw_in_round"] == 0.0
    assert row["beta_pnl"] == 0.0
    assert row["repo_in_round"] == 0.0
    assert row["stock_pnl"] == pytest.approx(row["pnl"], abs=0.01)


def test_decompose_round_subtracts_in_round_repo_income():
    """轮内逆回购利息从个股腿残差中剔除，且平仓当日利息不计入。

    净值曲线带 repo_income：建仓日 100、轮中 50、平仓前一日 30（这三天计入本轮），
    平仓当日 40（轮次 pnl 先于当日计提定格，不计）。轮内逆回购 = 100+50+30 = 180。
    个股腿 = pnl + 轮内提现 - ETF腿 - 逆回购 = 6000 + 0 - 0 - 180 = 5820。
    """
    rounds = [_round(pnl=6000.0)]
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0, "repo_income": 0.0},
        {"date": "2024-01-02", "beta_value": 0.0, "repo_income": 100.0},
        {"date": "2024-01-03", "beta_value": 0.0, "repo_income": 50.0},
        {"date": "2024-01-09", "beta_value": 0.0, "repo_income": 30.0},
        {"date": "2024-01-10", "beta_value": 0.0, "repo_income": 40.0},
    ]

    row = decompose_round_pnl(rounds, equity_curve, [], [])[0]

    assert row["repo_in_round"] == pytest.approx(180.0, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(5820.0, abs=0.01)
    # 恒等式：个股腿 + ETF腿 - 提现 + 逆回购 = pnl。
    assert row["stock_pnl"] + row["beta_pnl"] - row["withdraw_in_round"] \
        + row["repo_in_round"] == pytest.approx(row["pnl"], abs=0.01)


def test_decompose_round_open_repo_includes_last_day():
    """OPEN 轮次用最后一个净值点收尾：末日逆回购利息计入本轮。

    OPEN 轮次 pnl 是截至末日（含当日计提）的权益变化，故 repo_in_round 含末日。
    start=2024-01-02、OPEN（无 end_date）、末日 2024-01-10 repo=40：
    逆回购 = 100+50+30+40 = 220。
    """
    rounds = [_round(end_date=None, status="OPEN", pnl=6220.0)]
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0, "repo_income": 0.0},
        {"date": "2024-01-02", "beta_value": 0.0, "repo_income": 100.0},
        {"date": "2024-01-03", "beta_value": 0.0, "repo_income": 50.0},
        {"date": "2024-01-09", "beta_value": 0.0, "repo_income": 30.0},
        {"date": "2024-01-10", "beta_value": 0.0, "repo_income": 40.0},
    ]

    row = decompose_round_pnl(rounds, equity_curve, [], [])[0]

    assert row["repo_in_round"] == pytest.approx(220.0, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(6000.0, abs=0.01)


def test_decompose_round_is_idempotent_and_skips_filled_rows():
    """重复调用不改值；已带 stock_pnl 与 repo_in_round 的轮次不被覆盖。"""
    rounds = [_round()]
    first = decompose_round_pnl(
        rounds, _equity_curve(), [{"date": "2024-01-09", "amount": 500.0}],
        [{"date": "2024-01-03", "side": "BUY", "quantity": 40000, "price": 1.0, "fee": 10.0}],
    )
    snapshot = copy.deepcopy(first)

    twice = decompose_round_pnl(
        first, _equity_curve(), [{"date": "2024-01-09", "amount": 500.0}],
        [{"date": "2024-01-03", "side": "BUY", "quantity": 40000, "price": 1.0, "fee": 10.0}],
    )
    assert twice == snapshot

    # 当前版本标记的新引擎轮次才幂等跳过；无标记 / 低版本的旧轮次会被重算
    # （见下方 legacy 与 v2→v3 测试）。
    pinned = _round(
        stock_pnl=42.0, beta_pnl=-1000.0, withdraw_in_round=7.0,
        repo_in_round=3.0, pnl_split_version=PNL_SPLIT_VERSION,
    )
    out = decompose_round_pnl([pinned], _equity_curve(), [], [])
    assert out[0]["stock_pnl"] == 42.0
    assert out[0]["beta_pnl"] == -1000.0
    assert out[0]["withdraw_in_round"] == 7.0
    assert out[0]["repo_in_round"] == 3.0


def test_decompose_round_re_derives_legacy_row_missing_repo():
    """旧引擎只写 stock_pnl（未剔逆回购利息）、无 repo_in_round → 读时重算修正。"""
    pinned = _round(stock_pnl=6000.0, beta_pnl=0.0, withdraw_in_round=0.0)
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0, "repo_income": 0.0},
        {"date": "2024-01-02", "beta_value": 0.0, "repo_income": 100.0},
        {"date": "2024-01-03", "beta_value": 0.0, "repo_income": 50.0},
        {"date": "2024-01-10", "beta_value": 0.0, "repo_income": 40.0},
    ]

    row = decompose_round_pnl([pinned], equity_curve, [], [])[0]

    # 重算：剔除轮内逆回购（平仓日 40 不计，100+50=150），个股腿 6000-150=5850。
    assert row["repo_in_round"] == pytest.approx(150.0, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(5850.0, abs=0.01)


def test_decompose_round_re_derives_legacy_v1_fields_without_version():
    """存量报告旧口径分腿字段（无 pnl_split_version）必须读时重算，不能被幂等跳过。

    这是 E63/R015 刷新页面仍显示错误个股腿的根因：旧报告带 stock_pnl/repo_in_round，
    旧幂等判断直接跳过。构造：前一日 beta=0、建仓日收盘 beta=98000（当日 ETF 建仓）、
    平仓日 beta=0，旧口径把 98000 记到个股腿（stock_pnl 虚高），无版本标记 → 必须重算。
    """
    legacy = _round(
        pnl=19.6, stock_pnl=98019.6, beta_pnl=-98000.0,
        withdraw_in_round=0.0, repo_in_round=0.0,
    )
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0},
        {"date": "2024-01-02", "beta_value": 98000.0},   # 建仓日收盘已持有 ETF
        {"date": "2024-01-10", "beta_value": 0.0},
    ]
    beta_fills = [
        {"date": "2024-01-02", "side": "BUY", "quantity": 100000, "price": 1.0, "fee": 20.0},
    ]

    row = decompose_round_pnl([legacy], equity_curve, [], beta_fills)[0]

    # 重算：起点 98000、建仓日买入不重复计 → beta 腿 -98000（仅持仓浮亏），个股腿 98019.6。
    # 关键在于值被重算过（打上当前版本标记），而不是被幂等短路保留旧值。
    assert row["pnl_split_version"] == PNL_SPLIT_VERSION
    assert row["beta_pnl"] == pytest.approx(-98000.0, abs=0.01)
    assert row["stock_pnl"] + row["beta_pnl"] == pytest.approx(row["pnl"], abs=0.01)


def test_decompose_round_skips_current_version_marked_row():
    """已带当前版本标记的轮次幂等跳过：重复读取（GET 报告 + 轨迹）不改值。"""
    pinned = _round(
        stock_pnl=42.0, beta_pnl=-1000.0, withdraw_in_round=7.0,
        repo_in_round=3.0, pnl_split_version=PNL_SPLIT_VERSION,
    )
    out = decompose_round_pnl([pinned], _equity_curve(), [], [])
    # 分腿字段幂等（max_beta_invested 按既有行为始终刷新，不在断言范围）。
    assert out[0]["stock_pnl"] == 42.0
    assert out[0]["beta_pnl"] == -1000.0
    assert out[0]["withdraw_in_round"] == 7.0
    assert out[0]["repo_in_round"] == 3.0
    assert out[0]["pnl_split_version"] == PNL_SPLIT_VERSION


def test_decompose_round_re_derives_v2_row_to_current_version():
    """存量 v2 报告（旧引擎单腿口径写入的错误 ETF 腿）读时重算为当前版本，不幂等跳过。

    报告 1bd2419b 的 R003/R004/R005 就是这种：轮次带 pnl_split_version=2，但 ETF 腿
    被记成 -140 万级（多补位 ETF 同持时只按活跃腿估值）。读时重算后 ETF 腿应为
    350000 - 340000 = +10000，个股腿回到真实 +1000。
    """
    legacy = _round(
        pnl=11000.0, stock_pnl=-329000.0, beta_pnl=-340000.0,
        withdraw_in_round=0.0, repo_in_round=0.0, pnl_split_version=2,
    )
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0},
        {"date": "2024-01-02", "beta_value": 340000.0},
        {"date": "2024-01-10", "beta_value": 350000.0},
    ]

    row = decompose_round_pnl([legacy], equity_curve, [], [])[0]

    assert row["pnl_split_version"] == PNL_SPLIT_VERSION
    assert row["beta_pnl"] == pytest.approx(10000.0, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(1000.0, abs=0.01)
    assert row["stock_pnl"] + row["beta_pnl"] == pytest.approx(row["pnl"], abs=0.01)


def test_beta_fill_cash_flows_accepts_engine_fill_objects():
    """引擎路径传的是 Fill 对象（purpose/timestamp/amount/total_fee），口径与 dict 一致。"""
    fills = [
        SimpleNamespace(
            purpose="BETA", timestamp="2024-01-03T09:30:00", side="BUY",
            amount=40000.0, total_fee=10.0,
        ),
        SimpleNamespace(
            purpose="BETA", timestamp="2024-01-08T09:30:00", side="SELL",
            amount=45000.0, total_fee=11.25,
        ),
        # 非 BETA 成交不参与：同日的个股买卖不能算进 ETF 腿现金流。
        SimpleNamespace(
            purpose="PERMANENT", timestamp="2024-01-05T09:30:00", side="BUY",
            amount=99999.0, total_fee=1.0,
        ),
    ]

    buy, sell = _beta_fill_cash_flows(fills, "2024-01-02", "2024-01-10")

    assert buy == pytest.approx(40010.0, abs=0.01)
    assert sell == pytest.approx(44988.75, abs=0.01)


# ---------------------------------------------------------------------------
# ETF 起点时点：建仓日当日收盘 vs 前一交易日（E63 R015/R037 暴露的 bug）
# ---------------------------------------------------------------------------

def test_decompose_round_beta_start_at_entry_day_when_etf_bought_that_day():
    """建仓日当天 09:30 买入 ETF（R015 情景）：起点取建仓日收盘市值，建仓日成交不重复计入。

    构造：前一日 beta=0；建仓日 01-02 09:30 买入 ETF 10 万（费 20），当日收盘 beta
    市值 9.8 万（当日浮亏 2000 已含在 start_equity 里）；01-05 卖出 9.8 万（费 19.6）。

    正确口径：beta 腿 = 期末 0 − 建仓日收盘 98000 − 0（建仓日买入不重复计）+ (98000-19.6)
              = -19.6（只剩卖出费用），个股腿 = pnl - (-19.6) = pnl + 19.6。
    旧口径（前一日 0 作起点 + 建仓日买入 100020 计入）会把 2000 浮亏误加到个股腿。
    """
    rounds = [_round(pnl=19.6)]
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 0.0},
        {"date": "2024-01-02", "beta_value": 98000.0},   # 建仓日收盘已持有 ETF
        {"date": "2024-01-05", "beta_value": 0.0},
        {"date": "2024-01-10", "beta_value": 0.0},
    ]
    beta_fills = [
        {"date": "2024-01-02", "side": "BUY", "quantity": 100000, "price": 1.0, "fee": 20.0},
        {"date": "2024-01-05", "side": "SELL", "quantity": 98000, "price": 1.0, "fee": 19.6},
    ]

    row = decompose_round_pnl(rounds, equity_curve, [], beta_fills)[0]

    # 建仓日买入不重复计入：beta 腿只剩卖出费 -19.6，个股腿回到 39.2。
    assert row["beta_pnl"] == pytest.approx(-19.6, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(39.2, abs=0.01)
    assert row["stock_pnl"] + row["beta_pnl"] == pytest.approx(row["pnl"], abs=0.01)


def test_decompose_round_beta_start_at_entry_day_when_already_held():
    """建仓日前一日已持有 ETF、建仓日无成交（R037 情景）：起点取建仓日收盘市值。

    构造：前一日 beta=3194251.20；建仓日 01-02 收盘 beta=3235528.80（当日无 ETF 成交）；
    平仓日 01-10 收盘 beta=3183138.00。旧口径起点用前一日 → beta 腿 -11113.20；
    新口径起点用建仓日 → beta 腿 -52390.80，差额 41277.60 从个股腿剔除。
    """
    rounds = [_round(pnl=15199.62)]
    equity_curve = [
        {"date": "2024-01-01", "beta_value": 3194251.20},
        {"date": "2024-01-02", "beta_value": 3235528.80},   # 建仓日收盘（起点）
        {"date": "2024-01-10", "beta_value": 3183138.00},
    ]

    row = decompose_round_pnl(rounds, equity_curve, [], [])[0]

    assert row["beta_pnl"] == pytest.approx(3183138.00 - 3235528.80, abs=0.01)
    assert row["stock_pnl"] == pytest.approx(15199.62 - (3183138.00 - 3235528.80), abs=0.01)
    assert row["stock_pnl"] + row["beta_pnl"] == pytest.approx(row["pnl"], abs=0.01)


def test_beta_fill_cash_flows_exclude_start_day_option():
    """include_start=False 排除建仓日当天成交（beta_pnl 口径），默认仍左闭右闭。"""
    beta_fills = [
        {"date": "2024-01-02", "side": "BUY", "quantity": 100000, "price": 1.0, "fee": 20.0},
        {"date": "2024-01-05", "side": "SELL", "quantity": 98000, "price": 1.0, "fee": 19.6},
    ]

    buy_incl, sell_incl = _beta_fill_cash_flows(beta_fills, "2024-01-02", "2024-01-10")
    buy_excl, sell_excl = _beta_fill_cash_flows(
        beta_fills, "2024-01-02", "2024-01-10", include_start=False,
    )

    # 默认含建仓日买入；exclude 口径下建仓日买入被剔除，只剩 01-05 卖出。
    assert buy_incl == pytest.approx(100020.0, abs=0.01)
    assert buy_excl == pytest.approx(0.0, abs=0.01)
    assert sell_incl == sell_excl == pytest.approx(97980.4, abs=0.01)


# ---------------------------------------------------------------------------
# 多补位 ETF 同持：轮次盘中闭合时 beta_end 取全部腿合计（v3 回归）
# ---------------------------------------------------------------------------

def _multi_leg_engine(
    start_beta: float, positions: dict[str, tuple[int, float]],
) -> FunnelRotationBacktest:
    """最小引擎：只测 ``_current_beta_value`` / ``_decompose_round`` 的多腿估值口径。"""
    cfg = StrategyConfig(
        etf_beta_enabled=True,
        etf_defensive_enabled=bool(positions),
        etf_defensive_symbols=list(positions),
        etf_defensive_budget_pct=0.4,
    )
    account = BrokerAccount(1_000_000.0, cfg, name="multi-leg-test")
    for symbol, (beta_qty, last_price) in positions.items():
        account.positions[symbol] = Position(
            symbol=symbol, beta_qty=beta_qty, last_price=last_price,
        )
    engine = FunnelRotationBacktest.__new__(FunnelRotationBacktest)
    engine.config = cfg
    engine.account = account
    engine.etf_enabled = True
    engine.etf_symbol = "sz.159915"
    engine.etf_defensive_enabled = bool(positions)
    engine.etf_defensive_symbols = list(positions)
    engine._beta_fills = []
    engine.timeline = ["2024-01-01", "2024-01-02", "2024-01-10"]
    engine._timeline_index = {day: i for i, day in enumerate(engine.timeline)}
    # 建仓日 01-02 收盘两腿合计已在净值曲线里；闭合日 01-10 盘中尚未追加。
    engine._beta_value_by_date = {"2024-01-01": 0.0, "2024-01-02": start_beta}
    return engine


def test_decompose_round_multi_defensive_legs_uses_all_legs_at_close():
    """两只补位 ETF 同持、轮次窗口内无 ETF 成交：beta_pnl = 两腿合计盯市变动。

    cash_parking 同时持有 518880 / 510880，轮次在个股平仓日盘中闭合（当日净值点
    尚未追加）。旧实现 beta_end 只取「活跃腿」市值，另一只腿的市值被当成 ETF 亏损
    （报告 1bd2419b 的 R003/R004/R005 即 -140 万级），个股腿作为残差被同等放大。
    """
    positions = {"sh.518880": (100_000, 2.0), "sh.510880": (50_000, 3.0)}
    end_value = 100_000 * 2.0 + 50_000 * 3.0   # 闭合日两腿合计盯市 350000
    engine = _multi_leg_engine(340_000.0, positions)
    # 个股持仓（beta_qty=0）不参与 ETF 腿估值。
    engine.account.positions["sh.688012"] = Position(
        symbol="sh.688012", permanent_qty=1_000, last_price=50.0,
    )

    assert engine._current_beta_value() == pytest.approx(end_value, abs=0.01)

    item = {
        "id": "R003", "symbol": "sh.688012", "start_date": "2024-01-02",
        "end_date": "2024-01-10", "status": "CLOSED", "pnl": 11_000.0,
        "repo_in_round": 0.0,
    }
    engine._decompose_round(item, "2024-01-10")

    # 轮次窗口内无 ETF 成交 → ETF 腿 = 350000 - 340000 = +10000（旧实现为 -340000）。
    assert item["beta_pnl"] == pytest.approx(10_000.0, abs=0.01)
    assert item["stock_pnl"] == pytest.approx(1_000.0, abs=0.01)
    assert item["pnl_split_version"] == PNL_SPLIT_VERSION
    assert item["stock_pnl"] + item["beta_pnl"] == pytest.approx(item["pnl"], abs=0.01)


def test_current_beta_value_zero_when_no_beta_holdings():
    """空仓 / 只持有个股（beta_qty=0）时 ``_current_beta_value()`` 返回 0.0。"""
    engine = _multi_leg_engine(0.0, {})
    assert engine._current_beta_value() == 0.0

    engine.account.positions["sh.688012"] = Position(
        symbol="sh.688012", permanent_qty=1_000, last_price=50.0,
    )
    assert engine._current_beta_value() == 0.0


# ---------------------------------------------------------------------------
# 真实报告回归（报告 6ceb50df 的派生子集 fixture，见文件内 note）
# ---------------------------------------------------------------------------

#: 5 个抽查轮次的期望值（来自完整报告 6ceb50df 的离线重算，容差 0.05 覆盖分位误差）。
REAL_EXPECTED = {
    "R001": {"withdraw_in_round": 0.0, "beta_pnl": -30339.71, "stock_pnl": -161772.62},
    "R002": {"withdraw_in_round": 46370.74, "beta_pnl": -14755.55, "stock_pnl": 92741.48},
    "R003": {"withdraw_in_round": 23369.62, "beta_pnl": 0.0, "stock_pnl": 46739.24},
    "R005": {"withdraw_in_round": 0.0, "beta_pnl": -1855.89, "stock_pnl": -187553.74},
    "R006": {"withdraw_in_round": 29994.58, "beta_pnl": 0.0, "stock_pnl": 59989.13},
}


def test_real_report_6ceb50df_round_pnl_decomposition():
    """真实报告 6ceb50df：R001 与成交明细的个股腿已实现盈亏 -161772.62 完全吻合。

    报告 R001（688012 中微公司 2020-08-10 ~ 2020-09-21）：pnl=-192112.33、
    轮内提现 0、ETF 腿=-30339.71 → 个股腿 = -161772.62。
    """
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rounds = decompose_round_pnl(
        copy.deepcopy(data["rounds"]),
        data["equity_curve"],
        data["withdrawals"],
        data["beta_fills"],
    )
    by_id = {row["id"]: row for row in rounds}

    # 四列对账：pnl / 轮内提现 / ETF腿 / 个股腿（pytest -s 可见，失败时也会打印）。
    print("\n报告 6ceb50df 轮次盈亏分腿：")
    for row in rounds:
        print(
            f"  {row['id']}  pnl={row['pnl']:>13,.2f}  wd={row['withdraw_in_round']:>10,.2f}  "
            f"beta={row['beta_pnl']:>12,.2f}  stock={row['stock_pnl']:>13,.2f}"
        )

    for round_id, expected in REAL_EXPECTED.items():
        row = by_id[round_id]
        for key, value in expected.items():
            assert row[key] == pytest.approx(value, abs=0.05), f"{round_id}.{key} 口径回归"

    # 恒等式：每个轮次的两条腿 + 轮内提现 - 轮内逆回购必须能还原原 pnl。
    for row in rounds:
        assert row["stock_pnl"] + row["beta_pnl"] - row["withdraw_in_round"] \
            + row["repo_in_round"] == pytest.approx(
            row["pnl"], abs=0.01,
        ), f"{row['id']} 恒等式不成立"

    # 幂等：真实报告重复读取（GET 报告 + /records/rounds + /rotation-trail）不改值。
    snapshot = copy.deepcopy(rounds)
    assert decompose_round_pnl(
        rounds, data["equity_curve"], data["withdrawals"], data["beta_fills"],
    ) == snapshot


# ---------------------------------------------------------------------------
# API：旧报告读取时离线补齐，records/rounds 与换票轨迹都拿到分腿字段
# ---------------------------------------------------------------------------

REPORT_ID = "bt-round-pnl-split"


def _api_report() -> dict:
    rounds = [{
        "id": "R001", "symbol": "sz.300001", "name": "测试A", "board": "创业板",
        "start_date": "2024-01-02", "end_date": "2024-01-10", "status": "CLOSED",
        "pnl": 6000.0, "max_invested": 100000.0, "start_equity": 4_000_000.0,
        "close_reason": "整体止盈",
    }]
    trail = [{
        "round": "R001", "symbol": "sz.300001", "name": "测试A", "board": "创业板",
        "select_date": "2024-01-01", "entry_date": None, "exit_date": None,
        "pnl": None, "chg20d_at_select": -0.2, "gate_open": True,
        "status": "CLOSED", "screen_warnings": [], "funnel": {},
    }]
    return {
        "id": REPORT_ID, "name": "轮次分腿测试", "status": "COMPLETED",
        "created_at": "2026-11-20T00:00:00", "config": {}, "metrics": {},
        "equity_curve": [
            {**point, "equity": 4_000_000.0} for point in _equity_curve()
        ],
        "trades": [], "orders": [], "rounds": rounds, "events": [], "warnings": [],
        "withdrawals": [{"id": "W1", "date": "2024-01-09", "amount": 500.0}],
        "data_info": {
            "mode": "funnel_rotation", "screening_count": len(trail),
            "rotation_trail": trail,
            "beta": {"enabled": True, "pnl": 4978.75, "fills": [
                {"date": "2024-01-03", "side": "BUY", "quantity": 40000, "price": 1.0, "fee": 10.0},
                {"date": "2024-01-08", "side": "SELL", "quantity": 45000, "price": 1.0, "fee": 11.25},
            ]},
        },
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    application = create_app()
    return application, TestClient(application)


def _assert_split(body: dict) -> None:
    assert body["withdraw_in_round"] == pytest.approx(500.0, abs=0.01)
    assert body["beta_pnl"] == pytest.approx(4978.75, abs=0.01)
    assert body["stock_pnl"] == pytest.approx(1521.25, abs=0.01)


def test_records_rounds_and_trail_expose_pnl_split_for_old_report(api):
    """旧报告（轮次无分腿字段）经读取端点派生：明细与轨迹都能拿到三行数字。"""
    application, client = api
    application.state.storage.save_backtest(_api_report())

    records = client.get(f"/api/backtests/{REPORT_ID}/records/rounds").json()
    assert records["total"] == 1
    _assert_split(records["items"][0])

    trail = client.get(f"/api/backtests/{REPORT_ID}/rotation-trail").json()
    assert trail["items"] and trail["items"][0]["kind"] == "ROUND"
    _assert_split(trail["items"][0])

    # 主报告仍按分页约定瘦身：rounds 抽走只留条数，但读取不因派生而报错。
    report = client.get(f"/api/backtests/{REPORT_ID}").json()
    assert report["rounds"] == []
    assert report["rounds_total"] == 1
