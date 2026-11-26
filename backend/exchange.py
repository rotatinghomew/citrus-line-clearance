"""把《车间与客户交换记录》的四份 UTF-8 JSON 幂等登记进 Service。"""
from __future__ import annotations

import json
from pathlib import Path


def load_inputs_dir(inputs_dir) -> dict:
    root = Path(inputs_dir)
    return {
        "routing": json.loads((root / "routing.json").read_text(encoding="utf-8")),
        "policy": json.loads((root / "policy.json").read_text(encoding="utf-8")),
        "sanitation": json.loads((root / "sanitation.json").read_text(encoding="utf-8")),
        "terminal": json.loads((root / "terminal.json").read_text(encoding="utf-8")),
    }


def import_exchange(service, routing=None, policy=None, sanitation=None,
                    terminal=None, inputs_dir=None, reconcile=True):
    if inputs_dir is not None:
        data = load_inputs_dir(inputs_dir)
        routing = routing if routing is not None else data["routing"]
        policy = policy if policy is not None else data["policy"]
        sanitation = sanitation if sanitation is not None else data["sanitation"]
        terminal = terminal if terminal is not None else data["terminal"]

    summary = {"orders": 0, "clearances": 0, "interruptions": 0,
               "terminal_events": 0}

    if routing:
        service.put_routing(routing)
        for row in routing.get("orders", []):
            service.create_order(row)
            summary["orders"] += 1

    if policy:
        service.put_policy(policy)

    if sanitation:
        for row in sanitation:
            if "open_from" in row:
                service.add_interruption(row)
                summary["interruptions"] += 1
            else:
                service.add_clearance(row)
                summary["clearances"] += 1

    if terminal:
        service.ingest_events(terminal)
        summary["terminal_events"] = len(terminal)

    if reconcile:
        summary["reconciliation"] = service.reconcile_all()
    return summary
