---
target: static/index.html
p3_count: 5
url: "http://127.0.0.1:18181/"
pr: 
title: "Charger"
total_score: 24
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 8
p2_count: 14
heuristics: [{"n":1,"score":3},{"n":2,"score":2},{"n":3,"score":2},{"n":4,"score":3},{"n":5,"score":3},{"n":6,"score":3},{"n":7,"score":2},{"n":8,"score":2},{"n":9,"score":2},{"n":10,"score":2}]
target_identity: "file:/home/honza/pi-ocpp/static/index.html"
target_fingerprint: "sha256:c49302c880e41c10f529ace9b4d6145057fe45712d5e34684e6299df506a14f8"
target_path: /home/honza/pi-ocpp/static/index.html
timestamp: 2026-12-05T13-46-17Z
slug: static-index-html
---
Method: dual-agent (A: design review · B: detector)

## Design Health Score

| # | Heuristic | Score | Key Issue |
|---|-----------|-------|-----------|
| 1 | Visibility of System Status | 3 | Data stays at full colour when the Pi can't be reached; the pause state is below the fold (F2, F5, F11 -> 4) |
| 2 | Match System / Real World | 2 | Raw OCPP and env var names: SuspendedEVSE, OCPP_CHARGER_PASSWORD, "10 / 10 / 10 A" (F6, F7, F12 -> 3) |
| 3 | User Control and Freedom | 2 | No Resume after Pause; the config filter throws away edits (F4, F15 -> 3) |
| 4 | Consistency and Standards | 3 | Enable and Disable always both shown; the disabled Start is the loudest button (F8, F9, F10 -> 4) |
| 5 | Error Prevention | 3 | "Remove limit" (full power) and Stop take one tap, no confirm (F13, F14 -> 4) |
| 6 | Recognition Rather Than Recall | 3 | You have to remember your limit from before the pause; "see README" (F4, F7 -> 4) |
| 7 | Flexibility and Efficiency | 2 | Slider only, no presets; the 3 s refresh wipes keyboard focus (F3, F17 -> 3) |
| 8 | Aesthetic and Minimalist Design | 2 | Inverted hierarchy: the safety checklist sits above live charging status (F1, F8, F10 -> 3) |
| 9 | Error Recovery | 2 | Errors name the problem, never the fix; toasts vanish and aren't announced (F11, F18 -> 3) |
| 10 | Help and Documentation | 2 | "see README" with no link; no help for config keys (F7, F12 -> 3) |
| **Total** | | **24/40** | **Acceptable** |

## Design Specificity Verdict

**LLM assessment:** The words are this product's; the look isn't. System font, Tailwind blue, rounded white cards, pastel pills, grey stat tiles and an emoji h1 make a stock IoT admin kit: a router, NAS or smart-plug dashboard could use it unchanged. The one authored part is the copy. The overnight-safety rows and the Disable confirmation show a real understanding of the lease failsafe. The layout doesn't express the product's question: "is it charging, how fast, and will it still charge if the Pi dies tonight?" The whole safety model is about time (lease expiry, renewals, morning), yet nothing on the page is designed around time.

**Deterministic scan:**
- Source scan: 1 advisory, `low-contrast`. `#conn` (line 101) is #6b7280 on #f4f5f7, which is 4.4:1 against the 4.5:1 needed.
- Live page at 1440x900 and 390x844: 2 advisories, `low-contrast`. One is `#conn` again, plus 6 more `--muted` texts on `--bg`. The other is `.pill.run`, #2563eb on #dbeafe at 4.2:1.
- All of these are real, and there are no false positives. The review found the dark-mode contrast failure (F20) but missed the light-mode ones; the scan caught those, so they're added as F27. The scan only checked the light theme.
- There's no layout judgement in the scan: a clean scan doesn't mean a clean layout.

**Visual overlays:** none. No browser tool that can inject a script was available, so no overlay was shown.

## Overall Impression

Underneath, the page works properly. It keeps state across refreshes, has honest safety copy and a useful empty state. But it's organised like a setup checklist, not a status display. On a phone at night the first thing you see is an amber "needs attention" caused by missing optional settings, and the reassuring part (Charging, 6.9 kW) is below the fold. **Biggest opportunity:** a status block at the top that answers tonight's question in one sentence with a time in it.

## What's Working

1. **Honest safety copy that leads with consequences.** The Disable confirmation (line 401) explains that the failsafe doesn't cover Disable and suggests Pause instead. Clock skew is turned into "limits expire up to N min early". This builds real trust.
2. **State survives the 3-second refresh.** A slider value you've picked but not applied, panels you opened or closed, and busy buttons all stay as they were. The traffic log stays scrolled to the bottom.
3. **The empty state is useful.** It shows the exact `ws://` URL to type into the charger. Dark mode and tabular numbers are handled.

## Priority Issues

- **[F1 · P1] Inverted hierarchy.** `renderSafety` comes before the connectors (line 272), and the safety panel opens by itself on any warning (line 222).
  - **Why it matters:** on a 390 px phone, Power starts around y≈610. The check you make at a glance needs a scroll.
  - **Fix:**
    - Put a status block first: state in words, kW, kWh, the active limit, and when it expires.
    - Fold safety into one line ("Charges without the Pi ✓ · 2 setup suggestions").
    - Open the panel by itself only for red rows.
  - **Suggested command:** /impeccable layout
- **[F2 · P1] Stale data looks live.** In `poll()` (lines 343–345), only the 13 px grey text in the header changes when the server can't be reached.
  - **Why it matters:** the page keeps showing "Charging 6.90 kW" at full colour, so you can go to bed falsely reassured.
  - **Fix:**
    - Show "updated HH:MM:SS".
    - Dim the cards and add a banner: "Can't reach the Pi since 23:14".
    - Give `#conn` `role="status"`.
  - **Suggested command:** /impeccable harden
- **[F4 + F5 · P1] Pause has no way back and looks like a fault.** After a pause, the pill shows the amber OCPP word "SuspendedEVSE". The slider jumps to 6 A, and there's no Resume button: "Remove limit" means full power.
  - **Why it matters:** this is the riskiest moment of the night, and the UI reads as broken. You have to remember your old limit.
  - **Fix:**
    - While paused, swap Pause for a primary "Resume at 10 A" that uses the last limit.
    - Show a "Paused by you, ends by itself at 03:42 if the Pi stops" banner.
    - Write charger states in plain words ("Plugged in, waiting", "Car isn't drawing power").
  - **Suggested command:** /impeccable clarify
- **[F13 · P1] "Remove limit" goes to full power in one tap.** It sits next to Pause at the same size (line 288), and the buttons wrap onto two lines on a phone.
  - **Why it matters:** the limit often protects the main fuse, so a slip of the thumb can trip the house supply.
  - **Fix:** a confirmation that names the result ("Charger may draw up to 16 A per phase"), and visual separation from Pause.
  - **Suggested command:** /impeccable harden
- **[F3 · P1] The 3-second re-render destroys focus.** `render()` (line 325) only holds back while an `input` has focus.
  - **Why it matters:** a focused button or details summary is replaced every 3 s, so keyboard and screen-reader users lose their place.
  - **Fix:** skip the re-render while anything inside `#chargers` has focus, or patch text instead of rewriting innerHTML.
  - **Suggested command:** /impeccable audit
- **[F16 · P1] The config dialog can't be used on a phone.**
  - **Why it matters:** at 390 px, long key names squeeze the value inputs to about 30 px, so you can't read "fa…" or "tr…".
  - **Fix:** below about 560 px, put each key above a full-width input.
  - **Suggested command:** /impeccable adapt

## Persona Red Flags

**The homeowner checking at night whether the car will be ready by morning:**
- The first thing they see is an amber "⚠ needs attention", caused by a missing password and uptime monitor, not by charging (F1, F25).
- They have to scroll to learn the car is charging.
- Nothing shows whether it will be done "by morning" (F22).
- After a pause they see "SuspendedEVSE" in amber, the slider at 6 A, and no Resume (F4, F5).
- If the Pi is unreachable, the page still says "Charging 6.90 kW" in full colour (F2).
- The single most important fact is a grey aside in row 4 of a list: "if the Pi dies, the limit drops at 03:42".

**Casey (distracted, on a phone):**
- The status is below the fold (F1).
- Pause, Apply and Remove limit are next to each other at the same size, so tapping the wrong one means full power with no confirmation (F13).
- Config can't be used (F16).
- Stop is a big target with no undo (F14).

**Sam (screen reader / keyboard):**
- Focus is wiped every 3 s (F3).
- The slider has no label (F19).
- Toasts and the "unreachable" state aren't announced (F18, F2).
- The primary button fails contrast in dark mode (F20), and the "Charging" pill and grey text fail in light mode (F27).

**Alex (power user):**
- There's no way to type an amp value and no presets (F17).
- No keyboard shortcuts.
- Typing in the config filter loses edits (F15).
- The traffic log can't be paused, filtered or copied.

## Minor Observations

- "10 / 10 / 10 A" is per-phase current with no label (F6).
- The toasts repeat OCPP results. "Disable: Scheduled" really means "after this session" (F11).
- The disabled "Start charging" is louder than the live Stop button (F8).
- Enable and Disable are both always shown (F9).
- "More" is 7 equal buttons, with the resets next to Configuration (F10).
- On a phone, the header's "Online" pill floats mid-line (F21).
- The sessions table:
  - shows "running" in the Energy column even though live kWh is known,
  - shows raw stop-reason codes,
  - has a Charger column you don't need with one charger,
  - wraps dates on a phone (F23).
- "⚡ Charger control" is a generic identity (F24).
- The safety summary has only one level: "won't charge without the Pi" and "no phone alert set up" look the same (F25).
- "Pause (0 A)" describes the mechanism, not the action (F26).

## Questions to Consider

- If someone opens this at 23:00 to answer one yes/no question, why isn't that answer, in a sentence with a time in it, the first thing on screen?
- Is "Overnight safety" a setup checklist (do it once, then get out of the way) or tonight's live status? Right now it's both, and that's why it's always amber.
- Should the limit be shown as a timeline (now → renewals → morning) instead of a bare slider, since the safety model is all about time?
- If the real constraint is the house fuse, why does "Remove limit" look exactly like "Pause"?

## All Findings

| ID | P | H | Where | What | Fix |
|---|---|---|---|---|---|
| F1 | P1 | 8/1 | renderCharger l.272, l.222 | Safety list above live status; opens itself on any warning | Status block first; one-line safety summary; open by itself only on red |
| F2 | P1 | 1 | poll() l.343–345, #conn | Unreachable server leaves data looking live | "updated" time, dim cards, banner, role=status |
| F3 | P1 | 7/a11y | render() l.325 | 3 s re-render replaces the focused button | Skip while anything in #chargers has focus, or patch text |
| F4 | P1 | 3/6 | limit row l.285–289 | No Resume after Pause; slider jumps to 6 A | "Resume at N A" button using the last limit |
| F5 | P1 | 1/2 | pill l.246, pillClass l.156 | Pause shows as amber "SuspendedEVSE" | Plain status words that take the limit into account |
| F7 | P1 | 2/6/10 | safety rows l.189, 209–215 | Env var names and "see README" | Outcome in words; "How to fix" with the file; link |
| F13 | P1 | 5 | l.288, l.397 | Remove limit = full power, one tap | Confirm with the resulting amps; separate it from Pause |
| F16 | P1 | adapt | .cfg l.443–447 | Config value inputs about 30 px wide on a phone | Stack the key above a full-width input under 560 px |
| F6 | P2 | 2 | fmtCurrent l.147, l.251 | "10 / 10 / 10 A" unexplained | "Current per phase (L1/L2/L3)" |
| F8 | P2 | 4/8 | l.257, button:disabled l.50 | Disabled Start louder than Stop | One button that fits the state, or neutral disabled style |
| F9 | P2 | 4/5 | l.295–296 | Enable and Disable always both shown | One toggle that follows c.disabled |
| F10 | P2 | 8 | More l.293–303 | 7 equal buttons, resets next to diagnostics | "Diagnostics" and "Danger zone" groups |
| F11 | P2 | 1/9 | run() l.354 | Toasts repeat OCPP results ("Scheduled") | Map each result to a plain sentence; show a pending disable |
| F12 | P2 | 2/10 | renderConfig l.440 | Config keys have no descriptions or recommended values | Description and recommended value for the highlighted keys |
| F14 | P2 | 5 | l.258, l.391 | Stop has no confirmation or undo | Light confirmation or a 5 s undo |
| F15 | P2 | 3 | renderConfig l.441–449 | Filtering throws away unsaved edits | Keep edits in a draft map, or hide rows instead |
| F17 | P2 | 7 | l.282–286 | Unapplied slider value isn't visible; no presets | "Apply 14 A" button, "not applied" chip, preset chips |
| F18 | P2 | 9/a11y | #toasts l.127, toast() l.172 | Toasts not announced; errors vanish | aria-live (role=alert for errors); errors stay or show inline |
| F19 | P2 | a11y | range l.282 | Slider has no accessible name | aria-label, aria-valuetext |
| F20 | P2 | a11y | dark tokens l.15–20 | Dark-mode primary button text about 3.7:1 | Darker accent, or dark text on the accent |
| F22 | P2 | 6 | stats l.249–254 | Nothing about "by morning" or the lease expiry on the card | Energy estimate by a time; expiry in the status block |
| F27 | P2 | a11y | --muted on --bg; .pill.run l.39 | Light mode: grey text 4.4:1, "Charging" pill 4.2:1 (detector) | Darken --muted and the pill text to reach 4.5:1 |
| F21 | P3 | layout | header l.264–269 | "Online" pill floats on a phone | Pill inline after the title; ellipsis on the name |
| F23 | P3 | 2 | renderSessions l.310–318 | "running" in Energy, raw stop reasons, Charger column not needed, dates wrap | Live kWh, reasons in words, hide the column, compact date |
| F24 | P3 | 8 | h1 l.100, title l.7 | Generic "⚡ Charger control" | Charger name as the title; no emoji |
| F25 | P3 | 4 | summary l.227 | Same amber for "critical" and "optional" | Three levels with different wording |
| F26 | P3 | 2 | l.287 | "Pause (0 A)" describes the mechanism | "Pause charging" plus "ends by itself if the Pi stops" |
