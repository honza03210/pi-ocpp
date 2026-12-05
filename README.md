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
└── deploy/             systemd service, env file, install script
```

## 1. Try it on your PC first (optional)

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

Useful commands:

```bash
journalctl -u ocpp-server -f          # live logs
sudo systemctl restart ocpp-server
sudo systemctl status ocpp-server
```

Give the Pi a fixed IP address (a DHCP reservation in your router) so the charger's URL keeps working.

## 3. Point the charger at the Pi

In the charger's installer app or web page, set:

- **OCPP version:** 1.6J (JSON)
- **Backend / central system URL:** `ws://<pi-ip>:9000/`
- **Charge point ID:** anything, e.g. `garage`. Many chargers append it to the URL
  themselves. If yours doesn't, use `ws://<pi-ip>:9000/garage`.
- If you set `OCPP_CHARGER_PASSWORD`, enter the same password in the charger
  (Basic auth / security profile 1).

The charger should appear in the UI within a few seconds. If it doesn't, check
`journalctl -u ocpp-server -f`.

## 4. Make sure you can still charge when the Pi is down

Open **More → Configuration…** in the UI and check these keys (names are from the OCPP 1.6 standard):

- `LocalAuthorizeOffline` = `true` and/or `AllowOfflineTxForUnknownId` = `true`, **or**
  turn on the charger's own "free charging / plug and charge / no authorization" mode.
- Then test it: stop the service (`sudo systemctl stop ocpp-server`), plug in the car,
  and make sure it charges.

A session that's already running keeps going if the Pi crashes. The charger reports
the meter data once the Pi is back.

## 5. Remote access: use Tailscale, don't forward ports

Don't forward ports 8080/9000 on your router. Install [Tailscale](https://tailscale.com)
on the Pi and on your phone:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Then open `http://<pi-tailscale-name>:8080/` from anywhere. Keep the charger on your LAN
pointing at the Pi's local IP.

## Settings (`/etc/ocpp-server.env`)

| Variable | Default | Meaning |
|---|---|---|
| `UI_USER` / `UI_PASSWORD` | `admin` / generated | Web UI login |
| `MIN_AMPS` / `MAX_AMPS` | 6 / 16 | Range of the limit slider (0 A = pause is always allowed) |
| `OCPP_PORT` / `WEB_PORT` | 9000 / 8080 | Ports |
| `DB_PATH` | `ocpp.db` | SQLite file |
| `ALLOWED_CHARGERS` | empty (any) | Comma-separated charger ids to accept |
| `ALLOWED_TAGS` | empty (any) | Comma-separated RFID tags to accept |
| `REMOTE_ID_TAG` | `webui` | idTag used for "Start charging" |
| `OCPP_CHARGER_PASSWORD` | empty | Require Basic auth from the charger |
| `PROFILE_KIND` | `Relative` | Try `Absolute` if your charger rejects limits |
| `REAPPLY_LIMIT` | 1 | Re-send the saved limit after the charger reboots |
| `HEARTBEAT_INTERVAL` | 60 | Seconds, sent to the charger on boot |

## How the current limit works

"Apply limit" sends a `SetChargingProfile` with a `TxDefaultProfile` (profile id 1,
stack level 0) on connector 0, falling back to connector 1 if the charger only accepts that. The
limit is saved and re-sent when the charger reboots. "Remove limit" clears that profile,
and the charger goes back to its own maximum. The charger never goes above its hardware
setting, and the car never draws more than its onboard charger can handle.

## JSON API

All endpoints use the same Basic auth as the UI. POST bodies must be `application/json`.

| Method & path | Body |
|---|---|
| `GET /api/state` | |
| `POST /api/chargers/{id}/start` | `{"connector_id": 1}` |
| `POST /api/chargers/{id}/stop` | `{"connector_id": 1}` |
| `POST /api/chargers/{id}/limit` | `{"amps": 10}` |
| `POST /api/chargers/{id}/clear-limit` | `{}` |
| `POST /api/chargers/{id}/availability` | `{"operative": true}` |
| `POST /api/chargers/{id}/reset` | `{"hard": false}` |
| `POST /api/chargers/{id}/trigger` | `{"message": "MeterValues"}` |
| `GET /api/chargers/{id}/config` | |
| `POST /api/chargers/{id}/config` | `{"key": "...", "value": "..."}` |
| `GET /api/chargers/{id}/log` | |

Example: `curl -u admin:PASSWORD -H 'Content-Type: application/json' -d '{"amps":10}' http://pi:8080/api/chargers/garage/limit`

This lets you script things like solar-surplus charging from cron or Home Assistant.

## Limits

- OCPP 1.6J only (the most common version for home chargers). OCPP 2.0.1 chargers
  usually also offer 1.6J.
- Plain `ws://`. Keep it on your LAN or VPN.
- Single-user UI with Basic auth. Use HTTPS (e.g. `tailscale serve`) if you reach it over untrusted networks.
