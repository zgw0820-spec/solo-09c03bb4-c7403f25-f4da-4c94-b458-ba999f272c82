#!/usr/bin/env python3
"""一号分机 1001 忙灯（BLF）端到端自测。

对照本次改动验证四条主线（全部走真实 HTTP API + 真实 SIP/UDP 环回）：

  A. 页面/API 资源与 /api/blf/state；
  B. 订阅初始状态：首份 NOTIFY 即使先于 SUBSCRIBE 的 200 到达，忙灯也显示空闲；
  C. 正常收报：试拨 1001 接听（收到对话内 ACK）-> 忙灯占线；点挂断（对应 BYE）-> 回空闲；
  D. 漏回确认：勾选式故障注入丢弃“占线 NOTIFY 的首个 200” -> 忙灯仍置占线、
     分机重传同一 NOTIFY（同 CSeq/Via branch，≥2 次发送）、重传副本收到 200；
     活动订阅内构造低版本旧 NOTIFY -> 不覆盖忙灯；挂断后仍能回到空闲；
  E. 订阅到期 -> 未知；到期后伪造的高版本占线 NOTIFY 也不能更新灯；
  F. 主动退订（Expires:0）-> 未知，Web 侧发出 Expires:0 SUBSCRIBE。

默认连接 scripts/run_local.sh 启动的本机拓扑：
  Web   http://127.0.0.1:8000   （SIP/UDP 127.0.0.1:15060）
  ext1  http://127.0.0.1:8081   （SIP/UDP 127.0.0.1:5061）
可用环境变量覆盖：WEB_BASE / EXT1_HTTP / WEB_SIP_HOST / WEB_SIP_PORT。

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import traceback
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from sipkit.sipmsg import SipMessage, new_branch, serialize_message, parse_message  # noqa: E402

WEB_BASE = os.environ.get("WEB_BASE", "http://127.0.0.1:8000").rstrip("/")
EXT1_HTTP = os.environ.get("EXT1_HTTP", "http://127.0.0.1:8081").rstrip("/")
WEB_SIP_HOST = os.environ.get("WEB_SIP_HOST", "127.0.0.1")
WEB_SIP_PORT = int(os.environ.get("WEB_SIP_PORT", "15060"))

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"    ✅ {label}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        FAILURES.append(label)
        print(f"    ❌ {label}" + (f" — {detail}" if detail else ""))


def http(method: str, url: str, obj=None, timeout: float = 10.0):
    data = None
    headers = {"Accept": "application/json"}
    if obj is not None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"detail": body}


def wait_http(url: str, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _ = http("GET", url, timeout=2)
            if status == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.4)
    return False


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read().decode("utf-8")


def dial(payload: dict) -> str:
    status, data = http("POST", f"{WEB_BASE}/api/dial", payload)
    if status != 200:
        raise RuntimeError(f"dial 失败 status={status} data={data}")
    return data["session_id"]


def get_session(sid: str) -> dict:
    status, data = http("GET", f"{WEB_BASE}/api/sessions/{sid}")
    if status != 200:
        raise RuntimeError(f"get session 失败 {status} {data}")
    return data


def hangup(sid: str) -> dict:
    status, data = http("POST", f"{WEB_BASE}/api/sessions/{sid}/hangup", {})
    if status != 200:
        raise RuntimeError(f"hangup 失败 {status} {data}")
    return data


def blf_state() -> dict | None:
    status, data = http("GET", f"{WEB_BASE}/api/blf/state")
    if status != 200:
        return None
    return next((s for s in data.get("subscriptions", []) if s.get("key") == "ext1"), None)


def blf_subscribe(expires: int, drop: bool = False) -> dict:
    status, data = http("POST", f"{WEB_BASE}/api/blf/subscribe",
                        {"key": "ext1", "expires": expires, "drop_busy_ack": drop})
    if status != 200:
        raise RuntimeError(f"blf subscribe 失败 {status} {data}")
    return data


def blf_unsubscribe() -> dict:
    status, data = http("POST", f"{WEB_BASE}/api/blf/unsubscribe", {"key": "ext1"})
    if status != 200:
        raise RuntimeError(f"blf unsubscribe 失败 {status} {data}")
    return data


def blf_set_fault(armed: bool) -> dict:
    status, data = http("POST", f"{WEB_BASE}/api/blf/settings",
                        {"key": "ext1", "drop_busy_ack": armed})
    if status != 200:
        raise RuntimeError(f"blf settings 失败 {status} {data}")
    return data


def wait_blf(pred, timeout: float = 10.0, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = blf_state()
        if last is not None and pred(last):
            return last
        time.sleep(interval)
    return last


def wait_lamp(lamp: str, timeout: float = 10.0) -> dict | None:
    return wait_blf(lambda s: s.get("lamp") == lamp, timeout)


def ext1_events() -> list[dict]:
    status, data = http("GET", f"{WEB_BASE}/api/extensions/ext1/signaling?limit=2000")
    if status != 200:
        raise RuntimeError(f"读取 ext1 信令失败 {status} {data}")
    return data.get("events", [])


def parsed(events: list[dict]):
    out = []
    for ev in events:
        try:
            out.append((ev, parse_message(ev.get("text", ""))))
        except Exception:  # noqa: BLE001
            continue
    return out


def recv_requests(msgs, method: str) -> int:
    return sum(1 for ev, m in msgs
               if ev.get("dir") == "recv" and m.is_request() and m.method == method)


def sent_responses(msgs, code: int | None = None, cseq_method: str | None = None) -> int:
    n = 0
    for ev, m in msgs:
        if ev.get("dir") != "send" or not m.is_response():
            continue
        if code is not None and m.status_code != code:
            continue
        if cseq_method is not None:
            cseq = m.header("CSeq") or ""
            if not cseq.endswith(f" {cseq_method}"):
                continue
        n += 1
    return n


def via_branch_of(via: str) -> str:
    mt = re.search(r"branch=([^;]+)", via or "")
    return mt.group(1).strip() if mt else ""


def notify_groups(events: list[dict]) -> dict[tuple[str, str], dict]:
    """把 ext1 发出的 NOTIFY 按 (CSeq 序号, Via branch) 分组，统计同一事务的发送次数。"""
    groups: dict[tuple[str, str], dict] = {}
    for ev in events:
        if ev.get("dir") != "send":
            continue
        try:
            m = parse_message(ev.get("text", ""))
        except Exception:  # noqa: BLE001
            continue
        if not m.is_request() or m.method != "NOTIFY":
            continue
        cseq = m.header("CSeq", "") or ""
        num = cseq.split(" ", 1)[0]
        branch = via_branch_of(m.header("Via", "") or "")
        key = (num, branch)
        g = groups.setdefault(key, {
            "count": 0, "confirmed": False, "terminated": False,
            "epochs": [], "cseq": cseq,
        })
        g["count"] += 1
        if b"confirmed" in m.body:
            g["confirmed"] = True
        if b"terminated" in m.body:
            g["terminated"] = True
        g["epochs"].append(float(ev.get("epoch", 0.0)))
    return groups


def raw_notify(call_id: str, version: int, dialog_state: str, cseq_num: int = 90) -> object:
    """从测试套接字直接构造一份 NOTIFY 发往 Web SIP 端口（用于旧通知/到期注入）。

    返回收到的 200 响应报文（超时返回 None）。
    """
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\r\n'
        f'<dialog-info xmlns="urn:ietf:params:xml:ns:dialog-info" version="{version}" '
        f'state="full" entity="sip:1001@{WEB_SIP_HOST}:5061">\r\n'
        f'<dialog id="inject-{version}" call-id="{call_id}" direction="recipient">\r\n'
        f"<state>{dialog_state}</state>\r\n"
        f"</dialog>\r\n</dialog-info>\r\n"
    ).encode("utf-8")
    msg = SipMessage(
        method="NOTIFY",
        request_uri=f"sip:1001@{WEB_SIP_HOST}:{WEB_SIP_PORT}",
        headers=[
            ("Via", f"SIP/2.0/UDP {WEB_SIP_HOST}:{WEB_SIP_PORT};branch={new_branch()};rport"),
            ("From", f'"InjectExt" <sip:1001@{WEB_SIP_HOST}:5061>;tag=injecttag'),
            ("To", f'"DutyDesk-BLF" <sip:dutydesk@{WEB_SIP_HOST}:{WEB_SIP_PORT}>;tag=webtag'),
            ("Call-ID", call_id),
            ("CSeq", f"{cseq_num} NOTIFY"),
            ("Event", "dialog"),
            ("Subscription-State", "active;expires=60"),
            ("Content-Type", "application/dialog-info+xml"),
            ("Max-Forwards", "70"),
        ],
        body=body,
    )
    data = serialize_message(msg)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(2.0)
        sock.sendto(data, (WEB_SIP_HOST, WEB_SIP_PORT))
        try:
            resp_data, _ = sock.recvfrom(65535)
            return parse_message(resp_data)
        except socket.timeout:
            return None
    finally:
        sock.close()


# ---------- 单元：dialog-info 解析 ----------
def unit_dialog_info() -> None:
    print("\n=== 单元：dialog-info 解析与灯映射 ===")
    from web.app.blf import parse_dialog_info, lamp_from_dialog_info

    sample = (
        b'<?xml version="1.0"?>'
        b'<dialog-info xmlns="urn:ietf:params:xml:ns:dialog-info" version="7" state="full" '
        b'entity="sip:1001@ext1">'
        b'<dialog id="d1" call-id="c@x" direction="recipient"><state>confirmed</state></dialog>'
        b'</dialog-info>'
    )
    info = parse_dialog_info(sample)
    check(info["version"] == 7 and info["state"] == "full", "version/state 解析", str(info["version"]))
    check(len(info["dialogs"]) == 1 and info["dialogs"][0]["state"] == "confirmed",
          "dialog/state 解析")
    check(lamp_from_dialog_info(info) == "busy", "confirmed -> busy")

    idle = parse_dialog_info(
        '<dialog-info xmlns="urn:ietf:params:xml:ns:dialog-info" version="8" state="full">'
        '<dialog id="d2" call-id="c@y"><state>terminated</state></dialog></dialog-info>'.encode())
    check(lamp_from_dialog_info(idle) == "idle", "terminated -> idle")
    empty = parse_dialog_info(
        '<dialog-info xmlns="urn:ietf:params:xml:ns:dialog-info" version="9" state="full"/>'.encode())
    check(lamp_from_dialog_info(empty) == "idle", "无 dialog -> idle")
    bad = parse_dialog_info(b"not xml at all")
    check(bad["version"] is None and bad["dialogs"] == [], "坏 XML 容错为空")


# ---------- A. 页面/API 资源 ----------
def scenario_page_api() -> None:
    print("\n=== A. 页面包含忙灯控件与 BLF API ===")
    try:
        html = fetch_text(f"{WEB_BASE}/")
        check('id="blfLamp"' in html and 'id="blfSubscribeBtn"' in html
              and 'id="blfFault"' in html and 'data-tab="blf"' in html,
              "首页含忙灯/订阅按钮/故障勾选/忙灯信令标签")
        js = fetch_text(f"{WEB_BASE}/static/app.js")
        check("/api/blf/subscribe" in js and "/api/blf/state" in js
              and "blfDemo" in js, "app.js 含 BLF API 调用与忙灯演示预设")
        css = fetch_text(f"{WEB_BASE}/static/styles.css")
        check(".blf-lamp.lamp-busy" in css and "lamp-blink" in css, "styles.css 含忙灯样式")
    except Exception as e:  # noqa: BLE001
        check(False, "拉取页面资源", str(e))
    status, data = http("GET", f"{WEB_BASE}/api/blf/state")
    check(status == 200 and isinstance(data.get("subscriptions"), list),
          "GET /api/blf/state -> 200 + subscriptions 列表", str(status))


# ---------- B. 订阅 + 首报乱序 ----------
def scenario_subscribe_initial() -> dict:
    print("\n=== B. 开启短时订阅：首份 NOTIFY（可能先于 200）显示初始空闲 ===")
    sub = blf_subscribe(expires=180, drop=False)
    check(sub["key"] == "ext1" and sub["status"] == "subscribing",
          "订阅已创建（SUBSCRIBE 发出前即注册）", sub["status"])
    check(bool(sub["call_id"]) and sub["expires"] == 180, "返回 Call-ID/有效期")

    sub = wait_lamp("idle", timeout=8)
    check(sub is not None and sub["lamp"] == "idle", "首份 NOTIFY 后忙灯=空闲（初始状态）",
          str(None if sub is None else sub["lamp"]))
    sub = wait_blf(lambda s: s.get("status") == "active", timeout=5) or sub
    check(sub["status"] == "active", "SUBSCRIBE 200 处理后订阅 active", sub["status"])
    check(sub["version"] is not None and sub["version"] >= 1, "已应用 NOTIFY version≥1",
          str(sub["version"]))

    # 报文顺序核对：ext1 以 NOTIFY_INITIAL_FIRST=1 启动 -> 首份 NOTIFY 接收早于 SUBSCRIBE 200 接收
    log = sub.get("sip_log", [])
    idx_notify = idx_sub200 = None
    for i, e in enumerate(log):
        text = e.get("text", "")
        if e.get("dir") == "recv" and text.startswith("NOTIFY") and idx_notify is None:
            idx_notify = i
        if e.get("dir") == "recv" and text.startswith("SIP/2.0 200") and "SUBSCRIBE" in text \
                and idx_sub200 is None:
            idx_sub200 = i
    check(idx_notify is not None, "Web 忙灯日志收到首份 NOTIFY", str(idx_notify))
    check(idx_sub200 is not None, "Web 忙灯日志收到 SUBSCRIBE 的 200", str(idx_sub200))
    if idx_notify is not None and idx_sub200 is not None:
        check(idx_notify < idx_sub200,
              "首份 NOTIFY 先于 SUBSCRIBE 200 到达/处理（乱序首报场景）",
              f"notify_idx={idx_notify} sub200_idx={idx_sub200}")
    first_notify = next((e["text"] for e in log
                         if e.get("dir") == "recv" and e.get("text", "").startswith("NOTIFY")), "")
    check("dialog-info" in first_notify and 'version="1"' in first_notify
          and "urn:ietf:params:xml:ns:dialog-info" in first_notify,
          "首份 NOTIFY 携带完整 RFC4235 dialog-info（version=1, state=full）")
    check(any(e.get("kind") == "subscribed" for e in sub.get("events", [])),
          "BLF 事件记录订阅生效")
    return sub


# ---------- C. 正常：试拨 1001 接听 -> 忙；挂断 -> 闲 ----------
def scenario_normal_call_and_hangup(sub: dict) -> None:
    print("\n=== C. 正常收报：试拨 1001 接听（ACK）-> 占线；挂断（BYE）-> 空闲 ===")
    payload = {
        "second_dial_delay": 6.0, "total_timeout": 10.0,
        "ext1": {"mode": "auto", "delay": 0.5, "reject_code": 486, "late_delay": 0.8},
        "ext2": {"mode": "ring", "delay": 0.0, "reject_code": 486, "late_delay": 0.8},
    }
    sid = dial(payload)
    busy = wait_lamp("busy", timeout=10)
    check(busy is not None and busy["lamp"] == "busy", "1001 接听 ACK 后忙灯=占线",
          str(None if busy is None else f"{busy['lamp']} v{busy.get('version')}"))
    check(busy is not None and busy.get("dialog_state") == "confirmed",
          "快照 dialog_state=confirmed", str(None if busy is None else busy.get("dialog_state")))
    check(busy is not None and any(e.get("kind") == "lamp_busy" for e in busy.get("events", [])),
          "BLF 事件含 lamp_busy")

    s = get_session(sid)
    check(s["outcome"] == "connected_ext1" and s["winner"] == "A",
          "试拨由一号 1001 首个接听胜出", f"{s['status']}/{s['outcome']}")
    check(s["legs"]["A"]["state"] == "answered", "A 路 answered", s["legs"]["A"]["state"])

    m1 = parsed(ext1_events())
    check(recv_requests(m1, "ACK") >= 1, "ext1 收到对 200 的接听 ACK", str(recv_requests(m1, "ACK")))
    confirmed_notifies = [
        (ev, m) for ev, m in m1
        if ev.get("dir") == "send" and m.is_request() and m.method == "NOTIFY"
        and b"confirmed" in m.body
    ]
    check(len(confirmed_notifies) >= 1, "ext1 发出含 <state>confirmed</state> 的 dialog-info NOTIFY",
          str(len(confirmed_notifies)))

    # 值班台挂断赢家
    hangup(sid)
    idle = wait_lamp("idle", timeout=10)
    check(idle is not None and idle["lamp"] == "idle", "收到对应 BYE 后忙灯回到空闲",
          str(None if idle is None else f"{idle['lamp']} v{idle.get('version')}"))

    s2 = get_session(sid)
    check(s2["status"] == "ended" and s2["outcome"] == "hung_up", "会话 ended/hung_up",
          f"{s2['status']}/{s2['outcome']}")
    check(s2["legs"]["A"]["state"] == "closed", "A 路收到 BYE 200 后 closed",
          s2["legs"]["A"]["state"])
    m1b = parsed(ext1_events())
    check(recv_requests(m1b, "BYE") == 1, "ext1 实收恰好 1 个 BYE",
          str(recv_requests(m1b, "BYE")))
    check(sent_responses(m1b, 200, "BYE") == 1, "ext1 对 BYE 回 200",
          str(sent_responses(m1b, 200, "BYE")))
    terminated_notifies = [
        (ev, m) for ev, m in m1b
        if ev.get("dir") == "send" and m.is_request() and m.method == "NOTIFY"
        and b"terminated" in m.body
    ]
    check(len(terminated_notifies) >= 1, "ext1 发出含 <state>terminated</state> 的收尾 NOTIFY",
          str(len(terminated_notifies)))


# ---------- D. 漏回首个 200 -> 重传补发 + 旧通知不盖新状态 + 挂断回闲 ----------
def scenario_missing_ack_retransmit_and_stale(sub: dict) -> None:
    print("\n=== D. 故障注入：漏回占线 NOTIFY 首个 200 -> 分机重传；旧通知不盖新状态 ===")
    armed = blf_set_fault(True)
    check(armed["drop_busy_ack"] is True and armed["fault_consumed"] is False,
          "故障开关已武装（一次性丢首个占线 200）")

    payload = {
        "second_dial_delay": 6.0, "total_timeout": 10.0,
        "ext1": {"mode": "auto", "delay": 0.4, "reject_code": 486, "late_delay": 0.8},
        "ext2": {"mode": "ring", "delay": 0.0, "reject_code": 486, "late_delay": 0.8},
    }
    sid = dial(payload)

    busy = wait_lamp("busy", timeout=10)
    check(busy is not None and busy["lamp"] == "busy",
          "即使首个 200 被漏回，Web 已处理 NOTIFY，忙灯仍立即=占线",
          str(None if busy is None else f"{busy['lamp']} v{busy.get('version')}"))
    check(busy is not None and busy.get("fault_consumed") is True,
          "故障已消费（首个占线 200 已丢弃）", str(None if busy is None else busy.get("fault_consumed")))
    check(busy is not None and any(e.get("kind") == "notify_ack_dropped" for e in busy.get("events", [])),
          "BLF 事件记录 notify_ack_dropped")
    check(busy is not None and any(e.get("dir") == "drop" for e in busy.get("sip_log", [])),
          "Web 忙灯信令日志含 dir=drop 的未发出 200 记录")

    # 分机侧：占线 NOTIFY 同一事务（同 CSeq 序号 + 同 Via branch）至少发送 2 次（首发+重传）
    time.sleep(1.2)  # 等 T1=0.5s 的重传与 200 确认完成
    groups = notify_groups(ext1_events())
    busy_groups = [g for g in groups.values() if g["confirmed"]]
    check(len(busy_groups) >= 1, "ext1 日志中存在 confirmed 占线 NOTIFY 事务组",
          f"groups={len(groups)} busy={len(busy_groups)}")
    retx_group = next((g for g in busy_groups if g["count"] >= 2), None)
    check(retx_group is not None, "占线 NOTIFY 发生重传：同一 CSeq/Via branch 发送≥2 次",
          str({k: v["count"] for k, v in groups.items()}))
    if retx_group is not None:
        gaps = [b - a for a, b in zip(retx_group["epochs"], retx_group["epochs"][1:])]
        check(bool(gaps) and min(gaps) >= 0.4, "重传间隔符合 T1≈0.5s 倍增节奏",
              f"gaps={[round(g, 2) for g in gaps]} attempts={retx_group['count']}")

    # Web 侧：该 NOTIFY 收到 ≥2 次（首发+重传），且重传副本之后收到了正常 200
    busy_snap = blf_state() or busy
    busy_cseq_num = None
    if retx_group is not None:
        busy_cseq_num = retx_group["cseq"].split(" ", 1)[0]
    web_log = busy_snap.get("sip_log", [])
    if busy_cseq_num:
        recv_notify_n = sum(
            1 for e in web_log
            if e.get("dir") == "recv" and e.get("text", "").startswith("NOTIFY")
            and f"CSeq: {busy_cseq_num} NOTIFY" in e.get("text", ""))
        send_200_n = sum(
            1 for e in web_log
            if e.get("dir") == "send" and e.get("text", "").startswith("SIP/2.0 200")
            and f"CSeq: {busy_cseq_num} NOTIFY" in e.get("text", ""))
        drop_n = sum(
            1 for e in web_log
            if e.get("dir") == "drop" and f"CSeq: {busy_cseq_num} NOTIFY" in e.get("text", ""))
        check(recv_notify_n >= 2, "Web 收到占线 NOTIFY 首发+重传共≥2 次", str(recv_notify_n))
        check(drop_n == 1, "该占线 NOTIFY 恰好丢弃 1 个首个 200", str(drop_n))
        check(send_200_n >= 1, "重传副本获得正常 200 确认（未再丢弃）", str(send_200_n))

    # 活动订阅内注入一份更低版本的旧 idle NOTIFY（模拟迟到/重传旧通知）
    cur = blf_state() or busy
    cur_ver = cur.get("version") or 2
    stale_ver = max(1, cur_ver - 1)
    resp = raw_notify(cur["call_id"], stale_ver, "terminated", cseq_num=91)
    check(resp is not None and resp.status_code == 200
          and (resp.header("CSeq") or "").startswith("91 "),
          "Web 对旧版本注入 NOTIFY 仍事务性回 200",
          str(None if resp is None else f"{resp.status_code} {resp.header('CSeq')}"))
    time.sleep(0.9)
    after = blf_state()
    check(after is not None and after["lamp"] == "busy",
          "低版本旧 NOTIFY（idle）不能盖掉新的占线状态",
          str(None if after is None else f"{after['lamp']} v{after.get('version')}"))
    check(after is not None and after.get("version") == cur_ver,
          "忙灯版本号未被旧通知回退", f"cur={cur_ver} after={after and after.get('version')}")
    check(after is not None and any(e.get("kind") == "notify_stale" for e in after.get("events", [])),
          "BLF 事件记录 notify_stale（旧版本忽略）")

    # 挂断：收尾 idle NOTIFY 必须把灯拉回空闲（故障一次性，不再丢 200）
    hangup(sid)
    idle = wait_lamp("idle", timeout=10)
    check(idle is not None and idle["lamp"] == "idle", "漏确认场景挂断后忙灯仍回到空闲",
          str(None if idle is None else f"{idle['lamp']} v{idle.get('version')}"))
    s = get_session(sid)
    check(s["status"] == "ended" and s["legs"]["A"]["state"] == "closed",
          "故障场景会话正常挂断关闭", f"{s['status']}/{s['legs']['A']['state']}")
    end_snap = blf_state()
    dropped_events = [e for e in end_snap.get("events", []) if e.get("kind") == "notify_ack_dropped"]
    check(len(dropped_events) == 1, "全程仅丢弃 1 个占线 NOTIFY 首个 200（一次性）",
          str(len(dropped_events)))
    m = parsed(ext1_events())
    check(recv_requests(m, "BYE") == 1, "故障场景 ext1 仍实收 1 个 BYE",
          str(recv_requests(m, "BYE")))


# ---------- E. 到期未知 + 到期后旧通知无效 ----------
def scenario_expiry_unknown() -> None:
    print("\n=== E. 订阅到期显示未知；到期后旧/伪造 NOTIFY 不再更新忙灯 ===")
    sub = blf_subscribe(expires=6, drop=False)
    sub = wait_lamp("idle", timeout=8) or sub
    check(sub is not None and sub["lamp"] == "idle", "短订阅初始空闲", str(sub and sub["lamp"]))
    call_id = sub["call_id"]

    expired = wait_blf(lambda s: s.get("status") == "expired", timeout=12)
    check(expired is not None and expired["status"] == "expired" and expired["lamp"] == "unknown",
          "6s 订阅到期 -> status=expired / 忙灯=未知",
          str(None if expired is None else f"{expired['status']}/{expired['lamp']}"))

    # 到期后伪造一份高版本占线 NOTIFY（即使版本号更大也必须被拒绝）
    resp = raw_notify(call_id, 9999, "confirmed", cseq_num=92)
    check(resp is not None and resp.status_code == 200,
          "到期订阅的 NOTIFY 仍回 200（事务礼貌，帮助对端停重传）",
          str(None if resp is None else resp.status_code))
    time.sleep(1.2)
    after = blf_state()
    check(after is not None and after["status"] == "expired" and after["lamp"] == "unknown",
          "到期后高版本占线 NOTIFY 不能把忙灯从未知改为占线",
          str(None if after is None else f"{after['status']}/{after['lamp']}"))
    check(after is not None and any(e.get("kind") == "notify_after_end"
                                    for e in after.get("events", [])),
          "BLF 事件记录到期后 NOTIFY 被忽略")
    time.sleep(2.0)
    after2 = blf_state()
    check(after2 is not None and after2["lamp"] == "unknown", "再等 2s 忙灯保持未知",
          str(after2 and after2["lamp"]))


# ---------- F. 主动退订 ----------
def scenario_unsubscribe() -> None:
    print("\n=== F. 主动退订：Expires:0 SUBSCRIBE，忙灯未知 ===")
    sub = blf_subscribe(expires=30, drop=False)
    wait_lamp("idle", timeout=8)
    resp = blf_unsubscribe()
    check(resp["status"] == "unsubscribed" and resp["lamp"] == "unknown",
          "退订响应 status=unsubscribed / lamp=unknown", f"{resp['status']}/{resp['lamp']}")
    sent_zero = [
        e for e in resp.get("sip_log", [])
        if e.get("dir") == "send" and e.get("text", "").startswith("SUBSCRIBE")
        and "Expires: 0" in e.get("text", "")
    ]
    check(len(sent_zero) >= 1, "Web 忙灯日志含 Expires:0 的退订 SUBSCRIBE", str(len(sent_zero)))
    check(any(e.get("kind") == "unsubscribe" for e in resp.get("events", [])),
          "BLF 事件记录 unsubscribe")
    state = blf_state()
    check(state is not None and state["status"] == "unsubscribed" and state["lamp"] == "unknown",
          "轮询 /api/blf/state 持续为退订/未知")


def main() -> int:
    print(f"WEB_BASE={WEB_BASE}")
    print(f"EXT1_HTTP={EXT1_HTTP}")
    print(f"WEB_SIP={WEB_SIP_HOST}:{WEB_SIP_PORT}")
    if not wait_http(f"{WEB_BASE}/api/healthz", 30):
        print(f"❌ Web 未就绪：{WEB_BASE}（请先运行 scripts/run_local.sh 或 docker compose up）")
        return 2
    if not wait_http(f"{EXT1_HTTP}/healthz", 10):
        print(f"⚠️  分机 ext1 控制接口 {EXT1_HTTP} 未就绪")

    unit_dialog_info()
    scenario_page_api()

    try:
        sub_initial = scenario_subscribe_initial()
        scenario_normal_call_and_hangup(sub_initial)
        scenario_missing_ack_retransmit_and_stale(sub_initial)
        scenario_expiry_unknown()
        scenario_unsubscribe()
    except Exception:  # noqa: BLE001
        global FAIL
        FAIL += 1
        print("    💥 BLF 场景抛出异常：")
        traceback.print_exc()

    print("\n" + "=" * 64)
    print(f"BLF 断言通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        print("失败项：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("🎉 忙灯订阅全部场景通过（正常收报 + 漏回重传 + 旧通知去旧 + 到期未知 + 退订）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
