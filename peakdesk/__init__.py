"""Peak-shaving operations desk: local state, planning, metering and recovery."""

from .state import PeakDesk, PeakDeskError, DispatchBlocked, analyze_timeline
from .analytics import (
    evaluate_notice,
    plan_curtailment,
    recovery_plan,
    dispatch_preflight,
    command_effects,
    checkpoint_summary,
    latest_samples,
    verified_freeze_commands,
)

SchedulerConsole = PeakDesk
Scheduler = PeakDesk
PeakScheduler = PeakDesk
OperationsDesk = PeakDesk

__all__ = [
    "PeakDesk",
    "SchedulerConsole",
    "Scheduler",
    "PeakScheduler",
    "OperationsDesk",
    "PeakDeskError",
    "DispatchBlocked",
    "analyze_timeline",
    "evaluate_notice",
    "plan_curtailment",
    "recovery_plan",
    "dispatch_preflight",
    "command_effects",
    "checkpoint_summary",
    "latest_samples",
    "verified_freeze_commands",
]
__version__ = "1.0.0"
