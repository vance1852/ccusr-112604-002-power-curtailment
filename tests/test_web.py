"""HTTP adapter smoke test."""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from peakdesk import PeakDesk
from peakdesk.web import serve


ROOT = Path(__file__).resolve().parents[1]


class WebConsoleTests(unittest.TestCase):
    def test_dashboard_and_action_endpoints(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "desk.json"
            inv = json.loads((ROOT / "samples/inventory.json").read_text(encoding="utf-8"))
            PeakDesk(inv, path=state_path).save()
            server = serve(state_path, "127.0.0.1", 0)
            port = server.server_address[1]
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    payload = json.load(r)
                self.assertEqual(payload["dashboard"]["clock"], 0)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/action",
                    data=json.dumps({"action": "cap", "notice": "w", "feeder": "F-A",
                                     "start": 1, "end": 2, "kw": 99}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    out = json.load(r)
                self.assertTrue(out["ok"])
                self.assertIn("w", PeakDesk.load(state_path).state["notices"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
