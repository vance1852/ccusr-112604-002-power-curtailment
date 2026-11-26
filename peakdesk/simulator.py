"""Adapters for the deterministic simulated work processes and IDC meters.

The durable behavior lives in :class:`peakdesk.state.PeakDesk`; this module
gives callers a process-shaped interface matching the operator language
"收尾 / 暂停 / 恢复".
"""
from __future__ import annotations

from .state import PeakDesk


class SimulatedWorkProcess:
    def __init__(self, desk: PeakDesk, job: str):
        self.desk = desk
        self.job = job

    @property
    def state(self) -> dict:
        return self.desk.job(self.job)

    def request_wrap_up(self, at: int | None = None, command: str | None = None) -> dict:
        """请求收尾；到达安全停点后模拟进程提交 committed work_result。"""
        return self.desk.finish(self.job, at=at, command=command)

    finish = request_wrap_up

    def pause(self, at: int | None = None, command: str | None = None,
              allow_live_failover: bool = False) -> dict:
        """请求暂停；命令立即返回，实际降功耗等待 checkpoint/receipt/meter。"""
        return self.desk.freeze(self.job, at=at, command=command,
                                allow_live_failover=allow_live_failover)

    freeze = pause

    def request_restore(self, at: int | None = None) -> dict:
        return self.desk.request_restore(self.job, at=at)

    def resume(self, at: int | None = None, force: bool = False,
               recompute_seconds: int | None = None) -> dict:
        """Guarded resume. Raises DispatchBlocked when power evidence/capacity is insufficient."""
        return self.desk.resume(self.job, at=at, force=force,
                                recompute_seconds=recompute_seconds)

    def advance(self, to: int | None = None, seconds: int | None = None) -> dict:
        return self.desk.advance(to=to, seconds=seconds)


class SimulatedIDC:
    """A small room/feeder simulator: advance time and generate meter samples."""

    def __init__(self, desk: PeakDesk):
        self.desk = desk

    def advance(self, to: int | None = None, seconds: int | None = None,
                generate_meters: bool = True) -> dict:
        return self.desk.advance(to=to, seconds=seconds, generate_meters=generate_meters)

    def process(self, job: str) -> SimulatedWorkProcess:
        return SimulatedWorkProcess(self.desk, job)
