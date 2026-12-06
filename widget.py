"""What a phone home-screen widget shows: GET /api/widget, without the login.

Only the charger's state and live values, with the texts ready to show (a widget script
stays simple). Nothing private: no names, cards, notification addresses or settings.
"""
from __future__ import annotations

from datetime import datetime, timezone

EFF = 0.9            # as in the page: of the energy from the wall, this much reaches the battery
IDLE_AFTER_S = 180   # as in the page: this long at ~0 W while "Charging" = the car takes no power

TEXT = {
    "cs": {
        "offline": ("Nabíječka je offline", "Naposledy {time}"),
        "charging": "Nabíjí {kw}",
        "charging_bare": "Nabíjí",
        "full": ("Nejspíš nabito", "Auto si nebere proud od {time}"),
        "tariff": ("Čeká na nízký tarif", "Začne v {time}"),
        "goal": ("Cíl splněn", "Nabíjení je pozastavené"),
        "paused_until": ("Pozastaveno", "Do {time}"),
        "paused": ("Pozastaveno", "Dokud ho neobnovíte"),
        "held": ("Nabíječka nedává proud", ""),
        "preparing": ("Zapojeno", "Čeká na spuštění"),
        "stopped_goal": ("Zastaveno před cílem", "Auto je zapojené"),
        "done": ("Hotovo", "Můžete odpojit"),
        "ready": ("Připraveno", "Auto není zapojené"),
        "fault": ("Porucha nabíječky", ""),
        "unavailable": ("Nedostupná", ""),
        "unknown": ("Čeká na stav", ""),
        "added": "nabito {kwh}",
        "goal_pct": "cíl {to} %",
        "goal_kwh": "cíl +{kwh}",
    },
    "en": {
        "offline": ("Charger offline", "Last heard {time}"),
        "charging": "Charging at {kw}",
        "charging_bare": "Charging",
        "full": ("Most likely charged", "The car hasn't taken power since {time}"),
        "tariff": ("Waiting for the low rate", "Starts at {time}"),
        "goal": ("Goal reached", "Charging is paused"),
        "paused_until": ("Paused", "Until {time}"),
        "paused": ("Paused", "Until you resume"),
        "held": ("Held back by the charger", ""),
        "preparing": ("Plugged in", "Waiting for a start"),
        "stopped_goal": ("Stopped before the goal", "The car is plugged in"),
        "done": ("Done", "You can unplug"),
        "ready": ("Ready", "No car plugged in"),
        "fault": ("Charger fault", ""),
        "unavailable": ("Unavailable", ""),
        "unknown": ("Waiting for the status", ""),
        "added": "{kwh} added",
        "goal_pct": "goal {to} %",
        "goal_kwh": "goal +{kwh}",
    },
}


def _num(x: float, lang: str, digits: int) -> str:
    text = f"{x:.{digits}f}"
    return text.replace(".", ",") if lang == "cs" else text


def _clock(iso: str | None) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%H:%M") if iso else ""
    except ValueError:
        return ""


def _top(values: dict | None) -> tuple[float | None, int]:
    """The largest reading and how many phases are in use (above 0)."""
    nums = [v for v in (values or {}).values() if isinstance(v, (int, float))]
    return (max(nums), sum(1 for v in nums if v > 0)) if nums else (None, 0)


def widget_state(c: dict, display: dict, lang: str = "cs", now: datetime | None = None) -> dict:
    """c: the charger as Charger.to_dict() gives it."""
    T = TEXT.get(lang, TEXT["en"])
    now = now or datetime.now(timezone.utc)
    k = next((x for x in c["connectors"] if x.get("session")), c["connectors"][0] if c["connectors"] else {})
    m, s = k.get("meter") or {}, k.get("session")
    status = k.get("status", "Unknown")
    paused = c.get("limit_a") == 0
    goal = c.get("goal")
    kwh = lambda wh: _num(wh / 1000, lang, 1 if wh >= 10_000 else 2) + " kWh"
    kw = lambda w: _num(w / 1000, lang, 1) + " kW"

    idle_since = k.get("idle_since")
    idle = bool(s and idle_since and (status == "SuspendedEV" or
                (now - datetime.fromisoformat(idle_since)).total_seconds() >= IDLE_AFTER_S))

    def pause_text():
        if c.get("pause_reason") == "goal":
            return "ok", T["goal"]
        if c.get("pause_reason") == "tariff" and c.get("pause_until"):
            h, sub = T["tariff"]
            return "idle", (h, sub.format(time=_clock(c["pause_until"])))
        if c.get("pause_until"):
            h, sub = T["paused_until"]
            return "warn", (h, sub.format(time=_clock(c["pause_until"])))
        return "warn", T["paused"]

    if not c.get("online"):
        tone, (head, sub) = "bad", T["offline"]
        sub = sub.format(time=_clock(c.get("last_seen")))
    elif status == "Charging" and not idle:
        # no reading yet (just after a restart): no "0,0 kW"
        tone, head, sub = "run", T["charging"].format(kw=kw(m["power_w"])) if m.get("power_w") else T["charging_bare"], ""
    elif idle:
        tone, (head, sub) = "ok", T["full"]
        sub = sub.format(time=_clock(idle_since))
    elif status in ("SuspendedEVSE", "Finishing", "Preparing") and paused:
        tone, (head, sub) = pause_text()
    elif status == "SuspendedEVSE":
        tone, (head, sub) = "warn", T["held"]
    elif status == "Preparing":
        tone, (head, sub) = "ok", T["preparing"]
    elif status == "Finishing":
        tone, (head, sub) = ("warn", T["stopped_goal"]) if goal and not goal.get("reached") else ("ok", T["done"])
    elif status == "Available":
        tone, (head, sub) = "idle", T["ready"]
        if paused and c.get("pause_reason") == "tariff" and c.get("pause_until"):
            sub = T["tariff"][1].format(time=_clock(c["pause_until"]))
    elif status == "Faulted":
        tone, (head, sub) = "bad", T["fault"]
    elif status == "Unavailable":
        tone, (head, sub) = "bad", T["unavailable"]
    else:
        tone, (head, sub) = "idle", T["unknown"]

    live = bool(c.get("online") and s)
    amps, phases = _top(m.get("current_a")) if live else (None, 0)
    volts, _ = _top(m.get("voltage_v")) if live else (None, 0)
    power = m.get("power_w") if live else None
    parts = [kw(power) if power is not None else None,
             (f"{phases}× " if phases > 1 else "") + _num(amps, lang, 1) + " A" if amps is not None else None,
             _num(volts, lang, 0) + " V" if volts is not None else None]

    out = {
        "ok": True,
        "online": bool(c.get("online")),
        "status": status,
        "tone": tone,                         # run, ok, idle, warn, bad: for a colour
        "head": head,
        "sub": sub,
        "live": " · ".join(p for p in parts if p),
        "power_w": power,
        "current_a": amps,
        "phases": phases,
        "voltage_v": volts,
        "session_wh": s.get("energy_wh") if s else None,
        "session": T["added"].format(kwh=kwh(s["energy_wh"])) if s and s.get("energy_wh") is not None else "",
        "goal": None,
        "updated": m.get("updated") or c.get("last_seen"),
        "time": now.astimezone().strftime("%H:%M"),
    }
    if goal:
        cap, meta = display.get("battery_kwh"), goal.get("meta") or {}
        pct = min(100.0, goal["done_wh"] / goal["add_wh"] * 100) if goal.get("add_wh") else 100.0
        level = None
        if meta.get("from_pct") is not None and cap:
            level = min(100.0, meta["from_pct"] + goal["done_wh"] * EFF / 1000 / cap * 100)
        out["goal"] = {
            "progress_pct": round(pct),                       # of the goal, 0-100
            "battery_pct": round(level) if level is not None else None,
            "to_pct": meta.get("to_pct"),
            "reached": bool(goal.get("reached")),
            "text": (f"≈ {round(level)} % · " + T["goal_pct"].format(to=meta["to_pct"])) if level is not None and meta.get("to_pct") is not None
                    else T["goal_kwh"].format(kwh=kwh(goal["add_wh"])) + f" · {round(pct)} %",
        }
    return out


# -- Android: Data Widget (name.xoid.datawidget, free) ------------------------------------
# It fetches a JSON layout: rows of cells (text, weight out of 12, color, size, icon, bold,
# align), "h-separator" rows, buttons shown when tapped, and its own refresh interval.
# Format: https://github.com/pa-pe/DataWidget#json-schema-documentation
TONE_HEX = {"run": "#1E9E7E", "ok": "#1E9E7E", "idle": "#8A8A8A", "warn": "#E08A00", "bad": "#E5483D"}
MUTED_HEX = "#8A8A8A"


def _icon(w: dict) -> str:
    """A Material icon from those the app is documented to include."""
    if not w["online"] or w["status"] == "Faulted":
        return "error"
    if w["head"] in (TEXT["cs"]["full"][0], TEXT["en"]["full"][0]):
        return "battery_full"
    return {"run": "bolt", "warn": "pause", "bad": "warning"}.get(w["tone"]) or \
        ("schedule" if w["sub"] and w["tone"] == "idle" and w["status"] != "Available" else
         "check" if w["status"] == "Finishing" else "power" if w["status"] != "Available" else "home")


def data_widget(w: dict, page_url: str, lang: str = "cs") -> dict:
    """w: widget_state(). The layout for Data Widget."""
    color = TONE_HEX.get(w["tone"], MUTED_HEX)
    rows = [
        {"cols": [{"text": "Nabíječka" if lang == "cs" else "Charger", "weight": "8", "color": MUTED_HEX, "size": "-1"},
                  {"text": w["time"], "weight": "4", "align": "right", "color": MUTED_HEX, "size": "-1"}]},
        {"cols": [{"text": w["head"], "weight": "12", "bold": True, "size": "+4", "color": color, "icon": _icon(w)}]},
    ]
    if w["sub"]:
        rows.append({"cols": [{"text": w["sub"], "weight": "12", "color": MUTED_HEX}]})
    live = [x for x in w["live"].split(" · ") if x] if w["live"] else []
    if live:
        rows.append({"type": "h-separator", "color": "#666666"})
        cols = []
        for i, part in enumerate(live):
            if i:
                cols.append({"type": "v-separator", "color": "#666666"})
            cols.append({"text": part, "weight": str(12 // len(live)), "align": "center", "bold": True, "size": "+1"})
        rows.append({"cols": cols})
    info = [x for x in (w["session"], (w["goal"] or {}).get("text")) if x]
    if info:
        rows.append({"cols": [{"text": " · ".join(info), "weight": "12", "color": MUTED_HEX, "size": "-1"}]})
    return {
        # while charging the numbers change: every 30 s; otherwise every 2 minutes
        "update_interval_sec": 30 if live else 120,
        "buttons": [{"text": "Otevřít nabíječku" if lang == "cs" else "Open the charger", "url": page_url, "color": "#1E9E7E"}],
        "rows": rows,
    }
