"""Minimal 5-field cron expressions: minute hour day-of-month month day-of-week.

Supports *, lists (1,2), ranges (1-5), steps (*/15, 1-10/2) and the usual
@hourly/@daily/@weekly/@monthly shortcuts. Day of week is 0-7 (0 and 7 are Sunday).
As in classic cron, if both day-of-month and day-of-week are restricted, a day
matches when either one does.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}

_BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_NAMES = ["minute", "hour", "day of month", "month", "day of week"]


class CronError(ValueError):
    pass


def _parse_field(text: str, lo: int, hi: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty value in {name}")
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) == 0:
                raise CronError(f"bad step in {name}: {step_s!r}")
            step = int(step_s)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise CronError(f"bad range in {name}: {part!r}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
            if step != 1:  # "5/10" means 5-hi/10
                end = hi
        else:
            raise CronError(f"bad value in {name}: {part!r}")
        if start < lo or end > hi or start > end:
            raise CronError(f"{name} out of range {lo}-{hi}: {part!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    dom_star: bool
    dow_star: bool

    @classmethod
    def parse(cls, expr: str) -> "Cron":
        expr = ALIASES.get(expr.strip().lower(), expr.strip())
        fields = expr.split()
        if len(fields) != 5:
            raise CronError("expected 5 fields: minute hour day month weekday")
        parsed = [_parse_field(f, lo, hi, n) for f, (lo, hi), n in zip(fields, _BOUNDS, _NAMES)]
        weekdays = frozenset(0 if d == 7 else d for d in parsed[4])
        return cls(parsed[0], parsed[1], parsed[2], parsed[3], weekdays,
                   fields[2] == "*", fields[4] == "*")

    def _day_matches(self, d: datetime) -> bool:
        if d.month not in self.months:
            return False
        dom = d.day in self.days
        dow = (d.weekday() + 1) % 7 in self.weekdays  # Python: Monday=0
        if self.dom_star and self.dow_star:
            return True
        if self.dom_star:
            return dow
        if self.dow_star:
            return dom
        return dom or dow

    def next_after(self, after: datetime) -> datetime | None:
        """First matching minute strictly after `after` (naive or aware), within ~5 years."""
        start = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
        day = start.replace(hour=0, minute=0)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        for _ in range(366 * 5):
            if self._day_matches(day):
                for h in hours:
                    for m in minutes:
                        cand = day.replace(hour=h, minute=m)
                        if cand >= start:
                            return cand
            day = day + timedelta(days=1)
        return None


def validate(expr: str) -> str | None:
    """Return an error message, or None if the expression is valid."""
    try:
        Cron.parse(expr)
    except CronError as e:
        return str(e)
    return None
