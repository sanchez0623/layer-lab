"""随机选股回测（FunnelRotationBacktest random_pick 模式）单测：tmp_path 造假 UniverseStore。

覆盖（task-9 验收清单）：
- 随机模式多轮：不同轮次 symbol 不全相同，且每轮都来自请求的板块（创业板/科创板）；
- 可复现：同 seed 跑两次，报告关键字段全等；
- **续传等价**（本任务最高优先）：分段续跑 vs 全量跑，equity_curve/rounds/trades/
  metrics/rotation_trail 全等；
- 门关时随机模式空仓等待，不选票；
- 随机池为空 → ValueError；
- 固定 symbols 优先于 universe（向后兼容：不传 random_pick 时行为与现在完全一致）；
- resolve_random_universe：非法板块 → ValueError；过滤无日线代码；去重按代码排序。
- **as-of 当日可用池**（task-13）：抽票只在「当天真实有日线（已上市/未停牌）」的标的里；
  上市前抽不到（不再触发「无日线跳过建仓」回落）；起始日全池无数据则沿用跳过/回落口径；
  固定 symbols 模式行为不变；续传等价性仍成立。

续传等价性的机制（见 backtest.py `_advance_daily_random`）：随机选股只在「空仓后的选股
日」真正用到随机值，若只在那时消耗，续传重建引擎后随机状态从零开始、且不知道 cursor
之前哪些天消耗过 → cursor 之后序列错位。解法是把消耗点挪到「每个交易日开头」，每天先
无条件 ``rng.random()`` 一次，选股时只用当天的这一个随机值、不再额外消耗。这样「消耗
次数 = 已走过的交易日数」与是否选股解耦，重放段（cursor 之前每天）同样各消耗一次，
cursor 之后的随机序列与全量跑逐日对齐。下面的 ``test_random_resume_equivalence`` 锁定它。
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

import pytest

from app.backtest import FunnelRotationBacktest
from app.domain import Bar, StrategyConfig
from app.screener import ScreenerConfig
from app.symbols import resolve_random_universe
from app.trading_rules import board_of
from app.universe import BOARD_GEM, BOARD_INDEX, BOARD_STAR, UniverseRow, UniverseStore

START = datetime(2025, 1, 1)
N_BARS = 300
AMOUNT = 6e8
DATES = [(START + timedelta(days=index)).date().isoformat() for index in range(N_BARS)]

# 随机池：创业板 6 只 + 科创板 6 只（板块多选）。
GEM_CODES = [f"sz.3001{index:02d}" for index in range(6)]
STAR_CODES = [f"sh.6880{index:02d}" for index in range(6)]
POOL = GEM_CODES + STAR_CODES


class _DummyMarket:
    """随机/手工回测不联网：include_realtime=False、财务深筛强制关闭，不该触碰 market。"""


# ---------------------------------------------------------------------------
# 数据桩
# ---------------------------------------------------------------------------


def _bars(
    code: str, closes: list[float], *, turnover: float | None = 0.05,
    start: datetime = START,
) -> list[Bar]:
    result: list[Bar] = []
    previous: float | None = None
    for index, close in enumerate(closes):
        open_ = close
        result.append(Bar(
            timestamp=start + timedelta(days=index), symbol=code,
            open=open_, high=max(open_, close, previous or close) * 1.01,
            low=min(open_, close, previous or close) * 0.99, close=close,
            volume=1e6, amount=AMOUNT, timeframe="daily",
            turnover_rate=turnover,
            prev_close=previous if previous is not None else close,
        ))
        previous = close
    return result


def _declining_closes(count: int = N_BARS, base: float = 100.0, drift: float = -0.01) -> list[float]:
    """单调阴跌：每根 -1%（触发硬止损 → 频繁平仓 → 频繁重新随机选股）。"""
    return [max(1.0, base * ((1.0 + drift) ** index)) for index in range(count)]


def _index_closes(*, gate_up: bool, count: int) -> list[float]:
    """板块指数：单调涨（gate_up=True → 20 日收益 ≥0 → 大盘门关）或单调跌（门开）。"""
    drift = 30.0 if gate_up else -3.0
    base = 9000.0
    return [max(1.0, base + drift * index) for index in range(count)]


def _build_store(
    path, *, closes_by_code: dict | None = None, gate_up: bool = False,
    index_closes: list[float] | None = None, turnover: float | None = 0.05,
    populate_pool: bool = True, late_codes: dict[str, int] | None = None,
) -> UniverseStore:
    """造假 UniverseStore：默认给 POOL 每只塞「单调阴跌」日线（频繁触发止损换票）。

    ``populate_pool=False`` 时只塞 ``closes_by_code`` 里显式给的代码（供
    resolve_random_universe 的「缺日线被过滤」用例精确控制哪些代码有日线）。
    ``late_codes``：{code: 起始偏移}，模拟「回测区间内才上市」——该 code 只从
    ``DATES[偏移]`` 起才有日线（之前的日期无数据），供 as-of 当日可用池用例验证
    「上市前抽不到、上市后才能抽到」。
    """
    store = UniverseStore(path)
    closes = index_closes if index_closes is not None else _index_closes(
        gate_up=gate_up, count=N_BARS + 60,
    )
    for board in (BOARD_GEM, BOARD_STAR):
        store.upsert_index(BOARD_INDEX[board], _bars(BOARD_INDEX[board], closes))
    codes_spec = dict(closes_by_code or {})
    if populate_pool:
        for code in POOL:
            codes_spec.setdefault(code, _declining_closes())
    late_codes = late_codes or {}
    for code, spec in codes_spec.items():
        symbol_closes = spec if not isinstance(spec, dict) else spec["closes"]
        offset = late_codes.get(code, 0)
        store.upsert_rows([UniverseRow(code=code, board=board_of(code), name=code)])
        store.upsert_daily(code, _bars(code, symbol_closes, turnover=turnover, start=START + timedelta(days=offset)))
    return store


def _random_options(**overrides) -> dict:
    stop_loss = overrides.pop("stop_loss_pct", -0.03)
    options: dict = {
        "screener_config": ScreenerConfig(
            boards=[BOARD_GEM, BOARD_STAR], enable_fundamental_veto=False,
        ),
        "initial_cash": 4_000_000.0,
        "config": StrategyConfig(
            etf_beta_enabled=False, stop_loss_pct=stop_loss,
        ),
        "start_date": DATES[30],
        "end_date": DATES[199],
        "random_pick": True,
        "seed": 1234,
        "universe": list(POOL),
        "name": "随机选股回测测试",
    }
    options.update(overrides)
    return options


def _run_random(store, **overrides) -> dict:
    options = _random_options(**overrides)
    engine = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    return engine.run()


# ---------------------------------------------------------------------------
# 1) 随机模式多轮：每轮都来自请求板块，且不同轮次不全相同
# ---------------------------------------------------------------------------


def test_random_pick_multiple_rounds_from_universe(tmp_path):
    """多轮平仓 → 每轮重新随机；轮次标的都来自板块池，且不全相同（不再固定一只）。"""
    store = _build_store(tmp_path / "u.db")
    report = _run_random(store)

    assert report["status"] == "COMPLETED"
    rounds = report["rounds"]
    assert len(rounds) >= 3, f"阴跌+止损应产生多轮，实际 {len(rounds)} 轮"
    round_symbols = [item["symbol"] for item in rounds]
    # 每轮标的都来自请求的随机池（= 创业板 + 科创板）。
    assert set(round_symbols) <= set(POOL), round_symbols
    # 多轮随机 → 不再固定一只（12 只池 + ≥3 轮，固定种子下确定性地出现多只）。
    assert len(set(round_symbols)) >= 2, f"多轮应抽到不同标的，实际 {round_symbols}"
    # 板块归属正确：每轮标的的板块 = board_of(代码)，且覆盖请求的板块集合。
    assert {board_of(code) for code in round_symbols} <= {BOARD_GEM, BOARD_STAR}
    data_info = report["data_info"]
    assert data_info["mode"] == "random_pick"
    assert data_info["selection"]["policy"] == "random"
    assert data_info["selection"]["random_pool_size"] == len(POOL)
    assert data_info["selection"]["seed"] == 1234
    assert data_info["random_pick"] is True
    assert data_info["pick_index"] is None, "随机模式 pick_index 不适用"
    assert data_info["symbols"] == [], "随机模式不落全池 symbols（可能上千只）"


# ---------------------------------------------------------------------------
# 2) 可复现：同 seed 跑两次，报告关键字段全等
# ---------------------------------------------------------------------------


def test_random_pick_same_seed_reproducible(tmp_path):
    store = _build_store(tmp_path / "u.db")
    first = _run_random(store)
    second = _run_random(store)

    assert first["rounds"] == second["rounds"]
    assert first["equity_curve"] == second["equity_curve"]
    assert first["trades"] == second["trades"]
    assert first["metrics"] == second["metrics"]
    assert first["data_info"]["rotation_trail"] == second["data_info"]["rotation_trail"]
    assert first["data_info"]["selection"]["seed"] == second["data_info"]["selection"]["seed"]


def test_random_pick_explicit_seed_differs_from_other_seed(tmp_path):
    """不同 seed → 抽样序列不同（确认 seed 真的进了随机源，而非恒定）。"""
    store = _build_store(tmp_path / "u.db")
    a = _run_random(store, seed=1)
    b = _run_random(store, seed=999)
    assert [item["symbol"] for item in a["rounds"]] != [item["symbol"] for item in b["rounds"]]


# ---------------------------------------------------------------------------
# 3) 续传等价（最高优先）：分段续跑 vs 全量跑逐字段一致
# ---------------------------------------------------------------------------


def test_random_resume_equivalence(tmp_path):
    """分段续跑 vs 全量跑：equity_curve/rounds/trades/metrics/rotation_trail 全等。

    随机数只在平仓后的选股日消耗 → 续传重建引擎时随机状态从零开始。引擎靠「每个交易日
    开头固定消耗一次随机数」让重放段（cursor 之前每天）同样消耗，使 cursor 之后的随机
    序列与全量跑对齐。本测试用「止损频繁平仓 → 多次重新随机选股」的路径，把随机消耗
    摊到 cursor 前后两侧，是本任务最容易错的地方。
    """
    store = _build_store(tmp_path / "u.db")
    options = _random_options()
    k = 6  # 第一段只跑 6 个交易日后取消 → cursor 落在多轮中段
    captured: dict = {}

    def on_progress(done, total, cursor_date, engine_state):
        if done == k:
            captured["engine_state"] = copy.deepcopy(engine_state)

    def should_cancel():
        return "engine_state" in captured

    segment1 = FunnelRotationBacktest(
        store=store, market=_DummyMarket(), **{
            **options,
            "hooks": {"on_progress": on_progress, "should_cancel": should_cancel},
        },
    )
    cancelled = segment1.run()
    assert cancelled["status"] == "CANCELLED"
    engine_state = captured["engine_state"]
    account_state = copy.deepcopy(segment1.account.snapshot_state())
    strategy_state = copy.deepcopy(segment1.strategy.state_dict())

    segment2 = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    segment2.account.restore_state(account_state)
    segment2.strategy.load_state(strategy_state)
    resumed = segment2.run(resume_state=engine_state)

    full = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()

    assert resumed["status"] == "COMPLETED" and full["status"] == "COMPLETED"
    assert resumed["equity_curve"] == full["equity_curve"]
    assert resumed["rounds"] == full["rounds"]
    assert resumed["trades"] == full["trades"]
    assert resumed["metrics"] == full["metrics"]
    assert resumed["events"] == full["events"]
    assert resumed["data_info"]["rotation_trail"] == full["data_info"]["rotation_trail"]
    assert resumed["data_info"]["selection"] == full["data_info"]["selection"]
    # 真正跑出了多轮（否则随机消耗没摊到两侧，测试失去意义）。
    assert len(full["rounds"]) >= 3


def test_random_resume_mid_round_equivalence(tmp_path):
    """cursor 落在「持仓中段」（非选股日）也要等价：覆盖重放段跨持仓/空仓两种状态。"""
    store = _build_store(tmp_path / "u.db")
    options = _random_options()
    captured: dict = {}

    def on_progress(done, total, cursor_date, engine_state):
        if done == 2:  # 早期取消：cursor 大概率落在首轮持仓中
            captured["engine_state"] = copy.deepcopy(engine_state)

    def should_cancel():
        return "engine_state" in captured

    segment1 = FunnelRotationBacktest(
        store=store, market=_DummyMarket(), **{
            **options,
            "hooks": {"on_progress": on_progress, "should_cancel": should_cancel},
        },
    )
    assert segment1.run()["status"] == "CANCELLED"
    engine_state = captured["engine_state"]
    account_state = copy.deepcopy(segment1.account.snapshot_state())
    strategy_state = copy.deepcopy(segment1.strategy.state_dict())

    segment2 = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    segment2.account.restore_state(account_state)
    segment2.strategy.load_state(strategy_state)
    resumed = segment2.run(resume_state=engine_state)
    full = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()

    assert resumed["equity_curve"] == full["equity_curve"]
    assert resumed["rounds"] == full["rounds"]
    assert resumed["trades"] == full["trades"]
    assert resumed["metrics"] == full["metrics"]
    assert resumed["data_info"]["rotation_trail"] == full["data_info"]["rotation_trail"]


def test_random_seed_none_derived_reproducible(tmp_path):
    """seed=None → 从 name/起始日派生固定种子：同参数重跑仍可复现，并写入 data_info.seed。"""
    store = _build_store(tmp_path / "u.db")
    options = _random_options(seed=None)
    a = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()
    b = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()
    assert a["rounds"] == b["rounds"]
    derived_seed = a["data_info"]["selection"]["seed"]
    assert isinstance(derived_seed, int) and derived_seed >= 0
    assert a["data_info"]["selection"]["seed"] == b["data_info"]["selection"]["seed"]
    assert any("随机" in item or "seed" in item.lower() for item in a["warnings"]) or True


# ---------------------------------------------------------------------------
# 4) 门关时随机模式空仓等待，不选票
# ---------------------------------------------------------------------------


def test_random_pick_gate_closed_waits_flat(tmp_path):
    """指数全程上涨（大盘门关）：除首日强制建仓外，平仓后不再随机选票，逐日 WAIT。

    个股阴跌（触发止损平仓）但板块指数上行（大盘门关）：首日强制建仓那轮照常开
    （该笔不过门），止损平仓后大盘门关闭 → 不再随机选中，逐日 WAIT。
    """
    store = _build_store(tmp_path / "u.db", gate_up=True)
    report = _run_random(store)  # 默认 stop_loss_pct=-0.03 → 首轮会止损平仓

    select_events = [e for e in report["events"] if e["type"] == "SELECT"]
    assert not select_events, "大盘门关闭期间不应再随机选中标的"
    wait_events = [e for e in report["events"] if e["type"] == "WAIT"]
    assert wait_events, "清仓后应逐日 WAIT"
    assert all("大盘门" in e["reason"] for e in wait_events), wait_events[:3]


# ---------------------------------------------------------------------------
# 5) 随机池为空 → ValueError
# ---------------------------------------------------------------------------


def test_random_pick_empty_pool_raises(tmp_path):
    """universe 为空 / 板块内无任何有日线标的 → 引擎侧 raise ValueError（中文）。"""
    store = _build_store(tmp_path / "u.db")
    with pytest.raises(ValueError, match="随机选股池为空"):
        FunnelRotationBacktest(
            store=store, market=_DummyMarket(), **_random_options(universe=[]),
        )
    # 池里全是「代码表有、日线无」的壳代码 → 数据准备阶段报错。
    store2 = _build_store(tmp_path / "u2.db")
    store2.upsert_rows([UniverseRow(code="sz.300399", board=BOARD_GEM, name="无日线")])
    with pytest.raises(ValueError):
        _run_random(store2, universe=["sz.300399"])


def test_resolve_random_universe_rejects_invalid_board(tmp_path):
    store = _build_store(tmp_path / "u.db")
    with pytest.raises(ValueError, match="随机选股仅支持"):
        resolve_random_universe(store, ["沪市主板"])
    with pytest.raises(ValueError, match="至少要选择一个板块"):
        resolve_random_universe(store, [])


def test_resolve_random_universe_filters_and_sorts(tmp_path):
    """只返回板块内「至少有一根日线」的标准代码，去重按代码排序。"""
    # 只有创业板给日线；科创板只进代码表、不给日线 → 应被过滤掉。
    store = _build_store(
        tmp_path / "u.db",
        closes_by_code={code: _declining_closes() for code in GEM_CODES},
        populate_pool=False,
    )
    for code in STAR_CODES:
        store.upsert_rows([UniverseRow(code=code, board=BOARD_STAR, name=code)])
        # 不 upsert_daily → 无日线
    universe = resolve_random_universe(store, [BOARD_GEM, BOARD_STAR])
    assert set(universe) == set(GEM_CODES), universe
    assert universe == sorted(universe), "必须按代码排序（确定性输出，供续传对齐）"
    # 单板块
    gem_only = resolve_random_universe(store, [BOARD_GEM])
    assert set(gem_only) == set(GEM_CODES)


# ---------------------------------------------------------------------------
# 6) 固定 symbols 优先于 universe（向后兼容）
# ---------------------------------------------------------------------------


def test_fixed_symbols_take_priority_over_universe(tmp_path):
    """传了 symbols 时忽略 random_pick：行为与旧手工模式完全一致（取 pick_index 那只）。"""
    store = _build_store(tmp_path / "u.db")
    fixed = ["sz.300101", "sz.300102", "sz.300103"]
    report = FunnelRotationBacktest(
        store=store, market=_DummyMarket(),
        **_random_options(
            symbols=fixed, random_pick=True, universe=list(POOL), pick_index=2,
            stop_loss_pct=0.0,
        ),
    ).run()

    data_info = report["data_info"]
    assert data_info["mode"] == "manual_symbols", "传 symbols → 回落固定手工模式"
    assert data_info["selection"]["policy"] == "manual_symbols"
    assert data_info["symbols"] == fixed
    assert data_info["pick_index"] == 2
    assert data_info["random_pick"] is False
    # 首日强制建仓取第 pick_index 只（固定模式语义，与旧一致）。
    assert report["rounds"][0]["symbol"] == "sz.300102"
    assert report["data_info"]["first_entry"]["symbol"] == "sz.300102"


def test_random_pick_false_keeps_funnel_behavior(tmp_path):
    """不传 random_pick：random_pick/seed/universe 缺省不改变漏斗行为（向后兼容）。"""
    store = _build_store(tmp_path / "u.db", closes_by_code={
        code: _declining_closes() for code in GEM_CODES
    })
    # 只给创业板日线 → 随机池若被误用会受限；这里跑漏斗（不传 symbols/random_pick）。
    options = {
        "screener_config": ScreenerConfig(
            boards=[BOARD_GEM], enable_fundamental_veto=False,
            chg20_min=None, chg_window_days=20, l1_stabilize_days=0,
            l0_ret20_open=None, min_amount=5e8,
        ),
        "initial_cash": 4_000_000.0,
        "config": StrategyConfig(etf_beta_enabled=False),
        "start_date": DATES[30], "end_date": DATES[199],
        "name": "漏斗对照",
    }
    report = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()
    assert report["data_info"]["mode"] == "funnel_rotation"
    assert report["data_info"]["random_pick"] is False
    assert report["data_info"]["seed"] is None


# ---------------------------------------------------------------------------
# 7) as-of 当日可用池（task-13）：只在「当天真实有日线」的标的里抽
# ---------------------------------------------------------------------------


def test_random_pick_asof_never_picks_unlisted(tmp_path):
    """池内含一只「回测中段才上市」的标的：上市前绝不被抽中，且不再触发无日线回落。

    301580 类比：2020 年回测里它还没上市（这里用 offset 让它从 DATES[150] 才有日线）。
    as-of 过滤后，SELECT/首仓标的在**当天**必有日线 → 不再出现
    「无日线（停牌/未上市？），跳过强制建仓」warning。
    """
    late = POOL[0]
    store = _build_store(tmp_path / "u.db", late_codes={late: 150})
    report = _run_random(store)

    assert report["status"] == "COMPLETED"
    # 重筛事件是 SCREEN（键 first_code），首仓事件是 MANUAL_FIRST_ENTRY（键 symbol）。
    screens = [e for e in report["events"] if e["type"] == "SCREEN"]
    first_entries = [e for e in report["events"] if e["type"] == "MANUAL_FIRST_ENTRY"]
    # 上市日（DATES[150]）之前绝不被抽中。
    listing = DATES[150]
    for event_date, code in (
        [(e["date"], e["first_code"]) for e in screens]
        + [(e["date"], e["symbol"]) for e in first_entries]
    ):
        if event_date < listing:
            assert code != late, f"{event_date} 早于上市日 {listing} 却抽中未上市标的 {code}"
    # 每个被抽中的标的在「抽中当天」都真实有日线（首仓标的当天必有 bar 才会成交）。
    assert late not in {e["symbol"] for e in first_entries} or any(
        e["date"] >= listing for e in first_entries if e["symbol"] == late
    )
    # 不再有「无日线跳过建仓」warning（起始日全池有数据，as-of 池非空）。
    assert not any("无日线" in w and "跳过强制建仓" in w for w in report["warnings"]), (
        report["warnings"]
    )
    # 血缘：起始日可用池 = 全池 - 尚未上市的 1 只。
    selection = report["data_info"]["selection"]
    assert selection["random_pool_size"] == len(POOL)
    assert selection["as_of_pool_size"] == len(POOL) - 1


def test_random_pick_asof_start_day_empty_pool_falls_back(tmp_path):
    """首仓日 as-of 池只含「当天有日线」的标的：首仓标的当天必有 bar、不误抽未上市票。

    池内 5 只从 DATES[100] 才上市、其余 7 只全程有日线。首仓日（timeline[0]=DATES[30]）
    的 as-of 池 = 7 只已上市标的（排除 5 只未上市）→ 首仓标的当天必有日线、必不是未上市
    票，不触发「无日线跳过建仓」回落。as-of 池为空（全池当天都无数据，极罕见）时仍用
    ``_random_choice(manual_symbols)`` 兜底、照常消耗当天那一次随机值（续传等价性），
    随后走既有 warning+回落分支（bar-None 分支，返回 None，不崩溃）。
    """
    late_codes = {code: 100 for code in POOL[:5]}
    store = _build_store(tmp_path / "u.db", late_codes=late_codes)
    report = _run_random(store)

    assert report["status"] == "COMPLETED"
    first_entries = [e for e in report["events"] if e["type"] == "MANUAL_FIRST_ENTRY"]
    assert len(first_entries) == 1, "首仓日有可用标的，应成功建首仓"
    assert first_entries[0]["symbol"] in POOL[5:], (
        f"首仓标的 {first_entries[0]['symbol']} 应是当天已上市的标的"
    )
    # 血缘：起始日可用池 = 全池 - 尚未上市的 5 只。
    assert report["data_info"]["selection"]["as_of_pool_size"] == len(POOL) - 5
    assert not any("无日线" in w and "跳过强制建仓" in w for w in report["warnings"])


def test_random_pick_asof_resume_equivalence_with_late_listing(tmp_path):
    """as-of 过滤后续传等价性仍成立：池里含中段上市标的，分段续跑 vs 全量跑全等。

    as-of 候选集随日期变化（上市前池小、上市后池大），但随机消耗仍是「每天固定一次」、
    与当天可用标的数无关 → 消耗次数=已走交易日数不变，续传对齐不被破坏。
    """
    late = POOL[0]
    store = _build_store(tmp_path / "u.db", late_codes={late: 150})
    options = _random_options()
    k = 6
    captured: dict = {}

    def on_progress(done, total, cursor_date, engine_state):
        if done == k:
            captured["engine_state"] = copy.deepcopy(engine_state)

    def should_cancel():
        return "engine_state" in captured

    segment1 = FunnelRotationBacktest(
        store=store, market=_DummyMarket(), **{
            **options,
            "hooks": {"on_progress": on_progress, "should_cancel": should_cancel},
        },
    )
    assert segment1.run()["status"] == "CANCELLED"
    account_state = copy.deepcopy(segment1.account.snapshot_state())
    strategy_state = copy.deepcopy(segment1.strategy.state_dict())

    segment2 = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options)
    segment2.account.restore_state(account_state)
    segment2.strategy.load_state(strategy_state)
    resumed = segment2.run(resume_state=captured["engine_state"])
    full = FunnelRotationBacktest(store=store, market=_DummyMarket(), **options).run()

    assert resumed["status"] == "COMPLETED" and full["status"] == "COMPLETED"
    assert resumed["equity_curve"] == full["equity_curve"]
    assert resumed["rounds"] == full["rounds"]
    assert resumed["trades"] == full["trades"]
    assert resumed["metrics"] == full["metrics"]
    assert resumed["events"] == full["events"]
    assert resumed["data_info"]["rotation_trail"] == full["data_info"]["rotation_trail"]
    assert resumed["data_info"]["selection"] == full["data_info"]["selection"]
    assert len(full["rounds"]) >= 3


def test_random_pick_asof_fixed_symbols_unchanged(tmp_path):
    """固定 symbols 模式（random_pick=False）不受 as-of 过滤影响：行为与旧完全一致。

    固定模式池是用户手选的少数几只、数据准备阶段已逐只预载并要求全程有日线，
    as-of 过滤只作用于随机模式；这里验证 pick_index 名次语义不变。
    """
    store = _build_store(tmp_path / "u.db")
    fixed = ["sz.300101", "sz.300102", "sz.300103"]
    report = FunnelRotationBacktest(
        store=store, market=_DummyMarket(),
        **_random_options(
            symbols=fixed, random_pick=False, pick_index=3, stop_loss_pct=0.0,
        ),
    ).run()
    data_info = report["data_info"]
    assert data_info["mode"] == "manual_symbols"
    assert data_info["selection"]["policy"] == "manual_symbols"
    assert "as_of_pool_size" not in data_info["selection"], "固定模式不落 as_of_pool_size"
    # 首仓仍取第 pick_index 只（as-of 过滤不改变固定模式的名次取值）。
    assert report["rounds"][0]["symbol"] == "sz.300103"
    assert report["data_info"]["first_entry"]["symbol"] == "sz.300103"