#!/usr/bin/env bash
# Install or update the OCPP server on a Raspberry Pi (Raspberry Pi OS / Debian).
#   sudo ./deploy/install.sh
# Safe to re-run: it updates the code and keeps /etc/ocpp-server.env and the database.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo: sudo $0" >&2
  exit 1
fi

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/ocpp-server

echo "==> Installing system packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv

echo "==> Creating service user 'ocpp'"
id ocpp >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ocpp

echo "==> Copying code to $DEST"
install -d "$DEST" "$DEST/static"
install -m 644 "$SRC"/app.py "$SRC"/chargepoint.py "$SRC"/store.py "$SRC"/sim_charger.py "$SRC"/requirements.txt "$DEST"/
install -m 644 "$SRC"/static/index.html "$DEST"/static/

echo "==> Creating Python environment"
[ -d "$DEST/venv" ] || python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade pip
"$DEST/venv/bin/pip" install -q -r "$DEST/requirements.txt"

if [ ! -f /etc/ocpp-server.env ]; then
  echo "==> Creating /etc/ocpp-server.env"
  install -m 600 "$SRC/deploy/ocpp-server.env.example" /etc/ocpp-server.env
  PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  sed -i "s/^UI_PASSWORD=.*/UI_PASSWORD=$PW/" /etc/ocpp-server.env
  echo
  echo "    Web UI login:  admin / $PW"
  echo "    (stored in /etc/ocpp-server.env; change it there)"
  echo
fi

echo "==> Installing systemd service"
install -m 644 "$SRC/deploy/ocpp-server.service" /etc/systemd/system/ocpp-server.service
systemctl daemon-reload
systemctl enable ocpp-server >/dev/null
systemctl restart ocpp-server

IP="$(hostname -I | awk '{print $1}')"
echo
echo "Done. Service status: $(systemctl is-active ocpp-server)"
echo "  Web UI:              http://$IP:8080/"
echo "  Charger OCPP URL:    ws://$IP:9000/   (OCPP 1.6J)"
echo "  Logs:                journalctl -u ocpp-server -f"
