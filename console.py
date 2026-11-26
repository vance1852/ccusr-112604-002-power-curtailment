"""Likely import-name alias for a console module."""
from peakdesk.state import PeakDesk, PeakDeskError, DispatchBlocked, analyze_timeline

SchedulerConsole = PeakDesk
Console = PeakDesk

__all__ = ["PeakDesk", "SchedulerConsole", "Console", "PeakDeskError", "DispatchBlocked", "analyze_timeline"]
