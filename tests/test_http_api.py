"""HTTP/JSON 适配层端到端测试：真实 socket + urllib，不依赖第三方库。"""
import json
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path

from backend.service import Service
from backend.exchange import import_exchange
from backend.server import BackendServer

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"
T0803 = "2026-12-03T08:03:00+08:00"
T0805 = "2026-12-03T08:05:00+08:00"


class HttpCase(unittest.TestCase):
    def setUp(self):
        self.svc = Service()
        import_exchange(self.svc, inputs_dir=INPUTS)
        self.httpd = BackendServer(("127.0.0.1", 0), self.svc)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def call(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_health_与看板(self):
        status, body = self.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, board = self.call("GET", "/api/scheduler/board?at=2026-12-03T07:50:00%2B08:00")
        self.assertEqual(status, 200)
        self.assertIn("WO9#r1", board["lanes"]["ready_to_schedule"])

    def test_完整电子交接与仓班血缘_http(self):
        s, t = self.call("POST", "/api/orders/WO9/tickets",
                         {"revision": 1,
                          "expected_start": "2026-12-03T08:00:00+08:00",
                          "terminal_id": "TERM-1"})
        self.assertEqual(s, 201, t)
        tid = t["id"]
        self.call("POST", f"/api/tickets/{tid}/claim",
                  {"terminal_id": "TERM-1", "by": "TERM-1"})

        s, r1 = self.call("POST", "/api/terminal/start-checks",
                          {"request_ref": "REQ-H1", "ticket_id": tid,
                           "terminal_id": "TERM-1", "at": T0803})
        self.assertEqual(s, 200, r1)
        auth_id = r1["confirmation"]["id"]
        s, r2 = self.call("POST", "/api/terminal/start-checks",
                          {"request_ref": "REQ-H1", "ticket_id": tid,
                           "terminal_id": "TERM-1", "at": T0803})
        self.assertTrue(r2["replayed"])
        self.assertEqual(r2["confirmation"]["id"], auth_id)

        terminal = json.loads((INPUTS / "terminal.json").read_text(encoding="utf-8"))
        s, events = self.call("POST", "/api/terminal/events", terminal)
        self.assertEqual(s, 201)
        self.assertTrue(all(e["reconciliation"]["status"] == "matched" for e in events))

        br = json.loads((INPUTS / "sanitation.json").read_text(encoding="utf-8"))[2]
        s, iv = self.call("POST", "/api/sanitation/interruptions", br)
        self.assertEqual(s, 201)
        self.assertIn(tid, iv["impacted_ticket_ids"])

        s, impact = self.call("GET", f"/api/tickets/{tid}/impact?at=2026-12-03T08:45:00%2B08:00")
        self.assertEqual(impact["resolution"], "wip_disposition_required")

        s, err = self.call("POST", f"/api/tickets/{tid}/recall", {"by": "调度"})
        self.assertEqual(s, 409)
        self.assertEqual(err["error"], "wip_disposition_required")

        s, wr = self.call("POST", "/api/wip-returns",
                          {"ticket_id": tid, "by": "班长",
                           "items": [{"package_id": "P08", "count": 10},
                                     {"package_id": "P11", "count": 14}]})
        self.assertEqual(s, 201)

        s, d08 = self.call("POST", "/api/decisions/wip-reuse",
                           {"ticket_id": tid, "reviewer": "RV-3",
                            "package_ids": ["P08"],
                            "action": "continue_with_restrictions",
                            "restrictions": "立即封箱"})
        self.assertEqual(s, 201, d08)
        s, d11 = self.call("POST", "/api/decisions/wip-reuse",
                           {"ticket_id": tid, "reviewer": "RV-3",
                            "package_ids": ["P11"], "action": "scrap"})
        self.assertEqual(s, 201)
        s, rel = self.call("POST", "/api/decisions/release",
                           {"reviewer": "RV-2", "package_ids": ["P08"],
                            "allowed": True})
        self.assertEqual(s, 201)

        s, tr = self.call("POST", "/api/warehouse/transfers",
                          {"destination": "WH1", "authorization_id": auth_id,
                           "disposition_id": d08["id"],
                           "release_decision_id": rel["id"],
                           "package_ids": ["P08"]})
        self.assertEqual(s, 201, tr)

        s, line = self.call(
            "GET", "/api/warehouse/lineage?package_ids=P08")
        self.assertEqual(s, 200)
        self.assertEqual(line[0]["transfers"][0]["id"], tr["id"])
        self.assertEqual(line[0]["start_confirmation"]["id"], auth_id)

        s, board = self.call("GET", f"/api/scheduler/board?at={T0805.replace('+', '%2B')}")
        self.assertEqual(s, 200)
        self.assertIn("WO10#r1", board["lanes"]["blocked_exclusive"])

    def test_未知路由404_错误json400(self):
        s, body = self.call("GET", "/api/nope")
        self.assertEqual(s, 404)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/orders",
            data=b"{not json", method="POST",
            headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应返回 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)


if __name__ == "__main__":
    unittest.main()
