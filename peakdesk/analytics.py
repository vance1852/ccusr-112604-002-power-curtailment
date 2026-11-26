"""Metering, compliance, curtailment and recovery calculations.

This module is intentionally JSON/state based so that the same rules work from
the CLI, tests, replayed sample logs and a future HTTP adapter.
"""
from __future__ import annotations

from itertools import combinations
from typing import Any

from .timeutils import notice_slots, overlap, weighted_average

EVIDENCE_ORDER = {"pending_evidence": 0, "warning": 1, "verified_compliant": 2, "verified_breach": 3}
STATUS_ZH = {
    "pending_evidence": "待补证",
    "warning": "预警",
    "verified_compliant": "已证实达标（守约）",
    "verified_breach": "已证实超额（违约）",
}


# ---------------------------------------------------------------------------
# Samples and piecewise power
# ---------------------------------------------------------------------------
def power_points(job: dict, conservative_unverified: bool = False,
                 verified: bool = True) -> list[tuple[float, float]]:
    """Return observed/simulated power change points for a job."""
    pts = [(float(e["at"]), float(e["kw"])) for e in job.get("power_events", [])]
    if not pts:
        pts = [(0.0, float(job.get("power_kw", 0.0)))]
    if conservative_unverified and job.get("status") == "suspended" and not verified:
        at = float(job.get("suspended_at") or job.get("effective_at") or pts[-1][0])
        pts = [(t, kw) for t, kw in pts if t < at]
        pts.append((at, float(job.get("power_kw", 0.0))))
    pts.sort(key=lambda x: x[0])
    return pts


def _startup_seconds(job: dict, state: dict | None = None) -> int:
    if job.get("startup_seconds") is not None:
        return int(job["startup_seconds"])
    if state:
        return int(state.get("slot_seconds", 10))
    return 10


def job_forward_segments(job: dict, at: float, state: dict | None = None,
                         conservative: bool = False, verified_commands: set | None = None
                         ) -> list[tuple[float | None, float | None, float]]:
    """Forward kW segments beginning at or before ``at``.

    The first segment starts at ``at`` so averages over future slots have full
    coverage.  Conservatism keeps an unverified suspended job at full power.
    """
    p = float(job.get("power_kw", 0.0))
    su = float(job.get("startup_kw", p))
    startup_secs = _startup_seconds(job, state)
    status = job.get("status", "available")
    cid = job.get("command_id")
    verified = bool(verified_commands and cid in verified_commands)

    if job.get("committed") or status == "completed_committed":
        return [(at, None, 0.0)]
    if status == "suspended":
        if conservative and not verified:
            return [(at, None, p)]
        return [(at, None, 0.0)]
    if status in ("available", "queued", "restore_requested", "recompute_required", "unknown"):
        return [(at, None, 0.0)]
    if status in ("checkpointing", "finishing", "freeze_requested"):
        eff = job.get("effective_at")
        if eff is not None and float(eff) > at:
            return [(at, float(eff), p), (float(eff), None, 0.0)]
        # No terminal receipt / future transition: control plane alone cannot
        # safely book the reduction.
        return [(at, None, p)]
    if status == "recomputing":
        until = job.get("recompute_until")
        su_until = job.get("startup_until")
        if until is None:
            return [(at, None, p)]
        until = float(until)
        su_until = float(su_until if su_until is not None else until + startup_secs)
        if until <= at:
            if su_until > at:
                return [(at, su_until, su), (su_until, None, p)]
            return [(at, None, p)]
        return [(at, until, p), (until, su_until, su), (su_until, None, p)]
    if status == "starting":
        until = job.get("startup_until")
        if until is None:
            base = float(job.get("starting_at") or at)
            until = base + startup_secs
        until = float(until)
        if until > at:
            return [(at, until, su), (until, None, p)]
        return [(at, None, p)]
    # running and any other active observation
    return [(at, None, p)]


def segments_average(segments: list[tuple[float | None, float | None, float]],
                     start: float, end: float) -> float | None:
    if end <= start:
        return None
    total_seconds = 0.0
    kw_seconds = 0.0
    for seg_start, seg_end, kw in segments:
        ss = start if seg_start is None else max(start, float(seg_start))
        ee = end if seg_end is None else min(end, float(seg_end))
        if ee > ss:
            secs = ee - ss
            kw_seconds += kw * secs
            total_seconds += secs
    if total_seconds + 1e-9 < end - start:
        return None
    return kw_seconds / (end - start)


def profiles_total(profiles: list[list[tuple]], start: float, end: float) -> float | None:
    total = 0.0
    for profile in profiles:
        v = segments_average(profile, start, end)
        if v is None:
            return None
        total += v
    return total


def profiles_max(profiles: list[list[tuple]], start: float, end: float) -> float | None:
    """Maximum right-continuous total demand inside [start, end]."""
    times = {float(start), float(end)}
    for profile in profiles:
        for a, b, _ in profile:
            if a is not None and start < a < end:
                times.add(float(a))
            if b is not None and start < b < end:
                times.add(float(b))
    ordered = sorted(t for t in times if start <= t <= end)
    worst = None
    for t in ordered[:-1] if end in ordered else ordered:
        total = 0.0
        found = False
        for profile in profiles:
            for a, b, kw in profile:
                aa = -10**18 if a is None else float(a)
                bb = 10**18 if b is None else float(b)
                if aa <= t < bb and t < end:
                    total += float(kw)
                    found = True
                    break
        if found:
            worst = total if worst is None else max(worst, total)
    return worst


def feeder_profiles(state: dict, at: float, feeder: str, conservative: bool = False,
                    verified_commands: set | None = None,
                    extra: list[tuple] | None = None) -> list[list[tuple]]:
    if verified_commands is None:
        verified_commands = verified_freeze_commands(state)["feeder_verified"]
    out = []
    for job in state["jobs"].values():
        if job["feeder"] == feeder:
            out.append(job_forward_segments(job, at, state, conservative, verified_commands))
    if extra:
        out.append(extra)
    return out


# ---------------------------------------------------------------------------
# Meter revisions and notice compliance
# ---------------------------------------------------------------------------
def latest_samples(state: dict, max_seq: int | None = None, as_of: int | float | None = None) -> list[dict]:
    chosen: dict[tuple[str, int, int], dict] = {}
    for s in state.get("samples", []):
        if max_seq is not None and s["seq"] > max_seq:
            continue
        if as_of is not None and float(s.get("received_at", 0)) > float(as_of) + 1e-9:
            continue
        key = (s["meter"], int(s["start"]), int(s["end"]))
        old = chosen.get(key)
        if old is None or (int(s["rev"]), int(s["seq"])) > (int(old["rev"]), int(old["seq"])):
            chosen[key] = s
    return list(chosen.values())


def evaluate_meter_slot(samples: list[dict], meter: str, start: int, end: int) -> dict:
    related = [s for s in samples if s["meter"] == meter and s["start"] < end and s["end"] > start]
    if not related:
        return {"meter": meter, "status": "pending_evidence", "coverage_seconds": 0.0,
                "missing_seconds": end - start, "kw": None, "samples": []}

    boundaries = {start, end}
    for s in related:
        boundaries.add(max(start, min(end, int(s["start"]))))
        boundaries.add(max(start, min(end, int(s["end"]))))
    bs = sorted(b for b in boundaries if start <= b <= end)
    used_ids: set[int] = set()
    kw_seconds = 0.0
    covered = 0.0
    mismatch = False
    for a, b in zip(bs, bs[1:]):
        if b <= a:
            continue
        candidates = [s for s in related if s["start"] <= a and s["end"] >= b]
        if not candidates:
            continue
        chosen = max(candidates, key=lambda s: (int(s["rev"]), int(s["seq"])))
        used_ids.add(chosen["seq"])
        secs = b - a
        covered += secs
        kw_seconds += float(chosen["kw"]) * secs
        # A long average cannot rigorously prove a shorter target interval.
        if chosen["start"] < start or chosen["end"] > end:
            mismatch = True

    complete = covered + 1e-9 >= end - start
    used = [s for s in related if s["seq"] in used_ids]
    if not complete:
        slot_seconds = end - start
        return {"meter": meter, "status": "pending_evidence", "coverage_seconds": covered,
                "missing_seconds": slot_seconds - covered, "kw": None, "samples": used,
                "covered_average_kw": kw_seconds / covered if covered else None,
                # Non-negative power means observed kWh is a lower bound for
                # the full-slot average even when coverage is incomplete.
                "minimum_slot_average_kw": kw_seconds / slot_seconds}
    if mismatch:
        return {"meter": meter, "status": "pending_evidence", "coverage_seconds": covered,
                "missing_seconds": 0, "kw": kw_seconds / (end - start), "samples": used,
                "minimum_slot_average_kw": kw_seconds / (end - start),
                "reason": "average_interval_does_not_match_full_slot"}
    return {"meter": meter, "status": "verified", "coverage_seconds": covered,
            "missing_seconds": 0, "kw": kw_seconds / (end - start), "samples": used}


def _cap_at(state: dict, feeder: str, start: int, end: int, notice_id: str,
            as_of: int | float | None = None) -> dict:
    applicable = []
    for nid, n in state["notices"].items():
        if n["feeder"] != feeder:
            continue
        if as_of is not None and float(n.get("received_at", 0)) > float(as_of) + 1e-9:
            continue
        if overlap(start, end, n["start"], n["end"]) > 0:
            applicable.append({"notice": nid, "kw": n["kw"], "start": n["start"], "end": n["end"]})
    effective = min((x["kw"] for x in applicable), default=state["feeders"][feeder]["normal_kw"])
    return {"effective_cap": effective, "applicable_caps": applicable}


def evaluate_notice(state: dict, notice_id: str, max_seq: int | None = None,
                    as_of: int | float | None = None) -> dict:
    notice = state["notices"][notice_id]
    feeder = notice["feeder"]
    slot_seconds = int(state["slot_seconds"])
    samples = latest_samples(state, max_seq=max_seq, as_of=as_of)
    meter_by_rack = state.get("meters", {})
    meters = [meter_by_rack.get(r) for r in state["feeders"][feeder]["racks"]]

    slot_results = []
    for s, e in notice_slots(int(notice["start"]), int(notice["end"]), slot_seconds):
        meter_results = []
        missing = []
        total = 0.0
        all_verified = True
        partial_kw = 0.0
        for meter in meters:
            if not meter:
                meter_results.append({"meter": None, "status": "pending_evidence",
                                      "reason": "meter_not_configured", "kw": None})
                missing.append(None)
                all_verified = False
                continue
            mr = evaluate_meter_slot(samples, meter, s, e)
            meter_results.append(mr)
            if mr["status"] == "verified" and mr["kw"] is not None:
                total += mr["kw"]
            else:
                all_verified = False
                missing.append(meter)
                partial_kw += float(mr.get("minimum_slot_average_kw")
                                    if mr.get("minimum_slot_average_kw") is not None
                                    else mr.get("kw") or 0.0)
        caps = _cap_at(state, feeder, s, e, notice_id, as_of=as_of)
        cap = float(notice["kw"])
        effective = float(caps["effective_cap"])
        if all_verified:
            status = "verified_compliant" if total <= effective + 1e-9 else "verified_breach"
        else:
            # If the already-known non-negative load exceeds the limit, raise an
            # early warning even though formal evidence is still incomplete.
            status = "warning" if partial_kw > effective + 1e-9 else "pending_evidence"
        slot_results.append({
            "start": s, "end": e, "cap_kw": cap, "effective_cap_kw": effective,
            "applicable_caps": caps["applicable_caps"], "metered_kw": total if all_verified else None,
            "partial_observed_kw": partial_kw or None,
            "headroom_kw": effective - total if all_verified else None,
            "status": status, "status_zh": STATUS_ZH[status],
            "missing_meters": missing, "meters": meter_results,
        })

    if any(x["status"] == "verified_breach" for x in slot_results):
        overall = "verified_breach"
    elif any(x["status"] == "warning" for x in slot_results):
        overall = "warning"
    elif any(x["status"] == "pending_evidence" for x in slot_results):
        overall = "pending_evidence"
    else:
        overall = "verified_compliant"

    readings_used = []
    meter_set = {m for m in meters if m}
    for sample in samples:
        if sample["meter"] in meter_set and sample["start"] < notice["end"] and sample["end"] > notice["start"]:
            readings_used.append({k: sample[k] for k in
                                  ("seq", "meter", "start", "end", "rev", "kw", "received_at", "source")
                                  if k in sample})
    return {
        "notice": notice_id, "feeder": feeder, "scope": feeder,
        "cross_feeder_netting_allowed": False,
        "start": notice["start"], "end": notice["end"], "slot_seconds": slot_seconds,
        "cap_kw": notice["kw"], "status": overall, "status_zh": STATUS_ZH[overall],
        "slots": slot_results, "readings_used": readings_used,
        "evaluated_max_seq": max_seq, "as_of": as_of,
    }


# ---------------------------------------------------------------------------
# Control-vs-meter verification
# ---------------------------------------------------------------------------
def verified_freeze_commands(state: dict) -> dict:
    samples = latest_samples(state)
    by_meter: dict[str, list[dict]] = {}
    for s in samples:
        by_meter.setdefault(s["meter"], []).append(s)
    result = {"rack_verified": set(), "feeder_verified": set(), "details": {}}
    for cid, cmd in state.get("commands", {}).items():
        if cmd.get("action") != "freeze":
            continue
        job = state["jobs"].get(cmd.get("job"))
        if not job:
            continue
        eff = job.get("suspended_at") or cmd.get("last_receipt_at") or job.get("effective_at")
        detail = {"command": cid, "effective_at": eff, "rack_verified": False,
                  "feeder_verified": False, "proof_intervals": []}
        if eff is None:
            result["details"][cid] = detail
            continue
        meter = job.get("meter")
        rack_hit = None
        for s in by_meter.get(meter, []):
            if int(s["start"]) >= float(eff):
                rack_hit = s
                detail["rack_verified"] = True
                result["rack_verified"].add(cid)
                break
        feeder = job["feeder"]
        feeder_meters = [state["meters"].get(r) for r in state["feeders"][feeder]["racks"]]
        intervals = {}
        for s in samples:
            if s["meter"] in feeder_meters and int(s["start"]) >= float(eff):
                intervals.setdefault((s["start"], s["end"]), set()).add(s["meter"])
        for (s, e), meter_set in intervals.items():
            if meter_set == set(feeder_meters) and len(meter_set) == len([m for m in feeder_meters if m]):
                detail["feeder_verified"] = True
                detail["proof_intervals"].append([s, e])
                result["feeder_verified"].add(cid)
        result["details"][cid] = detail
    return result


def command_effects(state: dict) -> list[dict]:
    """Compare control intent/receipts with meter-proven power observations."""
    selected = latest_samples(state)
    by_meter_interval: dict[tuple[str, int, int], dict] = {
        (s["meter"], s["start"], s["end"]): s for s in selected}
    proof = verified_freeze_commands(state)
    effects = []
    for cid, cmd in state.get("commands", {}).items():
        job = state["jobs"].get(cmd.get("job"))
        if not job:
            continue
        req = cmd.get("requested_at")
        eff = job.get("suspended_at") or cmd.get("last_receipt_at") or job.get("effective_at")
        meter = job.get("meter")
        meter_samples = [s for s in selected if s["meter"] == meter]
        pre = max((s for s in meter_samples if req is not None and int(s["end"]) <= int(req)),
                  key=lambda s: (s["end"], s["rev"]), default=None)
        detail = proof["details"].get(cid, {})
        post_sample = None
        post_feeder_kw = None
        pre_feeder_kw = None
        if detail.get("proof_intervals"):
            ps, pe = detail["proof_intervals"][-1]
            post_sample = by_meter_interval.get((meter, ps, pe))
            feeder_meters = [state["meters"].get(r) for r in state["feeders"][job["feeder"]]["racks"]]
            post_vals = [by_meter_interval.get((m, ps, pe)) for m in feeder_meters]
            if all(post_vals):
                post_feeder_kw = sum(float(s["kw"]) for s in post_vals)
            length = pe - ps
            pre_key = (ps - length, ps)
            pre_vals = [by_meter_interval.get((m, pre_key[0], pre_key[1])) for m in feeder_meters]
            if all(pre_vals):
                pre_feeder_kw = sum(float(s["kw"]) for s in pre_vals)
        effects.append({
            "command": cid, "action": cmd.get("action"), "job": job["job"],
            "feeder": job["feeder"], "control_state": cmd.get("state"),
            "requested_at": req, "control_effective_at": eff,
            "rack_meter": meter,
            "rack_pre_kw": pre["kw"] if pre else None,
            "rack_post_kw": post_sample["kw"] if post_sample else None,
            "rack_delta_kw": (post_sample["kw"] - pre["kw"]) if pre and post_sample else None,
            "feeder_pre_kw": pre_feeder_kw, "feeder_post_kw": post_feeder_kw,
            "feeder_delta_kw": (post_feeder_kw - pre_feeder_kw)
            if pre_feeder_kw is not None and post_feeder_kw is not None else None,
            "rack_meter_verified": detail.get("rack_verified", False),
            "feeder_meter_verified": detail.get("feeder_verified", False),
            "interpretation": (
                "meter_proven_change" if detail.get("feeder_verified") and pre_feeder_kw is not None
                else "meter_proven_post_level_without_comparable_pre_baseline"
                if detail.get("feeder_verified")
                else "control_claim_only_pending_applicable_meter"),
        })
    return effects


# ---------------------------------------------------------------------------
# Capacity checks and dispatch guard
# ---------------------------------------------------------------------------
def normal_capacity_violation(profiles: list[list[tuple]], normal_kw: float,
                              start: float) -> dict | None:
    boundaries = {float(start)}
    for p in profiles:
        for a, b, _ in p:
            if a is not None and a >= start:
                boundaries.add(float(a))
            if b is not None and b >= start:
                boundaries.add(float(b))
    times = sorted(boundaries)
    worst_t, worst_kw = None, -1.0
    for t in times:
        total = 0.0
        for profile in profiles:
            # Value at t is segment where a <= t < b.
            for a, b, kw in profile:
                aa = -10**18 if a is None else a
                bb = 10**18 if b is None else b
                if aa <= t < bb:
                    total += kw
                    break
        if total > worst_kw:
            worst_kw, worst_t = total, t
    if worst_kw > normal_kw + 1e-9:
        return {"at": worst_t, "demand_kw": worst_kw, "limit_kw": normal_kw,
                "shortfall_kw": worst_kw - normal_kw}
    return None


def cap_slot_violations(state: dict, profiles: list[list[tuple]], start: float) -> list[dict]:
    violations = []
    for nid, notice in state["notices"].items():
        if notice["feeder"] != state.get("_current_feeder"):
            continue
        for s, e in notice_slots(notice["start"], notice["end"], int(state["slot_seconds"])):
            if e <= start:
                continue
            check_s = max(s, int(start))
            total = profiles_total(profiles, check_s, e)
            peak = profiles_max(profiles, check_s, e)
            if total is None:
                continue
            caps = _cap_at(state, notice["feeder"], s, e, nid)
            limit = caps["effective_cap"]
            avg_bad = total > limit + 1e-9
            peak_bad = peak is not None and peak > limit + 1e-9
            if avg_bad or peak_bad:
                violations.append({"notice": nid, "start": s, "end": e,
                                   "projected_kw": total, "projected_peak_kw": peak,
                                   "limit_kw": limit,
                                   "shortfall_kw": max(total - limit if avg_bad else 0.0,
                                                       (peak - limit if peak_bad and peak is not None else 0.0)),
                                   "average_violation": avg_bad, "peak_violation": peak_bad,
                                   "applicable_caps": caps["applicable_caps"]})
    return violations


def check_feeder_capacity(state: dict, feeder: str, profiles: list[list[tuple]],
                          start: float) -> dict:
    scoped = dict(state)
    scoped["_current_feeder"] = feeder
    cap_violations = cap_slot_violations(scoped, profiles, start)
    normal_violation = normal_capacity_violation(profiles, state["feeders"][feeder]["normal_kw"], start)
    return {"cap_violations": cap_violations, "normal_violation": normal_violation,
            "fits": not cap_violations and normal_violation is None}


def dispatch_preflight(state: dict, job_name: str | None = None, at: int | None = None,
                       extra_power_kw: float | None = None,
                       hypothetical: list[tuple] | None = None) -> dict:
    at = int(state["clock"] if at is None else at)
    blockers: list[str] = []
    job = state["jobs"].get(job_name) if job_name else None
    feeder = job["feeder"] if job else next(iter(state["feeders"]))
    if job and job.get("committed"):
        return {"allowed": False, "blockers": ["business_result_committed"], "job": job_name}

    proof = verified_freeze_commands(state)
    conservative = feeder_profiles(state, at, feeder, conservative=True,
                                   verified_commands=proof["feeder_verified"])
    estimated = feeder_profiles(state, at, feeder, conservative=False,
                                verified_commands=proof["feeder_verified"])
    if hypothetical is not None:
        conservative = conservative + [hypothetical]
        estimated = estimated + [hypothetical]
    elif job is not None:
        cons = []
        est = []
        for j in state["jobs"].values():
            if j["feeder"] != feeder:
                continue
            if j["job"] == job_name:
                dispatch_profile = _dispatch_profile(job, at, state)
                cons.append(dispatch_profile)
                est.append(dispatch_profile)
            else:
                cons.append(job_forward_segments(j, at, state, True, proof["feeder_verified"]))
                est.append(job_forward_segments(j, at, state, False, proof["feeder_verified"]))
        conservative, estimated = cons, est
    elif extra_power_kw is not None:
        prof = [(at, None, float(extra_power_kw))]
        conservative.append(prof)
        estimated.append(prof)

    cons_check = check_feeder_capacity(state, feeder, conservative, at)
    est_check = check_feeder_capacity(state, feeder, estimated, at)
    unverified = []
    for cid, detail in proof["details"].items():
        cmd = state["commands"][cid]
        j = state["jobs"].get(cmd.get("job"))
        if j and j["feeder"] == feeder and j.get("status") == "suspended" and cid not in proof["feeder_verified"]:
            unverified.append({"command": cid, "job": j["job"], "power_kw": j["power_kw"], **detail})

    if not cons_check["fits"]:
        if est_check["fits"] and unverified:
            blockers.append("pending_meter_evidence: 降功耗只有控制回执，尚缺适用仪表整段证实；不能据此移交额度")
        else:
            blockers.append("capacity_exceeded_even_with_estimated_savings")
    if job and job.get("wait_deadline") is not None and at > job["wait_deadline"]:
        blockers.append("max_wait_exceeded")
    return {
        "allowed": not blockers, "blockers": blockers, "feeder": feeder, "at": at,
        "conservative_check": cons_check, "estimated_check": est_check,
        "unverified_freeze_commands": unverified,
        "meter_proof": proof["details"],
    }


def _dispatch_profile(job: dict, at: int, state: dict) -> list[tuple]:
    p = float(job["power_kw"])
    su = float(job.get("startup_kw", p))
    secs = _startup_seconds(job, state)
    cp = checkpoint_summary(state, job["job"])
    if cp["recompute_required"]:
        override = job.get("recompute_seconds_override")
        secs_rec = int(override) if override is not None else None
        if secs_rec is None and job.get("frames_per_second") and cp.get("lost_frames") is not None:
            fps = int(job["frames_per_second"])
            secs_rec = max(1, (int(cp["lost_frames"]) + fps - 1) // fps)
        if secs_rec is None:
            # Duration is uncertain, but recomputation consumes normal job
            # power; use that conservative continuous profile for kW checks.
            return [(at, None, p)]
        return [(at, at + secs_rec, p), (at + secs_rec, at + secs_rec + secs, su),
                (at + secs_rec + secs, None, p)]
    return [(at, at + secs, su), (at + secs, None, p)]


def checkpoint_summary(state: dict, job_name: str) -> dict:
    job = state["jobs"][job_name]
    latest_key: dict[tuple, dict] = {}
    for cp in job.get("checkpoints", []):
        latest_key[(cp.get("command"), cp.get("position"))] = cp
    valid = [cp for cp in latest_key.values() if cp.get("valid")]
    resumable = max(valid, key=lambda cp: (cp.get("position") or 0), default=None)
    latest = list(latest_key.values())[-1] if latest_key else None
    lost = None
    if resumable is None:
        lost = max([cp.get("position") or 0 for cp in job.get("checkpoints", [])], default=0)
    has_records = bool(job.get("checkpoints"))
    recompute_required = resumable is None and (
        bool(latest and not latest.get("valid")) or has_records or job.get("status") == "suspended")
    return {"resumable": resumable, "latest": latest, "has_records": has_records,
            "recompute_required": recompute_required,
            "invalid_now": bool(latest and not latest.get("valid")), "lost_frames": lost}


# ---------------------------------------------------------------------------
# Curtailment planning
# ---------------------------------------------------------------------------
def _curtail_candidate(job: dict, at: int, state: dict) -> dict | None:
    if job.get("class") == "live" or job.get("committed"):
        return None
    if job.get("status") not in ("running", "starting", "recomputing", "unknown"):
        return None
    cp_seconds = job.get("checkpoint_seconds")
    current_profile = job_forward_segments(job, at, state)
    current_kw = current_profile[0][2] if current_profile else float(job.get("power_kw", 0.0))
    eff = at + int(cp_seconds) if cp_seconds is not None else None
    cp = checkpoint_summary(state, job["job"])
    uncertain = []
    if eff is None:
        uncertain.append("缺少 checkpoint_seconds，安全停点时刻不确定")
    if cp["resumable"] is None:
        uncertain.append("没有当前有效检查点；暂停后可能需要重算")
    if job.get("status") == "starting":
        uncertain.append("任务处于启动段，停止前功率按当前启动功率估计")
    return {
        "job": job["job"], "feeder": job["feeder"], "rack": job["rack"],
        "power_kw": job["power_kw"], "current_kw": current_kw,
        "commanded_at": at, "checkpoint_seconds": cp_seconds,
        "effective_at": eff, "estimated_saving_kw": job["power_kw"],
        "checkpoint": cp, "uncertainties": uncertain,
        "_profile": [(at, eff, current_kw), (eff, None, 0.0)] if eff is not None
        else [(at, None, current_kw)],
    }


def plan_curtailment(state: dict, notice_id: str | None = None, *, at: int | None = None,
                     feeder: str | None = None, start: int | None = None,
                     end: int | None = None, kw: float | None = None,
                     safety_margin_kw: float = 0.0) -> dict:
    at = int(state["clock"] if at is None else at)
    if notice_id is not None:
        notice = dict(state["notices"][notice_id])
    else:
        if not all([feeder, start is not None, end is not None, kw is not None]):
            raise ValueError("需要 notice_id 或完整 feeder/start/end/kw")
        notice = {"notice": "adhoc", "feeder": feeder, "start": start, "end": end, "kw": kw}
        notice_id = "adhoc"
    feeder = notice["feeder"]
    slots = notice_slots(int(notice["start"]), int(notice["end"]), int(state["slot_seconds"]))

    proof = verified_freeze_commands(state)["feeder_verified"]
    all_jobs = [j for j in state["jobs"].values() if j["feeder"] == feeder]
    baseline_profiles = [job_forward_segments(j, at, state, False, proof) for j in all_jobs]
    candidates = [c for j in all_jobs if (c := _curtail_candidate(j, at, state))]

    def evaluate_names(selected: set[str]) -> list[dict]:
        rows = []
        profiles = []
        for j in all_jobs:
            if j["job"] in selected:
                c = next(x for x in candidates if x["job"] == j["job"])
                profiles.append(c["_profile"])
            else:
                profiles.append(job_forward_segments(j, at, state, False, proof))
        for s, e in slots:
            projected = profiles_total(profiles, s, e)
            peak = profiles_max(profiles, s, e)
            caps = _cap_at(state, feeder, s, e, notice_id)
            effective_cap = min(float(notice["kw"]), float(caps["effective_cap"]))
            limit = effective_cap - safety_margin_kw
            avg_shortfall = None if projected is None else max(0.0, projected - limit)
            peak_shortfall = None if peak is None else max(0.0, peak - limit)
            shortfall = max(avg_shortfall or 0.0, peak_shortfall or 0.0)
            rows.append({"start": s, "end": e, "projected_kw": projected,
                         "projected_peak_kw": peak,
                         "limit_kw": limit, "shortfall_kw": shortfall,
                         "average_shortfall_kw": avg_shortfall,
                         "peak_shortfall_kw": peak_shortfall,
                         "fits": projected is not None and projected <= limit + 1e-9
                         and (peak is None or peak <= limit + 1e-9),
                         "applicable_caps": caps["applicable_caps"]})
        return rows

    baseline_slots = evaluate_names(set())
    best = None
    search_mode = "exhaustive" if len(candidates) <= 16 else "priority_greedy"
    subsets: list[tuple[str, ...]] = []
    if len(candidates) <= 16:
        for r in range(len(candidates) + 1):
            subsets.extend(tuple(x) for x in combinations([c["job"] for c in candidates], r))
    else:
        ordered = sorted(candidates, key=lambda c: (-c["power_kw"], c.get("checkpoint_seconds") or 10**9))
        chosen: list[str] = []
        subsets.append(tuple())
        for c in ordered:
            chosen.append(c["job"])
            subsets.append(tuple(chosen))

    for names in subsets:
        name_set = set(names)
        rows = evaluate_names(name_set)
        feasible = all(r["fits"] for r in rows)
        if not feasible:
            continue
        total_power = sum(next(c for c in candidates if c["job"] == n)["power_kw"] for n in names)
        wait_risk = 0.0
        recompute_risk = 0.0
        for n in names:
            j = state["jobs"][n]
            if j.get("max_wait"):
                wait_risk += 1.0 / int(j["max_wait"])
            if checkpoint_summary(state, n)["resumable"] is None:
                recompute_risk += 1.0
        score = (len(names), total_power, recompute_risk, wait_risk, names)
        if best is None or score < best[0]:
            best = (score, names, rows)

    selected_names = set(best[1]) if best else {c["job"] for c in candidates}
    selected_rows = best[2] if best else evaluate_names(selected_names)
    feasible = best is not None
    max_shortfall = max((r["shortfall_kw"] or 0.0 for r in selected_rows), default=0.0)
    eff_times = [c["effective_at"] for c in candidates if c["job"] in selected_names and c["effective_at"] is not None]
    eff_times += [j["effective_at"] for j in all_jobs if j.get("status") == "checkpointing" and j.get("effective_at")]
    earliest_stop = max(eff_times) if eff_times else at

    actions = []
    for c in candidates:
        if c["job"] not in selected_names:
            continue
        pre_window = overlap(at, c["effective_at"] or at, notice["start"], notice["end"])
        action = {k: v for k, v in c.items() if not k.startswith("_")}
        action.update({
            "pre_stop_seconds_in_window": pre_window,
            "pre_stop_energy_kwh_in_window": c["current_kw"] * pre_window / 3600.0,
            "firm": c["effective_at"] is not None,
            "meter_proof_required": True,
        })
        actions.append(action)

    warnings = []
    for action in actions:
        for uncertainty in action.get("uncertainties", []):
            warnings.append(f"{action['job']}：{uncertainty}")
        warnings.append(f"{action['job']}：停止效果必须由适用仪表证实，power_receipt 不构成额度证明")
    for j in all_jobs:
        cid = j.get("command_id")
        if j.get("status") == "checkpointing":
            detail = verified_freeze_commands(state)["details"].get(cid, {})
            if not detail.get("feeder_verified"):
                warnings.append(f"{j['job']} 的暂停/收尾尚待控制回执或仪表整段证实，额度不得提前移交")
        cp = checkpoint_summary(state, j["job"])
        if cp["invalid_now"]:
            warnings.append(f"{j['job']} 最新检查点已失效，复工需安排重算")
    if not feasible:
        warnings.append(f"即使暂停全部可暂停离线工作，最大预计缺口仍为 {max_shortfall:.2f} kW")
        needed_prep = max(0, earliest_stop - int(notice["start"]))
        warnings.append(f"预计最早完成停止降功耗时刻为 {earliest_stop}；如需从 {notice['start']} 整段守约，"
                        f"至少需把生效起点/准备期延长约 {needed_prep} 秒")

    return {
        "notice": notice_id, "feeder": feeder, "at": at,
        "cap_kw": notice["kw"], "safety_margin_kw": safety_margin_kw,
        "feasible": feasible, "on_time_feasible": feasible,
        "search_mode": search_mode,
        "baseline_slots": baseline_slots, "planned_slots": selected_rows,
        "actions": actions, "selected_jobs": sorted(selected_names),
        "maximum_remaining_shortfall_kw": max_shortfall if not feasible else 0.0,
        "earliest_full_stop_at": earliest_stop,
        "requested_effective_start_extension_seconds": max(0, earliest_stop - int(notice["start"]))
        if not feasible else 0,
        "uncertain_measures": warnings,
        "fallback_rule": "class=live/fallback_group work is never auto-paused; last workable replica in a failure domain is protected",
    }


# ---------------------------------------------------------------------------
# Recovery scheduling
# ---------------------------------------------------------------------------
def _recovery_candidate(state: dict, job: dict, at: int) -> dict:
    cp = checkpoint_summary(state, job["job"])
    wait_start = job.get("suspended_at") or job.get("restore_requested_at") or at
    deadline = None
    if job.get("max_wait") is not None:
        deadline = int(wait_start) + int(job["max_wait"])
    recompute_seconds = job.get("recompute_seconds_override")
    if recompute_seconds is None and job.get("frames_per_second") and cp.get("lost_frames") is not None:
        fps = int(job["frames_per_second"])
        recompute_seconds = max(1, (int(cp["lost_frames"]) + fps - 1) // fps)
    recompute_required = bool(cp["recompute_required"])
    needs_estimate = recompute_required and recompute_seconds is None
    return {
        "job": job["job"], "rack": job["rack"], "feeder": job["feeder"],
        "status": job["status"], "checkpoint": cp,
        "checkpoint_state": "valid" if cp["resumable"] else ("invalid" if cp["invalid_now"] else "missing"),
        "recompute_required": recompute_required,
        "recompute_seconds": recompute_seconds,
        "needs_recompute_estimate": needs_estimate,
        "wait_started_at": wait_start, "wait_deadline": deadline,
        "restore_requested_at": job.get("restore_requested_at"),
        "startup_kw": job.get("startup_kw", job["power_kw"]),
    }


def recovery_plan(state: dict, *, at: int | None = None, feeder: str | None = None,
                  requested_only: bool = False, horizon: int | None = None) -> dict:
    at = int(state["clock"] if at is None else at)
    proof = verified_freeze_commands(state)["feeder_verified"]
    feeders = [feeder] if feeder else list(state["feeders"])
    all_candidates = []
    schedule = []
    infeasible = []
    in_progress = []

    for f in feeders:
        offline_jobs = [j for j in state["jobs"].values()
                        if j["feeder"] == f and j.get("class") != "live"]
        candidates = []
        base_profiles = []
        # Real-time/fallback work is a protected lower bound in every shared scope.
        for j in state["jobs"].values():
            if j["feeder"] == f and j.get("class") == "live":
                base_profiles.append(job_forward_segments(j, at, state, False, proof))
        for j in offline_jobs:
            requested = j.get("restore_requested_at") is not None
            suspended = j.get("status") == "suspended"
            if j.get("committed"):
                base_profiles.append(job_forward_segments(j, at, state, False, proof))
                continue
            if j.get("status") in ("starting", "running", "recomputing") and requested:
                in_progress.append({"job": j["job"], "status": j["status"]})
                base_profiles.append(job_forward_segments(j, at, state, False, proof))
                continue
            if requested or (suspended and not requested_only):
                cand = _recovery_candidate(state, j, at)
                candidates.append((j, cand))
            # Unscheduled suspended jobs contribute zero/conservative? Recovery
            # planning uses control state; dispatch guard separately demands proof.
            base_profiles.append(job_forward_segments(j, at, state, False, proof))

        latest_notice_end = max((n["end"] for n in state["notices"].values() if n["feeder"] == f), default=at)
        deadlines = [c["wait_deadline"] for _, c in candidates if c["wait_deadline"] is not None]
        max_wait = max([int(j.get("max_wait") or 0) for j in offline_jobs], default=0)
        search_end = horizon if horizon is not None else max(
            at, latest_notice_end + int(state["slot_seconds"]),
            (max(deadlines) + int(state["slot_seconds"]) if deadlines else at),
            at + max_wait + 2 * int(state["slot_seconds"]))
        scheduled_profiles: list[list[tuple]] = []

        # Earliest deadline first; requests at same time preserve deterministic job order.
        candidates.sort(key=lambda x: (x[1]["wait_deadline"] is None, x[1]["wait_deadline"] or 0,
                                       x[1]["restore_requested_at"] or 0, x[0]["job"]))
        for j, cand in candidates:
            all_candidates.append(cand)
            lower = max(at, cand["restore_requested_at"] or at)
            found = None
            last_check = None
            for t in range(int(lower), int(search_end) + 1):
                dispatch = _dispatch_profile(j, t, state)
                zero_prefix = [(float(lower), float(t), 0.0)] if t > lower else []
                test_profile = zero_prefix + dispatch
                check = check_feeder_capacity(state, f, base_profiles + scheduled_profiles + [test_profile], t)
                last_check = check
                if check["fits"]:
                    found = t
                    break
            if found is None:
                cand.update({"earliest_feasible_at": None, "scheduled_start_at": None,
                             "within_max_wait": False,
                             "advice": "规划区间内没有同时满足共同容量和启动功率的时刻",
                             "last_capacity_check": last_check})
                infeasible.append(cand)
                continue
            profile = [(float(lower), float(found), 0.0)] + _dispatch_profile(j, found, state)
            scheduled_profiles.append(profile)
            within = cand["wait_deadline"] is None or found <= cand["wait_deadline"]
            entry = {**cand, "scheduled_start_at": found,
                     "wait_seconds": found - int(cand["wait_started_at"]),
                     "within_max_wait": within,
                     "meter_evidence_required_for_quota_handover": True}
            schedule.append(entry)
            if not within:
                infeasible.append({**entry, "advice": "最早可行复工仍晚于 max_wait；应请求窗口/上限调整或值班豁免"})

    return {"at": at, "feeder": feeder, "candidates": all_candidates,
            "schedule": schedule, "infeasible_or_escalate": infeasible,
            "already_in_progress": in_progress,
            "rule": "startup_kw and recomputation are profiled; overlapping caps use min kw; no cross-feeder netting"}


def dashboard(state: dict) -> dict:
    at = int(state["clock"])
    proof = verified_freeze_commands(state)
    current_samples = latest_samples(state)
    feeders = []
    for name, f in state["feeders"].items():
        active_caps = [n for n in state["notices"].values()
                       if n["feeder"] == name and n["start"] <= at < n["end"]]
        limit = min([n["kw"] for n in active_caps], default=f["normal_kw"])
        profiles = feeder_profiles(state, at, name, False, proof["feeder_verified"])
        demand = profiles_total(profiles, at, at + 1) if profiles else 0.0
        cons_profiles = feeder_profiles(state, at, name, True, proof["feeder_verified"])
        cons_demand = profiles_total(cons_profiles, at, at + 1) if cons_profiles else 0.0

        feeder_meters = [state.get("meters", {}).get(r) for r in f["racks"]]
        interval_meters: dict[tuple[int, int], set[str]] = {}
        interval_kw: dict[tuple[int, int], float] = {}
        for s in current_samples:
            if s["meter"] in feeder_meters:
                key = (int(s["start"]), int(s["end"]))
                interval_meters.setdefault(key, set()).add(s["meter"])
                interval_kw[key] = interval_kw.get(key, 0.0) + float(s["kw"])
        complete_intervals = [k for k, ms in interval_meters.items()
                              if ms == set(m for m in feeder_meters if m)]
        latest_interval = max(complete_intervals, key=lambda k: k[1], default=None)
        metered_kw = interval_kw.get(latest_interval) if latest_interval else None
        feeders.append({"feeder": name, "racks": f["racks"], "limit_kw": limit,
                        "active_caps": active_caps, "estimated_demand_kw": demand,
                        "conservative_demand_kw": cons_demand,
                        "estimated_headroom_kw": limit - (demand or 0),
                        "conservative_headroom_kw": limit - (cons_demand or 0),
                        "latest_metered_interval": latest_interval,
                        "latest_metered_demand_kw": metered_kw,
                        "meter_proven_headroom_kw": (limit - metered_kw)
                        if metered_kw is not None else None,
                        "meter_evidence_current": bool(
                            latest_interval and latest_interval[1] > at - int(state["slot_seconds"]))})
    jobs = []
    for j in state["jobs"].values():
        cp = checkpoint_summary(state, j["job"])
        jobs.append({"job": j["job"], "feeder": j["feeder"], "rack": j["rack"],
                     "class": j["class"], "status": j["status"], "power_kw": j["power_kw"],
                     "committed": j["committed"], "wait_deadline": j.get("wait_deadline"),
                     "restore_requested_at": j.get("restore_requested_at"),
                     "checkpoint_state": "valid" if cp["resumable"] else
                     ("invalid" if cp["invalid_now"] else "none")})
    notice_summaries = []
    for nid in state["notices"]:
        ev = evaluate_notice(state, nid)
        notice_summaries.append({"notice": nid, "feeder": ev["feeder"], "status": ev["status"],
                                "status_zh": ev["status_zh"], "start": ev["start"], "end": ev["end"]})
    return {"clock": at, "feeders": feeders, "jobs": jobs, "notices": notice_summaries,
            "report_count": len(state["reports"]), "sample_count": len(state["samples"])}


def handoff(state: dict) -> dict:
    """Cross-shift work list: unresolved evidence, risk and recovery items."""
    pending_slots, breaches, warnings = [], [], []
    for nid in state["notices"]:
        ev = evaluate_notice(state, nid)
        for slot in ev["slots"]:
            item = {"notice": nid, "feeder": ev["feeder"], "start": slot["start"],
                    "end": slot["end"], "status": slot["status"],
                    "missing_meters": slot["missing_meters"]}
            if slot["status"] == "pending_evidence":
                pending_slots.append(item)
            elif slot["status"] == "verified_breach":
                breaches.append({**item, "metered_kw": slot["metered_kw"],
                                 "limit_kw": slot["effective_cap_kw"]})
            elif slot["status"] == "warning":
                warnings.append(item)
    proof = verified_freeze_commands(state)
    unverified = [d for cid, d in proof["details"].items() if not d["feeder_verified"]]
    recovery = recovery_plan(state)
    open_restores = [{"job": j["job"], "at": j.get("restore_requested_at"),
                      "status": j["status"], "wait_deadline": j.get("wait_deadline")}
                     for j in state["jobs"].values()
                     if j.get("restore_requested_at") is not None and not j.get("committed")]
    return {
        "clock": state["clock"],
        "pending_evidence_slots": pending_slots,
        "verified_breaches": breaches,
        "warnings": warnings,
        "feeder_unverified_commands": unverified,
        "open_restore_requests": open_restores,
        "recovery_schedule": recovery["schedule"],
        "recovery_escalations": recovery["infeasible_or_escalate"],
        "reports_sent": [{"report_id": r["report_id"], "notice": r["notice"],
                          "issued_at": r["issued_at"], "status": r["status"]}
                         for r in state["reports"]],
    }