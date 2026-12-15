PRECIOUS METALS DIGITAL SIGNAGE
================================

FIRST TIME SETUP:
1. Extract the complete release folder to a permanent location
2. Place your video/image files in the /videos/ folder
3. Double-click PreciousMetalsSignage-vX.Y.Z.exe
4. Click the gold coin icon in the Windows system tray (or open http://localhost:5000/admin)
5. Use Identify to flash monitor numbers on each screen, then select the showroom monitor
6. Add media to the playlist; the native display window and playback start automatically
7. Double-click windows/install-startup.cmd to start automatically after Windows logon

DAILY USE:
1. Sign into Windows (automatic Windows login is optional)
2. The scheduled task starts the app after 20 seconds
3. The borderless WebView2 display opens on the selected monitor and starts playing
4. Use the system tray icon to Open Admin, Move Display, Show/Hide Display, Identify Monitors, or Quit
5. Closing the display window (Alt+F4) only hides it; use Show Display in the tray to bring it back, and Quit in the tray to exit
6. Shutting down or restarting Windows closes the app normally
7. Open http://localhost:5000/admin on this PC (or http://<PC-IP>:5000/admin from any other device on your network) to manage media and settings

ADDING NEW MEDIA:
1. Copy .mp4, .webm, .mov, .jpg, .png, .webp, or .gif files into the /videos/ folder
2. They will appear in the admin panel under the Playlist selector
3. Click "Add" or "Add All" to include them in the playlist

MONITOR SETUP:
- Monitor 1 is the Windows main display; the others are numbered left to right (a TV to the right of the main display is Monitor 2)
- Use Identify in the admin panel or system tray to flash native numbers on every screen
- Switching monitors moves the live display window immediately without restarting
- If the showroom TV is powered off or HDMI is reconnected, the display automatically returns to the configured monitor

TROUBLESHOOTING:
- The admin panel and display work completely offline (all UI libraries are bundled locally)
- If prices aren't updating, check your internet connection; cached prices stay visible with a warning icon
- The daily change is measured against the previous trading day's settlement; after 6 pm Eastern it already counts toward the next trading day, as Yahoo does
- Price/chart failures never stop the local media loop
- Check signage.log for error details
- Health check: http://localhost:5000/api/health

FILES:
- PreciousMetalsSignage-vX.Y.Z.exe   The application
- signage.db                         Database (auto-created on first run, WAL mode)
- signage.log                        Log file (auto-created on first run)
- webview-data/                      WebView2 local storage (auto-created on first run)
- videos/                            Place media files here
- windows/                           Automatic startup installer/remover
