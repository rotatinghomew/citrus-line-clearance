"""后端业务规则与样例全流程测试。

覆盖题目中的关键约束：
* 整条实际路径 + 预计开工时点有效的证据才发票；
* 独立复核不得自签；复核撤回/换路/中断的影响判断；
* 旧票快照、核票幂等、互斥路径占用与释放；
* 终端迟到回执与原授权核对；晚到卫生记录只改处置判断、不改写已确认开工；
* 在制处置、三项独立决定、仓班转出与血缘；
* 调度看板三分类。
"""
import json
import tempfile
import unittest
from pathlib import Path

from backend.service import Service
from backend.exchange import import_exchange, load_inputs_dir
from backend.errors import ServiceError

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"

T0800 = "2026-12-03T08:00:00+08:00"
T0803 = "2026-12-03T08:03:00+08:00"
T0805 = "2026-12-03T08:05:00+08:00"
T0845 = "2026-12-03T08:45:00+08:00"
T0900 = "2026-12-03T09:00:00+08:00"
T0905 = "2026-12-03T09:05:00+08:00"


def sample_service(**config):
    svc = Service(config=config or None)
    import_exchange(svc, inputs_dir=INPUTS)
    return svc


def issue_wo9_ticket(svc, at=T0800, terminal="TERM-1", claim=True):
    t = svc.request_ticket("WO9", {"revision": 1, "expected_start": at,
                                   "terminal_id": terminal})
    if claim:
        svc.claim_ticket(t["id"], {"by": terminal, "terminal_id": terminal})
    return svc.get_ticket(t["id"])


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.svc = sample_service()

    def test_整条路径证据与沿用时限边界(self):
        r = self.svc.readiness("WO9", 1, T0800)
        self.assertTrue(r["ready"])
        self.assertEqual(r["evaluation"]["evidence_ids"], ["CS1"])

        # CS1 07:32 完成，FX 沿用 100 分钟 -> 09:12 为含边界的最后有效时点
        at_edge = "2026-12-03T09:12:00+08:00"
        self.assertTrue(self.svc.readiness("WO9", 1, at_edge)["ready"])
        after = self.svc.readiness("WO9", 1, "2026-12-03T09:13:00+08:00")
        self.assertFalse(after["ready"])
        codes = {b["code"] for b in after["evaluation"]["blockers"]}
        self.assertIn("no_applicable_clearance", codes)

    def test_换路后旧检查按实际覆盖范围继续沿用(self):
        r = self.svc.readiness("WO9", 2, T0900)
        self.assertTrue(r["ready"], r["evaluation"]["blockers"])
        self.assertEqual(set(r["evaluation"]["evidence_ids"]), {"CS1", "CS2"})
        # LN-1 继续用 CS1；FEED-B 用 CS2（其 special 类别正是 FX 禁混项）
        by_dev = {d["device"]: d for d in r["evaluation"]["devices"]}
        self.assertTrue(by_dev["LN-1"]["covered"])
        self.assertTrue(by_dev["FEED-B"]["covered"])

        scope = self.svc.reuse_scope("CS1", "FX", T0900)
        # CS1 实际完整覆盖 A、B（设备集合子集），不完整覆盖 C（缺 FEED-B）
        full = {p["path"] for p in scope["paths"] if p["fully_contained_in_check"]}
        self.assertEqual(full, {"A", "B"})
        path_c = next(p for p in scope["paths"] if p["path"] == "C")
        self.assertFalse(path_c["fully_contained_in_check"])

    def test_缺少设备或禁混类别不能发票(self):
        self.svc.put_policy({"FX": {"forbidden_previous": ["dairy"],
                                   "reuse_age_minutes": 100,
                                   "independent_review": True},
                            "reviewers": ["RV-2"]})
        # CS1 clears dairy, CS2 does not; path C 的 FEED-B 缺 dairy
        r = self.svc.readiness("WO9", 2, T0900)
        self.assertFalse(r["ready"])
        missing = [b for b in r["evaluation"]["blockers"]
                   if b["code"] == "missing_cleared_kinds"]
        self.assertTrue(any(b["device"] == "FEED-B" and b["kinds"] == ["dairy"]
                            for b in missing))
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_ticket("WO9", {"revision": 2, "expected_start": T0900})
        self.assertEqual(ctx.exception.code, "sanitation_not_ready")

    def test_客户要求独立复核时操作人不能自签(self):
        svc = Service()
        svc.put_policy({"FX": {"forbidden_previous": ["special"],
                               "reuse_age_minutes": 100,
                               "independent_review": True},
                        "reviewers": ["HS-9", "RV-2"]})
        svc.put_routing({"equipment": ["D1"], "paths": {"P": ["D1"]}})
        svc.create_order({"id": "W1", "client": "FX", "kind": "plain", "path": "P"})
        svc.add_clearance({"id": "CSX", "devices": ["D1"],
                           "finished": "2026-12-03T07:00:00+08:00",
                           "cleared_kinds": ["special"], "operator": "HS-9"})
        # 未复核 -> 不适用
        self.assertFalse(svc.readiness("W1", at=T0800)["ready"])
        with self.assertRaises(ServiceError) as ctx:
            svc.review_clearance("CSX", {"reviewer": "HS-9",
                                         "independent_required": True})
        self.assertEqual(ctx.exception.code, "self_approval_forbidden")
        svc.review_clearance("CSX", {"reviewer": "RV-2",
                                     "independent_required": True})
        self.assertTrue(svc.readiness("W1", at=T0800)["ready"])

    def test_复核撤回使旧票证据失效并留下影响记录(self):
        svc = sample_service()
        t = issue_wo9_ticket(svc)
        svc.review_clearance("CS1", {"action": "withdraw", "reviewer": "RV-2",
                                     "reason": "补签存疑"})
        ass = svc.assess_ticket(t["id"], at=T0805)
        self.assertFalse(ass["evidence_now"]["applicable"])
        self.assertTrue(any(i["type"] == "review_withdrawn" for i in ass["impacts"]))
        # 未核票授权 -> 仍可直接收回
        self.assertIsNone(ass["authorization"])
        revoked = svc.recall_ticket(t["id"], {"by": "调度"})
        self.assertEqual(revoked["state"], "revoked")

    def test_中断口径_hole_与_truncate(self):
        # 默认 hole：08:20 落在 [08:11,08:27) 内，FEED-A 旧证据不适用；
        # 08:30 已出区间且未过沿用期，恢复适用。
        hole = sample_service()
        hole.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])
        ev = hole.readiness("WO9", 1, "2026-12-03T08:20:00+08:00")["evaluation"]
        feed = next(d for d in ev["devices"] if d["device"] == "FEED-A")
        self.assertFalse(feed["covered"])
        self.assertTrue(hole.readiness("WO9", 1, "2026-12-03T08:30:00+08:00")["ready"])

        strict = sample_service(interruption_mode="truncate")
        strict.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])
        self.assertFalse(strict.readiness("WO9", 1, "2026-12-03T08:30:00+08:00")["ready"])

    def test_消除卫生缺口_新检查完成后恢复可排程(self):
        strict = sample_service(interruption_mode="truncate")
        strict.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])
        # truncate 口径下 09:00 旧 CS1 对 FEED-A 已失效
        self.assertFalse(strict.readiness("WO10", at=T0900)["ready"])
        self.assertIn("WO10#r1",
                       strict.scheduler_board(at=T0900)["lanes"]["waiting_sanitation_review"])
        # 卫生班对 FEED-A 重新清场并完成独立复核 -> 缺口消除
        strict.add_clearance({"id": "CS3", "devices": ["FEED-A"],
                              "started_at": "2026-12-03T08:35:00+08:00",
                              "finished": "2026-12-03T08:50:00+08:00",
                              "cleared_kinds": ["plain", "special", "dairy"],
                              "operator": "HS-3", "reviewer": "RV-2"})
        self.assertTrue(strict.readiness("WO10", at=T0900)["ready"])
        self.assertIn("WO10#r1",
                       strict.scheduler_board(at=T0900)["lanes"]["ready_to_schedule"])


class TicketHandshakeTests(unittest.TestCase):
    def setUp(self):
        self.svc = sample_service()

    def test_领取开工票不等于开工(self):
        t = issue_wo9_ticket(self.svc)
        self.assertEqual(t["state"], "claimed")
        got = self.svc.get_ticket(t["id"])
        self.assertIsNone(got.get("actual_started_at"))
        ass = self.svc.assess_ticket(t["id"])
        self.assertEqual(ass["resolution"], "recallable")
        self.assertIsNone(ass["authorization"])

    def test_无授权预约撤票后互斥路径立即释放(self):
        t = issue_wo9_ticket(self.svc, claim=False)
        # 已发票即形成预约占用：WO10 同用 FEED-A 且 plain/special 互斥
        conflicts = self.svc._exclusive_conflicts(
            ["LN-2", "FEED-A", "PORT-X"], "special", at=T0805, exclude_order="WO10")
        self.assertEqual([c["ticket_id"] for c in conflicts], [t["id"]])

        self.svc.recall_ticket(t["id"], {"by": "调度", "reason": "客户改期"})
        conflicts = self.svc._exclusive_conflicts(
            ["LN-2", "FEED-A", "PORT-X"], "special", at=T0805, exclude_order="WO10")
        self.assertEqual(conflicts, [])
        # WO10 证据齐备，可正常发票
        t10 = self.svc.request_ticket("WO10", {"expected_start": "2026-12-03T08:10:00+08:00"})
        self.assertTrue(t10["id"])

    def test_核票幂等与互斥硬拦截(self):
        t = issue_wo9_ticket(self.svc)
        r1 = self.svc.start_check({"request_ref": "REQ-1", "ticket_id": t["id"],
                                   "terminal_id": "TERM-1", "at": T0803})
        r2 = self.svc.start_check({"request_ref": "REQ-1", "ticket_id": t["id"],
                                   "terminal_id": "TERM-1", "at": T0803})
        self.assertFalse(r1["replayed"])
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["confirmation"]["id"], r2["confirmation"]["id"])

        # T9 有效票/确认占用 FEED-A：调度给 WO10 排程开票即被硬拦截，
        # 因此不可能把共用路径同时分给另一张互斥工单。
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_ticket(
                "WO10", {"expected_start": "2026-12-03T08:10:00+08:00"})
        self.assertEqual(ctx.exception.code, "exclusive_path_held")
        self.assertEqual(ctx.exception.details["conflicts"][0]["shared_devices"],
                         ["FEED-A"])

        # 同 request_ref 改请求内容 -> 冲突，不能产生第二张授权
        with self.assertRaises(ServiceError) as ctx:
            self.svc.start_check({"request_ref": "REQ-1", "ticket_id": "T-OTHER",
                                  "terminal_id": "TERM-9", "at": T0803})
        self.assertEqual(ctx.exception.code, "idempotency_key_reused")

    def test_对方在时间窗口外先开票_进入授权占用后核票仍被拦(self):
        # 长沿用时限的客户约定，构造两张时间窗本不重叠的互斥票
        svc = Service()
        svc.put_routing({"equipment": ["D1", "D2"],
                         "paths": {"PA": ["D1"], "PB": ["D2", "D1"]}})
        svc.put_policy({
            "CA": {"forbidden_previous": [], "reuse_age_minutes": 600},
            "CB": {"forbidden_previous": [], "reuse_age_minutes": 600},
            "mutually_exclusive": [["plain", "special"]], "reviewers": ["RV-1"]})
        svc.add_clearance({"id": "CS", "devices": ["D1", "D2"],
                           "finished": "2026-12-03T07:00:00+08:00",
                           "operator": "H", "reviewer": "RV-1"})
        svc.create_order({"id": "OA", "client": "CA", "kind": "plain",
                          "path": "PA", "planned_start": "2026-12-03T08:00:00+08:00"})
        svc.create_order({"id": "OB", "client": "CB", "kind": "special",
                          "path": "PB", "planned_start": "2026-12-03T10:30:00+08:00"})
        tb = svc.request_ticket("OB", {"expected_start": "2026-12-03T10:30:00+08:00"})
        ta = svc.request_ticket("OA", {"expected_start": "2026-12-03T08:00:00+08:00"})
        svc.start_check({"request_ref": "RA", "ticket_id": ta["id"],
                         "at": "2026-12-03T08:03:00+08:00"})
        # OA 已授权 -> 占用变为持续；OB 到点核票仍须被互斥守卫拦下
        with self.assertRaises(ServiceError) as ctx:
            svc.start_check({"request_ref": "RB", "ticket_id": tb["id"],
                             "at": "2026-12-03T10:30:00+08:00"})
        self.assertEqual(ctx.exception.code, "exclusive_path_held")

    def test_换路生效后旧票不能发起新核票_原请求重查仍返回原确认(self):
        t = issue_wo9_ticket(self.svc)
        original = self.svc.start_check({"request_ref": "REQ-1", "ticket_id": t["id"],
                                         "terminal_id": "TERM-1", "at": T0803})
        # 09:05 再拿旧票发起“新”核票 -> 拒绝
        with self.assertRaises(ServiceError) as ctx:
            self.svc.start_check({"request_ref": "REQ-LATE-NEW", "ticket_id": t["id"],
                                  "terminal_id": "TERM-1", "at": T0905})
        self.assertEqual(ctx.exception.code, "order_path_changed")
        # 终端没收到响应，按原 request_ref 重查 -> 原确认不变
        replay = self.svc.start_check({"request_ref": "REQ-1", "ticket_id": t["id"],
                                       "terminal_id": "TERM-1", "at": T0803})
        self.assertEqual(replay["confirmation"]["id"], original["confirmation"]["id"])

    def test_未受影响且设备不相交的互斥类别工单照常办理(self):
        # 新增与 A 不相交的 D=[FEED-B]；即便类别互斥，也因不共用设备而放行
        routing = load_inputs_dir(INPUTS)["routing"]
        routing["paths"]["D"] = ["FEED-B"]
        self.svc.put_routing(routing)
        t9 = issue_wo9_ticket(self.svc)
        self.svc.start_check({"request_ref": "R9", "ticket_id": t9["id"],
                              "terminal_id": "TERM-1", "at": T0803})
        self.svc.create_order({"id": "WO77", "client": "FX", "kind": "special",
                               "path": "D", "planned_start": T0805})
        t77 = self.svc.request_ticket("WO77", {"expected_start": T0805})
        auth77 = self.svc.start_check({"request_ref": "R77", "ticket_id": t77["id"],
                                       "at": T0805})
        self.assertTrue(auth77["confirmation"]["id"])


class TerminalReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.svc = sample_service()
        self.ticket = issue_wo9_ticket(self.svc)
        self.auth = self.svc.start_check(
            {"request_ref": "REQ-1", "ticket_id": self.ticket["id"],
             "terminal_id": "TERM-1", "at": T0803})["confirmation"]

    def test_迟到的开工回执仍与原授权快照核对(self):
        events = load_inputs_dir(INPUTS)["terminal"]
        # 先换路到 r2，再让 E01“迟到”受理：仍须关联 08:03 的 r1/A 授权
        self.svc.create_order({
            "id": "WO9", "revision": 2, "client": "FX", "kind": "plain",
            "path": "C", "at": T0900})
        started = self.svc.ingest_events(events[0])[0]
        self.assertEqual(started["reconciliation"]["status"], "matched")
        self.assertEqual(started["authorization_id"], self.auth["id"])
        self.assertEqual(self.svc.get_ticket(self.ticket["id"])["state"], "active")

    def test_暂停回执登记包装件及实际路径快照(self):
        paused = self.svc.ingest_events(load_inputs_dir(INPUTS)["terminal"][1])[0]
        self.assertEqual(paused["reconciliation"]["status"], "matched")
        p08 = self.svc.snapshot()["packages"]["P08"]
        self.assertEqual(p08["path_devices"], ["LN-1", "FEED-A"])
        self.assertEqual(p08["authorization_id"], self.auth["id"])

    def test_终端不符标记mismatch且不改变状态(self):
        bad = {"id": "EX1", "terminal": "TERM-X", "order": "WO9",
               "action": "started", "at": "2026-12-03T08:04:00+08:00"}
        rec = self.svc.ingest_events(bad)[0]
        self.assertEqual(rec["reconciliation"]["status"], "mismatch")
        self.assertEqual(self.svc.get_ticket(self.ticket["id"])["state"],
                         "start_authorized")

    def test_授权前到达的回执先挂起_授权后可补核对(self):
        svc = Service()
        import_exchange(svc, inputs_dir=INPUTS, terminal=[])
        ev = svc.ingest_events(load_inputs_dir(INPUTS)["terminal"][0])[0]
        self.assertEqual(ev["reconciliation"]["status"],
                         "unmatched_awaiting_authorization")
        t = issue_wo9_ticket(svc)
        svc.start_check({"request_ref": "R", "ticket_id": t["id"], "at": T0803})
        summary = svc.reconcile_all()
        self.assertEqual(summary["matched"], 1)

    def test_重复事件编号幂等(self):
        ev = load_inputs_dir(INPUTS)["terminal"][0]
        first = self.svc.ingest_events(ev)[0]
        second = self.svc.ingest_events(ev)[0]
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second.get("duplicate"))

    def test_完成回报后票据完成并释放互斥占用(self):
        self.svc.ingest_events(load_inputs_dir(INPUTS)["terminal"][0])  # started
        done = {"id": "E03", "terminal": "TERM-1", "order": "WO9",
                "action": "completed", "at": "2026-12-03T09:30:00+08:00",
                "reported": "2026-12-03T09:31:00+08:00",
                "completed_count": 24}
        rec = self.svc.ingest_events(done)[0]
        self.assertEqual(rec["reconciliation"]["status"], "matched")
        self.assertEqual(self.svc.get_ticket(self.ticket["id"])["state"], "completed")
        conflicts = self.svc._exclusive_conflicts(
            ["LN-2", "FEED-A", "PORT-X"], "special",
            at="2026-12-03T09:31:00+08:00", exclude_order="WO10")
        self.assertEqual(conflicts, [])


class ImpactAndDispositionTests(unittest.TestCase):
    def setUp(self):
        self.svc = sample_service()
        self.ticket = issue_wo9_ticket(self.svc)
        self.auth = self.svc.start_check(
            {"request_ref": "REQ-1", "ticket_id": self.ticket["id"],
             "terminal_id": "TERM-1", "at": T0803})["confirmation"]
        events = load_inputs_dir(INPUTS)["terminal"]
        self.svc.ingest_events(events)
        self.svc.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])

    def test_晚到历史卫生记录改变暴露判断_但不改写已确认开工(self):
        ass = self.svc.assess_ticket(self.ticket["id"], at=T0845)
        self.assertEqual(ass["resolution"], "wip_disposition_required")
        exposure = {p["package_id"]: p for p in ass["package_exposure"]}
        self.assertFalse(exposure["P08"]["affected"])
        self.assertTrue(exposure["P11"]["affected"])

        # 再来一条晚登记、影响 LN-1 且覆盖 P08 暴露时刻的中断，判断随之改变
        self.svc.add_interruption({"id": "BREAK-LATE", "devices": ["LN-1"],
                                   "open_from": "2026-12-03T08:07:00+08:00",
                                   "open_until": "2026-12-03T08:09:00+08:00",
                                   "reported": T0845})
        ass2 = self.svc.assess_ticket(self.ticket["id"], at=T0845)
        exp2 = {p["package_id"]: p["affected"] for p in ass2["package_exposure"]}
        self.assertTrue(exp2["P08"])

        # 已确认开工与实际开工事实原样保留（时间统一换算为同一时刻比较）
        from backend.timeutil import parse_ts
        auth_after = self.svc.snapshot()["confirmations"][self.auth["id"]]
        self.assertEqual(parse_ts(auth_after["granted_at"]), parse_ts(T0803))
        self.assertEqual(parse_ts(auth_after["actual_started_at"]),
                         parse_ts("2026-12-03T08:04:00+08:00"))
        self.assertEqual(self.svc.get_ticket(self.ticket["id"])["started_event_id"], "E01")

    def test_有授权后不能直接撤票_须交回在制并处置_然后关闭释放互斥(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.recall_ticket(self.ticket["id"], {"by": "调度"})
        self.assertEqual(ctx.exception.code, "wip_disposition_required")

        wr = self.svc.submit_wip_return({
            "ticket_id": self.ticket["id"], "by": "包装班长",
            "items": [{"package_id": "P08", "count": 10},
                      {"package_id": "P11", "count": 14}]})
        self.assertTrue(wr["id"])

        # 受影响件若要继续，必须给理由；任何准予继续都必须写限制
        with self.assertRaises(ServiceError):
            self.svc.create_wip_reuse_decision({
                "ticket_id": self.ticket["id"], "reviewer": "RV-3",
                "package_ids": ["P11"], "action": "continue_with_restrictions",
                "restrictions": "尽快封箱"})  # 缺 override rationale
        with self.assertRaises(ServiceError):
            self.svc.create_wip_reuse_decision({
                "ticket_id": self.ticket["id"], "reviewer": "RV-3",
                "package_ids": ["P08"], "action": "continue_with_restrictions"})
            # 缺 restrictions

        d08 = self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P08"], "action": "continue_with_restrictions",
            "restrictions": "仅限中断前暴露单元，立即封箱并贴黄色限制标识"})
        self.assertFalse(d08["reviewer_overrode_impact"])
        d11 = self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P11"], "action": "scrap",
            "rationale": "暴露时刻 08:12 落在 FEED-A 中断区间 08:11-08:27"})
        self.assertTrue(d11["evidence_basis"][0]["affected"])

        ass = self.svc.assess_ticket(self.ticket["id"])
        self.assertTrue(ass["disposition_complete"])
        closed = self.svc.close_after_disposition(self.ticket["id"], {"by": "调度"})
        self.assertEqual(closed["state"], "closed_disposed")
        conflicts = self.svc._exclusive_conflicts(
            ["LN-2", "FEED-A", "PORT-X"], "special", at="2026-12-03T09:20:00+08:00",
            exclude_order="WO10")
        self.assertEqual(conflicts, [])

    def test_授权后实际未生产_可交回零件并作no_wip处置后关闭(self):
        svc = sample_service()
        t = issue_wo9_ticket(svc)
        svc.start_check({"request_ref": "R0", "ticket_id": t["id"], "at": T0803})
        with self.assertRaises(ServiceError) as ctx:
            svc.recall_ticket(t["id"], {})
        self.assertEqual(ctx.exception.code, "wip_disposition_required")
        svc.submit_wip_return({"ticket_id": t["id"], "by": "班长", "items": []})
        with self.assertRaises(ServiceError):
            svc.close_after_disposition(t["id"], {})  # 还缺处置决定
        svc.create_wip_reuse_decision({"ticket_id": t["id"], "reviewer": "RV-2",
                                       "package_ids": [], "action": "no_wip"})
        self.assertTrue(svc.close_after_disposition(t["id"], {})["state"]
                        == "closed_disposed")

    def test_续作核票要求沿用旧半成品的决定(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.resume_check({"ticket_id": self.ticket["id"], "at": "2026-12-03T09:05:00+08:00"})
        self.assertEqual(ctx.exception.code, "wip_reuse_decision_required")
        self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P08"], "action": "continue_with_restrictions",
            "restrictions": "立即封箱"})
        self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P11"], "action": "scrap"})
        token = self.svc.resume_check({"ticket_id": self.ticket["id"],
                                       "at": "2026-12-03T08:30:00+08:00"})
        self.assertTrue(token["resume_allowed"])


class WarehouseLineageTests(unittest.TestCase):
    def setUp(self):
        self.svc = sample_service()
        self.ticket = issue_wo9_ticket(self.svc)
        self.auth = self.svc.start_check(
            {"request_ref": "REQ-1", "ticket_id": self.ticket["id"], "at": T0803})["confirmation"]
        self.svc.ingest_events(load_inputs_dir(INPUTS)["terminal"])
        self.svc.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])
        self.svc.submit_wip_return({"ticket_id": self.ticket["id"],
                                    "items": [{"package_id": "P08", "count": 10},
                                              {"package_id": "P11", "count": 14}]})
        self.d08 = self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P08"], "action": "continue_with_restrictions",
            "restrictions": "立即封箱"})
        self.d11 = self.svc.create_wip_reuse_decision({
            "ticket_id": self.ticket["id"], "reviewer": "RV-3",
            "package_ids": ["P11"], "action": "scrap"})
        self.rel08 = self.svc.create_release_decision(
            {"reviewer": "RV-2", "package_ids": ["P08"], "allowed": True})

    def test_仓班凭授权与处置转出_血缘可查(self):
        tr = self.svc.create_transfer({
            "destination": "WH-OUT-1", "by": "仓管",
            "authorization_id": self.auth["id"],
            "disposition_id": self.d08["id"],
            "release_decision_id": self.rel08["id"],
            "package_ids": ["P08"]})
        self.assertEqual(tr["total_count"], 10)
        line = self.svc.lineage(["P08"])[0]
        self.assertEqual(line["start_confirmation"]["id"], self.auth["id"])
        self.assertEqual(line["wip_disposition"]["id"], self.d08["id"])
        self.assertEqual(line["release_decision"]["id"], self.rel08["id"])
        self.assertEqual(line["transfers"][0]["id"], tr["id"])
        self.assertIn("AUTH-0001", line["explanation"])

    def test_拒绝无放行_处置阻断_授权不符_超量转出(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_transfer({
                "authorization_id": self.auth["id"],
                "disposition_id": self.d08["id"],
                "release_decision_id": self.rel08["id"],
                "package_ids": ["P11"]})
        self.assertIn(ctx.exception.code,
                      {"validation_failed", "release_denied"})

        rel11 = self.svc.create_release_decision(
            {"reviewer": "RV-2", "package_ids": ["P11"], "allowed": True})
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_transfer({
                "authorization_id": self.auth["id"],
                "disposition_id": self.d11["id"],
                "release_decision_id": rel11["id"],
                "package_ids": ["P11"]})
        self.assertEqual(ctx.exception.code, "disposition_blocks_transfer")

        # 错误授权
        with self.assertRaises(ServiceError):
            self.svc.create_transfer({
                "authorization_id": "AUTH-9999",
                "disposition_id": self.d08["id"],
                "release_decision_id": self.rel08["id"],
                "package_ids": ["P08"]})

        # 超量
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_transfer({
                "authorization_id": self.auth["id"],
                "disposition_id": self.d08["id"],
                "release_decision_id": self.rel08["id"],
                "items": [{"package_id": "P08", "count": 11}]})
        self.assertEqual(ctx.exception.code, "insufficient_transferable_quantity")


class ThreeDecisionsTests(unittest.TestCase):
    def test_沿用半成品_领哪张票_能否放行_三项分别留痕可查(self):
        svc = sample_service()
        t_old = issue_wo9_ticket(svc)
        svc.start_check({"request_ref": "R1", "ticket_id": t_old["id"], "at": T0803})
        svc.ingest_events(load_inputs_dir(INPUTS)["terminal"])
        svc.add_interruption(load_inputs_dir(INPUTS)["sanitation"][2])
        svc.submit_wip_return({"ticket_id": t_old["id"], "items": []})
        d_wip = svc.create_wip_reuse_decision({
            "ticket_id": t_old["id"], "reviewer": "RV-3",
            "package_ids": ["P08"], "action": "continue_with_restrictions",
            "restrictions": "仅中断前单元"})
        d_scrap = svc.create_wip_reuse_decision({
            "ticket_id": t_old["id"], "reviewer": "RV-3",
            "package_ids": ["P11"], "action": "scrap"})
        t_new = svc.request_ticket("WO9", {"revision": 2, "expected_start": T0900})
        d_choice = svc.create_ticket_choice_decision({
            "order_id": "WO9", "chosen_ticket_id": t_new["id"],
            "replaced_ticket_id": t_old["id"], "decided_by": "调度-甲",
            "reason": "新路径 C 避开 FEED-A 缺口；旧票仅用于在制处置"})
        d_rel = svc.create_release_decision(
            {"reviewer": "RV-2", "package_ids": ["P08"], "allowed": True,
             "conditions": "封箱金检合格"})

        kinds = {d["kind"] for d in svc.list_decisions(order_id="WO9")}
        self.assertEqual(kinds, {"wip_reuse", "ticket_choice", "release"})
        self.assertEqual(d_choice["chosen_ticket_id"], t_new["id"])
        self.assertTrue(d_wip["can_continue"])
        self.assertFalse(d_scrap["can_continue"])
        self.assertTrue(d_rel["allowed"])


class SchedulerBoardTests(unittest.TestCase):
    def test_看板区分等卫生复核_等终端交接_可以排程(self):
        svc = sample_service()
        # 初始：证据齐备 -> 可以排程
        board = svc.scheduler_board(at="2026-12-03T07:50:00+08:00")
        lanes = board["lanes"]
        self.assertIn("WO9#r1", lanes["ready_to_schedule"])
        self.assertIn("WO10#r1", lanes["ready_to_schedule"])

        # 卫生复核撤回 -> 等卫生复核
        svc.review_clearance("CS1", {"action": "withdraw", "reviewer": "RV-2"})
        board = svc.scheduler_board(at="2026-12-03T07:55:00+08:00")
        self.assertIn("WO9#r1", board["lanes"]["waiting_sanitation_review"])
        self.assertIn("WO10#r1", board["lanes"]["waiting_sanitation_review"])
        # r2/C 仍有 CS2，但 LN-1 靠 CS1 -> 同样等卫生
        self.assertIn("WO9#r2", board["lanes"]["waiting_sanitation_review"])

        # 重新复核后发票 -> 等终端交接
        svc.review_clearance("CS1", {"reviewer": "RV-2"})
        t = issue_wo9_ticket(svc)
        board = svc.scheduler_board(at=T0805)
        self.assertIn("WO9#r1", board["lanes"]["waiting_terminal_handoff"])
        self.assertIn("WO10#r1", board["lanes"]["blocked_exclusive"])

        # 核票后仍在终端交接通道（等待实际开工回报）
        svc.start_check({"request_ref": "R", "ticket_id": t["id"], "at": T0803})
        board = svc.scheduler_board(at=T0805)
        item = next(i for i in board["items"] if i["order_id"] == "WO9" and i["revision"] == 1)
        self.assertEqual(item["lane"], "waiting_terminal_handoff")
        self.assertEqual(item["substate"], "start_authorized_awaiting_start_report")

    def test_终端可列出实际允许开始的票(self):
        svc = sample_service()
        issue_wo9_ticket(svc)
        view = svc.startable_for_terminal("TERM-1", at=T0803)
        self.assertEqual([x["ticket_id"] for x in view["allowed"]], ["T-0001"])
        # 换路生效后该票不再出现在允许列表
        svc.create_order({"id": "WO9", "revision": 2, "path": "C", "kind": "plain",
                          "client": "FX", "at": T0900})
        view = svc.startable_for_terminal("TERM-1", at=T0905)
        self.assertEqual(view["allowed"], [])
        self.assertIn("order_path_changed", view["blocked"][0]["reasons"])


class PersistenceTests(unittest.TestCase):
    def test_json文件持久化与重载(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.json"
            svc = Service(db)
            import_exchange(svc, inputs_dir=INPUTS)
            issue_wo9_ticket(svc)
            self.assertTrue(db.exists())
            svc2 = Service(db)
            self.assertIn("T-0001", svc2.store["tickets"])
            board = svc2.scheduler_board(at=T0805)
            self.assertIn("WO9#r1", board["lanes"]["waiting_terminal_handoff"])

    def test_交换材料重复导入幂等_缺省revision始终为1(self):
        svc = sample_service()
        # 再导一次（模拟服务重启后的 --inputs 幂等登记）
        import_exchange(svc, inputs_dir=INPUTS)
        wo9 = svc.get_order("WO9")
        self.assertEqual(sorted(wo9["revisions"], key=int), ["1", "2"])
        self.assertEqual(wo9["current_revision"], 2)
        self.assertEqual(len(svc.list_orders()), 2)  # WO9、WO10
        self.assertEqual(len(svc.list_terminal_events()), 2)
        # 显式换路才会产生 r3
        out = svc.reroute_order("WO9", {"path": "A", "planned_start": "2026-12-03T13:00:00+08:00"})
        self.assertEqual(out["order"]["current_revision"], 3)


class RegistrationShapeTests(unittest.TestCase):
    def test_计划员登记包装规格计划窗口_卫生记录含开始时间与现场确认(self):
        svc = Service()
        svc.put_routing({"equipment": ["L1"], "paths": {"P": ["L1"]}})
        svc.put_policy({"C": {"forbidden_previous": [], "reuse_age_minutes": 60,
                              "independent_review": False},
                        "reviewers": ["RV1"]})
        order = svc.create_order({
            "id": "WO1", "client": "C", "kind": "k", "path": "P",
            "planned_start": "2026-12-03T08:00:00+08:00",
            "planned_end": "2026-12-03T10:00:00+08:00",
            "spec": {"net_weight_g": 180, "carton": "X12", "label": "FX-PECTIN"}})
        rev = order["revisions"]["1"]
        self.assertEqual(rev["spec"]["carton"], "X12")
        self.assertEqual(rev["planned_end"], "2026-12-03T10:00:00+08:00")

        cs = svc.add_clearance({
            "id": "CS1", "devices": ["L1"],
            "started_at": "2026-12-03T07:00:00+08:00",
            "finished": "2026-12-03T07:20:00+08:00",
            "cleared_kinds": [], "operator": "HS1",
            "confirmations": [{"at": "2026-12-03T07:18:00+08:00",
                               "by": "HS1", "note": "手电检查无残留"}]})
        self.assertEqual(cs["confirmations"][0]["by"], "HS1")
        self.assertTrue(svc.readiness("WO1", at="2026-12-03T07:50:00+08:00")["ready"])


if __name__ == "__main__":
    unittest.main()
