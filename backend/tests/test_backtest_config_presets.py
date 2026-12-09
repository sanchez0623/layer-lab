"""回测配置预设（GET/POST/PUT/PATCH/DELETE /api/backtest/config-presets）测试。

覆盖：写入严格校验（未知策略键 / 非法费率 / 非法板块 / 名称长度）、读取宽松归一
（旧字段丢弃不炸）、重名与条数上限 409、从报告快照带入（含旧别名/未知键）、
预设不随报告删除而消失、旧库自动建表。

设计要点：
- 预设只存「策略参数 + 费率 + 选股阈值」，不存 initial_cash / 日期 / 账户 / 实验名；
- config 里的 6 个费率键在写入时剥离到 fees（界面口径「万分之」）；
- screener 一律强制 enable_fundamental_veto=False（与回测请求同口径）。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.domain import FeeConfig, StrategyConfig
from app.main import build_strategy_config, create_app
from app.storage import SQLiteStorage


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "test.db"))
    return TestClient(create_app())


def _preset_payload(name: str = "趋势低吸", **overrides) -> dict:
    payload = {
        "name": name,
        "config": {
            "enable_t": False,
            "etf_beta_enabled": False,
            "max_holding_days": 30,
            # 前端整份表单回传时 config 里可能混着费率键：写入时应被剥离到 fees。
            "commission_rate": 0.9,
        },
        "fees": {"commission_rate": 0.4, "min_commission": 3},
        "screener": {
            "boards": ["科创板"],
            "chg20_max": -0.12,
            # 即使前端传 True，后端也必须强制 False（回测请求同口径）。
            "enable_fundamental_veto": True,
        },
    }
    payload.update(overrides)
    return payload


def _seed_report(storage, report_id: str = "report-legacy-01", config: dict | None = None) -> str:
    """直接落一份回测报告（payload 只需 backtests 表的摘要列 + config）。"""
    storage.save_backtest({
        "id": report_id,
        "name": "来源报告",
        "status": "COMPLETED",
        "created_at": "2026-01-01T00:00:00",
        "config": config if config is not None else {},
    })
    return report_id


# ---------------------------------------------------------------------------
# 1) 新建：归一 + 持久化
# ---------------------------------------------------------------------------


def test_create_preset_normalizes_and_persists(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.post("/api/backtest/config-presets", json=_preset_payload())
    assert response.status_code == 201, response.text
    item = response.json()

    # config：已剥离 6 个费率键，且是 StrategyConfig 全量字段（不是只有入参三键）。
    for fee_field in ("commission_rate", "min_commission", "stamp_tax_rate",
                      "handling_fee_rate", "regulatory_fee_rate", "transfer_fee_rate"):
        assert fee_field not in item["config"]
    assert "installment_amounts" in item["config"]
    assert item["config"]["enable_t"] is False
    assert item["config"]["max_holding_days"] == 30
    # fees 独立存放，保留界面「万分之」口径与预设自身值（不受全局费率影响）。
    assert item["fees"]["commission_rate"] == pytest.approx(0.4)
    assert item["fees"]["min_commission"] == pytest.approx(3)
    # screener 强制 veto=False，其余字段透传。
    assert item["screener"]["boards"] == ["科创板"]
    assert item["screener"]["chg20_max"] == pytest.approx(-0.12)
    assert item["screener"]["enable_fundamental_veto"] is False
    assert item["source_report_id"] is None
    assert item["schema_version"] == 1
    assert item["created_at"] and item["updated_at"]
    assert item["id"]

    # 重新建 app（等价刷新/重启）后仍能读到同一条。
    restarted = _client(tmp_path, monkeypatch)
    listed = restarted.get("/api/backtest/config-presets").json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == item["id"]
    assert listed["items"][0]["config"] == item["config"]


# ---------------------------------------------------------------------------
# 2) 列表信封与排序
# ---------------------------------------------------------------------------


def test_list_presets_envelope_and_order(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    empty = client.get("/api/backtest/config-presets").json()
    assert empty == {"items": [], "total": 0, "max_presets": 50}

    assert client.post("/api/backtest/config-presets",
                       json=_preset_payload("先建的")).status_code == 201
    assert client.post("/api/backtest/config-presets",
                       json=_preset_payload("后建的")).status_code == 201
    body = client.get("/api/backtest/config-presets").json()
    assert body["total"] == 2
    # updated_at DESC：同一秒创建时用 rowid DESC 兜底，后建的在前。
    assert [item["name"] for item in body["items"]] == ["后建的", "先建的"]


# ---------------------------------------------------------------------------
# 3) 重名（COLLATE NOCASE）
# ---------------------------------------------------------------------------


def test_create_preset_duplicate_name_409(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.post("/api/backtest/config-presets",
                       json=_preset_payload("Alpha")).status_code == 201
    conflict = client.post("/api/backtest/config-presets", json=_preset_payload("alpha"))
    assert conflict.status_code == 409
    assert "已存在" in conflict.json()["detail"]
    assert client.get("/api/backtest/config-presets").json()["total"] == 1


# ---------------------------------------------------------------------------
# 4) 非法载荷：配置/费率/板块 400，名称长度 422
# ---------------------------------------------------------------------------


def test_create_preset_rejects_invalid_payload(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    # 未知策略字段 → StrategyConfig.from_dict 严格校验 → 400
    unknown_config = client.post("/api/backtest/config-presets", json=_preset_payload(
        config={"not_a_strategy_field": 1},
    ))
    assert unknown_config.status_code == 400

    # 已知字段但非法枚举值 → __post_init__ 抛 ValueError → 400
    bad_enum = client.post("/api/backtest/config-presets", json=_preset_payload(
        config={"installment_scale_mode": "bogus"},
    ))
    assert bad_enum.status_code == 400

    # 费率越界 → 400
    bad_fees = client.post("/api/backtest/config-presets", json=_preset_payload(
        fees={"commission_rate": 99999},
    ))
    assert bad_fees.status_code == 400

    # 非法板块 → 400
    bad_screener = client.post("/api/backtest/config-presets", json=_preset_payload(
        screener={"boards": ["主板"]},
    ))
    assert bad_screener.status_code == 400

    # 名称：空 / 超 120 字 → 422（Pydantic 长度约束）
    assert client.post("/api/backtest/config-presets",
                       json=_preset_payload("")).status_code == 422
    assert client.post("/api/backtest/config-presets",
                       json=_preset_payload("名" * 121)).status_code == 422

    # 全部失败后不落任何预设
    assert client.get("/api/backtest/config-presets").json()["total"] == 0


# ---------------------------------------------------------------------------
# 5) 条数上限 50
# ---------------------------------------------------------------------------


def test_create_preset_caps_at_50(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    for index in range(50):
        created = client.post("/api/backtest/config-presets", json=_preset_payload(f"预设{index}"))
        assert created.status_code == 201, created.text
    over = client.post("/api/backtest/config-presets", json=_preset_payload("第51个"))
    assert over.status_code == 409
    assert "上限" in over.json()["detail"]
    assert client.get("/api/backtest/config-presets").json()["total"] == 50


# ---------------------------------------------------------------------------
# 6) PUT 整套覆盖
# ---------------------------------------------------------------------------


def test_update_preset_full_replace(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/api/backtest/config-presets", json=_preset_payload()).json()

    updated = client.put(
        f"/api/backtest/config-presets/{created['id']}",
        json={
            "name": "改过的配置",
            "config": {"enable_t": True, "max_holding_days": None},
            "fees": {"commission_rate": 1.2},
            "screener": {"boards": ["创业板"], "chg20_max": -0.2},
        },
    )
    assert updated.status_code == 200, updated.text
    item = updated.json()
    assert item["name"] == "改过的配置"
    assert item["config"]["enable_t"] is True
    assert item["config"]["max_holding_days"] is None
    assert item["fees"]["commission_rate"] == pytest.approx(1.2)
    assert item["screener"]["boards"] == ["创业板"]
    # created_at 不变，updated_at 变新（同秒更新也保证严格前进）。
    assert item["created_at"] == created["created_at"]
    assert item["updated_at"] != created["updated_at"]
    assert item["updated_at"] > created["updated_at"]

    restarted = _client(tmp_path, monkeypatch)
    reread = restarted.get(f"/api/backtest/config-presets/{created['id']}").json()
    assert reread["name"] == "改过的配置"
    assert reread["config"]["enable_t"] is True


# ---------------------------------------------------------------------------
# 7) 不存在 → 404
# ---------------------------------------------------------------------------


def test_update_preset_missing_404(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    payload = {"name": "任意", "config": {}, "fees": {}, "screener": {}}
    assert client.put("/api/backtest/config-presets/nope", json=payload).status_code == 404
    assert client.get("/api/backtest/config-presets/nope").status_code == 404
    assert client.delete("/api/backtest/config-presets/nope").status_code == 404
    assert client.patch("/api/backtest/config-presets/nope", json={"name": "x"}).status_code == 404


# ---------------------------------------------------------------------------
# 8) PATCH 改名
# ---------------------------------------------------------------------------


def test_rename_preset(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    first = client.post("/api/backtest/config-presets", json=_preset_payload("配置A")).json()
    second = client.post("/api/backtest/config-presets", json=_preset_payload("配置B")).json()

    renamed = client.patch(f"/api/backtest/config-presets/{first['id']}", json={"name": "配置A2"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "配置A2"

    # 改成别人的名字 → 409
    conflict = client.patch(f"/api/backtest/config-presets/{first['id']}", json={"name": "配置b"})
    assert conflict.status_code == 409
    # 空名 → 422；不存在 → 404
    assert client.patch(f"/api/backtest/config-presets/{first['id']}",
                        json={"name": ""}).status_code == 422
    assert client.patch("/api/backtest/config-presets/nope",
                        json={"name": "x"}).status_code == 404
    # 改名不改动配置内容
    reread = client.get(f"/api/backtest/config-presets/{first['id']}").json()
    assert reread["config"] == first["config"]
    assert client.get(f"/api/backtest/config-presets/{second['id']}").json()["name"] == "配置B"


# ---------------------------------------------------------------------------
# 9) 删除
# ---------------------------------------------------------------------------


def test_delete_preset(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/api/backtest/config-presets", json=_preset_payload()).json()

    deleted = client.delete(f"/api/backtest/config-presets/{created['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": created["id"]}
    assert client.get(f"/api/backtest/config-presets/{created['id']}").status_code == 404
    assert client.delete(f"/api/backtest/config-presets/{created['id']}").status_code == 404


# ---------------------------------------------------------------------------
# 10) 从报告创建预设
# ---------------------------------------------------------------------------


def test_create_preset_from_report_success(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    storage = client.app.state.storage
    report_config = {
        **StrategyConfig().to_dict(),
        "enable_t": False,
        "initial_cash": 2_000_000.0,
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "screener": {"boards": ["创业板"], "chg20_max": -0.18},
    }
    report_id = _seed_report(storage, "report-abcdef123456", report_config)

    response = client.post("/api/backtest/config-presets/from-report",
                           json={"report_id": report_id})
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["source_report_id"] == report_id
    assert item["name"] == "基于report-a"  # id[:8] = "report-a"
    # 一次实验字段不进 preset
    for excluded in ("initial_cash", "start_date", "end_date", "screener"):
        assert excluded not in item["config"]
    assert item["config"]["enable_t"] is False
    # 费率由 StrategyConfig（小数）换回界面万元口径：默认 0.00005 → 0.5
    assert item["fees"]["commission_rate"] == pytest.approx(0.5)
    assert item["screener"]["boards"] == ["创业板"]
    assert item["screener"]["enable_fundamental_veto"] is False


# ---------------------------------------------------------------------------
# 11) 从报告创建：报告不存在 404 / 报告无配置快照 400
# ---------------------------------------------------------------------------


def test_create_preset_from_report_missing_404(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.post("/api/backtest/config-presets/from-report",
                       json={"report_id": "does-not-exist"}).status_code == 404


def test_create_preset_from_report_without_config_400(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    storage = client.app.state.storage
    report_id = _seed_report(storage, "report-no-config", {})
    response = client.post("/api/backtest/config-presets/from-report",
                           json={"report_id": report_id})
    assert response.status_code == 400
    assert "配置快照" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 12) 从报告带入容忍旧快照：废弃键别名归一、未知键丢弃、缺字段取默认
# ---------------------------------------------------------------------------


def test_from_report_tolerates_legacy_snapshot(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    storage = client.app.state.storage
    report_id = _seed_report(storage, "report-legacy-alias", {
        "t_target_spread": 0.02,   # 废弃键 → t_target_net_spread
        "foo": 1,                  # 未知键 → 丢弃
        "enable_t": False,
    })
    response = client.post("/api/backtest/config-presets/from-report",
                           json={"report_id": report_id, "name": "旧报告别名"})
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["name"] == "旧报告别名"
    assert item["config"]["t_target_net_spread"] == pytest.approx(0.02)
    assert "t_target_spread" not in item["config"]
    assert "foo" not in item["config"]
    assert item["config"]["enable_t"] is False
    # 缺失字段取默认值（全量字段存在）
    assert len(item["config"]["installment_amounts"]) == 16
    assert item["config"]["etf_position_pct"] == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# 13) 读取容忍已删除/未来字段
# ---------------------------------------------------------------------------


def test_preset_read_tolerates_removed_field(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    storage = client.app.state.storage
    created = client.post("/api/backtest/config-presets", json=_preset_payload()).json()

    # 模拟「升级后字段被删/新增」：直接往库里塞未知键。
    stored = storage.get_backtest_config_preset(created["id"])
    storage.update_backtest_config_preset(created["id"], {
        **stored,
        "config": {**stored["config"], "future_config_field": 1},
        "screener": {
            **stored["screener"], "future_screener_field": True,
        },
    })

    read = client.get(f"/api/backtest/config-presets/{created['id']}")
    assert read.status_code == 200, read.text
    item = read.json()
    assert "future_config_field" not in item["config"]
    assert "future_screener_field" not in item["screener"]
    # 列表同样不因未来字段 500。
    listed = client.get("/api/backtest/config-presets")
    assert listed.status_code == 200 and listed.json()["total"] == 1


# ---------------------------------------------------------------------------
# 14) 预设校验口径与回测一致：可用同一合并函数等价重建 StrategyConfig
# ---------------------------------------------------------------------------


def test_preset_validation_matches_backtest_caliber(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    item = client.post("/api/backtest/config-presets", json=_preset_payload()).json()

    rebuilt = build_strategy_config(FeeConfig(), item["fees"], item["config"])
    assert isinstance(rebuilt, StrategyConfig)
    assert rebuilt.enable_t is False
    assert rebuilt.max_holding_days == 30
    # 预设自身费率生效（而非系统默认 0.5 万分之）。
    assert rebuilt.commission_rate == pytest.approx(0.4 / 10_000)
    # rebuild 全量字段与预设 config 一致（除被剥离的费率键）。
    rebuilt_dict = {
        key: value for key, value in rebuilt.to_dict().items()
        if key not in FeeConfig().to_dict()
    }
    assert rebuilt_dict == item["config"]


# ---------------------------------------------------------------------------
# 15) 从报告创建后删报告，预设仍在（无外键级联）
# ---------------------------------------------------------------------------


def test_from_report_preset_survives_report_delete(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    storage = client.app.state.storage
    report_id = _seed_report(storage, "report-will-delete", {
        **StrategyConfig().to_dict(), "initial_cash": 1_000_000.0,
    })
    created = client.post("/api/backtest/config-presets/from-report",
                          json={"report_id": report_id}).json()

    assert client.delete(f"/api/backtests/{report_id}").status_code == 200
    assert storage.get_backtest(report_id) is None
    read = client.get(f"/api/backtest/config-presets/{created['id']}")
    assert read.status_code == 200
    assert read.json()["source_report_id"] == report_id


# ---------------------------------------------------------------------------
# 16) 旧库（只有 app_settings）自动补建 presets 表
# ---------------------------------------------------------------------------


def test_initialize_creates_preset_table_on_existing_db(tmp_path):
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO app_settings(key,value,updated_at) VALUES('k','v','2026-01-01T00:00:00')"
    )
    connection.commit()
    connection.close()

    storage = SQLiteStorage(db_path)
    assert storage.count_backtest_config_presets() == 0
    # 表已建好，可直接写入（不抛 no such table）。
    storage.save_backtest_config_preset({
        "id": "p1", "name": "旧库预设",
        "config": {}, "fees": {}, "screener": {},
        "source_report_id": None, "schema_version": 1,
        "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00",
    })
    assert storage.count_backtest_config_presets() == 1
    # 旧数据仍在（建表不重建库）
    assert storage.get_setting("k") == "v"
