# Precious Metals Digital Signage

Free, self-hosted digital signage system for precious metals shops. Native borderless WebView2 display window + live price ticker + price charts + browser admin panel. Zero API costs, fully offline-ready UI.

## In Action

Running in a real showroom: a TV on the shop floor shows the signage, while a counter monitor runs the admin panel.

| Showroom TV — gold price chart slide | Showroom TV — video with live ticker |
|---|---|
| ![Showroom TV showing the 1-week gold price chart in CAD](docs/screenshots/showroom-tv-gold-chart.jpg) | ![Showroom TV playing a coin video with the gold/silver/platinum ticker](docs/screenshots/showroom-tv-video-ticker.jpg) |

| Admin panel — playlist & current prices | Admin panel — settings & system log |
|---|---|
| ![Admin panel with Now Playing, playlist and current CAD prices](docs/screenshots/admin-panel-playlist-prices.jpg) | ![Admin panel settings for ticker, chart slides, display and recent logs](docs/screenshots/admin-panel-settings-log.jpg) |

---

## What It Does

A full-screen signage display for a second monitor (or TV) that loops your promo videos and image slides with a live precious metals price ticker along the bottom. Periodically inserts price chart slides between media items. Controlled from a browser-based admin panel and a Windows system tray icon.

- **Native borderless display** — embedded WebView2 window (`pywebview`) with DPI-aware Win32 monitor placement, live monitor switching, and automatic HDMI-reconnect recovery (no Chrome/Edge kiosk profile drama)
- **Windows system tray** — quick access to Open Admin, Move Display (dynamic per-monitor submenu), Show/Hide Display, Identify Monitors, and Quit. Closing the display window (Alt+F4) only hides it; Windows shutdown and logoff are never blocked
- **Native monitor Identify** — instant per-monitor borderless Win32 overlay cards without spawning browser windows
- **Offline-first frontend** — Bootstrap 5, Bootstrap Icons, SortableJS, and Chart.js vendored locally with `?v=` cache-busting
- **Media loop** — drag-and-drop playlist with videos (`.mp4`, `.webm`, `.mov`) and image slides (`.jpg`, `.png`, `.webp`, `.gif`)
- **Live ticker & charts** — Gold, Silver, Platinum, Palladium via Yahoo Finance (`yfinance`), zero API keys, real daily change vs. the previous settlement (including the 6 pm ET evening session), and historically FX-aligned multi-currency charts (CAD, USD, EUR)

## Features

- Native borderless WebView2 display window (`pywebview`) on Windows 10/11
- Per-Monitor V2 DPI-aware Win32 monitor detection and exact physical-pixel placement
- Live monitor switching from `/admin` or the system tray, plus automatic HDMI-reconnect & geometry-drift recovery
- Native Win32 per-monitor Identify overlays
- Windows system tray icon (`Open Admin` / `Move Display` / `Identify Monitors` / `Quit`)
- Dark-theme browser admin panel (`/admin`) reachable on `localhost` and LAN
- Fully vendored frontend dependencies (Bootstrap 5, Bootstrap Icons, SortableJS, Chart.js) with version cache-busting
- Drag-and-drop playlist reordering, image slide duration, and bulk "Add All"
- Real daily change vs. the previous trading day's settlement, using Yahoo's futures session dates (the 6 pm ET evening session counts toward the next trading day)
- Historical per-timestamp FX alignment on charts, and offline cached ticker rendering
- SQLite in WAL mode with serialized `yfinance` access
- Automatic recovery from stalled or unplayable media
- Windows single-instance mutex and scheduled logon-start installer
- Quiet `signage.log`: the 3-second monitor watcher logs a display target only when it changes
- PyInstaller `.exe` packaging for Windows

## Tech Stack

| Layer | Tech |
|-------|------|
| Backend | Python 3.12, Flask, Waitress, APScheduler |
| Native Display & Tray | `pywebview` (WebView2), Win32 `ctypes`, `pystray`, `Pillow` |
| Database | SQLite (WAL mode) |
| Pricing | `yfinance` (Yahoo Finance) |
| Frontend | Vendored Bootstrap 5, Bootstrap Icons, Chart.js, SortableJS |
| Packaging | PyInstaller |

## Quick Start (Windows .exe)

1. Download the Windows zip from [Releases](https://github.com/saschca/precious-metals-signage/releases) and extract the entire folder to a permanent location.
2. Put `.mp4`, `.jpg`, or `.png` files in the included `videos/` folder.
3. Double-click `PreciousMetalsSignage-vX.Y.Z.exe` (uses the built-in Windows Edge WebView2 Runtime).
4. Click the gold coin icon in the Windows system tray (or open `http://localhost:5000/admin`), identify your monitors, and pick the showroom display.
5. Add media to the playlist. Playback and the native display window start automatically.
6. Double-click `windows/install-startup.cmd` once to start signage automatically after Windows logon.

The Windows task waits 20 seconds for the desktop and displays to initialize, refuses duplicate starts, and restarts the app after a failure. Windows must log into a user account before a visible window can open.

To remove automatic startup, run `windows/uninstall-startup.cmd`.

## Monitors and the Display Window

- **Numbering:** Monitor 1 is the Windows main display; the others follow from left to right. Use **Identify** (admin panel or tray) to flash the numbers on every screen. A TV to the right of the main display is Monitor 2.
- **Moving:** picking another monitor in `/admin` or the tray moves the live window at once, without a restart.
- **HDMI recovery:** if the TV is switched off or the cable is replugged, the display returns to the selected monitor within a few seconds.
- **Closing:** Alt+F4 or closing the window only hides the display, so playback control and the admin panel keep running. Bring it back with **Show Display** in the tray or **Show / Move Display** in `/admin`. Quit the app from the tray.
- **Shutdown:** Windows shutdown, restart, and logoff close the app normally. If another program cancels a shutdown, the signage keeps playing.

## Running from Source

```bash
git clone https://github.com/saschca/precious-metals-signage.git
cd precious-metals-signage
pip install -r requirements.txt
python app.py
```

Pass `--headless` (`python app.py --headless`) to run only the HTTP server without opening a native display window or tray icon. Open `http://localhost:5000/admin` in any browser to manage playback and settings.

## Building the .exe

Run `build.bat` on Windows. It creates a versioned EXE bundling templates, vendored static assets, WebView2/pythonnet libraries, and `VERSION`, and copies the startup scripts, `README.txt`, `VERSION`, and empty `videos/` folder into `dist/`.

GitHub Actions runs the Python and Node test suites on Linux and builds the ready-to-deploy Windows zip on `windows-latest`. A `vX.Y.Z` tag publishes that zip as a GitHub release.

## Accessing from the Network

The admin panel and display page work from any device on your LAN (including Safari on iOS/iPadOS). Find your PC's IP (`ipconfig`) and open:

```
http://192.168.x.x:5000/admin    # manage from phone/tablet
http://192.168.x.x:5000/display  # open display on any screen
```

## Configuration

An optional `config.json` next to the `.exe` can override the HTTP port:

| Setting | Default | Description |
|---------|---------|-------------|
| `flask_port` | `5000` | Server port (1–65535) |

All other settings — ticker, currency, chart slides, monitor selection, image duration, mute, and auto-launch — are managed from `/admin` and stored in `signage.db`.

## Project Structure

```
app.py                      # Flask server, API routes, Waitress + WebView2 + tray orchestration
utils/
  db.py                     # SQLite WAL connection helper & schema migrations
  monitors.py               # DPI-aware Win32 monitor enumeration, placement, native Identify overlays
  display_manager.py        # Native WebView2 display window lifecycle & HDMI-reconnect watcher
  tray.py                   # Windows system tray icon (Open Admin / Move Display / Identify / Quit)
  price_fetcher.py          # Serialized yfinance fetcher, previous-close daily change, FX alignment
templates/
  admin.html                # Browser admin panel (offline vendored assets + ?v= cache-busting)
  display.html              # Signage display page (offline vendored Chart.js + ?v= cache-busting)
static/
  vendor/                   # Local Bootstrap 5, Bootstrap Icons + fonts, SortableJS, Chart.js
  js/admin.js               # Admin panel logic
  js/display.js             # Video/image loop + ticker + chart slides
  css/admin.css             # Admin styles
  css/display.css           # Display styles
videos/                     # Drop your video and image files here
windows/                    # Install/remove Windows logon task
tests/                      # Python & Node unit/regression tests
VERSION                     # Semantic version
LICENSE                     # MIT License
```

## License

[MIT](LICENSE)

## Author

Built by [saschca](https://github.com/saschca)
