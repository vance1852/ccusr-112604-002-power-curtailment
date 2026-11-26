"""Persistent operational state and deterministic simulated devices."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .timeutils import integer, number


class PeakDeskError(ValueError):
    """Invalid operator request or state transition."""


class DispatchBlocked(PeakDeskError):
    def __init__(self, message: str, report: dict | None = None):
        super().__init__(message)
        self.report = report or {}


ACTIVE_STATES = {"running", "checkpointing", "starting", "recomputing", "finishing"}
WORKABLE_STATES = ACTIVE_STATES | {"suspended", "available", "restore_requested"}


def _new_state(inventory: dict) -> dict:
    if not isinstance(inventory, dict):
        raise PeakDeskError("清册应为 JSON 对象")
    for key in ("feeders", "metering", "work"):
        if key not in inventory:
            raise PeakDeskError(f"清册缺少 {key}")

    feeders: dict[str, dict] = {}
    rack_to_feeder: dict[str, str] = {}
    for item in inventory["feeders"]:
        name = item["feeder"]
        if name in feeders:
            raise PeakDeskError(f"配电范围重复: {name}")
        racks = list(item.get("racks", []))
        feeders[name] = {
            "feeder": name,
            "normal_kw": number(item.get("normal_kw", 0), "normal_kw"),
            "racks": racks,
        }
        for rack in racks:
            if rack in rack_to_feeder:
                raise PeakDeskError(f"机柜 {rack} 属于多个配电范围")
            rack_to_feeder[rack] = name

    meters = inventory["metering"].get("meters", {})
    slot_seconds = integer(inventory["metering"].get("slot_seconds", 10), "slot_seconds")
    if slot_seconds <= 0:
        raise PeakDeskError("slot_seconds 必须为正整数")

    jobs: dict[str, dict] = {}
    for raw in inventory["work"]:
        job = raw["job"]
        if job in jobs:
            raise PeakDeskError(f"工作重复: {job}")
        rack = raw["rack"]
        if rack not in rack_to_feeder:
            raise PeakDeskError(f"工作 {job} 使用了未知机柜 {rack}")
        cls = raw.get("class", "offline")
        status = raw.get("status") or ("running" if cls == "live" else "available")
        power = number(raw.get("power_kw", 0), f"{job}.power_kw")
        startup = raw.get("startup_kw", power)
        startup_kw = number(startup, f"{job}.startup_kw") if startup is not None else power
        j = {
            "job": job,
            "rack": rack,
            "feeder": rack_to_feeder[rack],
            "meter": meters.get(rack),
            "class": cls,
            "fallback_group": raw.get("fallback_group"),
            "failure_domain": raw.get("failure_domain", rack),
            "power_kw": power,
            "startup_kw": startup_kw,
            "checkpoint_seconds": raw.get("checkpoint_seconds"),
            "startup_seconds": raw.get("startup_seconds"),
            "max_wait": raw.get("max_wait"),
            "priority": raw.get("priority", 100),
            "frames_per_second": raw.get("frames_per_second"),
            "status": status,
            "committed": False,
            "delivery": None,
            "command_id": None,
            "requested_at": None,
            "effective_at": None,
            "suspended_at": None,
            "wait_deadline": None,
            "restore_requested_at": None,
            "recompute_seconds_override": None,
            "checkpoints": [],
            "receipts": [],
            "power_events": [{"at": 0, "kw": power if status in ACTIVE_STATES else 0.0}],
            "history": [],
        }
        for k in ("checkpoint_seconds", "startup_seconds", "max_wait", "frames_per_second"):
            if j[k] is not None:
                j[k] = integer(j[k], f"{job}.{k}")
        jobs[job] = j

    return {
        "schema": "peakdesk.state/v1",
        "clock": 0,
        "seq": 0,
        "inventory": inventory,
        "slot_seconds": slot_seconds,
        "feeders": feeders,
        "rack_to_feeder": rack_to_feeder,
        "meters": meters,
        "jobs": jobs,
        "notices": {},
        "samples": [],
        "commands": {},
        "reports": [],
        "audit": [],
        "timeline": [],
    }


class PeakDesk:
    def __init__(self, inventory: dict | str | Path | None = None,
                 path: str | Path | None = None):
        # Convenience: PeakDesk("state.json") loads a persisted desk.
        if path is None and isinstance(inventory, (str, Path)):
            path = Path(inventory)
            inventory = None
        self.path = Path(path) if path else None
        if self.path and self.path.exists():
            with self.path.open(encoding="utf-8") as f:
                self.state = json.load(f)
        else:
            if inventory is None:
                raise PeakDeskError("新建调度台需要 inventory")
            self.state = _new_state(inventory)
            if self.path:
                self.save()

    # ---------- persistence ----------
    @classmethod
    def load(cls, path: str | Path) -> "PeakDesk":
        return cls(path=path)

    @classmethod
    def from_sample_dir(cls, root: str | Path, state_path: str | Path | None = None) -> "PeakDesk":
        root = Path(root)
        inventory = json.loads((root / "inventory.json").read_text(encoding="utf-8"))
        return cls(inventory, path=state_path)

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2, sort_keys=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

    def _seq(self) -> int:
        self.state["seq"] += 1
        return self.state["seq"]

    def _at(self, at: int | None) -> int:
        if at is None:
            return int(self.state["clock"])
        at = integer(at, "at")
        if at < 0:
            raise PeakDeskError("演练秒不能为负")
        return at

    def _audit(self, at: int, action: str, detail: dict) -> None:
        self.state["audit"].append({"seq": self._seq(), "at": at, "action": action, **detail})

    def job(self, name: str) -> dict:
        try:
            return self.state["jobs"][name]
        except KeyError as e:
            raise PeakDeskError(f"未知工作: {name}") from e

    def notice(self, notice_id: str) -> dict:
        try:
            return self.state["notices"][notice_id]
        except KeyError as e:
            raise PeakDeskError(f"未知供电窗口: {notice_id}") from e

    # ---------- submitted reference data ----------
    def add_cap(self, feeder: str, start: int, kw: float, end: int | None = None,
                duration: int | None = None, notice: str | None = None,
                at: int | None = None, source: str = "operator", **extra) -> dict:
        now = self._at(at)
        start = integer(start, "start")
        kw = number(kw, "kw")
        if feeder not in self.state["feeders"]:
            raise PeakDeskError(f"未知配电范围/机房: {feeder}")
        if end is None:
            if duration is None:
                raise PeakDeskError("供电窗口需要 end 或 duration")
            end = start + integer(duration, "duration")
        end = integer(end, "end")
        if end <= start:
            raise PeakDeskError("供电窗口必须为 [start,end) 且 end>start")
        if kw < 0:
            raise PeakDeskError("上限不能为负")
        notice = notice or extra.get("id") or f"cap-{feeder}-{start}-{end}-{kw:g}"
        if notice in self.state["notices"]:
            old = self.state["notices"][notice]
            if (old["feeder"], old["start"], old["end"], old["kw"]) != (feeder, start, end, kw):
                raise PeakDeskError(f"供电通知 {notice} 已存在且内容不同")
            return old
        rec = {
            "notice": notice, "feeder": feeder, "start": start, "end": end, "kw": kw,
            "received_at": now, "source": source,
        }
        rec.update({k: v for k, v in extra.items() if k not in ("id",)})
        self.state["notices"][notice] = rec
        self.state["clock"] = max(int(self.state["clock"]), now)
        self._audit(now, "cap_added", {"notice": notice, "feeder": feeder})
        return rec

    def add_work(self, spec: dict, at: int | None = None) -> dict:
        now = self._at(at)
        name = spec["job"]
        if name in self.state["jobs"]:
            raise PeakDeskError(f"工作已存在: {name}")
        # Reuse normalization by temporarily appending to inventory.
        inv = json.loads(json.dumps(self.state["inventory"], ensure_ascii=False))
        inv["work"].append(spec)
        fresh = _new_state(inv)
        self.state["inventory"] = inv
        self.state["jobs"][name] = fresh["jobs"][name]
        self._audit(now, "work_added", {"job": name})
        return self.state["jobs"][name]

    def add_sample(self, meter: str, start: int, end: int, kw: float,
                   rev: int = 1, at: int | None = None, source: str = "operator") -> dict:
        now = self._at(at)
        if meter not in self.state["meters"].values():
            raise PeakDeskError(f"未知仪表: {meter}")
        start, end = integer(start, "start"), integer(end, "end")
        if end <= start:
            raise PeakDeskError("读数区间必须为 [start,end)")
        kw = number(kw, "kw")
        rev = integer(rev, "rev")
        if rev < 1 or kw < 0:
            raise PeakDeskError("rev 必须 >=1，kw 不能为负")
        rec = {
            "seq": self._seq(), "meter": meter, "start": start, "end": end,
            "rev": rev, "kw": kw, "received_at": now, "source": source,
        }
        self.state["samples"].append(rec)
        self.state["clock"] = max(int(self.state["clock"]), now)
        return rec

    # ---------- timeline ingestion ----------
    def ingest(self, record: dict, advance_clock: bool = True) -> dict:
        if not isinstance(record, dict) or "kind" not in record:
            raise PeakDeskError("事件应为带 kind 的对象")
        at = record.get("at", self.state["clock"])
        at = self._at(at)
        if advance_clock:
            self.state["clock"] = max(int(self.state["clock"]), at)
        kind = record["kind"]
        seq = self._seq()
        raw = dict(record)
        raw.update({"seq": seq, "ingested_at_clock": self.state["clock"]})
        self.state["timeline"].append(raw)

        if kind == "cap":
            self.add_cap(source="timeline", **{k: v for k, v in record.items() if k not in ("kind", "at")})
        elif kind == "sample":
            self.add_sample(source=record.get("source", "timeline"),
                            **{k: v for k, v in record.items() if k in ("meter", "start", "end", "kw", "rev")},
                            at=at)
        elif kind in ("freeze_requested", "finish_requested"):
            self._ingest_action_request(record, at, kind)
        elif kind == "checkpoint":
            self._ingest_checkpoint(record, at)
        elif kind == "power_receipt":
            self._ingest_receipt(record, at)
        elif kind == "restore_requested":
            job = self.job(record["job"])
            job["restore_requested_at"] = at
            job["history"].append({"at": at, "event": "restore_requested"})
        elif kind == "work_result":
            self._ingest_result(record, at)
        else:
            # External/unknown records are retained but never treated as proof.
            self._audit(at, "external_record", {"kind": kind, "seq": seq})
        return raw

    def ingest_many(self, records: list[dict]) -> int:
        for r in records:
            self.ingest(r)
        return len(records)

    def ingest_file(self, path: str | Path) -> int:
        """Ingest a JSONL timeline while preserving arrival/file order."""
        path = Path(path)
        try:
            from sample_reader import load_timeline
            records = list(load_timeline(path))
        except ImportError:
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        count = self.ingest_many(records)
        self.save()
        return count

    def _command_id(self, job: dict, action: str, supplied: str | None) -> str:
        return supplied or f"{action}-{job['job']}-{self.state['seq'] + 1}"

    def _ingest_action_request(self, record: dict, at: int, kind: str) -> None:
        job = self.job(record["job"])
        action = "freeze" if kind == "freeze_requested" else "finish"
        cid = record.get("command") or self._command_id(job, action, None)
        if cid not in self.state["commands"]:
            self.state["commands"][cid] = {
                "command": cid, "job": job["job"], "action": action,
                "requested_at": at, "state": "requested", "source": "timeline",
            }
        job["command_id"] = cid
        job["requested_at"] = at
        if job["status"] not in ("completed_committed",):
            job["status"] = "checkpointing" if action == "freeze" else "finishing"
            wait = job.get("checkpoint_seconds") or 0
            job["effective_at"] = at + int(wait)
        job["history"].append({"at": at, "event": kind, "command": cid})

    def _ingest_checkpoint(self, record: dict, at: int) -> None:
        job = self.job(record["job"])
        cp = {
            "seq": self._seq(), "at": at, "command": record.get("command"),
            "position": record.get("position"), "valid": bool(record.get("valid", True)),
        }
        job["checkpoints"].append(cp)
        job["history"].append({"at": at, "event": "checkpoint", **cp})

    def _power_event(self, job: dict, at: int, kw: float, label: str) -> None:
        events = job.setdefault("power_events", [])
        # Replace an event at the same instant; otherwise append and sort.
        for ev in events:
            if ev["at"] == at:
                ev["kw"] = kw
                ev["label"] = label
                return
        events.append({"at": at, "kw": kw, "label": label})
        events.sort(key=lambda x: x["at"])

    def _ingest_receipt(self, record: dict, at: int) -> None:
        job = self.job(record["job"])
        cid = record.get("command") or job.get("command_id") or f"observed-{job['job']}-{at}"
        receipt = {"at": at, "state": record.get("state"), "command": cid, "raw": {
            k: v for k, v in record.items() if k not in ("kind",)}}
        job["receipts"].append(receipt)
        cmd = self.state["commands"].setdefault(cid, {
            "command": cid, "job": job["job"], "action": "control",
            "requested_at": None, "state": "unknown", "source": "timeline"})
        cmd["state"] = record.get("state")
        cmd["last_receipt_at"] = at
        state = record.get("state")
        if state == "suspended":
            job["status"] = "suspended"
            job["suspended_at"] = at
            job["effective_at"] = at
            if job.get("max_wait") is not None:
                job["wait_deadline"] = at + int(job["max_wait"])
            self._power_event(job, at, 0.0, "suspended receipt")
        elif state == "starting":
            job["status"] = "starting"
            job["requested_at"] = job.get("requested_at") or at
            job["starting_at"] = at
            default_startup = job.get("startup_seconds") or self.state["slot_seconds"]
            job["startup_until"] = at + int(default_startup)
            self._power_event(job, at, float(job["startup_kw"]), "starting receipt")
            self._power_event(job, job["startup_until"], float(job["power_kw"]), "simulated running")
        elif state == "running":
            job["status"] = "running"
            job["running_since"] = at
            self._power_event(job, at, float(job["power_kw"]), "running receipt")
        job["history"].append({"at": at, "event": "power_receipt", "state": state, "command": cid})

    def _ingest_result(self, record: dict, at: int) -> None:
        job = self.job(record["job"])
        if record.get("state") == "committed":
            job["committed"] = True
            job["status"] = "completed_committed"
            job["delivery"] = record.get("delivery", job.get("delivery"))
            self._power_event(job, at, 0.0, "business result committed")
            job["history"].append({"at": at, "event": "work_result_committed",
                                   "delivery": job["delivery"]})

    # ---------- operator commands ----------
    def _assert_live_fallback(self, job: dict) -> None:
        """Hard invariant: a fallback group must retain a workable task."""
        if job.get("class") != "live" or not job.get("fallback_group"):
            return
        group = job["fallback_group"]
        members = [j for j in self.state["jobs"].values() if j.get("fallback_group") == group]
        active = [j for j in members if j["job"] != job["job"]
                  and j["status"] in {"running", "starting"} and not j.get("committed")]
        if not active:
            raise PeakDeskError(f"不能暂停 {job['job']}：fallback_group {group} 将没有可工作任务")
        # A plan may additionally avoid removing every replica from one failure
        # domain; that is an optimization/resilience warning, not a reason to
        # reject an explicitly confirmed cross-domain failover here.

    def freeze(self, job_name: str, at: int | None = None, command: str | None = None,
               allow_live_failover: bool = False, reason: str | None = None) -> dict:
        now = self._at(at)
        job = self.job(job_name)
        if job["committed"]:
            return {"job": job_name, "status": "already_committed", "command": None}
        if job["status"] == "suspended":
            return {"job": job_name, "status": "already_suspended", "command": job.get("command_id")}
        if job.get("class") == "live":
            self._assert_live_fallback(job)
            if not allow_live_failover:
                domain = job.get("failure_domain", job["rack"])
                raise PeakDeskError(
                    f"{job['job']} 是实时兜底工作（故障域 {domain}）；确认已跨 fallback_group 切换后，"
                    "请使用 allow_live_failover=true 下发")
        cid = self._command_id(job, "freeze", command)
        self.state["commands"][cid] = {
            "command": cid, "job": job_name, "action": "freeze", "requested_at": now,
            "state": "requested", "reason": reason, "source": "console",
        }
        job.update({"command_id": cid, "requested_at": now, "status": "checkpointing"})
        wait = job.get("checkpoint_seconds")
        if wait is not None:
            job["effective_at"] = now + int(wait)
        job["history"].append({"at": now, "event": "freeze_issued", "command": cid})
        self.state["clock"] = max(int(self.state["clock"]), now)
        self.save()
        return self.state["commands"][cid]

    def finish(self, job_name: str, at: int | None = None, command: str | None = None) -> dict:
        now = self._at(at)
        job = self.job(job_name)
        if job["committed"]:
            return {"job": job_name, "status": "already_committed"}
        cid = self._command_id(job, "finish", command)
        self.state["commands"][cid] = {
            "command": cid, "job": job_name, "action": "finish", "requested_at": now,
            "state": "requested", "source": "console"}
        job.update({"command_id": cid, "requested_at": now, "status": "finishing"})
        wait = job.get("checkpoint_seconds") or 0
        job["effective_at"] = now + int(wait)
        job["history"].append({"at": now, "event": "finish_issued", "command": cid})
        self.save()
        return self.state["commands"][cid]

    def request_restore(self, job_name: str, at: int | None = None) -> dict:
        now = self._at(at)
        job = self.job(job_name)
        if job["committed"]:
            raise PeakDeskError(f"{job_name} 业务结果已确认完成，不能重复提交恢复")
        job["restore_requested_at"] = now
        job["history"].append({"at": now, "event": "operator_restore_requested"})
        self.save()
        return job

    def commit_result(self, job_name: str, delivery: str, at: int | None = None) -> dict:
        now = self._at(at)
        return self.ingest({"at": now, "kind": "work_result", "job": job_name,
                            "delivery": delivery, "state": "committed"})

    # ---------- simulation ----------
    def advance(self, to: int | None = None, seconds: int | None = None,
                generate_meters: bool = True) -> dict:
        target = int(to if to is not None else self.state["clock"] + (seconds or 0))
        if seconds is not None and to is None:
            target = int(self.state["clock"]) + int(seconds)
        if target < self.state["clock"]:
            raise PeakDeskError("不能让模拟机房回到过去")
        self._run_due_transitions(target)
        generated = []
        if generate_meters:
            generated = self._generate_meter_samples(target)
        self.state["clock"] = target
        self.save()
        return {"clock": target, "generated_samples": generated}

    def _run_due_transitions(self, target: int) -> None:
        for job in self.state["jobs"].values():
            due = job.get("effective_at")
            if job["status"] == "checkpointing" and due is not None and due <= target:
                cid = job.get("command_id")
                self.ingest({"at": due, "kind": "power_receipt", "job": job["job"],
                             "command": cid, "state": "suspended"})
            elif job["status"] == "finishing" and due is not None and due <= target:
                delivery = job.get("delivery") or f"{job['job']}-result"
                self.ingest({"at": due, "kind": "work_result", "job": job["job"],
                             "delivery": delivery, "state": "committed"})
            elif job["status"] == "recomputing":
                until = job.get("recompute_until")
                if until is not None and until <= target:
                    startup_until = until + int(job.get("startup_seconds") or self.state["slot_seconds"])
                    job["status"] = "starting"
                    job["starting_at"] = until
                    job["startup_until"] = startup_until
                    self._power_event(job, until, float(job["startup_kw"]), "recompute done/startup")
                    self._power_event(job, startup_until, float(job["power_kw"]), "running")
            elif job["status"] == "starting":
                until = job.get("startup_until")
                if until is not None and until <= target:
                    job["status"] = "running"
                    job["running_since"] = until
                    self.ingest({"at": until, "kind": "power_receipt", "job": job["job"],
                                 "command": job.get("command_id"), "state": "running"})

    def _generate_meter_samples(self, target: int) -> list[dict]:
        from .analytics import power_points
        slot = int(self.state["slot_seconds"])
        generated = []
        existing = {(s["meter"], s["start"], s["end"]) for s in self.state["samples"]}
        for rack, meter in self.state["meters"].items():
            start = 0
            while start + slot <= target:
                end = start + slot
                if (meter, start, end) not in existing:
                    rack_jobs = [j for j in self.state["jobs"].values() if j["rack"] == rack]
                    total_points = []
                    # Sum step functions by collecting all event times.
                    times = sorted({ev["at"] for j in rack_jobs for ev in j.get("power_events", [])})
                    for t in times:
                        if t > end:
                            break
                        kw = 0.0
                        for j in rack_jobs:
                            pts = power_points(j, conservative_unverified=False)
                            from .timeutils import weighted_average
                            # Value at t is handled via tiny interval average helper below.
                            idx = max((i for i, p in enumerate(pts) if p[0] <= t), default=None)
                            if idx is not None:
                                kw += pts[idx][1]
                        total_points.append((t, kw))
                    from .timeutils import weighted_average
                    kw = weighted_average(total_points, start, end)
                    if kw is not None:
                        rec = self.add_sample(meter, start, end, round(max(0.0, kw), 3),
                                              rev=1, at=end, source="simulated")
                        generated.append(rec)
                        existing.add((meter, start, end))
                start = end
        return generated

    # Analytics are thin wrappers so callers can use either functions or methods.
    def evaluate_notice(self, notice_id: str, max_seq: int | None = None,
                        as_of: int | None = None) -> dict:
        from .analytics import evaluate_notice
        return evaluate_notice(self.state, notice_id, max_seq=max_seq, as_of=as_of)

    def plan_curtailment(self, notice_id: str | None = None, **kwargs) -> dict:
        from .analytics import plan_curtailment
        return plan_curtailment(self.state, notice_id=notice_id, **kwargs)

    def recovery_plan(self, **kwargs) -> dict:
        from .analytics import recovery_plan
        return recovery_plan(self.state, **kwargs)

    def dispatch_preflight(self, job_name: str | None = None, at: int | None = None,
                           power_kw: float | None = None) -> dict:
        from .analytics import dispatch_preflight
        return dispatch_preflight(self.state, job_name=job_name, at=self._at(at), extra_power_kw=power_kw)

    def resume(self, job_name: str, at: int | None = None, force: bool = False,
               recompute_seconds: int | None = None) -> dict:
        now = self._at(at)
        job = self.job(job_name)
        if job["committed"]:
            raise PeakDeskError(f"{job_name} 已业务确认完成，恢复动作被拒绝以避免重复提交")
        pre = self.dispatch_preflight(job_name, at=now)
        if not pre["allowed"] and not force:
            raise DispatchBlocked("当前不能安全恢复/派发：" + "; ".join(pre["blockers"]), pre)
        cid = f"resume-{job_name}-{self._seq()}"
        self.state["commands"][cid] = {
            "command": cid, "job": job_name, "action": "resume", "requested_at": now,
            "state": "requested", "preflight": pre, "forced": force, "source": "console"}
        job["command_id"] = cid
        job["restore_requested_at"] = job.get("restore_requested_at") or now
        invalid = self._checkpoint_view(job)["resumable"] is None
        if invalid:
            secs = recompute_seconds
            if secs is None:
                secs = job.get("recompute_seconds_override")
            if secs is None and job.get("frames_per_second"):
                view = self._checkpoint_view(job)
                lost = view.get("lost_frames") or 0
                secs = int((lost + job["frames_per_second"] - 1) // job["frames_per_second"])
            if secs is None:
                # Unknown recompute duration: do not pretend simulation can finish.
                job["status"] = "recompute_required"
                job["recompute_until"] = None
                job["history"].append({"at": now, "event": "resume_blocked_unknown_recompute"})
                self.save()
                return {"command": cid, "status": "recompute_required", "preflight": pre}
            job["status"] = "recomputing"
            job["recompute_until"] = now + int(secs)
            job["recompute_seconds_override"] = int(secs)
            self._power_event(job, now, float(job["power_kw"]), "recompute")
            self._power_event(job, job["recompute_until"], float(job["startup_kw"]), "startup")
            startup_until = job["recompute_until"] + int(job.get("startup_seconds") or self.state["slot_seconds"])
            job["startup_until"] = startup_until
            self._power_event(job, startup_until, float(job["power_kw"]), "running")
        else:
            job["status"] = "starting"
            job["starting_at"] = now
            startup_until = now + int(job.get("startup_seconds") or self.state["slot_seconds"])
            job["startup_until"] = startup_until
            self._power_event(job, now, float(job["startup_kw"]), "resume startup")
            self._power_event(job, startup_until, float(job["power_kw"]), "running")
        job["history"].append({"at": now, "event": "resume_issued", "command": cid, "forced": force})
        self.state["clock"] = max(int(self.state["clock"]), now)
        self.save()
        return self.state["commands"][cid]

    def _checkpoint_view(self, job: dict) -> dict:
        latest_key: dict[tuple, dict] = {}
        for cp in job.get("checkpoints", []):
            key = (cp.get("command"), cp.get("position"))
            latest_key[key] = cp  # ingestion order / seq ascending
        valid = [cp for cp in latest_key.values() if cp.get("valid")]
        resumable = max(valid, key=lambda cp: (cp.get("position") is not None, cp.get("position") or 0), default=None)
        latest_overall = list(latest_key.values())[-1] if latest_key else None
        invalid_now = latest_overall is not None and not latest_overall.get("valid")
        lost_frames = None
        if resumable is None:
            positions = [cp.get("position") or 0 for cp in job.get("checkpoints", [])]
            lost_frames = max(positions, default=0)
        return {"resumable": resumable, "invalid_now": invalid_now, "lost_frames": lost_frames,
                "latest": latest_overall}

    def checkpoint_view(self, job_name: str) -> dict:
        return self._checkpoint_view(self.job(job_name))

    # ---------- reports ----------
    def issue_report(self, notice_id: str, at: int | None = None, recipient: str = "power-supplier") -> dict:
        now = self._at(at)
        # Time-travel at issue time: a later replay may already contain revised
        # samples, but the sent report must use what had arrived by ``now``.
        evaluation = self.evaluate_notice(notice_id, as_of=now)
        rid = f"report-{notice_id}-{len(self.state['reports']) + 1}"
        report = {
            "report_id": rid, "notice": notice_id, "issued_at": now, "recipient": recipient,
            "status": evaluation["status"], "result": evaluation,
            "readings_used": evaluation["readings_used"],
        }
        self.state["reports"].append(report)
        self._audit(now, "report_issued", {"report_id": rid, "notice": notice_id,
                                            "status": report["status"]})
        self.save()
        return report

    def review_notice(self, notice_id: str) -> dict:
        current = self.evaluate_notice(notice_id)
        reports = [r for r in self.state["reports"] if r["notice"] == notice_id]
        changed = []
        for r in reports:
            old = {(x["meter"], x["start"], x["end"]): x for x in r["readings_used"]}
            for x in current["readings_used"]:
                key = (x["meter"], x["start"], x["end"])
                if key in old and (old[key]["rev"], old[key]["kw"]) != (x["rev"], x["kw"]):
                    changed.append({"report_id": r["report_id"], "meter": x["meter"],
                                    "start": x["start"], "end": x["end"],
                                    "reported": old[key], "current": x})
        return {"notice": notice_id, "current": current, "reports": reports,
                "revised_readings_since_reports": changed}

    def reviews_for_reading(self, meter: str, start: int, end: int) -> list[dict]:
        """Find same-scope windows overlapped by a revised/late reading."""
        rack = next((r for r, m in self.state["meters"].items() if m == meter), None)
        if rack is None:
            raise PeakDeskError(f"未知仪表: {meter}")
        feeder = self.state["rack_to_feeder"][rack]
        ids = [nid for nid, n in self.state["notices"].items()
               if n["feeder"] == feeder and n["start"] < end and n["end"] > start]
        return [self.review_notice(nid) for nid in ids]

    def dashboard(self) -> dict:
        from .analytics import dashboard
        return dashboard(self.state)

    def command_effects(self) -> list[dict]:
        from .analytics import command_effects
        return command_effects(self.state)

    def handoff(self) -> dict:
        from .analytics import handoff
        return handoff(self.state)

    # Domain-language aliases used by operators and possible external adapters.
    submit_power_window = add_cap
    submit_notice = add_cap
    submit_work = add_work
    submit_reading = add_sample
    receive_record = ingest
    tick = advance
    window_compliance = evaluate_notice
    compliance_for = evaluate_notice
    curtailment_plan = plan_curtailment
    recoverable_work = recovery_plan


def analyze_timeline(inventory: dict, records: list[dict], report_at: int | None = None) -> dict:
    """Convenience one-shot replay used by CLI and tests.

    If ``report_at`` is given, records with ``at <= report_at`` are used to
    create the immutable supplier report before later revisions are replayed.
    """
    desk = PeakDesk(inventory)
    if report_at is None:
        desk.ingest_many(records)
    else:
        first = [r for r in records if int(r.get("at", 0)) <= report_at]
        rest = [r for r in records if int(r.get("at", 0)) > report_at]
        desk.ingest_many(first)
        notices = list(desk.state["notices"])
        report = desk.issue_report(notices[0], at=report_at) if notices else None
        desk.ingest_many(rest)
        result = {"report_at_issue_time": report, "reviews": {n: desk.review_notice(n) for n in desk.state["notices"]}}
        return result
    return {
        "notices": {n: desk.evaluate_notice(n) for n in desk.state["notices"]},
        "recovery": desk.recovery_plan(),
        "dashboard": desk.dashboard(),
        "state": desk.state,
    }
