"""A two-rate electricity tariff: cheap hours (low rate) and the rest (high rate).

The cheap hours are windows in the Pi's local time, such as 22:00-06:00 and
13:00-15:00 for a Czech two-rate tariff, each on chosen weekdays (every day
unless it says otherwise). A window whose end is not after its start runs past
midnight and belongs to the day it starts on: 22:00-06:00 on Friday ends on
Saturday morning. The same start and end is a whole day (24 hours from the start). With `auto` on, the server holds charging off in the expensive
hours (see Charger.apply_tariff).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

KEY = "tariff"            # settings key in the database
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
EVERY_DAY = (0, 1, 2, 3, 4, 5, 6)   # Monday = 0, as datetime.weekday()
MAX_WINDOWS = 14
DAY = 24 * 60


def _minutes(text) -> int:
    m = _HHMM.match(str(text).strip()) if isinstance(text, str) else None
    if not m:
        raise ValueError(f"{text!r} is not a time like 22:00")
    return int(m[1]) * 60 + int(m[2])


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _days(value) -> tuple[int, ...]:
    if value is None:
        return EVERY_DAY
    if not isinstance(value, list) or not value or \
            any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in value):
        raise ValueError("days must be a non-empty list of weekdays, 0 (Monday) to 6 (Sunday)")
    return tuple(sorted(set(value)))


def _price(value, name) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1000:
        raise ValueError(f"{name} must be a number from 0 to 1000, or empty")
    return float(value)


@dataclass
class Tariff:
    # (start, end, days): minutes after midnight, and the weekdays it starts on (Monday = 0)
    windows: list[tuple[int, int, tuple[int, ...]]] = field(default_factory=list)
    price_low: float | None = None      # per kWh in the cheap hours
    price_high: float | None = None     # per kWh in the other hours
    currency: str = "Kč"
    auto: bool = False                  # charge only in the cheap hours

    # -- reading and writing ----------------------------------------------------
    @classmethod
    def from_dict(cls, d: dict) -> "Tariff":
        """From the API or the database; raises ValueError with a readable reason."""
        if not isinstance(d, dict):
            raise ValueError("expected a JSON object")
        raw = d.get("windows") or []
        if not isinstance(raw, list) or len(raw) > MAX_WINDOWS:
            raise ValueError(f"windows must be a list of at most {MAX_WINDOWS} {{start, end, days}}")
        windows = []
        for w in raw:
            if not isinstance(w, dict):
                raise ValueError("each window needs a start and an end, like 22:00 and 06:00")
            start, end = _minutes(w.get("start")), _minutes(w.get("end"))
            windows.append((start, end, _days(w.get("days"))))
        auto = d.get("auto", False)
        if not isinstance(auto, bool):
            raise ValueError("auto must be true or false")
        if auto and not windows:
            raise ValueError("charging only in cheap hours needs at least one cheap window")
        currency = d.get("currency") or "Kč"
        if not isinstance(currency, str) or len(currency.strip()) > 8:
            raise ValueError("currency must be a short text such as Kč")
        t = cls(sorted(windows), _price(d.get("price_low"), "price_low"),
                _price(d.get("price_high"), "price_high"), currency.strip() or "Kč", auto)
        if t.cheap_minutes() >= DAY:
            raise ValueError("the cheap windows cover the whole week")
        return t

    @classmethod
    def load(cls, raw: str | None) -> "Tariff":
        """From the database. Something unreadable there means no tariff, never a crash."""
        try:
            return cls.from_dict(json.loads(raw)) if raw else cls()
        except (ValueError, TypeError):
            return cls()

    def to_dict(self) -> dict:
        return {"windows": [{"start": _hhmm(a), "end": _hhmm(b), "days": list(days)} for a, b, days in self.windows],
                "price_low": self.price_low, "price_high": self.price_high,
                "currency": self.currency, "auto": self.auto}

    def dumps(self) -> str:
        return json.dumps(self.to_dict())

    @property
    def configured(self) -> bool:
        return bool(self.windows)

    def cheap_minutes(self) -> float:
        """How much of an average day is cheap (overlapping windows counted once)."""
        week = [False] * (7 * DAY)
        for a, b, days in self.windows:
            length = (b - a) % DAY or DAY
            for d in days:
                first = d * DAY + a
                for m in range(first, first + length):
                    week[m % (7 * DAY)] = True
        return sum(week) / 7

    # -- time ---------------------------------------------------------------------
    def cheap_spans(self, start: datetime, hours: float = 48) -> list[tuple[datetime, datetime]]:
        """The cheap periods that overlap [start, start + hours], merged, in UTC.
        Built per local date, so a change to or from summer time is followed."""
        end = start + timedelta(hours=hours)
        local_day = start.astimezone().date()
        spans = []
        for d in range(-1, int(hours // 24) + 2):
            day = local_day + timedelta(days=d)
            for a, b, days in self.windows:
                if day.weekday() not in days:
                    continue
                s = _local(day, a)
                e = _local(day if b > a else day + timedelta(days=1), b)
                if e > start and s < end:
                    spans.append((max(s, start), min(e, end)))
        spans.sort()
        merged: list[tuple[datetime, datetime]] = []
        for s, e in spans:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    def now(self, at: datetime | None = None) -> dict | None:
        """{"cheap": bool, "since": datetime, "until": datetime}: the period `at` is in.
        None without cheap windows."""
        if not self.configured:
            return None
        at = at or datetime.now(timezone.utc)
        spans = self.cheap_spans(at - timedelta(hours=25), hours=50)
        for s, e in spans:
            if s <= at < e:
                return {"cheap": True, "since": s, "until": e}
        before = [e for s, e in spans if e <= at]
        after = [s for s, e in spans if s > at]
        return {"cheap": False, "since": before[-1] if before else at, "until": after[0] if after else at}

    def is_cheap(self, at: datetime | None = None) -> bool:
        period = self.now(at)
        return bool(period and period["cheap"])

    def cost(self, wh_low: float | None, wh_high: float | None) -> float | None:
        """The price of the energy, or None if a price it needs isn't set."""
        total = 0.0
        for wh, price in ((wh_low, self.price_low), (wh_high, self.price_high)):
            if wh:
                if price is None:
                    return None
                total += wh / 1000 * price
        return round(total, 2)


def _local(day: date, minutes: int) -> datetime:
    """That local wall-clock time on that day, as UTC."""
    naive = datetime.combine(day, time(minutes // 60, minutes % 60))
    return naive.astimezone().astimezone(timezone.utc)
