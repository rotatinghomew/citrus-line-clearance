# 包装换线的卫生覆盖与电子开工交接后端

面向包装、卫生复核、生产调度与仓班的**可反复用于新工单**的纯 Python 3.11 标准库后端。
计划员报工单/规格/计划窗口/设备路径，服务依据《车间与客户交换记录》的客户约定与卫生
证据决定能否开票；终端核票取得**开工确认**后才可开工，回执（开工/暂停/完成、包装件与
暴露时间）再与原授权核对；卫生中断、换路、复核撤回会触发“旧票可收回 / 需在制处置”的
判断，并把在制处置、选票、放行做成三项独立可查的决定；仓班转出包装件时可完整说清
“凭哪次开工确认、哪份处置与放行”。

无第三方依赖。

## 运行与核查

```sh
# 全部测试（交换格式 + 业务规则 + 真实 HTTP 链路，共 35 例）
python3 -m unittest discover -s tests -v

# 用合成样例跑完整业务故事并自检（内存态，退出码 0 = 全部约束成立）
python3 -m backend.demo

# 启动 JSON HTTP 服务（默认持久化到 ./backend_state.json；
# 若存在 ./inputs 会幂等登记四份交换材料）
python3 -m backend.server --host 127.0.0.1 --port 8080
# 可选：--db /tmp/state.json --inputs inputs --interruption-mode truncate
```

服务也可作为库直接使用：

```python
from backend.service import Service
from backend.exchange import import_exchange

svc = Service("state.json")          # 不传路径则纯内存
import_exchange(svc, inputs_dir="inputs")
svc.scheduler_board(at="2026-12-03T08:05:00+08:00")
```

## 工单/票据状态机

```
计划员报单(revision + 路径 + 计划窗口 + 规格)
        │  整条实际路径均有适用证据，且在预计开工时点有效
        ▼
   ticket: issued ──领取──▶ claimed      （领取 ≠ 开工，仍可直接收回）
        │  终端用 request_ref 核票（幂等），服务复查证据 + 互斥占用
        ▼
 start_authorized（签发 AUTH 开工确认；“确认结果未明”时同 request_ref 重查）
        │  终端回执 started / paused(包装件暴露) / completed，均与原授权快照核对
        ▼
   active / paused / completed

中断新记录 / 换路生效 / 复核撤回 ──▶ assess_ticket：
   · 无开工确认           → resolution=recallable，recall 即 revoked，释放互斥路径
   · 已有开工确认（授权事实不可改写）→ resolution=wip_disposition_required：
       班组 wip-return 交回在制数量 → 复核员 wip-reuse 处置（可继续须写限制）
       → （可选）resume-check 续作 → close-disposition 关闭并释放路径
```

关键不变量：

- **票据快照**：票保存 `order_id + order_revision + path_code + path_devices`。
  换路 revision 在其计划生效时间之后，旧票的**新**核票请求以 `order_path_changed`
  拒绝；但同一 `request_ref` 的丢失响应重查永远返回原确认。预先登记的未来 revision
  在计划开始前不否定当前票据。
- **确认 ≠ 回执 ≠ 事实改写**：开工确认（AUTH）与已核对的 `started` 回执只追加、
  不被晚到的卫生记录改写；晚到的历史中断按**实际** `[open_from, open_until)` 与
  包装件 `exposed_at` 重新计算处置影响，`reported` 时间不参与。
- **互斥**：`policy.mutually_exclusive` 中类别互斥、且票据实际设备集合相交时，
  票据一经签发即占用共用设备（“单纯预约”也占路），排程/开票与核票都会被
  `exclusive_path_held` 拒绝；撤票或处置关闭后释放。设备不相交（如样例 C 与 B）
  即使类别互斥也不冲突，没受影响的线路照常办理。
- **幂等**：核票用 `request_ref` 两阶段落盘（`received → confirmed/rejected`），
  同键同报文返回同一结果，同键异报文报 `idempotency_key_reused`；终端事件按来源 `id`
  幂等，重复投递会重新核对（让授权前挂起的回执自动关联）。

## 卫生证据口径

- 客户要求排除的类别取 `policy.clients[client].forbidden_previous`；多个有效检查可按
  设备/类别合并（样例路径 C 在 09:00 由 `CS1` 覆盖 LN-1、`CS2` 覆盖 FEED-B）。
- 沿用时限从 `finished` 起算 `reuse_age_minutes`，含边界（FX 100 分钟：07:32→09:12）。
- 检查只对其登记的 `devices` 有证明力；`GET /api/sanitation/{id}/reuse-scope`
  或 `svc.reuse_scope(...)` 直接回答“这份旧检查还完整覆盖哪些路径”。
- `independent_review=true` 的客户约定下，复核必须存在、复核人不得等于操作人，
  否则该证据不适用；`POST .../review` 带 `independent_required:true` 时自签直接 422。
  `policy.reviewers` 是非空名册时，复核/处置/放行人必须在名册内。
- 覆盖中断默认 `hole` 模式：中断区间内旧证据在该时点不适用，`open_until` 后在沿用期内
  恢复；配置 `interruption_mode="truncate"` 时 `open_from` 之后旧证据一律失效，须有
  更晚完成的新检查。两种模式下在制暴露判断都使用完整实际区间。

## 调度看板

`GET /api/scheduler/board?at=...` 按“工单 revision × 票”给卡片，主通道包括：

| lane | 含义 |
| --- | --- |
| `waiting_sanitation_review` | 等卫生复核/证据：缺设备、缺类别、过期、未独立复核、复核撤回 |
| `waiting_terminal_handoff` | 等终端交接：票已签发/领取，或已发开工确认但未收到实际开工回报 |
| `ready_to_schedule` | 可以排程：证据齐备且无互斥占用；调 `POST /api/scheduler/schedule` 即开票占位 |
| `blocked_exclusive` | 证据齐备但共用设备被互斥工单有效票/确认占用 |
| `disposition_required` | 已发生中断/换路/撤回影响，且已有授权开工，等待在制交回与处置 |
| `ready_to_resume` / `in_production` / `completed` / `closed_disposed` | 生产与处置后续状态 |

`GET /api/terminal/startable?terminal_id=...&at=...` 告诉终端当前**实际允许核票开工**
的票及被拦原因。

## 仓班血缘

- `POST /api/decisions/wip-reuse`：按系统给出的“实际路径 × 暴露时间 vs 中断区间”
  影响评估作处置（`continue_with_restrictions / rework / scrap / hold_pending / no_wip`）。
  准予继续必须写 `restrictions`；若系统判定受影响仍准予继续，必须写 `rationale`
  并留下 `reviewer_overrode_impact=true`。
- `POST /api/decisions/ticket-choice`：是否换票/领哪张票的独立决定。
- `POST /api/decisions/release`：包装件能否放行的独立决定。
- `POST /api/warehouse/transfers`：必须给 `authorization_id + disposition_id +
  release_decision_id`，服务校验包装件归属该授权、处置与放行均覆盖且允许、数量不超
  可转余量。`GET /api/warehouse/lineage?package_ids=P08` 串起
  包装件 → 暴露评估 → 开工/暂停回执 → AUTH 开工确认 → 票快照（工单 revision/路径）
  → 三项决定 → 转出单，并生成一句可核对的说明。

## 主要 HTTP 接口

```text
GET  /api/health
POST /api/admin/import-exchange            {"inputs_dir":"inputs"} 或四份材料 JSON
GET/PUT /api/routing ; GET/PUT /api/policy

POST /api/orders                           计划员报单（id/revision/client/kind/path/at/planned_end/spec）
GET  /api/orders ; GET /api/orders/{id}
POST /api/orders/{id}/reroute
GET  /api/orders/{id}/readiness?revision=&at=
POST /api/orders/{id}/tickets              证据硬门槛 + 互斥硬门槛
POST /api/scheduler/schedule               body: {"order_id": ...}（同一动作的调度语义入口）
GET  /api/scheduler/board?at=

POST /api/sanitation/clearances
POST /api/sanitation/interruptions
POST /api/sanitation/clearances/{id}/review      action=approve|withdraw
GET  /api/sanitation/reuse-scope?clearance_id=CS1&client=FX&at=

GET  /api/tickets ; GET /api/tickets/{id} ; GET /api/tickets/{id}/impact
POST /api/tickets/{id}/claim
POST /api/tickets/{id}/recall                    无 AUTH 才可直接收回
POST /api/tickets/{id}/close-disposition
POST /api/tickets/{id}/resume-check

POST /api/terminal/start-checks            必须带 request_ref（幂等核票/开工确认）
GET  /api/terminal/start-checks?request_ref=
POST /api/terminal/events                  单对象或数组（terminal.json 原样可 POST）
POST /api/terminal/reconcile
GET  /api/terminal/startable

POST /api/wip-returns
POST /api/decisions/wip-reuse | /ticket-choice | /release ; GET /api/decisions
POST /api/warehouse/transfers ; GET /api/warehouse/transfers
GET  /api/warehouse/lineage?package_ids=P08,P11
GET  /api/audit-log
```

错误统一为 `{"error": code, "message": ..., "details": ...}`，状态码：
404 不存在 / 409 状态或互斥冲突 / 422 规则校验失败（如 `sanitation_not_ready`、
`self_approval_forbidden`、`wip_disposition_required`）/ 400 JSON 非法。

## 需求 → 落点对照

| 题目要求 | 实现 | 测试 |
| --- | --- | --- |
| 整条实际路径 + 预计开工时点有效证据才开票 | `coverage.evaluate_path`、`Service.request_ticket` | `EvidenceTests` |
| 客户禁混类别/沿用时限/独立复核来自交换记录 | `put_policy`、`clearance_effectiveness` | `EvidenceTests`、`RegistrationShapeTests` |
| 登记设备编号、开始/完成时间、现场确认 | `add_clearance(started_at, confirmations)` | `RegistrationShapeTests` |
| 作业人不能自行签准 | `review_clearance` + 评估期双重拦截 | `test_客户要求独立复核时操作人不能自签` |
| 换路后旧检查确实覆盖新路径可继续用 | 按设备合并证据、`reuse_scope` | `test_换路后旧检查按实际覆盖范围继续沿用` |
| 旧票对应领票时工单/路径，不能启动换线后工单 | 票快照 + `_effective_rev_no` + `order_path_changed` | `TicketHandshakeTests` |
| 领票与开工是两件事 | `claim_ticket` vs `start_check`/`started` 回执 | `test_领取开工票不等于开工` |
| 未收到确认按原请求重查；结果未明不得分互斥路径 | `start_requests` 幂等两阶段、开票/核票互斥硬门 | `test_核票幂等与互斥硬拦截`、窗口测试 |
| 中断/换路/撤回复核：可收回 vs 需交回在制处置 | `assess_ticket`、`recall_ticket`、`close_after_disposition` | `ImpactAndDispositionTests` |
| 晚到回执与原授权核对 | `_reconcile_event`（时间/终端/路径快照） | `TerminalReconciliationTests` |
| 晚到卫生记录改处置判断、不改写已确认开工 | 只追加 AUTH/事件 + 重算 `assess_package_exposure` | `test_晚到历史卫生记录…` |
| 单纯预约撤票释放互斥路径；不受影响线路照常 |  hold 状态集合 + 设备相交判定 | `test_无授权预约撤票…`、`test_未受影响…` |
| 复核员按实际路径/暴露时间决定能否接着做并注明限制 | `create_wip_reuse_decision` + `evidence_basis` | `ImpactAndDispositionTests` |
| 沿用旧半成品/领哪张票/能否放行分别可查 | 三类 `decisions` | `ThreeDecisionsTests` |
| 调度区分等卫生复核/等终端交接/可以排程 | `scheduler_board` lanes | `SchedulerBoardTests`、HTTP 测试 |
| 仓班说清某组包装件凭哪次开工及哪份处置转出 | 转出三引用校验 + `lineage` | `WarehouseLineageTests`、`test_http_api` |
| 可反复用于新工单的后端 | 通用 API、JSON 持久化、无样例硬编码引擎 | `PersistenceTests` |

## 目录

```text
backend/
  timeutil.py    ISO 8601 偏移时间与区间
  errors.py      ServiceError/404/409/422
  coverage.py    证据有效性、合并覆盖、中断区间、暴露评估、互斥类别
  service.py     全部业务规则、状态、幂等、看板、血缘、JSON 持久化
  exchange.py    四份交换材料的幂等导入
  server.py      标准库 ThreadingHTTPServer JSON API / python -m backend.server
  demo.py        python -m backend.demo 全故事自检
inputs/          合成交换材料（只读输入）
tests/           test_exchange.py（原材料格式）+ test_service.py + test_http_api.py
```

完整数据口径见[《车间与客户交换记录》](交换记录.md)。所有组织、资料与回执均为合成。
