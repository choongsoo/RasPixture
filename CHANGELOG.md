# RasPixture Changelog

All notable changes to **RasPixture** are documented in this file. The Web UI Software Updates screen reads this file to show what each update provides.

## v1.1.1 — 2026-12-22
- **Instant Live Display UI Updates:** Fixed photo captions showing an empty box when toggled on, ensured Calendar/Weather/Panel Date-Time autoscaling always runs after font/field/orientation changes, and applied `ken-burns` transition toggles immediately to the active slide.
- **Weather Location & Unit Refresh Fix:** Immediately invalidates stale weather data when changing location, provider, or units, and fixed a background trigger race in weather and sync loops.
- **Stable Slideshow Playback on UI Saves:** Pure UI setting changes (clock, date, calendar, weather, captions) no longer reshuffle or shift the active slide; playlist updates now preserve the active slide by ID or advance cleanly if filtered out.
- **Reliable Display WebSocket Watchdog:** Added a client-side 30s ping/pong heartbeat and automatic reconnect on `/display` so live setting changes never stall after display sleep/wake.
- **Reliability & Resource Cleanup:** Fixed SQLite connection leaks (now explicitly closed with WAL mode), closed temporary HTTP sessions after photo sync/tests and shutdown, added thread-safety locks to config/weather/holiday caches, removed per-request config deep copies in auth middleware, and hardened HTML escaping and save error handling across the UI.

## v1.1.0 — 2026-12-22
- **Major CPU & GPU Optimization:** Fixed an infinite WebSocket `now_playing` echo loop that caused high Chromium and Python CPU usage on Raspberry Pi.
- **Smoother Raspberry Pi Display:** Replaced full-screen real-time CSS `blur(28px)` backgrounds with tiny pre-rendered blurred thumbnails (`/photos/blur/`), removed expensive `backdrop-filter` blurs on overlays, throttled clock DOM updates, and added native Wayland + GPU flags for Chromium kiosk mode.
- **Faster Python Backend:** Cached local git version metadata, media cache size scans, touch hardware detection, and LAN IP lookups; bounded concurrent Pillow thumbnail generation.
- **Manual Sync & Sync Log:** Added a **Force Sync Now** button and live **Sync Log** inside **Settings › Sync & Filtering** showing whether new photos were downloaded and listing newly added items.
- **Streamlined Software Updates:** Simplified update settings (removed manual GitHub repo fields, set check frequency to Daily / Weekly / Monthly) and added this built-in changelog viewer.

## v1.0.0 — 2026-12-22
- **Initial RasPixture Release:** Renamed project from NixFrame to RasPixture with headless Raspberry Pi 4 Wayland kiosk setup and mobile-first Web UI.
- **Photo & Video Sources:** Added built-in support for **Google Photos** (Shared Album links) and **Apple Photos** (iCloud Shared Albums) alongside **Nixplay**, **Local Folder**, and **Demo Art**.
- **Slideshow Gallery & Live Preview Studio:** Added thumbnail gallery with full-screen lightbox and jump-to-slide remote control, plus an interactive Live Display Preview Studio with detected display aspect ratio and unsaved-draft protection.
- **Calendar, Weather & Holidays Panel:** Added independent Monthly Calendar, Weather (Open-Meteo, MET Norway, NOAA/NWS, wttr.in + US AQI), Panel Date/Time, and multi-country + religious holiday highlighting.
- **Automatic & Manual Updates:** Added safe atomic GitHub updates with backup, data preservation, health checks, and automatic rollback.
