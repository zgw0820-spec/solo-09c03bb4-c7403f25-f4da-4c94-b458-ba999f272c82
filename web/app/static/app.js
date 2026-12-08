/* 维修值班台双分机试拨页：轮询会话快照与分机信令，渲染时间线/信令面板。 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const EXT_LABEL = { ext1: "分机一 1001", ext2: "分机二 1002" };

const PRESETS = {
  backup: {
    second_dial_delay: 2.5, total_timeout: 10,
    ext1: { mode: "ring", delay: 0.0, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "auto", delay: 0.4, reject_code: 486, late_delay: 0.8 },
  },
  rejectA: {
    second_dial_delay: 3.0, total_timeout: 10,
    ext1: { mode: "reject", delay: 0.3, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "delay_answer", delay: 1.0, reject_code: 486, late_delay: 0.8 },
  },
  rejectB: {
    second_dial_delay: 1.5, total_timeout: 10,
    ext1: { mode: "delay_answer", delay: 3.0, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "reject", delay: 0.3, reject_code: 486, late_delay: 0.8 },
  },
  bothReject: {
    second_dial_delay: 2.0, total_timeout: 8,
    ext1: { mode: "reject", delay: 0.3, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "reject", delay: 0.3, reject_code: 603, late_delay: 0.8 },
  },
  timeout: {
    second_dial_delay: 1.5, total_timeout: 4.0,
    ext1: { mode: "ring", delay: 0.0, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "ring", delay: 0.0, reject_code: 486, late_delay: 0.8 },
  },
  lateCancel: {
    second_dial_delay: 1.5, total_timeout: 10,
    ext1: { mode: "delay_answer", delay: 3.0, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "answer_after_cancel", delay: 0.6, reject_code: 486, late_delay: 0.6 },
  },
  race: {
    second_dial_delay: 1.0, total_timeout: 8,
    ext1: { mode: "race_answer", delay: 2.0, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "race_answer", delay: 1.0, reject_code: 486, late_delay: 0.8 },
  },
  lateDeadline: {
    second_dial_delay: 1.0, total_timeout: 3.0,
    ext1: { mode: "answer_after_cancel", delay: 0.5, reject_code: 486, late_delay: 0.5 },
    ext2: { mode: "ring", delay: 0.0, reject_code: 486, late_delay: 0.8 },
  },
  // ⑨ 一号忙灯演示：1001 立即接听（首拨即赢家），1002 只振铃且补拨时点很晚；
  // 操作员先在上方开启忙灯订阅，看到灯变“占线”后点“挂断”，灯应回到“空闲”。
  blfDemo: {
    second_dial_delay: 8.0, total_timeout: 12.0,
    ext1: { mode: "auto", delay: 0.6, reject_code: 486, late_delay: 0.8 },
    ext2: { mode: "ring", delay: 0.0, reject_code: 486, late_delay: 0.8 },
  },
};

const TAB_LABEL = {
  web: "本端 SIP 栈",
  blf: "忙灯订阅（SUBSCRIBE/NOTIFY）",
  ext1: EXT_LABEL.ext1,
  ext2: EXT_LABEL.ext2,
};

const LAMP_TEXT = {
  unknown: "未知",
  idle: "空闲",
  busy: "占线",
};

let currentId = null;
let lastTimelineSeq = 0;
let activeTab = "web";
let sigData = { web: [], blf: [], ext1: [], ext2: [] };
let sigSignature = "";
let sigStick = true;
let timelineStick = true;
let blfSub = null;   // 一号分机忙灯订阅快照（/api/blf/state 中 key=ext1）

const timelineEl = $("#timeline");
const sigView = $("#sigView");

/* ---------------- 工具 ---------------- */
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function toast(msg, kind = "error") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  document.body.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => { el.classList.remove("show"); setTimeout(() => el.remove(), 300); }, 4200);
}

function highlightSip(text) {
  const safe = esc(text);
  const idx = safe.indexOf("\r\n");
  const nl = idx >= 0 ? idx : safe.indexOf("\n");
  if (nl < 0) return `<span class="sig-start">${safe}</span>`;
  return `<span class="sig-start">${safe.slice(0, nl)}</span>${safe.slice(nl)}`;
}

/* ---------------- 表单 ---------------- */
function extPayload(block) {
  const mode = block.querySelector('[data-field="mode"]').value;
  const delay = parseFloat(block.querySelector('[data-field="delay"]').value) || 0;
  const reject_code = parseInt(block.querySelector('[data-field="reject_code"]').value, 10) || 486;
  return { mode, delay, reject_code, late_delay: delay };
}

function buildPayload() {
  return {
    second_dial_delay: parseFloat($("#secondDelay").value) || 0,
    total_timeout: parseFloat($("#totalTimeout").value) || 12,
    ext1: extPayload(document.querySelector('.ext-config[data-ext="ext1"]')),
    ext2: extPayload(document.querySelector('.ext-config[data-ext="ext2"]')),
  };
}

function applyPresetToForm(name) {
  const p = PRESETS[name];
  if (!p) return;
  $("#secondDelay").value = p.second_dial_delay;
  $("#totalTimeout").value = p.total_timeout;
  for (const [key, cfg] of [["ext1", p.ext1], ["ext2", p.ext2]]) {
    const block = document.querySelector(`.ext-config[data-ext="${key}"]`);
    block.querySelector('[data-field="mode"]').value = cfg.mode;
    block.querySelector('[data-field="delay"]').value = cfg.delay;
    block.querySelector('[data-field="reject_code"]').value = cfg.reject_code;
  }
}

/* ---------------- 拨号 / 挂断 ---------------- */
async function startDial(payload) {
  const dialBtn = $("#dialBtn");
  dialBtn.disabled = true;
  try {
    const r = await fetch("/api/dial", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!r.ok) {
      let detail = `HTTP ${r.status}`;
      try { const e = await r.json(); detail = e.detail || detail; } catch (_) { /* ignore */ }
      throw new Error(detail);
    }
    const data = await r.json();
    currentId = data.session_id;
    lastTimelineSeq = 0;
    timelineEl.innerHTML = "";
    sigData.web = [];
    sigSignature = "";
    setBanner("running", "试拨进行中…", `会话 ${currentId}`);
    $("#sessionId").textContent = currentId;
    $("#hangupBtn").disabled = false;
    switchTab("web");
    await pollSession();
  } catch (err) {
    toast(`发起试拨失败：${err.message}`);
  } finally {
    dialBtn.disabled = false;
  }
}

async function hangup() {
  if (!currentId) return;
  $("#hangupBtn").disabled = true;
  try {
    await fetch(`/api/sessions/${currentId}/hangup`, { method: "POST" });
    await pollSession();
  } catch (err) {
    toast(`挂断失败：${err.message}`);
  } finally {
    $("#hangupBtn").disabled = false;
  }
}

/* ---------------- 会话渲染 ---------------- */
const OUTCOME_TEXT = {
  connected_ext1: "接通：一号分机 1001（首个接听应答）",
  connected_ext2: "接通：二号分机 1002（首个接听应答）",
  no_answer_both_rejected: "未接通：两路分机均拒接",
  no_answer_timeout: "未接通：总时限内无人接听",
  hung_up: "通话已由值班台挂断",
};

function setBanner(cls, text, outcome) {
  const banner = $("#statusBanner");
  banner.className = `status-banner ${cls}`;
  $("#statusText").textContent = text;
  $("#outcomeText").textContent = outcome || "";
}

function renderSession(s) {
  $("#elapsed").textContent = `${s.elapsed.toFixed(1)}s`;
  $("#sessionId").textContent = s.id;

  // 横幅
  if (s.status === "connected") {
    const winnerName = s.winner === "A" ? "一号分机 1001" : "二号分机 1002";
    setBanner("connected", `✅ 已接通 ${winnerName}`, OUTCOME_TEXT[s.outcome] || "");
    $("#hangupBtn").disabled = false;
  } else if (s.status === "failed") {
    setBanner("failed", "⛔ 未接通", OUTCOME_TEXT[s.outcome] || "");
    $("#hangupBtn").disabled = true;
  } else if (s.status === "ended") {
    setBanner("ended", "📴 已结束", OUTCOME_TEXT[s.outcome] || "");
    $("#hangupBtn").disabled = true;
  } else {
    setBanner("running", "📞 试拨进行中…",
      `补拨时点 ${s.params.second_dial_delay}s · 总时限 ${s.params.total_timeout}s`);
    $("#hangupBtn").disabled = false;
  }

  // 路状态 chips
  for (const slot of ["A", "B"]) {
    const leg = s.legs[slot];
    const chip = $(`#chip-${slot}`);
    chip.className = `leg-chip s-${leg.state}`;
    chip.querySelector(".leg-state").textContent =
      leg.state_label + (leg.status ? ` ${leg.status}` : "");
  }

  // 时间线增量追加
  const stick = timelineStick;
  for (const ev of s.timeline) {
    if (ev.seq <= lastTimelineSeq) continue;
    lastTimelineSeq = ev.seq;
    const li = document.createElement("li");
    li.className = `tl-item level-${ev.level} kind-${ev.kind}`;
    const slotCell = ev.slot
      ? `<span class="tl-slot ${ev.slot}">${ev.slot}路</span>`
      : `<span class="tl-slot"></span>`;
    li.innerHTML =
      `<span class="tl-t">+${Number(ev.t).toFixed(2)}s</span>${slotCell}` +
      `<span class="tl-text">${esc(ev.text)}</span>`;
    timelineEl.appendChild(li);
  }
  if (stick) timelineEl.scrollTop = timelineEl.scrollHeight;

  // 本端 SIP 日志
  sigData.web = s.sip_log || [];
  $("#count-web").textContent = sigData.web.length;
  renderSigIfChanged();
}

async function pollSession() {
  if (!currentId) return;
  try {
    const r = await fetch(`/api/sessions/${currentId}`);
    if (r.ok) renderSession(await r.json());
  } catch (_) { /* 轮询容错 */ }
}

/* ---------------- 分机信令 ---------------- */
async function pollExtension(key) {
  try {
    const r = await fetch(`/api/extensions/${key}/signaling?limit=400`);
    if (!r.ok) return;
    const data = await r.json();
    sigData[key] = data.events || [];
    $(`#count-${key}`).textContent = sigData[key].length;
    renderSigIfChanged();
  } catch (_) { /* 轮询容错 */ }
}

function sigSignatureForTab() {
  const entries = sigData[activeTab] || [];
  const last = entries[entries.length - 1];
  return `${activeTab}|${entries.length}|${last ? (last.id ?? last.t) + ":" + (last.text || "").length : 0}`;
}

function renderSigIfChanged() {
  const sig = sigSignatureForTab();
  if (sig === sigSignature) return;
  sigSignature = sig;
  renderSig();
}

function renderSig() {
  const entries = sigData[activeTab] || [];
  if (!entries.length) {
    sigView.innerHTML = `<div class="sig-empty">暂无信令报文。<br/>发起试拨${activeTab === "blf" ? "并开启忙灯订阅" : ""}后，这里会实时显示${TAB_LABEL[activeTab] || activeTab}的完整报文。</div>`;
    return;
  }
  const stick = sigStick;
  const shown = entries.slice(-80);
  sigView.innerHTML = shown.map((e) => {
    const time = (activeTab === "web" || activeTab === "blf")
      ? `+${Number(e.t || 0).toFixed(2)}s`
      : esc(e.time || "");
    const note = e.note ? `<span class="sig-note">${esc(e.note)}</span>` : "";
    const dirTag = e.dir === "send"
      ? "发送 →"
      : e.dir === "drop"
        ? "✕ 故障丢弃"
        : "← 接收";
    return `<div class="sig-msg dir-${e.dir}">` +
      `<div class="sig-head">` +
      `<span class="dir-tag">${dirTag}</span>` +
      `<span class="sig-time">${time}</span>` +
      `<span class="sig-peer">${esc(e.peer || "")}</span>${note}` +
      `</div><pre class="sig-raw">${highlightSip(e.text || "")}</pre></div>`;
  }).join("");
  if (stick) sigView.scrollTop = sigView.scrollHeight;
}

function switchTab(tab) {
  activeTab = tab;
  sigSignature = "";
  $$(".sig-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  renderSig();
}

/* ---------------- 一号分机忙灯（BLF） ---------------- */
function blfSetButtons() {
  const sub = blfSub;
  const alive = !!sub && (sub.status === "subscribing" || sub.status === "active");
  $("#blfSubscribeBtn").disabled = alive;
  $("#blfUnsubBtn").disabled = !alive;
  $("#blfSubscribeBtn").textContent = alive ? "🔔 订阅中…" : "🔔 开启忙灯订阅";
}

function renderBlf() {
  const sub = blfSub;
  const lampEl = $("#blfLamp");
  const textEl = $("#blfStateText");
  const verEl = $("#blfVersion");
  const metaEl = $("#blfMeta");
  const evEl = $("#blfEvents");
  blfSetButtons();

  if (!sub) {
    lampEl.className = "blf-lamp lamp-unknown";
    textEl.textContent = "未知 · 尚未订阅";
    verEl.textContent = "NOTIFY v—";
    metaEl.textContent = "订阅未开启。值班员可在试拨前开启短时订阅，先看 1001 空闲，再拨号演示占线/回闲。";
    evEl.innerHTML = "";
    return;
  }

  lampEl.className = `blf-lamp lamp-${sub.lamp || "unknown"}`;
  let stateText;
  if (sub.status === "expired") {
    stateText = "未知 · 订阅已到期";
  } else if (sub.status === "unsubscribed") {
    stateText = "未知 · 已退订";
  } else if (sub.status === "replaced") {
    stateText = "未知 · 订阅已被新订阅替换";
  } else if (sub.lamp === "busy") {
    stateText = `占线中 · ${sub.name} ${sub.number}（dialog confirmed）`;
  } else if (sub.lamp === "idle") {
    stateText = `空闲 · ${sub.name} ${sub.number}` +
      (sub.dialog_state && sub.dialog_state !== "terminated" ? `（dialog ${sub.dialog_state}）` : "");
  } else {
    stateText = "订阅中 · 等待首份 NOTIFY…";
  }
  textEl.textContent = stateText;
  verEl.textContent = `NOTIFY v${sub.version == null ? "—" : sub.version}`;

  const remain = sub.expires_in == null ? "—" : `${sub.expires_in.toFixed(0)}s`;
  const ago = sub.last_notify_ago == null ? "从未" : `${sub.last_notify_ago.toFixed(1)}s 前`;
  let fault = "";
  if (sub.drop_busy_ack && !sub.fault_consumed) {
    fault = " · ⚠ 故障注入已武装：下一份占线 NOTIFY 的首个 200 将被丢弃";
  } else if (sub.fault_consumed) {
    fault = " · 🔧 已丢弃 1 次占线 NOTIFY 首个 200（分机重传补发）";
  }
  metaEl.innerHTML =
    `订阅 <code>${esc(sub.sub_id)}</code> · 有效期 ${sub.expires}s（剩余 ${remain}）` +
    ` · 最近 NOTIFY ${ago} · Call-ID <code>${esc((sub.call_id || "").slice(0, 20))}…</code>${fault}`;

  // 与信令标签页共享的报文数据
  sigData.blf = sub.sip_log || [];
  $("#count-blf").textContent = sigData.blf.length;
  renderSigIfChanged();

  // 语义事件（最近 6 条）
  const evs = (sub.events || []).slice(-6).reverse();
  evEl.innerHTML = evs.map((e) =>
    `<li class="blf-ev level-${esc(e.level)}"><span class="blf-ev-t">+${Number(e.t).toFixed(1)}s</span>` +
    `<span class="blf-ev-text">${esc(e.text)}</span></li>`).join("");
}

async function pollBlf() {
  try {
    const r = await fetch("/api/blf/state");
    if (!r.ok) return;
    const data = await r.json();
    blfSub = (data.subscriptions || []).find((s) => s.key === "ext1") || null;
    renderBlf();
  } catch (_) { /* 轮询容错 */ }
}

async function blfSubscribe() {
  const expires = parseInt($("#blfExpires").value, 10) || 30;
  const drop = $("#blfFault").checked;
  $("#blfSubscribeBtn").disabled = true;
  try {
    const r = await fetch("/api/blf/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: "ext1", expires, drop_busy_ack: drop }),
    });
    if (!r.ok) {
      let detail = `HTTP ${r.status}`;
      try { const e = await r.json(); detail = e.detail || detail; } catch (_) { /* ignore */ }
      throw new Error(detail);
    }
    blfSub = await r.json();
    renderBlf();
    toast(drop ? "忙灯订阅已开启（故障注入武装）：等待首份 NOTIFY…" : "忙灯订阅已开启：等待分机首份 dialog-info…", "ok");
  } catch (err) {
    toast(`开启忙灯订阅失败：${err.message}`);
    blfSetButtons();
  }
}

async function blfUnsubscribe() {
  try {
    const r = await fetch("/api/blf/unsubscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: "ext1" }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    blfSub = await r.json();
    renderBlf();
    toast("已发送 Expires:0 退订，忙灯置未知", "ok");
  } catch (err) {
    toast(`退订失败：${err.message}`);
  }
}

async function blfFaultToggle() {
  const armed = $("#blfFault").checked;
  if (!blfSub || (blfSub.status !== "active" && blfSub.status !== "subscribing")) return;
  try {
    const r = await fetch("/api/blf/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: "ext1", drop_busy_ack: armed }),
    });
    if (r.ok) { blfSub = await r.json(); renderBlf(); }
  } catch (_) { /* 轮询会纠正 */ }
}

/* ---------------- 初始化 ---------------- */
async function loadState() {
  try {
    const r = await fetch("/api/state");
    const st = await r.json();
    $("#sipListen").textContent = `SIP/UDP ${st.sip_listen}`;
    for (const ext of st.extensions) {
      const el = $(`#target-${ext.key}`);
      if (el) el.textContent = `${ext.number} @ ${ext.sip_target}`;
    }
  } catch (_) {
    $("#sipListen").textContent = "SIP 状态未知";
  }
}

async function healthCheck() {
  try {
    const r = await fetch("/api/healthz");
    const ok = r.ok;
    const el = $("#webHealth");
    el.textContent = ok ? "Web 在线" : "Web 异常";
    el.classList.toggle("ok", ok);
  } catch (_) {
    const el = $("#webHealth");
    el.textContent = "Web 离线";
    el.classList.remove("ok");
  }
}

$("#dialBtn").addEventListener("click", () => startDial(buildPayload()));
$("#hangupBtn").addEventListener("click", hangup);
$("#blfSubscribeBtn").addEventListener("click", blfSubscribe);
$("#blfUnsubBtn").addEventListener("click", blfUnsubscribe);
$("#blfFault").addEventListener("change", blfFaultToggle);
$$(".sig-tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
$$(".preset-grid .btn").forEach((b) => b.addEventListener("click", () => {
  applyPresetToForm(b.dataset.preset);
  startDial(buildPayload());
}));
sigView.addEventListener("scroll", () => {
  sigStick = sigView.scrollTop + sigView.clientHeight >= sigView.scrollHeight - 80;
});
timelineEl.addEventListener("scroll", () => {
  timelineStick = timelineEl.scrollTop + timelineEl.clientHeight >= timelineEl.scrollHeight - 40;
});

loadState();
healthCheck();
pollBlf();
setInterval(pollSession, 700);
setInterval(pollBlf, 1000);
setInterval(() => { pollExtension("ext1"); pollExtension("ext2"); }, 1200);
pollExtension("ext1");
pollExtension("ext2");
