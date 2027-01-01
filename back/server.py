import os
import json
import re
import base64
import hashlib
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlencode
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from pathlib import Path

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Obtiene la carpeta raíz del proyecto (un nivel arriba del directorio actual 'back')
BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config" / "config.json"
NOTIFICATIONS_PATH = BASE_DIR / "config" / "notifications.json"

DEFAULT_NOTIFICATIONS = {
    "enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "alert_cooldown_seconds": 900,
    "stale_file_seconds": 60,
    "notify_on_recovery": True,
    "auto_reboot_enabled": False,
    "auto_reboot_after_seconds": 180,
    "auto_reboot_cooldown_seconds": 1800,
    "auto_reboot_notify": True,
}

def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"Error loading config.json: File not found at {CONFIG_PATH}")
        raise

@app.get("/api/config")
def get_config():
    config = load_config()
    if not config:
        raise HTTPException(status_code=500, detail="Could not load config")
    return config

@app.get("/api/timeline")
def get_timeline(cam_name: str = Query(..., description="Name of the camera")):
    config = load_config()
    if not config or 'videos_folder' not in config:
        raise HTTPException(status_code=500, detail="videos_folder not configured")

    config_dir = os.path.join(os.path.dirname(__file__), '..', 'config')
    videos_folder = os.path.abspath(os.path.join(config_dir, config['videos_folder']))
    
    if not os.path.exists(videos_folder):
        raise HTTPException(status_code=500, detail=f"videos_folder does not exist: {videos_folder}")

    files_info = []
    
    # Regex ajustada para buscar archivos .mp4
    pattern_str = f"^{cam_name}_(\\d{{4}}-\\d{{2}}-\\d{{2}}_\\d{{2}}-\\d{{2}}-\\d{{2}})\\.mp4$"
    pattern = re.compile(pattern_str)

    for root_dir, _, files in os.walk(videos_folder):
        for file in files:
            match = pattern.match(file)
            if match:
                date_str = match.group(1)
                try:
                    dt = datetime.strptime(date_str, "%Y-%m-%d_%H-%M-%S")
                    timestamp = int(dt.timestamp())
                    
                    rel_path = os.path.relpath(os.path.join(root_dir, file), videos_folder)
                    rel_path = rel_path.replace('\\', '/')
                    
                    files_info.append({
                        "filepath": rel_path,
                        "timestamp": timestamp,
                        "filename": file
                    })
                except ValueError:
                    pass

    files_info.sort(key=lambda x: x["timestamp"])

    if len(files_info) > 0:
        files_info.pop()

    return {"files": files_info}


@app.get("/api/video/{filepath:path}")
def serve_video(filepath: str):
    config = load_config()
    if not config or 'videos_folder' not in config:
        raise HTTPException(status_code=500, detail="videos_folder not configured")
        
    config_dir = os.path.join(os.path.dirname(__file__), '..', 'config')
    videos_folder = os.path.abspath(os.path.join(config_dir, config['videos_folder']))
    full_path = os.path.join(videos_folder, filepath)
    
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Video not found")

    # Servir el MP4 directamente. FileResponse gestiona de forma nativa los Range Requests (seeking)
    return FileResponse(full_path, media_type="video/mp4")


def _get_camera_credentials(cam_id: str, ip: str):
    """Read camera credentials from env vars or go2rtc.yaml without storing them in config.json."""
    env_user = os.getenv(f"CAM_{cam_id.upper()}_USER") or os.getenv("CAMERA_USER")
    env_pass = os.getenv(f"CAM_{cam_id.upper()}_PASS") or os.getenv("CAMERA_PASS")
    if env_user and env_pass:
        return env_user, env_pass

    go2rtc_path = Path(os.getenv("GO2RTC_CONFIG_PATH", "/opt/go2rtc/go2rtc.yaml"))
    if go2rtc_path.exists():
        text = go2rtc_path.read_text(encoding="utf-8")
        m = re.search(rf"rtsp://([^:]+):([^@]+)@{re.escape(ip)}:", text)
        if m:
            return m.group(1), m.group(2)

    return None, None


def _send_onvif_reboot(ip: str, user: str, pwd: str):
    url = f"http://{ip}/onvif/device_service"
    nonce = os.urandom(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = hashlib.sha1(nonce + created.encode("utf-8") + pwd.encode("utf-8")).digest()

    wsse_ns = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
    wsu_ns = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
    pwd_type = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
    nonce_enc = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"

    env = f'''<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
  <s:Header>
    <wsse:Security xmlns:wsse="{wsse_ns}" xmlns:wsu="{wsu_ns}">
      <wsse:UsernameToken>
        <wsse:Username>{user}</wsse:Username>
        <wsse:Password Type="{pwd_type}">{base64.b64encode(digest).decode()}</wsse:Password>
        <wsse:Nonce EncodingType="{nonce_enc}">{base64.b64encode(nonce).decode()}</wsse:Nonce>
        <wsu:Created>{created}</wsu:Created>
      </wsse:UsernameToken>
    </wsse:Security>
  </s:Header>
  <s:Body>
    <SystemReboot xmlns="http://www.onvif.org/ver10/device/wsdl"/>
  </s:Body>
</s:Envelope>'''

    req = urllib.request.Request(
        url,
        data=env.encode("utf-8"),
        headers={"Content-Type": "application/soap+xml; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        body = r.read().decode("utf-8", errors="replace")
        msg = "Reboot command accepted"
        try:
            root = ET.fromstring(body)
            for elem in root.iter():
                if elem.tag.split("}")[-1] == "Message" and elem.text:
                    msg = elem.text.strip()
                    break
        except Exception:
            pass
        return r.status, msg


@app.post("/api/camera/{cam_id}/reboot")
def reboot_camera(cam_id: str):
    config = load_config()
    cameras = config.get("cameras", [])
    cam = next((c for c in cameras if c.get("id") == cam_id), None)
    if not cam:
        raise HTTPException(status_code=404, detail=f"Camera '{cam_id}' not found")
    if not cam.get("can_reboot"):
        raise HTTPException(status_code=400, detail=f"Remote reboot is not enabled for '{cam_id}'")

    ip = cam.get("ip")
    if not ip:
        raise HTTPException(status_code=500, detail=f"No IP configured for '{cam_id}'")

    user, pwd = _get_camera_credentials(cam_id, ip)
    if not user or not pwd:
        raise HTTPException(
            status_code=500,
            detail="Camera credentials not found (set GO2RTC_CONFIG_PATH or CAMERA_USER/CAMERA_PASS env vars)"
        )

    try:
        status, message = _send_onvif_reboot(ip, user, pwd)
        return {"ok": True, "camera": cam_id, "status": status, "message": message}
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Camera rejected reboot (HTTP {e.code})")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not reach camera {ip}: {e}")


# ============================================
# Notifications (Telegram) Configuration
# ============================================

class NotificationSettings(BaseModel):
    enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    alert_cooldown_seconds: int = 900
    stale_file_seconds: int = 60
    notify_on_recovery: bool = True
    auto_reboot_enabled: bool = False
    auto_reboot_after_seconds: int = 180
    auto_reboot_cooldown_seconds: int = 1800
    auto_reboot_notify: bool = True


def _load_notifications() -> dict:
    data = dict(DEFAULT_NOTIFICATIONS)
    if NOTIFICATIONS_PATH.exists():
        try:
            saved = json.loads(NOTIFICATIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                data.update(saved)
        except Exception:
            pass
    return data


def _save_notifications(data: dict):
    NOTIFICATIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    NOTIFICATIONS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def _send_telegram_message(token: str, chat_id: str, text: str):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urlencode({
        "chat_id": chat_id,
        "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=8) as r:
        body = json.loads(r.read().decode("utf-8", errors="replace"))
        if not body.get("ok"):
            raise RuntimeError(body.get("description") or "Telegram API error")


@app.get("/api/notifications")
def get_notifications():
    data = _load_notifications()
    token = data.get("telegram_bot_token", "")
    return {
        "enabled": bool(data.get("enabled", False)),
        "has_token": bool(token),
        "telegram_bot_token_masked": _mask_token(token),
        "telegram_chat_id": str(data.get("telegram_chat_id", "")),
        "alert_cooldown_seconds": int(data.get("alert_cooldown_seconds", 900)),
        "stale_file_seconds": int(data.get("stale_file_seconds", 60)),
        "notify_on_recovery": bool(data.get("notify_on_recovery", True)),
        "auto_reboot_enabled": bool(data.get("auto_reboot_enabled", False)),
        "auto_reboot_after_seconds": int(data.get("auto_reboot_after_seconds", 180)),
        "auto_reboot_cooldown_seconds": int(data.get("auto_reboot_cooldown_seconds", 1800)),
        "auto_reboot_notify": bool(data.get("auto_reboot_notify", True)),
    }


@app.put("/api/notifications")
def update_notifications(settings: NotificationSettings):
    existing = _load_notifications()
    token = settings.telegram_bot_token.strip()
    if not token:
        token = existing.get("telegram_bot_token", "")

    data = {
        "enabled": settings.enabled,
        "telegram_bot_token": token,
        "telegram_chat_id": settings.telegram_chat_id.strip(),
        "alert_cooldown_seconds": max(60, min(settings.alert_cooldown_seconds, 86400)),
        "stale_file_seconds": max(20, min(settings.stale_file_seconds, 600)),
        "notify_on_recovery": settings.notify_on_recovery,
        "auto_reboot_enabled": settings.auto_reboot_enabled,
        "auto_reboot_after_seconds": max(60, min(settings.auto_reboot_after_seconds, 3600)),
        "auto_reboot_cooldown_seconds": max(300, min(settings.auto_reboot_cooldown_seconds, 86400)),
        "auto_reboot_notify": settings.auto_reboot_notify,
    }
    _save_notifications(data)
    return {
        "ok": True,
        "enabled": data["enabled"],
        "has_token": bool(data["telegram_bot_token"]),
        "telegram_bot_token_masked": _mask_token(data["telegram_bot_token"]),
        "telegram_chat_id": data["telegram_chat_id"],
        "alert_cooldown_seconds": data["alert_cooldown_seconds"],
        "stale_file_seconds": data["stale_file_seconds"],
        "notify_on_recovery": data["notify_on_recovery"],
        "auto_reboot_enabled": data["auto_reboot_enabled"],
        "auto_reboot_after_seconds": data["auto_reboot_after_seconds"],
        "auto_reboot_cooldown_seconds": data["auto_reboot_cooldown_seconds"],
        "auto_reboot_notify": data["auto_reboot_notify"],
    }


@app.post("/api/notifications/test")
def test_notifications():
    data = _load_notifications()
    token = (data.get("telegram_bot_token") or "").strip()
    chat_id = (data.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        raise HTTPException(status_code=400, detail="Save your Telegram Bot Token and Chat ID first")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        _send_telegram_message(
            token,
            chat_id,
            f"📷 Camera Recorder test alert ({now_str})\nTelegram notifications are working."
        )
        return {"ok": True, "message": "Test message sent to Telegram"}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:200]
        raise HTTPException(status_code=502, detail=f"Telegram error (HTTP {e.code}): {detail}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not send Telegram message: {e}")

if __name__ == "__main__":
    import uvicorn
    print("Starting FastAPI backend server for Camera Recorder...")
    uvicorn.run("server:app", host="0.0.0.0", port=5000, reload=True)