#!/usr/bin/env python3
"""模拟 SIP 分机（信令演示用）。

一个进程同时提供：
  * SIP/UDP UAS（默认 5060）：接收 INVITE/CANCEL/ACK/BYE，按配置行为应答；
  * HTTP 控制接口（默认 8080）：/mode 设置行为、/reset 清空日志、/signaling 查看实收信令。

行为模式：
  auto                 收到 INVITE 后发 100/180，delay 秒后 200 OK
  delay_answer         同上，delay 可较长（用于延迟接听场景）
  reject               发 100 后等待 delay，返回 reject_code 终态
  ring                 发 100/180 后一直振铃，直到 CANCEL -> 200(CANCEL)+487(INVITE)
  answer_after_cancel  振铃；收到 CANCEL 先回 200(CANCEL)，再等 late_delay 向 INVITE 发 200（迟到接听）
  race_answer          到 delay 后无条件发 200（即使 CANCEL 同时到达），用于双应答竞速测试

仅信令，不协商/传输任何媒体。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape as xml_escape

# 允许在仓库内直接以 `python ext/sim_extension.py` 运行（sipkit 在仓库根）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sipkit.sipmsg import (  # noqa: E402
    SipMessage,
    new_branch,
    new_tag,
    parse_message,
    parse_name_addr,
    serialize_message,
)

EXT_NUMBER = os.environ.get("EXT_NUMBER", "1001")
EXT_NAME = os.environ.get("EXT_NAME", "一号分机")
SIP_PORT = int(os.environ.get("SIP_PORT", "5060"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8080"))
CONTACT_HOST = os.environ.get("CONTACT_HOST", "127.0.0.1")
CONTACT_PORT = int(os.environ.get("CONTACT_PORT", str(SIP_PORT)))
# 交付演示默认让 ext1 的首份 NOTIFY 先于 SUBSCRIBE 200 发出，
# 以验证订阅方“NOTIFY 先到也能显示初始状态”的健壮性（置 0 则按 200→NOTIFY 常规顺序）
NOTIFY_INITIAL_FIRST = os.environ.get("NOTIFY_INITIAL_FIRST", "0") == "1"

DIALOG_INFO_NS = "urn:ietf:params:xml:ns:dialog-info"

REASON_PHRASES = {
    100: "Trying",
    180: "Ringing",
    183: "Session Progress",
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    408: "Request Timeout",
    480: "Temporarily Unavailable",
    486: "Busy Here",
    487: "Request Terminated",
    488: "Not Acceptable Here",
    489: "Bad Event",
    500: "Server Internal Error",
    503: "Service Unavailable",
    603: "Decline",
    604: "Does Not Exist Anywhere",
    606: "Busy Everywhere",
}

DEFAULT_CFG = {
    "mode": "auto",
    "delay": 0.4,
    "reject_code": 486,
    "late_delay": 0.8,
}


def via_branch(via_value: str) -> str:
    """从 Via 头取值中提取 branch 参数（用于区分对话内 ACK 与事务 ACK）。"""
    m = re.search(r"branch=([^;]+)", via_value or "")
    return m.group(1).strip() if m else ""


class SignalingLog:
    def __init__(self, capacity: int = 1000):
        self._lock = threading.Lock()
        self._events: list[dict] = []
        self._next_id = 1
        self.capacity = capacity

    def add(self, direction: str, peer: str, text: str) -> dict:
        now = time.time()
        entry = {
            "id": 0,
            "epoch": round(now, 3),
            "time": time.strftime("%H:%M:%S", time.localtime(now))
                    + f".{int((now % 1) * 1000):03d}",
            "dir": direction,
            "peer": peer,
            "text": text,
        }
        with self._lock:
            entry["id"] = self._next_id
            self._next_id += 1
            self._events.append(entry)
            if len(self._events) > self.capacity:
                self._events = self._events[-self.capacity:]
        return entry

    def list(self, limit: int = 300) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._events[-limit:]]

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self._next_id = 1


class CallState:
    def __init__(self, call_id: str, addr: tuple[str, int], request: SipMessage):
        self.call_id = call_id
        self.addr = addr
        self.request = request
        self.to_tag = new_tag()
        self.cancel_event = threading.Event()
        self.last_response: bytes | None = None
        self.flow_thread: threading.Thread | None = None
        # BLF 状态钩子
        self.ringing: bool = False        # 已发 180
        self.answer_sent: bool = False   # 已对 INVITE 发 200
        self.confirmed: bool = False      # 收到对 200 的对话内 ACK（接听确认）-> 占线
        self.terminated: bool = False     # 收到对应 BYE -> 空闲


class NotifyJob:
    """一份待确认 NOTIFY 的重传任务：同一报文（同 Via branch/CSeq/version）按 T1 倍增重发。"""

    def __init__(self, data: bytes, text: str, dest: tuple[str, int], cseq_num: int):
        self.data = data
        self.text = text
        self.dest = dest
        self.cseq_num = cseq_num
        self.acked = threading.Event()   # 收到匹配 CSeq 的 2xx 时置位
        self.dead = threading.Event()    # 订阅销毁时置位
        self.attempts = 0


class Subscription:
    """一个 dialog 事件订阅（由 Web 的 SUBSCRIBE 建立，按 Call-ID 索引）。"""

    def __init__(self, call_id: str, req: SipMessage, addr: tuple[str, int],
                 to_tag: str, expires: int):
        self.call_id = call_id
        self.req = req                  # 最近一次 SUBSCRIBE（取 From/Contact 等）
        self.addr = addr               # SUBSCRIBE 源地址（NOTIFY/200 回送目的）
        self.to_tag = to_tag           # 本分机作为 notifier 的 tag（200 的 To tag / NOTIFY 的 From tag）
        self.expires = expires
        self.version = 0               # dialog-info version，每份 NOTIFY 严格递增
        self.cseq_next = 1             # 本端发出的 NOTIFY CSeq 序号（每个方向独立编号）
        self.jobs: dict[int, NotifyJob] = {}
        self.lock = threading.Lock()
        self.alive = True
        self.expiry_generation = 0
        self.expire_thread: threading.Thread | None = None


class SimState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cfg: dict = dict(DEFAULT_CFG)
        self.calls: dict[str, CallState] = {}
        # BLF 订阅按 SUBSCRIBE 的 Call-ID 索引；/reset 不清空订阅（试拨前的订阅要跨拨号保留）
        self.subscriptions: dict[str, Subscription] = {}
        self.log = SignalingLog()

    def get_cfg(self) -> dict:
        with self.lock:
            return dict(self.cfg)

    def update_cfg(self, payload: dict) -> dict:
        with self.lock:
            if "mode" in payload and payload["mode"] in {
                "auto", "delay_answer", "reject", "ring",
                "answer_after_cancel", "race_answer"
            }:
                self.cfg["mode"] = payload["mode"]
            for key, cast in (("delay", float), ("late_delay", float)):
                if key in payload:
                    try:
                        self.cfg[key] = max(0.0, min(60.0, cast(payload[key])))
                    except (TypeError, ValueError):
                        pass
            if "reject_code" in payload:
                try:
                    code = int(payload["reject_code"])
                    if 300 <= code <= 699:
                        self.cfg["reject_code"] = code
                except (TypeError, ValueError):
                    pass
            return dict(self.cfg)

    def reset(self) -> None:
        self.log.reset()
        with self.lock:
            self.calls.clear()


class SipSimulator:
    def __init__(self, state: SimState) -> None:
        self.state = state
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", SIP_PORT))
        self._running = True

    # ---- 发送与日志 ----
    def send_message(self, msg: SipMessage, addr: tuple[str, int]) -> bytes:
        data = serialize_message(msg)
        self.sock.sendto(data, addr)
        self.state.log.add("send", f"{addr[0]}:{addr[1]}", data.decode("utf-8", "replace"))
        return data

    def build_response(self, req: SipMessage, code: int, *,
                       to_tag: str | None = None, contact: bool = False) -> SipMessage:
        reason = REASON_PHRASES.get(code, "OK" if 200 <= code < 300 else "Unknown")
        to_value = req.header("To", "") or ""
        if to_tag and "tag=" not in to_value.lower():
            to_value = f"{to_value};tag={to_tag}"
        headers = [
            ("Via", req.header("Via", "") or ""),
            ("From", req.header("From", "") or ""),
            ("To", to_value),
            ("Call-ID", req.header("Call-ID", "") or ""),
            ("CSeq", req.header("CSeq", "") or ""),
            ("Server", f"SimExt-{EXT_NUMBER}/1.0 (signaling-demo)"),
        ]
        if contact:
            headers.append(("Contact", f'<sip:{EXT_NUMBER}@{CONTACT_HOST}:{CONTACT_PORT}>'))
        return SipMessage(status_code=code, reason=reason, headers=headers)

    # ---- 收包循环 ----
    def serve_forever(self) -> None:
        while self._running:
            try:
                data, addr = self.sock.recvfrom(65535)
            except OSError:
                break
            peer = f"{addr[0]}:{addr[1]}"
            self.state.log.add("recv", peer, data.decode("utf-8", "replace"))
            try:
                msg = parse_message(data)
            except Exception:  # noqa: BLE001
                continue
            try:
                if msg.is_request():
                    self.handle_request(msg, addr)
                elif msg.is_response():
                    # 分机作为 NOTIFY 的 UAC，会收到 Web 回的 200（确认通知）
                    self.handle_response(msg, addr)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()

    def stop(self) -> None:
        self._running = False
        try:
            self.sock.close()
        except OSError:
            pass

    # ---- 请求分发 ----
    def handle_request(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        method = msg.method
        cid = msg.header("Call-ID", "") or ""
        if method == "INVITE":
            self.on_invite(msg, addr, cid)
        elif method == "CANCEL":
            self.on_cancel(msg, addr, cid)
        elif method == "BYE":
            self.on_bye(msg, addr)
        elif method == "ACK":
            # ACK 无需应答；但要区分“对 200 的对话内 ACK”（-> 报占线）
            self.on_ack(msg, cid)
        elif method == "SUBSCRIBE":
            self.on_subscribe(msg, addr)
        else:
            self.send_message(self.build_response(msg, 501), addr)

    def handle_response(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        """处理对本端 NOTIFY 的响应：2xx 确认对应重传任务停止。"""
        cid = msg.header("Call-ID", "") or ""
        cseq = msg.header("CSeq", "") or ""
        parts = cseq.split(" ", 1)
        method = parts[1] if len(parts) == 2 else cseq
        if method != "NOTIFY":
            return
        try:
            cseq_num = int(parts[0]) if parts else -1
        except ValueError:
            cseq_num = -1
        with self.state.lock:
            sub = self.state.subscriptions.get(cid)
        if sub is None or cseq_num < 0:
            return
        with sub.lock:
            job = sub.jobs.get(cseq_num)
            if job is not None and msg.status_code is not None and 200 <= msg.status_code < 300:
                job.acked.set()
                sub.jobs.pop(cseq_num, None)

    def on_invite(self, req: SipMessage, addr: tuple[str, int], cid: str) -> None:
        with self.state.lock:
            call = self.state.calls.get(cid)
        if call is not None:
            # 重传 INVITE：重发最近一次响应（标准 UAS 行为）
            if call.last_response is not None:
                self.sock.sendto(call.last_response, addr)
                self.state.log.add(
                    "send", f"{addr[0]}:{addr[1]}",
                    call.last_response.decode("utf-8", "replace"),
                )
            else:
                resp = self.build_response(req, 100)
                call.last_response = self.send_message(resp, addr)
            return

        call = CallState(cid, addr, req)
        with self.state.lock:
            self.state.calls[cid] = call

        # 立即 100 Trying
        trying = self.build_response(req, 100)
        call.last_response = self.send_message(trying, addr)

        cfg = self.state.get_cfg()
        thread = threading.Thread(
            target=self.invite_flow, args=(call, req, addr, cfg),
            name=f"ext{EXT_NUMBER}-call-{cid[:8]}", daemon=True,
        )
        call.flow_thread = thread
        thread.start()

    def on_cancel(self, req: SipMessage, addr: tuple[str, int], cid: str) -> None:
        # 无论是否找到对话，都对 CANCEL 回 200
        ok = self.build_response(req, 200)
        self.send_message(ok, addr)
        with self.state.lock:
            call = self.state.calls.get(cid)
        if call is not None:
            call.cancel_event.set()

    def on_bye(self, req: SipMessage, addr: tuple[str, int]) -> None:
        ok = self.build_response(req, 200)
        self.send_message(ok, addr)
        # 收到对应 BYE：对话结束 -> 忙灯回到空闲（发完整 dialog-info NOTIFY）
        cid = req.header("Call-ID", "") or ""
        with self.state.lock:
            call = self.state.calls.get(cid)
            if call is not None:
                call.terminated = True
                call.confirmed = False
        self._notify_all_subscriptions("call-bye")

    def on_ack(self, req: SipMessage, cid: str) -> None:
        """区分两类 ACK：

        * 对 200 OK 的对话内 ACK：Web 使用**新 Via branch**、携带本端 To tag，
          送往 200 的 Contact —— 收到它表示接听确认，分机进入占线；
        * 对非 2xx 终态（487/4xx…）的事务 ACK：复用 INVITE 顶层 Via branch。
        """
        with self.state.lock:
            call = self.state.calls.get(cid)
        if call is None:
            return
        ack_branch = via_branch(req.header("Via", "") or "")
        inv_branch = via_branch(call.request.header("Via", "") or "")
        is_dialog_ack = bool(ack_branch) and ack_branch != inv_branch
        if is_dialog_ack and call.answer_sent and not call.confirmed:
            call.confirmed = True
            call.terminated = False
            self._notify_all_subscriptions("call-answered-ack")

    # ---- 各行为的呼叫流程 ----
    def _send_ringing(self, call: CallState, req: SipMessage, addr) -> None:
        call.ringing = True
        ring = self.build_response(req, 180, to_tag=call.to_tag)
        call.last_response = self.send_message(ring, addr)

    def _send_invite_final(self, call: CallState, req: SipMessage, addr, code: int,
                            contact: bool = False) -> bytes:
        if code == 200:
            call.answer_sent = True
        resp = self.build_response(req, code, to_tag=call.to_tag, contact=contact)
        data = self.send_message(resp, addr)
        call.last_response = data
        return data

    def invite_flow(self, call: CallState, req: SipMessage, addr: tuple[str, int],
                    cfg: dict) -> None:
        mode = cfg["mode"]
        delay = float(cfg["delay"])
        reject_code = int(cfg["reject_code"])
        late_delay = float(cfg["late_delay"])

        try:
            if mode == "reject":
                self._send_ringing(call, req, addr)
                if call.cancel_event.wait(delay):
                    # 等待拒接期间被撤销
                    self._send_invite_final(call, req, addr, 487)
                    return
                self._send_invite_final(call, req, addr, reject_code)
                return

            if mode == "ring":
                self._send_ringing(call, req, addr)
                # 演示总时限最长 180s；这里 200s 兜底，避免线程永久挂住
                if call.cancel_event.wait(200.0):
                    self._send_invite_final(call, req, addr, 487)
                else:
                    self._send_invite_final(call, req, addr, 487)
                return

            if mode == "auto":
                self._send_ringing(call, req, addr)
                if call.cancel_event.wait(max(0.05, delay)):
                    self._send_invite_final(call, req, addr, 487)
                    return
                self._send_invite_final(call, req, addr, 200, contact=True)
                return

            if mode == "delay_answer":
                self._send_ringing(call, req, addr)
                if call.cancel_event.wait(delay):
                    self._send_invite_final(call, req, addr, 487)
                    return
                self._send_invite_final(call, req, addr, 200, contact=True)
                return

            if mode == "answer_after_cancel":
                self._send_ringing(call, req, addr)
                cancelled = call.cancel_event.wait(30.0)
                if cancelled:
                    # 模拟“撤销与接听赛跑”：CANCEL 已应答，这里迟到地向 INVITE 发 200
                    if late_delay > 0:
                        time.sleep(late_delay)
                    self._send_invite_final(call, req, addr, 200, contact=True)
                else:
                    # 30s 内没收到 CANCEL（异常路径），按普通延迟接听兜底
                    self._send_invite_final(call, req, addr, 200, contact=True)
                return

            if mode == "race_answer":
                # 竞速测试模式：到点即向 INVITE 发 200，不因 CANCEL 提前中止。
                # 用于确定性地构造“两路几乎同时接听”，验证首个 200 决胜、
                # 另一路 ACK 后只发一次 BYE。
                self._send_ringing(call, req, addr)
                time.sleep(max(0.0, delay))
                self._send_invite_final(call, req, addr, 200, contact=True)
                return
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()

    # ---------------- BLF：SUBSCRIBE / NOTIFY(dialog-info) ----------------
    def on_subscribe(self, req: SipMessage, addr: tuple[str, int]) -> None:
        """处理忙灯订阅：回 200 并发送首份完整 dialog-info NOTIFY。"""
        cid = req.header("Call-ID", "") or ""
        event = (req.header("Event", "") or "").strip().lower()
        if event and event.split(";", 1)[0].strip() != "dialog":
            self.send_message(self.build_response(req, 489), addr)
            return
        try:
            expires = int((req.header("Expires") or "60").split(";", 1)[0].strip())
        except ValueError:
            expires = 60
        expires = max(0, min(expires, 3600))

        with self.state.lock:
            sub = self.state.subscriptions.get(cid)
            created = sub is None
            if created:
                sub = Subscription(cid, req, addr, new_tag(), expires)
                self.state.subscriptions[cid] = sub
            else:
                sub.req = req
                sub.addr = addr
                sub.expires = expires
                sub.expiry_generation += 1

        if expires == 0:
            # 主动退订：200 + 最后一份 terminated NOTIFY，然后移除订阅
            ok = self._build_subscribe_ok(req, sub, 0)
            self.send_message(ok, addr)
            self._send_notify(sub, reason="unsubscribe",
                              subscription_state="terminated", reason_param="deactivated")
            with self.state.lock:
                self.state.subscriptions.pop(cid, None)
            sub.alive = False
            for job in list(sub.jobs.values()):
                job.dead.set()
            return

        ok = self._build_subscribe_ok(req, sub, expires)
        if created and NOTIFY_INITIAL_FIRST:
            # 交付演示刻意让首份 NOTIFY 先于 SUBSCRIBE 200 上线，
            # 验证 Web 端“NOTIFY 先到也要显示初始状态”。
            self._send_notify(sub, reason="initial")
            self.send_message(ok, addr)
        else:
            self.send_message(ok, addr)
            self._send_notify(sub, reason="initial" if created else "refresh")

        gen = sub.expiry_generation
        thread = threading.Thread(
            target=self._subscription_expiry, args=(sub, gen),
            name=f"sub-exp-{EXT_NUMBER}-{cid[:8]}", daemon=True,
        )
        sub.expire_thread = thread
        thread.start()

    def _build_subscribe_ok(self, req: SipMessage, sub: Subscription,
                            expires: int) -> SipMessage:
        ok = self.build_response(req, 200, to_tag=sub.to_tag, contact=True)
        ok.headers.append(("Expires", str(expires)))
        return ok

    def _subscription_expiry(self, sub: Subscription, gen: int) -> None:
        time.sleep(max(1, sub.expires))
        if not sub.alive or sub.expiry_generation != gen:
            return
        with self.state.lock:
            if self.state.subscriptions.get(sub.call_id) is not sub:
                return
        try:
            self._send_notify(sub, reason="expiry",
                              subscription_state="terminated", reason_param="timeout")
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
        with self.state.lock:
            self.state.subscriptions.pop(sub.call_id, None)
        sub.alive = False
        for job in list(sub.jobs.values()):
            job.dead.set()

    def _notify_all_subscriptions(self, reason: str) -> None:
        with self.state.lock:
            subs = [s for s in self.state.subscriptions.values() if s.alive]
        for sub in subs:
            try:
                self._send_notify(sub, reason=reason)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()

    def _build_dialog_info(self, version: int) -> bytes:
        """生成完整（state=full）RFC 4235 dialog-info：包含本端全部呼叫 dialog。"""
        with self.state.lock:
            calls = list(self.state.calls.values())
        entity = f"sip:{EXT_NUMBER}@{CONTACT_HOST}:{CONTACT_PORT}"
        parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<dialog-info xmlns="{DIALOG_INFO_NS}" version="{version}" '
            f'state="full" entity="{xml_escape(entity)}">',
        ]
        for call in calls:
            if call.terminated:
                dstate = "terminated"
            elif call.confirmed:
                dstate = "confirmed"
            elif call.ringing or call.answer_sent:
                dstate = "early"
            else:
                dstate = "trying"
            cid_esc = xml_escape(call.call_id)
            caller_uri = ""
            pa = parse_name_addr(call.request.header("From", "") or "")
            if pa.get("uri"):
                caller_uri = xml_escape(pa["uri"])
            parts.append(
                f'<dialog id="{xml_escape(call.call_id[:24])}" call-id="{cid_esc}" '
                f'direction="recipient">'
                f"<state>{dstate}</state>"
                f"<remote><identity>{caller_uri}</identity></remote>"
                f"<local><identity>{xml_escape(entity)}</identity></local>"
                f"</dialog>"
            )
        parts.append("</dialog-info>")
        return ("\r\n".join(parts) + "\r\n").encode("utf-8")

    def _send_notify(self, sub: Subscription, *, reason: str,
                     subscription_state: str = "active",
                     reason_param: str | None = None) -> SipMessage:
        """发送一份完整 NOTIFY（新版本号/新 CSeq/新 Via branch），并启动未确认重传。"""
        with sub.lock:
            sub.version += 1
            version = sub.version
            cseq_num = sub.cseq_next
            sub.cseq_next += 1

        body = self._build_dialog_info(version)
        request_uri = f"sip:{EXT_NUMBER}@{CONTACT_HOST}:{CONTACT_PORT}"
        contact_val = sub.req.header("Contact", "") or ""
        if contact_val:
            pa = parse_name_addr(contact_val)
            if pa.get("uri", "").startswith("sip:"):
                request_uri = pa["uri"]

        if subscription_state == "active":
            state_hdr = f"active;expires={sub.expires}"
        elif reason_param:
            state_hdr = f"{subscription_state};reason={reason_param}"
        else:
            state_hdr = subscription_state

        msg = SipMessage(
            method="NOTIFY",
            request_uri=request_uri,
            headers=[
                ("Via", f"SIP/2.0/UDP {CONTACT_HOST}:{CONTACT_PORT};branch={new_branch()};rport"),
                ("From", f'"{EXT_NAME}" <sip:{EXT_NUMBER}@{CONTACT_HOST}:{CONTACT_PORT}>'
                         f";tag={sub.to_tag}"),
                # NOTIFY 的 To 即 SUBSCRIBE 的 From（含订阅方 tag）
                ("To", sub.req.header("From", "") or ""),
                ("Call-ID", sub.call_id),
                ("CSeq", f"{cseq_num} NOTIFY"),
                ("Event", "dialog"),
                ("Subscription-State", state_hdr),
                ("Contact", f"<sip:{EXT_NUMBER}@{CONTACT_HOST}:{CONTACT_PORT}>"),
                ("Content-Type", "application/dialog-info+xml"),
                ("Max-Forwards", "70"),
                ("User-Agent", f"SimExt-{EXT_NUMBER}/1.0 BLF ({reason})"),
            ],
            body=body,
        )
        data = serialize_message(msg)
        self.sock.sendto(data, sub.addr)
        self.state.log.add("send", f"{sub.addr[0]}:{sub.addr[1]}",
                           data.decode("utf-8", "replace"))
        job = NotifyJob(data, data.decode("utf-8", "replace"), sub.addr, cseq_num)
        with sub.lock:
            sub.jobs[cseq_num] = job
        rtx = threading.Thread(
            target=self._notify_retransmit, args=(sub, job),
            name=f"notify-rtx-{EXT_NUMBER}-c{cseq_num}", daemon=True,
        )
        rtx.start()
        return msg

    def _notify_retransmit(self, sub: Subscription, job: NotifyJob) -> None:
        """未收到匹配 200 时按 T1=0.5s 起倍增重发同一 NOTIFY（同字节/同 branch/CSeq）。"""
        interval = 0.5
        for _ in range(10):
            if job.acked.wait(interval):
                return
            if job.dead.is_set() or not sub.alive:
                return
            try:
                self.sock.sendto(job.data, job.dest)
            except OSError:
                return
            job.attempts += 1
            self.state.log.add("send", f"{job.dest[0]}:{job.dest[1]}", job.text)
            interval = min(interval * 2, 4.0)


# ---------------- HTTP 控制接口 ----------------
def make_handler(state: SimState) -> type[BaseHTTPRequestHandler]:
    class ControlHandler(BaseHTTPRequestHandler):
        server_version = f"SimExt-{EXT_NUMBER}/1.0"

        def log_message(self, *_args) -> None:  # 静默常规访问日志
            pass

        def _send_json(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json({"ok": True, "ext": EXT_NUMBER, "name": EXT_NAME,
                                 "sip_port": SIP_PORT, "http_port": HTTP_PORT})
            elif parsed.path == "/state":
                with state.lock:
                    calls = len(state.calls)
                    subs = []
                    for s in state.subscriptions.values():
                        with s.lock:
                            pending = sorted(s.jobs.keys())
                        subs.append({
                            "call_id": s.call_id,
                            "expires": s.expires,
                            "dialog_version": s.version,
                            "pending_notifies": pending,
                            "alive": s.alive,
                        })
                self._send_json({"ext": EXT_NUMBER, "name": EXT_NAME,
                                 "cfg": state.get_cfg(), "active_calls": calls,
                                 "subscriptions": subs})
            elif parsed.path == "/signaling":
                qs = parse_qs(parsed.query)
                try:
                    limit = int(qs.get("limit", ["300"])[0])
                except ValueError:
                    limit = 300
                self._send_json({"ext": EXT_NUMBER, "name": EXT_NAME,
                                 "events": state.log.list(max(1, min(2000, limit)))})
            else:
                self._send_json({"error": "not found", "path": parsed.path}, 404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    payload = {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = {}

            if parsed.path == "/mode":
                cfg = state.update_cfg(payload)
                self._send_json({"ok": True, "cfg": cfg})
            elif parsed.path == "/reset":
                state.reset()
                self._send_json({"ok": True, "reset": True})
            else:
                self._send_json({"error": "not found", "path": parsed.path}, 404)

    return ControlHandler


def main() -> None:
    state = SimState()
    sip = SipSimulator(state)
    sip_thread = threading.Thread(target=sip.serve_forever, name="sip-udp", daemon=True)
    sip_thread.start()

    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), make_handler(state))
    httpd.daemon_threads = True

    print(f"[sim-ext {EXT_NUMBER}] SIP/UDP on 0.0.0.0:{SIP_PORT} "
          f"(contact {CONTACT_HOST}:{CONTACT_PORT}); HTTP control on 0.0.0.0:{HTTP_PORT}",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sip.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
