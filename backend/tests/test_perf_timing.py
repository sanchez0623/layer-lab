"""回测耗时计时工具测试。

覆盖：单次记录、累计聚合（count/total/max/mean）、多线程合并正确、
阈值裁剪（低于阈值不进 slow_samples）、ring buffer 封顶（保留最慢 N 条）、
drain 结果可 json.dumps、record 块内补充 detail。
"""

from __future__ import annotations

import json
import threading

from app.perf_timing import (
    DEFAULT_SLOW_THRESHOLD_SECONDS,
    MAX_SLOW_SAMPLES,
    PerfTimingsCollector,
    _OpStats,
)


# ------------------------------------------------------------ 单次记录 --

def test_record_single_counts_one():
    c = PerfTimingsCollector()
    with c.record("prepare_data"):
        pass
    out = c.drain()
    assert "prepare_data" in out
    assert out["prepare_data"]["count"] == 1
    assert out["prepare_data"]["total_seconds"] >= 0.0
    assert out["prepare_data"]["max_seconds"] >= 0.0


def test_record_returns_elapsed_positive():
    import time

    c = PerfTimingsCollector()
    with c.record("op"):
        time.sleep(0.01)
    out = c.drain()
    # 睡了 10ms，累计耗时应明显大于 0。
    assert out["op"]["total_seconds"] >= 0.005


# ---------------------------------------------------------- 累计聚合 --

def test_accumulate_count_total_max_mean():
    import time

    c = PerfTimingsCollector()
    for _ in range(4):
        with c.record("op"):
            time.sleep(0.005)
    out = c.drain()["op"]
    assert out["count"] == 4
    assert out["total_seconds"] > 0.0
    assert out["max_seconds"] > 0.0
    assert out["total_seconds"] >= out["max_seconds"]
    # mean == total / count
    assert abs(out["mean_seconds"] - out["total_seconds"] / 4) < 1e-12


def test_mean_zero_when_empty():
    c = PerfTimingsCollector()
    # 没 record 任何东西，drain 为空 dict。
    assert c.drain() == {}


# -------------------------------------------------------- 多线程合并 --

def test_multithread_merge_counts_and_total():
    c = PerfTimingsCollector()
    threads = 8
    per_thread = 50

    def worker():
        for _ in range(per_thread):
            with c.record("screen_daily", threshold=0.0):
                pass

    ts = [threading.Thread(target=worker) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    out = c.drain()["screen_daily"]
    assert out["count"] == threads * per_thread
    assert out["total_seconds"] > 0.0
    # count 一致 => mean = total / count
    assert abs(out["mean_seconds"] - out["total_seconds"] / out["count"]) < 1e-12


def test_multithread_merge_multiple_ops():
    c = PerfTimingsCollector()

    def worker(idx: int):
        for _ in range(10):
            with c.record(f"op_{idx}", threshold=0.0):
                pass

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    out = c.drain()
    assert set(out.keys()) == {"op_0", "op_1", "op_2", "op_3"}
    for i in range(4):
        assert out[f"op_{i}"]["count"] == 10


# ---------------------------------------------------------- 阈值裁剪 --

def test_below_threshold_not_in_slow_samples():
    import time

    c = PerfTimingsCollector()
    # 用远高于实际耗时的阈值：聚合仍累计，但不进 slow_samples。
    with c.record("fast_op", threshold=1000.0):
        time.sleep(0.001)
    out = c.drain()["fast_op"]
    assert out["count"] == 1
    assert out["slow_samples"] == []


def test_above_threshold_enters_slow_samples():
    import time

    c = PerfTimingsCollector()
    with c.record("slow_op", threshold=0.0):
        time.sleep(0.001)
    out = c.drain()["slow_op"]
    assert out["count"] == 1
    assert len(out["slow_samples"]) == 1
    assert out["slow_samples"][0]["seconds"] >= 0.0


def test_default_threshold_used_when_none():
    import time

    c = PerfTimingsCollector()
    # 不传 threshold 用默认 5s；极短耗时不该进慢样本。
    with c.record("default_op"):
        time.sleep(0.001)
    out = c.drain()["default_op"]
    assert out["count"] == 1
    assert out["slow_samples"] == []
    assert DEFAULT_SLOW_THRESHOLD_SECONDS == 5.0


def test_threshold_override_lowers_barrier():
    import time

    c = PerfTimingsCollector()
    # 同样 ~1ms 的耗时：默认阈值不进慢样本，传 0.0 进。
    with c.record("a"):
        time.sleep(0.001)
    with c.record("b", threshold=0.0):
        time.sleep(0.001)
    assert c.drain()["a"]["slow_samples"] == []
    assert len(c.drain()["b"]["slow_samples"]) == 1


# ------------------------------------------------- ring buffer 封顶 --

def test_ring_buffer_keeps_slowest_n():
    stats = _OpStats()
    # 记 1..25 秒（阈值 0，全部视为慢样本），封顶后应保留最慢 20 条。
    for sec in range(1, 26):
        stats.accumulate(float(sec), threshold=0.0)
    slow = stats.slow_samples
    assert len(slow) == MAX_SLOW_SAMPLES == 20
    seconds = [s.seconds for s in slow]
    # 保留 6..25，降序。
    assert seconds == [float(x) for x in range(25, 5, -1)]


def test_ring_buffer_full_faster_sample_dropped():
    stats = _OpStats()
    for sec in range(10, 30):  # 20 条：10..29
        stats.accumulate(float(sec), threshold=0.0)
    assert len(stats.slow_samples) == 20
    # 再来一条更快的（5s，慢于保留集中最慢的 10s），应被丢弃。
    stats.accumulate(5.0, threshold=0.0)
    seconds = [s.seconds for s in stats.slow_samples]
    assert len(seconds) == 20
    assert 5.0 not in seconds
    assert min(seconds) == 10.0


def test_ring_buffer_full_slower_sample_replaces_fastest():
    stats = _OpStats()
    for sec in range(10, 30):  # 20 条：10..29
        stats.accumulate(float(sec), threshold=0.0)
    # 再来一条更慢的 100s，应挤掉当前最快的 10s。
    stats.accumulate(100.0, threshold=0.0)
    seconds = [s.seconds for s in stats.slow_samples]
    assert len(seconds) == 20
    assert 10.0 not in seconds
    assert 100.0 in seconds
    assert max(seconds) == 100.0


def test_drain_merges_slow_samples_capped():
    c = PerfTimingsCollector()
    # 跨线程各记 15 条慢样本（阈值 0），合并后取整体最慢 20 条。
    def worker(offset: float):
        for i in range(15):
            with c.record("op", threshold=0.0):
                # 直接用 _OpStats 造可控耗时不方便，这里靠真实耗时的随机性即可；
                # 关键是合并后封顶 20。
                pass

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    out = c.drain()["op"]
    assert out["count"] == 30
    assert len(out["slow_samples"]) <= MAX_SLOW_SAMPLES


# ---------------------------------------------------- JSON 可序列化 --

def test_drain_result_json_serializable():
    import time

    c = PerfTimingsCollector()
    with c.record("prepare_data") as h:
        h.detail = {"rows": 1234}
    with c.record("screen_daily", threshold=0.0) as h:
        h.detail = {"date": "2026-01-05", "codes": ["600000", "000001"]}
        time.sleep(0.001)

    out = c.drain()
    # 可直接 json.dumps（detail 为 str/int/list/dict 等基础类型）。
    payload = json.dumps(out, ensure_ascii=False)
    assert isinstance(payload, str)
    back = json.loads(payload)
    assert back["prepare_data"]["count"] == 1
    assert back["screen_daily"]["slow_samples"][0]["detail"]["date"] == "2026-01-05"


# --------------------------------------------------- 块内补充 detail --

def test_detail_set_inside_block():
    import time

    c = PerfTimingsCollector()
    with c.record("screen_daily", threshold=0.0) as h:
        time.sleep(0.001)
        h.detail = {"date": "2026-01-05"}
    slow = c.drain()["screen_daily"]["slow_samples"]
    assert len(slow) == 1
    assert slow[0]["detail"] == {"date": "2026-01-05"}


def test_detail_initial_overridden_by_block():
    import time

    c = PerfTimingsCollector()
    with c.record("op", threshold=0.0, detail={"init": True}) as h:
        time.sleep(0.001)
        h.detail = {"from_block": True}
    slow = c.drain()["op"]["slow_samples"]
    assert slow[0]["detail"] == {"from_block": True}


def test_detail_none_when_not_set():
    import time

    c = PerfTimingsCollector()
    with c.record("op", threshold=0.0):
        time.sleep(0.001)
        # 不设置 h.detail
    slow = c.drain()["op"]["slow_samples"]
    assert slow[0]["detail"] is None


def test_detail_recorded_even_on_exception():
    c = PerfTimingsCollector()
    try:
        with c.record("op", threshold=0.0) as h:
            h.detail = {"boom": True}
            raise RuntimeError("fail")
    except RuntimeError:
        pass
    out = c.drain()["op"]
    # 块内抛异常也应在 finally 里记录本次耗时。
    assert out["count"] == 1
    assert out["slow_samples"][0]["detail"] == {"boom": True}


# ------------------------------------------------------ drain 排序 --

def test_drain_sorted_by_total_desc():
    import time

    c = PerfTimingsCollector()
    with c.record("small"):
        time.sleep(0.001)
    with c.record("big"):
        time.sleep(0.03)
    out = c.drain()
    ops = list(out.keys())
    assert ops.index("big") < ops.index("small")