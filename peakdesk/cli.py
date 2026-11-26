"""Command-line scheduling desk.

Examples
--------
python peak_console.py init --inventory samples/inventory.json --state desk.json
python peak_console.py --state desk.json ingest samples/startup-peak.jsonl
python peak_console.py --state desk.json compliance p1
python peak_console.py --state desk.json recovery
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .state import PeakDesk, PeakDeskError, DispatchBlocked
from .timeutils import kw_text


DEFAULT_STATE = ".peakdesk-state.json"


def _load(args: argparse.Namespace) -> PeakDesk:
    state_path = Path(args.state)
    if state_path.exists():
        return PeakDesk.load(state_path)
    inventory_path = getattr(args, "inventory", None)
    if inventory_path:
        inv = json.loads(Path(inventory_path).read_text(encoding="utf-8"))
        return PeakDesk(inv, path=state_path)
    raise PeakDeskError(f"状态文件不存在：{state_path}；请先 init 或传 --inventory")


def _print(data: Any, as_json: bool = True) -> int:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        _print_text(data)
    return 0


def _print_text(data: Any) -> None:
    if isinstance(data, str):
        print(data)
        return
    if "clock" in data and "feeders" in data and "jobs" in data:
        print(f"演练时刻 t={data['clock']}s")
        for f in data["feeders"]:
            caps = ",".join(f"{c['notice']}:{c['kw']:g}kW" for c in f["active_caps"]) or "常规容量"
            meter = (f"，仪表 {f['latest_metered_demand_kw']:.1f} kW"
                     if f.get("latest_metered_demand_kw") is not None else "，仪表待补证")
            print(f"  {f['feeder']} 限制 {f['limit_kw']:g} kW（{caps}） "
                  f"预计 {f['estimated_demand_kw']:.1f}，保守 {f['conservative_demand_kw']:.1f}，"
                  f"保守余量 {f['conservative_headroom_kw']:.1f}{meter}")
        print("  工作：")
        for j in data["jobs"]:
            print(f"    {j['job']:<10} {j['status']:<22} {j['class']:<6} "
                  f"{j['power_kw']:g}kW cp={j['checkpoint_state']} committed={j['committed']}")
        print("  窗口：")
        for n in data["notices"]:
            print(f"    {n['notice']:<4} {n['feeder']} [{n['start']},{n['end']}) => {n['status_zh']}")
        return
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _read_json_arg(value: str | None) -> dict:
    if not value:
        return {}
    if value.startswith("@"):
        return json.loads(Path(value[1:]).read_text(encoding="utf-8"))
    return json.loads(value)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="peak_console", description="机房削峰调度台")
    p.add_argument("--state", default=DEFAULT_STATE, help="跨交班状态 JSON")
    p.add_argument("--inventory", help="状态不存在时用于初始化的 inventory.json")
    p.add_argument("--text", action="store_true", help="可读文本而非 JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="从清册初始化状态")
    sp.add_argument("--inventory", required=True)
    sp.add_argument("--force", action="store_true")

    sp = sub.add_parser("ingest", help="按到达顺序接入 JSONL 事件")
    sp.add_argument("file")
    sp.add_argument("--max-at", type=int, dest="max_at")

    sp = sub.add_parser("replay", help="一次性重放清册和事件，不写状态")
    sp.add_argument("inventory")
    sp.add_argument("events")
    sp.add_argument("--report-at", type=int, dest="report_at")

    sp = sub.add_parser("cap", help="提交新的供电窗口")
    sp.add_argument("--notice", required=True)
    sp.add_argument("--feeder", required=True)
    sp.add_argument("--start", type=int, required=True)
    sp.add_argument("--end", type=int)
    sp.add_argument("--duration", type=int)
    sp.add_argument("--kw", type=float, required=True)
    sp.add_argument("--at", type=int)

    sp = sub.add_parser("work", help="提交新工作")
    sp.add_argument("action", choices=["add", "estimate-recompute"])
    sp.add_argument("--spec", help="完整工作 JSON，或 @path/to/work.json")
    sp.add_argument("--job")
    sp.add_argument("--rack")
    sp.add_argument("--power-kw", type=float, dest="power_kw")
    sp.add_argument("--class-name", default="offline", dest="class_name")
    sp.add_argument("--fallback-group", dest="fallback_group")
    sp.add_argument("--failure-domain", dest="failure_domain")
    sp.add_argument("--checkpoint-seconds", type=int, dest="checkpoint_seconds")
    sp.add_argument("--startup-kw", type=float, dest="startup_kw")
    sp.add_argument("--startup-seconds", type=int, dest="startup_seconds")
    sp.add_argument("--max-wait", type=int, dest="max_wait")
    sp.add_argument("--state-name", default="available", dest="state_name")
    sp.add_argument("--seconds", type=int, help="重算预计秒数")
    sp.add_argument("--at", type=int)

    sp = sub.add_parser("sample", help="提交/修订机柜读数")
    sp.add_argument("--meter", required=True)
    sp.add_argument("--start", type=int, required=True)
    sp.add_argument("--end", type=int, required=True)
    sp.add_argument("--kw", type=float, required=True)
    sp.add_argument("--rev", type=int, default=1)
    sp.add_argument("--at", type=int)

    for name in ("freeze", "finish", "restore", "resume", "commit"):
        sp = sub.add_parser(name)
        sp.add_argument("job")
        sp.add_argument("--at", type=int)
        if name in ("freeze", "finish", "resume"):
            sp.add_argument("--command")
        if name == "freeze":
            sp.add_argument("--allow-live-failover", action="store_true")
        if name == "resume":
            sp.add_argument("--force", action="store_true")
            sp.add_argument("--recompute-seconds", type=int, dest="recompute_seconds")
        if name == "commit":
            sp.add_argument("--delivery", required=True)

    sp = sub.add_parser("advance", help="推进模拟机房")
    sp.add_argument("--to", type=int)
    sp.add_argument("--seconds", type=int)
    sp.add_argument("--no-meter", action="store_true", dest="no_meter")

    sp = sub.add_parser("plan", help="生成削峰计划")
    sp.add_argument("--notice")
    sp.add_argument("--feeder")
    sp.add_argument("--start", type=int)
    sp.add_argument("--end", type=int)
    sp.add_argument("--kw", type=float)
    sp.add_argument("--at", type=int)
    sp.add_argument("--apply", action="store_true", help="下发计划中的 freeze 指令")

    sp = sub.add_parser("recovery", help="查看可恢复工作和错峰计划")
    sp.add_argument("--at", type=int)
    sp.add_argument("--feeder")
    sp.add_argument("--requested-only", action="store_true")

    sp = sub.add_parser("compliance", help="查看窗口当前合规结论")
    sp.add_argument("notice")

    sp = sub.add_parser("report", help="向供电方发出结论并冻结读数快照")
    sp.add_argument("notice")
    sp.add_argument("--at", type=int)

    sp = sub.add_parser("review", help="用修订读数复核窗口并追溯已发报告")
    sp.add_argument("notice", nargs="?")
    sp.add_argument("--meter")
    sp.add_argument("--start", type=int)
    sp.add_argument("--end", type=int)

    sp = sub.add_parser("preflight", help="检查新负载/恢复能否派发")
    sp.add_argument("job", nargs="?")
    sp.add_argument("--power-kw", type=float, dest="power_kw")
    sp.add_argument("--at", type=int)

    sub.add_parser("effects", help="对照控制回执与仪表证实的指令效果")
    sub.add_parser("handoff", help="生成跨交班未决事项清单")
    sp_dash = sub.add_parser("dashboard", help="跨交班运行状态总览")
    sp_dash.add_argument("--text", action="store_true", default=argparse.SUPPRESS,
                         help="可读文本（也可放在子命令前：--text dashboard）")

    sp_serve = sub.add_parser("serve", help="启动本地标准库 Web 调度台")
    sp_serve.add_argument("--host", default="127.0.0.1")
    sp_serve.add_argument("--port", type=int, default=8765)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            inv_path = Path(args.inventory)
            state_path = Path(args.state)
            if state_path.exists() and not args.force:
                raise PeakDeskError(f"{state_path} 已存在；如需重建用 --force")
            inv = json.loads(inv_path.read_text(encoding="utf-8"))
            desk = PeakDesk(inv, path=state_path)
            return _print({"initialized": str(state_path), "jobs": len(inv["work"])}, not args.text)

        if args.cmd == "replay":
            inv = json.loads(Path(args.inventory).read_text(encoding="utf-8"))
            records = []
            for line in Path(args.events).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
            result = _replay(inv, records, args.report_at)
            return _print(result, not args.text)

        desk = _load(args)

        if args.cmd == "ingest":
            count = 0
            for line in Path(args.file).read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if args.max_at is not None and int(rec.get("at", 0)) > args.max_at:
                    continue
                desk.ingest(rec)
                count += 1
            desk.save()
            return _print({"ingested": count, "clock": desk.state["clock"]}, not args.text)

        if args.cmd == "cap":
            rec = desk.add_cap(notice=args.notice, feeder=args.feeder, start=args.start,
                               end=args.end, duration=args.duration, kw=args.kw, at=args.at)
            desk.save()
            return _print(rec, not args.text)

        if args.cmd == "work":
            if args.action == "add":
                spec = _read_json_arg(args.spec) if args.spec else {}
                cli_spec = {k: v for k, v in {
                    "job": args.job, "rack": args.rack, "power_kw": args.power_kw,
                    "class": args.class_name, "fallback_group": args.fallback_group,
                    "failure_domain": args.failure_domain,
                    "checkpoint_seconds": args.checkpoint_seconds, "startup_kw": args.startup_kw,
                    "startup_seconds": args.startup_seconds, "max_wait": args.max_wait,
                    "status": args.state_name,
                }.items() if v is not None}
                spec.update(cli_spec)
                if "job" not in spec or "rack" not in spec or "power_kw" not in spec:
                    raise PeakDeskError("work add 需要 --job/--rack/--power-kw 或完整 --spec JSON")
                job = desk.add_work(spec, at=args.at)
                desk.save()
                return _print(job, not args.text)
            job = desk.job(args.job)
            job["recompute_seconds_override"] = args.seconds
            desk.save()
            return _print({"job": args.job, "recompute_seconds": args.seconds}, not args.text)

        if args.cmd == "sample":
            rec = desk.add_sample(meter=args.meter, start=args.start, end=args.end,
                                  kw=args.kw, rev=args.rev, at=args.at)
            desk.save()
            return _print(rec, not args.text)

        if args.cmd == "freeze":
            rec = desk.freeze(args.job, at=args.at, command=args.command,
                              allow_live_failover=args.allow_live_failover)
            desk.save()
            return _print(rec, not args.text)
        if args.cmd == "finish":
            rec = desk.finish(args.job, at=args.at, command=args.command)
            desk.save()
            return _print(rec, not args.text)
        if args.cmd == "restore":
            rec = desk.request_restore(args.job, at=args.at)
            desk.save()
            return _print(rec, not args.text)
        if args.cmd == "resume":
            try:
                rec = desk.resume(args.job, at=args.at, force=args.force,
                                  recompute_seconds=args.recompute_seconds)
            except DispatchBlocked as e:
                print(json.dumps({"blocked": True, "message": str(e), "report": e.report},
                                 ensure_ascii=False, indent=2), file=sys.stderr)
                return 3
            desk.save()
            return _print(rec, not args.text)
        if args.cmd == "commit":
            rec = desk.commit_result(args.job, args.delivery, at=args.at)
            desk.save()
            return _print(rec, not args.text)
        if args.cmd == "advance":
            rec = desk.advance(to=args.to, seconds=args.seconds,
                               generate_meters=not args.no_meter)
            return _print(rec, not args.text)

        if args.cmd == "plan":
            kwargs = {"at": args.at}
            if args.notice:
                plan = desk.plan_curtailment(args.notice, **kwargs)
            else:
                plan = desk.plan_curtailment(feeder=args.feeder, start=args.start, end=args.end,
                                             kw=args.kw, **kwargs)
            applied = []
            if args.apply and plan["feasible"]:
                for job_name in plan["selected_jobs"]:
                    applied.append(desk.freeze(job_name, at=args.at))
                desk.save()
            plan["applied_commands"] = applied
            return _print(plan, not args.text)

        if args.cmd == "recovery":
            return _print(desk.recovery_plan(at=args.at, feeder=args.feeder,
                                             requested_only=args.requested_only), not args.text)
        if args.cmd == "compliance":
            return _print(desk.evaluate_notice(args.notice), not args.text)
        if args.cmd == "report":
            return _print(desk.issue_report(args.notice, at=args.at), not args.text)
        if args.cmd == "review":
            if args.notice:
                result = desk.review_notice(args.notice)
            elif args.meter and args.start is not None and args.end is not None:
                result = desk.reviews_for_reading(args.meter, args.start, args.end)
            else:
                raise PeakDeskError("review 需要 NOTICE，或 --meter/--start/--end 以自动匹配窗口")
            return _print(result, not args.text)
        if args.cmd == "preflight":
            return _print(desk.dispatch_preflight(args.job, at=args.at,
                                                  power_kw=args.power_kw), not args.text)
        if args.cmd == "effects":
            return _print(desk.command_effects(), not args.text)
        if args.cmd == "handoff":
            return _print(desk.handoff(), not args.text)
        if args.cmd == "dashboard":
            return _print(desk.dashboard(), not args.text)
        if args.cmd == "serve":
            from .web import serve
            server = serve(args.state, args.host, args.port)
            print(f"Peak desk listening on http://{args.host}:{args.port} (Ctrl-C to stop)",
                  file=sys.stderr)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                server.shutdown()
            return 0
        parser.error(f"未知命令 {args.cmd}")
    except DispatchBlocked as e:
        print(json.dumps({"blocked": True, "message": str(e), "report": e.report},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 3
    except (PeakDeskError, ValueError, OSError, json.JSONDecodeError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    return 0


def _replay(inv: dict, records: list[dict], report_at: int | None) -> dict:
    desk = PeakDesk(inv)
    if report_at is not None:
        before = [r for r in records if int(r.get("at", 0)) <= report_at]
        after = [r for r in records if int(r.get("at", 0)) > report_at]
        desk.ingest_many(before)
        reports = {n: desk.issue_report(n, at=report_at) for n in desk.state["notices"]}
        desk.ingest_many(after)
        return {"issued_at": report_at, "reports": reports,
                "reviews": {n: desk.review_notice(n) for n in desk.state["notices"]},
                "recovery": desk.recovery_plan()}
    desk.ingest_many(records)
    return {"compliance": {n: desk.evaluate_notice(n) for n in desk.state["notices"]},
            "recovery": desk.recovery_plan(), "dashboard": desk.dashboard()}


if __name__ == "__main__":
    raise SystemExit(main())
