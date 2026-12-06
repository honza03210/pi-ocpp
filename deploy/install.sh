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
apt-get install -y -qq python3 python3-venv openssl

echo "==> Creating service user 'ocpp'"
id ocpp >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ocpp

echo "==> Copying code to $DEST"
install -d "$DEST" "$DEST/static"
install -m 644 "$SRC"/app.py "$SRC"/chargepoint.py "$SRC"/store.py "$SRC"/tariff.py "$SRC"/accounts.py "$SRC"/notify.py "$SRC"/widget.py "$SRC"/sim_charger.py "$SRC"/requirements.txt "$DEST"/
install -m 644 "$SRC"/static/* "$DEST"/static/      # the page, the app manifest and its icons
install -m 755 "$SRC"/deploy/ocpp-update /usr/local/sbin/ocpp-update   # later updates over ssh

echo "==> Creating Python environment"
# A fresh venv on every run, in its own folder: it matches the system Python (an
# OS upgrade can change it) and holds exactly the packages in the lock file. The
# "venv" link is only switched over once the install worked, so a failed download
# leaves the running version alone.
# requirements.txt pins every package and its hashes: the Pi gets exactly the
# versions that were tested, and pip refuses any file that doesn't match.
NEW_VENV="$DEST/venv-$(date +%Y%m%d-%H%M%S)"
python3 -m venv "$NEW_VENV"
if ! "$NEW_VENV/bin/pip" install -q --require-hashes -r "$DEST/requirements.txt"; then
  rm -rf "$NEW_VENV"
  echo "Installing the Python packages failed; the previous version is unchanged." >&2
  exit 1
fi
if [ -d "$DEST/venv" ] && [ ! -L "$DEST/venv" ]; then
  mv "$DEST/venv" "$DEST/venv-old"        # a venv from before this scheme
fi
ln -sfn "$NEW_VENV" "$DEST/venv.tmp"
mv -T "$DEST/venv.tmp" "$DEST/venv"      # atomic switch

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

# Settings added after a first install: appended once, so an existing file gets them too.
add_setting() {   # name value comment
  grep -q "^#\?\s*$1=" /etc/ocpp-server.env || printf '\n# %s\n%s=%s\n' "$3" "$1" "$2" >> /etc/ocpp-server.env
}
add_setting OCPP_EXTRA_PORTS 80 "More ports for ws:// (a charger URL without a port uses 80)"
add_setting OCPP_TLS_PORTS 443,9443 "Ports for wss:// (encrypted), with the certificate below; empty = off"

echo "==> TLS certificate for wss://"
TLS_DIR=/etc/ocpp-server/tls
install -d -m 755 /etc/ocpp-server
install -d -m 750 -g ocpp "$TLS_DIR"
if [ ! -f "$TLS_DIR/cert.pem" ] || [ ! -f "$TLS_DIR/key.pem" ]; then
  # Self-signed: chargers on a home network usually don't check it. RSA, not
  # EC, because small TLS stacks in chargers don't all support EC keys.
  HOST="$(hostname)"
  SAN="DNS:$HOST,DNS:$HOST.local"
  for ip in $(hostname -I); do case "$ip" in *:*) ;; *) SAN="$SAN,IP:$ip";; esac; done
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$HOST.local" \
    -addext "subjectAltName=$SAN" -keyout "$TLS_DIR/key.pem" -out "$TLS_DIR/cert.pem" 2>/dev/null
  echo "    made a self-signed certificate for $SAN (valid 10 years)"
fi
chown root:ocpp "$TLS_DIR/cert.pem" "$TLS_DIR/key.pem"
chmod 644 "$TLS_DIR/cert.pem"
chmod 640 "$TLS_DIR/key.pem"

echo "==> Enabling the hardware watchdog (reboots the Pi if it freezes)"
install -d /etc/systemd/system.conf.d
cat > /etc/systemd/system.conf.d/10-watchdog.conf <<'EOF'
[Manager]
# The Pi's watchdog chip reboots the board if systemd stops petting it (max ~15 s).
RuntimeWatchdogSec=14s
RebootWatchdogSec=2min
EOF
systemctl daemon-reexec

echo "==> Installing systemd service"
install -m 644 "$SRC/deploy/ocpp-server.service" /etc/systemd/system/ocpp-server.service
systemctl daemon-reload
systemctl enable ocpp-server >/dev/null
systemctl restart ocpp-server

echo "==> Removing old Python environments"
for d in "$DEST"/venv-*; do
  [ "$d" = "$NEW_VENV" ] || rm -rf "$d"
done

IP="$(hostname -I | awk '{print $1}')"
echo
echo "Done. Service status: $(systemctl is-active ocpp-server)"
echo "  Web UI:              http://$IP:8080/"
echo "  Charger OCPP URL:    ws://$IP:9000/garage   (OCPP 1.6J; also ws://$IP/garage,"
echo "                       wss://$IP/garage and wss://$IP:9443/garage)"
echo "  Logs:                journalctl -u ocpp-server -f"
