"""Conventional application entry point.

``python app.py --state desk.json`` starts the local web console.  All CLI
commands are also available through ``python main.py ...``.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from peakdesk import PeakDesk
from peakdesk.web import serve


def main() -> int:
    p = argparse.ArgumentParser(description="机房削峰 Web 调度台")
    p.add_argument("--state", default=".peakdesk-state.json")
    p.add_argument("--inventory", default="samples/inventory.json")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()
    state = Path(args.state)
    if not state.exists():
        import json
        inv = json.loads(Path(args.inventory).read_text(encoding="utf-8"))
        PeakDesk(inv, path=state).save()
    server = serve(state, args.host, args.port)
    print(f"http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
