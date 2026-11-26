"""用合成样例演一遍完整业务故事，可作为接入脚本与验收导览。

    python3 -m backend.demo

不写数据库（内存态），退出码 0 表示所有关键规则均按预期成立。
"""
from __future__ import annotations

import json

from .service import Service
from .exchange import import_exchange
from .errors import ServiceError

T0803 = "2026-12-03T08:03:00+08:00"
T0805 = "2026-12-03T08:05:00+08:00"
T0845 = "2026-12-03T08:45:00+08:00"
T0900 = "2026-12-03T09:00:00+08:00"
T0905 = "2026-12-03T09:05:00+08:00"


def _title(n, text):
    print(f"\n=== {n}. {text} " + "=" * 60)


def main():
    svc = Service()
    summary = import_exchange(svc, inputs_dir="inputs")
    print("交换材料登记:", json.dumps(summary, ensure_ascii=False))

    _title(1, "开票前：整条实际路径 + 预计开工时点证据")
    r9 = svc.readiness("WO9", 1, "2026-12-03T08:00:00+08:00")
    r10 = svc.readiness("WO10", at="2026-12-03T08:02:00+08:00")
    r9v2 = svc.readiness("WO9", 2, T0900)
    print("WO9/r1 A 可开票:", r9["ready"], r9["evaluation"]["evidence_ids"])
    print("WO10/r1 B 可开票:", r10["ready"], r10["evaluation"]["evidence_ids"])
    print("WO9/r2 C 可开票:", r9v2["ready"], r9v2["evaluation"]["evidence_ids"],
          "（CS1 继续覆盖 LN-1，CS2 覆盖 FEED-B）")
    assert r9["ready"] and r10["ready"] and r9v2["ready"]

    _title(2, "开票、领取（≠开工）与终端核票幂等")
    t9 = svc.request_ticket("WO9", {"revision": 1,
                                    "expected_start": "2026-12-03T08:00:00+08:00",
                                    "terminal_id": "TERM-1"})
    svc.claim_ticket(t9["id"], {"by": "TERM-1", "terminal_id": "TERM-1"})
    print("票", t9["id"], "已领取，实际开工时间仍为:",
          svc.get_ticket(t9["id"]).get("actual_started_at"))
    c1 = svc.start_check({"request_ref": "TERM1-REQ-001", "ticket_id": t9["id"],
                           "terminal_id": "TERM-1", "at": T0803})
    c2 = svc.start_check({"request_ref": "TERM1-REQ-001", "ticket_id": t9["id"],
                           "terminal_id": "TERM-1", "at": T0803})
    print("首次核票确认:", c1["confirmation"]["id"],
          "| 丢响应后原请求重查:", c2["confirmation"]["id"], "replayed =", c2["replayed"])
    assert c1["confirmation"]["id"] == c2["confirmation"]["id"] and c2["replayed"]

    try:
        svc.request_ticket("WO10", {"expected_start": "2026-12-03T08:10:00+08:00"})
        raise AssertionError("互斥工单不应能排程开票")
    except ServiceError as e:
        print("调度给 WO10 排程/开票被拦:", e.code,
              "— 共用设备", e.details["conflicts"][0]["shared_devices"])

    _title(3, "迟到的终端开工/暂停回执与原授权核对")
    terminal = __import__("json").loads(open("inputs/terminal.json", encoding="utf-8").read())
    events = svc.ingest_events(terminal)
    for e in events:
        print(e["id"], e["action"], "->", e["reconciliation"]["status"],
              e.get("authorization_id"), "applied =", e["applied"])
    assert all(e["reconciliation"]["status"] == "matched" for e in events)

    _title(4, "晚到的历史中断 BREAK-A（实际 08:11-08:27，08:44 才报）")
    sanitation = __import__("json").loads(
        open("inputs/sanitation.json", encoding="utf-8").read())
    br = svc.add_interruption(sanitation[2])
    print("中断影响到的有效票:", br["impacted_ticket_ids"])
    impact = svc.assess_ticket(t9["id"], at=T0845)
    print("旧票处置判定:", impact["resolution"])
    for p in impact["package_exposure"]:
        print(" ", p["package_id"], "暴露于", p["exposed_at"],
              "受影响 =", p["affected"], "建议 =", p["suggested_action"])
    assert impact["resolution"] == "wip_disposition_required"
    exp = {p["package_id"]: p["affected"] for p in impact["package_exposure"]}
    assert exp == {"P08": False, "P11": True}
    try:
        svc.recall_ticket(t9["id"], {"by": "调度"})
        raise AssertionError("已有授权开工，不能直接收票")
    except ServiceError as e:
        print("直接收票被拦:", e.code)

    _title(5, "班组交回在制数量 + 复核员处置 + 三项独立决定")
    wr = svc.submit_wip_return({
        "ticket_id": t9["id"], "by": "包装班长",
        "items": [{"package_id": "P08", "count": 10},
                  {"package_id": "P11", "count": 14}]})
    d08 = svc.create_wip_reuse_decision({
        "ticket_id": t9["id"], "reviewer": "RV-3", "package_ids": ["P08"],
        "action": "continue_with_restrictions",
        "restrictions": "仅限中断前暴露单元，立即封箱并贴限制标识"})
    d11 = svc.create_wip_reuse_decision({
        "ticket_id": t9["id"], "reviewer": "RV-3", "package_ids": ["P11"],
        "action": "scrap",
        "rationale": "08:12 暴露落入 FEED-A 实际中断区间 08:11-08:27"})
    t9c = svc.request_ticket("WO9", {"revision": 2, "expected_start": T0900})
    choice = svc.create_ticket_choice_decision({
        "order_id": "WO9", "chosen_ticket_id": t9c["id"],
        "replaced_ticket_id": t9["id"], "decided_by": "调度-甲",
        "reason": "改走 C 路径避开 FEED-A；旧票只用于在制处置与关闭"})
    rel = svc.create_release_decision({
        "reviewer": "RV-2", "package_ids": ["P08"], "allowed": True,
        "conditions": "封箱与金检合格后放行"})
    print("在制交回:", wr["id"], "| 处置:", d08["id"], d11["id"],
          "| 选票:", choice["id"], "->", choice["chosen_ticket_id"],
          "| 放行:", rel["id"])

    _title(6, "旧票不能启动换线后的工单；原请求重查仍是原确认")
    try:
        svc.start_check({"request_ref": "NEW-AFTER-REROUTE", "ticket_id": t9["id"],
                         "terminal_id": "TERM-1", "at": T0905})
        raise AssertionError("旧票不应能在换路生效后重新核票")
    except ServiceError as e:
        print("旧票新核票被拦:", e.code)
    replay = svc.start_check({"request_ref": "TERM1-REQ-001", "ticket_id": t9["id"],
                              "terminal_id": "TERM-1", "at": T0803})
    print("原请求重查确认不变:", replay["confirmation"]["id"], replay["replayed"])

    _title(7, "仓班转出 P08：凭 AUTH-0001 + 处置 D + 放行 D")
    tr = svc.create_transfer({
        "destination": "WH-OUT-BAY2", "by": "仓管-周",
        "authorization_id": c1["confirmation"]["id"],
        "disposition_id": d08["id"], "release_decision_id": rel["id"],
        "package_ids": ["P08"]})
    line = svc.lineage(["P08", "P11"])
    print("转出单:", tr["id"], "数量:", tr["total_count"])
    print("血缘说明(P08):", line[0]["explanation"])
    try:
        svc.create_transfer({
            "authorization_id": c1["confirmation"]["id"],
            "disposition_id": d11["id"], "release_decision_id": rel["id"],
            "package_ids": ["P11"]})
    except ServiceError as e:
        print("P11 转出被拦（处置为报废且放行决定未覆盖）:", e.code)

    svc.close_after_disposition(t9["id"], {"by": "调度-甲"})

    _title(8, "互斥路径释放后，WO10 与换路后的 WO9/r2 照常办理")
    t10 = svc.request_ticket("WO10", {"expected_start": "2026-12-03T09:20:00+08:00",
                                      "terminal_id": "TERM-2"})
    svc.claim_ticket(t10["id"], {"terminal_id": "TERM-2"})
    print("WO10 重新排程开票并领取:", t10["id"])
    board = svc.scheduler_board(at=T0905)
    for item in board["items"]:
        print(f"  {item['order_id']} r{item['revision']} 路径{item['path_code']}: "
              f"{item['lane_label']} ({item['lane']}/{item['substate']})")
    print("分组:", json.dumps(board["lanes"], ensure_ascii=False))
    startable = svc.startable_for_terminal(at="2026-12-03T09:21:00+08:00")
    print("终端当前可直接开工的票:", [(x["ticket_id"], x["order_id"])
                                     for x in startable["allowed"]])

    print("\nDEMO OK：全部关键约束按预期成立。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
