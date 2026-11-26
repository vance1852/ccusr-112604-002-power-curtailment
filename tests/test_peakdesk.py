"""Behavioral tests for the peak-shaving desk."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from peakdesk import PeakDesk, PeakDeskError, DispatchBlocked
from peakdesk.analytics import verified_freeze_commands


ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"


def inventory():
    return json.loads((SAMPLES / "inventory.json").read_text(encoding="utf-8"))


def records(name):
    return [json.loads(line) for line in (SAMPLES / name).read_text(encoding="utf-8").splitlines() if line]


class SampleScenarioTests(unittest.TestCase):
    def test_shift_windows_are_compliant_then_pending_without_cross_feeder_netting(self):
        desk = PeakDesk(inventory())
        desk.ingest_many(records("startup-peak.jsonl"))  # z2/z3 scenario
        z2 = desk.evaluate_notice("z2")
        self.assertEqual(z2["slots"][0]["status"], "verified_compliant")
        self.assertEqual(z2["slots"][0]["metered_kw"], 63)
        self.assertEqual(z2["slots"][1]["status"], "pending_evidence")
        self.assertEqual(z2["slots"][1]["missing_meters"], ["m1", "m2"])
        self.assertEqual(z2["status"], "pending_evidence")
        self.assertFalse(z2["cross_feeder_netting_allowed"])
        # m3 belongs to F-B/R3 and must never be summed into F-A.
        self.assertNotIn("m3", [m["meter"] for m in z2["slots"][0]["meters"]])

    def test_revised_reading_allows_review_but_issued_breach_report_is_immutable(self):
        recs = records("shift-log.jsonl")
        desk = PeakDesk(inventory())
        desk.ingest_many([r for r in recs if r["at"] <= 42])
        report = desk.issue_report("p1", at=42)
        self.assertEqual(report["status"], "verified_breach")
        self.assertEqual(report["result"]["slots"][0]["metered_kw"], 65)
        old_reading = [r for r in report["readings_used"] if r["meter"] == "m1" and r["start"] == 20][0]
        self.assertEqual((old_reading["rev"], old_reading["kw"]), (1, 37))

        desk.ingest_many([r for r in recs if r["at"] > 42])
        review = desk.review_notice("p1")
        self.assertEqual(review["current"]["slots"][0]["status"], "verified_compliant")
        self.assertEqual(review["current"]["slots"][0]["metered_kw"], 61)
        self.assertEqual(len(review["revised_readings_since_reports"]), 1)
        # The sent report still traces to rev1/37, not rev2/33.
        sent = review["reports"][0]
        self.assertEqual(sent["status"], "verified_breach")
        traced = [r for r in sent["readings_used"] if r["meter"] == "m1" and r["start"] == 20][0]
        self.assertEqual((traced["rev"], traced["kw"]), (1, 37))

    def test_report_timestamp_filters_future_arrivals_after_full_replay(self):
        desk = PeakDesk(inventory())
        desk.ingest_many(records("shift-log.jsonl"))
        report = desk.issue_report("p1", at=42)
        self.assertEqual(report["status"], "verified_breach")
        self.assertEqual(report["result"]["slots"][0]["metered_kw"], 65)

    def test_partial_high_reading_is_warning_but_not_verified_conclusion(self):
        inv = {"feeders": [{"feeder": "F", "normal_kw": 100, "racks": ["R"]}],
               "metering": {"slot_seconds": 10, "meters": {"R": "m"}}, "work": []}
        desk = PeakDesk(inv)
        desk.add_cap(notice="n", feeder="F", start=0, end=10, kw=10)
        desk.add_sample("m", 0, 5, 30, at=5)
        slot = desk.evaluate_notice("n")["slots"][0]
        self.assertEqual(slot["status"], "warning")
        self.assertEqual(slot["missing_meters"], ["m"])  # incomplete coverage

    def test_committed_transcription_is_never_offered_for_recovery_or_resume(self):
        desk = PeakDesk(inventory())
        desk.ingest_many(records("shift-log.jsonl"))
        self.assertTrue(desk.state["jobs"]["index"]["committed"])
        recovery = desk.recovery_plan()
        self.assertNotIn("index", [c["job"] for c in recovery["candidates"]])
        with self.assertRaises(PeakDeskError):
            desk.resume("index", at=60)

    def test_invalid_checkpoint_has_wait_deadline_and_cannot_hide_behind_old_cap_expiry(self):
        desk = PeakDesk(inventory())
        desk.ingest_many(records("shift-log.jsonl"))
        plan = desk.recovery_plan(at=55)
        daily = next(x for x in plan["candidates"] if x["job"] == "daily")
        self.assertEqual(daily["checkpoint_state"], "invalid")
        self.assertTrue(daily["recompute_required"])
        self.assertEqual(daily["wait_deadline"], 71)  # suspended at 21 + max_wait 50
        escalation = next(x for x in plan["infeasible_or_escalate"] if x["job"] == "daily")
        self.assertGreater(escalation["scheduled_start_at"], escalation["wait_deadline"])

    def test_recovery_staggers_evening_after_tight_window_in_startup_scenario(self):
        desk = PeakDesk(inventory())
        desk.ingest_many(records("startup-peak.jsonl"))
        plan = desk.recovery_plan(at=40)
        evening = next(x for x in plan["schedule"] if x["job"] == "evening")
        # Startup peak 32 + both protected live jobs 27 + index running 25 does
        # not fit 70 until z3 ends at 70. Wait from request at 33 is 37 <= 45.
        self.assertEqual(evening["scheduled_start_at"], 70)
        self.assertTrue(evening["within_max_wait"])


class SafetyRuleTests(unittest.TestCase):
    def small_inventory(self):
        return {
            "feeders": [{"feeder": "F1", "normal_kw": 100, "racks": ["R1", "R2"]}],
            "metering": {"slot_seconds": 10, "meters": {"R1": "m1", "R2": "m2"}},
            "work": [
                {"job": "live1", "rack": "R1", "class": "live", "fallback_group": "cap", "power_kw": 10},
                {"job": "live2", "rack": "R2", "class": "live", "fallback_group": "cap", "power_kw": 12},
                {"job": "big", "rack": "R1", "power_kw": 40, "checkpoint_seconds": 2,
                 "startup_kw": 50, "max_wait": 100, "status": "running"},
                {"job": "small", "rack": "R2", "power_kw": 20, "checkpoint_seconds": 1,
                 "startup_kw": 25, "max_wait": 40, "status": "running"},
            ],
        }

    def test_last_real_time_fallback_cannot_be_frozen(self):
        desk = PeakDesk(self.small_inventory())
        with self.assertRaisesRegex(PeakDeskError, "实时兜底|allow_live_failover"):
            desk.freeze("live1", at=1)
        # The other replica is in another rack/failure domain, so confirmed
        # cross-domain failover may pause this one.
        desk.freeze("live1", at=1, allow_live_failover=True)
        # Once live1 is checkpointing, live2 is the last stable fallback and
        # even an explicit override cannot remove the group entirely.
        with self.assertRaisesRegex(PeakDeskError, "fallback_group"):
            desk.freeze("live2", at=1, allow_live_failover=True)

    def test_curtailment_selects_sufficient_offline_work_and_reports_late_shortfall(self):
        desk = PeakDesk(self.small_inventory())
        plan = desk.plan_curtailment(feeder="F1", start=10, end=20, kw=45, at=0)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["selected_jobs"], ["big"])
        action = plan["actions"][0]
        self.assertEqual(action["effective_at"], 2)
        self.assertEqual(action["estimated_saving_kw"], 40)

        late = desk.plan_curtailment(feeder="F1", start=10, end=20, kw=20, at=9)
        self.assertFalse(late["feasible"])
        self.assertGreater(late["maximum_remaining_shortfall_kw"], 0)
        self.assertGreaterEqual(late["requested_effective_start_extension_seconds"], 1)
        self.assertTrue(any("仪表" in x or "检查点" in x for x in late["uncertain_measures"]))

    def test_dispatch_quota_is_blocked_until_meter_proves_freeze(self):
        inv = {
            "feeders": [{"feeder": "F1", "normal_kw": 100, "racks": ["R1"]}],
            "metering": {"slot_seconds": 10, "meters": {"R1": "m1"}},
            "work": [
                {"job": "live", "rack": "R1", "class": "live", "fallback_group": "c", "power_kw": 5},
                {"job": "batch", "rack": "R1", "power_kw": 20, "checkpoint_seconds": 1,
                 "status": "running"},
            ],
        }
        desk = PeakDesk(inv)
        desk.add_cap(notice="n", feeder="F1", start=10, end=30, kw=15, at=1)
        desk.freeze("batch", at=5, command="c1")
        desk.ingest({"at": 6, "kind": "power_receipt", "job": "batch", "command": "c1",
                     "state": "suspended"})

        pre = desk.dispatch_preflight(at=6, power_kw=5)
        self.assertFalse(pre["allowed"])
        self.assertTrue(any("pending_meter_evidence" in x for x in pre["blockers"]))

        desk.add_sample("m1", 10, 20, 5, rev=1, at=21)
        proof = verified_freeze_commands(desk.state)
        self.assertIn("c1", proof["feeder_verified"])
        pre_after = desk.dispatch_preflight(at=21, power_kw=5)
        self.assertTrue(pre_after["allowed"], pre_after["blockers"])

    def test_simulated_advance_generates_meter_that_proves_command(self):
        desk = PeakDesk(self.small_inventory())
        desk.freeze("big", at=0, command="big-freeze")
        result = desk.advance(to=20)
        self.assertTrue(result["generated_samples"])
        self.assertEqual(desk.state["jobs"]["big"]["status"], "suspended")
        proof = verified_freeze_commands(desk.state)
        self.assertIn("big-freeze", proof["feeder_verified"])
        compliance = desk.evaluate_notice(desk.add_cap(
            notice="sim", feeder="F1", start=0, end=20, kw=80, at=0)["notice"])
        self.assertEqual(compliance["status"], "verified_compliant")


class PersistenceTests(unittest.TestCase):
    def test_state_survives_shift_change_and_revised_reading_review(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "desk.json"
            desk = PeakDesk(inventory(), path=path)
            desk.add_cap(notice="x", feeder="F-A", start=1, end=11, kw=1, at=0)
            desk.save()

            reopened = PeakDesk.load(path)
            self.assertIn("x", reopened.state["notices"])
            reopened.add_sample("m1", 1, 11, 0.5, at=11)
            reopened.save()

            again = PeakDesk.load(path)
            self.assertEqual(len(again.state["samples"]), 1)
            self.assertEqual(again.state["clock"], 11)


if __name__ == "__main__":
    unittest.main()
