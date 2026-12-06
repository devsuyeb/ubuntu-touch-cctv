#!/usr/bin/env python3
"""Telegram bot controller, battery/thermal watchdog & daily summary."""
import json
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BD_TZ = ZoneInfo("Asia/Dhaka")
CONFIG_PATH = Path("/home/phablet/cam/config.json")
SNAP_PATH = Path("/tmp/cctv_snap.jpg")


def load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text())


def save_cfg(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")


def api_call(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8") if params else None
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=35) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_photo(token: str, chat_id: str, photo_path: Path, caption: str = "") -> None:
    boundary = uuid.uuid4().hex
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{photo_path.name}\"\r\nContent-Type: image/jpeg\r\n\r\n".encode(),
        photo_path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=30).read()


def build_keyboard(cfg: dict) -> str:
    armed = is_daemon_running()
    pres = cfg.get("presence_enabled", False)
    cam_names = {0: "Main", 1: "Front", 2: "Wide"}
    lens = cam_names.get(cfg.get("camera_id", 0), "Main")
    kb = {
        "keyboard": [
            [
                {"text": f"📹 CCTV: {'ON 🟢' if armed else 'OFF ⚪'}"},
                {"text": f"🏠 Home: {'ON 🟢' if pres else 'OFF ⚪'}"},
            ],
            [{"text": "📸 Snap"}, {"text": "🎞️ Latest"}],
            [{"text": "📅 Browse"}, {"text": f"📷 Lens: {lens}"}],
            [{"text": "📊 Status"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }
    return json.dumps(kb)


def build_status_text(cfg: dict) -> str:
    clips_dir = Path(cfg["clips_dir"])
    running = "ACTIVE 🟢" if is_daemon_running() else "INACTIVE ⚪"
    clips = list_clips(clips_dir)
    free_gb = shutil.disk_usage(clips_dir).free / (1024 ** 3)
    cap, temp, charger = read_battery_info()
    cam_names = {0: "Main", 1: "Front", 2: "Wide"}
    lens = cam_names.get(cfg.get("camera_id", 0), "Main")
    return (
        f"Home Cam Status\n"
        f"CCTV: {running}\n"
        f"Home Detect: {'ON 🟢' if cfg.get('presence_enabled') else 'OFF ⚪'}\n"
        f"Lens: {lens}\n"
        f"Clip: {cfg.get('clip_seconds', 30)}s\n"
        f"Clips: {len(clips)}\n"
        f"Free: {free_gb:.1f} GB\n"
        f"Battery: {cap}%\n"
        f"Temp: {temp}°C\n"
        f"Charger: {charger}"
    )


def send_dashboard(token: str, chat_id: str, cfg: dict, msg_id: int | None = None) -> None:
    send_menu_msg(token, chat_id, build_status_text(cfg), cfg)


def send_menu_msg(token: str, chat_id: str, text: str, cfg: dict) -> None:
    api_call(token, "sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": build_keyboard(cfg),
    })


def parse_clip_dt(path: Path) -> datetime:
    try:
        parts = path.stem.split("_")
        if len(parts) >= 3 and len(parts[-2]) == 8 and len(parts[-1]) == 6 and parts[-1].isdigit():
            d_s, t_s = parts[-2], parts[-1]
            return datetime(
                int(d_s[0:4]), int(d_s[4:6]), int(d_s[6:8]),
                int(t_s[0:2]), int(t_s[2:4]), int(t_s[4:6]), tzinfo=BD_TZ,
            )
    except Exception:
        pass
    return datetime.fromtimestamp(path.stat().st_mtime, BD_TZ)


def list_clips(clips_dir: Path, date_str: str | None = None) -> list[tuple[Path, datetime]]:
    out = []
    for p in clips_dir.glob("*.mp4"):
        try:
            if p.stat().st_size < 100 * 1024:
                continue
            dt = parse_clip_dt(p)
            if date_str and dt.strftime("%Y-%m-%d") != date_str:
                continue
            out.append((p, dt))
        except OSError:
            pass
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def send_dates_menu(token: str, chat_id: str, clips_dir: Path, msg_id: int | None = None) -> None:
    clips = list_clips(clips_dir)
    counts: dict[str, int] = {}
    for _, dt in clips:
        d = dt.strftime("%Y-%m-%d")
        counts[d] = counts.get(d, 0) + 1
    if not counts:
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": "No clips recorded yet."})
        return
    rows = []
    for d, cnt in list(counts.items())[:10]:
        label = datetime.strptime(d, "%Y-%m-%d").strftime("%b %d, %Y")
        rows.append([{"text": f"📁 {label} ({cnt} clips)", "callback_data": f"day:{d}:0"}])
    markup = json.dumps({"inline_keyboard": rows})
    if msg_id:
        api_call(token, "editMessageText", {"chat_id": chat_id, "message_id": msg_id, "text": "Select a date:", "reply_markup": markup})
    else:
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": "Select a date:", "reply_markup": markup})


def send_day_page(token: str, chat_id: str, msg_id: int, clips_dir: Path, date_str: str, page: int) -> None:
    clips = list_clips(clips_dir, date_str)
    per_page = 6
    total_pages = max(1, (len(clips) + per_page - 1) // per_page)
    page = max(0, min(total_pages - 1, page))
    chunk = clips[page * per_page : (page + 1) * per_page]

    rows = []
    for p, dt in chunk:
        mb = p.stat().st_size / (1024 * 1024)
        icon = "🔴 " if p.name.startswith("alert_") else ""
        rows.append([{"text": f"{icon}{dt.strftime('%I:%M:%S %p')} • {mb:.1f} MB", "callback_data": f"get:{p.name}"}])

    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"day:{date_str}:{page - 1}"})
    nav.append({"text": "📅 Dates", "callback_data": "dlist"})
    nav.append({"text": "🏠 Menu", "callback_data": "act:refresh"})
    if page + 1 < total_pages:
        nav.append({"text": "Next ➡️", "callback_data": f"day:{date_str}:{page + 1}"})
    rows.append(nav)

    label = datetime.strptime(date_str, "%Y-%m-%d").strftime("%b %d, %Y")
    api_call(token, "editMessageText", {
        "chat_id": chat_id,
        "message_id": msg_id,
        "text": f"Clips for {label} (Page {page + 1}/{total_pages}):",
        "reply_markup": json.dumps({"inline_keyboard": rows}),
    })


def send_nearest_clip(token: str, chat_id: str, clips_dir: Path, target_dt: datetime, cfg: dict) -> None:
    clips = list_clips(clips_dir)
    if not clips:
        send_menu_msg(token, chat_id, "No clips recorded yet.", cfg)
        return
    best_p, best_dt = min(clips, key=lambda x: abs((x[1] - target_dt).total_seconds()))
    diff_min = abs((best_dt - target_dt).total_seconds()) / 60.0
    if diff_min > 30:
        send_menu_msg(
            token, chat_id,
            f"No footage within 30m of {target_dt.strftime('%I:%M %p')}.\nNearest clip: {best_dt.strftime('%b %d, %I:%M:%S %p')}",
            cfg,
        )
        return
    mb = best_p.stat().st_size / (1024 * 1024)
    send_menu_msg(token, chat_id, f"Sending {best_dt.strftime('%b %d, %I:%M:%S %p')} ({mb:.1f} MB)...", cfg)
    subprocess.Popen(["python3", "/home/phablet/cam/notify.py", str(best_p)])


def handle_callback(token: str, chat_id: str, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb.get("data", "")
    msg_id = (cb.get("message") or {}).get("message_id")
    cfg = load_cfg()
    clips_dir = Path(cfg["clips_dir"])

    if data == "dlist":
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_dates_menu(token, chat_id, clips_dir, msg_id)
    elif data == "act:refresh" and msg_id:
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Refreshed"})
        send_dashboard(token, chat_id, cfg, msg_id)
    elif data == "act:cctv" and msg_id:
        action = "stop" if is_daemon_running() else "start"
        subprocess.run(["systemctl", "--user", action, "cctv-daemon"], capture_output=True)
        time.sleep(0.3)
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"CCTV {'ON' if action == 'start' else 'OFF'}"})
        send_dashboard(token, chat_id, cfg, msg_id)
    elif data == "act:home" and msg_id:
        cfg["presence_enabled"] = not cfg.get("presence_enabled", False)
        save_cfg(cfg)
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Home Detect {'ON' if cfg['presence_enabled'] else 'OFF'}"})
        send_dashboard(token, chat_id, cfg, msg_id)
    elif data == "act:lens" and msg_id:
        order = [0, 1, 2]
        cur = cfg.get("camera_id", 0)
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else 0
        cfg["camera_id"] = nxt
        save_cfg(cfg)
        if is_daemon_running():
            subprocess.run(["systemctl", "--user", "restart", "cctv-daemon"], capture_output=True)
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Lens switched"})
        send_dashboard(token, chat_id, cfg, msg_id)
    elif data == "act:snap":
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Taking snapshot..."})
        handle_command(token, chat_id, "/snap")
    elif data == "act:latest":
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Sending latest clip..."})
        handle_command(token, chat_id, "/latest")
    elif data.startswith("day:") and msg_id:
        _, date_str, p_str = data.split(":")
        api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_day_page(token, chat_id, msg_id, clips_dir, date_str, int(p_str))
    elif data.startswith("get:"):
        fname = Path(data[4:]).name
        target = clips_dir / fname
        if target.exists():
            api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Sending clip..."})
            subprocess.Popen(["python3", "/home/phablet/cam/notify.py", str(target)])
        else:
            api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Clip not found."})


def is_daemon_running() -> bool:
    return subprocess.run(["pgrep", "-x", "cctv_daemon"], capture_output=True).returncode == 0


def set_flash(on: bool) -> str:
    cfg = load_cfg()
    cfg["flash_on"] = on
    save_cfg(cfg)
    subprocess.run(["pkill", "-HUP", "-x", "cctv_daemon"], capture_output=True)
    return f"Flash {'ON 🔦' if on else 'OFF'}."


def read_battery_info() -> tuple[int | None, float | None, str]:
    cap, temp, charger = None, None, "Unknown"
    for p in Path("/sys/class/power_supply").glob("*"):
        c_file = p / "capacity"
        t_file = p / "temp"
        s_file = p / "status"
        if c_file.exists():
            try:
                cap = int(c_file.read_text().strip())
            except Exception:
                pass
        if t_file.exists():
            try:
                temp = int(t_file.read_text().strip()) / 10.0
            except Exception:
                pass
        if s_file.exists():
            try:
                st = s_file.read_text().strip()
                if st in ("Charging", "Full"):
                    charger = "Connected 🔌"
                elif st in ("Discharging", "Not charging") and charger == "Unknown":
                    charger = "Not connected 🔋"
            except Exception:
                pass
    return cap, temp, charger


def watchdog_loop() -> None:
    last_alert = 0.0
    last_summary_day = ""
    miss_count = 0
    last_home_state: bool | None = None

    while True:
        try:
            cfg = load_cfg()
            token, chat_id = cfg["bot_token"], str(cfg["chat_id"])
            clips_dir = Path(cfg["clips_dir"])

            # Wi-Fi Presence Detection
            home_ip = cfg.get("home_ip", "")
            if cfg.get("presence_enabled", False) and home_ip:
                ping_ok = subprocess.run(
                    ["ping", "-c", "1", "-W", "2", home_ip],
                    capture_output=True,
                ).returncode == 0
                if ping_ok:
                    miss_count = 0
                    if last_home_state is not True:
                        last_home_state = True
                        if is_daemon_running():
                            subprocess.run(["systemctl", "--user", "stop", "cctv-daemon"], capture_output=True)
                            api_call(token, "sendMessage", {"chat_id": chat_id, "text": "Welcome home! CCTV turned off."})
                else:
                    miss_count += 1
                    if miss_count >= 3 and last_home_state is not False:
                        last_home_state = False
                        if not is_daemon_running():
                            subprocess.run(["systemctl", "--user", "start", "cctv-daemon"], capture_output=True)
                            api_call(token, "sendMessage", {"chat_id": chat_id, "text": "You're away — CCTV turned on."})

            cap, temp, _ = read_battery_info()
            now = time.time()
            if now - last_alert > 1800:
                alerts = []
                if cap is not None and cap < 20:
                    alerts.append(f"Low battery: {cap}%")
                if temp is not None and temp > 48.0:
                    alerts.append(f"High temp: {temp:.1f}C")
                if alerts:
                    api_call(token, "sendMessage", {"chat_id": chat_id, "text": "WARNING: " + ", ".join(alerts)})
                    last_alert = now

            dt = datetime.now(BD_TZ)
            today = dt.strftime("%Y-%m-%d")
            if dt.hour == int(cfg.get("daily_summary_hour", 22)) and last_summary_day != today:
                last_summary_day = today
                today_clips = [c for c in clips_dir.glob("*.mp4") if datetime.fromtimestamp(c.stat().st_mtime, BD_TZ).strftime("%Y-%m-%d") == today]
                free_gb = shutil.disk_usage(clips_dir).free / (1024 ** 3)
                api_call(token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": f"Daily Summary ({today}):\nMotion events today: {len(today_clips)}\nFree space: {free_gb:.1f} GB",
                })
        except Exception:
            pass
        time.sleep(60)


def handle_command(token: str, chat_id: str, text: str) -> None:
    t = text.strip()
    parts = t.split()
    cmd = parts[0].lower()
    arg = parts[1].lower() if len(parts) > 1 else ""
    cfg = load_cfg()
    clips_dir = Path(cfg["clips_dir"])

    if t.startswith("📹"):
        if is_daemon_running():
            subprocess.run(["systemctl", "--user", "stop", "cctv-daemon"], capture_output=True)
            send_menu_msg(token, chat_id, "CCTV: OFF ⚪", cfg)
        else:
            subprocess.run(["systemctl", "--user", "start", "cctv-daemon"], capture_output=True)
            send_menu_msg(token, chat_id, "CCTV: ON 🟢", cfg)
        return
    if t.startswith("🏠"):
        cfg["presence_enabled"] = not cfg.get("presence_enabled", False)
        save_cfg(cfg)
        state = "ON 🟢" if cfg["presence_enabled"] else "OFF ⚪"
        send_menu_msg(token, chat_id, f"Home Detect: {state}", cfg)
        return
    if t.startswith("📷"):
        order = [0, 1, 2]
        cur = cfg.get("camera_id", 0)
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else 0
        cfg["camera_id"] = nxt
        save_cfg(cfg)
        cam_names = {0: "Main (Back)", 1: "Front", 2: "Ultrawide"}
        if is_daemon_running():
            subprocess.run(["systemctl", "--user", "restart", "cctv-daemon"], capture_output=True)
        send_menu_msg(token, chat_id, f"Lens: {cam_names.get(nxt, str(nxt))}", cfg)
        return
    if t in ("📸 Snap", "📸"):
        cmd = "/snap"
    elif t in ("🎞️ Latest Clip", "🎞️ Latest", "🎞️"):
        cmd = "/latest"
    elif t in ("📅 Browse", "📅"):
        cmd = "/browse"
    elif t in ("📊 Status Report", "📊 Status", "📊"):
        cmd = "/status"

    if cmd in ("/start", "/help", "/menu"):
        send_dashboard(token, chat_id, cfg)

    elif cmd == "/browse":
        send_dates_menu(token, chat_id, clips_dir)

    elif cmd == "/at":
        time_str = t[3:].strip().upper()
        now_bd = datetime.now(BD_TZ)
        parsed = None
        for fmt in ("%I:%M %p", "%I:%M%p", "%I:%M:%S %p", "%I %p", "%I%p", "%H:%M", "%H:%M:%S"):
            try:
                tm = datetime.strptime(time_str, fmt)
                parsed = now_bd.replace(hour=tm.hour, minute=tm.minute, second=tm.second, microsecond=0)
                break
            except ValueError:
                pass
        if not parsed:
            send_menu_msg(token, chat_id, "Usage: /at 4:15 PM (or /at 16:15)", cfg)
        else:
            send_nearest_clip(token, chat_id, clips_dir, parsed, cfg)

    elif cmd == "/ago":
        if len(arg) >= 2 and arg[:-1].isdigit() and arg[-1] in ("m", "h", "s"):
            val, unit = int(arg[:-1]), arg[-1]
            delta = timedelta(minutes=val) if unit == "m" else (timedelta(hours=val) if unit == "h" else timedelta(seconds=val))
            send_nearest_clip(token, chat_id, clips_dir, datetime.now(BD_TZ) - delta, cfg)
        else:
            send_menu_msg(token, chat_id, "Usage: /ago 30m or /ago 2h", cfg)

    elif cmd == "/status":
        send_dashboard(token, chat_id, cfg)

    elif cmd == "/snap":
        if not is_daemon_running():
            api_call(token, "sendMessage", {"chat_id": chat_id, "text": "CCTV is disarmed. /arm first."})
            return
        SNAP_PATH.unlink(missing_ok=True)
        subprocess.run(["pkill", "-USR1", "-x", "cctv_daemon"], capture_output=True)
        for _ in range(30):
            if SNAP_PATH.exists() and SNAP_PATH.stat().st_size > 0:
                send_photo(token, chat_id, SNAP_PATH, datetime.now(BD_TZ).strftime("%Y-%m-%d %I:%M:%S %p"))
                return
            time.sleep(0.1)
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": "Snapshot timed out."})

    elif cmd == "/arm":
        if is_daemon_running():
            api_call(token, "sendMessage", {"chat_id": chat_id, "text": "Already armed."})
        else:
            subprocess.Popen(["/home/phablet/cam/cctv_daemon"], stdout=open("/home/phablet/cam/cctv.log", "a"), stderr=subprocess.STDOUT, start_new_session=True)
            api_call(token, "sendMessage", {"chat_id": chat_id, "text": "CCTV armed."})

    elif cmd == "/disarm":
        subprocess.run(["pkill", "-x", "cctv_daemon"], capture_output=True)
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": "CCTV disarmed."})

    elif cmd == "/latest":
        clips = sorted(clips_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if not clips:
            send_menu_msg(token, chat_id, "No clips recorded yet.", cfg)
        else:
            target = clips[-1]
            alerts = [c for c in clips if c.name.startswith("alert_")]
            if target.stat().st_size > 48 * 1024 * 1024 and alerts:
                target = alerts[-1]
            size_mb = target.stat().st_size / (1024 * 1024)
            send_menu_msg(token, chat_id, f"Sending {target.name} ({size_mb:.1f} MB)...", cfg)
            subprocess.Popen(["python3", "/home/phablet/cam/notify.py", str(target)])

    elif cmd == "/sensitivity" and arg in ("low", "medium", "high"):
        cfg["sensitivity"] = arg
        save_cfg(cfg)
        subprocess.run(["pkill", "-HUP", "-x", "cctv_daemon"], capture_output=True)
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": f"Sensitivity set to {arg}."})

    elif cmd == "/duration" and arg.isdigit() and 3 <= int(arg) <= 60:
        cfg["clip_seconds"] = int(arg)
        save_cfg(cfg)
        subprocess.run(["pkill", "-HUP", "-x", "cctv_daemon"], capture_output=True)
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": f"Clip duration set to {arg}s."})

    elif cmd == "/flash" and arg in ("on", "off"):
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": set_flash(arg == "on")})

    elif cmd == "/presence" and arg in ("on", "off"):
        cfg["presence_enabled"] = (arg == "on")
        save_cfg(cfg)
        api_call(token, "sendMessage", {"chat_id": chat_id, "text": f"Home detection {'enabled' if arg == 'on' else 'disabled'}."})


def main() -> None:
    threading.Thread(target=watchdog_loop, daemon=True).start()
    cfg = load_cfg()
    token = cfg["bot_token"]
    allowed_chat = str(cfg["chat_id"])
    offset = 0

    while True:
        try:
            res = api_call(token, "getUpdates", {"offset": offset, "timeout": 25})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cb = upd["callback_query"]
                    cb_chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
                    if cb_chat == allowed_chat:
                        handle_callback(token, cb_chat, cb)
                    continue
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = msg.get("text", "")
                if chat_id == allowed_chat and text:
                    handle_command(token, chat_id, text)
        except Exception as e:
            print("Poll error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
