# Pi OCPP server

A small OCPP 1.6J central system with a web UI, made to run on a Raspberry Pi
next to your home EV charger. It's one Python process:

| | Address | Used by |
|---|---|---|
| OCPP WebSocket server | `ws://<pi>:9000/<charger-id>` | your charger |
| Web UI + JSON API | `http://<pi>:8080/` | you (phone / laptop) |

**What you can do from the UI:** start/stop charging, set a current limit (6–N A,
or 0 A to pause), remove the limit, enable/disable the charger, soft/hard reset,
read and change the charger's OCPP configuration keys, watch live power, current
and session energy, see session history, and view the raw OCPP traffic for debugging.

```
pi-ocpp/
├── app.py              entry point: OCPP server + web server, config from env vars
├── chargepoint.py      per-charger OCPP handlers, state and commands
├── store.py            SQLite: sessions + saved current limit
├── static/index.html   the web UI (no build step)
├── sim_charger.py      simulated charger for testing
├── tests/              end-to-end tests (server + simulated charger)
├── requirements.in     direct dependencies (edit this)
├── requirements.txt    lock file generated from it (see "Dependencies")
└── deploy/             systemd service, env file, install script
```

## 1. Try it on your PC first (optional)

You need Python 3.11 or newer (Raspberry Pi OS Bookworm has 3.11).

```bash
python -m venv venv
venv/bin/pip install -r requirements.txt        # Windows: venv\Scripts\pip ...
UI_PASSWORD=test venv/bin/python app.py         # Windows PowerShell: $env:UI_PASSWORD="test"; venv\Scripts\python app.py
```

In a second terminal, start a fake charger:

```bash
venv/bin/python sim_charger.py ws://localhost:9000/SIM1
```

Open http://localhost:8080/ and log in as `admin` / `test`.

## 2. Install on the Raspberry Pi

Copy this folder to the Pi (for example with `scp -r pi-ocpp pi@raspberrypi.local:`), then:

```bash
cd pi-ocpp
chmod +x deploy/install.sh
sudo ./deploy/install.sh
```

The script installs everything to `/opt/ocpp-server` and creates a systemd service
that starts on boot and restarts if it crashes. It also writes `/etc/ocpp-server.env`
with a generated web UI password, which it prints. To update later, copy the new code
and run the script again. Your settings and database are kept.

Edit `/etc/ocpp-server.env` to change settings (at least set `MAX_AMPS` to what your
charger and circuit are rated for), then run `sudo systemctl restart ocpp-server`.
An empty value means the default. If a setting is invalid, the server logs every bad
one and stops without restarting (see `journalctl -u ocpp-server`).

Useful commands:

```bash
journalctl -u ocpp-server -f          # live logs
sudo systemctl restart ocpp-server
sudo systemctl status ocpp-server
```

Give the Pi a fixed IP address (a DHCP reservation in your router) so the charger's URL keeps working.

### Updating

From a copy of this repository on another computer, without logging in to the Pi:

```bash
git archive HEAD | ssh pi@<pi-ip> sudo ocpp-update
```

`install.sh` puts `ocpp-update` in `/usr/local/sbin`. To run it without typing the
Pi's password, allow only that command for your user, once:

```bash
echo "$USER ALL=(root) NOPASSWD: /usr/local/sbin/ocpp-update" | sudo tee /etc/sudoers.d/ocpp-update
sudo chmod 440 /etc/sudoers.d/ocpp-update
```

Whoever can log in as that user can then install code that runs as root, so keep
that login to SSH keys.

## 3. Point the charger at the Pi

In the charger's installer app or web page, set:

- **OCPP version:** 1.6J (JSON)
- **Backend / central system URL:** `ws://<pi-ip>:9000/`
- **Charge point ID:** anything, e.g. `garage`. Many chargers append it to the URL
  themselves. If yours doesn't, use `ws://<pi-ip>:9000/garage`.
- If you set `OCPP_CHARGER_PASSWORD`, enter the same password in the charger
  (Basic auth / security profile 1). The username must be the charge point ID, as the
  OCPP standard says. Most chargers send that by themselves.
- Recommended: set a password. Without one, any device on your network can connect as
  your charger. It can't push out a connected charger that is still responding, but it
  can take the ID while the charger is offline.

If the charger won't take that URL, the Pi also listens on `ws://<pi-ip>/` (port 80)
and, encrypted, on `wss://<pi-ip>/` (port 443) and `wss://<pi-ip>:9443/`. The `wss`
listeners use a self-signed certificate that `install.sh` makes in
`/etc/ocpp-server/tls/`. Most chargers don't check it; one that does won't connect.
Set `OCPP_EXTRA_PORTS` and `OCPP_TLS_PORTS` empty to turn them off.

A browser that opens one of these ports (for example `http://charge.local/`, port 80)
isn't a charger: it's sent on to the web page, `http://charge.local:8080/`.

The charger should appear in the UI within a few seconds. If it doesn't, check
`journalctl -u ocpp-server -f`.

## 4. Overnight failsafe: the car gets charged even if the Pi dies

The setup is **fail-open**. The charger starts charging by itself when you plug in,
and the Pi only *holds it back* (limits, pauses). If the Pi dies, the charger falls
back to plain full-power charging. Four parts make this work:

| Part | What happens if the Pi dies at 1 am |
|---|---|
| **Charger starts on plug-in** (free vend / autostart / no authorization) | A car plugged in later still starts charging |
| **Expiring limits** (`LIMIT_LEASE_MINUTES`, default 60) | A pause or low limit expires on the charger within 60 min, then it charges at full power |
| **Phone alert** (uptime monitor, in **Notifications** or `HEALTHCHECK_URL`) | You get a notification within a few minutes |
| **Watchdogs** (installed by `install.sh`) | A frozen app is restarted, and a frozen Pi is rebooted |

The overnight safety line on each charger (below the limit) sums these up, e.g. "Charges
even if the Pi dies · 2 suggestions"; tap it for the details. It
reads the charger's configuration when the charger connects and offers one-click fixes
where it can (for example turning on a `FreeVendActive`-style key). Autostart keys
aren't part of the OCPP standard, so if the panel says it couldn't tell, find the
setting in the charger's installer app. Suggestions you don't want to act on (the
phone alert, the charger password, offline RFID) can be set aside with **Not now**; that
is stored on the Pi, so it applies on every phone.

In the evening the page answers "will it be charged by morning?" under the status,
e.g. "By 7:00 AM: about 41 kWh more", or "Nothing more by 7:00 AM" while paused (set
`MORNING_HOUR` and `BATTERY_KWH`; the kW per amp is learned from the charger's meter).
**Pause…** holds charging off for an hour or two, until a time, until the morning or
until you resume, shows what that means for the morning, and then goes back to the
last limit. A session stopped from the page can be started again from the status until
a new one starts. If the page is opened while the Pi can't be reached, it shows the
last known state from the browser, greyed out.

On a phone, use "Add to Home Screen" to open it like an app.

The page is in Czech, with 24-hour times and decimal commas. **English** in the top
right switches it to English, and this browser remembers the choice. This README
uses the English names of buttons.

**How expiring limits work:** every limit is sent with a `validTo` time `LIMIT_LEASE_MINUTES`
ahead, and the server renews it every quarter of that time. Once the server stops,
nobody renews it, the profile expires on the charger and the charger goes back to its
own maximum. When the Pi comes back, it re-applies your limit.

### Test it once with your real charger (10 minutes)

1. Set `LIMIT_LEASE_MINUTES=5` in `/etc/ocpp-server.env` and restart the service.
2. Plug in the car, let it charge, then press **Pause…**, choose **Until I resume** and **Pause**. Charging should stop.
3. Simulate a dead Pi: `sudo systemctl stop ocpp-server`.
4. Within about 5 minutes the car should start charging again at full power. If it
   doesn't, your charger ignores `validTo`: a pause or limit then stays on until the
   Pi is back, and the failsafe can't protect you. Don't leave a pause on overnight
   with this charger, and look in its settings for a fallback current used when the
   backend is unreachable.
5. Unplug the car and plug it back in, with the service still stopped. It must start
   charging on its own. If it doesn't, turn on free vend / autostart in the charger.
6. `sudo systemctl start ocpp-server`, then set `LIMIT_LEASE_MINUTES` back to 60.

The charger's clock matters: `validTo` is an absolute time, so a charger whose clock
is behind keeps a limit longer, and one that's ahead drops it early. The server sets
the charger's clock whenever it boots (BootNotification). It also measures the charger's
clock from the timestamps in its status messages. If it's more than 2 minutes off, or
if the charger got its time while the Pi's own clock wasn't synchronized yet, the server
asks the charger for a BootNotification (no reboot) to set it again, at most once an
hour. If the panel keeps showing a clock warning, turn on NTP in the charger.

The Pi's clock matters too. A Raspberry Pi has no clock battery, so after a power cut
it runs on a stale time until NTP syncs. Until then the server holds every limit back:
the charger stays at full power and the UI shows the limit as "not applied yet". It is
sent as soon as the clock is synchronized. One sync per boot is enough: if the internet
goes down later, limits keep working. If the Pi can't reach an NTP server at all, run
one on your LAN, or set `REQUIRE_CLOCK_SYNC=0` if you're sure the clock is right.

Two things aren't covered by the failsafe:

- **Disable charger** is stored on the charger and doesn't expire. If the Pi dies
  while the charger is disabled, it won't charge. To stop charging for a while, use
  **Pause…**, which does expire. A disable asked for during a session may be
  scheduled by the charger for its end; the page shows that, and **Keep enabled**
  cancels it.
- **RFID cards** while the Pi is down: the charger accepts any card only if
  `AllowOfflineTxForUnknownId` is on. Otherwise only cards it has seen recently work
  (with `LocalAuthorizeOffline` and its authorization cache), or none. The panel shows
  which applies. With free vend / autostart on, this doesn't matter.

If renewing a limit fails, the server retries every 30 s. The overnight safety panel
shows the error, and once the lease on the charger has run out, the health check
reports a failure.

A session that's already running keeps going if the Pi crashes. The charger reports
the meter data once the Pi is back.

## Home-screen widgets

`GET /api/widget` answers **without the login**: the charger's state and live values only,
with the texts ready to show (no names, cards, notification addresses or settings). Add
`?lang=en` for English, `?charger=<id>` with more than one charger.

- **iOS:** [Scriptable](https://scriptable.app) (free). Open `https://<your address>/widget/scriptable.js`
  on the iPhone, copy it all into a new Scriptable script, and add a Scriptable widget that
  runs it. The default address in the script is `https://yappr.cz/api/widget`; another one
  goes in the widget's *Parameter*.
- **Android:** [Data Widget](https://play.google.com/store/apps/details?id=name.xoid.datawidget)
  (free): add its widget and enter `https://<your address>/api/widget/android`. That address
  returns the layout ready made ([its format](https://github.com/pa-pe/DataWidget#json-schema-documentation));
  it refreshes every 30 s while charging, every 2 minutes otherwise. Or build one in
  [KWGT](https://play.google.com/store/apps/details?id=org.kustom.widget) as described in
  [docs/widget-android-kwgt.md](docs/widget-android-kwgt.md).

Both refresh on the phone's schedule (several minutes), and a tap opens the page.

## Phone notifications

**More → Notifications** sends short messages to your phone through
[ntfy](https://ntfy.sh), a free app (Google Play, F-Droid, App Store):

1. Press **Make a private address**: a long random topic on ntfy.sh. Anyone who knows
   the topic name can read its messages, so keep it random.
2. In the ntfy app, tap **+** and subscribe to that topic name.
3. Press **Send a test**, then **Save**.

What it sends: a session finished (energy, time, cost), the car most likely full (it
took no power for 3 minutes, once per session, with "session finished"), the charger offline (within
2 minutes of it going away, and when it's back), a fault the charger reports, and a car that still isn't
charging 10 minutes after the low rate starts or a pause ends. An ntfy server of your
own works too: enter its address and topic instead.

**Plug-in reminder** (optional): at set times in the evening, for example 22:00 and then
every 30 minutes until 23:30, a message if no car is plugged in. A reminder is skipped as
soon as a car is plugged in, while the charger is offline, or if it's more than 5 minutes
late (the Pi was off). **Ignore for** tonight, 2, 3 or 7 days turns them off at once,
without Save, and they come back by themselves. One topic serves the whole household:
everyone subscribes to it.

A Pi that is down can't send anything, so for that an outside uptime monitor watches
it: create a check at [healthchecks.io](https://healthchecks.io) (period 1 minute,
grace 5 minutes), paste its ping address in the same dialog, and let healthchecks.io
alert you (it can send to the same ntfy topic).

## 5. Remote access: use Tailscale, don't forward ports

Don't forward ports 8080/9000 on your router. Install [Tailscale](https://tailscale.com)
on the Pi and on your phone:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Then open `http://<pi-tailscale-name>:8080/` from anywhere. Keep the charger on your LAN
pointing at the Pi's local IP.

A [Cloudflare tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
works too: point its public hostname at `http://localhost:8080` only (never the OCPP
ports), and put a Cloudflare Access policy in front of it with your family's email
addresses. The login also locks an address out for 15 minutes after 10 different wrong
passwords within 15 minutes (the same wrong one again, as from a tab with an old saved
password, counts once); behind the tunnel that's the visitor's address (`CF-Connecting-IP`,
believed only from cloudflared on the Pi itself). A lockout shows in "Who changed what".

## Settings (`/etc/ocpp-server.env`)

| Variable | Default | Meaning |
|---|---|---|
| `UI_USER` / `UI_PASSWORD` | `admin` / generated | Web UI login. If the password is empty, one is generated once and saved in `ui_password` next to the database (never written to the log) |
| `MIN_AMPS` / `MAX_AMPS` | 6 / 16 | Range of the limit slider (0 A = pause is always allowed) |
| `OCPP_PORT` / `WEB_PORT` | 9000 / 8080 | Ports |
| `DB_PATH` | `ocpp.db` (under systemd: `/var/lib/ocpp-server/ocpp.db`) | SQLite file |
| `ALLOWED_CHARGERS` | empty (any, up to 10) | Comma-separated charger ids to accept |
| `ALLOWED_TAGS` | empty (any) | Comma-separated RFID tags to accept. The charger's free-vend tag (a `FreeVend…IdTag` key) and sessions it started while it couldn't reach the Pi are always accepted, so the charger doesn't stop a car that is already charging |
| `REMOTE_ID_TAG` | `webui` | idTag used for "Start charging" |
| `OCPP_CHARGER_PASSWORD` | empty | Require Basic auth from the charger (username = charger id) |
| `PROFILE_KIND` | `Relative` | Try `Absolute` if your charger rejects limits |
| `OCPP_EXTRA_PORTS` | empty (`80` from `install.sh`) | More ports for plain `ws://`, comma-separated |
| `OCPP_TLS_PORTS` | empty (`443,9443` from `install.sh`) | Ports for `wss://`, comma-separated; needs `TLS_CERT` and `TLS_KEY` (default `/etc/ocpp-server/tls/cert.pem` and `key.pem`) |
| `LIMIT_METHOD` | `auto` | `profile` = charging profiles, `rate` = the `ChargeRate` key, `auto` = the key when the charger has one ([why](#evpartner-e-vision-and-other-chargers-that-ignore-charging-profiles)) |
| `REAPPLY_LIMIT` | 1 | After the charger reboots: 1 = put the saved limit back, 0 = remove it |
| `REQUIRE_CLOCK_SYNC` | 1 | Hold limits back until NTP has set the Pi's clock once since boot (see above) |
| `HEARTBEAT_INTERVAL` | 60 | Seconds, sent to the charger on boot |
| `CHARGER_HEARTBEAT` | 30 | Seconds; written to the charger's `HeartbeatInterval` key on connect (chargers like the e-Vision ignore the boot value). 0 leaves the key alone. With no message for 60 s the Pi asks for a heartbeat, and drops a link that doesn't answer within 15 s |
| `LIMIT_LEASE_MINUTES` | 60 | Limits/pauses expire on the charger this long after the Pi stops renewing them (0 = never, not fail-safe). Renewed every quarter of this |
| `HEALTHCHECK_URL` | empty | Uptime monitor ping URL (e.g. healthchecks.io) for phone alerts; can also be entered in the web page (Notifications) |
| `NOTIFY_LANG` | `cs` | Language of the phone notifications: `cs` or `en` |
| `MORNING_HOUR` | 7 | The UI's evening estimate: how much more the car gets by this hour |
| `BATTERY_KWH` | empty | The car's usable battery. The estimate never shows more, and with the car's charge level it shows when it'll be full |
| `HEALTHCHECK_INTERVAL` / `HEALTHCHECK_GRACE` | 60 / 300 | Ping every N s; report a failure when a charger (any in `ALLOWED_CHARGERS`, or any that connected since the server started) has been offline for N s |

## How the current limit works

"Set limit" sends a `SetChargingProfile` with a `TxDefaultProfile` (profile id 1,
stack level 0) on connector 0. If the charger refuses that, it sends the profile to each
connector separately, so none is left unlimited. The
limit is saved and re-sent when the charger reboots. "Remove limit" clears that profile,
and the charger goes back to its own maximum. The charger never goes above its hardware
setting, and the car never draws more than its onboard charger can handle.

### evpartner e-Vision and other chargers that ignore charging profiles

Some chargers accept a charging profile and then don't act on it. The evpartner
e-Vision Flex Ultra takes its current from its own configuration key, `ChargeRate`
(6–16 A), instead. With the default `LIMIT_METHOD=auto`, the server reads the charger's
configuration when it connects and, if there is a writable `ChargeRate` key, limits
through it:

- **A limit** sets `ChargeRate`. **No limit** sets it to `MAX_AMPS`.
- **A pause** (yours or the low-rate wait) stops the running session
  (`RemoteStopTransaction`), because `ChargeRate` can't go to 0. A session that
  starts during the pause (the car was plugged in) is stopped too. When the pause ends,
  a new session is started on a connector where a car waits. A paused night therefore
  shows as two sessions in the history.
- **The failsafe is weaker.** `ChargeRate` has no expiry, so if the Pi dies a limit stays
  on the charger, and a paused car only charges again once you unplug it and plug it in
  (with Plug & Charge on). The web page says so for such a charger.

Every configuration key it has, and the ones it doesn't (no schedule, timer or lifetime
energy key), is listed in [docs/e-vision-configuration.md](docs/e-vision-configuration.md).

If your charger does act on profiles after all, set `LIMIT_METHOD=profile` to get the
expiring limits back. `LIMIT_METHOD=rate` forces the key even if the charger doesn't
list it.

Setting up the e-Vision Flex Ultra (from evpartner's OCPP guide): with the charger
plugged into the wall but not into the car, set its Wi-Fi in the EV-charger app, switch
OCPP on there, enter `ws://<pi-ip>:9000/garage` and Charger ID `0`, and turn on
Plug & Charge. Check the URL in the **WiFi** menu on the charger's display, unpair the
app, switch OCPP on in the display menu, and unplug the charger from the wall and plug it in again.
While OCPP is on, the app can't connect; switch OCPP off on the display to use it.

## Low and high rate (two-rate tariff)

Under **More → Tariff…** you enter the low-rate hours (the same every day, in the Pi's
time; up to 14 windows, each on chosen weekdays; one like 22:00–06:00 runs past midnight and belongs to the day it starts on, and the same start and end is a whole day), the price per kWh
at each rate and the currency. It's saved on the Pi, so every phone sees the same.

- **Costs.** As meter readings arrive, each session's energy is split into low-rate and
  high-rate kWh. The running session shows its cost so far, and the history gets a cost
  column. A session keeps the prices it ended with.
- **Charge only at the low rate** (optional). When a high-rate period starts, the Pi
  pauses charging until the next low-rate window. This is an ordinary timed pause, so if
  the Pi dies the lease ends it and the charger goes back to full power, also at the high
  rate. The status reads "Waiting for the low rate". **Charge now (high rate)** charges
  anyway until the session ends or the next high-rate period starts. A pause you set
  yourself is left alone, and a timed pause that ends at the high rate waits for the low
  rate. In the evening, the night estimate counts only the hours it will charge.

## Charging goal, history, accounts

- **Charging goal**: "to 80 % by 7:00" or "+10 kWh". The car doesn't tell an AC charger its
  battery level, so you enter it; the energy is counted at 90 % efficiency. When the goal is
  reached charging pauses, and unplugging the car (or Resume) ends the goal. With *Charge only
  at the low rate* and a time, it also charges at the high rate if the low-rate hours before
  then can't deliver enough. If the Pi stops, the goal stops being followed.
- **History**: every session keeps its power once a minute (two years), with a chart, monthly
  totals with low/high-rate energy and cost, and a CSV export.
- **Accounts**: Settings → Accounts adds family members (full control, passwords stored as
  PBKDF2 hashes). The account in `/etc/ocpp-server.env` always works. Every change made in the
  page is logged with the account that made it (History → Who changed what).
- **Backup**: Settings → Backup downloads the whole database.

## JSON API

All endpoints use the same Basic auth as the UI. POST bodies must be `application/json`.

| Method & path | Body |
|---|---|
| `GET /api/state` | |
| `POST /api/chargers/{id}/start` | `{"connector_id": 1}` |
| `POST /api/chargers/{id}/stop` | `{"connector_id": 1}` |
| `POST /api/chargers/{id}/limit` | `{"amps": 10}`; a pause that ends by itself: `{"amps": 0, "until": "2026-12-05T23:00:00Z"}` (at most 24 h ahead; it then goes back to the last limit above 0) |
| `POST /api/chargers/{id}/clear-limit` | `{}` |
| `POST /api/chargers/{id}/availability` | `{"operative": true}` (during a session the charger may answer `Scheduled`: it happens when the session ends, and `pending_disable` in the state is true until then; `{"operative": true}` cancels it) |
| `POST /api/chargers/{id}/reset` | `{"hard": false}` |
| `POST /api/chargers/{id}/trigger` | `{"message": "MeterValues"}` |
| `GET /api/chargers/{id}/config` | |
| `POST /api/chargers/{id}/config` | `{"key": "...", "value": "..."}` |
| `POST /api/chargers/{id}/safety-check` | `{}` (re-runs the overnight safety check) |
| `GET /api/chargers/{id}/log` | |
| `POST /api/tariff` | `{"windows": [{"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4]}], "price_low": 2.4, "price_high": 5.9, "currency": "Kč", "auto": true}`: the tariff for every charger (`days`: weekdays, 0 = Monday, every day if left out; `auto`: charge only at the low rate). `GET /api/state` has it under `tariff`, with the current rate in `now` and the coming low-rate hours in `cheap` |
| `POST /api/safety/dismiss` | `{"id": "health", "dismissed": true}`: set an overnight-safety suggestion aside on every device (`auth`, `health` or `rfid`) |
| `POST /api/chargers/{id}/goal` | `{"add_wh": 18000, "by": "2026-12-06T06:00:00Z", "meta": {"from_pct": 35, "to_pct": 80}}`: a charging goal (see below); `by` and `meta` are optional |
| `POST /api/chargers/{id}/goal/clear` | `{}` |
| `GET /api/chargers/{id}/connections` | when the charger connected and dropped over 7 days, with the online share |
| `POST /api/display` | `{"battery_kwh": 39.2, "morning_hour": 7, "car_name": "Kona"}`: wins over `BATTERY_KWH` / `MORNING_HOUR` |
| `GET /api/sessions/{tx}` | one session with its power samples (one a minute) |
| `GET /api/stats` | energy, cost and sessions per month and for the last 31 days |
| `GET /api/sessions.csv` | every session, for a spreadsheet |
| `GET /api/activity` | who changed what (the latest 200) |
| `GET /api/backup` | a copy of the database (sqlite) |
| `GET /api/accounts`, `POST /api/accounts`, `POST /api/accounts/delete` | `{"name": "eva", "password": "at least 8 chars"}`; `{"name": "eva"}` |

Example: `curl -u admin:PASSWORD -H 'Content-Type: application/json' -d '{"amps":10}' http://pi:8080/api/chargers/garage/limit`

This lets you script things like solar-surplus charging from cron or Home Assistant.

## Dependencies

`requirements.in` lists the direct dependencies and the version ranges the code
supports. `requirements.txt` is the lock file generated from it: every package,
including indirect ones, pinned to an exact version with its hashes. The install
script, CI and the setup above all install from it, so every machine gets the
tested versions, and pip refuses any download whose hash doesn't match.

To change a dependency, edit `requirements.in`. Then regenerate the lock file with
[uv](https://docs.astral.sh/uv/), run the tests, and commit both files:

```bash
uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes -o requirements.txt
```

To update everything to the newest versions within the ranges, add `--upgrade`. CI
checks that the lock file matches `requirements.in`.

On 32-bit Raspberry Pi OS, `propcache` has no prebuilt wheel. pip builds it from
source, and it falls back to pure Python when there's no C compiler.

## Tests

The tests run the real server against the simulated charger:

```bash
venv/bin/python -m unittest discover -s tests -v
```

## Limits

- OCPP 1.6J only (the most common version for home chargers). OCPP 2.0.1 chargers
  usually also offer 1.6J.
- Plain `ws://`. Keep it on your LAN or VPN.
- Single-user UI with Basic auth. Use HTTPS (e.g. `tailscale serve`) if you reach it over untrusted networks.
