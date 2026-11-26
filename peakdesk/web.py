"""Minimal standard-library HTTP console for duty officers.

Run with::

    python peak_console.py --state desk.json serve --port 8765

The server binds to 127.0.0.1 by default.  It is a thin JSON/HTML adapter over
:class:`peakdesk.state.PeakDesk`; all scheduling rules remain in the core.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .state import PeakDesk, PeakDeskError, DispatchBlocked


HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>机房削峰调度台</title>
<style>
body{font:14px system-ui,'Noto Sans CJK SC',sans-serif;margin:1.2rem;background:#f7f8fa;color:#17202a}
h1{font-size:20px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.card{background:#fff;border:1px solid #d9dee7;border-radius:10px;padding:12px;box-shadow:0 1px 2px #0001}
input,select,button{padding:6px 8px;margin:3px 0;border:1px solid #b8c0cc;border-radius:6px}
button{cursor:pointer;background:#1f6feb;color:white;border-color:#1f6feb}
button.secondary{background:#fff;color:#1f6feb}
pre{background:#0d1117;color:#d7e2ee;padding:12px;border-radius:8px;overflow:auto;max-height:65vh}
label{display:block;font-size:12px;color:#5b6675}
</style></head><body>
<h1>机房削峰调度台</h1>
<div class="grid">
 <section class="card"><h3>提交供电窗口</h3>
  <label>notice / feeder / start / end / kW</label>
  <input id="cid" placeholder="p3" size="8"><input id="feeder" value="F-A" size="6">
  <input id="cstart" type="number" placeholder="80" size="5"><input id="cend" type="number" placeholder="110" size="5">
  <input id="ckw" type="number" placeholder="68" size="5">
  <button onclick="cap()">提交 cap</button>
 </section>
 <section class="card"><h3>指令与推进</h3>
  <input id="job" placeholder="job"><input id="at" type="number" placeholder="at">
  <button onclick="act('freeze')">暂停</button>
  <button onclick="act('restore')">登记恢复请求</button>
  <button onclick="act('resume')">受检恢复</button>
  <button onclick="act('commit')">业务完成</button>
  <hr>
  <input id="to" type="number" placeholder="推进到 t">
  <button onclick="advance()">推进模拟机房</button>
  <button class="secondary" onclick="loadState()">刷新</button>
 </section>
 <section class="card"><h3>读数 / 报告</h3>
  <input id="meter" placeholder="m1" size="5"><input id="s" type="number" placeholder="start" size="5">
  <input id="e" type="number" placeholder="end" size="5"><input id="kw" type="number" placeholder="kW" size="5">
  <input id="rev" type="number" value="1" size="3">
  <button onclick="sample()">提交读数</button>
  <hr><input id="notice" placeholder="notice"><input id="rat" type="number" placeholder="at">
  <button onclick="report()">发结论快照</button>
  <button class="secondary" onclick="review()">复核</button>
 </section>
</div>
<p><span id="summary"></span></p>
<pre id="out">loading...</pre>
<script>
async function api(path, body){
 const opt = body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {};
 const r = await fetch(path,opt); const data = await r.json();
 document.getElementById('out').textContent = JSON.stringify(data,null,2);
 await loadState(false); return data;
}
function val(id){const v=document.getElementById(id).value; return v===''?null:Number(v);}
function str(id){return document.getElementById(id).value || null;}
function cap(){api('/api/action',{action:'cap',notice:str('cid'),feeder:str('feeder'),start:val('cstart'),end:val('cend'),kw:val('ckw'),at:val('at')});}
function sample(){api('/api/action',{action:'sample',meter:str('meter'),start:val('s'),end:val('e'),kw:val('kw'),rev:val('rev'),at:val('at')});}
function act(a){api('/api/action',{action:a,job:str('job'),at:val('at'),delivery:str('job')+'-delivery'});}
function advance(){api('/api/action',{action:'advance',to:val('to')});}
function report(){api('/api/action',{action:'report',notice:str('notice'),at:val('rat')});}
function review(){api('/api/action',{action:'review',notice:str('notice')});}
async function loadState(show=true){
 const r=await fetch('/api/state'); const d=await r.json();
 document.getElementById('summary').textContent='t='+d.dashboard.clock+
  '；窗口 '+d.dashboard.notices.map(x=>x.notice+':'+x.status_zh).join('，');
 if(show) document.getElementById('out').textContent=JSON.stringify(d,null,2);
}
loadState();
</script></body></html>"""


def make_handler(state_path: str | Path):
    state_path = Path(state_path)

    class DeskHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep test/operator terminals clean; errors still return JSON.
            return

        def _send(self, code: int, payload: dict | list) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html"):
                body = HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                desk = PeakDesk.load(state_path)
                payload = {"dashboard": desk.dashboard(),
                           "recovery": desk.recovery_plan(),
                           "effects": desk.command_effects(),
                           "compliance": {n: desk.evaluate_notice(n)
                                          for n in desk.state["notices"]}}
                self._send(200, payload)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/action":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                action = payload.pop("action")
                desk = PeakDesk.load(state_path)
                result = _perform(desk, action, payload)
                desk.save()
                self._send(200, {"ok": True, "action": action, "result": result})
            except DispatchBlocked as e:
                self._send(409, {"ok": False, "blocked": True, "error": str(e), "report": e.report})
            except (PeakDeskError, ValueError, TypeError, KeyError) as e:
                self._send(400, {"ok": False, "error": str(e)})

    return DeskHandler


def _perform(desk: PeakDesk, action: str, args: dict) -> Any:
    args = {k: v for k, v in args.items() if v is not None}
    if action == "ingest":
        return desk.ingest(args["record"])
    if action == "cap":
        return desk.add_cap(**args)
    if action == "work":
        return desk.add_work(args.get("spec", args), at=args.get("at"))
    if action == "sample":
        return desk.add_sample(**args)
    if action == "freeze":
        return desk.freeze(args["job"], at=args.get("at"),
                           allow_live_failover=bool(args.get("allow_live_failover", False)))
    if action == "finish":
        return desk.finish(args["job"], at=args.get("at"))
    if action == "restore":
        return desk.request_restore(args["job"], at=args.get("at"))
    if action == "resume":
        return desk.resume(args["job"], at=args.get("at"),
                           force=bool(args.get("force", False)),
                           recompute_seconds=args.get("recompute_seconds"))
    if action == "commit":
        return desk.commit_result(args["job"], args.get("delivery", f"{args['job']}-delivery"),
                                  at=args.get("at"))
    if action == "advance":
        return desk.advance(to=args.get("to"), seconds=args.get("seconds"))
    if action == "report":
        return desk.issue_report(args["notice"], at=args.get("at"))
    if action == "review":
        return desk.review_notice(args["notice"])
    if action == "plan":
        return desk.plan_curtailment(args.get("notice"), **{k: v for k, v in args.items()
                                                              if k not in ("notice",)})
    raise PeakDeskError(f"unknown action: {action}")


def serve(state_path: str | Path, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(state_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
