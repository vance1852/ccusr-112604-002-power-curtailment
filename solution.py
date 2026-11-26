"""Speculative conventional module name; re-exports the supported API."""
from peakdesk import *  # noqa: F401,F403
from peakdesk import (
    PeakDesk, Scheduler, SchedulerConsole, PeakScheduler, OperationsDesk,
    PeakDeskError, DispatchBlocked, analyze_timeline, evaluate_notice,
    plan_curtailment, recovery_plan, dispatch_preflight, command_effects,
)

__all__ = [
    "PeakDesk", "Scheduler", "SchedulerConsole", "PeakScheduler", "OperationsDesk",
    "PeakDeskError", "DispatchBlocked", "analyze_timeline", "evaluate_notice",
    "plan_curtailment", "recovery_plan", "dispatch_preflight", "command_effects",
]
