#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Install the alert bot on a fresh Ubuntu 22.04 / 24.04 VPS as a systemd
# service. Run as root:
#
#     sudo bash deploy/install.sh
#
# It creates the `kalshibot` user, copies the project to /opt/kalshi-alerts,
# builds a virtualenv, installs the systemd unit and leaves the service
# stopped so you can add your .env first.
# ---------------------------------------------------------------------------
set -euo pipefail

APP_DIR=/opt/kalshi-alerts
USER_NAME=kalshibot

echo "==> creating system user ${USER_NAME}"
id -u "${USER_NAME}" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "${USER_NAME}"

echo "==> installing system packages"
apt-get update -qq
apt-get install -y python3 python3-venv python3-pip ca-certificates curl >/dev/null

echo "==> copying application to ${APP_DIR}"
mkdir -p "${APP_DIR}"
# Run from the directory that contains this script's parent (the project root).
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
rsync -a --exclude '.git' --exclude 'venv' --exclude '__pycache__' --exclude 'logs' \
      "${SOURCE_DIR}/" "${APP_DIR}/"

echo "==> creating virtualenv"
python3 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/pip" install --upgrade pip >/dev/null
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt" >/dev/null

mkdir -p "${APP_DIR}/logs" "${APP_DIR}/state" "${APP_DIR}/recordings"
chown -R "${USER_NAME}:${USER_NAME}" "${APP_DIR}"

echo "==> installing systemd unit"
install -m 0644 "${APP_DIR}/deploy/kalshi-alerts.service" /etc/systemd/system/kalshi-alerts.service
systemctl daemon-reload
systemctl enable kalshi-alerts

if [ ! -f "${APP_DIR}/.env" ]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  chmod 600 "${APP_DIR}/.env"
  chown "${USER_NAME}:${USER_NAME}" "${APP_DIR}/.env"
  echo "==> created ${APP_DIR}/.env - EDIT IT NOW (Telegram token + chat id)"
else
  echo "==> ${APP_DIR}/.env already exists, leaving it alone"
fi

cat <<'EOF'

Next steps:

  1. Edit the secrets:      sudo nano /opt/kalshi-alerts/.env
  2. Verify the config:     sudo -u kalshibot bash -c "cd /opt/kalshi-alerts && venv/bin/python -m kalshi_alerts --check"
  3. Verify the Kalshi API: sudo -u kalshibot bash -c "cd /opt/kalshi-alerts && venv/bin/python -m kalshi_alerts --probe"
  4. Paper run first:       sudo -u kalshibot bash -c "cd /opt/kalshi-alerts && venv/bin/python -m kalshi_alerts --paper"
  5. Start the service:     systemctl start kalshi-alerts
  6. Watch the log:         journalctl -u kalshi-alerts -f

EOF
