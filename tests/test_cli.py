"""CLI smoke tests for the operator workflow."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from peakdesk.cli import main


ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(list(argv))
        self.assertEqual(code, 0, out.getvalue())
        try:
            return json.loads(out.getvalue())
        except json.JSONDecodeError:
            return out.getvalue()

    def test_replay_sample_command(self):
        data = self.run_cli("replay", str(ROOT / "samples/inventory.json"),
                            str(ROOT / "samples/startup-peak.jsonl"))
        self.assertIn("compliance", data)
        self.assertEqual(data["compliance"]["z2"]["slots"][0]["status"], "verified_compliant")
        evening = next(x for x in data["recovery"]["schedule"] if x["job"] == "evening")
        self.assertEqual(evening["scheduled_start_at"], 70)

    def test_persistent_operator_workflow(self):
        with tempfile.TemporaryDirectory() as td:
            state = str(Path(td) / "desk.json")
            inv = str(ROOT / "samples/inventory.json")
            self.run_cli("--state", state, "init", "--inventory", inv)
            self.run_cli("--state", state, "cap", "--notice", "c1", "--feeder", "F-A",
                          "--start", "0", "--end", "20", "--kw", "80", "--at", "0")
            self.run_cli("--state", state, "freeze", "index", "--at", "0")
            adv = self.run_cli("--state", state, "advance", "--to", "20")
            self.assertGreater(len(adv["generated_samples"]), 0)
            dash = self.run_cli("--state", state, "dashboard")
            self.assertEqual(dash["clock"], 20)
            comp = self.run_cli("--state", state, "compliance", "c1")
            self.assertEqual(comp["status"], "verified_compliant")


if __name__ == "__main__":
    unittest.main()
