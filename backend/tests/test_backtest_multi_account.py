"""多账户并行回测：一个作业驱动 N 个账户引擎（1–5 个），逐账户一份独立报告。

覆盖：
- 引擎层：两个真实漏斗引擎（400 万/第 1 名、500 万/第 2 名）经 BacktestJobManager 并发跑完，
  各出一份报告、名次记录在轨迹与轮次里；
- HTTP 层：POST /api/backtests/jobs 带 ``accounts`` 时作业行留批次摘要（``result``），
  两份报告各按自己的 id 可取。

复用 test_backtest_funnel 的假 UniverseStore 夹具（不联网、不打 baostock）。
"""

from __future__ import annotations

import time

from app.backtest import FunnelRotationBacktest, ScreenCache
from app.backtest_jobs import BacktestJobManager, Execution
from app.domain import StrategyConfig
from app.screener import ScreenerConfig
from app.storage import SQLiteStorage
from app.universe import BOARD_GEM

from test_backtest_funnel import _DummyMarket, _build_store
from test_backtest_jobs import wait_for_terminal

ACCOUNTS = [
    {"name": "账户A", "initial_cash": 4_000_000.0, "pick_index": 1},
    {"name": "账户B", "initial_cash": 5_000_000.0, "pick_index": 2},
]


def _screener_config() -> ScreenerConfig:
    return ScreenerConfig(
        boards=[BOARD_GEM], enable_fundamental_veto=False,
        chg20_min=None, chg_window_days=20, l1_stabilize_days=0,
        l0_ret20_open=None, min_amount=5e8,
    )


def _builder(store, saved):
    """按 params["accounts"] 逐账户建真实漏斗引擎的工厂（模拟 main.build_backtest_execution）。"""

    def builder(params, hooks, resume_state, checkpoint):
        accounts = params["accounts"]
        engines = [
            FunnelRotationBacktest(
                store=store, market=_DummyMarket(), screener_config=_screener_config(),
                initial_cash=account["initial_cash"], config=StrategyConfig(),
                start_date="2025-08-20", end_date="2025-12-31",
                name=account["name"], pick_index=account["pick_index"],
            )
            for account in accounts
        ]

        def on_complete(reports):
            for index, (report, account) in enumerate(zip(reports, accounts)):
                report["id"] = f"r{index}"
                report["name"] = account["name"]
                saved.append(report)

        return Execution(engines, on_complete)

    return builder


def test_multi_account_job_produces_one_report_per_account(tmp_path):
    """两个账户（400 万/第 1 名、500 万/第 2 名）同作业并发跑完，各出一份独立报告。"""
    store = _build_store(tmp_path / "u.db")
    storage = SQLiteStorage(tmp_path / "jobs.db")
    saved: list[dict] = []
    manager = BacktestJobManager(storage, _builder(store, saved))

    job_id = manager.submit(
        {"name": "多账户回测", "initial_cash": 4_000_000.0, "accounts": ACCOUNTS},
        "多账户回测",
    )["job_id"]
    job = wait_for_terminal(manager, storage, job_id)
    assert job["status"] == "COMPLETED", job

    assert len(saved) == 2, "每个账户一份独立报告"
    first, second = saved
    # 账户级设置生效：各自初始资金与名称
    assert first["metrics"]["initial_cash"] == 4_000_000.0
    assert second["metrics"]["initial_cash"] == 5_000_000.0
    assert first["name"] == "账户A" and second["name"] == "账户B"
    # 报告 id 互不相同（多账户不共用 job_id）
    assert first["id"] == "r0" and second["id"] == "r1"
    assert storage.get_checkpoint(job_id) is None      # 完成后清检查点

    # 名次：账户A 取第 1 深（300101），账户B 取第 2 深（300102）
    first_trail = first["data_info"]["rotation_trail"]
    second_trail = second["data_info"]["rotation_trail"]
    assert first_trail and second_trail, "两个账户都应选出标的"
    assert first_trail[0]["symbol"] == "sz.300101"
    assert second_trail[0]["symbol"] == "sz.300102"
    # 每轮记录并展示实际选出的名次（超出范围时回退第一名，pick_index 保留请求值）
    assert first_trail[0]["pick_rank"] == 1
    assert second_trail[0]["pick_rank"] == 2
    assert first_trail[0]["pick_index"] == 1
    assert second_trail[0]["pick_index"] == 2
    assert all(item["pick_rank"] for item in first_trail + second_trail)
    # 轮次快照同样带名次，历史轮次可回看
    assert first["rounds"][0]["pick_rank"] == 1
    assert second["rounds"][0]["pick_rank"] == 2


def test_backtest_job_api_batch_summary(tmp_path, monkeypatch):
    """HTTP 契约：带 accounts 提交 → 202 → 作业行 result 落批次摘要，两份报告各自可取。"""
    import pytest
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    application = create_app()
    client = TestClient(application)

    class _StubAccount:
        def snapshot_state(self) -> dict:
            return {"cash": 1.0}

        def restore_state(self, state) -> None:
            self.state = state

    class _StubStrategy:
        def state_dict(self) -> dict:
            return {"armed": False}

        def load_state(self, state) -> None:
            self.state = state

    class _StubEngine:
        def __init__(self, index: int) -> None:
            self.index = index
            self.account = _StubAccount()
            self.strategy = _StubStrategy()
            self.hooks: dict = {}

        def run(self, resume_state=None) -> dict:
            self.hooks["on_progress"](1, 2, "2025-01-02", {"cursor_index": 0})
            return {
                "status": "COMPLETED", "metrics": {}, "trades": [], "orders": [],
                "equity_curve": [], "rounds": [], "events": [], "warnings": [],
                "data_info": {}, "config": {}, "name": f"账户{self.index}",
                "created_at": "2026-01-01T00:00:00",
            }

    saved: list[dict] = []

    def fake_builder(params, hooks, resume_state, checkpoint):
        engines = [_StubEngine(index) for index in range(len(params["accounts"]))]
        report_storage = application.state.storage

        def on_complete(reports):
            accounts = params["accounts"]
            for index, report in enumerate(reports):
                report["id"] = f"r{index}"
                report["metrics"] = {"initial_cash": 1.0, "total_return": 0.0}
                report_storage.save_backtest(report)      # 多账户：逐份落库，各按自己 id 取
                saved.append(report)
            # 与 main.build_backtest_execution 的多账户分支同形：批次摘要落作业行
            return {
                "batch": True, "name": params.get("name"),
                "accounts": [
                    {"id": f"r{index}", "index": index, "name": account["name"],
                     "initial_cash": account["initial_cash"],
                     "pick_index": account["pick_index"], "status": "COMPLETED"}
                    for index, account in enumerate(accounts)
                ],
            }

        return Execution(engines, on_complete)

    application.state.backtest_jobs._builder = fake_builder

    payload = {
        "mode": "funnel", "name": "多账户任务", "initial_cash": 4_000_000,
        "screener": {"boards": ["创业板"]}, "config": {},
        "accounts": [
            {"name": "账户A", "initial_cash": 4_000_000, "pick_index": 1},
            {"name": "", "initial_cash": 5_000_000, "pick_index": 2},   # 空名→补默认
        ],
    }
    submitted = client.post("/api/backtests/jobs", json=payload)
    assert submitted.status_code == 202, submitted.text
    job_id = submitted.json()["job_id"]

    deadline = time.time() + 10
    job = None
    while time.time() < deadline:
        job = client.get(f"/api/backtests/jobs/{job_id}").json()
        if job["status"] in {"COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"}:
            break
        time.sleep(0.05)
    assert job is not None and job["status"] == "COMPLETED", job

    # 作业行留批次摘要：逐账户报告 id + 名次 + 初始资金
    summary = job["result"]
    assert summary["batch"] is True and len(summary["accounts"]) == 2
    assert [row["id"] for row in summary["accounts"]] == ["r0", "r1"]
    assert [row["name"] for row in summary["accounts"]] == ["账户A", "账户2"]
    assert [row["pick_index"] for row in summary["accounts"]] == [1, 2]

    # 两份报告各按自己的 id 可取
    for row in summary["accounts"]:
        report = client.get(f"/api/backtests/{row['id']}")
        assert report.status_code == 200
        assert report.json()["status"] == "COMPLETED"


def test_backtest_job_api_rejects_bad_account_rank():
    """pick_index 缺省 1；非法名次（0/负数）被 pydantic 挡在门外（422）。"""
    import pytest
    from fastapi.testclient import TestClient

    from app.main import BacktestAccountRequest

    assert BacktestAccountRequest().pick_index == 1
    assert BacktestAccountRequest().initial_cash == 4_000_000.0
    with pytest.raises(ValueError):
        BacktestAccountRequest(pick_index=0)


def test_screen_cache_deduplicates_per_day_across_engines(tmp_path, monkeypatch):
    """同一作业里多个引擎共享 ScreenCache：每个交易日 run_screener 只真正算一次。

    直接跑两个真实漏斗引擎（共享 store + cache），统计 run_screener 的 as_of 调用序列：
    全局无重复 → 选股成本从 N× 降到 1×（多账户并行的核心优化）。
    """
    import app.backtest as backtest_mod

    store = _build_store(tmp_path / "u.db")
    called: list[str] = []
    real_run_screener = backtest_mod.run_screener

    def counted(*args, **kwargs):
        called.append(kwargs.get("as_of"))
        return real_run_screener(*args, **kwargs)

    monkeypatch.setattr(backtest_mod, "run_screener", counted)

    cache = ScreenCache()
    engines = [
        FunnelRotationBacktest(
            store=store, market=_DummyMarket(), screener_config=_screener_config(),
            initial_cash=account["initial_cash"], config=StrategyConfig(),
            start_date="2025-08-20", end_date="2025-12-31",
            name=account["name"], pick_index=account["pick_index"],
            screen_cache=cache,
        )
        for account in ACCOUNTS
    ]
    for engine in engines:
        engine.hooks = {"on_progress": lambda *args: None, "should_cancel": lambda: False}
        engine.run()

    assert len(called) > 0, "两个引擎都应跑过选股"
    assert len(set(called)) == len(called), "同一交易日选股只算一次（共享缓存生效）"
    assert len(cache) == len(set(called))