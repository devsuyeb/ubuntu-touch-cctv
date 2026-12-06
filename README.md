# Ubuntu Touch CCTV

Turn an Ubuntu Touch phone (tested on POCO X3 / Halium) into a **screen-off motion-detection CCTV camera** with Telegram alerts, Wi-Fi presence auto-arming, a real-time Web UI, and a 24-hour NVR timeline.

## Features
- **Screen-Off Capture**: Uses `libhybris` (`libcamera.so.1`) + an invisible EGL pbuffer surface—works with the display completely off.
- **Smart Motion Recording**: Pre-buffers 2s in RAM, sends a 10s alert clip to Telegram, then records 30s H.264 + AAC segments while motion continues.
- **Telegram Bot Controls**: Persistent button keyboard (`/menu`) for Arm/Disarm, Home Detection, Snapshots, Latest Clip, Camera Lens switching (`Main` / `Front` / `Wide`), and Status Reports (battery, temp, charger, storage).
- **Wi-Fi Presence Detection**: Pings your phone's static LAN IP to automatically disarm when you arrive home and arm when you leave.
- **Web Monitoring App (`:8080`)**: Low-latency RAM-backed live video (`/live.jpg`) + Web Audio PCM sound (`/live.pcm`), lens switcher, settings modal (rotation, sensitivity, duration, home detection), and a 24h dual-lane NVR timeline (`/timeline`).

## Setup
1. Install build & runtime dependencies:
   ```bash
   sudo apt-get install -y g++ libhybris-dev libjpeg-dev ffmpeg pulseaudio-utils python3
   ```
2. Compile the daemon:
   ```bash
   g++ -O2 cctv_daemon.cpp -o cctv_daemon -lcamera -lEGL -lGLESv2 -ljpeg
   ```
3. Copy `config.example.json` to `config.json` and fill in your Telegram `bot_token`, `chat_id`, and `home_ip`:
   ```bash
   cp config.example.json config.json
   chmod 600 config.json
   mkdir -p clips
   ```
4. Run as `systemd --user` services (`cctv_daemon`, `timeline_server.py`, `bot_control.py`) and enable linger (`sudo loginctl enable-linger $USER`) for auto-start on boot.
