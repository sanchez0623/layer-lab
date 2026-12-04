"""多账户回测进程级并行（LAYERLAB_BACKTEST_PROCESS_POOL 开关）。

覆盖：
- 开关语义：默认关（0/off/未设置 → 线程路径），auto/正整数 → 进程数，单账户 → 0；
- 进程路径的调度管道：每账户一个子进程（注入替身 runner，脱离真实引擎/数据源），
  progress 经 Pipe 回传更新作业进度 + 落检查点，done 汇总报告，cancel 在交易日边界
  停止并保留可续传检查点。

说明：真实子进程入口（app.backtest_process.run_engine_child）重建 store/market/quan，
只应作用于 quan parquet 只读源（main.build_backtest_execution 已按 provider 门控）；
UniverseStore 是 sqlite + WAL，Windows 上多子进程并发初始化会锁死，故此处用替身 runner
验证调度管道，真实引擎与数据源的集成由主链路门控 + 本地 manual 验证覆盖。
"""

from __future__ import annotations

import time

from app.backtest_jobs import BacktestJobManager, Execution
from app.backtest_process import process_workers
from app.storage import SQLiteStorage

from test_backtest_jobs import wait_for_terminal


def test_process_workers_switch(monkeypatch):
    """默认关；auto/正整数 → 进程数；单账户或 off → 0（线程路径）。"""
    monkeypatch.delenv("LAYERLAB_BACKTEST_PROCESS_POOL", raising=False)
    assert process_workers(5) == 0                       # 默认：服务器安全，线程路径
    monkeypatch.setenv("LAYERLAB_BACKTEST_PROCESS_POOL", "auto")
    assert process_workers(5) >= 2                        # 多账户：按核数开
    monkeypatch.setenv("LAYERLAB_BACKTEST_PROCESS_POOL", "2")
    assert process_workers(5) == 2
    assert process_workers(1) == 0                        # 单账户：无并行收益，退回线程
    monkeypatch.setenv("LAYERLAB_BACKTEST_PROCESS_POOL", "off")
    assert process_workers(5) == 0


def _fake_child(spec, conn, cancel_event):
    """替身子进程入口（模块级、可被 spawn 引用）：发一次进度，等取消或自然结束。"""
    try:
        conn.send(("progress", 1, 4, "2025-01-02",
                   {"cursor_index": 0}, {"cash": 1.0}, {"armed": False}))
        if cancel_event.wait(3.0):                       # 被取消 → CANCELLED 报告
            conn.send(("done", {"status": "CANCELLED", "metrics": {},
                                "data_info": {}, "rounds": []}))
        else:                                            # 未被取消 → 正常完成
            conn.send(("done", {"status": "COMPLETED", "metrics": {
                "total_return": 0.05, "final_equity": 4_000_000.0,
            }, "data_info": {}, "rounds": []}))
    except Exception:                                    # noqa: BLE001
        try:
            conn.send(("error", "fake child boom"))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _process_builder(saved, runner=_fake_child):
    """模拟 main.build_backtest_execution 的进程分支：出可 pickle 的子进程规格。"""

    def builder(params, hooks, resume_state, checkpoint):
        accounts = params["accounts"]
        process_specs = [{"account": account, "index": index}
                         for index, account in enumerate(accounts)]

        def on_complete(reports):
            for index, (report, account) in enumerate(zip(reports, accounts)):
                report["id"] = f"r{index}"
                report["name"] = account["name"]
                saved.append(report)

        return Execution([], on_complete, process_specs=process_specs, runner=runner)

    return builder


def test_process_mode_plumbing_completes(tmp_path):
    """2 个替身子进程各发进度并完成 → 2 份报告、作业 COMPLETED、检查点清空。"""
    storage = SQLiteStorage(tmp_path / "jobs.db")
    saved: list[dict] = []
    manager = BacktestJobManager(storage, _process_builder(saved))
    accounts = [{"name": "账户A", "initial_cash": 4_000_000.0},
                {"name": "账户B", "initial_cash": 5_000_000.0}]
    job_id = manager.submit({"name": "多账户(进程)", "accounts": accounts}, "多账户(进程)")["job_id"]

    job = wait_for_terminal(manager, storage, job_id, timeout=30)
    assert job["status"] == "COMPLETED", job
    assert len(saved) == 2                                # 每个账户一份独立报告
    assert [r["name"] for r in saved] == ["账户A", "账户B"]
    assert [r["id"] for r in saved] == ["r0", "r1"]
    assert storage.get_checkpoint(job_id) is None         # 完成后清检查点


def test_process_mode_plumbing_cancel(tmp_path):
    """取消：子进程在交易日边界停下 → CANCELLED，不触发 on_complete，检查点保留可续传。"""
    storage = SQLiteStorage(tmp_path / "cancel.db")
    saved: list[dict] = []
    manager = BacktestJobManager(storage, _process_builder(saved))
    accounts = [{"name": "账户A", "initial_cash": 4_000_000.0},
                {"name": "账户B", "initial_cash": 5_000_000.0}]
    job_id = manager.submit({"name": "多账户(进程)", "accounts": accounts}, "多账户(进程)")["job_id"]

    # 等子进程发出第一次进度（此时已写检查点、正阻塞在 cancel_event.wait）。
    deadline = time.time() + 15
    while time.time() < deadline:
        if storage.get_checkpoint(job_id) is not None:
            break
        time.sleep(0.05)
    assert storage.get_checkpoint(job_id) is not None, "子进程应已写检查点"

    result = manager.cancel(job_id)
    assert result["cancelled"] is True
    job = wait_for_terminal(manager, storage, job_id, timeout=30)
    assert job["status"] == "CANCELLED", job
    assert saved == []                                    # 取消不触发 on_complete
    # 检查点保留（多账户打包格式），供 resume 续传
    checkpoint = storage.get_checkpoint(job_id)
    assert checkpoint is not None and checkpoint["engine_state"].get("_multi") is True
    assert len(checkpoint["engine_state"]["states"]) == 2
