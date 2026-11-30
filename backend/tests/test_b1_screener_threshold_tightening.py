"""B1 选股阈值收紧单测：5 个参数的收紧机制（显式 opt-in 传入）+ 可被 config 覆盖。

说明：为向后兼容，这 5 个字段的默认值已回退到旧行为
（chg20_min=None / chg_window_days=20 / l1_stabilize_days=0 / l0_ret20_open=None / min_amount=5e8）。
因此收紧**机制**的测试一律显式传入收紧值（opt-in），不依赖默认值；纯断言默认值的测试
改为断言回退后的（向后兼容）默认。

收紧项（显式传入的定稿收紧值）：
1. chg20_min = -0.25        L1 超跌带下限（排除已自由落体的追高标的）
2. chg_window_days = 63     Chg20D 回看窗口 20→63（更长趋势窗口）
3. l1_stabilize_days = 3    L1 企稳天数门槛 0→3
4. l0_ret20_open = -0.03    L0 开门阈值 0→-3%（大盘需更深弱势才开门）
5. min_amount = 8e8         L3 当日成交额下限 5亿→8亿

合成 70 根日线，不依赖网络。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.domain import Bar
from app.screener import ScreenerConfig, run_screener
from app.universe import BOARD_GEM, BOARD_INDEX, UniverseRow, UniverseStore

START = datetime(2025, 1, 1)
N = 70  # 70 根 ≥ 64（chg_window_days=63 需 64 根）
HIGH0 = 130.0  # 首根抬高 52 周高，保证回撤 ≥ 30%


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _bars(code, closes, *, amounts=None):
    bars = []
    previous = None
    for i, close in enumerate(closes):
        high = HIGH0 if i == 0 else close * 1.01
        bars.append(Bar(
            timestamp=START + timedelta(days=i), symbol=code,
            open=close, high=high, low=close * 0.99, close=close,
            volume=1e6, amount=(amounts[i] if amounts else 10e8),
            timeframe="daily", turnover_rate=0.05,
            prev_close=previous if previous is not None else close,
        ))
        previous = close
    return bars


def _add(store, code, closes, *, name="优选", amount=10e8):
    store.upsert_rows([UniverseRow(code=code, board=BOARD_GEM, name=name)])
    store.upsert_daily(code, _bars(code, closes, amounts=[amount] * len(closes)))


def _open_index(store, closes):
    store.upsert_index(BOARD_INDEX[BOARD_GEM], _bars(BOARD_INDEX[BOARD_GEM], closes))


def cfg(**overrides) -> ScreenerConfig:
    base = {"enable_fundamental_veto": False, "boards": [BOARD_GEM]}
    base.update(overrides)
    return ScreenerConfig(**base)


# 形态构造：bars[-64]（idx6）都在 flat=100 段，故 63 日 chg20d = last/100 - 1。


def _bounced_closes():
    """深跌到 80 后反弹到 84 → 63日 chg20d=-16%（甜区），且有企稳（close>前3日低）。"""
    c = [100.0] * N
    for i in range(40, 53):
        c[i] = 100 - 20 * (i - 40) / 12
    for i in range(53, 64):
        c[i] = 80.0
    for i in range(64, 70):
        c[i] = 80 + 4 * (i - 64) / 5
    return [round(x, 4) for x in c]


def _deep_closes():
    """深跌到 48 后小幅反弹到 50 → 63日 chg20d=-50%（自由落体，被 chg20_min 剔除）。"""
    c = [100.0] * N
    for i in range(40, 60):
        c[i] = 100 - 52 * (i - 40) / 20
    for i in range(60, 66):
        c[i] = 48.0
    for i in range(66, 70):
        c[i] = 48 + 2 * (i - 66) / 3
    return [round(x, 4) for x in c]


def _final_drop_closes():
    """平台 88 后尾盘急杀到 82 → 甜区 chg20d=-18%，但 close≤前3日低（无企稳）。"""
    c = [100.0] * N
    for i in range(40, 53):
        c[i] = 100 - 12 * (i - 40) / 12
    for i in range(53, 69):
        c[i] = 88.0
    c[69] = 82.0
    return [round(x, 4) for x in c]


def _window_closes():
    """前段缓跌、末 20 根几乎走平 → 63日深跌(-16%)但 20日仅 -5%。"""
    c = [100.0] * N
    for i in range(40, 53):
        c[i] = 100 - 15 * (i - 40) / 12
    for i in range(53, 70):
        c[i] = 85.0
    c[69] = 84.0
    return [round(x, 4) for x in c]


def _codes(result):
    return [item.code for item in result.pool]


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------


def test_b1_defaults_are_backward_compatible():
    """默认值已回退到旧行为（向后兼容）：收紧一律显式 opt-in，不依赖默认。"""
    d = ScreenerConfig().to_dict()
    assert d["chg20_min"] is None
    assert d["chg_window_days"] == 20
    assert d["l1_stabilize_days"] == 0
    assert d["l0_ret20_open"] is None
    assert d["min_amount"] == 5e8


def test_b1_fields_overridable_via_from_dict():
    parsed = ScreenerConfig.from_dict({
        "chg20_min": None, "chg_window_days": 20, "l1_stabilize_days": 0,
        "l0_ret20_open": None, "min_amount": 5e8,
    })
    assert parsed.chg20_min is None
    assert parsed.chg_window_days == 20
    assert parsed.l1_stabilize_days == 0
    assert parsed.l0_ret20_open is None
    assert parsed.min_amount == 5e8


def test_b1_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        ScreenerConfig(chg20_min=0.1)      # 须在 [-1,0)
    with pytest.raises(ValueError):
        ScreenerConfig(chg20_min=-1.5)     # 须在 [-1,0)
    with pytest.raises(ValueError):
        ScreenerConfig(chg_window_days=1)  # 至少 2


# ---------------------------------------------------------------------------
# 各参数：默认收紧生效 + 可覆盖
# ---------------------------------------------------------------------------


# B1 收紧值显式 opt-in（默认已回退到旧行为，不再依赖默认）。
TIGHTENED = dict(
    chg20_min=-0.25, chg_window_days=63, l1_stabilize_days=3,
    l0_ret20_open=-0.03, min_amount=8e8,
)


def test_happy_path_selected_under_all_new_defaults(tmp_path):
    """甜区 + 企稳 + 流动性充足 + 大盘弱势 → 显式传入全套 B1 收紧值仍入选（收紧不过度）。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])  # ret20=-10% < -3% → 开门
    _add(store, "sz.300001", _bounced_closes())  # chg20d=-16%，甜区，已反弹
    result = run_screener(store, None, cfg(**TIGHTENED))
    assert _codes(result) == ["sz.300001"]
    assert result.first.chg20d == pytest.approx(84 / 100 - 1, abs=1e-6)


# 形态构造均按 chg_window_days=63 设计（下方各机制测试显式传该窗口）。

def test_chg20_min_excludes_free_fall_by_default(tmp_path):
    """显式设 chg20_min=-0.25（63日窗口）：深跌自由落体被剔除；覆盖 None 后入选。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])
    _add(store, "sz.300001", _deep_closes())
    assert run_screener(store, None, cfg(chg20_min=-0.25, chg_window_days=63)).pool == []  # 设下限：剔除
    kept = run_screener(store, None, cfg(chg20_min=None, chg_window_days=63))  # 覆盖关闭下限
    assert _codes(kept) == ["sz.300001"]
    assert kept.first.chg20d == pytest.approx(-0.5, abs=1e-6)  # 63日 chg20d=-50%（自由落体）


def test_chg20_min_keeps_sweet_spot(tmp_path):
    """显式设 chg20_min=-0.25（63日窗口）：甜区 chg20d 落在 (-0.25,-0.15) → 保留。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])
    _add(store, "sz.300001", _bounced_closes())
    assert _codes(run_screener(store, None, cfg(chg20_min=-0.25, chg_window_days=63))) == ["sz.300001"]


def test_chg_window_days_63_vs_20(tmp_path):
    """chg_window_days=63：63日深跌/20日走平的标的默认入选；覆盖 20 日窗口后剔除。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])
    _add(store, "sz.300001", _window_closes())
    base = dict(chg20_min=None, l1_stabilize_days=0)  # 隔离窗口变量
    assert _codes(run_screener(store, None, cfg(chg_window_days=63, **base))) == ["sz.300001"]
    assert run_screener(store, None, cfg(chg_window_days=20, **base)).pool == []


def test_l1_stabilize_days_3_blocks_non_stabilized(tmp_path):
    """显式设 l1_stabilize_days=3（63日窗口）：仍在下杀（尾盘破前3日低）的标的被剔除；覆盖 0 后入选。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])
    _add(store, "sz.300001", _final_drop_closes())
    base = dict(chg_window_days=63, chg20_min=None)  # 隔离企稳变量（窗口按形态设计固定 63）
    assert run_screener(store, None, cfg(l1_stabilize_days=3, **base)).pool == []   # 设 3：剔除
    assert _codes(run_screener(store, None, cfg(l1_stabilize_days=0, **base))) == ["sz.300001"]


def test_l0_ret20_open_minus3_closes_mild_gate(tmp_path):
    """显式设 l0_ret20_open=-0.03：指数 ret20=-1%（未跌够 3%）关门；覆盖 None 后开门。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [99.0])  # ret20=-1%：落在 (-3%,0)
    _add(store, "sz.300001", _bounced_closes())
    base = dict(chg_window_days=63, chg20_min=None, l1_stabilize_days=0)  # 隔离 L0 门变量
    closed = run_screener(store, None, cfg(l0_ret20_open=-0.03, **base))  # 设阈值：关门
    assert closed.gate["open"] is False
    assert closed.pool == []
    opened = run_screener(store, None, cfg(l0_ret20_open=None, **base))  # 覆盖回 <0 开门
    assert opened.gate["open"] is True
    assert _codes(opened) == ["sz.300001"]


def test_min_amount_8e8_blocks_thin_turnover(tmp_path):
    """显式设 min_amount=8亿：当日成交额 6亿 被 L3 否决；覆盖 5亿 后入选。"""
    store = UniverseStore(tmp_path / "u.db")
    _open_index(store, [100.0] * 20 + [90.0])
    _add(store, "sz.300001", _bounced_closes(), amount=6e8)
    base = dict(chg_window_days=63, chg20_min=None, l1_stabilize_days=0)  # 隔离流动性变量
    assert run_screener(store, None, cfg(min_amount=8e8, **base)).pool == []    # 设 8亿：否决
    assert _codes(run_screener(store, None, cfg(min_amount=5e8, **base))) == ["sz.300001"]