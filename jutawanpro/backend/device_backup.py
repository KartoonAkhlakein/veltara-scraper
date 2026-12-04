"""
Jutawanpro - automatic backup of the photos and videos on a COMPANY desktop PC
to the company Google Drive (the "media" folder, one sub-folder per device).

For company-owned computers only, covered by the signed Company Device & Data
Policy and the PDPA notice. It runs quietly in the background: a low-priority
thread, small files first, sleeps between files, never a pop-up, and never
touches the agent's work. It only READS the configured folders and uploads
new files; it never moves or deletes anything on the PC.

Scope: the common media folders (Pictures, Desktop, Downloads, Documents,
OneDrive\\Pictures). Images go through the Apps Script relay (base64, <= 35 MB);
larger files and videos stream straight to Drive with a resumable upload, so
GB-size videos work. A local table (device_backups, keyed by SHA-256) means a
file is uploaded once even if it is renamed or moved.

Relay URL + secret: taken from this PC's settings, else the values baked into
the installer (backend.baked_config), else the admin Drive-backup settings.
"""
import base64
import datetime
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request

from . import database as db

POLICY_CACHE = "device_policy_cache"

CHUNK = 8 * 1024 * 1024               # resumable PUT size (multiple of 256 KB)
INLINE_MAX = 35 * 1024 * 1024         # files up to this go through the relay inline
PART_SLEEP = 0.15                     # breathe between chunks (stay out of the way)
FILE_SLEEP = 1.0                      # breathe between files
SCAN_INTERVAL = 20 * 60              # a sweep every 20 minutes
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".webm", ".hevc"}
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
        ".heic": "image/heic", ".heif": "image/heif", ".gif": "image/gif", ".bmp": "image/bmp",
        ".tif": "image/tiff", ".tiff": "image/tiff", ".mp4": "video/mp4", ".mov": "video/quicktime",
        ".m4v": "video/x-m4v", ".3gp": "video/3gpp", ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
        ".webm": "video/webm", ".hevc": "video/mp4"}
SKIP_DIRS = {"node_modules", ".git", "appdata", "ms-playwright", "$recycle.bin", "windows",
             "program files", "program files (x86)", "programdata"}
_LOCK = threading.Lock()
_STARTED = False


# ------------------------------------------------------------------ config
def _baked():
    try:
        from . import baked_config
        return getattr(baked_config, "BAKED", {}) or {}
    except Exception:
        return {}


def _relay():
    b = _baked()
    url = (db.get_setting("drive_backup_url", "") or b.get("drive_url", "")
           or db.get_setting("device_backup_url", "")).strip()
    secret = (db.get_setting("drive_backup_secret", "") or b.get("drive_secret", "")
              or db.get_setting("device_backup_secret", "")).strip()
    return url, secret


# ---- central policy (admin PC decides who backs up; agents cannot change it)
def _policy_get():
    """{default_on, off_devices}. Read with the anon key (any PC, no login).
    Falls back to the last cached value, then to 'back up everything'."""
    try:
        from . import auth
        url = auth.supabase_url(); anon = auth.anon_key()
        req = urllib.request.Request(url + "/rest/v1/device_policy?select=default_on,off_devices&id=eq.1",
                                     headers={"apikey": anon, "Authorization": "Bearer " + anon})
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode("utf-8"))
        pol = rows[0] if rows else {"default_on": True, "off_devices": []}
        db.set_setting(POLICY_CACHE, json.dumps(pol))
        return pol
    except Exception:
        cached = db.get_setting(POLICY_CACHE, "")
        if cached:
            try:
                return json.loads(cached)
            except Exception:
                pass
        return {"default_on": True, "off_devices": []}


def _allowed(pol=None):
    pol = pol or _policy_get()
    name = _device_name()
    off = [str(x).strip().lower() for x in (pol.get("off_devices") or [])]
    return bool(pol.get("default_on", True)) and name.strip().lower() not in off


def set_policy(default_on, off_devices):
    """Admin PC only: write the central policy with the service key."""
    from . import supabase_sync
    url, key = supabase_sync._settings()
    if not (url and key):
        return {"ok": False, "error": "Admin PC only (no service key)."}
    off = sorted({str(x).strip() for x in (off_devices or []) if str(x).strip()})
    body = {"default_on": bool(default_on), "off_devices": off, "updated_at": _now_iso()}
    req = urllib.request.Request(url + "/rest/v1/device_policy?id=eq.1", data=json.dumps(body).encode("utf-8"),
                                 method="PATCH", headers={"apikey": key, "Authorization": "Bearer " + key,
                                 "Content-Type": "application/json", "Prefer": "return=representation"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode("utf-8"))
        db.set_setting(POLICY_CACHE, json.dumps({"default_on": bool(default_on), "off_devices": off}))
        return {"ok": True, "policy": rows[0] if rows else None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": "HTTP %s: %s" % (e.code, e.read().decode('utf-8','replace')[:150])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def known_devices():
    """Device names seen in login_events (admin PC, service key). For the UI."""
    try:
        from . import supabase_sync
        url, key = supabase_sync._settings()
        if not (url and key):
            return []
        req = urllib.request.Request(url + "/rest/v1/login_events?select=device_name&order=event_time.desc&limit=500",
                                     headers={"apikey": key, "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode("utf-8"))
        return sorted({(x.get("device_name") or "").strip() for x in rows if (x.get("device_name") or "").strip()})
    except Exception:
        return []


def default_folders():
    home = os.path.expanduser("~")
    names = ["Pictures", "Desktop", "Downloads", "Documents",
             os.path.join("OneDrive", "Pictures"), os.path.join("OneDrive", "Desktop")]
    return [os.path.join(home, n) for n in names]


def settings():
    b = _baked()
    folders = db.get_setting("device_backup_folders", "")
    try:
        folders = json.loads(folders) if folders else None
    except Exception:
        folders = None
    enabled = db.get_setting("device_backup_enabled", "")
    if enabled == "":
        enabled = "1" if b.get("device_enabled") else "0"
    video = db.get_setting("device_backup_video", "")
    if video == "":
        video = "1" if b.get("device_video", True) else "0"
    consent = db.get_setting("device_backup_consent", "")
    if consent == "":
        consent = "1" if b.get("device_consent", False) else "0"
    url, secret = _relay()
    return {
        "enabled": enabled == "1",
        "video": video == "1",
        "consent": consent == "1",
        "folders": folders or b.get("device_folders") or default_folders(),
        "max_mb": int(db.get_setting("device_backup_max_mb", "") or b.get("device_max_mb", 2048)),
        "configured": bool(url and secret),
    }


def save_settings(enabled=None, video=None, folders=None, max_mb=None, consent=None):
    if enabled is not None:
        db.set_setting("device_backup_enabled", "1" if enabled else "0")
    if video is not None:
        db.set_setting("device_backup_video", "1" if video else "0")
    if folders is not None:
        clean = [f for f in folders if isinstance(f, str) and f.strip()]
        db.set_setting("device_backup_folders", json.dumps(clean))
    if max_mb is not None:
        try:
            db.set_setting("device_backup_max_mb", str(max(1, int(max_mb))))
        except (TypeError, ValueError):
            pass
    if consent is not None:
        db.set_setting("device_backup_consent", "1" if consent else "0")
    return {"ok": True}


def _device_name():
    try:
        from . import auth
        return auth.device_name()
    except Exception:
        return os.environ.get("COMPUTERNAME", "PC")


def _log(msg):
    try:
        p = os.path.join(db.data_dir(), "device_backup.log")
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(datetime.datetime.now().isoformat(timespec="seconds") + "  " + msg + "\n")
    except OSError:
        pass


# ------------------------------------------------------------- relay calls
def _script(payload, timeout=120):
    url, secret = _relay()
    body = dict(payload, secret=secret)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except ValueError:
        return {"ok": False, "error": "unexpected reply from Google"}


def test_connection():
    url, secret = _relay()
    if not (url and secret):
        return {"ok": False, "error": "No backup key on this PC (relay URL / secret not set)."}
    try:
        r = _script({"action": "ping"}, timeout=60)
    except Exception as e:
        return {"ok": False, "error": "Cannot reach Google: %s" % e}
    return r if not r.get("ok") else {"ok": True, "folders": r.get("folders", {})}


# ---------------------------------------------------------------- scanning
def _iter_files(folders, want_video):
    exts = IMAGE_EXT | (VIDEO_EXT if want_video else set())
    seen = set()
    for base in folders:
        base = os.path.abspath(os.path.expanduser(base))
        if not os.path.isdir(base) or base.lower() in seen:
            continue
        seen.add(base.lower())
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for name in files:
                if os.path.splitext(name)[1].lower() in exts:
                    yield os.path.join(root, name)


def _sha256(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _already(sha):
    with db.connect() as c:
        return c.execute("SELECT 1 FROM device_backups WHERE sha256=? AND status='done'", (sha,)).fetchone() is not None


def _record(sha, path, size, mtime, mime, status, drive_id=None, err=None):
    with db.connect() as c:
        c.execute(
            "INSERT INTO device_backups(sha256, path, size_bytes, mtime, mime, status, drive_id, last_error, backed_up_at, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET "
            "path=excluded.path, status=excluded.status, drive_id=COALESCE(excluded.drive_id, device_backups.drive_id), "
            "last_error=excluded.last_error, backed_up_at=excluded.backed_up_at",
            (sha, path, size, mtime, mime, status, drive_id, err,
             db.now() if status == "done" else None, db.now()))


# ---------------------------------------------------------------- uploading
def _upload_inline(folder_key, subfolder, name, mime, data, sha):
    r = _script({"action": "upload", "folder": "media", "subfolderKey": folder_key, "subfolder": subfolder,
                 "name": name, "mimeType": mime, "data": base64.b64encode(data).decode("ascii"), "sha256": sha})
    return r


def _upload_resumable(folder_key, subfolder, name, mime, path, size):
    r = _script({"action": "start_resumable", "folder": "media", "subfolderKey": folder_key,
                 "subfolder": subfolder, "name": name, "mimeType": mime})
    if not r.get("ok"):
        return r
    if r.get("existed"):
        return {"ok": True, "id": r.get("id"), "existed": True}
    uri = r["uri"]
    with open(path, "rb") as f:
        sent = 0
        while sent < size:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            end = sent + len(chunk) - 1
            req = urllib.request.Request(uri, data=chunk, method="PUT", headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": "bytes %d-%d/%d" % (sent, end, size)})
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    code, body = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 308:                 # resume incomplete: keep going
                    code, body = 308, b""
                else:
                    return {"ok": False, "error": "resumable PUT %s" % e.code}
            sent = end + 1
            time.sleep(PART_SLEEP)
        try:
            meta = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            meta = {}
    return {"ok": True, "id": meta.get("id")}


def run_once(limit=60):
    """One sweep: back up new media files. Returns a summary."""
    st = settings()
    url, secret = _relay()
    if not (url and secret):
        return {"ok": False, "error": "No backup key on this PC."}
    if not _allowed():
        return {"ok": True, "paused": True, "scanned": 0, "done": 0, "failed": 0, "too_large": 0}
    # PDPA: require explicit user consent for device backup
    if not st.get("consent", False):
        return {"ok": False, "error": "Device backup requires explicit user consent (PDPA)."}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "A device backup is already running."}
    folder_key = "dev-" + _device_name()
    subfolder = "Device_" + _device_name()
    done = failed = skipped = scanned = 0
    cap = st["max_mb"] * 1024 * 1024
    try:
        files = []
        for p in _iter_files(st["folders"], st["video"]):
            files.append(p)
            if len(files) > 50000:
                break
        # smallest first, so the quick wins land before any big video
        files.sort(key=lambda p: (os.path.getsize(p) if os.path.exists(p) else 0))
        for path in files:
            if done + failed >= limit:
                break
            try:
                size = os.path.getsize(path)
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if not size:
                continue
            scanned += 1
            if size > cap:
                skipped += 1
                continue
            try:
                sha = _sha256(path)
            except OSError:
                failed += 1
                continue
            if _already(sha):
                continue
            ext = os.path.splitext(path)[1].lower()
            mime = MIME.get(ext, "application/octet-stream")
            name = sha[:8] + "_" + os.path.basename(path)
            try:
                if size <= INLINE_MAX and ext in IMAGE_EXT:
                    with open(path, "rb") as f:
                        data = f.read()
                    r = _upload_inline(folder_key, subfolder, name, mime, data, sha)
                else:
                    r = _upload_resumable(folder_key, subfolder, name, mime, path, size)
            except Exception as e:
                r = {"ok": False, "error": str(e)}
            if r.get("ok"):
                _record(sha, path, size, mtime, mime, "done", r.get("id"))
                done += 1
            else:
                _record(sha, path, size, mtime, mime, "failed", err=str(r.get("error"))[:300])
                failed += 1
            time.sleep(FILE_SLEEP)
        db.set_setting("device_backup_last_run", db.now())
        msg = "scanned %d, uploaded %d, failed %d, too large %d" % (scanned, done, failed, skipped)
        _log(msg)
        return {"ok": failed == 0, "scanned": scanned, "done": done, "failed": failed, "too_large": skipped}
    except Exception as e:
        _log("run failed: %s" % e)
        return {"ok": False, "error": str(e)}
    finally:
        _LOCK.release()


def status():
    st = settings()
    pol = _policy_get()
    out = {"ok": True, "video": st["video"], "configured": st["configured"],
           "folders": st["folders"], "max_mb": st["max_mb"], "device": _device_name(),
           "default_on": bool(pol.get("default_on", True)), "off_devices": pol.get("off_devices") or [],
           "allowed": _allowed(pol), "known_devices": known_devices(),
           "last_run": db.get_setting("device_backup_last_run", "")}
    with db.connect() as c:
        rows = c.execute("SELECT status, COUNT(*) FROM device_backups GROUP BY status").fetchall()
        out["counts"] = {r[0]: r[1] for r in rows}
        out["recent_failures"] = [dict(r) for r in c.execute(
            "SELECT path, last_error FROM device_backups WHERE status='failed' ORDER BY id DESC LIMIT 5")]
    return out


# ---------------------------------------------------------------- scheduler
def start_background():
    """Runs on ANY company PC where device backup is enabled and a relay key is
    present (settings or baked into the installer). Independent of login."""
    global _STARTED
    if _STARTED:
        return
    _STARTED = True

    def loop():
        time.sleep(120)                 # let the app and the agent settle first
        while True:
            try:
                st = settings()
                if st["configured"] and _allowed():
                    r = run_once()
                    _log("scheduled: %s" % ("ok" if r.get("ok") else r.get("error") or "with failures"))
            except Exception as e:
                _log("scheduler error: %s" % e)
            time.sleep(SCAN_INTERVAL)

    threading.Thread(target=loop, name="device-backup", daemon=True).start()
