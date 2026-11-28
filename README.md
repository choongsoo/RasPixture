# NixFrame (Raspberry Pi 4 Photo Frame Client)

A lightweight, self-contained digital photo frame client designed for a **headless Raspberry Pi 4** (display only—no keyboard, mouse, or touchscreen required).

## Key Features

- **Automatic Headless Kiosk Boot:** Automatically launches fullscreen at startup into either the configured slideshow or—on first boot—a **First-Time Setup Screen** displaying the remote Web UI URLs (`http://nixframe.local:8420` + LAN IP) and default password.
- **Password-Protected Remote Web UI:** Control everything from any phone or computer on your network. Ships with a default password (`nixframe`) that can be changed in Settings.
- **Multiple Photo Sources:**
  - **Nixplay Cloud Account:** Reverse-engineered Nixplay web adapter (`nixframe/sync.py`) with local caching so playback continues offline.
  - **Local Folder:** Syncs any local directory (e.g., `rclone`, Syncthing, or SMB share) with EXIF date extraction.
  - **Demo Mode:** Generates sample art in varied aspect ratios for quick testing.
- **Slideshow & Aspect-Ratio Modes:** 9 GPU-accelerated transitions (`crossfade`, `ken-burns`, `slide-left`, `slide-right`, `slide-up`, `zoom-in`, `zoom-out`, `blur`, `flip`) + `random`, plus `blur-fill`, `contain`, and `cover` fit modes.
- **Recent-$N$ Filtering & Scheduling:** Keep the most recent 25/50/100/200/500/all photos, configure sync intervals (1h–24h), and schedule display power on/off (`wlr-randr`, `ddcutil`, `cec-client`, or software blanking).

---

## Quick Start (Test Locally on Mac / Linux)

```bash
pip install -r requirements.txt
python3 main.py
```

1. Open the **Display View**: [http://localhost:8420/display](http://localhost:8420/display) — on first launch it shows the **First-Time Setup** screen with your Web UI URLs.
2. Open the **Remote Admin UI**: [http://localhost:8420](http://localhost:8420)
   - Default password: **`nixframe`** (a banner prompts you to change it).
   - Pick your photo source, transitions, fit mode, and schedule, then click **Save & Apply**—the `/display` screen automatically switches from Setup to your slideshow.

---

## Raspberry Pi 4 Deployment (No Keyboard/Mouse Needed)

On Raspberry Pi OS (Bookworm / Wayland):

```bash
sudo bash deploy/setup_pi.sh
sudo reboot
```

After rebooting, the Pi autologins into Wayland (`labwc`), starts `nixframe.service` on port `8420`, broadcasts `nixframe.local` via Avahi mDNS, and opens Chromium in fullscreen kiosk mode.
