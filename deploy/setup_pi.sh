#!/usr/bin/env bash
set -euo pipefail

# Raspberry Pi OS (Bookworm/Wayland) setup script for headless RasPixture kiosk.
# Run as root or with sudo: sudo bash deploy/setup_pi.sh

INSTALL_DIR="/opt/raspixture"
TARGET_USER="${SUDO_USER:-pi}"
# Use the existing OS hostname by default, or override via HOSTNAME_LOCAL=...
CURRENT_HOSTNAME="$(hostname -s)"
HOSTNAME_LOCAL="${HOSTNAME_LOCAL:-${CURRENT_HOSTNAME}}"
PORT="8420"

echo "==> Installing system dependencies..."
apt-get update
apt-get install -y python3-venv python3-pip avahi-daemon wlr-randr chromium curl wtype

echo "==> Enabling mDNS for ${HOSTNAME_LOCAL}.local..."
if [ "${HOSTNAME_LOCAL}" != "${CURRENT_HOSTNAME}" ]; then
  hostnamectl set-hostname "${HOSTNAME_LOCAL}"
fi
systemctl enable --now avahi-daemon

echo "==> Enabling desktop autologin for keyboardless boot..."
if command -v raspi-config >/dev/null 2>&1; then
  raspi-config nonint do_boot_behaviour B4 || true
fi

echo "==> Copying RasPixture to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}"
cp -r . "${INSTALL_DIR}"
chown -R "${TARGET_USER}:${TARGET_USER}" "${INSTALL_DIR}"

echo "==> Creating Python virtualenv..."
sudo -u "${TARGET_USER}" python3 -m venv "${INSTALL_DIR}/.venv"
sudo -u "${TARGET_USER}" "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip
sudo -u "${TARGET_USER}" "${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt"

echo "==> Installing systemd service..."
sed "s/User=pi/User=${TARGET_USER}/" "${INSTALL_DIR}/deploy/raspixture.service" > /etc/systemd/system/raspixture.service
systemctl daemon-reload
systemctl enable --now raspixture.service

echo "==> Allowing ${TARGET_USER} to reboot the Pi and restart raspixture.service from RasPixture..."
SYSTEMCTL_BIN="$(command -v systemctl || echo /usr/bin/systemctl)"
REBOOT_BIN="$(command -v reboot || echo /sbin/reboot)"
SUDOERS_TMP="$(mktemp)"
cat > "${SUDOERS_TMP}" <<EOF
${TARGET_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} reboot, ${SYSTEMCTL_BIN} restart raspixture.service, ${REBOOT_BIN}
EOF
if command -v visudo >/dev/null 2>&1 && visudo -cf "${SUDOERS_TMP}" >/dev/null 2>&1; then
  install -m 0440 -o root -g root "${SUDOERS_TMP}" /etc/sudoers.d/raspixture-reboot
fi
rm -f "${SUDOERS_TMP}"

echo "==> Creating kiosk launcher script..."
cat > "${INSTALL_DIR}/deploy/launch_kiosk.sh" <<EOF
#!/usr/bin/env bash
# Wait until local RasPixture server is responding before opening Chromium
for _ in \$(seq 1 30); do
  if curl -sf "http://127.0.0.1:${PORT}/api/display/state" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

# Clear unclean-shutdown flags so power loss never triggers a "Restore pages?" popup
PREFS_FILE="\$HOME/.config/chromium/Default/Preferences"
if [ -f "\$PREFS_FILE" ]; then
  sed -i 's/"exited_cleanly":false/"exited_cleanly":true/g' "\$PREFS_FILE" 2>/dev/null || true
  sed -i 's/"exit_type":"Crashed"/"exit_type":"Normal"/g' "\$PREFS_FILE" 2>/dev/null || true
fi

# Trigger labwc HideCursor + WarpCursor after desktop and Chromium window settle
if command -v wtype >/dev/null 2>&1; then
  (
    sleep 2
    wtype -M alt -M logo h -m alt -m logo >/dev/null 2>&1 || true
    sleep 5
    wtype -M alt -M logo h -m alt -m logo >/dev/null 2>&1 || true
  ) &
fi

exec chromium \\
  --kiosk \\
  --ozone-platform-hint=auto \\
  --enable-gpu-rasterization \\
  --ignore-gpu-blocklist \\
  --enable-features=VaapiVideoDecodeLinuxGL \\
  --password-store=basic \\
  --noerrdialogs \\
  --disable-infobars \\
  --disable-session-crashed-bubble \\
  --no-first-run \\
  --no-default-browser-check \\
  --check-for-update-interval=31536000 \\
  --overscroll-history-navigation=0 \\
  --autoplay-policy=no-user-gesture-required \\
  "http://127.0.0.1:${PORT}/display"
EOF
chmod +x "${INSTALL_DIR}/deploy/launch_kiosk.sh"
chown "${TARGET_USER}:${TARGET_USER}" "${INSTALL_DIR}/deploy/launch_kiosk.sh"

echo "==> Configuring Wayland (labwc) autostart & cursor hiding..."
USER_HOME=$(eval echo "~${TARGET_USER}")
LABWC_DIR="${USER_HOME}/.config/labwc"
mkdir -p "${LABWC_DIR}"
python3 - "${LABWC_DIR}/rc.xml" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

rc_path = Path(sys.argv[1])
if rc_path.exists():
    try:
        tree = ET.parse(rc_path)
        root = tree.getroot()
    except ET.ParseError:
        root = ET.Element("labwc_config")
        tree = ET.ElementTree(root)
else:
    root = ET.Element("labwc_config")
    tree = ET.ElementTree(root)

keyboard = root.find("keyboard")
if keyboard is None:
    keyboard = ET.SubElement(root, "keyboard")

existing = None
for kb in keyboard.findall("keybind"):
    if kb.get("key") == "A-W-h":
        existing = kb
        break

if existing is None:
    kb = ET.SubElement(keyboard, "keybind", {"key": "A-W-h"})
    ET.SubElement(kb, "action", {"name": "HideCursor"})
    ET.SubElement(kb, "action", {"name": "WarpCursor", "x": "-1", "y": "-1"})
    try:
        ET.indent(tree, space="  ")
    except AttributeError:
        pass
    tree.write(rc_path, encoding="utf-8", xml_declaration=True)
PYEOF
cat > "${LABWC_DIR}/autostart" <<EOF
${INSTALL_DIR}/deploy/launch_kiosk.sh &
EOF
chown -R "${TARGET_USER}:${TARGET_USER}" "${USER_HOME}/.config"

echo ""
echo "Done! Reboot the Pi to boot directly into RasPixture with no keyboard/mouse needed."
echo "Admin UI: http://${HOSTNAME_LOCAL}.local:${PORT}"
echo "Default Admin Password: raspixture"
