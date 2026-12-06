#!/usr/bin/env python3
"""Advanced Local Wi-Fi NVR / CCTV Monitoring Web App for POCO X3."""
import http.server
import json
import shutil
import socketserver
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

BD_TZ = ZoneInfo("Asia/Dhaka")

CONFIG_PATH = Path("/home/phablet/cam/config.json")
LIVE_FLAG = Path("/dev/shm/cctv_live_active")
LIVE_JPG = Path("/dev/shm/cctv_live.jpg")
SNAP_PATH = Path("/tmp/cctv_snap.jpg")
DUR_CACHE: dict[str, float] = {}


def get_duration(path: Path) -> float | None:
    key = f"{path.name}:{path.stat().st_size}"
    if key in DUR_CACHE:
        return DUR_CACHE[key]
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            dur = float(res.stdout.strip())
            DUR_CACHE[key] = dur
            return dur
    except Exception:
        pass
    return None


def load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text())


def save_cfg(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")


def is_armed() -> bool:
    return subprocess.run(["pgrep", "-x", "cctv_daemon"], capture_output=True).returncode == 0


def read_telemetry(clips_dir: Path) -> dict:
    cap, temp, charger = None, None, "Unknown"
    for p in Path("/sys/class/power_supply").glob("*"):
        c_file, t_file, s_file = p / "capacity", p / "temp", p / "status"
        if c_file.exists():
            try:
                cap = int(c_file.read_text().strip())
            except Exception:
                pass
        if t_file.exists():
            try:
                temp = round(int(t_file.read_text().strip()) / 10.0, 1)
            except Exception:
                pass
        if s_file.exists():
            try:
                st = s_file.read_text().strip()
                if st in ("Charging", "Full"):
                    charger = "Plugged"
                elif st in ("Discharging", "Not charging") and charger == "Unknown":
                    charger = "Battery"
            except Exception:
                pass
    free_gb = round(shutil.disk_usage(clips_dir).free / (1024 ** 3), 1)
    return {"battery": cap, "temp": temp, "charger": charger, "free_gb": free_gb}


class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MonitoringHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=load_cfg()["clips_dir"], **kwargs)

    def log_message(self, format, *args):
        pass

    def send_json(self, data: dict, code: int = 200) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_POST(self):
        parsed = urlparse(self.path)
        cfg = load_cfg()
        clips_dir = Path(cfg["clips_dir"])

        if parsed.path == "/api/toggle":
            action = "stop" if is_armed() else "start"
            subprocess.run(["systemctl", "--user", action, "cctv-daemon"], capture_output=True)
            time.sleep(0.3)
            self.send_json({"armed": is_armed()})
            return

        if parsed.path == "/api/settings":
            body = self.read_json_body()
            restart_needed = False
            reload_needed = False

            if "presence_enabled" in body:
                cfg["presence_enabled"] = bool(body["presence_enabled"])
            if "sensitivity" in body and body["sensitivity"] in ("low", "medium", "high"):
                cfg["sensitivity"] = body["sensitivity"]
                reload_needed = True
            if "clip_seconds" in body and str(body["clip_seconds"]).isdigit():
                sec = max(3, min(60, int(body["clip_seconds"])))
                cfg["clip_seconds"] = sec
                reload_needed = True
            if "camera_id" in body and int(body["camera_id"]) in (0, 1, 2):
                new_cam = int(body["camera_id"])
                if new_cam != cfg.get("camera_id", 0):
                    cfg["camera_id"] = new_cam
                    restart_needed = True
            if "rotation" in body and int(body["rotation"]) in (0, 90, 180, 270):
                cfg["rotation"] = int(body["rotation"])
                reload_needed = True
            if "alert_cooldown_seconds" in body and str(body["alert_cooldown_seconds"]).isdigit():
                cd = max(0, min(3600, int(body["alert_cooldown_seconds"])))
                cfg["alert_cooldown_seconds"] = cd
                reload_needed = True

            save_cfg(cfg)
            if restart_needed and is_armed():
                subprocess.run(["systemctl", "--user", "restart", "cctv-daemon"], capture_output=True)
            elif reload_needed:
                subprocess.run(["pkill", "-HUP", "-x", "cctv_daemon"], capture_output=True)

            self.send_json({"ok": True, "cfg": {
                "presence_enabled": cfg.get("presence_enabled", False),
                "sensitivity": cfg.get("sensitivity", "medium"),
                "clip_seconds": cfg.get("clip_seconds", 30),
                "camera_id": cfg.get("camera_id", 0),
                "rotation": cfg.get("rotation", 0),
                "alert_cooldown_seconds": cfg.get("alert_cooldown_seconds", 600),
            }})
            return

        if parsed.path.startswith("/delete/"):
            name = Path(unquote(parsed.path[len("/delete/"):])).name
            target = clips_dir / name
            if target.exists() and target.suffix == ".mp4":
                target.unlink()
            self.send_json({"ok": True})
            return

        self.send_error(404)

    def do_GET(self):
        parsed = urlparse(self.path)
        cfg = load_cfg()
        clips_dir = Path(cfg["clips_dir"])

        if parsed.path == "/api/status":
            clips = list(clips_dir.glob("*.mp4"))
            tel = read_telemetry(clips_dir)
            self.send_json({
                "armed": is_armed(),
                "clips": len(clips),
                "camera_id": cfg.get("camera_id", 0),
                "presence_enabled": cfg.get("presence_enabled", False),
                "sensitivity": cfg.get("sensitivity", "medium"),
                "clip_seconds": cfg.get("clip_seconds", 30),
                "rotation": cfg.get("rotation", 0),
                "alert_cooldown_seconds": cfg.get("alert_cooldown_seconds", 600),
                **tel,
            })
            return

        if parsed.path == "/api/events":
            qs = parse_qs(parsed.query)
            date_filter = qs.get("date", [""])[0]
            kind_filter = qs.get("kind", ["all"])[0]
            clips = sorted(clips_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
            events = []
            for c in clips:
                st = c.stat()
                dt = datetime.fromtimestamp(st.st_mtime, BD_TZ)
                if date_filter and dt.strftime("%Y-%m-%d") != date_filter:
                    continue
                kind = "alert" if c.name.startswith("alert_") else ("event" if c.name.startswith("event_") else "clip")
                if kind_filter != "all" and kind != kind_filter:
                    continue
                raw_dur = get_duration(c)
                if raw_dur is None:
                    continue  # still recording (no moov atom yet)
                dur = round(raw_dur, 1)
                start_sec = None
                display_dt = dt
                try:
                    parts = c.stem.split("_")
                    if len(parts) >= 3 and len(parts[-2]) == 8 and len(parts[-1]) == 6 and parts[-1].isdigit():
                        d_s, t_s = parts[-2], parts[-1]
                        display_dt = datetime(
                            int(d_s[0:4]), int(d_s[4:6]), int(d_s[6:8]),
                            int(t_s[0:2]), int(t_s[2:4]), int(t_s[4:6]), tzinfo=BD_TZ
                        )
                        start_sec = float(display_dt.hour * 3600 + display_dt.minute * 60 + display_dt.second)
                except Exception:
                    pass
                if start_sec is None:
                    end_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
                    start_sec = max(0.0, end_sec - dur)
                events.append({
                    "name": c.name,
                    "kind": kind,
                    "ts": display_dt.strftime("%b %d, %I:%M:%S %p"),
                    "date": display_dt.strftime("%Y-%m-%d"),
                    "size_mb": round(st.st_size / (1024 * 1024), 1),
                    "start_sec": round(start_sec, 1),
                    "duration_sec": dur,
                })
            self.send_json({"events": events})
            return

        if parsed.path == "/api/snap":
            if not is_armed():
                self.send_error(503, "Camera disarmed")
                return
            SNAP_PATH.unlink(missing_ok=True)
            subprocess.run(["pkill", "-USR1", "-x", "cctv_daemon"], capture_output=True)
            for _ in range(30):
                if SNAP_PATH.exists() and SNAP_PATH.stat().st_size > 0:
                    data = SNAP_PATH.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Disposition", f'attachment; filename="snap_{int(time.time())}.jpg"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                time.sleep(0.1)
            self.send_error(504, "Snapshot timeout")
            return

        if parsed.path == "/live.jpg":
            LIVE_FLAG.touch()
            if LIVE_JPG.exists():
                data = LIVE_JPG.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(503, "Waiting for frame")
            return

        if parsed.path == "/live.pcm":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            proc = subprocess.Popen(
                [
                    "parec", "--format=s16le", "--rate=16000", "--channels=1",
                    "-d", "source.droid", "--latency-msec=40",
                ],
                stdout=subprocess.PIPE,
            )
            try:
                while True:
                    chunk = proc.stdout.read(1600)  # 50ms of 16kHz 16-bit mono
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except Exception:
                pass
            finally:
                proc.kill()
                proc.wait()
            return

        if parsed.path == "/stream.mjpg":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            LIVE_FLAG.touch()
            last_mtime = 0
            try:
                while True:
                    LIVE_FLAG.touch()
                    if LIVE_JPG.exists():
                        st = LIVE_JPG.stat()
                        if st.st_mtime_ns != last_mtime:
                            last_mtime = st.st_mtime_ns
                            data = LIVE_JPG.read_bytes()
                            self.wfile.write(
                                b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n"
                            )
                    time.sleep(0.05)
            except Exception:
                pass
            finally:
                LIVE_FLAG.unlink(missing_ok=True)
            return

        if parsed.path == "/timeline":
            body = TIMELINE_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.path = unquote(parsed.path)
        super().do_GET()


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>CCTV</title>
<style>
:root {
  --bg: #f4f5f7;
  --surface: #ffffff;
  --surface-alt: #eef0f4;
  --border: #dcdfe6;
  --text: #111827;
  --muted: #6b7280;
  --accent: #2563eb;
  --accent-fg: #ffffff;
  --ok: #16a34a;
  --ok-bg: rgba(22, 163, 74, 0.12);
  --bad: #dc2626;
  --bad-bg: rgba(220, 38, 38, 0.12);
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b0d11;
    --surface: #14171f;
    --surface-alt: #1c202b;
    --border: #252a38;
    --text: #f3f4f6;
    --muted: #9ca3af;
    --accent: #3b82f6;
    --accent-fg: #ffffff;
    --ok: #22c55e;
    --ok-bg: rgba(34, 197, 94, 0.15);
    --bad: #ef4444;
    --bad-bg: rgba(239, 68, 68, 0.15);
    --shadow: 0 1px 4px rgba(0, 0, 0, 0.35);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
  -webkit-font-smoothing: antialiased;
}
header {
  position: sticky;
  top: 0;
  z-index: 20;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 10px 16px;
}
.head-inner {
  max-width: 1280px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.brand h1 {
  margin: 0;
  font-size: 1rem;
  font-weight: 600;
  white-space: nowrap;
}
.badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 3px 8px;
  border-radius: 99px;
  letter-spacing: 0.02em;
}
.badge.ok { background: var(--ok-bg); color: var(--ok); }
.badge.bad { background: var(--bad-bg); color: var(--bad); }
.dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.head-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
@media (max-width: 480px) {
  header { padding: 8px 10px; }
  .head-inner { gap: 6px; }
  .brand { gap: 6px; }
  .brand h1 { font-size: 0.92rem; }
  .badge { font-size: 0.68rem; padding: 2px 6px; }
  .head-actions button, .head-actions .btn { padding: 6px 8px; font-size: 0.76rem; }
}
button, .btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 11px;
  font-size: 0.82rem;
  font-weight: 500;
  cursor: pointer;
  text-decoration: none;
  transition: opacity 0.15s, border-color 0.15s;
}
button:hover, .btn:hover { opacity: 0.9; }
button.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-fg);
}
.telemetry-strip {
  max-width: 1280px;
  margin: 10px auto 0;
  padding: 0 12px;
}
.telemetry-bar {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: var(--shadow);
  overflow: hidden;
}
.stat {
  padding: 8px 10px;
  border-right: 1px solid var(--border);
  min-width: 0;
}
.stat:last-child { border-right: none; }
.stat-label { font-size: 0.65rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
.stat-val { font-size: 0.86rem; font-weight: 600; margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
main {
  max-width: 1280px;
  margin: 10px auto 24px;
  padding: 0 12px;
  display: grid;
  grid-template-columns: 1fr 360px;
  gap: 12px;
  align-items: start;
}
@media (max-width: 900px) {
  main { grid-template-columns: 1fr; }
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow);
  overflow: hidden;
}
.viewport-wrap {
  position: relative;
  aspect-ratio: 16 / 9;
  background: #000;
  display: flex;
  align-items: center;
  justify-content: center;
}
.viewport-wrap img, .viewport-wrap video, .viewport-wrap iframe {
  width: 100%;
  height: 100%;
  object-fit: contain;
  border: none;
}
.hud-top {
  position: absolute;
  top: 10px;
  left: 10px;
  right: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  pointer-events: none;
}
.hud-pill {
  pointer-events: auto;
  background: rgba(0, 0, 0, 0.65);
  backdrop-filter: blur(6px);
  color: #fff;
  font-size: 0.74rem;
  font-weight: 600;
  padding: 4px 10px;
  border-radius: 99px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.hud-dot { width: 7px; height: 7px; border-radius: 50%; background: #ef4444; }
.stage-toolbar {
  padding: 10px 12px;
  border-top: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.seg {
  display: inline-flex;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 2px;
}
.seg button {
  border: none;
  background: transparent;
  padding: 5px 10px;
  font-size: 0.78rem;
  border-radius: 6px;
  color: var(--muted);
}
.seg button.active {
  background: var(--surface);
  color: var(--text);
  box-shadow: var(--shadow);
}
.side-head {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.side-title-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.side-title-row h2 { margin: 0; font-size: 0.95rem; font-weight: 600; }
.side-filters {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
input[type="date"] {
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 5px 8px;
  font-size: 0.78rem;
}
.event-list {
  max-height: 62vh;
  overflow-y: auto;
}
.ev-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
  gap: 10px;
  cursor: pointer;
}
.ev-row:hover { background: var(--surface-alt); }
.ev-row.playing { background: var(--surface-alt); border-left: 3px solid var(--accent); }
.ev-meta { min-width: 0; flex: 1; }
.ev-top { display: flex; align-items: center; gap: 6px; }
.ev-time { font-size: 0.86rem; font-weight: 500; }
.tag {
  font-size: 0.68rem;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--surface-alt);
  color: var(--muted);
  border: 1px solid var(--border);
}
.tag.alert { color: var(--bad); background: var(--bad-bg); border-color: transparent; }
.ev-sub { font-size: 0.74rem; color: var(--muted); margin-top: 2px; }
.ev-actions { display: flex; gap: 6px; }
.icon-btn { padding: 5px 8px; font-size: 0.78rem; }
.icon-btn.del:hover { background: var(--bad); color: #fff; border-color: var(--bad); }

/* Settings Modal */
.modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  background: rgba(0, 0, 0, 0.55);
  display: none;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.modal-backdrop.open { display: flex; }
.modal {
  width: 100%;
  max-width: 400px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 16px;
  box-shadow: 0 12px 32px rgba(0,0,0,0.3);
}
.modal-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 14px;
}
.modal-head h3 { margin: 0; font-size: 1rem; }
.setting-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 0;
  border-top: 1px solid var(--border);
  gap: 12px;
}
.setting-label { font-size: 0.86rem; font-weight: 500; }
</style>
</head>
<body>
<header>
  <div class="head-inner">
    <div class="brand">
      <h1>CCTV</h1>
      <span class="badge bad" id="armBadge"><span class="dot"></span><span id="armText">--</span></span>
    </div>
    <div class="head-actions">
      <a class="btn icon-btn" href="/timeline" title="Timeline" aria-label="Timeline">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>
      </a>
      <button class="icon-btn" onclick="openSettings()" title="Settings" aria-label="Settings">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.77 1.02 1.4 1.13H21a2 2 0 1 1 0 4h-.09c-.63.11-1.14.53-1.51 1.13z"/></svg>
      </button>
      <button class="primary icon-btn" id="armBtn" onclick="toggleArm()" title="Toggle CCTV" aria-label="Toggle CCTV">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>
      </button>
    </div>
  </div>
</header>

<section class="telemetry-strip">
  <div class="telemetry-bar">
    <div class="stat"><div class="stat-label">Battery</div><div class="stat-val" id="telBat">--</div></div>
    <div class="stat"><div class="stat-label">Power</div><div class="stat-val" id="telPwr">--</div></div>
    <div class="stat"><div class="stat-label">Temp</div><div class="stat-val" id="telTemp">--</div></div>
    <div class="stat"><div class="stat-label">Free</div><div class="stat-val" id="telDisk">--</div></div>
  </div>
</section>

<main>
  <section class="card">
    <div class="viewport-wrap" id="viewport">
      <img id="liveImg" alt="Live camera">
      <div class="hud-top">
        <span class="hud-pill" id="hudMode"><span class="hud-dot"></span><span id="hudText">LIVE</span></span>
        <span class="hud-pill" id="hudLens">Main</span>
      </div>
    </div>
    <div class="stage-toolbar">
      <div class="seg" id="camSeg">
        <button data-cam="0" onclick="setCam(0)">Main</button>
        <button data-cam="1" onclick="setCam(1)">Front</button>
        <button data-cam="2" onclick="setCam(2)">Wide</button>
      </div>
      <div style="display:flex;gap:6px;align-items:center">
        <button class="icon-btn" id="soundBtn" onclick="toggleSound()" title="Toggle Sound" aria-label="Toggle Sound">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>
        </button>
        <button class="icon-btn" onclick="goFullscreen()" title="Fullscreen" aria-label="Fullscreen">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>
        </button>
      </div>
    </div>
  </section>

  <aside class="card">
    <div class="side-head">
      <div class="side-title-row">
        <h2>Events (<span id="evCount">0</span>)</h2>
        <div style="display:flex;gap:6px;align-items:center">
          <input type="date" id="dateFilter" aria-label="Filter by date" onchange="loadEvents()">
          <button class="icon-btn" onclick="clearDate()">All</button>
        </div>
      </div>
    </div>
    <div class="event-list" id="evList"></div>
  </aside>
</main>

<div class="modal-backdrop" id="settingsModal" onclick="if(event.target===this)closeSettings()">
  <div class="modal">
    <div class="modal-head">
      <h3>Settings</h3>
      <button class="icon-btn" onclick="closeSettings()">&times;</button>
    </div>
    <div class="setting-row">
      <span class="setting-label">Home Detection</span>
      <button id="setPresBtn" onclick="togglePresence()">--</button>
    </div>
    <div class="setting-row">
      <span class="setting-label">Sensitivity</span>
      <div class="seg" id="sensSeg">
        <button data-s="low" onclick="setSens('low')">Low</button>
        <button data-s="medium" onclick="setSens('medium')">Med</button>
        <button data-s="high" onclick="setSens('high')">High</button>
      </div>
    </div>
    <div class="setting-row">
      <span class="setting-label">Alert Clip</span>
      <div class="seg" id="durSeg">
        <button data-d="5" onclick="setDur(5)">5s</button>
        <button data-d="10" onclick="setDur(10)">10s</button>
        <button data-d="15" onclick="setDur(15)">15s</button>
        <button data-d="30" onclick="setDur(30)">30s</button>
      </div>
    </div>
    <div class="setting-row">
      <span class="setting-label">Alert Cooldown</span>
      <div class="seg" id="cdSeg">
        <button data-cd="60" onclick="setCd(60)">1m</button>
        <button data-cd="300" onclick="setCd(300)">5m</button>
        <button data-cd="600" onclick="setCd(600)">10m</button>
        <button data-cd="1800" onclick="setCd(1800)">30m</button>
      </div>
    </div>
    <div class="setting-row">
      <span class="setting-label">Rotation</span>
      <div class="seg" id="rotSeg">
        <button data-r="0" onclick="setRot(0)">0°</button>
        <button data-r="90" onclick="setRot(90)">90°</button>
        <button data-r="180" onclick="setRot(180)">180°</button>
        <button data-r="270" onclick="setRot(270)">270°</button>
      </div>
    </div>
  </div>
</div>

<script>
const LENS = {0:'Main', 1:'Front', 2:'Wide'};
let curKind = 'all';
let curPlaying = '';
let curCfg = {};

let liveActive = false;
let soundOn = false;
let audioCtx = null;
let audioAbort = null;

async function startPcmAudio() {
  audioCtx = new (window.AudioContext || window.webkitAudioContext)({sampleRate: 16000});
  if (audioCtx.state === 'suspended') await audioCtx.resume();
  audioAbort = new AbortController();
  let nextTime = audioCtx.currentTime + 0.08;
  let leftover = new Uint8Array(0);

  try {
    const resp = await fetch('/live.pcm?t=' + Date.now(), {signal: audioAbort.signal});
    const reader = resp.body.getReader();
    while (soundOn) {
      const {value, done} = await reader.read();
      if (done || !value) break;
      const merged = new Uint8Array(leftover.length + value.length);
      merged.set(leftover, 0);
      merged.set(value, leftover.length);
      const evenLen = merged.length & ~1;
      leftover = merged.slice(evenLen);
      if (evenLen === 0) continue;

      const samples = evenLen / 2;
      const view = new DataView(merged.buffer, 0, evenLen);
      const buf = audioCtx.createBuffer(1, samples, 16000);
      const ch = buf.getChannelData(0);
      for (let i = 0; i < samples; i++) ch[i] = view.getInt16(i * 2, true) / 32768;

      const src = audioCtx.createBufferSource();
      src.buffer = buf;
      src.connect(audioCtx.destination);
      const now = audioCtx.currentTime;
      if (nextTime < now || nextTime - now > 0.35) nextTime = now + 0.06;
      src.start(nextTime);
      nextTime += buf.duration;
    }
  } catch (e) {}
}

const SVG_SOUND_OFF = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>';
const SVG_SOUND_ON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>';

function toggleSound() {
  const btn = document.getElementById('soundBtn');
  soundOn = !soundOn;
  if (soundOn && !curPlaying) {
    btn.classList.add('primary');
    btn.innerHTML = SVG_SOUND_ON;
    startPcmAudio();
  } else {
    soundOn = false;
    if (audioAbort) { audioAbort.abort(); audioAbort = null; }
    if (audioCtx) { audioCtx.close().catch(() => {}); audioCtx = null; }
    btn.classList.remove('primary');
    btn.innerHTML = SVG_SOUND_OFF;
  }
}

function pullNextFrame() {
  if (!liveActive || curPlaying) return;
  const img = document.getElementById('liveImg');
  if (!img) return;
  img.src = '/live.jpg?t=' + Date.now();
}

function showLive() {
  curPlaying = '';
  liveActive = true;
  document.getElementById('viewport').innerHTML =
    '<img id="liveImg" alt="Live camera">' +
    '<div class="hud-top"><span class="hud-pill"><span class="hud-dot"></span><span>LIVE</span></span>' +
    '<span class="hud-pill" id="hudLens">' + (LENS[curCfg.camera_id ?? 0] || 'Main') + '</span></div>';
  const img = document.getElementById('liveImg');
  img.onload = () => setTimeout(pullNextFrame, 30);
  img.onerror = () => setTimeout(pullNextFrame, 500);
  pullNextFrame();
  highlightPlaying();
}

function playClip(name, ts) {
  if (soundOn) toggleSound();
  liveActive = false;
  curPlaying = name;
  document.getElementById('viewport').innerHTML =
    '<video controls autoplay playsinline src="/' + encodeURIComponent(name) + '"></video>' +
    '<div class="hud-top"><span class="hud-pill"><span>CLIP &bull; ' + ts + '</span></span>' +
    '<button class="hud-pill" style="border:none;cursor:pointer" onclick="showLive()">Back to Live</button></div>';
  highlightPlaying();
}

function highlightPlaying() {
  document.querySelectorAll('.ev-row').forEach(el => {
    el.classList.toggle('playing', el.dataset.name === curPlaying);
  });
}

function goFullscreen() {
  const el = document.getElementById('viewport');
  if (el.requestFullscreen) el.requestFullscreen();
}

async function refreshStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  curCfg = d;

  const badge = document.getElementById('armBadge');
  badge.className = 'badge ' + (d.armed ? 'ok' : 'bad');
  document.getElementById('armText').textContent = d.armed ? 'ACTIVE' : 'INACTIVE';
  const armBtn = document.getElementById('armBtn');
  armBtn.className = (d.armed ? 'primary ' : '') + 'icon-btn';
  armBtn.title = d.armed ? 'Stop CCTV' : 'Start CCTV';

  document.getElementById('telBat').textContent = d.battery != null ? d.battery + '%' : '--';
  document.getElementById('telPwr').textContent = d.charger || '--';
  document.getElementById('telTemp').textContent = d.temp != null ? d.temp + '°C' : '--';
  document.getElementById('telDisk').textContent = d.free_gb + ' GB';

  const lensEl = document.getElementById('hudLens');
  if (lensEl) lensEl.textContent = LENS[d.camera_id] || 'Main';

  document.querySelectorAll('#camSeg button').forEach(b => b.classList.toggle('active', Number(b.dataset.cam) === d.camera_id));
  document.querySelectorAll('#sensSeg button').forEach(b => b.classList.toggle('active', b.dataset.s === d.sensitivity));
  document.querySelectorAll('#durSeg button').forEach(b => b.classList.toggle('active', Number(b.dataset.d) === d.clip_seconds));
  document.querySelectorAll('#rotSeg button').forEach(b => b.classList.toggle('active', Number(b.dataset.r) === d.rotation));
  document.querySelectorAll('#cdSeg button').forEach(b => b.classList.toggle('active', Number(b.dataset.cd) === d.alert_cooldown_seconds));
  document.getElementById('setPresBtn').textContent = d.presence_enabled ? 'ON' : 'OFF';
}

async function loadEvents() {
  const date = document.getElementById('dateFilter').value;
  const r = await fetch('/api/events?kind=' + curKind + '&date=' + encodeURIComponent(date));
  const d = await r.json();
  document.getElementById('evCount').textContent = d.events.length;
  const list = document.getElementById('evList');
  if (!d.events.length) {
    list.innerHTML = '<div style="padding:18px;color:var(--muted);font-size:.85rem">No clips found.</div>';
    return;
  }
  list.innerHTML = d.events.map(ev => {
    const durLbl = Math.round(ev.duration_sec || 0) + 's';
    const tag = ev.kind === 'alert'
      ? '<span class="tag alert">Alert &bull; ' + durLbl + '</span>'
      : '<span class="tag">' + durLbl + '</span>';
    return '<div class="ev-row' + (ev.name === curPlaying ? ' playing' : '') + '" data-name="' + ev.name + '" data-ts="' + ev.ts + '">' +
      '<div class="ev-meta"><div class="ev-top"><span class="ev-time">' + ev.ts + '</span>' + tag + '</div>' +
      '<div class="ev-sub">' + ev.size_mb + ' MB</div></div>' +
      '<div class="ev-actions">' +
      '<a class="btn icon-btn" href="/' + encodeURIComponent(ev.name) + '" download title="Download" aria-label="Download">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></a>' +
      '<button class="icon-btn del" data-del="' + ev.name + '" title="Delete" aria-label="Delete">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg></button>' +
      '</div></div>';
  }).join('');
  list.querySelectorAll('.ev-row').forEach(row => {
    row.addEventListener('click', () => playClip(row.dataset.name, row.dataset.ts));
  });
  list.querySelectorAll('[data-del]').forEach(btn => {
    btn.addEventListener('click', e => { e.stopPropagation(); delClip(btn.dataset.del); });
  });
  list.querySelectorAll('a[download]').forEach(a => {
    a.addEventListener('click', e => e.stopPropagation());
  });
}

function clearDate() {
  document.getElementById('dateFilter').value = '';
  loadEvents();
}

async function toggleArm() {
  await fetch('/api/toggle', {method: 'POST'});
  await refreshStatus();
}

async function updateSettings(patch) {
  await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(patch),
  });
  await refreshStatus();
}

function setCam(id) { updateSettings({camera_id: id}).then(() => { if (!curPlaying) showLive(); }); }
function togglePresence() { updateSettings({presence_enabled: !curCfg.presence_enabled}); }
function setSens(s) { updateSettings({sensitivity: s}); }
function setDur(d) { updateSettings({clip_seconds: d}); }
function setRot(r) { updateSettings({rotation: r}); }
function setCd(cd) { updateSettings({alert_cooldown_seconds: cd}); }

async function delClip(name) {
  await fetch('/delete/' + encodeURIComponent(name), {method: 'POST'});
  await loadEvents();
}

function openSettings() { document.getElementById('settingsModal').classList.add('open'); }
function closeSettings() { document.getElementById('settingsModal').classList.remove('open'); }

showLive();
refreshStatus();
loadEvents();
setInterval(refreshStatus, 10000);
setInterval(loadEvents, 15000);
</script>
</body>
</html>"""


TIMELINE_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>CCTV Timeline</title>
<style>
:root {
  --bg: #f4f5f7; --surface: #ffffff; --surface-alt: #eef0f4; --border: #dcdfe6;
  --text: #111827; --muted: #6b7280; --accent: #2563eb; --bad: #dc2626;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b0d11; --surface: #14171f; --surface-alt: #1c202b; --border: #252a38;
    --text: #f3f4f6; --muted: #9ca3af; --accent: #3b82f6; --bad: #ef4444;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font-family: system-ui, -apple-system, sans-serif;
  display: flex; flex-direction: column; min-height: 100vh;
  padding-bottom: env(safe-area-inset-bottom, 12px);
}
header {
  background: var(--surface); border-bottom: 1px solid var(--border);
  padding: 10px 14px; display: flex; justify-content: space-between; align-items: center; gap: 8px;
}
.left, .right { display: flex; align-items: center; gap: 8px; }
a.btn, button, input[type="date"] {
  background: var(--surface-alt); color: var(--text); border: 1px solid var(--border);
  border-radius: 8px; padding: 6px 10px; font-size: 0.8rem; font-weight: 500;
  text-decoration: none; cursor: pointer;
}
.seg { display: inline-flex; background: var(--surface-alt); border: 1px solid var(--border); border-radius: 8px; padding: 2px; }
.seg button { border: none; background: transparent; padding: 4px 8px; font-size: 0.76rem; border-radius: 6px; color: var(--muted); }
.seg button.active { background: var(--surface); color: var(--text); }

.player-wrap {
  width: 100%; max-width: 1100px; margin: 12px auto 0; padding: 0 12px;
}
.stage {
  width: 100%; aspect-ratio: 16 / 9; background: #000; border-radius: 12px;
  overflow: hidden; position: relative; display: flex; align-items: center; justify-content: center;
  border: 1px solid var(--border);
}
video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; transition: opacity 0.06s linear; }
video.hidden-buf { opacity: 0; pointer-events: none; z-index: 0; }
video.active-vid { opacity: 1; z-index: 1; }
.empty-msg { color: #9ca3af; font-size: 0.88rem; position: absolute; z-index: 2; }

.transport {
  max-width: 1100px; width: 100%; margin: 10px auto 0; padding: 0 12px;
  display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
}
.playhead-time { font-variant-numeric: tabular-nums; font-weight: 600; font-size: 1rem; }
.transport-btns { display: flex; align-items: center; gap: 6px; }

.nvr-panel {
  max-width: 1100px; width: 100%; margin: 10px auto 16px; padding: 0 12px; flex: 1;
}
.nvr-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 12px; display: flex; flex-direction: column; gap: 10px;
}
.nvr-top { display: flex; justify-content: space-between; align-items: center; font-size: 0.8rem; color: var(--muted); }
.track-wrap {
  position: relative; border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface-alt); overflow: hidden;
}
.track-scroll {
  overflow-x: auto; position: relative; touch-action: pan-x; scrollbar-width: none;
}
.track-scroll::-webkit-scrollbar { display: none; }
.track-pad {
  display: inline-block; padding: 0 50%; min-width: 100%; vertical-align: top;
}
.track-inner { position: relative; height: 96px; user-select: none; }
.ruler { height: 28px; border-bottom: 1px solid var(--border); position: relative; font-size: 0.7rem; color: var(--muted); }
.tick { position: absolute; top: 0; bottom: 0; border-left: 1px solid var(--border); padding-left: 4px; display: flex; align-items: center; white-space: nowrap; }
.lane { position: relative; height: 68px; }
.clip-block {
  position: absolute; top: 18px; height: 34px; min-width: 2px; border-radius: 0;
  background: var(--accent); opacity: 0.72; cursor: pointer;
}
.clip-block.alert::after {
  content: ''; position: absolute; top: -7px; left: 0; width: 6px; height: 6px;
  border-radius: 50%; background: var(--bad);
}
.clip-block.active {
  opacity: 1;
  filter: brightness(1.22);
  z-index: 4;
}
.playhead-fixed {
  position: absolute; top: 0; bottom: 0; left: 50%; width: 2px;
  background: #f59e0b; z-index: 10; pointer-events: none; transform: translateX(-1px);
}
.playhead-fixed::before {
  content: ''; position: absolute; top: 0; left: -5px;
  border-left: 6px solid transparent; border-right: 6px solid transparent; border-top: 8px solid #f59e0b;
}
</style>
</head>
<body>
<header>
  <div class="left">
    <a class="btn" href="/" title="Monitor" aria-label="Monitor" style="display:inline-flex;align-items:center;gap:6px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2" ry="2"/></svg>
    </a>
  </div>
  <div class="right">
    <input type="date" id="datePick" onchange="loadDay()">
    <div class="seg" id="zoomSeg">
      <button onclick="changeZoom(-1)" aria-label="Zoom out"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="5" y1="12" x2="19" y2="12"/></svg></button>
      <button id="zoomLabel" style="min-width:44px;color:var(--text)" onclick="setZoomIdx(4)">144x</button>
      <button onclick="changeZoom(1)" aria-label="Zoom in"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg></button>
    </div>
  </div>
</header>

<div class="player-wrap">
  <div class="stage" id="nvrStage" onclick="togglePlay()">
    <video id="playerA" class="active-vid" playsinline preload="auto"></video>
    <video id="playerB" class="hidden-buf" playsinline preload="auto"></video>
    <div class="empty-msg" id="emptyMsg" style="display:none;text-align:center">
      <div id="emptyText">No clips for this date</div>
      <a class="btn" href="/" style="margin-top:10px;display:inline-flex;align-items:center;gap:6px;background:var(--accent);border-color:var(--accent);color:#fff">Go Live</a>
    </div>
  </div>
</div>

<div class="transport">
  <div>
    <div class="playhead-time" id="phLabel">12:00:00 AM</div>
    <div id="clipLabel" style="font-size:0.78rem;color:var(--muted)">0 clips</div>
  </div>
  <div class="transport-btns">
    <button onclick="stepClip(-1)" title="Previous" aria-label="Previous" style="display:inline-flex;align-items:center;padding:7px 9px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="19 20 9 12 19 4 19 20"/><line x1="5" y1="19" x2="5" y2="5"/></svg>
    </button>
    <button onclick="togglePlay()" id="playBtn" title="Play/Pause" aria-label="Play/Pause" style="display:inline-flex;align-items:center;padding:7px 11px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>
    </button>
    <button onclick="stepClip(1)" title="Next" aria-label="Next" style="display:inline-flex;align-items:center;padding:7px 9px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 4 15 12 5 20 5 4"/><line x1="19" y1="5" x2="19" y2="19"/></svg>
    </button>
    <button onclick="toggleMute()" id="muteBtn" title="Mute/Unmute" aria-label="Mute/Unmute" style="display:inline-flex;align-items:center;padding:7px 9px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>
    </button>
    <button onclick="goNvrFullscreen()" title="Fullscreen" aria-label="Fullscreen" style="display:inline-flex;align-items:center;padding:7px 9px">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>
    </button>
  </div>
</div>

<div class="nvr-panel">
  <div class="nvr-card">
    <div class="nvr-top">
      <span>Slide timeline under center cursor</span>
      <span id="rangeLabel">2h view</span>
    </div>
    <div class="track-wrap">
      <div class="playhead-fixed"></div>
      <div class="track-scroll" id="trackScroll">
        <div class="track-pad">
          <div class="track-inner" id="trackInner">
            <div class="ruler" id="ruler"></div>
            <div class="lane" id="laneMain"></div>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const ZOOMS = [1, 4, 12, 48, 144, 288, 720, 1440];
let zoomIdx = 4;
let dayEvents = [];
let activeIdx = -1;
let curSec = 0;
let programmaticScroll = false;
let scrollTimer = null;
const playerA = document.getElementById('playerA');
const playerB = document.getElementById('playerB');
let activePlayer = playerA;
let standbyPlayer = playerB;
let preloadedIdx = -1;
let isMuted = false;
let unlockedStandby = false;
let userScrolling = false;
let lastScrubMs = 0;
const scroller = document.getElementById('trackScroll');
const inner = document.getElementById('trackInner');

function fmt12(sec) {
  sec = Math.max(0, Math.min(86399, Math.floor(sec)));
  let h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const ap = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  return String(h).padStart(2,'0') + ':' + String(m).padStart(2,'0') + ':' + String(s).padStart(2,'0') + ' ' + ap;
}

function trackWidthPx() {
  return Math.max(300, scroller.clientWidth * ZOOMS[zoomIdx]);
}

function setZoomIdx(idx) {
  zoomIdx = Math.max(0, Math.min(ZOOMS.length - 1, idx));
  const z = ZOOMS[zoomIdx];
  document.getElementById('zoomLabel').textContent = z + 'x';
  inner.style.width = trackWidthPx() + 'px';
  const labels = {1:'24h view', 4:'6h view', 12:'2h view', 48:'30m view', 144:'10m view', 288:'5m view', 720:'2m view', 1440:'1m view'};
  document.getElementById('rangeLabel').textContent = labels[z] || (z + 'x');
  renderRuler();
  renderClips();
  scrollToSec(curSec);
}

function changeZoom(delta) { setZoomIdx(zoomIdx + delta); }

function scrollToSec(sec) {
  curSec = Math.max(0, Math.min(86399, sec));
  programmaticScroll = true;
  scroller.scrollLeft = (curSec / 86400) * trackWidthPx();
  document.getElementById('phLabel').textContent = fmt12(curSec);
  requestAnimationFrame(() => { programmaticScroll = false; });
}

function renderRuler() {
  const ruler = document.getElementById('ruler');
  const z = ZOOMS[zoomIdx];
  const stepSec = z >= 1440 ? 15 : (z >= 720 ? 30 : (z >= 288 ? 60 : (z >= 144 ? 300 : (z >= 48 ? 900 : (z >= 12 ? 3600 : (z >= 4 ? 7200 : 14400))))));
  let html = '';
  for (let sec = 0; sec < 86400; sec += stepSec) {
    const pct = (sec / 86400) * 100;
    const h = Math.floor(sec / 3600), min = Math.floor((sec % 3600) / 60), s = sec % 60;
    const ap = h >= 12 ? 'PM' : 'AM';
    const h12 = h % 12 || 12;
    let lbl = h12 + ' ' + ap;
    if (s > 0) lbl = h12 + ':' + String(min).padStart(2,'0') + ':' + String(s).padStart(2,'0');
    else if (min > 0) lbl = h12 + ':' + String(min).padStart(2,'0');
    html += '<div class="tick" style="left:' + pct + '%">' + lbl + '</div>';
  }
  ruler.innerHTML = html;
}

function renderClips() {
  const lane = document.getElementById('laneMain');
  lane.innerHTML = dayEvents.map((ev, i) => {
    const left = (ev.start_sec / 86400) * 100;
    const width = (ev.duration_sec / 86400) * 100;
    return '<div class="clip-block ' + (ev.kind === 'alert' ? 'alert ' : '') + (i === activeIdx ? 'active' : '') + '" ' +
      'style="left:' + left + '%;width:' + width + '%" data-idx="' + i + '"></div>';
  }).join('');
  lane.querySelectorAll('.clip-block').forEach(el => {
    el.addEventListener('click', e => {
      e.stopPropagation();
      playIndex(Number(el.dataset.idx), 0);
    });
  });
}

function isContiguous(idxA, idxB) {
  if (idxA < 0 || idxB >= dayEvents.length) return false;
  const a = dayEvents[idxA], b = dayEvents[idxB];
  return (b.start_sec - (a.start_sec + a.duration_sec)) <= 3.0;
}

function preloadNext(idx) {
  const nxt = idx + 1;
  if (isContiguous(idx, nxt) && preloadedIdx !== nxt) {
    preloadedIdx = nxt;
    standbyPlayer.src = '/' + encodeURIComponent(dayEvents[nxt].name);
    standbyPlayer.load();
  }
}

function swapToStandby() {
  const old = activePlayer;
  activePlayer = standbyPlayer;
  standbyPlayer = old;
  activePlayer.className = 'active-vid';
  standbyPlayer.className = 'hidden-buf';
  standbyPlayer.pause();
}

function playIndex(idx, offsetSec) {
  if (idx < 0 || idx >= dayEvents.length) return;
  activeIdx = idx;
  const ev = dayEvents[idx];
  document.getElementById('emptyMsg').style.display = 'none';
  document.getElementById('clipLabel').textContent = ev.ts + ' • ' + ev.size_mb + ' MB';

  if (preloadedIdx === idx && offsetSec <= 0.1 && standbyPlayer.readyState >= 2) {
    swapToStandby();
    activePlayer.currentTime = 0;
    activePlayer.play().catch(() => {});
  } else {
    activePlayer.src = '/' + encodeURIComponent(ev.name);
    activePlayer.onloadedmetadata = () => {
      if (offsetSec > 0 && offsetSec < activePlayer.duration) activePlayer.currentTime = offsetSec;
      activePlayer.play().catch(() => {});
    };
  }
  preloadedIdx = -1;
  preloadNext(idx);
  scrollToSec(ev.start_sec + (offsetSec || 0));
  renderClips();
}

function showNoFootage(msg) {
  activeIdx = -1;
  activePlayer.pause();
  activePlayer.removeAttribute('src');
  activePlayer.load();
  document.getElementById('emptyText').textContent = msg;
  document.getElementById('emptyMsg').style.display = 'block';
  document.getElementById('clipLabel').textContent = 'No recording';
  renderClips();
}

function stepClip(dir) {
  if (!dayEvents.length) {
    showNoFootage('No footage available');
    return;
  }
  let nxt;
  if (activeIdx === -1) {
    if (dir > 0) {
      nxt = dayEvents.findIndex(ev => ev.start_sec > curSec);
      if (nxt === -1) { showNoFootage('No footage available'); return; }
    } else {
      nxt = -1;
      for (let i = dayEvents.length - 1; i >= 0; i--) {
        if (dayEvents[i].start_sec < curSec) { nxt = i; break; }
      }
      if (nxt === -1) { showNoFootage('No earlier footage'); return; }
    }
  } else {
    nxt = activeIdx + dir;
    if (nxt >= dayEvents.length) {
      showNoFootage('No footage available');
      return;
    }
    if (nxt < 0) return;
  }
  playIndex(nxt, 0);
}

function unlockBothPlayers() {
  if (unlockedStandby) return;
  unlockedStandby = true;
  standbyPlayer.muted = true;
  standbyPlayer.play().then(() => { standbyPlayer.pause(); standbyPlayer.muted = isMuted; }).catch(() => {});
}

function togglePlay() {
  unlockBothPlayers();
  if (activePlayer.paused) activePlayer.play().catch(() => {});
  else activePlayer.pause();
}

const SVG_VOL_ON = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>';
const SVG_VOL_OFF = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>';

function toggleMute() {
  isMuted = !isMuted;
  playerA.muted = isMuted;
  playerB.muted = isMuted;
  document.getElementById('muteBtn').innerHTML = isMuted ? SVG_VOL_OFF : SVG_VOL_ON;
}

function goNvrFullscreen() {
  const el = document.getElementById('nvrStage');
  if (el.requestFullscreen) el.requestFullscreen();
}

function applyScrub(sec, finalize) {
  const idx = dayEvents.findIndex(ev => sec >= ev.start_sec && sec <= ev.start_sec + ev.duration_sec);
  if (idx !== -1) {
    const ev = dayEvents[idx];
    const offset = Math.max(0, sec - ev.start_sec);
    document.getElementById('emptyMsg').style.display = 'none';
    document.getElementById('clipLabel').textContent = ev.ts + ' • ' + ev.size_mb + ' MB';
    if (idx === activeIdx) {
      if (activePlayer.readyState >= 1) activePlayer.currentTime = offset;
      if (finalize && activePlayer.paused) activePlayer.play().catch(() => {});
    } else {
      activeIdx = idx;
      activePlayer.src = '/' + encodeURIComponent(ev.name);
      activePlayer.muted = isMuted;
      activePlayer.onloadedmetadata = () => {
        if (offset > 0 && offset < activePlayer.duration) activePlayer.currentTime = offset;
        if (finalize) activePlayer.play().catch(() => {});
      };
      preloadedIdx = -1;
      preloadNext(idx);
      renderClips();
    }
  } else if (finalize) {
    showNoFootage('No footage at ' + fmt12(sec));
  }
}

scroller.addEventListener('touchstart', () => { userScrolling = true; unlockBothPlayers(); }, {passive: true});
scroller.addEventListener('mousedown', () => { userScrolling = true; unlockBothPlayers(); });
window.addEventListener('mouseup', () => { userScrolling = false; });

scroller.addEventListener('scroll', () => {
  if (programmaticScroll) return;
  const sec = Math.max(0, Math.min(86399, (scroller.scrollLeft / trackWidthPx()) * 86400));
  curSec = sec;
  document.getElementById('phLabel').textContent = fmt12(sec);

  const nowMs = performance.now();
  if (nowMs - lastScrubMs > 90) {
    lastScrubMs = nowMs;
    applyScrub(sec, false);
  }
  clearTimeout(scrollTimer);
  scrollTimer = setTimeout(() => {
    userScrolling = false;
    applyScrub(sec, true);
  }, 140);
});

const SVG_PLAY = '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
const SVG_PAUSE = '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>';

function bindPlayerEvents(p) {
  p.addEventListener('play', () => {
    if (p === activePlayer) document.getElementById('playBtn').innerHTML = SVG_PAUSE;
  });
  p.addEventListener('pause', () => {
    if (p === activePlayer) document.getElementById('playBtn').innerHTML = SVG_PLAY;
  });
  p.addEventListener('timeupdate', () => {
    if (p === activePlayer && p.duration && p.duration - p.currentTime < 6) preloadNext(activeIdx);
  });
  p.addEventListener('ended', () => {
    if (p !== activePlayer) return;
    if (isContiguous(activeIdx, activeIdx + 1)) {
      playIndex(activeIdx + 1, 0);
    }
  });
}
bindPlayerEvents(playerA);
bindPlayerEvents(playerB);

function syncTick() {
  if (!userScrolling && !activePlayer.paused && activeIdx >= 0 && activeIdx < dayEvents.length) {
    scrollToSec(dayEvents[activeIdx].start_sec + activePlayer.currentTime);
  }
  requestAnimationFrame(syncTick);
}
requestAnimationFrame(syncTick);

window.addEventListener('resize', () => setZoomIdx(zoomIdx));

async function loadDay() {
  const date = document.getElementById('datePick').value;
  const r = await fetch('/api/events?kind=all&date=' + encodeURIComponent(date));
  const d = await r.json();
  dayEvents = d.events.slice().reverse();
  document.getElementById('clipLabel').textContent = dayEvents.length + ' clips';
  activeIdx = -1;
  setZoomIdx(zoomIdx);
  if (dayEvents.length) {
    playIndex(dayEvents.length - 1, 0);
  } else {
    showNoFootage('No clips for this date');
  }
}

const bdStr = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Dhaka'}).format(new Date());
document.getElementById('datePick').value = bdStr;
loadDay();
</script>
</body>
</html>"""


if __name__ == "__main__":
    cfg = load_cfg()
    port = int(cfg.get("web_port", 8080))
    with ReusableTCPServer(("0.0.0.0", port), MonitoringHandler) as httpd:
        print(f"Monitoring app listening on http://0.0.0.0:{port}")
        httpd.serve_forever()
