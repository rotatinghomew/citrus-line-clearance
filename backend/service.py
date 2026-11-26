"""电子交接后端核心服务：工单、卫生证据、开工票、核票确认、终端回执、
影响判断、在制处置、三项决定、仓班转出与调度看板。

所有公开方法均为线程安全；db_path 给定时以 UTF-8 JSON 原子持久化。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

from .errors import ServiceError, NotFound, Conflict, ValidationFailed
from .timeutil import parse_ts, iso, now_ts
from .coverage import evaluate_path, kinds_conflict, assess_package_exposure

LIVE_HOLD_STATES = ("issued", "claimed", "start_authorized", "active", "paused")
TICKET_TERMINAL_STATES = ("revoked", "closed_disposed", "completed")
WIP_ACTIONS = ("continue_with_restrictions", "rework", "scrap", "hold_pending", "no_wip")
TRANSFER_PERMITTING_ACTIONS = ("continue_with_restrictions",)


def _empty_store() -> dict:
    return {
        "seq": {},
        "routing": {"equipment": [], "paths": {}},
        "policy": {"clients": {}, "mutually_exclusive": [], "reviewers": []},
        "orders": {},
        "clearances": {},
        "interruptions": {},
        "tickets": {},
        "confirmations": {},
        "start_requests": {},
        "terminal_events": {},
        "packages": {},
        "wip_returns": {},
        "decisions": {},
        "transfers": {},
        "audit_log": [],
    }


class Service:
    def __init__(self, db_path: str | os.PathLike | None = None, config: dict | None = None):
        self.db_path = str(db_path) if db_path else None
        defaults = {"interruption_mode": "hole",
                    "default_reuse_age_minutes": 120,
                    "default_window_minutes": 120}
        defaults.update(config or {})
        self.config = defaults
        self._lock = threading.RLock()
        if self.db_path and Path(self.db_path).exists():
            self.store = json.loads(Path(self.db_path).read_text(encoding="utf-8"))
            base = _empty_store()
            for k, v in base.items():
                self.store.setdefault(k, v if not isinstance(v, dict) else deepcopy(v))
        else:
            self.store = _empty_store()

    # ------------------------------------------------------------------ basics
    def _save(self):
        if not self.db_path:
            return
        path = Path(self.db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(self.store, ensure_ascii=False, indent=2, sort_keys=False),
                       encoding="utf-8")
        os.replace(tmp, path)

    def _commit(self):
        self._save()

    def _new_id(self, key: str, prefix: str) -> str:
        n = int(self.store["seq"].get(key, 0)) + 1
        self.store["seq"][key] = n
        return f"{prefix}-{n:04d}"

    def _audit(self, action: str, actor=None, **extra):
        row = {"at": iso(now_ts()), "action": action, "actor": actor}
        row.update(extra)
        self.store["audit_log"].append(row)

    def _known_reviewer(self, reviewer):
        """是否在约定复核员名册内。

        名册只作留痕提示：题目中的硬性资格规则是“独立复核时作业人不得自签”，
        因此这里不拒绝名册外复核员（新客户可能尚未登记名册），仅返回是否在名册内。
        """
        roster = self.store.get("policy", {}).get("reviewers") or []
        return (not roster) or (reviewer in roster)

    # ------------------------------------------------------------- reference data
    def put_routing(self, routing: dict):
        with self._lock:
            if "equipment" in routing:
                self.store["routing"]["equipment"] = list(routing["equipment"])
            if "paths" in routing:
                self.store["routing"]["paths"] = {k: list(v) for k, v in routing["paths"].items()}
            self._commit()
            return deepcopy(self.store["routing"])

    def put_policy(self, policy: dict):
        with self._lock:
            # 交换文件把客户约定直接放在顶层，保留 mutually_exclusive/reviewers。
            clients = policy.get("clients")
            if clients is None:
                reserved = {"mutually_exclusive", "reviewers"}
                clients = {k: v for k, v in policy.items() if k not in reserved}
            self.store["policy"] = {
                "clients": clients,
                "mutually_exclusive": policy.get("mutually_exclusive", []),
                "reviewers": policy.get("reviewers", []),
            }
            self._commit()
            return deepcopy(self.store["policy"])

    def add_reviewer(self, reviewer: str):
        with self._lock:
            roster = self.store["policy"].setdefault("reviewers", [])
            if reviewer not in roster:
                roster.append(reviewer)
            self._commit()
            return roster

    def path_devices(self, path_code: str):
        paths = self.store["routing"].get("paths", {})
        if path_code not in paths:
            raise ValidationFailed(f"路径代码 {path_code} 未在 routing.json 中声明")
        return list(paths[path_code])

    # ------------------------------------------------------------------- orders
    def create_order(self, data: dict):
        with self._lock:
            oid = data.get("id")
            if not oid:
                raise ValidationFailed("工单必须提供 id")
            order = self.store["orders"].get(oid)
            if order is None:
                order = {"id": oid, "current_revision": 1, "revisions": {}}
                self.store["orders"][oid] = order

            # 交换口径：同一工单编号可有不同 revision，缺省代表 1。
            # 自动生成下一 revision 只由 reroute_order 显式负责。
            rev_no = int(data["revision"]) if data.get("revision") is not None else 1

            path_code = data.get("path") or data.get("path_code")
            if not path_code:
                raise ValidationFailed("工单必须提供 path（设备路径代码）")
            if data.get("path_devices"):
                devices = list(data["path_devices"])
            else:
                devices = self.path_devices(path_code)

            planned_start = data.get("planned_start") or data.get("at")
            if planned_start:
                parse_ts(planned_start)  # 校验可解析
            planned_end = data.get("planned_end") or data.get("until")
            if planned_end:
                parse_ts(planned_end)

            existing_rev = order["revisions"].get(str(rev_no))
            rev = {
                "revision": rev_no,
                "client": data.get("client"),
                "kind": data.get("kind"),
                "path_code": path_code,
                "path_devices": devices,
                "planned_start": planned_start,
                "planned_end": planned_end,
                "spec": data.get("spec") or data.get("package_spec") or {},
                "terminal_id": data.get("terminal_id"),
                "note": data.get("note"),
                "filed_at": (existing_rev or {}).get("filed_at") or iso(now_ts()),
            }
            order["revisions"][str(rev_no)] = rev
            new_current = max(int(k) for k in order["revisions"])
            changed_route = rev_no > order.get("current_revision", 1)
            order["current_revision"] = new_current

            if changed_route:
                self._mark_reroute_impacts(oid, rev_no)
            self._audit("order_filed", data.get("filed_by"), order=oid, revision=rev_no,
                        path=path_code)
            self._commit()
            return deepcopy(order)

    def _mark_reroute_impacts(self, oid: str, new_rev: int):
        for t in self.store["tickets"].values():
            if t["order_id"] != oid or t["state"] not in LIVE_HOLD_STATES:
                continue
            key = f"reroute:{new_rev}"
            self._add_impact(t, {
                "key": key, "type": "order_rerouted",
                "new_revision": new_rev,
                "old_revision": t["order_revision"],
                "at": iso(now_ts()),
            })

    def reroute_order(self, oid: str, data: dict):
        data = dict(data or {})
        data["id"] = oid
        with self._lock:
            order = self.store["orders"].get(oid)
            if not order:
                raise NotFound("工单", oid)
            # 换路不指定 revision 时，显式追加下一 revision（而非缺省 1 的覆盖）
            if data.get("revision") is None:
                data["revision"] = max(int(k) for k in order["revisions"]) + 1
        order = self.create_order(data)
        impacts = [self.assess_ticket(t["id"]) for t in self.store["tickets"].values()
                   if t["order_id"] == oid and t["state"] in LIVE_HOLD_STATES]
        return {"order": order, "impacted_assessments": impacts}

    def get_order(self, oid: str):
        with self._lock:
            if oid not in self.store["orders"]:
                raise NotFound("工单", oid)
            return deepcopy(self.store["orders"][oid])

    def list_orders(self):
        with self._lock:
            return deepcopy(list(self.store["orders"].values()))

    def _revision(self, oid: str, revision=None):
        order = self.store["orders"].get(oid)
        if not order:
            raise NotFound("工单", oid)
        rev_no = str(revision if revision is not None else order["current_revision"])
        rev = order["revisions"].get(rev_no)
        if not rev:
            raise NotFound("工单 revision", f"{oid}r{rev_no}")
        return order, rev

    def _effective_rev_no(self, order: dict, at_dt) -> int:
        """在 at 时点实际生效的工单 revision：

        取 effective_from（计划开始时间，缺省为登记时间）不晚于 at 的最高
        revision；若所有 revision 都在未来，则回落到最低 revision（即将执行的版本）。
        这样预先登记的 09:00 换路不会反过来否定 08:03 对旧票的核票，
        而换路生效后再拿旧票发起新核票会被拒绝。
        """
        candidates = []
        for key, rev in order["revisions"].items():
            eff = parse_ts(rev.get("planned_start")) or parse_ts(rev.get("filed_at"))
            candidates.append((int(key), eff))
        live = [n for n, eff in candidates if eff is None or eff <= at_dt]
        if live:
            return max(live)
        return min(n for n, _ in candidates)

    def readiness(self, oid: str, revision=None, at: str | None = None):
        with self._lock:
            order, rev = self._revision(oid, revision)
            when = at or rev.get("planned_start") or iso(now_ts())
            evaluation = evaluate_path(self.store, rev["client"], rev["path_devices"],
                                       when, self.config)
            return {"order_id": oid, "revision": rev["revision"],
                    "path_code": rev["path_code"], "kind": rev["kind"],
                    "planned_start": rev.get("planned_start"),
                    "evaluation": evaluation,
                    "ready": evaluation["applicable"]}

    # -------------------------------------------------------------- sanitation
    def add_clearance(self, data: dict):
        with self._lock:
            cid = data.get("id") or self._new_id("clearance", "CS")
            parse_ts(data["finished"]) if data.get("finished") else None
            if not data.get("finished"):
                raise ValidationFailed("清场/卫生记录必须提供 finished 完成时间")
            if not data.get("devices"):
                raise ValidationFailed("卫生记录必须提供实际覆盖的 devices 编号列表")

            existing = self.store["clearances"].get(cid)
            rec = {
                "id": cid,
                "devices": list(data["devices"]),
                "started_at": data.get("started_at") or data.get("started"),
                "finished": data["finished"],
                "cleared_kinds": list(data.get("cleared_kinds", [])),
                "operator": data.get("operator"),
                "confirmations": data.get("confirmations", []),
                "operator_confirmed": data.get("operator_confirmed", False),
                "reported": data.get("reported"),
                "note": data.get("note"),
            }
            if data.get("review"):
                rec["review"] = data["review"]
            elif existing and existing.get("review"):
                # 重复导入交换原件不得冲掉服务上已作出的复核/撤回决定
                rec["review"] = existing["review"]
            elif data.get("reviewer"):
                rec["review"] = {"reviewer": data["reviewer"], "decision": "approved",
                                 "at": data.get("reviewed_at") or data["finished"]}
            if existing and existing.get("corrections"):
                rec["corrections"] = existing["corrections"]
            self.store["clearances"][cid] = rec
            self._audit("clearance_registered", data.get("operator"), clearance=cid)
            self._commit()
            return deepcopy(rec)

    def add_interruption(self, data: dict):
        with self._lock:
            iid = data.get("id") or self._new_id("interruption", "BREAK")
            if not data.get("open_from"):
                raise ValidationFailed("覆盖中断必须提供实际 open_from")
            parse_ts(data["open_from"])
            parse_ts(data["open_until"]) if data.get("open_until") else None
            rec = {
                "id": iid,
                "devices": list(data.get("devices", [])),
                "open_from": data["open_from"],
                "open_until": data.get("open_until"),
                "reported": data.get("reported"),
                "action": data.get("action", "coverage_interrupted"),
                "reason": data.get("reason"),
                "recorded_at": iso(now_ts()),
            }
            self.store["interruptions"][iid] = rec
            impacted = []
            for t in self.store["tickets"].values():
                if t["state"] not in LIVE_HOLD_STATES:
                    continue
                if set(t["path_devices"]) & set(rec["devices"]):
                    self._add_impact(t, {
                        "key": f"interruption:{iid}",
                        "type": "coverage_interrupted",
                        "interruption_id": iid,
                        "at": iso(now_ts()),
                    })
                    impacted.append(t["id"])
            self._audit("coverage_interruption_registered", interruption=iid,
                        impacted_tickets=impacted)
            self._commit()
            out = deepcopy(rec)
            out["impacted_ticket_ids"] = impacted
            return out

    def _add_impact(self, ticket: dict, impact: dict):
        ticket.setdefault("impacts", [])
        if not any(x.get("key") == impact["key"] for x in ticket["impacts"]):
            ticket["impacts"].append(impact)

    def review_clearance(self, cid: str, data: dict):
        with self._lock:
            c = self.store["clearances"].get(cid)
            if not c:
                raise NotFound("卫生记录", cid)
            action = data.get("action") or data.get("decision") or "approve"
            reviewer = data.get("reviewer")
            if not reviewer:
                raise ValidationFailed("复核必须提供 reviewer")
            in_roster = self._known_reviewer(reviewer)

            if action in ("withdraw", "withdrawn"):
                old = c.get("review") or {}
                c["review"] = {
                    **old,
                    "reviewer": reviewer,
                    "reviewer_in_roster": in_roster,
                    "decision": "withdrawn",
                    "withdrawn": True,
                    "at": iso(now_ts()),
                    "withdrawn_at": data.get("at") or iso(now_ts()),
                    "reason": data.get("reason"),
                }
                for t in self.store["tickets"].values():
                    if cid in t.get("evidence_ids", []):
                        self._add_impact(t, {
                            "key": f"review_withdrawn:{cid}:{c['review']['withdrawn_at']}",
                            "type": "review_withdrawn", "clearance_id": cid,
                            "at": iso(now_ts()),
                        })
                self._audit("review_withdrawn", reviewer, clearance=cid)
            else:
                if data.get("independent_required") and reviewer == c.get("operator"):
                    raise ServiceError(
                        "self_approval_forbidden",
                        "客户要求独立复核：执行该卫生作业的人不能自行签准", 422,
                        {"operator": c.get("operator"), "reviewer": reviewer})
                c["review"] = {"reviewer": reviewer, "decision": "approved",
                               "reviewer_in_roster": in_roster,
                               "at": data.get("at") or iso(now_ts()),
                               "note": data.get("note"),
                               "independent_required": bool(data.get("independent_required"))}
                self._audit("review_approved", reviewer, clearance=cid)
            self._commit()
            return deepcopy(c)

    def reuse_scope(self, clearance_id: str, client: str, at: str | None = None):
        """该检查在某客户口径/时点下还能完整覆盖哪些已声明路径。"""
        with self._lock:
            c = self.store["clearances"].get(clearance_id)
            if not c:
                raise NotFound("卫生记录", clearance_id)
            when = parse_ts(at) if at else now_ts()
            pol = self.store["policy"]["clients"].get(client)
            age = int(pol.get("reuse_age_minutes", 120)) if pol else \
                self.config["default_reuse_age_minutes"]
            fin = parse_ts(c["finished"])
            expires = fin + timedelta(minutes=age)
            from .coverage import clearance_effectiveness
            effective, reason, _ = clearance_effectiveness(c, pol)
            usable_time = effective and fin <= when <= expires
            paths = []
            for code, devs in self.store["routing"]["paths"].items():
                contained = set(devs) <= set(c["devices"])
                ev = evaluate_path(self.store, client, devs, when, self.config)
                paths.append({"path": code, "devices": devs,
                              "fully_contained_in_check": contained,
                              "path_applicable_at_time": ev["applicable"],
                              "blockers": ev["blockers"]})
            return {"clearance_id": clearance_id, "client": client, "at": iso(when),
                    "effective": effective, "ineffective_reason": reason,
                    "expires_at": iso(expires), "usable_at_time": usable_time,
                    "paths": paths}

    # ----------------------------------------------------------------- tickets
    def request_ticket(self, oid: str, data: dict | None = None):
        data = data or {}
        with self._lock:
            order, rev = self._revision(oid, data.get("revision"))
            expected_start = data.get("expected_start") or data.get("at") \
                or rev.get("planned_start") or iso(now_ts())
            when = parse_ts(expected_start)
            evaluation = evaluate_path(self.store, rev["client"], rev["path_devices"],
                                       when, self.config)
            if not evaluation["applicable"]:
                raise ServiceError(
                    "sanitation_not_ready",
                    "整条实际路径尚不具备在预计开工时有效的适用证据，不能签发开工票",
                    422, evaluation)

            app_ref = data.get("application_ref")
            if app_ref:
                for t in self.store["tickets"].values():
                    if t.get("application_ref") == app_ref:
                        return deepcopy(t)

            for t in self.store["tickets"].values():
                if (t["order_id"] == oid and t["order_revision"] == rev["revision"]
                        and t["state"] in LIVE_HOLD_STATES):
                    raise Conflict("active_ticket_exists",
                                   "该工单 revision 已有有效开工票",
                                   {"ticket_id": t["id"], "state": t["state"]})

            tid = data.get("ticket_id") or data.get("id") or self._new_id("ticket", "T")
            if tid in self.store["tickets"]:
                raise Conflict("ticket_id_taken", f"开工票编号已存在: {tid}")

            conflicts = self._exclusive_conflicts(
                rev["path_devices"], rev["kind"], at=when, exclude_order=oid)
            if conflicts:
                # 已签发的票即“单纯预约”，也占用互斥路径；调度不能在确认结果
                # 未明或票仍有效时把共用设备分给另一张互斥工单。
                raise Conflict(
                    "exclusive_path_held",
                    "预计开工时点共用设备已被互斥工单的有效票/确认占用，不能排程/开票",
                    {"conflicts": conflicts})
            ticket = {
                "id": tid,
                "application_ref": app_ref,
                "order_id": oid,
                "order_revision": rev["revision"],
                "path_code": rev["path_code"],
                "path_devices": rev["path_devices"],
                "client": rev["client"],
                "kind": rev["kind"],
                "expected_start": iso(when),
                "terminal_id": data.get("terminal_id") or rev.get("terminal_id"),
                "state": "issued",
                "issued_at": iso(now_ts()),
                "issued_by": data.get("requested_by"),
                "claim": None,
                "confirmation_ids": [],
                "current_confirmation_id": None,
                "evidence_ids": evaluation["evidence_ids"],
                "evidence_snapshot": evaluation,
                "mutex_check": {"conflicts_at_issue": []},
                "impacts": [],
                "wip_return_ids": [],
                "package_ids": [],
            }
            self.store["tickets"][tid] = ticket
            self._audit("ticket_issued", data.get("requested_by"), ticket=tid, order=oid,
                        revision=rev["revision"], path=rev["path_code"])
            self._commit()
            return deepcopy(ticket)

    def get_ticket(self, tid: str):
        with self._lock:
            return deepcopy(self._ticket(tid))

    def _ticket(self, tid: str) -> dict:
        t = self.store["tickets"].get(tid)
        if not t:
            raise NotFound("开工票", tid)
        return t

    def claim_ticket(self, tid: str, data: dict | None = None):
        data = data or {}
        with self._lock:
            t = self._ticket(tid)
            if t["state"] in ("revoked", "closed_disposed"):
                raise Conflict("ticket_not_live", f"开工票已{t['state']}，不能领取",
                               {"state": t["state"]})
            terminal_id = data.get("terminal_id")
            if t.get("terminal_id") and terminal_id and t["terminal_id"] != terminal_id:
                raise ValidationFailed("terminal_mismatch: 该票已指定给另一终端",
                                       {"ticket_terminal": t["terminal_id"],
                                        "terminal_id": terminal_id})
            if terminal_id:
                t["terminal_id"] = terminal_id
            if not t.get("claim"):
                t["claim"] = {"at": data.get("at") or iso(now_ts()),
                              "by": data.get("by"), "terminal_id": terminal_id}
            if t["state"] == "issued":
                t["state"] = "claimed"
            self._audit("ticket_claimed", data.get("by"), ticket=tid, terminal=terminal_id)
            self._commit()
            return deepcopy(t)

    # ------------------------------------------------------------------- mutex
    def _exclusive_conflicts(self, devices, kind, at=None, window_start=None,
                             window_end=None, exclude_order=None, exclude_ticket=None):
        devices = set(devices or [])
        at_dt = parse_ts(at) if at else None
        ws = parse_ts(window_start) if window_start else at_dt
        we = parse_ts(window_end) if window_end else None
        out = []
        for t in self.store["tickets"].values():
            if t["id"] == exclude_ticket or t["order_id"] == exclude_order:
                continue
            if t["state"] not in LIVE_HOLD_STATES:
                continue
            if not kinds_conflict(self.store, kind, t.get("kind")):
                continue
            shared = devices & set(t.get("path_devices", []))
            if not shared:
                continue

            hold_start = parse_ts(t.get("expected_start")) or parse_ts(t.get("issued_at"))
            if t["state"] in ("start_authorized", "active", "paused"):
                hold_end = None  # 已进入交接/生产，占用持续到终态
            else:
                rev = None
                order = self.store["orders"].get(t["order_id"])
                if order:
                    rev = order["revisions"].get(str(t["order_revision"]))
                hold_end = parse_ts(rev.get("planned_end")) if rev else None
                if hold_end is None and hold_start is not None:
                    hold_end = hold_start + timedelta(minutes=self.config["default_window_minutes"])

            if at_dt is not None:
                if hold_start and at_dt < hold_start:
                    continue
                if hold_end and at_dt > hold_end and t["state"] in ("issued", "claimed"):
                    continue
            elif ws is not None:
                req_end = we or (ws + timedelta(minutes=self.config["default_window_minutes"]))
                if hold_start and hold_end and hold_end < ws:
                    continue
                if hold_start and req_end < hold_start:
                    continue

            out.append({
                "ticket_id": t["id"], "order_id": t["order_id"],
                "revision": t["order_revision"], "kind": t["kind"],
                "state": t["state"], "shared_devices": sorted(shared),
                "confirmation_id": t.get("current_confirmation_id"),
                "hold_start": iso(hold_start), "hold_end": iso(hold_end),
            })
        return out

    # ---------------------------------------------------------- start checks
    def start_check(self, data: dict):
        data = data or {}
        request_ref = data.get("request_ref") or data.get("request_id")
        if not request_ref:
            raise ValidationFailed("终端核票必须提供 request_ref（原请求标识，用于丢失响应后重查）")
        fingerprint = {
            "ticket_id": data.get("ticket_id") or data.get("ticket_ref"),
            "terminal_id": data.get("terminal_id"),
            "order_id": data.get("order_id"),
        }
        with self._lock:
            req = self.store["start_requests"].get(request_ref)
            if req:
                if req.get("fingerprint") != fingerprint:
                    raise Conflict("idempotency_key_reused",
                                   "同一 request_ref 携带了不同的核票请求内容",
                                   {"request_ref": request_ref,
                                    "stored": req.get("fingerprint"),
                                    "incoming": fingerprint})
                if req["status"] == "confirmed":
                    auth = self.store["confirmations"][req["confirmation_id"]]
                    return {"replayed": True, "request_ref": request_ref,
                            "confirmation": deepcopy(auth)}
                if req["status"] == "rejected":
                    err = req.get("error", {})
                    raise ServiceError(err.get("code", "start_check_rejected"),
                                       err.get("message", "原核票请求被拒绝"),
                                       err.get("status", 409), err.get("details"))
                # status == received：上次处理结果未明，继续推进（不产生第二张确认）

            req = req or {"request_ref": request_ref, "fingerprint": fingerprint,
                          "status": "received", "received_at": iso(now_ts())}
            self.store["start_requests"][request_ref] = req
            self._commit()

            try:
                result = self._do_start_check(data, request_ref, req)
            except ServiceError as e:
                req["status"] = "rejected"
                req["error"] = {"code": e.code, "message": e.message,
                                "status": e.status, "details": e.details}
                req["settled_at"] = iso(now_ts())
                self._commit()
                raise
            req["status"] = "confirmed"
            req["confirmation_id"] = result["confirmation"]["id"]
            req["settled_at"] = iso(now_ts())
            self._commit()
            return result

    def _do_start_check(self, data, request_ref, req):
        tid = data.get("ticket_id") or data.get("ticket_ref")
        if not tid:
            raise ValidationFailed("核票请求必须提供 ticket_id")
        t = self._ticket(tid)

        if t["state"] in ("revoked", "closed_disposed"):
            raise ServiceError("ticket_not_live", f"开工票状态为 {t['state']}，不能核票开工",
                               403, {"ticket_id": tid, "state": t["state"]})
        if t["state"] == "completed":
            raise Conflict("ticket_completed", "该票对应作业已经完成", {"ticket_id": tid})

        when = parse_ts(data.get("at")) if data.get("at") else now_ts()
        order = self.store["orders"][t["order_id"]]
        effective_rev = self._effective_rev_no(order, when)
        if effective_rev != t["order_revision"]:
            raise Conflict(
                "order_path_changed",
                "工单已换路/升版，旧票只对应领票时的工单与路径，不能启动换线后的工单；"
                "如未收到上次确认，请用同一 request_ref 重查原请求",
                {"ticket_id": tid, "ticket_revision": t["order_revision"],
                 "effective_revision_at_check": effective_rev,
                 "current_revision": order["current_revision"],
                 "ticket_path": t["path_code"]})

        terminal_id = data.get("terminal_id")
        if t.get("terminal_id") and terminal_id and t["terminal_id"] != terminal_id:
            raise ServiceError("terminal_mismatch", "核票终端与票/交接指定终端不一致", 422,
                               {"ticket_terminal": t["terminal_id"],
                                "terminal_id": terminal_id})

        if t.get("current_confirmation_id"):
            raise Conflict("start_already_authorized",
                           "该票已有开工确认；响应丢失请用原 request_ref 重查，"
                           "暂停后续作请走 resume-check",
                           {"confirmation_id": t["current_confirmation_id"]})

        evaluation = evaluate_path(self.store, t["client"], t["path_devices"], when,
                                   self.config)
        if not evaluation["applicable"]:
            raise Conflict("sanitation_no_longer_applicable",
                           "核票时点证据已不适用，不能开工；请评估并收回旧票或消除卫生缺口",
                           evaluation)

        conflicts = self._exclusive_conflicts(
            t["path_devices"], t["kind"], at=when, exclude_order=t["order_id"],
            exclude_ticket=tid)
        if conflicts:
            raise Conflict("exclusive_path_held",
                           "共用设备正被互斥工单的有效票/确认占用，不能分给本工单",
                           {"conflicts": conflicts})

        auth_id = self._new_id("confirmation", "AUTH")
        auth = {
            "id": auth_id,
            "request_ref": request_ref,
            "ticket_id": tid,
            "order_id": t["order_id"],
            "order_revision": t["order_revision"],
            "path_code": t["path_code"],
            "path_devices": t["path_devices"],
            "terminal_id": terminal_id or t.get("terminal_id"),
            "granted_at": iso(when),
            "status": "confirmed",
            "receipts": [],
            "actual_started_at": None,
        }
        self.store["confirmations"][auth_id] = auth
        t["confirmation_ids"].append(auth_id)
        t["current_confirmation_id"] = auth_id
        t["state"] = "start_authorized"
        if terminal_id:
            t["terminal_id"] = terminal_id
        self._audit("start_confirmation_granted", terminal_id, confirmation=auth_id,
                    ticket=tid, order=t["order_id"])
        return {"replayed": False, "request_ref": request_ref,
                "confirmation": deepcopy(auth)}

    def get_start_check(self, request_ref: str):
        with self._lock:
            req = self.store["start_requests"].get(request_ref)
            if not req:
                raise NotFound("核票请求", request_ref)
            out = deepcopy(req)
            if req.get("confirmation_id"):
                out["confirmation"] = deepcopy(
                    self.store["confirmations"][req["confirmation_id"]])
            return out

    def resume_check(self, data: dict):
        """暂停后续作：必须有允许沿用旧半成品的处置决定，且证据在续作时点有效。"""
        with self._lock:
            tid = data.get("ticket_id")
            t = self._ticket(tid)
            auth_id = t.get("current_confirmation_id")
            if not auth_id:
                raise Conflict("no_original_authorization", "原票没有开工确认，应重新核票")
            when = parse_ts(data.get("at")) if data.get("at") else now_ts()
            evaluation = evaluate_path(self.store, t["client"], t["path_devices"], when,
                                       self.config)
            if not evaluation["applicable"]:
                raise Conflict("sanitation_not_ready_for_resume",
                               "续作时点卫生证据不适用，须先消除卫生缺口", evaluation)
            reuse = None
            for d in self.store["decisions"].values():
                if (d["kind"] == "wip_reuse" and d.get("ticket_id") == tid
                        and d.get("can_continue")):
                    reuse = d
            if t.get("package_ids") and not reuse:
                raise Conflict("wip_reuse_decision_required",
                               "复核员尚未作出是否沿用旧半成品的决定")
            conflicts = self._exclusive_conflicts(
                t["path_devices"], t["kind"], at=when, exclude_order=t["order_id"],
                exclude_ticket=tid)
            if conflicts:
                raise Conflict("exclusive_path_held", "互斥路径仍被占用",
                               {"conflicts": conflicts})
            token = {"resume_allowed": True, "ticket_id": tid,
                     "authorization_id": auth_id,
                     "wip_reuse_decision_id": reuse["id"] if reuse else None,
                     "resume_at": iso(when)}
            self._audit("resume_authorized", data.get("terminal_id"), ticket=tid)
            self._commit()
            return token

    # -------------------------------------------------------- terminal receipts
    def ingest_events(self, payload):
        with self._lock:
            if isinstance(payload, dict) and isinstance(payload.get("events"), list):
                events = payload["events"]
            elif isinstance(payload, list):
                events = payload
            elif isinstance(payload, dict) and payload.get("action"):
                events = [payload]
            else:
                raise ValidationFailed("终端报文必须是事件对象或事件数组")
            results = []
            for ev in events:
                results.append(self._ingest_one(ev))
            self._commit()
            return deepcopy(results)

    def _ingest_one(self, ev: dict):
        eid = ev.get("id") or self._new_id("terminal_event", "EV")
        existing = self.store["terminal_events"].get(eid)
        if existing:
            if ev.get("correction") or ev.get("correction_id"):
                existing.setdefault("corrections", []).append(
                    {"correction_id": ev.get("correction_id"), "received": deepcopy(ev)})
                self._reconcile_event(existing)
                return existing
            if existing.get("action") == ev.get("action") and \
                    existing.get("at") == ev.get("at"):
                # 终端重发/补推同一事实：重新核对一次（应用副作用幂等），
                # 使授权建立前挂起的回执能在重投时自动关联原授权。
                self._reconcile_event(existing)
                out = deepcopy(existing)
                out["duplicate"] = True
                return out
            raise Conflict("duplicate_event_id",
                           f"终端事件编号 {eid} 已存在且内容不一致；更正请带 correction 标识")

        rec = deepcopy(ev)
        rec["id"] = eid
        rec["received_at"] = iso(now_ts())
        rec.setdefault("reconciliation", {"status": "pending"})
        rec["applied"] = False
        self.store["terminal_events"][eid] = rec
        self._reconcile_event(rec)
        self._audit("terminal_event_received", ev.get("terminal"), event=eid,
                    terminal_action=ev.get("action"),
                    reconciliation=rec["reconciliation"]["status"])
        return rec

    def reconcile_all(self):
        with self._lock:
            summary = {"matched": 0, "mismatch": 0, "unmatched_awaiting_authorization": 0}
            for rec in self.store["terminal_events"].values():
                if rec.get("reconciliation", {}).get("status") != "matched":
                    self._reconcile_event(rec)
                st = rec["reconciliation"]["status"]
                if st in summary:
                    summary[st] += 1
            self._commit()
            return summary

    def _reconcile_event(self, rec: dict):
        order_id = rec.get("order") or rec.get("order_id")
        when = parse_ts(rec.get("at"))
        checks = []
        if not order_id or when is None:
            rec["reconciliation"] = {"status": "invalid",
                                     "reasons": ["事件缺少 order 或可解析的 at 时间"]}
            return

        explicit = rec.get("authorization_id")
        candidates = [a for a in self.store["confirmations"].values()
                      if a["order_id"] == order_id]
        auth = None
        if explicit:
            auth = self.store["confirmations"].get(explicit)
            if not auth:
                rec["reconciliation"] = {"status": "mismatch",
                                         "reasons": [f"指定授权 {explicit} 不存在"]}
                return
        else:
            timed = [a for a in candidates
                     if parse_ts(a["granted_at"]) <= when]
            if timed:
                auth = max(timed, key=lambda a: parse_ts(a["granted_at"]))

        if not auth:
            rec["reconciliation"] = {
                "status": "unmatched_awaiting_authorization",
                "reasons": ["找不到不晚于事件时间的开工确认；待授权建立后重新核对"],
                "candidate_authorization_ids": [a["id"] for a in candidates]}
            return

        ticket = self.store["tickets"][auth["ticket_id"]]
        ok = True

        terminal = rec.get("terminal") or rec.get("terminal_id")
        if auth.get("terminal_id") and terminal and auth["terminal_id"] != terminal:
            ok = False
            checks.append({"code": "terminal_match", "ok": False,
                           "expected": auth["terminal_id"], "actual": terminal})
        else:
            checks.append({"code": "terminal_match", "ok": True})

        if when < parse_ts(auth["granted_at"]):
            ok = False
            checks.append({"code": "timing_after_confirmation", "ok": False,
                           "granted_at": auth["granted_at"], "event_at": rec.get("at")})
        else:
            checks.append({"code": "timing_after_confirmation", "ok": True})

        for pkg in rec.get("packages", []) or []:
            ppath = pkg.get("path") or pkg.get("path_code")
            if ppath and ppath != auth["path_code"]:
                ok = False
                checks.append({"code": "package_path_matches_authorization", "ok": False,
                               "package_id": pkg.get("id"),
                               "expected": auth["path_code"], "actual": ppath})
        checks.append({"code": "order_snapshot_match", "ok": True,
                       "order_id": order_id, "revision": auth["order_revision"],
                       "path": auth["path_code"]})

        rec["authorization_id"] = auth["id"]
        rec["ticket_id"] = auth["ticket_id"]
        rec["reconciliation"] = {"status": "matched" if ok else "mismatch",
                                 "checks": checks}
        if not ok:
            return

        if rec["id"] not in auth["receipts"]:
            auth["receipts"].append(rec["id"])
        if not rec.get("applied"):
            self._apply_event(rec, auth, ticket)
            rec["applied"] = True

    def _apply_event(self, rec: dict, auth: dict, ticket: dict):
        action = rec.get("action")
        when = rec["at"]
        if action == "started":
            ticket["actual_started_at"] = min(
                x for x in [ticket.get("actual_started_at"), when] if x) \
                if ticket.get("actual_started_at") else when
            ticket["started_event_id"] = rec["id"]
            auth["actual_started_at"] = ticket["actual_started_at"]
            if ticket["state"] in ("issued", "claimed", "start_authorized"):
                ticket["state"] = "active"
        elif action == "paused":
            if ticket["state"] not in ("completed", "closed_disposed", "revoked"):
                ticket["state"] = "paused"
            ticket.setdefault("pauses", []).append(
                {"event_id": rec["id"], "at": when, "reported": rec.get("reported")})
            for pkg in rec.get("packages", []) or []:
                self._register_package(pkg, rec, auth, ticket)
        elif action == "completed":
            ticket["actual_completed_at"] = when
            ticket["completed_event_id"] = rec["id"]
            ticket["completion"] = {k: rec.get(k) for k in
                                    ("completed_count", "good_count", "produced_count",
                                     "scrap_count", "count") if k in rec}
            if ticket["state"] not in ("closed_disposed", "revoked"):
                ticket["state"] = "completed"

    def _register_package(self, pkg: dict, rec: dict, auth: dict, ticket: dict):
        pid = pkg.get("id") or self._new_id("package", "P")
        path_code = pkg.get("path") or pkg.get("path_code") or auth["path_code"]
        if path_code == auth["path_code"]:
            devices = list(auth["path_devices"])
        else:
            devices = self.store["routing"]["paths"].get(path_code, [])
        existing = self.store["packages"].get(pid)
        if existing:
            existing.setdefault("source_event_ids", []).append(rec["id"])
            return existing
        row = {
            "id": pid,
            "order_id": ticket["order_id"],
            "ticket_id": ticket["id"],
            "authorization_id": auth["id"],
            "path_code": path_code,
            "path_devices": devices,
            "exposed_at": pkg.get("exposed_at"),
            "count": pkg.get("count", 0),
            "first_seen_event": rec["id"],
            "source_event_ids": [rec["id"]],
            "wip_decision_id": None,
            "can_continue": None,
            "release_decision_id": None,
            "released": False,
            "transferred_qty": 0,
            "transfer_ids": [],
        }
        self.store["packages"][pid] = row
        if pid not in ticket["package_ids"]:
            ticket["package_ids"].append(pid)
        return row

    def list_terminal_events(self):
        with self._lock:
            return deepcopy(list(self.store["terminal_events"].values()))

    # ------------------------------------------------- impact / recall / close
    def assess_ticket(self, tid: str, at: str | None = None):
        with self._lock:
            t = self._ticket(tid)
            order = self.store["orders"][t["order_id"]]
            auth = self.store["confirmations"].get(t.get("current_confirmation_id")) \
                if t.get("current_confirmation_id") else None
            if not auth and t["confirmation_ids"]:
                auth = self.store["confirmations"].get(t["confirmation_ids"][-1])

            eval_expected = evaluate_path(self.store, t["client"], t["path_devices"],
                                          t["expected_start"], self.config)
            when_dt = parse_ts(at) if at else now_ts()
            eval_now = evaluate_path(self.store, t["client"], t["path_devices"],
                                     when_dt, self.config)
            packages = [self.store["packages"][pid] for pid in t.get("package_ids", [])
                        if pid in self.store["packages"]]
            exposure = [assess_package_exposure(self.store, p) for p in packages]

            wip_returns = [w for w in self.store["wip_returns"].values()
                           if w["ticket_id"] == tid]
            wip_decisions = [d for d in self.store["decisions"].values()
                             if d["kind"] == "wip_reuse" and d.get("ticket_id") == tid]
            decisions = [d["id"] for d in wip_decisions]
            decided_pkgs = {pid for d in wip_decisions
                            for pid in d.get("package_ids", [])}
            missing_pkg_decisions = [p["id"] for p in packages if p["id"] not in decided_pkgs]

            disposition_complete = bool(
                auth and wip_returns and wip_decisions and not missing_pkg_decisions)

            if t["state"] == "revoked":
                resolution = "revoked"
            elif t["state"] == "closed_disposed":
                resolution = "closed_disposed"
            elif not auth:
                resolution = "recallable"
            else:
                resolution = "wip_disposition_required"

            return {
                "ticket_id": tid,
                "state": t["state"],
                "resolution": resolution,
                "order_id": t["order_id"],
                "ticket_revision": t["order_revision"],
                "current_revision": order["current_revision"],
                "effective_revision_at_assessment": self._effective_rev_no(order, when_dt),
                "order_changed": order["current_revision"] != t["order_revision"],
                "path_code": t["path_code"],
                "impacts": deepcopy(t.get("impacts", [])),
                "authorization": None if not auth else {
                    "id": auth["id"], "granted_at": auth["granted_at"],
                    "request_ref": auth["request_ref"],
                    "terminal_id": auth.get("terminal_id")},
                "actual_started_at": t.get("actual_started_at"),
                "started_event_id": t.get("started_event_id"),
                "evidence_at_expected_start": {
                    "applicable": eval_expected["applicable"],
                    "blockers": eval_expected["blockers"],
                    "evidence_ids": eval_expected["evidence_ids"]},
                "evidence_now": {"applicable": eval_now["applicable"],
                                 "at": eval_now["at"],
                                 "blockers": eval_now["blockers"],
                                 "evidence_ids": eval_now["evidence_ids"]},
                "package_exposure": exposure,
                "wip_return_ids": [w["id"] for w in wip_returns],
                "wip_reuse_decision_ids": decisions,
                "missing_package_decisions": missing_pkg_decisions,
                "disposition_complete": disposition_complete,
            }

    def recall_ticket(self, tid: str, data: dict | None = None):
        data = data or {}
        with self._lock:
            t = self._ticket(tid)
            if t["state"] == "revoked":
                return deepcopy(t)
            assessment = self.assess_ticket(tid)
            if assessment["authorization"]:
                raise Conflict(
                    "wip_disposition_required",
                    "已有一次得到开工确认授权的开工，旧票不能直接收回；"
                    "班组须交回在制数量，复核员作出处置后再关闭该票",
                    {"assessment": assessment})
            if t["state"] == "closed_disposed":
                raise Conflict("ticket_closed", "该票已完成处置关闭")
            t["state"] = "revoked"
            t["revocation"] = {"at": data.get("at") or iso(now_ts()),
                               "by": data.get("by"), "reason": data.get("reason")}
            self._audit("ticket_revoked", data.get("by"), ticket=tid,
                        reason=data.get("reason"))
            self._commit()
            return deepcopy(t)

    def close_after_disposition(self, tid: str, data: dict | None = None):
        data = data or {}
        with self._lock:
            t = self._ticket(tid)
            a = self.assess_ticket(tid)
            if not a["authorization"]:
                raise Conflict("no_authorized_start", "该票没有开工确认，直接收回即可")
            if not a["wip_return_ids"]:
                raise Conflict("wip_return_required",
                               "班组尚未交回在制数量（确认后未实际生产可交回 0 件并说明）")
            if not a["wip_reuse_decision_ids"]:
                raise Conflict("wip_disposition_required",
                               "复核员尚未作出在制处置决定（无在制也须作出 no_wip 结论）")
            if a["missing_package_decisions"]:
                raise Conflict("wip_disposition_required",
                               "仍有在制包装件没有处置决定",
                               {"packages": a["missing_package_decisions"]})
            t["state"] = "closed_disposed"
            t["disposition_closure"] = {"at": data.get("at") or iso(now_ts()),
                                        "by": data.get("by"), "note": data.get("note")}
            self._audit("ticket_closed_after_disposition", data.get("by"), ticket=tid)
            self._commit()
            return deepcopy(t)

    # ------------------------------------------------------------ WIP returns
    def _resolve_ticket_locked(self, data: dict) -> dict:
        if data.get("ticket_id"):
            return self._ticket(data["ticket_id"])
        if data.get("authorization_id"):
            auth = self.store["confirmations"].get(data["authorization_id"])
            if not auth:
                raise NotFound("开工确认", data["authorization_id"])
            return self._ticket(auth["ticket_id"])
        if data.get("order_id"):
            oid = data["order_id"]
            candidates = [t for t in self.store["tickets"].values() if t["order_id"] == oid]
            if not candidates:
                raise NotFound("工单的开工票", oid)
            return candidates[-1]
        raise ValidationFailed("必须提供 ticket_id / authorization_id / order_id 之一")

    def submit_wip_return(self, data: dict):
        with self._lock:
            t = self._resolve_ticket_locked(data)
            if not t.get("current_confirmation_id"):
                raise Conflict("no_authorized_start",
                               "只有已给出开工确认的票需要交回在制；单纯预约可直接撤票释放路径")
            rid = data.get("id") or self._new_id("wip_return", "WR")
            items = []
            for item in data.get("items", []):
                pid = item.get("package_id")
                count = item.get("count", 0)
                if not isinstance(count, int) or count < 0:
                    raise ValidationFailed("在制交回数量必须是非负整数", {"item": item})
                if pid:
                    pkg = self.store["packages"].get(pid)
                    if not pkg:
                        raise NotFound("包装件", pid)
                    if pkg["ticket_id"] != t["id"]:
                        raise ValidationFailed("包装件不属于该票授权",
                                               {"package_id": pid, "ticket_id": t["id"]})
                items.append({"package_id": pid, "count": count, "note": item.get("note")})
            rec = {"id": rid, "ticket_id": t["id"],
                   "authorization_id": t["current_confirmation_id"],
                   "order_id": t["order_id"], "by": data.get("by"),
                   "at": data.get("at") or iso(now_ts()),
                   "items": items, "note": data.get("note")}
            self.store["wip_returns"][rid] = rec
            t.setdefault("wip_return_ids", []).append(rid)
            self._audit("wip_returned", data.get("by"), wip_return=rid, ticket=t["id"])
            self._commit()
            return deepcopy(rec)

    # --------------------------------------------------------------- decisions
    def create_wip_reuse_decision(self, data: dict):
        with self._lock:
            reviewer = data.get("reviewer")
            in_roster = self._known_reviewer(reviewer)
            action = data.get("action") or ("continue_with_restrictions"
                                            if data.get("can_continue") else "hold_pending")
            if action not in WIP_ACTIONS:
                raise ValidationFailed("未知处置动作", {"allowed": WIP_ACTIONS})
            can_continue = data.get("can_continue")
            if can_continue is None:
                can_continue = action == "continue_with_restrictions"
            if can_continue and not (data.get("restrictions") or "").strip():
                raise ValidationFailed(
                    "准予接着做时必须注明限制（restrictions），例如仅允许中断前暴露单元")

            t = self._resolve_ticket_locked(data)
            auth_id = data.get("authorization_id") or t.get("current_confirmation_id")
            pkg_ids = list(data.get("package_ids", []))
            packages = []
            for pid in pkg_ids:
                p = self.store["packages"].get(pid)
                if not p:
                    raise NotFound("包装件", pid)
                if p["ticket_id"] != t["id"]:
                    raise ValidationFailed("包装件与所核票/授权不一致", {"package_id": pid})
                packages.append(p)

            basis = [assess_package_exposure(self.store, p) for p in packages]
            overridden = bool(can_continue and any(b["affected"] for b in basis))
            if overridden and not (data.get("rationale") or "").strip():
                raise ValidationFailed(
                    "系统按实际路径与暴露时间判定受影响的包装件若仍准予沿用，"
                    "必须给出 rationale 说明并留痕")

            did = data.get("id") or self._new_id("decision", "D")
            dec = {
                "id": did, "kind": "wip_reuse",
                "order_id": t["order_id"], "ticket_id": t["id"],
                "authorization_id": auth_id,
                "package_ids": pkg_ids, "action": action,
                "can_continue": can_continue,
                "restrictions": data.get("restrictions"),
                "reviewer": reviewer,
                "reviewer_in_roster": in_roster,
                "rationale": data.get("rationale"),
                "reviewer_overrode_impact": overridden,
                "evidence_basis": basis,
                "at": data.get("at") or iso(now_ts()),
            }
            self.store["decisions"][did] = dec
            for p in packages:
                p["wip_decision_id"] = did
                p["can_continue"] = can_continue
            self._audit("wip_reuse_decided", reviewer, decision=did, ticket=t["id"],
                        can_continue=can_continue)
            self._commit()
            return deepcopy(dec)

    def create_ticket_choice_decision(self, data: dict):
        with self._lock:
            oid = data.get("order_id")
            if oid not in self.store["orders"]:
                raise NotFound("工单", str(oid))
            chosen = data.get("chosen_ticket_id")
            ct = self.store["tickets"].get(chosen) if chosen else None
            if not ct:
                raise NotFound("选定的开工票", str(chosen))
            if ct["order_id"] != oid:
                raise ValidationFailed("选定票不属于该工单")
            replaced = data.get("replaced_ticket_id")
            if replaced and replaced not in self.store["tickets"]:
                raise NotFound("被替代的开工票", replaced)
            did = data.get("id") or self._new_id("decision", "D")
            dec = {"id": did, "kind": "ticket_choice", "order_id": oid,
                   "chosen_ticket_id": chosen, "replaced_ticket_id": replaced,
                   "purpose": data.get("purpose", "continue_order"),
                   "decided_by": data.get("decided_by"),
                   "reason": data.get("reason"),
                   "at": data.get("at") or iso(now_ts())}
            self.store["decisions"][did] = dec
            self._audit("ticket_chosen", data.get("decided_by"), decision=did, order=oid,
                        chosen=chosen)
            self._commit()
            return deepcopy(dec)

    def create_release_decision(self, data: dict):
        with self._lock:
            reviewer = data.get("reviewer")
            in_roster = self._known_reviewer(reviewer)
            pkg_ids = list(data.get("package_ids", []))
            if not pkg_ids:
                raise ValidationFailed("放行决定必须列出 package_ids")
            allowed = bool(data.get("allowed"))
            order_id = data.get("order_id")
            for pid in pkg_ids:
                p0 = self.store["packages"].get(pid)
                if not p0:
                    raise NotFound("包装件", pid)
                order_id = order_id or p0["order_id"]
            did = data.get("id") or self._new_id("decision", "D")
            dec = {"id": did, "kind": "release",
                   "order_id": order_id,
                   "package_ids": pkg_ids, "allowed": allowed,
                   "conditions": data.get("conditions"),
                   "reviewer": reviewer,
                   "reviewer_in_roster": in_roster,
                   "at": data.get("at") or iso(now_ts())}
            self.store["decisions"][did] = dec
            for pid in pkg_ids:
                p = self.store["packages"].get(pid)
                if not p:
                    raise NotFound("包装件", pid)
                p["release_decision_id"] = did
                p["released"] = allowed
            self._audit("release_decided", reviewer, decision=did, allowed=allowed,
                        packages=pkg_ids)
            self._commit()
            return deepcopy(dec)

    def list_decisions(self, kind: str | None = None, order_id: str | None = None):
        with self._lock:
            rows = list(self.store["decisions"].values())
            if kind:
                rows = [d for d in rows if d["kind"] == kind]
            if order_id:
                rows = [d for d in rows if d.get("order_id") == order_id]
            return deepcopy(rows)

    # --------------------------------------------------------------- warehouse
    def create_transfer(self, data: dict):
        with self._lock:
            auth_id = data.get("authorization_id")
            disp_id = data.get("disposition_id")
            rel_id = data.get("release_decision_id")
            auth = self.store["confirmations"].get(auth_id)
            if not auth:
                raise NotFound("开工确认", str(auth_id))
            disp = self.store["decisions"].get(disp_id)
            if not disp or disp.get("kind") != "wip_reuse":
                raise ValidationFailed("disposition_id 必须是在制处置（wip_reuse）决定")
            rel = self.store["decisions"].get(rel_id)
            if not rel or rel.get("kind") != "release":
                raise ValidationFailed("release_decision_id 必须是包装件放行决定")
            if not rel.get("allowed"):
                raise Conflict("release_denied", "放行决定为不放行，不能转出",
                               {"release_decision_id": rel_id})
            if not disp.get("can_continue"):
                raise Conflict("disposition_blocks_transfer",
                               "处置结论不允许该批继续/转出", {"disposition_id": disp_id})

            if data.get("items"):
                items = data["items"]
                qty_items = []
                for it in items:
                    qty_items.append((it.get("package_id"), it.get("count"), it))
            else:
                ids = data.get("package_ids") or []
                qty_items = [(pid, None, {}) for pid in ids]
            if not qty_items:
                raise ValidationFailed("转出必须给出 package_ids 或 items")

            norm_items = []
            total = 0
            pkg_ids = []
            for pid, count, raw in qty_items:
                p = self.store["packages"].get(pid)
                if not p:
                    raise NotFound("包装件", str(pid))
                if p["authorization_id"] != auth_id:
                    raise ValidationFailed("包装件不对应所给开工确认",
                                           {"package_id": pid,
                                            "package_authorization": p["authorization_id"],
                                            "authorization_id": auth_id})
                if pid not in disp.get("package_ids", []):
                    raise ValidationFailed("处置决定未覆盖该包装件",
                                           {"package_id": pid, "disposition_id": disp_id})
                if pid not in rel.get("package_ids", []):
                    raise ValidationFailed("放行决定未覆盖该包装件",
                                           {"package_id": pid, "release_decision_id": rel_id})
                remaining = int(p["count"]) - int(p["transferred_qty"])
                qty = int(count) if count is not None else remaining
                if qty <= 0:
                    raise ValidationFailed("转出数量必须为正整数", {"package_id": pid})
                if qty > remaining:
                    raise Conflict("insufficient_transferable_quantity",
                                   "转出数量超过可转余量",
                                   {"package_id": pid, "requested": qty,
                                    "remaining": remaining})
                p["transferred_qty"] += qty
                tr_id_placeholder = None
                norm_items.append({"package_id": pid, "count": qty,
                                   "note": raw.get("note") if isinstance(raw, dict) else None})
                total += qty
                pkg_ids.append(pid)

            tr_id = data.get("id") or self._new_id("transfer", "TR")
            tr = {"id": tr_id,
                  "at": data.get("at") or iso(now_ts()),
                  "by": data.get("by"),
                  "destination": data.get("destination"),
                  "authorization_id": auth_id,
                  "ticket_id": auth["ticket_id"],
                  "disposition_id": disp_id,
                  "release_decision_id": rel_id,
                  "package_ids": pkg_ids,
                  "items": norm_items,
                  "total_count": total}
            self.store["transfers"][tr_id] = tr
            for pid in pkg_ids:
                p = self.store["packages"][pid]
                if tr_id not in p["transfer_ids"]:
                    p["transfer_ids"].append(tr_id)
            self._audit("goods_transferred", data.get("by"), transfer=tr_id,
                        packages=pkg_ids, total=total)
            self._commit()
            return deepcopy(tr)

    def list_transfers(self):
        with self._lock:
            return deepcopy(list(self.store["transfers"].values()))

    def lineage(self, package_ids):
        with self._lock:
            if isinstance(package_ids, str):
                package_ids = [x for x in package_ids.split(",") if x]
            out = []
            for pid in package_ids:
                p = self.store["packages"].get(pid)
                if not p:
                    raise NotFound("包装件", pid)
                auth = self.store["confirmations"].get(p["authorization_id"])
                ticket = self.store["tickets"].get(p["ticket_id"])
                order = self.store["orders"].get(p["order_id"])
                rev = order["revisions"][str(ticket["order_revision"])] if order and ticket else None
                started_event = self.store["terminal_events"].get(ticket.get("started_event_id")) \
                    if ticket else None
                disp = self.store["decisions"].get(p.get("wip_decision_id"))
                rel = self.store["decisions"].get(p.get("release_decision_id"))
                transfers = [self.store["transfers"][i] for i in p.get("transfer_ids", [])]
                exposure = assess_package_exposure(self.store, p)
                out.append({
                    "package": deepcopy(p),
                    "exposure_assessment": exposure,
                    "started_event": deepcopy(started_event),
                    "start_confirmation": deepcopy(auth),
                    "ticket": {k: deepcopy(ticket.get(k)) for k in
                               ("id", "order_id", "order_revision", "path_code",
                                "path_devices", "issued_at", "claim", "expected_start")}
                    if ticket else None,
                    "order_revision": deepcopy(rev),
                    "wip_disposition": deepcopy(disp),
                    "release_decision": deepcopy(rel),
                    "transfers": deepcopy(transfers),
                    "explanation": (
                        f"包装件 {pid}（{p['count']} 件）在 {p['path_code']} 路径 "
                        f"{p['exposed_at']} 暴露；凭开工确认 {p['authorization_id']}"
                        f"（票 {p['ticket_id']}）生产，处置决定 {p.get('wip_decision_id')}，"
                        f"放行决定 {p.get('release_decision_id')}，"
                        f"转出记录 {[t['id'] for t in transfers]}。"),
                })
            return out

    # --------------------------------------------------------- terminal board
    def startable_for_terminal(self, terminal_id: str | None = None, at: str | None = None):
        with self._lock:
            when = parse_ts(at) if at else now_ts()
            allowed, blocked = [], []
            for t in self.store["tickets"].values():
                if t["state"] not in ("issued", "claimed"):
                    continue
                if terminal_id and t.get("terminal_id") and t["terminal_id"] != terminal_id:
                    continue
                order = self.store["orders"][t["order_id"]]
                reasons = []
                if self._effective_rev_no(order, when) != t["order_revision"]:
                    reasons.append("order_path_changed")
                ev = evaluate_path(self.store, t["client"], t["path_devices"], when,
                                   self.config)
                if not ev["applicable"]:
                    reasons.append("sanitation_not_applicable")
                conflicts = self._exclusive_conflicts(
                    t["path_devices"], t["kind"], at=when, exclude_order=t["order_id"],
                    exclude_ticket=t["id"])
                if conflicts:
                    reasons.append("exclusive_path_held")
                item = {"ticket_id": t["id"], "order_id": t["order_id"],
                        "revision": t["order_revision"], "path_code": t["path_code"],
                        "state": t["state"], "reasons": reasons,
                        "conflicts": conflicts,
                        "evidence_blockers": ev["blockers"]}
                (allowed if not reasons else blocked).append(item)
            return {"at": iso(when), "terminal_id": terminal_id,
                    "allowed": allowed, "blocked": blocked}

    # -------------------------------------------------------- scheduler board
    LANE_LABELS = {
        "waiting_sanitation_review": "等卫生复核",
        "waiting_terminal_handoff": "等终端交接",
        "ready_to_schedule": "可以排程",
        "blocked_exclusive": "互斥路径被占",
        "disposition_required": "需在制处置",
        "ready_to_resume": "处置完成可续作",
        "in_production": "生产中/已暂停",
        "completed": "已完成",
        "closed_disposed": "处置后关闭",
    }

    def scheduler_board(self, at: str | None = None):
        with self._lock:
            when = parse_ts(at) if at else now_ts()
            items = []
            for oid, order in self.store["orders"].items():
                for rev_key, rev in sorted(order["revisions"].items(),
                                           key=lambda kv: int(kv[0])):
                    rev_no = int(rev_key)
                    tickets = [t for t in self.store["tickets"].values()
                               if t["order_id"] == oid and t["order_revision"] == rev_no]
                    ticket = tickets[-1] if tickets else None
                    lane, sub, detail = self._lane_for(oid, rev, ticket, when)
                    conflicts = []
                    if lane in ("ready_to_schedule", "blocked_exclusive",
                                "waiting_sanitation_review"):
                        conflicts = self._exclusive_conflicts(
                            rev["path_devices"], rev["kind"], at=when,
                            exclude_order=oid)
                        if conflicts and lane == "ready_to_schedule":
                            lane = "blocked_exclusive"
                            sub = "exclusive_hold"
                    items.append({
                        "order_id": oid, "revision": rev_no,
                        "client": rev["client"], "kind": rev["kind"],
                        "path_code": rev["path_code"],
                        "path_devices": rev["path_devices"],
                        "planned_start": rev.get("planned_start"),
                        "lane": lane, "lane_label": self.LANE_LABELS.get(lane, lane),
                        "substate": sub, "detail": detail,
                        "ticket_id": ticket["id"] if ticket else None,
                        "ticket_state": ticket["state"] if ticket else None,
                        "conflicts": conflicts,
                    })
            lanes = {}
            for it in items:
                lanes.setdefault(it["lane"], []).append(
                    f"{it['order_id']}#r{it['revision']}")
            return {"at": iso(when), "items": items, "lanes": lanes,
                    "labels": self.LANE_LABELS}

    def _lane_for(self, oid, rev, ticket, when):
        if ticket is None or ticket["state"] == "revoked":
            # 计划窗口在未来 -> 评估预计开工时点；计划时间已过而调度在“现在”
            # 看板上重新安排 -> 评估当前时点（能否现在/随后开工）。
            planned = parse_ts(rev.get("planned_start"))
            eval_at = max(when, planned) if planned else when
            ev = evaluate_path(self.store, rev["client"], rev["path_devices"],
                               eval_at, self.config)
            if not ev["applicable"]:
                return "waiting_sanitation_review", "evidence_incomplete", \
                       {"evaluated_at": iso(eval_at), "blockers": ev["blockers"]}
            return "ready_to_schedule", "evidence_ready", \
                   {"evaluated_at": iso(eval_at), "evidence_ids": ev["evidence_ids"]}

        a = self.assess_ticket(ticket["id"], at=iso(when))
        # 只有确实发生了中断/换路生效/撤回复核等影响事件时，才进入“需在制处置”通道；
        # 正常核票后等待开工回报仍属于“等终端交接”。预先登记的未来 revision
        # 在其计划生效时点之前不构成换路影响。
        stale_for_when = a["effective_revision_at_assessment"] != a["ticket_revision"]
        has_change_impact = bool(ticket.get("impacts")) or stale_for_when
        disposition_case_open = (
            has_change_impact and a["authorization"]
            and not a["disposition_complete"])
        if disposition_case_open:
            return "disposition_required", "authorized_start_pending_wip_disposition", a
        if ticket["state"] == "closed_disposed":
            return "closed_disposed", "disposition_closed", a
        if ticket["state"] == "completed":
            return "completed", "terminal_completion_received", a
        if ticket["state"] in ("issued", "claimed"):
            return "waiting_terminal_handoff", ticket["state"], \
                   {"ticket_id": ticket["id"]}
        if ticket["state"] == "start_authorized":
            return "waiting_terminal_handoff", "start_authorized_awaiting_start_report", \
                   {"confirmation_id": ticket["current_confirmation_id"]}
        if ticket["state"] in ("active", "paused"):
            if a["disposition_complete"]:
                return "ready_to_resume", "wip_decided_can_resume_or_close", a
            return "in_production", ticket["state"], \
                   {"actual_started_at": ticket.get("actual_started_at"),
                    "impacts": ticket.get("impacts", [])}
        return ticket["state"], ticket["state"], a

    # ------------------------------------------------------------------- misc
    def audit_log(self):
        with self._lock:
            return deepcopy(self.store["audit_log"])

    def snapshot(self):
        with self._lock:
            return deepcopy(self.store)
