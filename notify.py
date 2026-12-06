"""Phone notifications through ntfy (https://ntfy.sh, or a server of your own).

You install the ntfy app, subscribe to a topic, and enter the topic's address
in the web page (Notifications). The server then posts short messages there:
a session finished, a charger went offline or reported a fault, or the car
isn't charging although the low rate (or the end of a pause) says it should.

The topic name works like a password: anyone who knows it can read the
messages, so the page offers a long random one. The messages say how much
energy a session took and when a charger went offline, nothing more.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from urllib.parse import urlsplit, urlunsplit

import aiohttp

log = logging.getLogger("ocpp-server")

KEY = "notify"                 # settings key in the database
EVENTS = ("finished", "offline", "fault", "no_charge")
NO_CHARGE_AFTER_S = 600.0      # after a pause ends: how long the car may take to start drawing
OFFLINE_AFTER_S = 100.0        # after the charger was last heard from: "offline" unless it's back
REMINDER_LATE_S = 300.0        # a reminder missed by more (e.g. the Pi was off) is skipped
MAX_REMINDERS = 12
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class Reminder:
    """"Plug the car in": sent at first, then every few minutes until last, on evenings
    when no car is plugged in. Snoozed through the day before snooze_until (local date)."""
    on: bool = False
    first: str = "22:00"
    every: int = 30                 # minutes between reminders; 0 = only once
    last: str = "23:30"
    snooze_until: str = ""          # "YYYY-MM-DD": no reminders on evenings before this day

    @classmethod
    def from_dict(cls, d) -> "Reminder":
        if d is None:
            return cls()
        if not isinstance(d, dict):
            raise ValueError("reminder must be an object")
        on, first, last = d.get("on", False), d.get("first", "22:00"), d.get("last", d.get("first", "22:00"))
        every, snooze = d.get("every", 30), d.get("snooze_until", "") or ""
        if not isinstance(on, bool):
            raise ValueError("reminder.on must be true or false")
        if not all(isinstance(x, str) and HHMM.match(x) for x in (first, last)):
            raise ValueError("reminder.first and reminder.last must be times like 22:00")
        if isinstance(every, bool) or every not in (0, 10, 15, 20, 30, 45, 60, 90, 120):
            raise ValueError("reminder.every must be 0, 10, 15, 20, 30, 45, 60, 90 or 120 (minutes)")
        if snooze:
            try:
                date.fromisoformat(snooze)
            except (TypeError, ValueError):
                raise ValueError("reminder.snooze_until must be a date like 2026-12-24") from None
        return cls(on, first, every, last, snooze)

    def to_dict(self) -> dict:
        return {"on": self.on, "first": self.first, "every": self.every, "last": self.last,
                "snooze_until": self.snooze_until}

    def times(self, evening: date) -> list[datetime]:
        """The local times of one evening's reminders. A last time before the first one
        is after midnight (22:00 to 00:30)."""
        at = lambda d, hhmm: datetime.combine(d, dtime(*map(int, hhmm.split(":"))))
        start, end = at(evening, self.first), at(evening, self.last)
        if end < start:
            end += timedelta(days=1)
        out = [start]
        while self.every and len(out) < MAX_REMINDERS and out[-1] + timedelta(minutes=self.every) <= end:
            out.append(out[-1] + timedelta(minutes=self.every))
        return out

    def snoozed(self, evening: date) -> bool:
        return bool(self.snooze_until) and evening < date.fromisoformat(self.snooze_until)


def _url(value, name, required=False) -> str:
    value = (value or "").strip() if isinstance(value, str) or value is None else None
    if value is None:
        raise ValueError(f"{name} must be text")
    if not value:
        if required:
            raise ValueError(f"{name} is empty")
        return ""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or len(value) > 300:
        raise ValueError(f"{name} must be an http:// or https:// address")
    return value


def split_topic(url: str) -> tuple[str, str]:
    """https://ntfy.sh/my-topic -> ("https://ntfy.sh", "my-topic")"""
    parts = urlsplit(url)
    path, _, topic = parts.path.rstrip("/").rpartition("/")
    if not topic:
        raise ValueError("the ntfy address must end in a topic name, like https://ntfy.sh/my-topic")
    return urlunsplit(parts._replace(path=path, query="", fragment="")), topic


@dataclass
class NotifySettings:
    url: str = ""                                   # the ntfy topic address
    events: tuple[str, ...] = EVENTS                # which messages to send
    healthcheck_url: str = ""                       # uptime monitor (if not in HEALTHCHECK_URL)
    reminder: Reminder = field(default_factory=Reminder)   # "plug the car in"

    @classmethod
    def from_dict(cls, d: dict) -> "NotifySettings":
        if not isinstance(d, dict):
            raise ValueError("expected a JSON object")
        url = _url(d.get("url"), "url")
        if url:
            split_topic(url)
        events = d.get("events", list(EVENTS))
        if not isinstance(events, list) or any(e not in EVENTS for e in events):
            raise ValueError(f"events must be a list of: {', '.join(EVENTS)}")
        return cls(url, tuple(e for e in EVENTS if e in events), _url(d.get("healthcheck_url"), "healthcheck_url"),
                   Reminder.from_dict(d.get("reminder")))

    @classmethod
    def load(cls, raw: str | None) -> "NotifySettings":
        try:
            return cls.from_dict(json.loads(raw)) if raw else cls()
        except (ValueError, TypeError):
            return cls()

    def to_dict(self) -> dict:
        return {"url": self.url, "events": list(self.events), "healthcheck_url": self.healthcheck_url,
                "reminder": self.reminder.to_dict()}

    def dumps(self) -> str:
        return json.dumps(self.to_dict())


# -- the messages ---------------------------------------------------------------
TEXT = {
    "cs": {
        "finished": ("Nabíjení skončilo", "{cid}: {kwh} kWh za {dur}{cost}."),
        "full": ("Auto je nabité", "{cid}: auto od {time} nebere proud, nejspíš je plné ({kwh} kWh za {dur}). Můžete ho odpojit."),
        "goal": ("Cíl nabíjení splněn", "{cid}: přidáno {kwh} kWh, nabíjení je pozastavené."),
        "offline": ("Nabíječka je offline", "{cid} se naposledy ozvala v {time} a od té doby se nepřipojila."),
        "online": ("Nabíječka je zpět", "{cid} je znovu připojená (pryč {dur})."),
        "fault": ("Porucha nabíječky", "{cid} hlásí {status}: {error}."),
        "no_charge": ("Auto nenabíjí", "{cid}: {why}, ale auto ani po {mins} minutách nenabíjí (stav {status})."),
        "no_charge_start": ("Auto nenabíjí", "{cid}: nabíjení se nepodařilo znovu spustit. Auto odpojte a znovu připojte."),
        "why_tariff": "začal nízký tarif",
        "why_pause": "pauza skončila",
        "test": ("Zkouška", "Upozornění z nabíječky fungují."),
        "plug": ("Zapojte auto", "Auto není připojené k nabíječce{cid}.{low}"),
        "plug_low": " Nízký tarif začíná v {time}.",
        "plug_low_now": " Teď běží nízký tarif.",
    },
    "en": {
        "finished": ("Charging finished", "{cid}: {kwh} kWh in {dur}{cost}."),
        "full": ("Car charged", "{cid}: the car hasn't taken power since {time}, so it's most likely full ({kwh} kWh in {dur}). You can unplug it."),
        "goal": ("Charging goal reached", "{cid}: {kwh} kWh added, charging is paused."),
        "offline": ("Charger offline", "{cid} was last heard from at {time} and hasn't come back."),
        "online": ("Charger back", "{cid} is connected again (away {dur})."),
        "fault": ("Charger fault", "{cid} reports {status}: {error}."),
        "no_charge": ("Car not charging", "{cid}: {why}, but the car still isn't charging after {mins} minutes (status {status})."),
        "no_charge_start": ("Car not charging", "{cid}: couldn't start charging again. Unplug the car and plug it in."),
        "why_tariff": "the low rate began",
        "why_pause": "the pause ended",
        "test": ("Test", "Charger notifications work."),
        "plug": ("Plug the car in", "The car isn't plugged in to the charger{cid}.{low}"),
        "plug_low": " The low rate starts at {time}.",
        "plug_low_now": " The low rate is on now.",
    },
}
TAGS = {"finished": ["white_check_mark"], "full": ["battery"], "goal": ["white_check_mark"], "offline": ["warning"], "online": ["electric_plug"],
        "fault": ["rotating_light"], "no_charge": ["warning"], "no_charge_start": ["warning"], "test": ["bell"],
        "plug": ["electric_plug"]}
PRIORITY = {"offline": 4, "fault": 4, "no_charge": 4, "no_charge_start": 4}
EVENT_OF = {"online": "offline", "no_charge_start": "no_charge", "goal": "finished", "full": "finished"}   # sent when that event is on


def number(value: float, lang: str, digits: int = 1) -> str:
    text = f"{value:.{digits}f}"
    return text.replace(".", ",") if lang == "cs" else text


def duration(seconds: float) -> str:
    minutes = max(0, round(seconds / 60))
    h, m = divmod(minutes, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def clock(at: datetime) -> str:
    return at.astimezone().strftime("%H:%M")


class Notifier:
    """Sends the messages. Never raises from event(): a notification that fails
    is logged, and charging goes on as if nothing happened."""

    def __init__(self, lang: str = "cs"):
        self.lang = lang if lang in TEXT else "en"
        self.settings = NotifySettings()
        self.sent: list[dict] = []          # the last few, for the tests and the log
        self.last_error: str | None = None

    def wants(self, kind: str) -> bool:
        if kind == "plug":
            return bool(self.settings.url) and self.settings.reminder.on
        return bool(self.settings.url) and EVENT_OF.get(kind, kind) in self.settings.events

    def text(self, kind: str, **values) -> tuple[str, str]:
        title, body = TEXT[self.lang][kind]
        return title, body.format(**values)

    async def event(self, kind: str, **values) -> None:
        if not self.wants(kind):
            return
        title, body = self.text(kind, **values)
        try:
            await self.send(self.settings.url, title, body, kind)
        except Exception as e:
            self.last_error = str(e) or type(e).__name__
            log.warning("could not send the %r notification: %s", kind, self.last_error)

    async def send(self, url: str, title: str, body: str, kind: str = "test") -> None:
        """Post one message; raises on failure (the test button shows why)."""
        server, topic = split_topic(url)
        payload = {"topic": topic, "title": title, "message": body,
                   "tags": TAGS.get(kind, []), "priority": PRIORITY.get(kind, 3)}
        self.sent = (self.sent + [payload])[-20:]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            # JSON to the server's root: titles in UTF-8 (Czech) need no header encoding.
            async with session.post(server + "/", json=payload) as r:
                if r.status >= 400:
                    raise RuntimeError(f"the ntfy server answered {r.status} {(await r.text())[:120].strip()}")
        self.last_error = None
        log.info("notification sent: %s – %s", title, body)

    async def test(self, url: str) -> None:
        title, body = self.text("test")
        await self.send(url, title, body, "test")
