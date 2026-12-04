"""
Jutawanpro - automatic Google Drive backup (runs on the ADMIN PC only).

* Media: every file in the Supabase 'docs' bucket (listing photos) is copied
  once to the company Drive folder "media", in a sub-folder per listing.
* Data: once a day, a JSON export of the cloud CRM tables and a copy of this
  PC's local database are saved to the Drive folder "backup".

Files are sent to a Google Apps Script web app that runs under the company
Google account (google_apps_script/backup_receiver.gs). The admin PC needs the
Supabase service key (to read every file) plus the script URL and secret -
none of these ever leave this PC. Nothing is ever deleted: sources stay in
Supabase, and Drive files are only created.

Bookkeeping: public.media_backups (status per file, retries, Drive id) and
public.backup_runs (audit log of every run) - see supabase/backup.sql.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import database as db
from . import supabase_sync

INTERVAL_SECONDS = 15 * 60
BATCH = 40                    # files per run (keeps each run short)
MAX_ATTEMPTS = 5
MAX_BYTES = 20 * 1024 * 1024  # keeps the base64 request well under Apps Script limits
DATA_TABLES = ["leads", "owners", "properties", "deals", "tasks", "activities", "documents",
               "profiles", "terms_acceptances", "media_backups", "login_events"]
_LOCK = threading.Lock()
_STARTED = False


# ------------------------------------------------------------------ settings
def settings():
    return {"url": (db.get_setting("drive_backup_url", "") or "").strip(),
            "secret": (db.get_setting("drive_backup_secret", "") or "").strip()}


def save_settings(url=None, secret=None):
    url = (url or "").strip()
    if url and not re.match(r"^https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec$", url):
        return {"ok": False, "error": "The URL must look like https://script.google.com/macros/s/…/exec"}
    if url:
        db.set_setting("drive_backup_url", url)
    if secret:
        if len(secret.strip()) < 24:
            return {"ok": False, "error": "The secret is too short."}
        db.set_setting("drive_backup_secret", secret.strip())
    return {"ok": True}


def configured():
    s = settings()
    url, key = supabase_sync._settings()
    return bool(s["url"] and s["secret"] and url and key)


def _log(msg):
    try:
        p = os.path.join(db.data_dir(), "backup.log")
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(datetime.datetime.now().isoformat(timespec="seconds") + "  " + msg + "\n")
    except OSError:
        pass


# ------------------------------------------------------------- HTTP helpers
def _supa(method, path, body=None, prefer=None, raw=False, timeout=60):
    url, key = supabase_sync._settings()
    headers = {"apikey": key, "Authorization": "Bearer " + key}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if prefer:
        headers["Prefer"] = prefer
    req = urllib.request.Request(url + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = r.read()
    if raw:
        return out
    return json.loads(out.decode("utf-8")) if out.strip() else None


def _script(payload, timeout=120):
    """POST to the Apps Script web app (Google answers with a redirect to the result)."""
    s = settings()
    body = dict(payload, secret=s["secret"])
    req = urllib.request.Request(s["url"], data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except ValueError:
        return {"ok": False, "error": "Unexpected reply from Google (is the script deployed as a Web app?)"}


def _device():
    try:
        from . import auth
        return auth.device_name()
    except Exception:
        return ""


def _run_log(kind, started, ok, done=0, failed=0, skipped=0, orphans=0, message=""):
    try:
        _supa("POST", "/rest/v1/backup_runs", {
            "kind": kind, "started_at": started, "finished_at": _now(), "ok": ok, "done": done,
            "failed": failed, "skipped": skipped, "orphans": orphans, "message": message[:1000], "device": _device(),
        }, prefer="return=minimal")
    except Exception as e:
        _log("could not write backup_runs: %s" % e)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _q(v):
    return urllib.parse.quote(str(v), safe="")


# ------------------------------------------------------------------ actions
def test_connection():
    if not configured():
        return {"ok": False, "error": "Fill in the script URL and secret (and the Supabase service key) first."}
    try:
        r = _script({"action": "ping"}, timeout=60)
    except Exception as e:
        return {"ok": False, "error": "Cannot reach the Google script: %s" % e}
    return r if not r.get("ok") else {"ok": True, "folders": r.get("folders", {})}


def _list_storage(prefix=""):
    """All object paths in bucket 'docs' (folders are walked recursively)."""
    out, offset = [], 0
    while True:
        items = _supa("POST", "/storage/v1/object/list/docs",
                      {"prefix": prefix, "limit": 1000, "offset": offset, "sortBy": {"column": "name", "order": "asc"}}) or []
        for it in items:
            path = (prefix + "/" if prefix else "") + it["name"]
            if it.get("id") is None:
                out += _list_storage(path)
            else:
                out.append(path)
        if len(items) < 1000:
            return out
        offset += 1000


def listing_folder_name(ext, prop=None):
    """Readable Drive folder name for a listing: "<title> (<area>) [<short id>]".
    The short id keeps two listings with the same title apart."""
    ext = str(ext or "misc")
    short = ext[4:12] if ext.startswith("app-") else ext[:12]
    title = re.sub(r"\s+", " ", str((prop or {}).get("title") or "")).strip()
    area = re.sub(r"\s+", " ", str((prop or {}).get("kawasan") or "")).strip()
    if not title:
        return "Listing [%s]" % short
    name = title[:70] + (" (%s)" % area[:30] if area and area.lower() not in title.lower() else "")
    return "%s [%s]" % (name, short)


def _titles():
    try:
        rows = _supa("GET", "/rest/v1/properties?select=external_id,title,kawasan&limit=20000") or []
    except Exception as e:
        _log("could not read listing titles: %s" % e)
        rows = []
    return {r["external_id"]: r for r in rows if r.get("external_id")}


def _upsert_backup(row):
    _supa("POST", "/rest/v1/media_backups?on_conflict=storage_path", dict(row, updated_at=_now()),
          prefer="resolution=merge-duplicates,return=minimal")


def run_media_backup(limit=BATCH):
    """Back up photos that are not in Drive yet. Returns a summary dict."""
    started = _now()
    docs = _supa("GET", "/rest/v1/documents?select=id,storage_path,related_ext,uploaded_by,name,mime_type,size_bytes,created_at"
                        "&order=created_at.asc&limit=10000") or []
    state = {r["storage_path"]: r for r in (_supa("GET", "/rest/v1/media_backups?select=storage_path,status,attempts,related_ext,drive_folder&limit=20000") or [])}
    titles = _titles()
    done = failed = skipped = missing = 0
    todo = [d for d in docs if d.get("storage_path")
            and state.get(d["storage_path"], {}).get("status") not in ("done", "missing_source")
            and state.get(d["storage_path"], {}).get("attempts", 0) < MAX_ATTEMPTS]
    for d in todo[:limit]:
        path = d["storage_path"]
        attempts = state.get(path, {}).get("attempts", 0) + 1
        base = {"storage_path": path, "document_id": d["id"], "related_ext": d.get("related_ext"),
                "uploaded_by": d.get("uploaded_by"), "file_name": d.get("name"), "mime_type": d.get("mime_type"),
                "uploaded_at": d.get("created_at"), "attempts": attempts}
        try:
            data = _supa("GET", "/storage/v1/object/docs/" + "/".join(_q(p) for p in path.split("/")), raw=True, timeout=120)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                _upsert_backup(dict(base, status="missing_source", last_error="file not found in storage"))
                missing += 1
                continue
            _upsert_backup(dict(base, status="failed", last_error="download HTTP %s" % e.code)); failed += 1
            continue
        except Exception as e:
            _upsert_backup(dict(base, status="failed", last_error="download: %s" % e)); failed += 1
            continue
        if len(data) > MAX_BYTES:
            _upsert_backup(dict(base, status="failed", attempts=MAX_ATTEMPTS, last_error="file larger than 20 MB")); failed += 1
            continue
        sha = hashlib.sha256(data).hexdigest()
        name = "%s_%s" % (str(d["id"])[:8], os.path.basename(path))
        ext = d.get("related_ext") or "misc"
        folder = listing_folder_name(ext, titles.get(ext))
        try:
            r = _script({"action": "upload", "folder": "media", "subfolder": folder, "subfolderKey": ext,
                         "name": name, "mimeType": d.get("mime_type") or "application/octet-stream",
                         "data": base64.b64encode(data).decode("ascii"), "sha256": sha,
                         "description": "JutawanPro listing %s | uploaded by %s | %s" % (
                             d.get("related_ext"), d.get("uploaded_by"), d.get("created_at"))})
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        if r.get("ok"):
            _upsert_backup(dict(base, status="done", sha256=sha, size_bytes=len(data), drive_file_id=r.get("id"),
                                drive_folder="media/" + folder,
                                backed_up_at=_now(), last_error=None))
            done += 1
        else:
            _upsert_backup(dict(base, status="failed", last_error=str(r.get("error"))[:300])); failed += 1
    skipped = max(0, len(todo) - limit)
    renamed = _relabel_folders(titles)
    # Orphans: files in storage with no documents row (never deleted, only reported).
    orphans = []
    try:
        known = {d["storage_path"] for d in docs}
        orphans = [p for p in _list_storage() if p not in known]
    except Exception as e:
        _log("orphan check failed: %s" % e)
    msg = "done %d, failed %d, missing source %d, waiting %d, orphan files %d" % (done, failed, missing, skipped, len(orphans))
    if renamed:
        msg += ", folders renamed %d" % renamed
    if orphans:
        msg += " (e.g. %s)" % ", ".join(orphans[:3])
    _run_log("media", started, failed == 0, done, failed, skipped, len(orphans), msg)
    _log("media: " + msg)
    return {"ok": failed == 0, "done": done, "failed": failed, "missing_source": missing, "waiting": skipped,
            "orphans": len(orphans), "orphan_examples": orphans[:5]}


def _relabel_folders(titles):
    """Rename existing Drive listing folders whose title changed (incl. the old
    "Listing_<id>" names). Needs the updated Apps Script; older ones just skip."""
    rows = _supa("GET", "/rest/v1/media_backups?select=related_ext,drive_folder&status=eq.done&limit=20000") or []
    current = {}
    for r in rows:
        if r.get("related_ext"):
            current.setdefault(r["related_ext"], set()).add(r.get("drive_folder") or "")
    renamed = 0
    for ext, folders in current.items():
        want = "media/" + listing_folder_name(ext, titles.get(ext))
        if folders == {want}:
            continue
        try:
            r = _script({"action": "label_folder", "folder": "media", "key": ext, "name": want.split("/", 1)[1]})
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        if r.get("ok"):
            _supa("PATCH", "/rest/v1/media_backups?related_ext=eq." + _q(ext), {"drive_folder": want, "updated_at": _now()},
                  prefer="return=minimal")
            renamed += 1
        elif "unknown action" in str(r.get("error")):
            _log("folder rename needs the updated Google Apps Script (see google_apps_script/backup_receiver.gs)")
            break
    return renamed


def run_data_backup(force=False):
    """Once a day: cloud tables (JSON) + this PC's database -> Drive 'backup'/Data."""
    today = datetime.date.today().isoformat()
    if not force and db.get_setting("drive_data_backup_date", "") == today:
        return {"ok": True, "skipped": "already done today"}
    started = _now()
    sent, errors = [], []
    try:
        export = {"exported_at": _now(), "tables": {}}
        for t in DATA_TABLES:
            try:
                export["tables"][t] = _supa("GET", "/rest/v1/%s?select=*&limit=100000" % t) or []
            except urllib.error.HTTPError as e:
                export["tables"][t] = {"error": "HTTP %s" % e.code}
        blob = json.dumps(export, ensure_ascii=False, default=str).encode("utf-8")
        r = _script({"action": "upload", "folder": "backup", "subfolder": "Data", "name": "JutawanPro_cloud_%s.json" % today,
                     "mimeType": "application/json", "data": base64.b64encode(blob).decode("ascii"),
                     "sha256": hashlib.sha256(blob).hexdigest(), "description": "Cloud CRM export %s" % today})
        (sent if r.get("ok") else errors).append("cloud JSON" + ("" if r.get("ok") else ": " + str(r.get("error"))))
        # Consistent copy of the local SQLite database (online backup API).
        tmp = os.path.join(tempfile.gettempdir(), "jp_db_backup_%d.db" % os.getpid())
        try:
            src = sqlite3.connect(os.path.join(db.data_dir(), "jutawanpro.db"))
            dst = sqlite3.connect(tmp)
            with dst:
                src.backup(dst)
            src.close(); dst.close()
            with open(tmp, "rb") as fh:
                raw = fh.read()
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if len(raw) <= MAX_BYTES:
            r = _script({"action": "upload", "folder": "backup", "subfolder": "Data", "name": "JutawanPro_desktop_%s.db" % today,
                         "mimeType": "application/octet-stream", "data": base64.b64encode(raw).decode("ascii"),
                         "sha256": hashlib.sha256(raw).hexdigest(), "description": "Admin PC database %s" % today})
            (sent if r.get("ok") else errors).append("desktop DB" + ("" if r.get("ok") else ": " + str(r.get("error"))))
        else:
            errors.append("desktop DB larger than 20 MB - not sent")
    except Exception as e:
        errors.append(str(e))
    ok = not errors
    if ok:
        db.set_setting("drive_data_backup_date", today)
    msg = "sent: %s%s" % (", ".join(sent) or "nothing", (" | errors: " + "; ".join(errors)) if errors else "")
    _run_log("data", started, ok, done=len(sent), failed=len(errors), message=msg)
    _log("data: " + msg)
    return {"ok": ok, "sent": sent, "errors": errors}


def run_once(force_data=False):
    if not configured():
        return {"ok": False, "error": "Google Drive backup is not set up on this PC."}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "A backup is already running."}
    try:
        media = run_media_backup()
        data = run_data_backup(force=force_data)
        db.set_setting("drive_backup_last_run", _now())
        return {"ok": media.get("ok") and data.get("ok"), "media": media, "data": data}
    except Exception as e:
        _log("run failed: %s" % e)
        return {"ok": False, "error": str(e)}
    finally:
        _LOCK.release()


def status():
    s = settings()
    out = {"ok": True, "configured": configured(), "has_url": bool(s["url"]), "has_secret": bool(s["secret"]),
           "url_hint": (s["url"][:48] + "…") if s["url"] else "", "last_run": db.get_setting("drive_backup_last_run", ""),
           "last_data_backup": db.get_setting("drive_data_backup_date", "")}
    if not out["configured"]:
        return out
    try:
        rows = _supa("GET", "/rest/v1/media_backups?select=status,file_name,last_error,updated_at&limit=20000") or []
        docs = _supa("GET", "/rest/v1/documents?select=storage_path&limit=10000") or []
        counts = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        out["counts"] = counts
        out["pending"] = max(0, len(docs) - counts.get("done", 0) - counts.get("missing_source", 0))
        out["recent_failures"] = [r for r in rows if r["status"] in ("failed", "missing_source")][-5:]
        out["runs"] = _supa("GET", "/rest/v1/backup_runs?select=kind,started_at,ok,message&order=started_at.desc&limit=5") or []
    except Exception as e:
        out["error"] = str(e)
    return out


# ---------------------------------------------------------------- scheduler
def start_background():
    """Called once at app start. Only does anything on the admin PC once set up."""
    global _STARTED
    if _STARTED:
        return
    _STARTED = True

    def loop():
        time.sleep(90)                 # let the app start and the user log in first
        while True:
            try:
                if configured():
                    r = run_once()
                    _log("scheduled run: %s" % ("ok" if r.get("ok") else r.get("error") or "with failures"))
            except Exception as e:
                _log("scheduler error: %s" % e)
            time.sleep(INTERVAL_SECONDS)

    threading.Thread(target=loop, name="drive-backup", daemon=True).start()
