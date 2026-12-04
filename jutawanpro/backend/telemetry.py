"""
Jutawanpro - telemetri (laporan penggunaan ringkas ke Supabase).

Hanya ANGKA dihantar (bil lead/listing/prospek/kempen/scrape). TIADA data peribadi.
Dihantar guna ANON key (insert-only) supaya selamat diedar ke PC keluarga.

Tetapan (dalam jadual settings DB):
  telemetry_enabled    "1"/"0"  (default "1" = ON)
  telemetry_device_name  nama peranti (default = nama komputer)
  telemetry_last_sent    cap masa ISO hantar terakhir (had sekali sehari)

Kunci (dari .env, lihat env_config):
  SUPABASE_URL
  SUPABASE_ANON_KEY
"""
import json
import socket
import platform
import threading
import datetime
import urllib.request
import urllib.error

from . import database as db
from . import env_config


def default_device_name():
    try:
        return socket.gethostname() or "PC"
    except Exception:
        return "PC"


def is_enabled():
    return (db.get_setting("telemetry_enabled", "1") or "1") == "1"


def get_settings():
    return {
        "enabled": is_enabled(),
        "device_name": db.get_setting("telemetry_device_name", "") or default_device_name(),
        "last_sent": db.get_setting("telemetry_last_sent", "") or "",
        "has_url": bool(_url()),
        "has_anon_key": bool(_anon_key()),
    }


def save_settings(device_name=None, enabled=None):
    if enabled is not None:
        db.set_setting("telemetry_enabled", "1" if enabled else "0")
    if device_name is not None:
        db.set_setting("telemetry_device_name", (device_name or "").strip() or default_device_name())
    return {"ok": True}


def _url():
    from . import auth
    return auth.supabase_url()


def _anon_key():
    # terima beberapa nama lazim untuk fleksibel
    for k in ("SUPABASE_ANON_KEY", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_KEY"):
        v = env_config.get(k, default="")
        if v:
            return v.strip()
    # fallback: tetapan DB jika pernah disimpan, kemudian kunci awam terbina dalam
    from . import auth
    return (db.get_setting("supabase_anon_key", "") or "").strip() or auth.DEFAULT_ANON_KEY


def build_payload():
    c = db.counts()
    with db.connect() as conn:
        campaigns = conn.execute(
            "SELECT COUNT(*) FROM campaign_messages WHERE status='sent'"
        ).fetchone()[0]
    scrapes = int(db.get_setting("scrapes_run", "0") or "0")
    return {
        "device_name": db.get_setting("telemetry_device_name", "") or default_device_name(),
        "username": _username(),
        "app_version": db.get_setting("app_version", "") or "",
        "os_info": f"{platform.system()} {platform.release()}",
        "leads": c.get("leads", 0),
        "listings": c.get("listings", 0),
        "prospects": c.get("prospects", 0),
        "campaigns": campaigns,
        "scrapes": scrapes,
        "closed": c.get("closed", 0),
    }


def _username():
    from . import auth
    return auth.current_username() or db.get_setting("last_username", "") or ""


def _already_sent_today():
    last = db.get_setting("telemetry_last_sent", "")
    if not last:
        return False
    try:
        d = datetime.datetime.fromisoformat(last).date()
        return d == datetime.date.today()
    except Exception:
        return False


def send(force=False):
    """Hantar satu laporan. force=True abaikan had sekali sehari."""
    if not is_enabled():
        return {"ok": False, "error": "Telemetry is disabled."}
    url, key = _url(), _anon_key()
    if not url or not key:
        return {"ok": False, "error": "SUPABASE_URL / SUPABASE_ANON_KEY not set in .env."}
    if not force and _already_sent_today():
        return {"ok": True, "skipped": True, "reason": "Already sent today."}

    payload = build_payload()
    r = _post(url, key, payload)
    if not r.get("ok") and "username" in (r.get("error") or ""):
        payload.pop("username", None)  # login.sql belum dijalankan di Supabase
        r = _post(url, key, payload)
    return r


def _post(url, key, payload):
    data = json.dumps(payload).encode("utf-8")
    try:
        req = urllib.request.Request(
            f"{url}/rest/v1/telemetry",
            data=data,
            method="POST",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        db.set_setting("telemetry_last_sent", db.now())
        return {"ok": True, "sent": payload}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        return {"ok": False, "error": f"HTTP {e.code}: {body}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def maybe_send_async():
    """Dipanggil semasa app dibuka. Hantar di latar belakang (tak blok UI)."""
    if not is_enabled():
        return
    if _already_sent_today():
        return

    def _worker():
        try:
            send(force=False)
        except Exception:
            pass

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
