"""CLI 与报告产物的冒烟测试：demo 入口可在临时目录复跑并产出全套文件。"""

import json
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

from maintenance_controller import demo


class CliReportTests(unittest.TestCase):
    def test_demo_both_writes_full_artifacts(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            rc = demo.main(["--seed", "20261204", "--horizon", "120", "--out", str(out)])
            self.assertEqual(rc, 0)
            for rel in [
                "comparison.svg", "comparison.md", "report.html", "comparison.json",
                "fixed/ticks.csv", "fixed/decisions.jsonl", "fixed/summary.json",
                "capacity/ticks.csv", "capacity/decisions.jsonl", "capacity/summary.json",
            ]:
                self.assertTrue((out / rel).exists(), f"缺少产物 {rel}")

            # SVG 是合法 XML 且包含两条序列色
            root = ET.parse(out / "comparison.svg").getroot()
            svg_text = (out / "comparison.svg").read_text(encoding="utf-8")
            self.assertIn("#2a78d6", svg_text)
            self.assertIn("#eb6834", svg_text)
            self.assertEqual(root.tag.split("}")[-1], "svg")

            md = (out / "comparison.md").read_text(encoding="utf-8")
            self.assertIn("固定批次", md)
            self.assertIn("按服务容量调整", md)
            self.assertIn("epoch", md)

            comp = json.loads((out / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(comp["seed"], 20261204)
            self.assertIn("fixed", comp["metrics"])
            self.assertIn("capacity", comp["metrics"])

            # decisions.jsonl 每行都是合法 JSON
            for line in (out / "capacity" / "decisions.jsonl").read_text(
                encoding="utf-8"
            ).splitlines():
                json.loads(line)

    def test_demo_single_policy_writes_run_artifacts(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "only-cap"
            rc = demo.main(["--policy", "capacity", "--horizon", "40",
                            "--out", str(out)])
            self.assertEqual(rc, 0)
            self.assertTrue((out / "capacity" / "ticks.csv").exists())
            self.assertTrue((out / "capacity" / "summary.json").exists())
            # 单策略模式不生成对比报告
            self.assertFalse((out / "comparison.svg").exists())


if __name__ == "__main__":
    unittest.main()
