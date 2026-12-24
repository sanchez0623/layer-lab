# -*- coding: utf-8 -*-
"""飞书自定义机器人（群 Webhook）通知：模拟盘每笔买卖成交推送一条卡片。

对接口径来自官方文档《自定义机器人使用指南》：
https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot

- **签名校验**：机器人开启「签名校验」时，每次发送都要在请求体里带 ``timestamp``
  （秒级时间戳字符串，与当前时间差不超过 1 小时）和 ``sign``——把
  ``timestamp + "\\n" + 密钥`` 当作 HMAC-SHA256 的 key，对**空字符串**求签名，
  再 Base64 编码。校验不通过飞书返回 ``code=19021``。
- **消息卡片**：``msg_type=interactive``，买入绿头 / 卖出红头，正文含标的、方向、
  数量、价格、金额、费用、信号原因、账户权益。
- 配置存 ``app_settings``（key=``feishu_notify_v1``），页面可编辑；
  环境变量 ``WB_FEISHU_WEBHOOK`` / ``WB_FEISHU_SIGN_SECRET`` 可作默认值（页面未配置时生效）。
- 通知是**旁路**：任何异常（网络不通 / webhook 失效 / 签名不过）只打应用日志，
  绝不抛到撮合主流程——模拟盘的撮合不能被一条通知拖垮。
- 触发点唯一：``main.apply_bar`` 的成交结果（live-tick 与手工 /ticks 路径），
  每笔买入/卖出成交各一条卡片；``/advance`` 数据集回放不推送（会刷群）。
- 飞书限流 100 次/分钟、5 次/秒、单条请求体 ≤ 20KB：一次 tick 的成交通常个位数笔，
  本实现不额外聚合，但卡片字段保持精简。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import requests

from .broker import BrokerAccount
from .domain import Fill, Order, utc_now
from .storage import SQLiteStorage

SETTING_KEY = "feishu_notify_v1"
ENV_WEBHOOK_KEY = "WB_FEISHU_WEBHOOK"
ENV_SIGN_SECRET_KEY = "WB_FEISHU_SIGN_SECRET"
HTTP_TIMEOUT = 4.0
CONFIG_VERSION = "v1"
# 自定义机器人 webhook 必须带 bot/v2/hook 路径，其余地址一律拒绝（避免误配成别的接口）。
WEBHOOK_MARKER = "/open-apis/bot/v2/hook/"
# 飞书要求时间戳在 1 小时内；签名用的时间戳直接取当前秒。
SIGN_MAX_AGE_SECONDS = 3600

SIDE_LABEL = {"BUY": "买入", "SELL": "卖出"}
SIDE_TEMPLATE = {"BUY": "green", "SELL": "red"}
SIDE_EMOJI = {"BUY": "📈", "SELL": "📉"}
# 信号卡片（拟委托）：与成交卡片区分——turquoise/orange + 「拟」前缀，避免误当已成交。
SIGNAL_TEMPLATE = {"BUY": "turquoise", "SELL": "orange"}
SIGNAL_EMOJI = {"BUY": "🛒", "SELL": "🛎️"}
PURPOSE_LABEL = {"PERMANENT": "永久仓", "T": "做T仓", "BETA": "ETF beta 腿"}
CARD_FOOTER = "layer-lab 模拟盘 · 本地撮合，不连接券商"


def gen_sign(timestamp: int | str, secret: str) -> str:
    """飞书签名校验的签名：HMAC-SHA256(key=f'{timestamp}\\n{secret}', msg=b'') → Base64。"""
    string_to_sign = f"{int(timestamp)}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def mask_secret(value: str) -> str:
    """只留首尾可辨识字符，避免完整 token / 密钥出现在接口响应里。"""
    text = (value or "").strip()
    if len(text) <= 8:
        return "***" if text else ""
    return text[:4] + "…" + text[-4:]


def mask_webhook(url: str) -> str:
    """webhook 地址脱敏：保留路径前缀，只露出 hook id 的首尾。"""
    text = (url or "").strip()
    if not text:
        return ""
    tail = text.rsplit("/", 1)[-1]
    if len(tail) <= 12:
        return text
    return text[: -len(tail)] + tail[:6] + "…" + tail[-4:]


def _account_label(account: BrokerAccount) -> str:
    """账户显示名（最多 16 字）+ id 前 8 位：同名账户推送也能一眼区分来源。"""
    name = str(account.name or "模拟账户").strip()[:16] or "模拟账户"
    return f"{name} ({account.id[:8]})" if account.id else name


def _format_timestamp(value: str) -> str:
    return (value or "").replace("T", " ")[:16]


def build_card(
    title: str,
    template: str,
    fields: list[tuple[str, str]],
    note_md: str = "",
    footer: str = CARD_FOOTER,
) -> dict:
    """构造飞书消息卡片 payload（msg_type=interactive）。

    ``fields`` 是 (标签, 值) 列表，按「一行两个」平铺；``note_md`` 单独成块，
    用于放信号原因这类长文本。
    """
    elements: list[dict] = []
    if fields:
        elements.append({
            "tag": "div",
            "fields": [
                {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}
                for label, value in fields
            ],
        })
    if note_md:
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": note_md}})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": elements,
        },
    }


class FeishuNotifier:
    """飞书群机器人通知：读取配置、组装卡片、按签名规则发送并降级。"""

    def __init__(
        self,
        storage: SQLiteStorage,
        default_webhook: str = "",
        default_sign_secret: str = "",
    ) -> None:
        self._storage = storage
        self._default_webhook = (default_webhook or "").strip()
        self._default_sign_secret = (default_sign_secret or "").strip()

    # -- 配置读写 ----------------------------------------------------------

    def _stored(self) -> dict:
        raw = self._storage.get_setting(SETTING_KEY)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def webhook_url(self) -> str:
        """生效的 webhook 地址：页面配置优先，其次环境变量默认值。"""
        return str(self._stored().get("webhook_url") or self._default_webhook or "").strip()

    def sign_secret(self) -> str:
        """生效的签名密钥：页面配置优先，其次环境变量；空串 = 未开启签名校验。"""
        stored = str(self._stored().get("sign_secret") or "").strip()
        return stored or self._default_sign_secret

    def webhook_source(self) -> str:
        if str(self._stored().get("webhook_url") or "").strip():
            return "settings"
        return "env" if self._default_webhook else "none"

    def enabled(self) -> bool:
        flag = self._stored().get("enabled")
        if flag is None:
            # 从未在页面上开关过：有 webhook 就默认开（例如只靠环境变量配置的场景）。
            return bool(self.webhook_url())
        return bool(flag)

    def stored_settings(self) -> dict[str, Any]:
        """只读 app_settings 里的原值（不含环境变量兜底），供局部更新做基准。"""
        value = self._stored()
        flag = value.get("enabled")
        return {
            "webhook_url": str(value.get("webhook_url") or ""),
            "sign_secret": str(value.get("sign_secret") or ""),
            "enabled": True if flag is None else bool(flag),
        }

    def save(self, payload: dict[str, Any]) -> dict:
        """局部保存配置并返回对外状态；``None``/缺省 = 保留当前值，空串 = 清空。

        地址不合法时抛 ValueError（上层统一转 400）。合并逻辑收敛在这里，
        调用方（API 层）直接透传请求字段即可，不必自己做 merge。
        """
        current = self.stored_settings()
        raw_url = payload.get("webhook_url")
        url = current["webhook_url"] if raw_url is None else str(raw_url).strip()
        if url and (not url.startswith("http") or WEBHOOK_MARKER not in url):
            raise ValueError(
                f"飞书 Webhook 地址不合法：必须以 https:// 开头并包含 {WEBHOOK_MARKER}"
                f"（形如 https://open.feishu.cn/open-apis/bot/v2/hook/xxxx）"
            )
        raw_secret = payload.get("sign_secret")
        secret = current["sign_secret"] if raw_secret is None else str(raw_secret).strip()
        flag = payload.get("enabled")
        enabled = bool(flag) if isinstance(flag, bool) else bool(current["enabled"])
        self._storage.set_setting(
            SETTING_KEY,
            json.dumps(
                {"webhook_url": url, "sign_secret": secret, "enabled": enabled},
                ensure_ascii=False,
            ),
        )
        self._storage.set_setting(SETTING_KEY + "_at", utc_now())
        return self.status()

    def status(self) -> dict:
        return {
            "version": CONFIG_VERSION,
            "enabled": self.enabled(),
            "configured": bool(self.webhook_url()),
            "webhook_url": mask_webhook(self.webhook_url()),
            "source": self.webhook_source(),
            "signed": bool(self.sign_secret()),
            "sign_secret": mask_secret(self.sign_secret()),
            "sign_note": "机器人开启「签名校验」时必填；每次发送自动带 timestamp + sign。",
            "updated_at": self._storage.get_setting(SETTING_KEY + "_at"),
            "note": "每笔买入/卖出成交各推一条卡片；通知失败只打日志，不影响撮合。",
        }

    # -- 发送 ------------------------------------------------------------

    def _signed_payload(self, payload: dict) -> dict:
        """开启签名校验时，把 timestamp / sign 提到请求体最外层（官方口径）。"""
        secret = self.sign_secret()
        if not secret:
            return payload
        timestamp = str(int(time.time()))
        signed = {"timestamp": timestamp, "sign": gen_sign(timestamp, secret)}
        signed.update(payload)
        return signed

    def _post(self, payload: dict) -> dict:
        """发送一条消息；任何失败都返回结构化结果而不抛异常。"""
        url = self.webhook_url()
        if not url:
            return {"ok": False, "status": None, "error": "未配置飞书 Webhook 地址"}
        try:
            response = requests.post(url, json=self._signed_payload(payload), timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            print(f"[feishu] webhook 请求失败：{exc}")
            return {"ok": False, "status": None, "error": f"请求失败：{exc}"}
        code: Any = None
        message = ""
        try:
            body = response.json()
            code = body.get("code", body.get("StatusCode"))
            message = str(body.get("msg") or body.get("StatusMessage") or "")
        except ValueError:
            pass
        ok = bool(response.ok) and int(code or 0) == 0
        if not ok:
            print(f"[feishu] webhook 返回异常：HTTP {response.status_code} code={code} {message}")
        return {
            "ok": ok,
            "status": response.status_code,
            "code": code,
            "error": "" if ok else (message or f"HTTP {response.status_code}"),
        }

    def send_text(self, text: str) -> dict:
        return self._post({"msg_type": "text", "content": {"text": text}})

    def send_card(
        self, title: str, template: str, fields: list[tuple[str, str]], note_md: str = "",
    ) -> dict:
        return self._post(build_card(title, template, fields, note_md))

    def send_test(self) -> dict:
        """连通性测试：无视 enabled 开关（便于刚保存完配置立刻验证），只要求有地址。"""
        return self.send_card(
            "🔔 layer-lab 飞书通知测试",
            "blue",
            [
                ("测试", "已连通，模拟盘买卖成交会推到这里"),
                ("签名", "已启用" if self.sign_secret() else "未启用"),
                ("当前时间", _format_timestamp(utc_now())),
            ],
            "**说明**\n模拟盘每次买入/卖出成交都会推一条卡片；这条只是连通性测试。",
        )

    def notify_fill(self, account: BrokerAccount, fill: Fill, reason: str = "") -> dict:
        """一笔成交 → 一条卡片。未启用时直接跳过（不发请求）。"""
        if not self.enabled():
            return {"ok": False, "skipped": "disabled"}
        side = "BUY" if fill.side == "BUY" else "SELL"
        label = SIDE_LABEL.get(side, str(fill.side))
        fields: list[tuple[str, str]] = [
            ("标的", f"`{fill.symbol}`"),
            ("方向", f"**{label}**"),
            ("数量", f"{int(fill.quantity):,} 股"),
            ("成交价", f"{fill.price:.3f}"),
            ("金额", f"{fill.amount:,.0f} 元"),
            ("费用合计", f"{fill.total_fee:,.2f} 元"),
        ]
        if side == "SELL":
            fields.append(("已实现盈亏", f"{(fill.realized_pnl or 0.0):+,.2f} 元"))
        fields += [
            ("账本", PURPOSE_LABEL.get(fill.purpose, fill.purpose)),
            ("成交时间", _format_timestamp(fill.timestamp) or "—"),
            ("账户", _account_label(account)),
            ("账户权益", f"{account.equity:,.0f} 元"),
        ]
        note_md = f"**信号原因**\n{reason or '（未标注）'}"
        return self.send_card(
            f"{SIDE_EMOJI[side]} 模拟盘{label}", SIDE_TEMPLATE[side], fields, note_md,
        )

    def notify_fills(self, account: BrokerAccount, fills: list[Fill], notify: bool = True) -> list[dict]:
        """把一批成交逐笔推送；``notify=False``（数据集回放）整批跳过。"""
        if not notify or not fills or not self.enabled():
            return []
        reasons = {order.id: order.reason for order in account.orders}
        return [self.notify_fill(account, fill, reasons.get(fill.order_id, "")) for fill in fills]

    def notify_signal(self, account: BrokerAccount, order: Order, reason: str = "") -> dict:
        """一笔新挂委托（信号）→ 一条「拟买入/拟卖出」卡片。

        与成交卡片分离：策略在 5 分钟 K 线上出信号即挂单，卡片此时发出，
        让用户第一时间知道「要买了/要卖了」；成交后再推确认卡片。
        """
        if not self.enabled():
            return {"ok": False, "skipped": "disabled"}
        side = "BUY" if order.side == "BUY" else "SELL"
        label = SIDE_LABEL.get(side, str(order.side))
        order_type = str(order.order_type or "MARKET")
        if order_type == "LIMIT" and getattr(order, "limit_price", None):
            price_text = f"限价 {float(order.limit_price):.3f}"
        else:
            price_text = "市价（下一根K线开盘/收盘撮合）"
        fields: list[tuple[str, str]] = [
            ("标的", f"`{order.symbol}`"),
            ("方向", f"**{label}**"),
            ("数量", f"{int(order.quantity):,} 股"),
            ("委托方式", price_text),
            ("账本", PURPOSE_LABEL.get(order.purpose, order.purpose)),
            ("委托时间", _format_timestamp(getattr(order, "created_at", "") or "") or "—"),
            ("账户", _account_label(account)),
            ("账户权益", f"{account.equity:,.0f} 元"),
        ]
        note_md = (
            f"**信号原因**\n{reason or (order.reason or '（未标注）')}\n\n"
            "**说明**\n已按信号挂单、待撮合；成交后另推一条「已成交」确认卡片。"
        )
        return self.send_card(
            f"{SIGNAL_EMOJI[side]} 拟{label}", SIGNAL_TEMPLATE[side], fields, note_md,
        )

    def notify_orders(self, account: BrokerAccount, orders: list[Order], notify: bool = True) -> list[dict]:
        """把一批新挂委托逐笔推送；``notify=False``（数据集回放）整批跳过。"""
        if not notify or not orders or not self.enabled():
            return []
        return [self.notify_signal(account, order) for order in orders]