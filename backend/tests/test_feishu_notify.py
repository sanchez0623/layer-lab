# -*- coding: utf-8 -*-
"""飞书群机器人通知：签名算法、卡片构造、配置契约与模拟盘成交接线。

守住四件事：

1. **签名算法**与官方文档一致（``timestamp + "\\n" + 密钥`` 作 HMAC-SHA256 key，
   对空字符串签名再 Base64），并带官方示例同源的黄金向量；
2. **降级**：网络异常 / 飞书错误码只返回结构化失败，绝不抛到撮合主流程；
3. **配置契约**：``GET /api/feishu`` 脱敏、``PUT`` 校验 webhook 格式、签名密钥可存可清；
4. **接线**：模拟盘一笔买入/卖出成交各推一条卡片，``notify=False``（/advance 回放）不推。
"""

import json

import pytest
import requests
from fastapi.testclient import TestClient

import app.notifier as notifier_module
from app.domain import Fill, Order
from app.main import create_app
from app.notifier import FeishuNotifier, build_card, gen_sign, mask_secret, mask_webhook
from app.storage import SQLiteStorage

WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/67c46046-ad52-448d-a889-98fd7a083fdc"
SECRET = "7kV6jiVpZto8q3mcw5Jugc"


@pytest.fixture
def storage(tmp_path) -> SQLiteStorage:
    """每个用例独立的临时库（SQLiteStorage 每次调用新开连接，不能用 :memory:）。"""
    return SQLiteStorage(tmp_path / "feishu.db")


def _fill(**overrides) -> Fill:
    base = dict(
        id="F00000001", order_id="O00000001", symbol="sz.000001", side="BUY",
        quantity=1000, price=10.23, amount=10230.0, commission=5.0, stamp_tax=0.0,
        transfer_fee=0.0, total_fee=6.5, slippage=1.0,
        timestamp="2026-11-12T10:00:00", purpose="PERMANENT", cash_flow=-10236.5,
    )
    base.update(overrides)
    return Fill(**base)


def _account():
    from app.broker import BrokerAccount

    return BrokerAccount(initial_cash=4_000_000)


def _order(**overrides) -> Order:
    base = dict(
        id="O00000001", symbol="sz.000001", side="BUY", order_type="MARKET",
        quantity=1000, remaining=1000, limit_price=None, purpose="PERMANENT",
        execution_mode="NEXT_BAR", reason="模拟手工单",
        created_at="2026-11-12T09:55:00",
    )
    base.update(overrides)
    return Order(**base)


def _ok_response(**overrides):
    """飞书成功响应桩；code/msg 可用 overrides 改成错误码场景。"""

    class _Response:
        ok = True
        status_code = 200

        def __init__(self):
            self._body = {"code": 0, "msg": "success"}
            self._body.update(overrides)

        def json(self):
            return self._body

    return _Response()


def _capture(monkeypatch):
    """把 requests.post 换成收集器，返回 (已发列表, 每次一个 _ok_response)。"""
    posted: list[dict] = []

    def fake_post(url, json=None, timeout=None):
        posted.append({"url": url, "json": json, "timeout": timeout})
        return _ok_response()

    monkeypatch.setattr(notifier_module.requests, "post", fake_post)
    return posted


# -- 签名算法 ------------------------------------------------------------


def test_gen_sign_matches_official_vector():
    """官方示例同源的黄金向量：timestamp=1599360473 / secret=test-secret。"""
    assert gen_sign(1599360473, "test-secret") == "wSds2BzzFIIGf/WrhUO+NI1q/9j+FRJd3JNHKAq0NZY="


def test_gen_sign_depends_on_timestamp_and_secret():
    base = gen_sign(1_700_000_000, SECRET)
    assert base != gen_sign(1_700_000_001, SECRET)
    assert base != gen_sign(1_700_000_000, "别的密钥")


def test_signed_payload_puts_timestamp_and_sign_outside(storage):
    notifier = FeishuNotifier(storage, default_sign_secret=SECRET)
    payload = notifier._signed_payload({"msg_type": "text", "content": {"text": "hi"}})
    assert payload["msg_type"] == "text"
    assert payload["content"] == {"text": "hi"}
    assert payload["timestamp"].isdigit()
    assert payload["sign"] == gen_sign(payload["timestamp"], SECRET)


def test_signed_payload_without_secret_is_plain(storage):
    payload = FeishuNotifier(storage)._signed_payload({"msg_type": "text"})
    assert "timestamp" not in payload and "sign" not in payload


# -- 卡片构造 --------------------------------------------------------------


def test_build_card_buy_and_sell_headers():
    buy = build_card("📈 模拟盘买入", "green", [("标的", "`sz.000001`")], "原因")
    sell = build_card("📉 模拟盘卖出", "red", [("标的", "`sz.000001`")], "原因")
    assert buy["msg_type"] == "interactive"
    assert buy["card"]["header"]["template"] == "green"
    assert sell["card"]["header"]["template"] == "red"
    fields = buy["card"]["elements"][0]["fields"]
    assert fields[0]["is_short"] is True
    assert "sz.000001" in fields[0]["text"]["content"]
    # 信号原因单独成块（长文本不挤在 fields 里）。
    note_blocks = [item for item in buy["card"]["elements"] if item.get("tag") == "div" and "text" in item]
    assert any("原因" in item["text"]["content"] for item in note_blocks)


def test_mask_webhook_and_secret():
    assert mask_webhook("") == ""
    masked = mask_webhook(WEBHOOK)
    assert masked.startswith("https://open.feishu.cn/open-apis/bot/v2/hook/67c460")
    assert "3fdc" in masked
    assert "ad52-448d" not in masked
    assert mask_secret(SECRET) == "7kV6…Jugc"
    assert mask_secret("短") == "***"


# -- 配置与降级 ------------------------------------------------------------


def test_save_validates_webhook_format(storage):
    notifier = FeishuNotifier(storage)
    with pytest.raises(ValueError):
        notifier.save({"webhook_url": "https://example.com/bot"})
    assert notifier.save({"webhook_url": WEBHOOK, "sign_secret": SECRET})["signed"] is True


def test_status_masks_and_partial_update_clears_secret(storage):
    notifier = FeishuNotifier(storage)
    notifier.save({"webhook_url": WEBHOOK, "sign_secret": SECRET, "enabled": True})
    status = notifier.status()
    assert status["webhook_url"] != WEBHOOK
    assert status["sign_secret"] != SECRET
    assert status["enabled"] is True and status["signed"] is True
    # 局部更新：只给 enabled，地址/密钥保持。
    notifier.save({"enabled": False})
    assert notifier.status()["webhook_url"] != ""
    assert notifier.sign_secret() == SECRET
    # 空串清空签名密钥（= 机器人未开启签名校验）。
    notifier.save({"sign_secret": ""})
    assert notifier.sign_secret() == "" and notifier.status()["signed"] is False


def test_disabled_notifier_posts_nothing(storage, monkeypatch):
    posted = _capture(monkeypatch)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK)
    notifier.save({"enabled": False})
    assert notifier.notify_fills(_account(), [_fill()]) == []
    assert posted == []


def test_notify_fills_skips_replay(storage, monkeypatch):
    posted = _capture(monkeypatch)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK)
    assert notifier.notify_fills(_account(), [_fill()], notify=False) == []
    assert posted == []


def test_notify_orders_skips_replay(storage, monkeypatch):
    """/advance 数据集回放同样不推信号卡片（notify=False）。"""
    posted = _capture(monkeypatch)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK)
    assert notifier.notify_orders(_account(), [_order()], notify=False) == []
    assert posted == []


def test_signal_card_sell_is_orange_and_carries_reason(storage, monkeypatch):
    """卖出信号卡片：橙头 + 拟卖出 + 信号原因 + 待撮合说明。"""
    posted = _capture(monkeypatch)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK, default_sign_secret=SECRET)
    notifier.notify_signal(_account(), _order(side="SELL", quantity=500), "T+1尾盘截止平T")
    payload = posted[0]["json"]
    assert payload["card"]["header"]["template"] == "orange"
    card_text = json.dumps(payload["card"], ensure_ascii=False)
    assert "拟卖出" in card_text
    assert "T+1尾盘截止平T" in card_text
    assert "待撮合" in card_text


def test_network_failure_degrades_to_structured_result(storage, monkeypatch):
    def boom(*args, **kwargs):
        raise requests.RequestException("connection reset")

    monkeypatch.setattr(notifier_module.requests, "post", boom)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK)
    result = notifier.notify_fill(_account(), _fill())
    assert result["ok"] is False
    assert "请求失败" in result["error"]


def test_feishu_error_code_is_reported(storage, monkeypatch):
    """签名不对时飞书返回 code=19021，必须能被上层看见（不至于静默丢通知）。"""
    monkeypatch.setattr(
        notifier_module.requests, "post",
        lambda *a, **k: _ok_response(code=19021, msg="sign match fail or timestamp is not within one hour"),
    )
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK)
    result = notifier.send_text("测试")
    assert result["ok"] is False
    assert result["code"] == 19021
    assert "sign match fail" in result["error"]


# -- API 契约 --------------------------------------------------------------


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.delenv(notifier_module.ENV_WEBHOOK_KEY, raising=False)
    monkeypatch.delenv(notifier_module.ENV_SIGN_SECRET_KEY, raising=False)
    return create_app()


@pytest.fixture
def client(application):
    return TestClient(application)


def test_feishu_endpoints_default_contract(client):
    body = client.get("/api/feishu").json()
    assert body["configured"] is False
    assert body["signed"] is False
    assert body["source"] == "none"
    assert body["webhook_url"] == ""


def test_feishu_put_rejects_bad_url(client):
    response = client.put("/api/feishu", json={"webhook_url": "https://not-feishu.example.com/hook/1"})
    assert response.status_code == 400
    assert client.get("/api/feishu").json()["configured"] is False


def test_feishu_put_and_test_message(client, monkeypatch):
    assert client.put(
        "/api/feishu", json={"webhook_url": WEBHOOK, "sign_secret": SECRET, "enabled": True},
    ).status_code == 200
    assert client.get("/api/feishu").json()["signed"] is True

    posted = _capture(monkeypatch)
    assert client.post("/api/feishu/test").json()["ok"] is True
    assert len(posted) == 1
    assert posted[0]["url"] == WEBHOOK
    assert posted[0]["timeout"] == notifier_module.HTTP_TIMEOUT
    payload = posted[0]["json"]
    assert payload["msg_type"] == "interactive"
    assert payload["timestamp"].isdigit() and payload["sign"] == gen_sign(payload["timestamp"], SECRET)


# -- 模拟盘成交接线 ---------------------------------------------------------


def test_paper_fill_pushes_signal_then_fill_cards(client, monkeypatch):
    """挂单即推「拟买入」信号卡片；下一根K线成交推「已成交」确认卡片；无新动作不再推。"""
    account = client.post(
        "/api/paper/accounts", json={"name": "飞书通知", "initial_cash": 4_000_000},
    ).json()
    assert client.put(
        "/api/feishu", json={"webhook_url": WEBHOOK, "sign_secret": SECRET},
    ).status_code == 200

    posted = _capture(monkeypatch)
    order = client.post(
        f"/api/paper/accounts/{account['id']}/orders",
        json={"symbol": "000001", "side": "BUY", "quantity": 1000},
    )
    assert order.status_code == 200, order.text
    # 1) 信号卡片：挂单即发「拟买入」（turquoise 头 + 待撮合说明）。
    assert len(posted) == 1
    signal = posted[0]["json"]
    assert signal["msg_type"] == "interactive"
    assert signal["timestamp"] and signal["sign"]
    signal_text = json.dumps(signal["card"], ensure_ascii=False)
    assert "拟买入" in signal_text
    assert "待撮合" in signal_text
    assert signal["card"]["header"]["template"] == "turquoise"
    assert "sz.000001" in signal_text

    tick = client.post(
        f"/api/paper/accounts/{account['id']}/ticks",
        json={
            "symbol": "000001", "timestamp": "2026-11-12T10:00:00",
            "open": 10.2, "high": 10.3, "low": 10.1, "close": 10.23,
            "volume": 1_000_000, "amount": 10_230_000,
        },
    )
    assert tick.status_code == 200, tick.text
    # 2) 成交确认卡片：下一根K线成交后再推「已成交」（绿头）。
    assert len(posted) == 2
    fill = posted[1]["json"]
    assert fill["card"]["header"]["template"] == "green"
    fill_text = json.dumps(fill["card"], ensure_ascii=False)
    assert "模拟盘买入" in fill_text
    assert "sz.000001" in fill_text

    # 3) 再一根K线：无新委托、无新成交 → 不再推送。
    client.post(
        f"/api/paper/accounts/{account['id']}/ticks",
        json={
            "symbol": "000001", "timestamp": "2026-11-12T10:05:00",
            "open": 10.23, "high": 10.25, "low": 10.2, "close": 10.24,
            "volume": 1_000_000, "amount": 10_240_000,
        },
    )
    assert len(posted) == 2


def test_sell_card_carries_realized_pnl(storage, monkeypatch):
    """卖出卡片带「已实现盈亏」与信号原因；买入卡片不带该字段（对买入没有意义）。"""
    posted = _capture(monkeypatch)
    notifier = FeishuNotifier(storage, default_webhook=WEBHOOK, default_sign_secret=SECRET)
    sell = _fill(
        side="SELL", purpose="T", quantity=500, price=11.0, amount=5500.0,
        realized_pnl=1234.5, timestamp="2026-11-13T14:50:00",
    )
    notifier.notify_fill(_account(), sell, "T+1尾盘截止平T")
    card_text = json.dumps(posted[0]["json"]["card"], ensure_ascii=False)
    assert "模拟盘卖出" in card_text
    assert "已实现盈亏" in card_text and "1,234.50" in card_text
    assert "T+1尾盘截止平T" in card_text
    assert posted[0]["json"]["card"]["header"]["template"] == "red"

    posted.clear()
    notifier.notify_fill(_account(), _fill())
    assert "已实现盈亏" not in json.dumps(posted[0]["json"]["card"], ensure_ascii=False)