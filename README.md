# RasPixture — Self-Hosted Digital Photo & Video Frame for Raspberry Pi

**RasPixture** is a lightweight, self-contained digital photo and video frame built for **Raspberry Pi 4** (and testable locally on macOS or Linux). Designed for headless, keyboardless operation, it boots straight into a fullscreen Wayland kiosk slideshow while giving you a mobile-first **Web UI** (plus an optional **Touchscreen UI**) to manage everything from your phone or computer.

---

## Features

- **Auto-Boot Headless Kiosk:** Boots straight into your slideshow with zero keyboard or mouse required. On first boot, the display shows a **First-Time Setup** screen with your local network URL (`http://<hostname>.local:8420` and LAN IP).
- **Flexible Photo & Video Sources (one active source at a time):**
  - **Nixplay Cloud Account:** Syncs playlists/albums locally (photos & videos) with polite rate limiting and offline playback.
  - **Google Photos:** Syncs photos & videos directly from any Google Photos **Shared Album Link** (`https://photos.app.goo.gl/...`) with zero Google Cloud API keys or OAuth setup.
  - **Apple Photos (iCloud):** Syncs photos & videos directly from any **Apple iCloud Shared Album** (`https://www.icloud.com/sharedalbum/#...`) with zero Apple ID passwords or 2FA prompts.
  - **Local Folder:** Displays images (`.jpg`, `.png`, `.webp`, `.bmp`) and videos (`.mp4`, `.m4v`, `.webm`, `.mov`) from any local folder—great with `rclone`, Syncthing, Samba, or a USB drive.
  - **Demo Mode:** Generates multi-aspect-ratio sample artwork so you can test transitions, fit modes, and layouts immediately.
- **Slideshow Gallery & Remote Control:** Browse thumbnails of all items currently selected for the slideshow, filter/search photos & videos, see which slide is **LIVE** on the frame, preview full-screen, and tap **Show on Frame** to jump directly to any item.
- **Independent Calendar, Weather & Panel Date/Time:**
  - Enable **Monthly Calendar**, **Weather**, or both independently in a shared side panel (Left/Right in landscape) or top/bottom band (Top/Bottom in portrait) taking `15–50%` of the display.
  - Optional **Date & Time** block inside the same panel whenever Calendar or Weather is active.
  - Full typography & color customization (font family, size, weight, style, text/accent/holiday/background colors, opacity, week start Sunday/Monday, week numbers).
  - **Holiday Highlighting:** Highlight public holidays from **23 countries** (multi-select) and **6 religious/cultural traditions** (Christian, Islamic, Jewish, Hindu, Buddhist, Lunar/East Asian) with optional monthly holiday names beneath the calendar.
  - **Free, Keyless Weather:** Choose from **Open-Meteo** (recommended, global + Air Quality), **MET Norway / Yr**, **NOAA / NWS** (US), or **wttr.in**, with 1–4 hour refresh intervals, per-metric toggles (icons, condition, current temp, H/L, wind, humidity, US AQI), and an auto-scaling 1–7 day forecast.
- **Interactive Live Preview Studio (No Save Required):** Experiment freely with settings before saving. Automatically detects the host display's aspect ratio (and lets you test `16:9`, `16:10`, `4:3`, `3:2`, `5:4`, `21:9`, `1:1` in **Landscape** or **Portrait**) with live Quick Tweaks and a clear **Unsaved Changes** banner until you click **Save**.
- **Transitions, Fit Modes & Orientation:** 9 GPU-accelerated transitions (`crossfade`, `ken-burns`, `slide-left/right/up`, `zoom-in/out`, `blur`, `flip`, `random`), 3 aspect-ratio fit modes (`blur-fill`, `contain`, `cover`), 0°/90°/180°/270° rotation, video volume control, and independent overlay Clock & Date styles.
- **Automatic & Manual GitHub Updates:** Check a public GitHub repository for new commits or releases directly from the Web UI, inspect changelogs, and install updates safely—preserving your `data/` and `.venv/`, running a health check with automatic rollback on error, and restarting RasPixture cleanly.
- **Display Power Scheduling & Telemetry:** Automatically sleep/wake the HDMI monitor (`wlr-randr`, `ddcutil`, `cec-client`, or software blanking) on a weekly schedule, monitor real-time CPU, RAM, disk, temperature, and live diagnostic logs, and reboot the Pi remotely.
- **Optional Touchscreen UI (`/touch`):** Automatically detects Linux touchscreen hardware, enabling tap-to-control playback overlays and a touch-friendly settings view with a built-in on-screen keyboard.

---

## Installation

### Option 1: Raspberry Pi 4 (Recommended Production Setup)

#### Hardware Needed
- **Raspberry Pi 4 Model B** (2 GB or 4 GB RAM recommended)
- **microSD card** (32 GB or 64 GB **High-Endurance** recommended for 24/7 use)
- **Official 5.1V / 3A USB-C power supply**
- **Micro-HDMI to HDMI cable** connected to your monitor or TV
- Optional: Passive heatsink case or USB/DSI touchscreen

#### Step 1: Flash Raspberry Pi OS
1. Open **Raspberry Pi Imager** on your computer.
2. Choose:
   - **Device:** `Raspberry Pi 4`
   - **OS:** **Raspberry Pi OS (64-bit) Desktop** *(Bookworm or newer — do NOT use Lite, as Chromium kiosk requires the Wayland desktop)*
   - **Storage:** Your microSD card
3. Click **Edit Settings** (OS Customisation):
   - **Hostname:** Choose any hostname (e.g., `raspixture` → your Web UI will be at `http://raspixture.local:8420`)
   - **Username & Password:** e.g., `pi` + a strong SSH password
   - **Wireless LAN:** Configure your Wi-Fi credentials & country *(or connect Ethernet)*
   - **Services:** Enable **SSH** so you can install RasPixture without a keyboard or mouse
4. Flash the card, insert it into the Pi, connect HDMI and power, and wait ~1–2 minutes for first boot.

#### Step 2: Get RasPixture onto the Pi
Connect over SSH and clone from GitHub:
```bash
ssh pi@<hostname>.local
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/choongsoo/RasPixture.git ~/raspixture
cd ~/raspixture
```
*(Or copy a local folder over with `rsync -av --exclude data --exclude .venv --exclude __pycache__ ./ pi@<hostname>.local:~/raspixture/`.)*

#### Step 3: Run the Automated Setup Script
```bash
cd ~/raspixture
sudo bash deploy/setup_pi.sh
sudo reboot
```

> **Tip:** `setup_pi.sh` keeps your OS hostname by default. To override it during setup, run `sudo HOSTNAME_LOCAL=myframe bash deploy/setup_pi.sh`.

#### What `deploy/setup_pi.sh` Configures
1. Installs `python3-venv`, `avahi-daemon` (`.local` mDNS), `wlr-randr`, `chromium`, `curl`, and `wtype`.
2. Enables desktop autologin (`raspi-config nonint do_boot_behaviour B4`).
3. Copies RasPixture to `/opt/raspixture`, creates `/opt/raspixture/.venv`, installs `requirements.txt`, and enables `raspixture.service` (`systemd`, `Restart=always`).
4. Grants passwordless `sudo` specifically for `systemctl reboot`, `systemctl restart raspixture.service`, and `reboot` so Web UI reboots and software updates work cleanly.
5. Configures Wayland (`labwc`) autostart and cursor hiding (`HideCursor` + `WarpCursor`), launching Chromium in `--kiosk` mode at `http://127.0.0.1:8420/display` with `--password-store=basic` and `--autoplay-policy=no-user-gesture-required`.

> **Optional hardware power backends:** Install `sudo apt-get install -y ddcutil` (and add your user to the `i2c` group) for monitor DDC/CI sleep, or `sudo apt-get install -y cec-utils` for TV HDMI-CEC sleep, then choose the backend in **Settings › Screen Schedule & Power**.

---

### Option 2: Run Locally on Mac or Linux (Testing / Development)

```bash
git clone https://github.com/choongsoo/RasPixture.git
cd RasPixture
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 main.py
```

- **Web Control UI:** `http://localhost:8420` (default password: **`raspixture`**)
- **Fullscreen Display View:** `http://localhost:8420/display` (or `/display?preview=1` to bypass the first-time setup screen; press `Space` / `→` / `←` to step slides)
- **Simulate Touch UI on Desktop:** `http://localhost:8420/display?touch=1` or `http://localhost:8420/touch?touch=1`
- **Run Automated Tests:**
  ```bash
  python3 -m unittest discover -s tests -v
  ```

---

## How to Use RasPixture

### First-Time Setup & Login
1. After booting the Pi, the monitor displays the **First-Time Setup** screen with your Web UI addresses (e.g., `http://raspixture.local:8420` and its LAN IP).
2. Open that URL from any phone or computer on the same network.
3. Log in with the default admin password: **`raspixture`**. *(Admin sessions automatically sign out after 5 minutes of inactivity for security.)*
4. Configure your photo source, display options, and change the default password, then tap **Save**. The Pi display immediately switches from the setup screen into your slideshow.

---

### Web UI Navigation

#### 1. Frame Tab (Home)
- **Quick Actions:** Trigger **Sync Now**, toggle **Screen On / Off**, or open the **Live Display Preview Studio**.
- **Status Cards:** Tap **Playlist / Cached** to jump straight to the Gallery; check current power state, last sync time, and network URL.
- **Live Frame View:** Shows what is currently displayed on the monitor in real time (matched to your display's aspect ratio) with **Prev / Next** remote skip controls.

#### 2. Gallery Tab
- View a fast thumbnail grid of every photo and video currently selected for your slideshow (respecting your active source, recent-N limit, sort order, and video filter).
- Highlights the slide currently playing on the frame with a **`LIVE`** badge.
- Search by title, filename, or date, and filter by **All / Photos / Videos**.
- Tap any tile to open the **Full-Screen Lightbox** (with keyboard/swipe navigation, video playback, dimensions/date info, and a **Show on Frame** button that jumps the live display directly to that slide).

#### 3. Interactive Live Display Preview Studio
- Tap **Preview** in the top bar (or **Preview Draft** on the unsaved-changes banner) at any time to play with slideshow, clock, calendar, holiday, and weather settings **without saving**.
- **Unsaved Draft Protection:** Whenever you make edits, a clear amber banner reminds you that changes are temporary and not permanent until you click **Save** (with one-tap **Preview Draft**, **Discard**, and **Save**).
- **Aspect Ratios & Orientation:** Automatically uses your display's **Detected** aspect ratio, and lets you test `16:9`, `16:10`, `4:3`, `3:2`, `5:4`, `21:9`, and `1:1` in both **Landscape** and **Portrait**.
- **Quick Tweak Drawer:** Toggle and adjust fit mode, transitions, captions, clock/date, panel size/position/fonts/colors, holidays, and weather fields side-by-side with live instant feedback.

#### 4. Settings Tab
- **Photo & Video Source:** Choose a single active source (**Nixplay**, **Google Photos**, **Apple Photos**, **Local Folder**, or **Demo Art**)—only one source is active at a time. Each source includes built-in setup instructions and a live **Test** button right in the Web UI (see detailed steps below).
- **Sync & Filtering:** Set sync frequency (1h–24h), polite download rate limit, item count limit (Recent 25–500 or All), and playback order (`Newest`, `Oldest`, `Shuffle`, `Album order`).
- **Slideshow & Transitions:** View your **Detected Display Aspect Ratio**, set slide duration, transition effect & speed, monitor rotation (`0°`, `90°`, `180°`, `270°`), aspect-ratio fit mode (`Blur Fill`, `Fit / Letterbox`, `Fill / Crop`), background color, and photo captions.
- **Video & Audio:** Enable/disable album videos and adjust playback volume (`0–100%`).
- **Clock & Date Overlay:** Floating clock/date directly over photos with independent toggles, 4 styles (`Minimal`, `Frosted Pill`, `Editorial`, `Bold`), 5 placements, and 12h/24h & date formats.
- **Calendar & Weather:**
  - Enable **Monthly Calendar**, **Weather**, or both independently, plus optional **Panel Time** and **Panel Date** inside the shared panel.
  - Configure shared panel real estate (`15–50%`), position (`Left/Right` in landscape, `Top/Bottom` in portrait), font family/size/weight/style, and colors/opacity.
  - **Calendar Options & Holidays:** Choose Sunday/Monday week start, adjacent days, weekend tint, week numbers, and **Highlight Holidays** across any combination of 23 countries and 6 religious/cultural traditions (plus customizable holiday color and monthly holiday name list).
  - **Weather:** Enter a city, `City, State`, ZIP code, or `lat,lon`; choose from 4 free/open-source providers (**Open-Meteo**, **MET Norway**, **NOAA / NWS**, **wttr.in**); set imperial/metric units and 1–4 hour refresh frequency; test live before saving; and toggle individual current weather and 1–7 day forecast metrics (icons, conditions, temperatures, H/L, wind, humidity, US AQI).
- **Screen Schedule & Power:** Set daily On/Off times and active weekdays, pick the Pi power backend (`auto`, `wlr-randr`, `ddcutil`, `cec`, `software`), or manually force Screen On/Off, re-show the First-Time Setup screen, or reboot the Pi.
- **Software Updates:** Configure your public GitHub repository (`owner/repo` or URL), choose **Branch** (latest commits) or **GitHub Releases** (stable version tags), manually **Check for Updates** / **Install Update Now**, or enable **Automatic Updates** (with an option to only auto-install while the screen is asleep).
- **Security & Access:** Change the admin password, view local network URLs, or log out.

#### 5. System Tab
- Live 2-second telemetry for **CPU**, **RAM**, **Disk / Media Cache**, **SoC Temperature**, **Uptime**, **Display Output resolution/ratio**, and **Touch Display** status.
- Filterable, downloadable **Program Log** (`INFO`, `WARNING`, `ERROR`) for diagnosing photo sync, weather, or update issues without SSH.

---

## Setting Up Photo & Video Sources

Only **one** photo/video source can be active at a time in **Settings › Photo & Video Source**. Switching sources updates the slideshow automatically after you click **Save**.

### Google Photos (Shared Album Link — No API Key Required)
1. Open **Google Photos** on your phone or at `https://photos.google.com`.
2. Open the album you want to display (or create a new album and add photos/videos to it).
3. Tap **Share** → **Create link** (make sure link sharing is enabled) and copy the `https://photos.app.goo.gl/...` URL.
4. In RasPixture Web UI, go to **Settings › Photo & Video Source**, choose **Google Photos (Shared Album Link)**, paste the link, and tap **Test Google Photos Album**.
5. Tap **Save**. Any new photos or videos added to that shared album (including by invited family members) will sync automatically on your chosen schedule.

### Apple Photos (iCloud Shared Album — No Apple ID Password or 2FA Required)
1. Open the **Photos** app on your iPhone, iPad, or Mac.
2. Go to **Albums** → tap **+** → **New Shared Album** (or open an existing Shared Album) and add photos/videos.
3. Tap the **People** icon (or **… → Shared Album Details**) and turn **Public Website** **ON**.
4. Tap **Share Link** / **Copy Link** to copy the `https://www.icloud.com/sharedalbum/#...` URL.
5. In RasPixture Web UI, go to **Settings › Photo & Video Source**, choose **Apple Photos (iCloud Shared Album)**, paste the link, and tap **Test Apple Shared Album**.
6. Tap **Save**. New photos and videos added to the Shared Album will sync automatically on your schedule.

### Nixplay Cloud Account
1. In **Settings › Photo & Video Source**, choose **Nixplay Cloud Account**.
2. Enter your Nixplay email and password, tap **Test Nixplay Login & List Playlists**, tap the playlist you want, and tap **Save**.
3. If Cloudflare blocks direct login, paste your browser `Cookie` or `Bearer` token into the optional fallback field.

### Local Folder
1. Choose **Local Folder** and set the directory path (default `data/local_photos`).
2. Sync files into that folder using **Syncthing**, **rclone**, **Nextcloud**, or an **SMB/NFS mount**.

---

## Software Updates (GitHub)

RasPixture can update itself directly from a public GitHub repository via **Settings › Software Updates**:

1. **Zero API Keys Needed:** Uses GitHub's public REST API to check either the latest commit on a branch (e.g., `main`) or the latest GitHub Release tag (`v1.x.y`). If cloned from GitHub, the repository is auto-detected from `git remote origin`; otherwise enter `owner/repo` in Settings.
2. **Safe Atomic Installation:** Downloads a verified GitHub tarball, checks for unsafe archive paths, backs up existing code to `data/.update_backup/`, applies the update while preserving your `data/` (settings, photo/video cache, weather/holiday caches), `.venv/`, and generated `deploy/launch_kiosk.sh`, updates `requirements.txt` if needed, and runs a Python import health check.
3. **Automatic Rollback & Restart:** If dependency installation or the health check fails, RasPixture automatically restores the backup. When successful on Raspberry Pi, `raspixture.service` restarts automatically and connected `/display` kiosks reload into the updated version.

---

## Frequently Asked Questions (FAQ)

### Does RasPixture require any paid API keys or subscriptions?
No. All built-in features—including Google Photos shared albums, Apple iCloud Shared Albums, Local Folder/Demo photos, all 4 weather sources (Open-Meteo, MET Norway, NOAA/NWS, wttr.in), US Air Quality (Open-Meteo Air Quality), public & religious holidays, and GitHub software updates—are 100% free and require no API keys.

### Why does Google Photos use a Shared Album link instead of Google OAuth / API keys?
Google restricted the Google Photos Library API in 2025 so third-party apps can no longer browse existing albums without Google Cloud project setup, OAuth consent screens, and recurring manual picker sessions. Using a Google Photos **Shared Album Link** (`https://photos.app.goo.gl/...`) avoids all API keys and OAuth tokens while letting you (and invited family members) simply drop new photos into one album to update your frame automatically.

### Why does Apple Photos require turning on "Public Website" on a Shared Album?
Apple does not provide an open API for private iCloud Photo Libraries, and scraping iCloud accounts directly breaks frequently due to Apple ID 2FA prompts. Enabling **Public Website** on a dedicated **iCloud Shared Album** exposes a read-only `icloud.com/sharedalbum/#...` webstream that RasPixture can sync reliably without ever storing your Apple ID password or triggering 2FA codes.

### Are Google Photos and Apple iCloud Shared Album links private?
Both links are **unlisted** (they are not indexed publicly, and contain long random tokens), meaning only people who have the exact link can view that album. For best privacy, create a **dedicated album** just for your photo frame rather than sharing your full library, and don't post the link publicly. You can revoke access at any time by turning off link sharing in Google Photos or turning **Public Website** off in Apple Photos.

### Can I enable multiple photo sources at the same time?
No—only **one** photo/video source can be active at a time (**Nixplay**, **Google Photos**, **Apple Photos**, **Local Folder**, or **Demo Art**). Your saved settings for each source are preserved in `config.json`, so you can easily switch back and forth in **Settings › Photo & Video Source** and click **Save** to sync the selected source.

### Do videos work with Google Photos and Apple Photos?
Yes! Make sure **Include Album Videos** is enabled in **Settings › Video & Audio**.
- **Apple iCloud Shared Albums** serve playable video derivatives (`.mp4`/`.mov`) directly through iCloud's webstream, and RasPixture caches them locally for smooth offline playback.
- **Google Photos Shared Albums** play videos whenever Google exposes a direct stream URL on the shared album page. If Google restricts direct video download for a specific clip, RasPixture automatically falls back to caching that video's high-resolution poster thumbnail so your slideshow never breaks.

### What if I want to use Dropbox, Nextcloud, OneDrive, or a home NAS?
Select **Local Folder** in **Settings › Photo & Video Source** and sync your remote library or NAS share into that folder using **Syncthing**, **rclone**, or an **SMB/NFS mount**.

### Why did my Nixplay login test return HTTP 403 or a Cloudflare challenge?
Nixplay does not publish an official public API and occasionally places Cloudflare bot protection in front of its login endpoint. If direct email/password login is blocked, you can sign in via your regular browser, copy your `Cookie` or `Bearer` token into the optional **Session Cookie or Bearer Token** field in **Settings › Photo & Video Source**, and inspect exact HTTP diagnostics in the **System** tab.

### Why use free/open-source weather APIs instead of web scraping?
Web scraping weather websites frequently breaks whenever HTML markup changes or anti-bot/Cloudflare challenges appear. Open-Meteo, MET Norway, NOAA/NWS, and wttr.in provide structured, documented public JSON APIs designed for programmatic use.

### Will updating RasPixture through the Web UI erase my settings or cached photos?
No. The updater only replaces application code (`main.py`, `raspixture/`, `static/`, `deploy/`, `tests/`, `requirements.txt`, `README.md`) while explicitly preserving `data/` (your `config.json`, SQLite index, cached photos/videos, and `version.json`), `.venv/`, and host-generated `deploy/launch_kiosk.sh`.

### What happens if my Wi-Fi goes down?
Your slideshow keeps running uninterrupted from the local pre-scaled photo/video cache in `data/cache/`. Weather and holiday caches also persist on disk (`data/weather_cache.json`, `data/holidays_cache.json`), and RasPixture automatically resumes syncing once Wi-Fi returns.

### How do I reset a forgotten admin password?
SSH into the Pi, edit `/opt/raspixture/data/config.json`, clear the `auth.password_hash` string to `""`, and restart the service (`sudo systemctl restart raspixture`). RasPixture will regenerate the default password **`raspixture`** on startup.

### Why isn't there a mouse cursor on the Raspberry Pi display?
RasPixture intentionally hides the cursor on `/display` (both via CSS and `labwc` `HideCursor` + `WarpCursor`) so your monitor looks like a real wall frame. All administration is meant to happen remotely from your phone/computer or via an attached touchscreen.

### Will running a Raspberry Pi 24/7 wear out my microSD card?
RasPixture is designed to be gentle on SD cards: images are resized once on sync (not rewritten continuously), logs stay in an in-memory ring buffer rather than constantly writing to disk, and weather/holiday responses are cached conservatively (1–4 hours for weather, 30 days for holidays). Using a **High-Endurance** microSD card is still strongly recommended.

### How do I manage the service or view logs over SSH?
```bash
sudo systemctl status raspixture
journalctl -u raspixture -f
sudo systemctl restart raspixture
```

### Can I use a vertical (portrait) monitor or an older 4:3 display?
Yes! RasPixture automatically detects your display's aspect ratio for settings and previews, supports `0°`, `90°`, `180°`, and `270°` rotation, automatically swaps portrait image cache dimensions, and switches the Calendar/Weather panel between a left/right sidebar (landscape) and a top/bottom band (portrait).

### How can I preview layout changes without disturbing the live frame?
Use the **Preview** button in the Web UI. You can tweak slideshows, fonts, colors, calendar/weather placement, holidays, and aspect ratios live in the Preview Studio without saving—nothing touches the Raspberry Pi display until you click **Save**.

---

## Credits

This project was vibe-coded using **Google Antigravity**.
