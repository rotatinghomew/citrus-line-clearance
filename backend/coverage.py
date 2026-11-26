"""卫生证据覆盖评估（纯函数式，便于单独测试与反复用于新工单）。

口径（与《车间与客户交换记录》一致）：
* 客户要求排除的类别 = policy[client].forbidden_previous；
* 证据沿用时限从检查完成时间 finished 起算 reuse_age_minutes；
* 检查只对其实际登记的 devices 有证明力，多个有效检查可按设备/类别合并；
* 覆盖中断按实际发生的 [open_from, open_until) 计算，reported 时间不参与；
* 默认 hole 模式：中断区间内在预计时点上使旧证据不适用，open_until 之后
  旧证据在沿用时限内恢复适用；配置 interruption_mode="truncate" 时，
  open_from 之后旧证据一律不再适用，须有完成时间更晚的新检查。
"""
from __future__ import annotations

from .timeutil import parse_ts, iso, within_closed_window, in_half_open_interval


def get_policy(store: dict, client: str):
    clients = store.get("policy", {}).get("clients", {})
    return clients.get(client)


def kinds_conflict(store: dict, kind_a: str, kind_b: str) -> bool:
    if not kind_a or not kind_b or kind_a == kind_b:
        return False
    for group in store.get("policy", {}).get("mutually_exclusive", []):
        members = set(group)
        if kind_a in members and kind_b in members:
            return True
    return False


def clearance_effectiveness(clearance: dict, policy: dict | None):
    """返回 (effective: bool, reason_code: str|None, review: dict|None)。"""
    review = clearance.get("review")
    independent = bool(policy and policy.get("independent_review"))

    if review:
        decision = review.get("decision", "approved")
        if decision == "withdrawn" or review.get("withdrawn"):
            return False, "review_withdrawn", review
        if decision != "approved":
            return False, "review_not_approved", review
        if independent and review.get("reviewer") == clearance.get("operator"):
            return False, "self_approval_forbidden", review
        return True, None, review

    # 没有复核记录
    if independent:
        # 兼容交换样例顶层 reviewer 字段
        if clearance.get("reviewer"):
            if clearance["reviewer"] == clearance.get("operator"):
                return False, "self_approval_forbidden", None
            return True, None, {"reviewer": clearance["reviewer"], "decision": "approved"}
        return False, "independent_review_missing", None

    if clearance.get("operator_confirmed") or clearance.get("confirmations") or clearance.get("operator"):
        return True, None, None
    return False, "confirmation_missing", None


def relevant_interruptions(store: dict, device: str):
    out = []
    for iv in store.get("interruptions", {}).values():
        if device in iv.get("devices", []):
            out.append(iv)
    return out


def _interruption_blocks_at(iv: dict, at, finished, mode: str) -> bool:
    open_from = parse_ts(iv.get("open_from"))
    open_until = parse_ts(iv.get("open_until"))
    if open_from is None:
        return False
    # 检查完成之前已开始的中断，应由该检查本身覆盖，不再追溯作废。
    fin = parse_ts(finished)
    if fin is not None and open_from < fin:
        return False
    if mode == "truncate":
        return at >= open_from
    return in_half_open_interval(at, open_from, open_until)


def evaluate_device(store: dict, client_policy: dict | None, device: str, at,
                    required_kinds, reuse_age: int, mode: str):
    records = []
    covering_kinds = set()
    has_applicable = False

    for c in store.get("clearances", {}).values():
        if device not in c.get("devices", []):
            continue
        fin = parse_ts(c.get("finished"))
        expires = None
        time_ok = False
        if fin is not None:
            from datetime import timedelta
            expires = fin + timedelta(minutes=reuse_age)
            time_ok = within_closed_window(at, fin, expires)

        effective, reason, review = clearance_effectiveness(c, client_policy)
        blocks = [iv.get("id") for iv in relevant_interruptions(store, device)
                  if _interruption_blocks_at(iv, at, c.get("finished"), mode)]

        applicable = bool(effective and time_ok and not blocks)
        kind_hits = [k for k in c.get("cleared_kinds", [])]
        if applicable:
            has_applicable = True
            covering_kinds.update(kind_hits)

        records.append({
            "clearance_id": c.get("id"),
            "finished": c.get("finished"),
            "expires_at": iso(expires),
            "cleared_kinds": kind_hits,
            "operator": c.get("operator"),
            "reviewer": (review or {}).get("reviewer") if review else c.get("reviewer"),
            "effective": effective,
            "ineffective_reason": None if effective else reason,
            "time_valid": time_ok,
            "blocking_interruptions": blocks,
            "applicable": applicable,
        })

    missing_kinds = sorted(k for k in required_kinds if k not in covering_kinds)
    covered = has_applicable and not missing_kinds
    blockers = []
    if not has_applicable:
        blockers.append({"code": "no_applicable_clearance", "device": device})
    if missing_kinds:
        blockers.append({"code": "missing_cleared_kinds", "device": device,
                         "kinds": missing_kinds})
    return {
        "device": device,
        "covered": covered,
        "covering_kinds": sorted(covering_kinds),
        "missing_kinds": missing_kinds,
        "has_applicable_record": has_applicable,
        "records": records,
        "blockers": blockers,
    }


def evaluate_path(store: dict, client: str, devices, at, config: dict | None = None):
    config = config or {}
    mode = config.get("interruption_mode", "hole")
    pol = get_policy(store, client)
    at_dt = parse_ts(at) if not hasattr(at, "tzinfo") else at
    if at_dt is None:
        from .timeutil import now_ts
        at_dt = now_ts()

    if pol is None:
        return {
            "client": client,
            "at": iso(at_dt),
            "applicable": False,
            "blockers": [{"code": "no_client_policy", "client": client}],
            "devices": [],
            "evidence_ids": [],
        }

    required_kinds = list(pol.get("forbidden_previous", []))
    reuse_age = int(pol.get("reuse_age_minutes",
                            config.get("default_reuse_age_minutes", 120)))
    device_rows = [
        evaluate_device(store, pol, d, at_dt, required_kinds, reuse_age, mode)
        for d in devices
    ]
    blockers = []
    for row in device_rows:
        blockers.extend(row["blockers"])

    evidence_ids = []
    for row in device_rows:
        for rec in row["records"]:
            if rec["applicable"] and rec["clearance_id"] not in evidence_ids:
                evidence_ids.append(rec["clearance_id"])

    return {
        "client": client,
        "at": iso(at_dt),
        "client_policy": pol,
        "required_kinds": required_kinds,
        "reuse_age_minutes": reuse_age,
        "interruption_mode": mode,
        "devices": device_rows,
        "evidence_ids": evidence_ids,
        "applicable": all(r["covered"] for r in device_rows) and len(device_rows) > 0,
        "blockers": blockers,
    }


def assess_package_exposure(store: dict, package: dict) -> dict:
    """按包装件实际路径与 exposed_at，计算与覆盖中断的重叠。"""
    exposed = parse_ts(package.get("exposed_at"))
    devices = package.get("path_devices") or []
    hits = []
    affected = False
    for iv in store.get("interruptions", {}).values():
        iv_devs = iv.get("devices", [])
        shared = sorted(set(devices) & set(iv_devs))
        if not shared:
            continue
        start = parse_ts(iv.get("open_from"))
        end = parse_ts(iv.get("open_until"))
        inside = bool(exposed and start and in_half_open_interval(exposed, start, end))
        before = bool(exposed and start and exposed < start)
        after_close = bool(exposed and end and exposed >= end)
        if inside:
            affected = True
        hits.append({
            "interruption_id": iv.get("id"),
            "devices": iv_devs,
            "shared_devices": shared,
            "open_from": iv.get("open_from"),
            "open_until": iv.get("open_until"),
            "exposure_inside_interval": inside,
            "exposure_before_opening": before,
            "exposure_after_close": after_close,
            "reported": iv.get("reported"),
        })
    return {
        "package_id": package.get("id"),
        "exposed_at": package.get("exposed_at"),
        "path_code": package.get("path_code"),
        "path_devices": devices,
        "affected": affected,
        "intersections": hits,
        "suggested_action": "hold_for_review" if affected else "continue_with_restrictions",
    }
