#!/usr/bin/env python3
"""Send motion clip to Telegram and prune old clips."""
import json
import subprocess
import sys
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BD_TZ = ZoneInfo("Asia/Dhaka")
CONFIG_PATH = Path("/home/phablet/cam/config.json")


def prune_clips(clips_dir: Path, max_clips: int, max_age_days: int = 7) -> None:
    import time
    cutoff = time.time() - max_age_days * 86400
    clips = sorted(clips_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
    kept = []
    for p in clips:
        if p.stat().st_mtime < cutoff:
            try:
                p.unlink()
            except OSError:
                pass
        else:
            kept.append(p)
    while len(kept) > max_clips:
        oldest = kept.pop(0)
        try:
            oldest.unlink()
        except OSError:
            pass


def send_telegram_video(bot_token: str, chat_id: str, video_path: Path) -> bool:
    caption = f"Motion detected: {datetime.now(BD_TZ).strftime('%Y-%m-%d %I:%M:%S %p')}"
    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
    boundary = uuid.uuid4().hex
    parts = []

    for name, val in [("chat_id", chat_id), ("caption", caption)]:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    video_bytes = video_path.read_bytes()
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="video"; filename="{video_path.name}"\r\n'
        f"Content-Type: video/mp4\r\n\r\n".encode("utf-8")
    )
    parts.append(video_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    body = b"".join(parts)
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception as e:
        print("Telegram error:", e)
        return False


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: notify.py [--alert | <mp4_path>]")
        return 1

    cfg = json.loads(CONFIG_PATH.read_text())
    if sys.argv[1] == "--alert":
        import urllib.parse
        ts = datetime.now(BD_TZ).strftime("%Y-%m-%d %I:%M:%S %p")
        msg = f"Motion detected! ({ts})\nRecording clip..."
        data = urllib.parse.urlencode({"chat_id": cfg["chat_id"], "text": msg}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage", data=data, timeout=15)
        except Exception as e:
            print("Alert error:", e)
            return 1
        return 0

    video_path = Path(sys.argv[1])
    if not video_path.exists():
        print(f"File not found: {video_path}")
        return 1
    upload_path = video_path
    tmp_path = None
    if video_path.stat().st_size > 48 * 1024 * 1024:
        tmp_path = Path(f"/tmp/tg_{video_path.name}")
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(video_path),
            "-t", "20", "-vf", "scale=854:480", "-c:v", "libx264",
            "-preset", "ultrafast", "-crf", "30", "-c:a", "aac", "-b:a", "48k",
            str(tmp_path),
        ], timeout=60)
        if tmp_path.exists() and tmp_path.stat().st_size < 48 * 1024 * 1024:
            upload_path = tmp_path

    ok = send_telegram_video(cfg["bot_token"], cfg["chat_id"], upload_path)
    if tmp_path:
        tmp_path.unlink(missing_ok=True)
    if not ok:
        try:
            import urllib.parse
            msg = f"Clip too large or upload failed ({video_path.name}). Watch on local Wi-Fi."
            data = urllib.parse.urlencode({"chat_id": cfg["chat_id"], "text": msg}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage", data=data, timeout=15)
        except Exception:
            pass
    print("Telegram upload:", "OK" if ok else "FAILED")
    prune_clips(Path(cfg["clips_dir"]), int(cfg.get("max_clips", 200)))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
