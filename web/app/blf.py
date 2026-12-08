"""一号分机忙灯（BLF）订阅管理：Web 端作为 SUBSCRIBE 订阅方（UAC）。

协议与规则（对应本次需求）：

* Web 经 SIP/UDP 向一号分机发送 ``SUBSCRIBE``（``Event: dialog``、
  ``Accept: application/dialog-info+xml``、``Expires=N``）；
* 分机以 dialog 事件的 ``NOTIFY`` 回送**完整**的 RFC 4235 dialog-info
  （每个 NOTIFY 都带单调递增的 ``version`` 与全量 dialog 列表）；
* 订阅记录在发出 SUBSCRIBE **之前**就按 Call-ID 注册，因此首份 NOTIFY
  即使先于 SUBSCRIBE 的 200 到达，也能直接渲染初始忙闲；
* 分机收到“接听 ACK”（对 200 的对话内 ACK，新 Via branch）后发
  ``<state>confirmed</state>`` 的 NOTIFY -> 忙灯=占线；
  收到对应 BYE 后发 terminated/空 dialog 的 NOTIFY -> 忙灯=空闲；
* 只有 ``version`` 严格增大的 NOTIFY 才改灯：同版本重传只回 200、
  旧版本迟到通知一律忽略，防止重传/迟到的旧状态盖掉新状态；
* 订阅到期或主动退订后，后续 NOTIFY 事务上仍回 200（让分机停止重传），
  但**不再更新忙灯**，灯保持“未知”；
* 故障注入 ``drop_busy_ack``：丢弃“占线新通知”的首个 200（一次性），
  分机靠 NOTIFY 重传补发，重传副本正常回 200。

所有报文复用 ``SIPEndpoint`` 的同一个 asyncio UDP socket；本管理器的
``handle_message`` 由 DialManager 的收信 worker 顺序调用，无需加锁。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

from sipkit.sipmsg import (
    SipMessage,
    new_branch,
    new_call_id,
    new_tag,
    parse_name_addr,
    serialize_message,
)

from .config import CALLER_USER, SIP_VIA_HOST, SIP_VIA_PORT, EXTENSIONS, ExtTarget
from .sip_endpoint import SIPEndpoint

log = logging.getLogger("dutydial.blf")

LAMP_UNKNOWN = "unknown"
LAMP_IDLE = "idle"
LAMP_BUSY = "busy"

LAMP_LABELS: dict[str, str] = {
    LAMP_UNKNOWN: "未知",
    LAMP_IDLE: "空闲",
    LAMP_BUSY: "占线",
}

END_STATUS_LABELS = {
    "expired": "到期",
    "unsubscribed": "退订",
    "replaced": "新订阅替换",
}


def parse_dialog_info(body: bytes | str) -> dict[str, Any]:
    """解析 RFC 4235 dialog-info 文档（容忍命名空间与坏 XML）。

    返回 ``{"version": int|None, "state": str|None,
    "dialogs": [{"id", "call_id", "state"}, ...]}``。
    """
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = body
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return {"version": None, "state": None, "dialogs": []}

    def local_tag(tag: str) -> str:
        return tag.split("}", 1)[-1]

    version: int | None = None
    raw_version = root.attrib.get("version")
    if raw_version is not None:
        try:
            version = int(raw_version)
        except ValueError:
            version = None

    dialogs: list[dict[str, Any]] = []
    for child in root:
        if local_tag(child.tag) != "dialog":
            continue
        d_state: str | None = None
        for sub in child:
            if local_tag(sub.tag) == "state" and sub.text:
                d_state = sub.text.strip()
                break
        dialogs.append({
            "id": child.attrib.get("id"),
            "call_id": child.attrib.get("call-id"),
            "state": d_state,
        })
    return {"version": version, "state": root.attrib.get("state"), "dialogs": dialogs}


def lamp_from_dialog_info(info: dict[str, Any]) -> str:
    """confirmed 对话存在 -> 占线；其余（trying/early/terminated/空）-> 空闲。"""
    return LAMP_BUSY if any(d.get("state") == "confirmed" for d in info["dialogs"]) else LAMP_IDLE


@dataclass
class BlfSubscription:
    key: str
    target: ExtTarget
    sub_id: str
    call_id: str
    from_tag: str
    branch: str
    expires_requested: int
    # 故障注入：武装后丢弃下一份“占线新 NOTIFY”的首个 200（一次性）
    drop_busy_ack: bool = False
    fault_consumed: bool = False
    # subscribing（SUBSCRIBE 已发，200 未处理）/ active / expired / unsubscribed / replaced
    status: str = "subscribing"
    lamp: str = LAMP_UNKNOWN
    lamp_reason: str = "subscribing"
    dialog_state: str | None = None
    version: int = -1                 # 最近一次已应用的 dialog-info version
    last_notify_mono: float | None = None
    created_mono: float = field(default_factory=time.monotonic)
    expires_at_mono: float | None = None
    to_tag: str | None = None
    subscribe_cseq: int = 1
    seq: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    sip_log: list[dict[str, Any]] = field(default_factory=list)
    expiry_task: asyncio.Task | None = None


class BlfManager:
    """管理各分机的 BLF 订阅（当前页面只订阅 ext1/1001，结构上支持任意 key）。"""

    def __init__(self, endpoint: SIPEndpoint):
        self.endpoint = endpoint
        self.current: dict[str, BlfSubscription] = {}
        self.by_call: dict[str, BlfSubscription] = {}
        self.by_id: dict[str, BlfSubscription] = {}

    async def aclose(self) -> None:
        for sub in list(self.by_id.values()):
            if sub.expiry_task is not None:
                sub.expiry_task.cancel()
                sub.expiry_task = None

    # ---------------- 事件 / 报文日志 ----------------
    def _add_event(self, sub: BlfSubscription, kind: str, text: str,
                   level: str = "info") -> dict[str, Any]:
        sub.seq += 1
        ev = {
            "seq": sub.seq,
            "t": round(time.monotonic() - sub.created_mono, 3),
            "clock": time.strftime("%H:%M:%S"),
            "level": level,
            "kind": kind,
            "text": text,
        }
        sub.events.append(ev)
        if len(sub.events) > 120:
            sub.events = sub.events[-120:]
        log.info("blf/%s %s", sub.key, text)
        return ev

    def _log(self, sub: BlfSubscription, direction: str, peer: tuple[str, int],
             data: bytes, note: str = "") -> None:
        entry = {
            "t": round(time.monotonic() - sub.created_mono, 3),
            "dir": direction,          # send / recv / drop（drop=故障注入未发出）
            "peer": f"{peer[0]}:{peer[1]}",
            "note": note,
            "text": data.decode("utf-8", errors="replace"),
        }
        sub.sip_log.append(entry)
        if len(sub.sip_log) > 500:
            sub.sip_log = sub.sip_log[-500:]

    # ---------------- 订阅 / 退订 / 故障开关 ----------------
    async def subscribe(self, key: str, expires: int,
                        drop_busy_ack: bool) -> dict[str, Any]:
        target = EXTENSIONS.get(key)
        if target is None:
            raise KeyError(key)
        expires = max(1, min(int(expires), 3600))

        old = self.current.get(key)
        if old is not None:
            if old.expiry_task is not None:
                old.expiry_task.cancel()
                old.expiry_task = None
            old.status = "replaced"
            old.lamp = LAMP_UNKNOWN
            old.lamp_reason = "replaced"

        sub = BlfSubscription(
            key=key,
            target=target,
            sub_id=uuid.uuid4().hex[:8],
            call_id=new_call_id(),
            from_tag=new_tag(),
            branch=new_branch(),
            expires_requested=expires,
            drop_busy_ack=bool(drop_busy_ack),
        )
        self.current[key] = sub
        self.by_call[sub.call_id] = sub
        self.by_id[sub.sub_id] = sub

        fault_hint = "；故障注入已武装（将丢弃下一份占线 NOTIFY 的首个 200）" if drop_busy_ack else ""
        self._add_event(
            sub, "subscribe_start",
            f"开启短时忙灯订阅：向 {target.name}（{target.number}）发送 SUBSCRIBE"
            f"（Event: dialog，Expires={expires}s）{fault_hint}",
        )
        msg = self._build_subscribe(sub, expires=expires, cseq=1,
                                    to_tag=None, branch=sub.branch)
        data = self.endpoint.send(msg, target.sip_addr)
        self._log(sub, "send", target.sip_addr, data, note="SUBSCRIBE")
        sub.expiry_task = asyncio.create_task(
            self._expiry_timer(sub.sub_id, expires), name=f"blf-expiry-{sub.sub_id}"
        )
        return self.snapshot(sub)

    async def unsubscribe(self, key: str) -> dict[str, Any]:
        sub = self.current.get(key)
        if sub is None:
            raise KeyError(key)
        branch = new_branch()  # 新事务新 Via branch；对话标识（Call-ID/tags）不变
        cseq = sub.subscribe_cseq + 1
        sub.subscribe_cseq = cseq
        msg = self._build_subscribe(sub, expires=0, cseq=cseq,
                                    to_tag=sub.to_tag, branch=branch)
        data = self.endpoint.send(msg, sub.target.sip_addr)
        self._log(sub, "send", sub.target.sip_addr, data,
                  note=f"SUBSCRIBE Expires:0（退订 CSeq {cseq}）")
        self._add_event(sub, "unsubscribe",
                        "已发送 Expires:0 SUBSCRIBE 主动退订；忙灯置【未知】，"
                        "后续 NOTIFY 不再更新灯", level="warn")
        if sub.expiry_task is not None:
            sub.expiry_task.cancel()
            sub.expiry_task = None
        sub.status = "unsubscribed"
        sub.lamp = LAMP_UNKNOWN
        sub.lamp_reason = "unsubscribed"
        return self.snapshot(sub)

    def set_fault(self, key: str, armed: bool) -> dict[str, Any]:
        sub = self.current.get(key)
        if sub is None:
            raise KeyError(key)
        sub.drop_busy_ack = bool(armed)
        if armed:
            sub.fault_consumed = False
        self._add_event(
            sub, "fault_setting",
            "故障注入已武装：下一份“占线新 NOTIFY”的首个 200 将被丢弃（一次性）"
            if armed else "故障注入已解除：后续 NOTIFY 的 200 正常回送",
            level="warn",
        )
        return self.snapshot(sub)

    def _build_subscribe(self, sub: BlfSubscription, *, expires: int, cseq: int,
                         to_tag: str | None, branch: str) -> SipMessage:
        t = sub.target
        req_uri = f"sip:{t.number}@{t.sip_host}:{t.sip_port}"
        to_value = f'<sip:{t.number}@{t.sip_host}:{t.sip_port}>'
        if to_tag:
            to_value += f";tag={to_tag}"
        return SipMessage(
            method="SUBSCRIBE",
            request_uri=req_uri,
            headers=[
                ("Via", f"SIP/2.0/UDP {SIP_VIA_HOST}:{SIP_VIA_PORT};branch={branch};rport"),
                ("From", f'"DutyDesk-BLF" <sip:{CALLER_USER}@{SIP_VIA_HOST}:{SIP_VIA_PORT}>'
                         f";tag={sub.from_tag}"),
                ("To", to_value),
                ("Call-ID", sub.call_id),
                ("CSeq", f"{cseq} SUBSCRIBE"),
                ("Contact", f'<sip:{CALLER_USER}@{SIP_VIA_HOST}:{SIP_VIA_PORT}>'),
                ("Event", "dialog"),
                ("Accept", "application/dialog-info+xml"),
                ("Expires", str(expires)),
                ("Max-Forwards", "70"),
                ("User-Agent", "DutyDial-BLF/1.0 signaling-demo"),
            ],
        )

    # ---------------- 到期 ----------------
    async def _expiry_timer(self, sub_id: str, expires: int) -> None:
        try:
            await asyncio.sleep(max(1, expires))
        except asyncio.CancelledError:
            return
        sub = self.by_id.get(sub_id)
        if sub is None or sub.status not in ("subscribing", "active"):
            return
        sub.status = "expired"
        sub.lamp = LAMP_UNKNOWN
        sub.lamp_reason = "expired"
        sub.expires_at_mono = time.monotonic()
        self._add_event(
            sub, "subscription_expired",
            f"订阅有效期 {expires}s 到达：忙灯显示【未知】；"
            "此后迟到/重传的旧 NOTIFY 只回 200，不再更新忙灯",
            level="warn",
        )

    # ---------------- 收信（由 DialManager 收信 worker 调用） ----------------
    async def handle_message(self, msg: SipMessage, addr: tuple[str, int],
                             raw: bytes) -> bool:
        cid = msg.header("Call-ID") or ""
        sub = self.by_call.get(cid)
        if sub is None:
            return False
        note = self._recv_note(msg)
        self._log(sub, "recv", addr, raw, note=note)
        try:
            if msg.is_response():
                self._handle_response(sub, msg)
            elif msg.is_request() and msg.method == "NOTIFY":
                self._handle_notify(sub, msg, addr)
            elif msg.is_request():
                self._add_event(sub, "blf_other_request",
                                f"收到 {msg.method} 请求（忙灯订阅方仅处理 NOTIFY），未处理",
                                level="warn")
        except Exception:  # noqa: BLE001
            log.exception("BLF 处理 SIP 报文失败 call-id=%s", cid)
        return True

    @staticmethod
    def _recv_note(msg: SipMessage) -> str:
        cseq = msg.header("CSeq", "") or ""
        method = cseq.split(" ", 1)[1] if " " in cseq else cseq
        if msg.is_request():
            return msg.method or "?"
        return f"{msg.status_code} {msg.reason or ''} ({method})".strip()

    def _handle_response(self, sub: BlfSubscription, msg: SipMessage) -> None:
        cseq = msg.header("CSeq", "") or ""
        method = cseq.split(" ", 1)[1] if " " in cseq else cseq
        code = msg.status_code or 0
        if method != "SUBSCRIBE":
            log.info("BLF 收到非 SUBSCRIBE 响应：%s %s", code, cseq)
            return

        to_val = msg.header("To")
        if to_val:
            tag = parse_name_addr(to_val)["params"].get("tag")
            if isinstance(tag, str) and tag:
                sub.to_tag = tag
        exp = msg.header("Expires")
        if exp:
            try:
                sub.expires_requested = max(1, int(exp.split(";", 1)[0].strip()))
            except ValueError:
                pass

        if sub.status == "subscribing":
            sub.status = "active"
            sub.expires_at_mono = time.monotonic() + sub.expires_requested
            self._add_event(
                sub, "subscribed",
                f"SUBSCRIBE 收到 {code} {msg.reason}，订阅生效"
                f"（Expires={sub.expires_requested}s，To;tag={sub.to_tag or '—'}）。"
                f"即使首份 NOTIFY 先于本应答到达，灯状态也已按 NOTIFY 渲染",
                level="success",
            )
        else:
            self._add_event(sub, "subscribe_resp",
                            f"SUBSCRIBE 事务收到 {code} {msg.reason}（CSeq {cseq}）")

    def _handle_notify(self, sub: BlfSubscription, msg: SipMessage,
                       addr: tuple[str, int]) -> None:
        info = parse_dialog_info(msg.body)
        version = info["version"]
        dialog_states = [d["state"] for d in info["dialogs"] if d.get("state")]
        busy = lamp_from_dialog_info(info) == LAMP_BUSY
        version_is_new = version is not None and version > sub.version

        # 订阅已终结：事务层仍回 200（帮助分机停止重传），但灯不再变化
        if sub.status in END_STATUS_LABELS:
            self._send_notify_ack(sub, msg, addr, drop=False)
            self._add_event(
                sub, "notify_after_end",
                f"订阅已{END_STATUS_LABELS[sub.status]}，收到 NOTIFY v{version} "
                f"（dialog={dialog_states or '空'}）：已回 200，忙灯保持【{LAMP_LABELS[sub.lamp]}】",
                level="warn",
            )
            return

        # 同版本重传 / 更旧的迟到通知：回 200，但不覆盖灯
        if version is not None and not version_is_new:
            self._send_notify_ack(sub, msg, addr, drop=False)
            if version == sub.version:
                self._add_event(
                    sub, "notify_retransmit",
                    f"收到 NOTIFY v{version} 的重传副本（dialog={dialog_states or '空'}）："
                    f"状态与当前一致，已回 200，忙灯不变",
                )
            else:
                self._add_event(
                    sub, "notify_stale",
                    f"收到旧版本 NOTIFY v{version}（当前已应用 v{sub.version}，"
                    f"dialog={dialog_states or '空'}）：迟到/重传旧通知忽略，不覆盖新状态",
                    level="warn",
                )
            return

        # 新版本通知：应用 dialog-info 全量状态
        if version is not None:
            sub.version = version
        else:
            sub.version += 1
        sub.last_notify_mono = time.monotonic()
        sub.dialog_state = next((s for s in dialog_states if s), None)
        new_lamp = LAMP_BUSY if busy else LAMP_IDLE
        changed = sub.lamp != new_lamp
        sub.lamp = new_lamp
        sub.lamp_reason = "notify"

        # 故障注入：只丢弃“占线新通知”的第一个 200；重传副本走正常 ACK
        drop_first_busy_ack = bool(sub.drop_busy_ack and busy and not sub.fault_consumed)
        if drop_first_busy_ack:
            sub.fault_consumed = True
            self._send_notify_ack(sub, msg, addr, drop=True)
            self._add_event(
                sub, "notify_ack_dropped",
                f"收到占线 NOTIFY v{sub.version}（dialog state=confirmed），忙灯已置【占线】；"
                f"按故障注入丢弃该通知的首个 200（不发出），分机应按 T1 倍增重传，"
                f"重传副本将正常回 200",
                level="error",
            )
            return

        self._send_notify_ack(sub, msg, addr, drop=False)
        kind = "lamp_busy" if busy else "lamp_idle"
        arrow = "→" if changed else "="
        self._add_event(
            sub, kind,
            f"NOTIFY v{sub.version}（dialog-info state={info['state'] or 'full'}，"
            f"dialog 状态={dialog_states or '无活动对话'}）：忙灯 {arrow} 【{LAMP_LABELS[new_lamp]}】"
            + ("（状态切换）" if changed else "（状态确认）"),
            level="success" if busy else "info",
        )

    def _send_notify_ack(self, sub: BlfSubscription, notify: SipMessage,
                         addr: tuple[str, int], *, drop: bool) -> None:
        cseq = notify.header("CSeq", "") or ""
        ok = SipMessage(
            status_code=200,
            reason="OK",
            headers=[
                ("Via", notify.header("Via", "") or ""),
                ("From", notify.header("From", "") or ""),
                ("To", notify.header("To", "") or ""),
                ("Call-ID", notify.header("Call-ID", "") or ""),
                ("CSeq", cseq),
                ("Server", "DutyDial-BLF/1.0 (signaling-demo)"),
            ],
        )
        data = serialize_message(ok)
        if drop:
            # 故障注入：记录“本应发出”的 200，但不调用 transport
            self._log(sub, "drop", addr, data,
                      note=f"故障注入：NOTIFY {cseq} 的首个 200 已丢弃")
            log.warning("BLF 故障注入：丢弃 NOTIFY %s 的首个 200（sub=%s）", cseq, sub.sub_id)
            return
        sent = self.endpoint.send(ok, addr)
        self._log(sub, "send", addr, sent, note=f"200 OK (NOTIFY {cseq})")

    # ---------------- 快照 ----------------
    def snapshot(self, sub: BlfSubscription) -> dict[str, Any]:
        now = time.monotonic()
        expires_in: float | None = None
        if sub.status == "active" and sub.expires_at_mono is not None:
            expires_in = max(0.0, round(sub.expires_at_mono - now, 1))
        elif sub.status == "subscribing":
            expires_in = float(sub.expires_requested)
        last_ago = round(now - sub.last_notify_mono, 1) if sub.last_notify_mono else None
        return {
            "key": sub.key,
            "number": sub.target.number,
            "name": sub.target.name,
            "sub_id": sub.sub_id,
            "call_id": sub.call_id,
            "status": sub.status,
            "lamp": sub.lamp,
            "lamp_label": LAMP_LABELS[sub.lamp],
            "lamp_reason": sub.lamp_reason,
            "dialog_state": sub.dialog_state,
            "version": sub.version if sub.version >= 0 else None,
            "expires": sub.expires_requested,
            "expires_in": expires_in,
            "last_notify_ago": last_ago,
            "drop_busy_ack": sub.drop_busy_ack,
            "fault_consumed": sub.fault_consumed,
            "events": list(sub.events[-60:]),
            "sip_log": list(sub.sip_log[-250:]),
        }

    def public_state(self) -> dict[str, Any]:
        return {"subscriptions": [self.snapshot(s) for s in self.current.values()]}
