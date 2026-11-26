"""核对业务方交换材料的格式和来源引用。"""
from pathlib import Path
import json
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(name):
    return json.loads((ROOT / "inputs" / (name + ".json")).read_text(encoding="utf-8"))


class Exchanges(unittest.TestCase):
    def test_共用路径及回传时点(self):
        routing = source("routing")
        for path in routing["paths"].values():
            self.assertTrue(set(path) <= set(routing["equipment"]))
        self.assertEqual(set(routing["paths"]["A"]) & set(routing["paths"]["B"]), {"FEED-A"})
        discontinuity = next(row for row in source("sanitation") if "open_from" in row)
        started, paused = source("terminal")
        self.assertGreater(started["reported"], paused["reported"])
        exposure = [row["exposed_at"] for row in paused["packages"]]
        self.assertLess(min(exposure), discontinuity["open_from"])
        self.assertGreater(max(exposure), discontinuity["open_from"])
