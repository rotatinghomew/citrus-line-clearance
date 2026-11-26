"""仅用标准库的 JSON HTTP 适配层。

启动：
    python3 -m backend.server --host 127.0.0.1 --port 8080 \
        --db backend_state.json --inputs inputs

路由即后端能力的薄封装，业务规则全部在 backend.service.Service。
"""
from __future__ import annotations

import argparse
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .service import Service
from .errors import ServiceError
from .exchange import import_exchange


class BackendServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service: Service):
        self.service = service
        super().__init__(address, _make_handler(service))


def _make_handler(service: Service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PackagingHandoff/1.0"

        def log_message(self, fmt, *args):  # 保持测试输出干净
            if getattr(self.server, "verbose", False):
                super().log_message(fmt, *args)

        # ------------------------------------------------------------ helpers
        def _send(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as e:
                raise ServiceError("bad_json", f"请求体不是合法 JSON: {e}", 400)
            return data if data is not None else {}

        def _query(self):
            q = parse_qs(urlparse(self.path).query)
            return {k: v[0] for k, v in q.items()}

        def do_GET(self):
            self._safe_dispatch("GET")

        def do_POST(self):
            self._safe_dispatch("POST")

        def do_PUT(self):
            self._safe_dispatch("PUT")

        def _safe_dispatch(self, method):
            try:
                self._dispatch(method)
            except ServiceError as e:
                self._send(e.to_dict(), e.status)
            except Exception as e:  # noqa: BLE001 - 边界层兜底
                self._send({"error": "internal_error", "message": str(e)}, 500)

        # ------------------------------------------------------------ routing
        def _dispatch(self, method):
            path = urlparse(self.path).path.rstrip("/") or "/"
            q = self._query()
            body = self._body() if method in ("POST", "PUT") else {}
            svc: Service = service

            if method == "GET" and path == "/api/health":
                return self._send({"ok": True, "service": "packaging-handoff"})

            if path == "/" and method == "GET":
                return self._send({
                    "service": "packaging-handoff-backend",
                    "endpoints": [
                        "GET  /api/scheduler/board?at=",
                        "GET  /api/terminal/startable?terminal_id=&at=",
                        "POST /api/terminal/start-checks",
                        "GET  /api/terminal/start-checks?request_ref=",
                        "POST /api/terminal/events",
                        "POST /api/orders",
                        "GET  /api/orders",
                        "GET  /api/orders/{id}/readiness",
                        "POST /api/orders/{id}/tickets",
                        "POST /api/sanitation/clearances",
                        "POST /api/sanitation/interruptions",
                        "POST /api/tickets/{id}/claim|recall|close-disposition",
                        "GET  /api/tickets/{id}/impact",
                        "POST /api/wip-returns",
                        "POST /api/decisions/wip-reuse|ticket-choice|release",
                        "POST /api/warehouse/transfers",
                        "GET  /api/warehouse/lineage?package_ids=P08,P11",
                    ]})

            # reference data
            if method == "GET" and path == "/api/routing":
                return self._send(svc.store["routing"])
            if method == "PUT" and path == "/api/routing":
                return self._send(svc.put_routing(body))
            if method == "GET" and path == "/api/policy":
                return self._send(svc.store["policy"])
            if method == "PUT" and path == "/api/policy":
                return self._send(svc.put_policy(body))
            if method == "POST" and path == "/api/reviewers":
                return self._send(svc.add_reviewer(body["reviewer"]), 201)

            if method == "POST" and path == "/api/admin/import-exchange":
                if body.get("inputs_dir"):
                    summary = import_exchange(svc, inputs_dir=body["inputs_dir"])
                else:
                    summary = import_exchange(
                        svc, routing=body.get("routing"), policy=body.get("policy"),
                        sanitation=body.get("sanitation"), terminal=body.get("terminal"))
                return self._send(summary)

            # orders
            if method == "POST" and path == "/api/orders":
                return self._send(svc.create_order(body), 201)
            if method == "GET" and path == "/api/orders":
                return self._send(svc.list_orders())

            m = re.fullmatch(r"/api/orders/([^/]+)", path)
            if m and method == "GET":
                return self._send(svc.get_order(m.group(1)))

            m = re.fullmatch(r"/api/orders/([^/]+)/reroute", path)
            if m and method == "POST":
                return self._send(svc.reroute_order(m.group(1), body))

            m = re.fullmatch(r"/api/orders/([^/]+)/readiness", path)
            if m and method == "GET":
                return self._send(svc.readiness(
                    m.group(1), q.get("revision"), q.get("at")))

            m = re.fullmatch(r"/api/orders/([^/]+)/tickets", path)
            if m and method == "POST":
                return self._send(svc.request_ticket(m.group(1), body), 201)

            # sanitation
            if method == "POST" and path == "/api/sanitation/clearances":
                return self._send(svc.add_clearance(body), 201)
            if method == "GET" and path == "/api/sanitation/clearances":
                return self._send(list(svc.store["clearances"].values()))
            if method == "POST" and path == "/api/sanitation/interruptions":
                return self._send(svc.add_interruption(body), 201)
            if method == "GET" and path == "/api/sanitation/interruptions":
                return self._send(list(svc.store["interruptions"].values()))
            if method == "GET" and path == "/api/sanitation/reuse-scope":
                return self._send(svc.reuse_scope(
                    q["clearance_id"], q["client"], q.get("at")))

            m = re.fullmatch(r"/api/sanitation/clearances/([^/]+)/review", path)
            if m and method == "POST":
                return self._send(svc.review_clearance(m.group(1), body))

            # tickets
            if method == "GET" and path == "/api/tickets":
                return self._send(list(svc.store["tickets"].values()))
            m = re.fullmatch(r"/api/tickets/([^/]+)", path)
            if m and method == "GET":
                return self._send(svc.get_ticket(m.group(1)))
            m = re.fullmatch(r"/api/tickets/([^/]+)/impact", path)
            if m and method == "GET":
                return self._send(svc.assess_ticket(m.group(1), q.get("at")))
            for action, fn, ok_status in (
                ("claim", svc.claim_ticket, 200),
                ("recall", svc.recall_ticket, 200),
                ("close-disposition", svc.close_after_disposition, 200),
            ):
                m = re.fullmatch(rf"/api/tickets/([^/]+)/{action}", path)
                if m and method == "POST":
                    return self._send(fn(m.group(1), body), ok_status)
            m = re.fullmatch(r"/api/tickets/([^/]+)/resume-check", path)
            if m and method == "POST":
                body = {**body, "ticket_id": m.group(1)}
                return self._send(svc.resume_check(body))

            # terminal
            if method == "POST" and path == "/api/terminal/start-checks":
                return self._send(svc.start_check(body))
            if method == "GET" and path == "/api/terminal/start-checks":
                return self._send(svc.get_start_check(q["request_ref"]))
            if method == "POST" and path == "/api/terminal/resume-checks":
                return self._send(svc.resume_check(body))
            if method == "GET" and path == "/api/terminal/startable":
                return self._send(svc.startable_for_terminal(
                    q.get("terminal_id"), q.get("at")))
            if method == "POST" and path == "/api/terminal/events":
                return self._send(svc.ingest_events(body), 201)
            if method == "GET" and path == "/api/terminal/events":
                return self._send(svc.list_terminal_events())
            if method == "POST" and path == "/api/terminal/reconcile":
                return self._send(svc.reconcile_all())

            # WIP returns
            if method == "POST" and path == "/api/wip-returns":
                return self._send(svc.submit_wip_return(body), 201)
            if method == "GET" and path == "/api/wip-returns":
                return self._send(list(svc.store["wip_returns"].values()))

            # decisions
            if method == "POST" and path == "/api/decisions/wip-reuse":
                return self._send(svc.create_wip_reuse_decision(body), 201)
            if method == "POST" and path == "/api/decisions/ticket-choice":
                return self._send(svc.create_ticket_choice_decision(body), 201)
            if method == "POST" and path == "/api/decisions/release":
                return self._send(svc.create_release_decision(body), 201)
            if method == "GET" and path == "/api/decisions":
                return self._send(svc.list_decisions(q.get("kind"), q.get("order_id")))

            # warehouse
            if method == "POST" and path == "/api/warehouse/transfers":
                return self._send(svc.create_transfer(body), 201)
            if method == "GET" and path == "/api/warehouse/transfers":
                return self._send(svc.list_transfers())
            if method == "GET" and path == "/api/warehouse/lineage":
                ids = q.get("package_ids") or q.get("package_id") or ""
                return self._send(svc.lineage(ids))

            # scheduler / audit / snapshot
            if method == "POST" and path == "/api/scheduler/schedule":
                oid = body.get("order_id")
                if not oid:
                    raise ServiceError("validation_failed", "schedule 必须提供 order_id", 422)
                return self._send(svc.request_ticket(oid, body), 201)
            if method == "GET" and path == "/api/scheduler/board":
                return self._send(svc.scheduler_board(q.get("at")))
            if method == "GET" and path == "/api/audit-log":
                return self._send(svc.audit_log())

            return self._send({"error": "not_found", "path": path}, 404)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="包装电子交接后端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default=os.environ.get("PACKAGING_DB", "backend_state.json"),
                        help="JSON 状态持久化路径；传空字符串则使用内存态")
    parser.add_argument("--inputs", default=None,
                        help="启动时幂等导入的交换材料目录（如 ./inputs）")
    parser.add_argument("--interruption-mode", default="hole",
                        choices=["hole", "truncate"])
    args = parser.parse_args(argv)

    db_path = args.db or None
    svc = Service(db_path, config={"interruption_mode": args.interruption_mode})
    inputs_dir = args.inputs
    if inputs_dir is None and os.path.isdir("inputs"):
        inputs_dir = "inputs"  # 仓库内零参数启动时自动登记合成交换材料
    if inputs_dir:
        summary = import_exchange(svc, inputs_dir=inputs_dir)
        print("imported:", json.dumps(summary, ensure_ascii=False))
    httpd = BackendServer((args.host, args.port), svc)
    print(f"packaging-handoff backend on http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
