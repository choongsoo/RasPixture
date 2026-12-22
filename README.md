# NixFrame — Raspberry Pi 4 Photo & Video Frame Client

A lightweight, self-contained digital photo (and video) frame client designed for a **headless Raspberry Pi 4**—display only, with no keyboard, mouse, or touchscreen attached.

---

## Features

- **Auto-Boot Kiosk Mode:** Launches fullscreen at boot into your configured slideshow—or, on first boot, shows a **First-Time Setup** screen with the remote Web UI URLs (`http://<hostname>.local:8420` based on your Pi's configured hostname, e.g., `http://nixframe.local:8420`, plus its LAN IP).
- **Optional Touch Display UI:** If Raspberry Pi detects a connected touch screen (via Linux input capabilities), NixFrame automatically offers **Configure on This Screen** during setup and enables an on-screen tap overlay during playback to pause/skip, open full touch-friendly Settings (`/touch` with a built-in on-screen keyboard), or reboot the Pi—while keeping the remote Web UI available.
- **Mobile-First Remote Web UI:** Password-protected settings organized into clean mobile-style categories (**Frame**, **Gallery**, **Settings**, **System**), accessible from any phone or computer on your network, with slideshow gallery browsing, jump-to-slide control, and Raspberry Pi reboot support. Default password is **`nixframe`**.
- **Photo & Video Sources:**
  - **Nixplay Cloud Account:** Connects to Nixplay (`/v3/playlists` + `/v3/playlists/{id}/slides`), rate-limits downloads cleanly, fails fast on errors, and caches media locally for offline playback.
  - **Local Folder:** Reads photos & videos (`.jpg`, `.png`, `.webp`, `.mp4`, `.m4v`, `.webm`, `.mov`) from a local directory (e.g., synced via `rclone` or Syncthing).
  - **Demo Mode:** Generates sample images in multiple aspect ratios for quick testing.
- **Slideshow, Fit Modes & Video Volume:** 9 GPU-accelerated transitions (`crossfade`, `ken-burns`, `slide-left/right/up`, `zoom-in/out`, `blur`, `flip`, `random`), 3 aspect-ratio fit modes (`blur-fill`, `contain`, `cover`), and video playback with configurable volume (`0–100%`).
- **Clock & Date Overlay:** Independent time/date toggles with 4 visual styles (`Minimal`, `Frosted Pill`, `Editorial`, `Bold`) and 5 placements.
- **Monthly Calendar & Weather Panel:** Optional monthly calendar taking a configurable percentage (`15–50%`) of the screen (left/right in landscape, top/bottom in portrait) with custom font, size, weight, style, week start (Sunday/Monday), and colors. When enabled, Weather can share the panel with free, open-source sources (`Open-Meteo`, `MET Norway`, `NOAA / NWS`, or `wttr.in` — no API keys required), 1–4 hour refresh intervals, selectable current & up to 7-day forecast metrics (icons, conditions, temperatures, high/low, wind, humidity, and US AQI).
- **Time-Based Screen Power & Telemetry:** Schedule HDMI sleep/wake (`wlr-randr`, `ddcutil`, `cec-client`, or software blanking) and monitor real-time CPU, RAM, storage, thermals, and program logs.

---

## Part 1: Prepare the Raspberry Pi 4 (From Scratch)

### Hardware Needed
- **Raspberry Pi 4 Model B** (2 GB or 4 GB RAM recommended)
- **microSD card** (32 GB or 64 GB **High-Endurance** recommended for 24/7 operation)
- **Official 5.1V / 3A USB-C power supply**
- **Micro-HDMI to HDMI cable** connected to your monitor or TV
- Optional: Passive aluminum heatsink case

### Step 1: Flash Raspberry Pi OS
1. Download and open **Raspberry Pi Imager** on your Mac or PC.
2. Select:
   - **Device:** `Raspberry Pi 4`
   - **Operating System:** **Raspberry Pi OS (64-bit)** *(the standard **Desktop** edition — Bookworm or newer, NOT Lite, since Chromium kiosk uses Wayland/Desktop)*
   - **Storage:** Your microSD card
3. Click **Next** and choose **Edit Settings** (OS Customisation):
   - **Hostname:** Choose any hostname you like (this is configurable and determines your Web UI address `http://<hostname>.local:8420`—for example, setting `nixframe` gives `http://nixframe.local:8420`)
   - **Username & Password:** e.g. `pi` and a strong SSH password
   - **Wireless LAN:** Enter your Wi-Fi SSID, password, and country *(or plug in Ethernet)*
   - **Services tab:** Enable **SSH** (`Use password authentication` or your SSH public key) so you can configure the Pi remotely without plugging in a keyboard or mouse.
4. Flash the card, insert it into the Raspberry Pi 4, connect the HDMI display, and plug in power.
5. Wait ~1–2 minutes for first boot to finish.

---

## Part 2: Install NixFrame & Enable Automatic Boot

From your Mac or PC, connect to the Pi over SSH using your chosen `<hostname>` (examples below use `nixframe` as the hostname):

### Step 2: Copy the Program onto the Raspberry Pi
**Option A — Copy directly from your Mac/PC via `rsync` or `scp`:**
```bash
rsync -av --exclude data --exclude .venv --exclude __pycache__ \
  /path/to/nixplay/ pi@<hostname>.local:~/nixplay/
# Example with hostname "nixframe":
# rsync -av --exclude data --exclude .venv --exclude __pycache__ /path/to/nixplay/ pi@nixframe.local:~/nixplay/
```

**Option B — Clone from Git on the Pi over SSH:**
```bash
ssh pi@<hostname>.local   # e.g., ssh pi@nixframe.local
sudo apt-get update && sudo apt-get install -y git
git clone <your-git-repo-url> ~/nixplay
cd ~/nixplay
# Optional: switch to the video branch if using album video playback
# git checkout video
```

### Step 3: Run the Automated Setup Script
SSH into the Pi (if not already connected) and run [deploy/setup_pi.sh](file:///Users/clee/Downloads/nixplay/deploy/setup_pi.sh):

```bash
ssh pi@<hostname>.local   # e.g., ssh pi@nixframe.local
cd ~/nixplay
sudo bash deploy/setup_pi.sh
sudo reboot
```

*(By default, `setup_pi.sh` keeps the hostname you chose when installing Raspberry Pi OS. If you ever want to change it during setup, pass `sudo HOSTNAME_LOCAL=myframe bash deploy/setup_pi.sh`, or change it later with `sudo hostnamectl set-hostname <new-name>` / `server.hostname` in `data/config.json`.)*

### What `deploy/setup_pi.sh` Configures for Auto-Boot
1. **System packages:** Installs `python3-venv`, `avahi-daemon` (mDNS for `<hostname>.local`), `wlr-randr` (Wayland HDMI power control), `chromium`, `curl`, and `wtype` (Wayland cursor hiding).
2. **Hostname & mDNS:** Enables `avahi-daemon` so the Web UI is reachable at `http://<hostname>.local:8420` (for example, `http://nixframe.local:8420`), keeping the hostname configured during OS installation unless overridden.
3. **Desktop Autologin:** Runs `raspi-config nonint do_boot_behaviour B4` so the Pi boots straight into the Wayland desktop with no keyboard or mouse needed.
4. **Python Environment & `systemd` Service:** Copies NixFrame to `/opt/nixframe`, creates `/opt/nixframe/.venv`, installs `requirements.txt`, and enables [nixframe.service](file:///Users/clee/Downloads/nixplay/deploy/nixframe.service) to start `main.py` automatically on every boot (and restart if it ever exits).
5. **Kiosk Autostart & Cursor Hiding:** Creates `/opt/nixframe/deploy/launch_kiosk.sh` and registers it in `~/.config/labwc/autostart` along with a `HideCursor` + `WarpCursor` binding in `~/.config/labwc/rc.xml`. On login, it waits for `http://127.0.0.1:8420/api/display/state` to respond, triggers `wtype` to hide/park the cursor, and launches Chromium in fullscreen `--kiosk` mode at `/display` with `--password-store=basic` (so autologin never pops up a keyring authentication prompt) and `--autoplay-policy=no-user-gesture-required` (so video audio works automatically).

> **Optional display power tools:** If your monitor supports hardware DDC/CI sleep or your TV uses HDMI-CEC instead of Wayland `wlr-randr`, install `sudo apt-get install -y ddcutil` (and add your user to the `i2c` group) or `sudo apt-get install -y cec-utils`, then select that backend in **Settings › Screen Schedule & Power**.

---

## Part 3: First-Time Remote Setup

1. After `sudo reboot`, the HDMI display automatically shows the **First-Time Setup** screen with its remote access URLs (e.g., `http://<hostname>.local:8420`—such as `http://nixframe.local:8420`—and its LAN IP).
2. Open that URL in a browser on your phone or laptop.
3. Sign in with the default admin password: **`nixframe`**.
4. Open **Settings**:
   - **Security & Access:** Change the default admin password.
   - **Photo & Video Source:** Select **Nixplay**, **Local Folder**, or **Demo**, enter your credentials, and tap **Test Nixplay Login & List Playlists**.
   - **Sync & Filtering / Slideshow / Video / Clock / Screen Schedule:** Customize as desired.
5. Tap **Save** in the top bar—the Pi display immediately transitions from the setup screen into your slideshow, and every future reboot will boot straight into your configured slideshow.

---

## Part 4: Testing Locally on Mac / Linux

```bash
pip install -r requirements.txt
python3 main.py
```

- **Remote Control Web UI:** `http://localhost:8420` (default password: `nixframe`)
- **Fullscreen Slideshow View:** `http://localhost:8420/display` (or `/display?preview=1` to bypass the first-boot screen; press `Space` or `→` to advance manually)
- **Run Tests:**
  ```bash
  python3 -m unittest discover -s tests -v
  ```

---

## Maintenance & Troubleshooting on the Pi

```bash
# Check NixFrame backend service status
sudo systemctl status nixframe

# Watch live service logs
journalctl -u nixframe -f

# Restart after editing or pulling updates
sudo systemctl restart nixframe
```

You can also view real-time CPU, RAM, disk usage, SoC temperature, and live program logs directly from your phone in the **System** tab of the Web UI.
