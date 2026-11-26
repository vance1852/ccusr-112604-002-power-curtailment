"""Small time, numeric and collection helpers."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from typing import Iterable, Sequence


def number(value, name: str | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name or '数值'}必须是数字")
    return float(value)


def integer(value, name: str | None = None) -> int:
    if isinstance(value, bool) or type(value) is not int:
        raise ValueError(f"{name or '时间'}必须是整数秒")
    return value


def overlap(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def notice_slots(start: int, end: int, slot_seconds: int) -> list[tuple[int, int]]:
    """Slots are counted from each notice start; the final slot may be short."""
    if end <= start:
        return []
    if slot_seconds <= 0:
        raise ValueError("slot_seconds 必须为正数")
    out: list[tuple[int, int]] = []
    cursor = start
    while cursor < end:
        nxt = min(end, cursor + slot_seconds)
        out.append((cursor, nxt))
        cursor = nxt
    return out


def global_slots_between(start: int, end: int, slot_seconds: int) -> list[tuple[int, int]]:
    first = (start // slot_seconds) * slot_seconds
    out = []
    cur = first
    while cur < end:
        nxt = cur + slot_seconds
        s, e = max(cur, start), min(nxt, end)
        if s < e:
            out.append((s, e))
        cur = nxt
    return out


def weighted_average(points: Sequence[tuple[float, float]], start: float, end: float) -> float | None:
    """Average a right-continuous step function over [start, end).

    ``points`` are ``(time, value)`` change events sorted by time.  Values are
    in kW and times in exercise seconds.
    """
    if end <= start:
        return None
    if not points:
        return None
    times = [p[0] for p in points]
    idx = bisect_right(times, start) - 1
    if idx < 0:
        # No known value at start.  Intervals before the first point are unknown.
        first_t, first_v = points[0]
        if first_t >= end:
            return None
        total = first_v * (end - first_t)
        known = end - first_t
        pos = first_t
        idx = 0
    else:
        total = 0.0
        known = 0.0
        pos = start
    value = points[max(0, idx)][1]
    i = max(0, idx) + (1 if idx >= 0 else 0)
    while i < len(points) and points[i][0] < end:
        t, new_value = points[i]
        if t > pos:
            total += value * (t - pos)
            known += t - pos
            pos = t
        value = new_value
        i += 1
    if pos < end:
        total += value * (end - pos)
        known += end - pos
    if known + 1e-9 < end - start:
        return None
    return total / (end - start)


def segment_max(points: Sequence[tuple[float, float]], start: float, end: float) -> float | None:
    if end <= start or not points:
        return None
    vals = []
    idx = bisect_right([p[0] for p in points], start) - 1
    if idx >= 0:
        vals.append(points[idx][1])
    for t, v in points:
        if start < t < end:
            vals.append(v)
    return max(vals) if vals else None


def deep_copy_json(value):
    import copy
    return copy.deepcopy(value)


def group_by(items: Iterable[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        out[item[key]].append(item)
    return dict(out)


def kw_text(value: float | int | None) -> str:
    if value is None:
        return "待补证"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value))} kW"
    return f"{value:.2f} kW"
