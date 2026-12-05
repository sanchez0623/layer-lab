"""回测耗时日志（backtest_perf_logs）存储层回归测试。

覆盖：
- save_perf_logs 后 list_perf_logs 读回一致（聚合字段 + 慢样本 JSON 反序列化）；
- delete_backtest 级联清耗时日志；
- delete_backtests 批量级联清耗时日志；
- delete_job 级联清耗时日志。
"""
import json

from app.storage import SQLiteStorage


def make_timings():
    """构造一段 drain() 风格的耗时聚合（单位：秒）。"""
    return {
        "prepare_data": {
            "count": 3, "total_seconds": 1.2, "max_seconds": 0.6,
            "slow_samples": [{"seconds": 0.6, "detail": {"date": "2025-01-05"}}],
        },
        "screen_daily": {
            "count": 250, "total_seconds": 30.0, "max_seconds": 2.1,
            "slow_samples": [
                {"seconds": 2.1, "detail": {"date": "2025-02-10", "code": "000001.SZ"}},
                {"seconds": 1.4, "detail": {"date": "2025-03-11", "code": "600519.SH"}},
            ],
        },
        "load_bars": {
            "count": 0, "total_seconds": 0.0, "max_seconds": 0.0,
            "slow_samples": [],
        },
    }


def test_save_then_list_round_trip(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    written = storage.save_perf_logs("bt1", make_timings())
    # count/total 全 0 的 load_bars 被跳过
    assert written == 2

    logs = storage.list_perf_logs("bt1")
    assert [log["operation"] for log in logs] == ["screen_daily", "prepare_data"]  # total_ms 降序

    screen = logs[0]
    assert screen["count"] == 250
    assert screen["total_ms"] == 30000.0
    assert screen["max_ms"] == 2100.0
    assert screen["slow_samples"][0]["detail"]["code"] == "000001.SZ"

    prepare = logs[1]
    assert prepare["count"] == 3
    assert prepare["total_ms"] == 1200.0
    assert prepare["slow_samples"][0]["detail"]["date"] == "2025-01-05"

    # 慢样本在库中以 JSON 文本存储
    with storage._connect() as connection:
        raw = connection.execute(
            "SELECT slow_samples FROM backtest_perf_logs WHERE backtest_id=? AND operation=?",
            ("bt1", "prepare_data"),
        ).fetchone()
    assert isinstance(json.loads(raw["slow_samples"]), list)


def test_save_perf_logs_is_replace(tmp_path):
    """同一 (backtest_id, operation) 重复写入覆盖旧行，不产生重复。"""
    storage = SQLiteStorage(tmp_path / "t.db")
    storage.save_perf_logs("bt1", make_timings())
    timings = make_timings()
    timings["screen_daily"]["total_seconds"] = 9.0
    storage.save_perf_logs("bt1", timings)

    logs = storage.list_perf_logs("bt1")
    assert len(logs) == 2
    screen = next(log for log in logs if log["operation"] == "screen_daily")
    assert screen["total_ms"] == 9000.0


def test_delete_backtest_cascades_perf_logs(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    storage.save_backtest({"id": "bt1", "name": "n", "status": "done",
                           "created_at": "2025-01-01T00:00:00"})
    storage.save_perf_logs("bt1", make_timings())
    assert storage.list_perf_logs("bt1")

    assert storage.delete_backtest("bt1") is True
    assert storage.list_perf_logs("bt1") == []


def test_delete_backtests_batch_cascades_perf_logs(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    for bid in ("bt1", "bt2"):
        storage.save_perf_logs(bid, make_timings())
    storage.save_perf_logs("bt3", make_timings())  # 不在删除批次内，应保留

    deleted = storage.delete_backtests(["bt1", "bt2"])
    assert deleted == 0  # 没落 backtests 行，rowcount=0，但 perf_logs 仍要清
    assert storage.list_perf_logs("bt1") == []
    assert storage.list_perf_logs("bt2") == []
    assert len(storage.list_perf_logs("bt3")) == 2


def test_delete_job_cascades_perf_logs(tmp_path):
    storage = SQLiteStorage(tmp_path / "t.db")
    storage.save_perf_logs("job1", make_timings())
    assert storage.list_perf_logs("job1")

    storage.delete_job("job1")
    assert storage.list_perf_logs("job1") == []
