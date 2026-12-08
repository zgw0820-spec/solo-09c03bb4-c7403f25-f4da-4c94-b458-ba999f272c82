# 维修值班台 · FastAPI SIP/UDP 双分机试拨页

给维修值班台用的信令试拨演示：FastAPI 页面作为 SIP/UDP 主叫（UAC），按“先拨 1001、
补拨 1002”的策略呼叫两部模拟分机；首个接听应答决定接通哪一路，落选路按 SIP 规则
CANCEL 或 ACK+BYE。Docker Compose 一键启动 **网页 + 两部可配置行为的模拟分机**，
页面可实时查看本端与每部分机“实收/实发”的完整 SIP 报文。

2026-12-08 新增**一号分机 1001 忙灯（BLF）**：值班员可在试拨前开启短时订阅，
Web 经 SIP/UDP 发 `SUBSCRIBE`（`Event: dialog`），分机用 `NOTIFY` 回送完整
RFC 4235 `dialog-info`；接听 ACK 后灯红（占线）、对应 BYE 后灯绿（空闲），
支持首报乱序、NOTIFY 漏确认重传补发、旧版本通知去旧、订阅到期未知与故障注入。

> 范围：**仅信令演示**。INVITE/200/ACK/CANCEL/BYE 与 SUBSCRIBE/NOTIFY 全流程
> 真实走 UDP，但不协商、不传输任何 RTP/媒体（报文不带 SDP）。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 试拨页 | `web/app/main.py` + `web/app/static/`（原生 JS，无构建步骤） |
| SIP/UDP 呼叫两部分机 | 自研最小 SIP 栈 `sipkit/sipmsg.py` + `web/app/sip_endpoint.py`（asyncio UDP） |
| 先拨第一部，未接通时在设定补拨时点拨第二部 | `DialManager._second_dial_timer`：首拨 A(1001) 后按 `second_dial_delay` 定时拨 B(1002)；A 提前拒接则立即提前补拨 |
| 一路拒接，另一路仍可接听 | 两路独立 `Leg` 状态机；任一路终态失败不影响另一路；A 拒接触发提前补拨 B |
| 总时限内首个接听应答决定接通哪部 | `_on_answer` 在会话 `running` 且 `winner_slot is None` 时决胜，置 `connected` 并记录赢家 |
| 撤销仍在振铃的一路 | 对 INVITE 未终态的落败路发 `CANCEL`（复用 INVITE 顶层 Via branch、同 CSeq 号、方法改 CANCEL） |
| 每份接听应答都回 ACK | 每个 200 OK（含重复/迟到）都发 ACK；2xx 的 ACK 用新 Via branch、送往 200 的 Contact |
| 同一落选对话只发起一次 BYE | `Leg.bye_sent` 标志 + `_send_bye` 幂等守卫；已接听的落选路 ACK 后仅 BYE 一次 |
| 两路拒接或总时限无人接听 → 未接通 | 双拒即时 `no_answer_both_rejected`；总时限 `no_answer_timeout` 并撤销在途路 |
| 迟到接听仍按落选处理 | 收信 worker 常驻、Call-ID 全局索引；会话结束后的 200 仍 ACK + 唯一 BYE，并记 `late_answer` 事件 |
| Docker Compose 启动网页与两部模拟分机 | `docker-compose.yml` 三个服务 `web`/`ext1`/`ext2`，均带 healthcheck |
| 分机可拒接/延迟接听/撤销后应答 | `ext/sim_extension.py` 五种（+竞速测试）模式，HTTP `/mode` 热配置 |
| 查看各分机实收信令 | 分机内置信令日志 `GET /signaling`；Web 代理 `/api/extensions/{key}/signaling`；页面三个信令标签页 |
| 交付前核对并试拨关键场景 | `scripts/selftest.py` 8 个场景 118 条断言全过；另有 jsdom 页面冒烟（见第 7 节） |
| **试拨前开启一号 1001 短时忙灯订阅** | 页面左侧顶部“一号分机 1001 · 忙灯”卡片：时长 10/30/60/180/300s、开启/退订、故障勾选；后端 `web/app/blf.py` `BlfManager` + `POST /api/blf/subscribe` |
| **服务端经 SIP/UDP 发 SUBSCRIBE，分机用 dialog 事件 NOTIFY 回完整 dialog-info** | Web 构造 `SUBSCRIBE`（`Event: dialog`、`Accept: application/dialog-info+xml`、`Expires`、独立 Call-ID/From tag/Via branch）；分机 `on_subscribe`/`_build_dialog_info` 生成 RFC 4235 文档（`state="full"`、每份 `version` 递增、含全部 dialog 与 `<state>`） |
| **首份 NOTIFY 先于 SUBSCRIBE 的 200 到达，忙灯仍显示初始状态** | 订阅在发送 SUBSCRIBE **之前**按 Call-ID 注册进 `by_call`，收信 worker 把非试拨 Call-ID 报文路由给 `BlfManager`，NOTIFY 处理不依赖 200；ext1 在 Compose 与 `run_local.sh` 中均设 `NOTIFY_INITIAL_FIRST=1`，刻意按 NOTIFY→200 顺序首发（实测日志 NOTIFY 下标 1 < 200 下标 3） |
| **分机收到接听 ACK 后报占线；收到对应 BYE 后报空闲** | 分机 `on_ack` 用 Via branch 区分“对 200 的对话内 ACK（新 branch）”与“对非 2xx 的事务 ACK（复用 INVITE branch）”，前者置 `confirmed` 并发 confirmed NOTIFY；`on_bye` 回 200 后置 `terminated` 并发收尾 NOTIFY；Web 映射 `confirmed→占线`，其余→空闲 |
| **网页可让服务端漏回占线通知的首个 200** | 忙灯卡片故障勾选（或订阅时 `drop_busy_ack=true`、`POST /api/blf/settings` 热武装）；Web 对“占线新版本 NOTIFY”的第一个 200 只记 `dir=drop` 日志不发出，且一次性消费 |
| **分机补发未确认通知；挂断后忙灯仍回空闲** | 分机 `NotifyJob`：未收到匹配 CSeq 的 2xx 时按 T1=0.5s 起倍增（0.5→1→2→4s）重发**同一字节**（同 Via branch/CSeq/version）；Web 对重传副本正常回 200；丢包只针对占线首报一次，挂断的 idle NOTIFY 正常确认（实测同组发送 2 次、间隔 0.500s） |
| **迟到或重传的旧通知不能盖掉新状态** | Web 按 dialog-info `version` 单调应用：同版本重传只回 200/记 `notify_retransmit`；更旧版本记 `notify_stale` 并忽略；自测向活动订阅注入 v=当前-1 的 terminated NOTIFY，灯保持 busy、版本不回退 |
| **订阅到期显示未知，旧通知不能再更新忙灯** | Web 到期任务置 `expired/unknown`；到期/退订/被新订阅替换后 NOTIFY 事务上仍回 200（帮分机停重传）但不应用状态（`notify_after_end`）；6s 到期后注入 `version=9999` 的 confirmed NOTIFY，灯仍 unknown |
| **忙灯改动交付前实测** | 新增 `scripts/blf_selftest.py`：单元 6 + A–F 六组共 **62 条断言，连跑两轮全过**；原 `scripts/selftest.py` **118 条回归全过**；jsdom 24 驱动真实页面完整操作 **13/13**（见第 5.3 节） |

## 2. 目录结构

```
.
├── docker-compose.yml          # 三服务编排（web + ext1 + ext2）
├── .gitignore
├── sipkit/                     # 两端共用的极简 SIP 报文库（纯标准库）
│   ├── __init__.py
│   └── sipmsg.py               # 解析/序列化、Via/From/To/Contact 参数工具
├── web/                        # FastAPI 试拨页（容器 web）
│   ├── Dockerfile
│   ├── requirements.txt        # fastapi + uvicorn
│   └── app/
│       ├── main.py             # 路由：页面、/api/dial、会话快照、挂断、分机信令代理、/api/blf/*
│       ├── config.py           # 环境变量/分机目标配置
│       ├── models.py           # DialRequest / ExtBehavior / Blf* 请求校验
│       ├── sip_endpoint.py     # asyncio UDP 传输
│       ├── orchestrator.py     # 两路对话状态机、定时器、决胜与撤销/BYE 规则；非试拨报文路由给 blf
│       ├── blf.py              # 一号忙灯：SUBSCRIBE 订阅、dialog-info 解析/版本去旧/到期/丢包故障注入
│       ├── ctrl_http.py        # 访问分机控制接口的标准库 HTTP 工具
│       └── static/             # index.html / app.js / styles.css
├── ext/
│   ├── Dockerfile
│   └── sim_extension.py        # 模拟分机：SIP/UDP UAS + SUBSCRIBE 服务 + NOTIFY(dialog-info)/重传 + HTTP 控制 + 信令日志（纯标准库）
└── scripts/
    ├── run_local.sh            # 无 Docker 时本机一键起三进程（测试端口 5061/5062/15060/8000）
    ├── selftest.py             # 8 场景端到端断言（仅标准库 + sipkit）
    └── blf_selftest.py         # 忙灯专项：订阅/乱序首报/正常忙闲/漏回重传/旧通知去旧/到期未知/退订（62 断言）
```

## 3. 用 Docker Compose 启动（推荐交付方式）

```bash
docker compose up --build
```

启动后：

- 试拨页：<http://localhost:8000>
- 分机一控制/信令直连：<http://localhost:8081/state>、<http://localhost:8081/signaling>
- 分机二控制/信令直连：<http://localhost:8082/state>、<http://localhost:8082/signaling>
- 健康检查：<http://localhost:8000/api/healthz>、`http://localhost:8081/healthz`、`http://localhost:8082/healthz`

| 服务 | 容器内 SIP/UDP | 容器内 HTTP 控制 | 宿主机映射 |
| --- | --- | --- | --- |
| `web`（FastAPI） | 5060 | 8000（FastAPI 本身） | `8000:8000`、`15060:5060/udp` |
| `ext1`（1001 一号分机） | 5060 | 8080 | `8081:8080`、`15061:5060/udp` |
| `ext2`（1002 二号分机） | 5060 | 8080 | `8082:8080`、`15062:5060/udp` |

容器网络内 Web 用服务名 `ext1:5060`、`ext2:5060` 呼叫；分机 200 的 Contact 宣告为
`ext1:5060` / `ext2:5060`，保证 ACK/BYE 回到正确对话。

### 页面操作

1. 左侧设置**补拨时点**（默认 3s）与**总时限**（默认 12s）。
2. 分别选择两部模拟分机的行为：
   - `只振铃不接`：回 100/180，直到被 CANCEL（回 200(CANCEL)+487(INVITE)）；
   - `立即接听` / `延迟接听`：100/180 后到点回 200（延迟秒数可调）；
   - `拒接`：到点回 486/603/480/503（码可选）；
   - `撤销后迟到接听`：收到 CANCEL 后再等“延迟秒数”向 INVITE 发 200；
   - `同步竞速接听`：到点无条件发 200（用于确定性构造双应答竞争）。
3. 点**开始试拨**；或直接点 8 个**关键场景一键演示**按钮（会自动填参并发起）。
4. 右侧看事件时间线、A/B 路状态 chip；下方四个标签页分别查看
   **本端 SIP 栈**、**忙灯订阅**（Web 侧 SUBSCRIBE/NOTIFY/200，含故障丢弃记录）、
   **分机一 1001 实收**、**分机二 1002 实收**的完整报文（约 1s 刷新）。
5. 接通后可点**挂断**，向赢家发 BYE，分机标签页可看到 BYE/200。

### 一号 1001 忙灯（BLF）页面操作（本次新增）

1. 页面左上方“**一号分机 1001 · 忙灯**”卡片选择订阅时长（默认 30s；可选 10s 用于看到期），
   点 **🔔 开启忙灯订阅**。卡片灯初始为灰色“未知/订阅中”，收到首份 NOTIFY 后变绿
   “**空闲**”（ext1 按 Compose/本机脚本配置会让首份 NOTIFY 先于 SUBSCRIBE 的 200 到达）。
2. 保持订阅，把一号分机行为设为 `立即接听`（或直接点新预设 **⑨ 一号忙灯演示**，
   它自动把 1001 设为 0.6s 接听、1002 只振铃且补拨时点 8s），点**开始试拨**。
3. 1001 回 200、Web 回接听 ACK 后，分机发 `confirmed` NOTIFY，忙灯变红闪烁“**占线中**”，
   右侧横幅同时显示“✅ 已接通 一号分机 1001”。
4. 点**挂断**：Web 向 1001 发 BYE，分机回 200 并发 `terminated` NOTIFY，忙灯恢复绿色“空闲”。
5. **漏回确认演示**：开启订阅前勾选“**故障注入：让本端漏回占线 NOTIFY 的首个 200**”
   （订阅进行中也可勾选/取消，会即时 `POST /api/blf/settings` 武装）。拨号接听后忙灯照样
   立即变红；在“忙灯订阅”标签可看到一条红色“✕ 故障丢弃”的 `SIP/2.0 200 OK (NOTIFY)`
   记录；分机一标签可看到同一 NOTIFY（同 CSeq/Via branch）在约 0.5s 后重发一次，
   随后收到 200；挂断后灯仍正常回绿。
6. 把订阅时长选为 **10 秒**（或自测用 6s），不操作等到期：灯变灰“**未知 · 订阅已到期**”，
   此后任何迟到/重传 NOTIFY 都不再改灯。点**退订**则立即发 `Expires: 0` SUBSCRIBE 并置未知。

### HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 试拨页 |
| GET | `/api/state` | 分机目标、SIP 监听地址、可选行为 |
| POST | `/api/dial` | 发起试拨，body 为 `DialRequest`，返回 `{session_id}` |
| GET | `/api/sessions/{id}` | 会话快照：状态/结果/各路状态/时间线/本端 SIP 日志 |
| POST | `/api/sessions/{id}/hangup` | 挂断赢家（或提前结束在途路） |
| GET | `/api/extensions/{key}/signaling?limit=400` | 代理分机信令日志（`ext1`/`ext2`） |
| POST | `/api/extensions/{key}/reset` | 清空分机信令日志 |
| GET | `/api/blf/state` | 忙灯订阅快照列表：灯态 `unknown/idle/busy`、status、version、剩余有效期、BLF 事件与本端 BLF 报文日志 |
| POST | `/api/blf/subscribe` | 开启/重建订阅，body `{key:"ext1", expires:60, drop_busy_ack:false}`，返回该订阅快照（含 `call_id`） |
| POST | `/api/blf/unsubscribe` | 主动退订（发 `Expires:0` SUBSCRIBE），body `{key:"ext1"}` |
| POST | `/api/blf/settings` | 故障开关热更新 `{key:"ext1", drop_busy_ack:true}`（true 重新武装一次性丢包） |
| GET | `/api/healthz` | 健康检查 |

`POST /api/dial` 示例：

```json
{
  "second_dial_delay": 2.0,
  "total_timeout": 10.0,
  "ext1": {"mode": "ring", "delay": 0.0, "reject_code": 486, "late_delay": 0.8},
  "ext2": {"mode": "auto", "delay": 0.4, "reject_code": 486, "late_delay": 0.8}
}
```

发起时 Web 会先调用分机 `POST /reset`（清空旧日志）与 `POST /mode`（下发本次行为），
因此每次试拨的分机信令面板只对应本次场景。

## 4. 信令时序（标准补拨场景实测）

```
Web(UAC, :15060)                ext1/1001 (:5061)          ext2/1002 (:5062)
   |-- INVITE A (Call-ID cA, branch bA) ------>|
   |<-- 100 Trying ----------------------------|
   |<-- 180 Ringing (To;tag=t1) ---------------|
   |                                           |
   |        ... 2.0s 补拨时点 ...              |
   |-- INVITE B (Call-ID cB, branch bB) ------------------>|
   |<-- 100 / 180 (To;tag=t2) -----------------------------|
   |<-- 200 OK (Contact: 1002@...:5062) -------------------|   t≈2.4s 首接听=B
   |-- ACK B (新 branch, CSeq 1 ACK, To;tag=t2) ---------->|   每份应答都 ACK
   |   决胜 connected_ext2                                    |
   |-- CANCEL A (复用 branch bA, CSeq 1 CANCEL) -->|
   |<-- 200 OK (CANCEL) ------------------------|
   |<-- 487 Request Terminated (INVITE) --------|
   |-- ACK A (复用 branch bA, CSeq 1 ACK) ----->|   事务层 ACK
   |
   |  （点挂断）
   |-- BYE B (CSeq 2 BYE, To;tag=t2) --------------------->|
   |<-- 200 OK (BYE) --------------------------------------|
```

迟到应答竞争场景（场景 6/7/8）中，落败路的第二个 200 到达后：

```
Web -> 落败路: ACK（对 200）
Web -> 落败路: BYE（CSeq 递增，bye_sent 守卫，全程仅一次）
落败路 -> Web: 200 OK (BYE)
```

## 5. 一号分机忙灯（BLF）：SUBSCRIBE / NOTIFY dialog-info（2026-12-08 新增）

### 5.1 信令时序（正常收报 + 漏回确认两条路径）

```
值班页(Web/UAC, :15060 本机 / web:5060 容器)        ext1/1001 (:5061 本机 / ext1:5060 容器)
   |  点“开启忙灯订阅”（Expires=30，可选故障武装）
   |-- SUBSCRIBE (Call-ID sub-cid, CSeq 1 SUBSCRIBE, Event: dialog,
   |               Accept: application/dialog-info+xml, Expires=30,
   |               From;tag=web-tag, Contact=dutydesk@web:5060) ------>|
   |                                                                  | 建订阅，生成 notifier tag
   |<-- NOTIFY v1 (dialog-info state=full, 无 confirmed dialog) ------|  （NOTIFY_INITIAL_FIRST=1：
   |-- 200 OK (NOTIFY, 拷贝 Via/To/CSeq) --------------------------->|   首报先于 200 发出）
   |<-- 200 OK (SUBSCRIBE, To;tag=ext-tag, Expires=30) ---------------|
   |  忙灯 = 空闲（初始状态；NOTIFY 与 200 谁先到都已正确渲染）
   |
   |  点⑨预设/开始试拨：INVITE 1001 → 1001 延迟 0.6s 回 200
   |-- ACK（对 200 的对话内 ACK，新 Via branch，To;tag=ext-tag）------>|  分机据此置 confirmed
   |<-- NOTIFY v2 (dialog-info: <dialog><state>confirmed</state>) ----|
   |   正常路径：-- 200 OK (NOTIFY) ---------------------------------->|  忙灯 → 占线（红闪）
   |   故障路径（勾选漏回首个 200）：Web 记录 dir=drop，**不发 200**
   |                                                                  |  T1=0.5s 未确认 -> 重传同一 NOTIFY
   |<-- NOTIFY v2 重传（同 branch/CSeq/version/字节，0.500s 后）------|
   |-- 200 OK (NOTIFY，对重传副本正常确认) --------------------------->|  重传停止；忙灯始终占线
   |
   |  点“挂断”
   |-- BYE (CSeq 2 BYE, 完整对话 tag) ------------------------------->|
   |<-- 200 OK (BYE) --------------------------------------------------|  分机置 terminated
   |<-- NOTIFY v3 (dialog-info: <state>terminated</state> 或空 dialog) -|
   |-- 200 OK (NOTIFY) ----------------------------------------------->|  忙灯 → 空闲（绿）
   |
   |  （可选）10s 到期：Web 到期任务置 unknown；分机到期也发 terminated NOTIFY
   |   到期/退订/被新订阅替换后到达的 NOTIFY：Web 仍回 200，但不再改灯
```

### 5.2 状态与 freshness 规则（全部在 `web/app/blf.py` + `ext/sim_extension.py` 实现）

- **灯态三值**：`unknown`（灰：未订阅/订阅中尚无 NOTIFY/到期/退订/被替换）、
  `idle`（绿：active 且 dialog-info 中无 `confirmed` 对话，含 trying/early/terminated/空）、
  `busy`（红闪：存在 `<state>confirmed</state>`，即分机已收到接听 ACK）。
- **乱序首报**：`BlfManager.subscribe` 在发送 SUBSCRIBE 前就把订阅按 Call-ID 登记；
  `DialManager.handle_message` 对试拨 Call-ID 索引未命中的报文调用
  `BlfManager.handle_message`。因此先到的 NOTIFY 不需要等待 SUBSCRIBE 200。
- **版本去旧**：每份 NOTIFY 的 dialog-info 带单调 `version`（分机每发一份 +1，
  重传不递增）。Web 只接受 `version > 已应用版本` 的通知；同版本副本按重传处理
  （回 200、不改灯、记 `notify_retransmit`）；更旧版本记 `notify_stale` 并忽略。
- **重传补发**：分机每个 NOTIFY 挂一个 `NotifyJob` 守护线程，等待匹配 CSeq 的
  2xx；超时按 0.5s 起倍增重发**序列化后的同一字节**（Via branch/CSeq/body 全同），
  最多 10 次；收到 200 即停止。Web 对所有 NOTIFY（含旧版本、到期后）都回 200，
  仅故障注入的“占线新版本首个事务”例外一次。
- **到期/退订**：Web 按请求 `Expires` 起定时器，到期置 `expired/unknown`；
  退订发 `Expires: 0` 的同对话 SUBSCRIBE（同 Call-ID/From tag/To tag、CSeq+1、
  新 Via branch）并立即置 unknown。终结态订阅收到 NOTIFY 只 ACK 不应用。
- **故障注入**：`drop_busy_ack` 武装后，仅对“下一份携带 confirmed 的**新版本**
  NOTIFY”丢弃其首个 200（快照日志中以 `dir:"drop"` + 红色“✕ 故障丢弃”呈现），
  标志一次性消费；重传副本与后续 idle NOTIFY 的 200 均正常。

### 5.3 实测结果（2026-12-08，本机三进程 + 真实 UDP 环回；代码与 Compose 同一份）

沙箱仍无 `docker`/守护进程且无 root（与上一版交付相同），故按 README 第 6 节用
`scripts/run_local.sh` 起等价拓扑（Web HTTP :8000、SIP/UDP 127.0.0.1:15060；
ext1 SIP :5061/HTTP :8081 且 `NOTIFY_INITIAL_FIRST=1`；ext2 :5062/:8082）实测，
并对 `docker-compose.yml` 做了 YAML 解析、Compose 构建上下文/`COPY` 源存在性、
全部环境变量接线的结构化核对（无问题）。

| 验证 | 命令/方式 | 结果 |
| --- | --- | --- |
| 试拨主流程无回归 | `python3 scripts/selftest.py` | **118/118 断言通过，退出码 0**（8 场景全过） |
| 忙灯专项（第一轮） | `python3 scripts/blf_selftest.py` | **62/62 通过**：单元 6 + 页面 API 4 + B 订阅乱序 10 + C 正常忙闲 13 + D 漏回重传/去旧 19 + E 到期 6 + F 退订 4 |
| 忙灯专项（第二轮，重复） | 同上 | **62/62 通过，退出码 0**（可重复） |
| 真实页面 DOM 交互 | jsdom 24 加载运行中的 `http://127.0.0.1:8000/`，驱动点击 | **13/13 通过，无页面脚本错误**：开订阅→lamp-idle→点⑨预设→横幅“已接通 一号分机 1001”+lamp-busy→挂断→lamp-idle+“已结束”→忙灯标签渲染 SUBSCRIBE/NOTIFY/dialog-info（计数 8）→ext1 标签含 INVITE/BYE |
| 真实报文人工核对 | 导出 ext1 `/signaling` 转录 | 故障轮 confirmed NOTIFY `CSeq=4`/同 branch 在 `03:35:00.353` 首发、`.853` 重传（间隔 **0.500s**、字节同组计数 2），首个 200 缺席、重传后 `.853` 收到 200；挂断 idle `CSeq=5 v5 terminated` 一次确认；6s 到期订阅首报 NOTIFY(id14) 先于 SUBSCRIBE 200(id15)；被替换旧订阅的 180s 到期 NOTIFY(`CSeq=6`) 仍收到 Web 200 且不影响当前灯 |

`scripts/blf_selftest.py` 的 62 条断言覆盖：dialog-info XML 解析/映射/坏 XML 容错；
页面控件与静态资源；订阅创建与初始 idle；**NOTIFY 下标早于 SUBSCRIBE 200** 的顺序断言；
正常拨号接听→busy（`dialog_state=confirmed`、ext 发出 confirmed NOTIFY、收到 ACK）；
挂断→idle（会话 ended/closed、ext 实收 1×BYE/回 200/发 terminated NOTIFY）；
故障武装→busy 仍即时成立→`fault_consumed`/`notify_ack_dropped`/`dir=drop`；
ext 侧同事务 NOTIFY 组发送≥2 且重传间隔≥0.4s；Web 侧收 ≥2 次 NOTIFY、恰 1 条 drop、
重传副本有 1 个 send 200；**活动订阅注入低版本 terminated NOTIFY 并收到 200**，
灯保持 busy、版本不回退、记 `notify_stale`；挂断后回 idle 且全程仅 1 次丢包；
6s 到期→unknown，注入 `v=9999 confirmed` 仍 unknown 且记 `notify_after_end`；
主动退订→unknown 且 Web 日志含 `Expires: 0` SUBSCRIBE。

复跑方式（先 `scripts/run_local.sh` 起服务，另开终端）：

```bash
python3 scripts/blf_selftest.py            # 忙灯专项 62 断言
python3 scripts/selftest.py                # 原试拨 8 场景 118 断言（回归）
# 可选环境变量：WEB_BASE / EXT1_HTTP / WEB_SIP_HOST / WEB_SIP_PORT
```

## 6. 本机无 Docker 时的运行方式（本次实测采用）

当前交付沙箱没有 `docker`/`podman` 且无 root，无法运行 Docker 守护进程；
为完成交付前实测，用与 Compose 完全相同的代码和等价环境变量在本机直跑三个进程
（端口布局改为宿主本地端口，拓扑一致）：

```bash
# 一次性安装依赖（系统 Python 3.11，pip 用户级安装）
python3 -m pip install --user --break-system-packages 'fastapi>=0.115,<1.0' 'uvicorn[standard]>=0.30'

# 启动 Web + ext1 + ext2（脚本前台跑 Web，后台起两个分机，Ctrl-C 全部清理）
scripts/run_local.sh
#   Web HTTP http://127.0.0.1:8000   Web SIP/UDP 127.0.0.1:15060
#   ext1(1001) SIP/UDP 127.0.0.1:5061  HTTP http://127.0.0.1:8081  (NOTIFY_INITIAL_FIRST=1)
#   ext2(1002) SIP/UDP 127.0.0.1:5062  HTTP http://127.0.0.1:8082
```

另开终端跑自测（先原试拨回归，再忙灯专项）：

```bash
python3 scripts/selftest.py        # 8 场景 118 断言；可选环境变量 WEB_BASE / EXT1_HTTP / EXT2_HTTP
python3 scripts/blf_selftest.py     # 忙灯 62 断言；可选 WEB_BASE / EXT1_HTTP / WEB_SIP_HOST / WEB_SIP_PORT
```

## 7. 试拨主流程实测结果（2026-12-07 基线；2026-12-08 加忙灯后回归复跑）

> 一号忙灯（BLF）的专项实测（62 断言 ×2 轮 + jsdom 13/13 + 报文转录核对）见第 5.3 节。
> 下面是原双分机试拨 8 场景的回归结果：2026-12-08 加入 BLF 代码后在本机三进程上
> 复跑 `scripts/selftest.py`，**仍为 118 条断言全部通过（退出码 0）**，无回归。

`scripts/selftest.py` 覆盖单元往返、页面资源、8 个关键场景，**最终一轮 118 条断言全部通过（退出码 0）**：

| # | 场景 | 关键断言 | 结果 |
| --- | --- | --- | --- |
| 单元 | sipkit 报文解析/序列化/地址参数 | INVITE 往返、CRLF、To tag、host:port | ✅ 6/6 |
| 页面 | `/`、`/static/app.js`、`/static/styles.css`、`/api/state` | 200 且两个分机 | ✅ 4/4 |
| 1 | 标准补拨 + 挂断 | A 在 0s 首拨、B 在 2.007s 补拨；B 200 胜出；A 收 1×CANCEL 回 487；双方 ACK；挂断后 B 收 1×BYE 回 200，会话 ended | ✅ 27/27 |
| 2 | 一号拒接 | A 0.3s 回 486 并收 ACK；B 在 0.306s **提前补拨**（事件标注“提前补拨”），延迟 1s 接听；无 CANCEL | ✅ 14/14 |
| 3 | 二号拒接、一号延迟接 | B 在 1.511s 补拨后回 603；A 在 3.012s 回 200 胜出；一路拒接不影响另一路 | ✅ 14/14 |
| 4 | 两路拒接 | 0.406s 即判定 `no_answer_both_rejected`；ext1=486、ext2=603，均收 ACK；不发 CANCEL | ✅ 9/9 |
| 5 | 总时限未接 | deadline 事件 t=4.005s；两路各收 1×CANCEL、回 200(CANCEL)+487；本端共 2×CANCEL | ✅ 12/12 |
| 6 | 撤销后迟到应答（有赢家） | A 3s 胜出 → 对 B 的 CANCEL 早于 B 迟到 200；B 收 CANCEL、回 200(CANCEL)、再发 1×200(INVITE)；Web 对迟到 200 回 ACK 并**仅发 1×BYE**；B 最终 closed | ✅ 21/21 |
| 7 | 超时后迟到应答 | 结果仍 `no_answer_timeout`；ext1 撤销后迟到 200 → ACK → 唯一 BYE → 200；ext2 正常 487 无迟到 200 | ✅ 14/14 |
| 8 | 双路近乎同时接听 | `race_answer` 构造两路同点 200；两份 200 各收 1×ACK；竞争后合计仅 1×BYE（落选）；挂断赢家后合计 2×BYE | ✅ 11/11 |

此外用 jsdom 24 加载**运行中的真实页面**做了 DOM 冒烟（驱动脚本在临时目录，未入库）：
点击“① 标准补拨”预设后，横幅变为“✅ 已接通 二号分机 1002”，时间线渲染 15 条，
B chip 显示“已接听 200”；ext1 标签含 `CANCEL sip:1001`（7 个报文块）、
ext2 标签含 `200 OK`/`ACK sip:1002` 且无 CANCEL（5 块）、本端标签 12 块；
点挂断后状态“📴 已结束”、按钮禁用；**无任何页面脚本错误**。

人工导出的真实报文核对（节选，完整转录曾保存于测试机 `/tmp/demo-transcript.txt`）：

- INVITE 含独立 `Call-ID`、`From;tag`、`Via;branch=z9hG4bK…;rport`、`CSeq: 1 INVITE`、`Contact`、`Max-Forwards: 70`；
- CANCEL 与原 INVITE **同一 Via branch**，`CSeq: 1 CANCEL`，Request-URI/From/To/Call-ID 一致；
- 对 487 的事务 ACK 复用 INVITE Via branch、`CSeq: 1 ACK`；
- 对 200 的 ACK 使用**新 Via branch**、携带 UAS 的 To tag、发往 200 的 Contact；
- 挂断 BYE 使用 `CSeq: 2 BYE` 与完整对话 tag。

> 调试中发现并修复的两个问题（最终代码已含修复并复跑全绿）：
> 1. 场景 8 最初用两个 `delay_answer` 对齐计时，CANCEL 与第二路应答同点竞争导致
>    时序偶发，改为新增确定性的 `race_answer` 模式验证双应答决胜；
> 2. 分机 100/180 缺少原因短语映射（显示 Unknown），已补 `100 Trying`/`180 Ringing` 等。

## 8. 实现取舍与未完成项 / 限制

1. **未在本沙箱实际执行 `docker compose up`**：环境无 Docker 二进制/守护进程、无 sudo，
   也无法下载 Compose 二进制（GitHub  release 流在沙箱内停滞）。`docker-compose.yml`
   已通过 YAML 解析、Compose 构建上下文与全部 `COPY` 源存在性、环境变量/端口/健康检查
   接线的结构化核对；BLF 功能实测用 `scripts/run_local.sh` 的等价三进程拓扑完成
   （同样的 `web/app/blf.py`、`ext/sim_extension.py`、静态页，仅主机名/端口布局改为
   宿主环回）。在有 Docker 的机器上执行 `docker compose up --build` 即为交付形态；
   容器网络内 Web 用 `ext1:5060` 发 SUBSCRIBE，分机把 NOTIFY 发回 SUBSCRIBE 源地址
   （容器内即 `web:5060` 的 socket），与本机环回拓扑等价。
2. **信令栈是教学/演示级最小实现**：不支持 SIP 注册/鉴权、Digest、重定向、PRACK、
   稳定的事务层完整定时器（INVITE 仅有 T1 倍增重传兜底；NOTIFY 重传在分机侧实现）；
   UDP 环回/容器桥网络无丢包，关键流程不依赖重传（故障注入是应用层主动丢 200，
   用来确定性验证重传逻辑）。
3. **无媒体面**：INVITE/200 不带 SDP，不建立 RTP，符合“演示限于信令”；
   页面也没有真实语音。忙灯只反映信令对话状态（confirmed/terminated），
   不代表真实话机的按键/摘机硬件状态。
4. **无持久化/鉴权/多用户**：会话与 BLF 订阅都保存在 Web 进程内存（重启即失），
   单值班台演示用途；分机控制接口与 `/api/blf/*` 无认证（仅在可信 Docker 网络/本机暴露）。
5. 模拟分机是脚本化 UAS+简易 notifier，不是完整 SIP 终端：dialog-info 只包含本进程
   `state.calls` 里的呼叫 dialog（ID 用 Call-ID 截断），未实现完整的 subscription
   认证、SUBSCRIBE 刷新（re-SUBSCRIBE 仅更新有效期并回一份 NOTIFY）、
   `Subscription-State` 完整状态机与多订阅者扇出之外的策略；本期页面只订阅 ext1/1001
   （后端 `BlfManager` 按 key 结构上支持 ext2，页面未放第二个灯）。
6. 前端为原生 JS + 轮询（会话 0.7s、BLF 1s、分机信令 1.2s），未引入 WebSocket；
   超大日志只渲染最近 80 条/保留最近 250–500 条。
7. 原有的 8 个试拨场景预设与本次新增的 **⑨ 一号忙灯演示** 并存；忙灯卡片的故障勾选
   是一次性武装（消费后需取消再勾选或重新开启订阅），这是刻意做成可重复的确定性
   故障注入，而非持续丢包开关。

## 9. 本地开发命令备忘

```bash
# 语法检查
python3 -m py_compile sipkit/*.py ext/sim_extension.py web/app/*.py scripts/selftest.py scripts/blf_selftest.py
node --check web/app/static/app.js
python3 -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"

# 本机起服务（见第 6 节）
scripts/run_local.sh

# 全量试拨场景自测（原 8 场景 118 断言）
python3 scripts/selftest.py

# 一号忙灯专项自测（订阅/乱序首报/正常忙闲/漏回重传/旧通知去旧/到期未知/退订，62 断言）
python3 scripts/blf_selftest.py
```

Docker 交付形态（有 Docker 的机器）：

```bash
docker compose up --build        # 网页 http://localhost:8000；ext1 控制 http://localhost:8081
# 容器起来后，在宿主机跑忙灯专项（端口映射与 run_local 相同的 Web HTTP 8000 / SIP 15060）：
WEB_BASE=http://localhost:8000 EXT1_HTTP=http://localhost:8081 \
WEB_SIP_HOST=127.0.0.1 WEB_SIP_PORT=15060 python3 scripts/blf_selftest.py
```
