#!/usr/bin/env python3
import os
import re
import sys
import json
import time
import base64
import hashlib
import signal
import datetime
import threading
import subprocess
import urllib.request
from urllib.parse import urlencode
from pathlib import Path
from collections import deque

RECORDINGS_DIR = "/data"
LOG_BUFFERS = {}
STARTUP_GRACE_SECONDS = 45  # Do not send Telegram alerts during initial startup/restart
BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config" / "config.json"
NOTIFICATIONS_PATH = BASE_DIR / "config" / "notifications.json"
GO2RTC_CONFIG_PATH = Path(os.getenv("GO2RTC_CONFIG_PATH", "/opt/go2rtc/go2rtc.yaml"))

CAMERAS = {
    "balcon": "http://localhost:1984/api/stream.mp4?src=balcon",
    "comedor": "http://localhost:1984/api/stream.mp4?src=comedor",
    "estudio": "http://localhost:1984/api/stream.mp4?src=estudio",
    "terraza": "http://localhost:1984/api/stream.mp4?src=terraza",
}

def log(msg):
    timestamp = datetime.datetime.now().strftime("[%Y-%m-%d %H:%M:%S.%f]")
    print(f"{timestamp} {msg}", flush=True)


def load_notifications_config():
    defaults = {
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
    if NOTIFICATIONS_PATH.exists():
        try:
            saved = json.loads(NOTIFICATIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                defaults.update(saved)
        except Exception as e:
            log(f"[WARN] No se pudo leer {NOTIFICATIONS_PATH}: {e}")
    return defaults


def get_rebootable_camera_info(cam_name):
    if not CONFIG_PATH.exists():
        return None
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        for cam in cfg.get("cameras", []):
            if cam.get("id") == cam_name and cam.get("can_reboot") and cam.get("ip"):
                return cam
    except Exception:
        pass
    return None


def send_onvif_reboot(cam_name, ip):
    if not GO2RTC_CONFIG_PATH.exists():
        return False, "go2rtc.yaml no encontrado"
    try:
        text = GO2RTC_CONFIG_PATH.read_text(encoding="utf-8")
        m = re.search(rf"rtsp://([^:]+):([^@]+)@{re.escape(ip)}:", text)
        if not m:
            return False, f"credenciales no encontradas para {ip}"
        user, pwd = m.group(1), m.group(2)

        nonce = os.urandom(16)
        created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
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
            f"http://{ip}/onvif/device_service",
            data=env.encode("utf-8"),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
            return r.status == 200, f"HTTP {r.status}"
    except Exception as e:
        return False, str(e)


def maybe_auto_reboot(cam_name, state, notif_cfg, now_ts):
    if not notif_cfg.get("auto_reboot_enabled"):
        return
    if state["down_since"] is None:
        return

    after_sec = max(60, int(notif_cfg.get("auto_reboot_after_seconds", 180)))
    cooldown_sec = max(300, int(notif_cfg.get("auto_reboot_cooldown_seconds", 1800)))
    down_for = now_ts - state["down_since"]

    if down_for < after_sec:
        return
    if now_ts - state["last_reboot_at"] < cooldown_sec:
        return

    cam_info = get_rebootable_camera_info(cam_name)
    if not cam_info:
        return

    ip = cam_info["ip"]
    state["last_reboot_at"] = now_ts
    ok, detail = send_onvif_reboot(cam_name, ip)
    down_min = max(1, int(down_for // 60))

    if ok:
        log(f"[INFO] Reinicio ONVIF automático enviado a {cam_name} ({ip}): {detail}.")
        if notif_cfg.get("auto_reboot_notify", True):
            send_telegram_alert(
                notif_cfg,
                f"🔄 📷 Cámara '{cam_name}' lleva {down_min} min caída — reinicio ONVIF automático enviado ({ip})."
            )
    else:
        log(f"[WARN] Falló el reinicio ONVIF automático de {cam_name} ({ip}): {detail}.")
        if notif_cfg.get("auto_reboot_notify", True):
            send_telegram_alert(
                notif_cfg,
                f"⚠️ 📷 Falló el reinicio ONVIF automático de '{cam_name}' ({ip}): {detail}"
            )


def send_telegram_alert(cfg, text):
    if not cfg.get("enabled"):
        return
    token = (cfg.get("telegram_bot_token") or "").strip()
    chat_id = (cfg.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
    except Exception as e:
        log(f"[WARN] Error enviando alerta Telegram: {e}")


def get_latest_recording_sig(cam_name):
    today_dir = os.path.join(RECORDINGS_DIR, datetime.datetime.now().strftime("%Y-%m-%d"))
    if not os.path.isdir(today_dir):
        return None
    prefix = f"{cam_name}_"
    latest_mtime = -1
    latest_sig = None
    try:
        with os.scandir(today_dir) as entries:
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name.endswith(".mp4"):
                    st = entry.stat()
                    if st.st_mtime >= latest_mtime:
                        latest_mtime = st.st_mtime
                        latest_sig = (entry.name, st.st_size, int(st.st_mtime))
    except Exception:
        return None
    return latest_sig

NFS_SHARE = "192.168.68.100:/volume1/cameras"

def ensure_directory():
    if not os.path.ismount(RECORDINGS_DIR):
        log(f"[WARN] {RECORDINGS_DIR} no está montado. Intentando montar {NFS_SHARE}...")
        try:
            subprocess.run(
                ["mount", "-t", "nfs", NFS_SHARE, RECORDINGS_DIR], 
                check=True, 
                timeout=10
            )
            time.sleep(1)
        except Exception as e:
            log(f"[ERROR] Falló el montaje de {NFS_SHARE}: {e}")

    if not os.path.ismount(RECORDINGS_DIR):
        log(f"[CRÍTICO] {RECORDINGS_DIR} NO es un punto de montaje activo. Abortando script.")
        sys.exit(1)

    # Crear directorio de hoy y de mañana para prevenir fallos a las 00:00h
    today_dir = os.path.join(RECORDINGS_DIR, datetime.datetime.now().strftime("%Y-%m-%d"))
    tomorrow = datetime.datetime.now() + datetime.timedelta(days=1)
    tomorrow_dir = os.path.join(RECORDINGS_DIR, tomorrow.strftime("%Y-%m-%d"))
    
    os.makedirs(today_dir, exist_ok=True)
    os.makedirs(tomorrow_dir, exist_ok=True)

def start_recording(cam_name, stream_url):
    output_pattern = os.path.join(
        RECORDINGS_DIR, "%Y-%m-%d", f"{cam_name}_%Y-%m-%d_%H-%M-%S.mp4"
    )

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        # --- LÍMITES STRICTOS DE MEMORIA Y BÚFER ---
        "-probesize", "32K",            # Solo analiza 32KB para iniciar (evita bufer en RAM)
        "-analyzeduration", "0",        # Tiempo de análisis 0
        "-fflags", "+nobuffer+discardcorrupt", # Si hay frames corruptos los tira, no los guarda
        "-reconnect", "1",
        "-reconnect_at_eof", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "2",
        # ---------------------------------------------
        "-i", stream_url,
        "-c", "copy",
        "-max_delay", "500000",         # Búfer máximo de red de 0.5s
        "-f", "segment",
        "-segment_time", "900",
        "-segment_atclocktime", "1",
        "-strftime", "1",
        "-reset_timestamps", "1",
        "-movflags", "+frag_keyframe+empty_moov",
        output_pattern,
    ]

    proc = subprocess.Popen(
        cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, bufsize=1
    )

    LOG_BUFFERS[cam_name] = deque(maxlen=20)

    def _consume_stderr(p, name):
        try:
            if p.stderr:
                for line in iter(p.stderr.readline, ""):
                    if not line:
                        break
                    buf = LOG_BUFFERS.get(name)
                    if buf is not None:
                        buf.append(line.strip())
        except Exception:
            pass
        finally:
            if p.stderr and not p.stderr.closed:
                p.stderr.close()

    thread = threading.Thread(
        target=_consume_stderr, args=(proc, cam_name), daemon=True
    )
    thread.start()

    return proc

def main():
    ensure_directory()
    log("Iniciando servicio unificado de grabación NVR...")

    processes = {}
    start_times = {}
    script_started_at = time.time()
    cam_state = {
        name: {
            "down_since": None,
            "last_alert_at": 0.0,
            "last_reboot_at": 0.0,
            "last_sig": None,
            "last_progress_at": time.time(),
        }
        for name in CAMERAS
    }
    running = True

    def signal_handler(signum, frame):
        nonlocal running
        log("Deteniendo servicio y finalizando grabaciones...")
        running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    for name, url in CAMERAS.items():
        log(f"Lanzando grabación para {name}...")
        processes[name] = start_recording(name, url)
        start_times[name] = time.time()

    last_dir_check = time.time()

    while running:
        time.sleep(5)

        # Mantenimiento de directorios cada 1 hora (asegura la carpeta del día siguiente)
        if time.time() - last_dir_check > 3600:
            ensure_directory()
            last_dir_check = time.time()

        for name, url in CAMERAS.items():
            if not running:
                break
            proc = processes.get(name)
            state = cam_state[name]
            notif_cfg = load_notifications_config()
            cooldown = max(60, int(notif_cfg.get("alert_cooldown_seconds", 900)))
            stale_limit = max(20, int(notif_cfg.get("stale_file_seconds", 60)))

            # 1. Si el proceso ha muerto por error/corte
            if proc is not None:
                retcode = proc.poll()
                elapsed = time.time() - start_times.get(name, time.time())
                now_ts = time.time()
                now = datetime.datetime.now()

                if retcode is not None:
                    duration = int(now_ts - start_times.get(name, now_ts))
                    last_errors = list(LOG_BUFFERS.get(name, []))
                    err_detail = last_errors[-1] if last_errors else f"exit code {retcode}"
                    err_msg = f" | Último error FFmpeg: '{last_errors[-1]}'" if last_errors else ""

                    log(f"[ALERTA] Caída detectada en {name} (Código: {retcode}, Duración: {duration}s){err_msg}.")

                    # Give systemd SIGTERM a moment to flip `running = False` before alerting
                    time.sleep(1.0)
                    if not running:
                        break

                    if state["down_since"] is None:
                        state["down_since"] = now_ts
                    if running and (now_ts - script_started_at) >= STARTUP_GRACE_SECONDS and (now_ts - state["last_alert_at"]) >= cooldown:
                        send_telegram_alert(
                            notif_cfg,
                            f"🔴 📷 Cámara '{name}' caída / offline\nMotivo: {err_detail}\nDuración previa: {duration}s"
                        )
                        state["last_alert_at"] = now_ts

                    maybe_auto_reboot(name, state, notif_cfg, now_ts)

                    # Limpiar explícitamente el buffer antiguo
                    LOG_BUFFERS[name].clear()
                    time.sleep(5)

                    log(f"Lanzando grabación para {name}...")
                    processes[name] = start_recording(name, url)
                    start_times[name] = time.time()
                    state["last_progress_at"] = time.time()
                    continue

                # 1b. Comprobar si la grabación avanza (detector de stream congelado)
                sig = get_latest_recording_sig(name)
                if sig is not None and sig != state["last_sig"]:
                    state["last_sig"] = sig
                    state["last_progress_at"] = now_ts

                    # Recuperación confirmada: el archivo vuelve a crecer
                    if state["down_since"] is not None:
                        downtime = int(now_ts - state["down_since"])
                        log(f"[INFO] Cámara {name} recuperada (inactiva {downtime}s).")
                        if notif_cfg.get("notify_on_recovery", True):
                            send_telegram_alert(
                                notif_cfg,
                                f"🟢 📷 Cámara '{name}' recuperada y grabando de nuevo (caída durante {downtime}s)."
                            )
                        state["down_since"] = None
                        state["last_alert_at"] = 0.0
                elif elapsed >= max(stale_limit, STARTUP_GRACE_SECONDS) and (now_ts - state["last_progress_at"]) >= stale_limit:
                    stalled_for = int(now_ts - state["last_progress_at"])
                    log(f"[ALERTA] Grabación congelada en {name} (sin nuevos datos durante {stalled_for}s). Reiniciando FFmpeg...")

                    if state["down_since"] is None:
                        state["down_since"] = now_ts
                    if running and (now_ts - state["last_alert_at"]) >= cooldown:
                        send_telegram_alert(
                            notif_cfg,
                            f"⚠️ 📷 Cámara '{name}' congelada\nSin nuevos datos en la grabación durante {stalled_for}s. Reiniciando FFmpeg."
                        )
                        state["last_alert_at"] = now_ts

                    maybe_auto_reboot(name, state, notif_cfg, now_ts)

                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()

                    LOG_BUFFERS[name].clear()
                    time.sleep(2)
                    log(f"Lanzando grabación para {name}...")
                    processes[name] = start_recording(name, url)
                    start_times[name] = time.time()
                    state["last_progress_at"] = time.time()
                    continue

                # 2. Rotación preventiva: solo en el minuto :00 (entre el segundo 00 y el 10)
                # y si el proceso lleva al menos 3h 50m activo (13800s)
                if elapsed >= 13800 and now.minute == 0 and now.second <= 10:
                    log(f"[INFO] Rotación limpia alineada a la hora para {name}...")
                    
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()

                    LOG_BUFFERS[name].clear()
                    time.sleep(1)

                    log(f"Lanzando grabación para {name}...")
                    processes[name] = start_recording(name, url)
                    start_times[name] = time.time()
                    state["last_progress_at"] = time.time()

    for name, proc in processes.items():
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

if __name__ == "__main__":
    main()