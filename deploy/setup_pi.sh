#!/usr/bin/env bash
set -euo pipefail

# Raspberry Pi OS (Bookworm/Wayland) setup script for headless NixFrame kiosk.
# Run as root or with sudo: sudo bash deploy/setup_pi.sh

INSTALL_DIR="/opt/nixframe"
TARGET_USER="${SUDO_USER:-pi}"
# Use the existing OS hostname by default, or override via HOSTNAME_LOCAL=...
CURRENT_HOSTNAME="$(hostname -s)"
HOSTNAME_LOCAL="${HOSTNAME_LOCAL:-${CURRENT_HOSTNAME}}"
PORT="8420"

echo "==> Installing system dependencies..."
apt-get update
apt-get install -y python3-venv python3-pip avahi-daemon wlr-randr chromium curl

echo "==> Enabling mDNS for ${HOSTNAME_LOCAL}.local..."
if [ "${HOSTNAME_LOCAL}" != "${CURRENT_HOSTNAME}" ]; then
  hostnamectl set-hostname "${HOSTNAME_LOCAL}"
fi
systemctl enable --now avahi-daemon

echo "==> Enabling desktop autologin for keyboardless boot..."
if command -v raspi-config >/dev/null 2>&1; then
  raspi-config nonint do_boot_behaviour B4 || true
fi

echo "==> Copying NixFrame to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}"
cp -r . "${INSTALL_DIR}"
chown -R "${TARGET_USER}:${TARGET_USER}" "${INSTALL_DIR}"

echo "==> Creating Python virtualenv..."
sudo -u "${TARGET_USER}" python3 -m venv "${INSTALL_DIR}/.venv"
sudo -u "${TARGET_USER}" "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip
sudo -u "${TARGET_USER}" "${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt"

echo "==> Installing systemd service..."
sed "s/User=pi/User=${TARGET_USER}/" "${INSTALL_DIR}/deploy/nixframe.service" > /etc/systemd/system/nixframe.service
systemctl daemon-reload
systemctl enable --now nixframe.service

echo "==> Creating kiosk launcher script..."
cat > "${INSTALL_DIR}/deploy/launch_kiosk.sh" <<EOF
#!/usr/bin/env bash
# Wait until local NixFrame server is responding before opening Chromium
for _ in \$(seq 1 30); do
  if curl -sf "http://127.0.0.1:${PORT}/api/display/state" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

exec chromium \\
  --kiosk \\
  --noerrdialogs \\
  --disable-infobars \\
  --no-first-run \\
  --check-for-update-interval=31536000 \\
  --overscroll-history-navigation=0 \\
  --autoplay-policy=no-user-gesture-required \\
  "http://127.0.0.1:${PORT}/display"
EOF
chmod +x "${INSTALL_DIR}/deploy/launch_kiosk.sh"
chown "${TARGET_USER}:${TARGET_USER}" "${INSTALL_DIR}/deploy/launch_kiosk.sh"

echo "==> Configuring Wayland (labwc) autostart..."
USER_HOME=$(eval echo "~${TARGET_USER}")
LABWC_DIR="${USER_HOME}/.config/labwc"
mkdir -p "${LABWC_DIR}"
cat > "${LABWC_DIR}/autostart" <<EOF
${INSTALL_DIR}/deploy/launch_kiosk.sh &
EOF
chown -R "${TARGET_USER}:${TARGET_USER}" "${USER_HOME}/.config"

echo ""
echo "Done! Reboot the Pi to boot directly into NixFrame with no keyboard/mouse needed."
echo "Admin UI: http://${HOSTNAME_LOCAL}.local:${PORT}"
echo "Default Admin Password: nixframe"
