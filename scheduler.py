"""Compatibility import path for callers expecting ``import scheduler``."""
from peakdesk.core import *  # noqa: F401,F403
from peakdesk.state import PeakDesk, PeakDeskError, DispatchBlocked, analyze_timeline
from peakdesk.analytics import *  # noqa: F401,F403
import peakdesk.analytics as _analytics

Scheduler = PeakDesk
SchedulerConsole = PeakDesk
PeakScheduler = PeakDesk
OperationsDesk = PeakDesk
build_schedule = _analytics.recovery_plan
evaluate_compliance = _analytics.evaluate_notice
plan_peak_shaving = _analytics.plan_curtailment

__all__ = [
    "PeakDesk", "Scheduler", "SchedulerConsole", "PeakDeskError", "DispatchBlocked",
    "analyze_timeline", "evaluate_compliance", "build_schedule", "plan_peak_shaving",
]
