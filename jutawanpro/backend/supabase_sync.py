"""
Jutawanpro - tarik lead dari Supabase masuk ke database tempatan.
Guna 'service_role key' (disimpan dalam Settings app) yang memintas RLS untuk BACA.
Kunci itu kekal di PC anda sahaja; tidak didedahkan di web.
"""
import json
import datetime
import urllib.parse
import urllib.request
import urllib.error

from . import database as db
from . import repo
from . import env_config


def _settings():
    # Keutamaan: .env -> tetapan DB. Service key patut HANYA di PC anda (admin).
    url = (env_config.get("SUPABASE_URL", db_key="supabase_url", default="") or "").strip().rstrip("/")
    key = (env_config.get("SUPABASE_SERVICE_KEY", db_key="supabase_service_key", default="") or "").strip()
    return url, key


def test_connection():
    url, key = _settings()
    if not url or not key:
        return {"ok": False, "error": "Supabase URL or service key is not set in Settings."}
    try:
        req = urllib.request.Request(
            f"{url}/rest/v1/leads?select=id&limit=1",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return {"ok": True, "message": "Supabase connection OK."}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        return {"ok": False, "error": f"HTTP {e.code}: {body}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _cloud(method, path, body=None, prefer=None):
    """REST call to Supabase. Admin PC: service key. Any other PC: the signed-in
    agent's own login (RLS lets the team read/update leads), so lead sync works
    on every PC. Returns {"ok", "data"|"error"}."""
    url, key = _settings()
    if not (url and key):
        from . import cloud_user
        return cloud_user._req(method, path, body, prefer)
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{url}/rest/v1/{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            txt = resp.read().decode("utf-8", "replace")
            return {"ok": True, "data": json.loads(txt) if txt.strip() else None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _utc_iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).isoformat(timespec="seconds")


def sync_leads():
    """Two-way lead sync (phone <-> desktop).
    - New cloud leads are added locally (as before).
    - status / assigned_to / opt_out: whichever side was edited last wins.
    Leads typed in by hand on the desktop (no cloud id) stay on this PC only."""
    from .cloud import _epoch
    r = _cloud("GET", "leads?select=*&order=created_at.asc&limit=5000")
    if not r.get("ok"):
        return {"ok": False, "offline": r.get("offline", False), "error": r.get("error")}
    rows = r.get("data")
    if not isinstance(rows, list):
        return {"ok": False, "error": "Unexpected Supabase response."}

    added = updated = pushed = 0
    errors = []
    for row in rows:
        try:
            local = repo.get_lead_by_supabase_id(row.get("id"))
            if not local:
                if repo.add_lead_from_supabase(row):
                    added += 1
                continue
            same = all(str(local.get(c) or "") == str(row.get(c) or "")
                       for c in ("status", "assigned_to")) and bool(local.get("opt_out")) == bool(row.get("opt_out"))
            le, ce = _epoch(local.get("updated_at")), _epoch(row.get("updated_at"))
            if same:
                continue
            if ce > le:                                    # phone/cloud edited last (ties -> desktop)
                repo.apply_cloud_lead(local["id"], row)
                updated += 1
            else:                                          # desktop edited last -> push up
                patch = {"status": local.get("status") or "new",
                         "assigned_to": local.get("assigned_to") or None,
                         "opt_out": bool(local.get("opt_out")),
                         "updated_at": _utc_iso(le)}
                p = _cloud("PATCH", "leads?id=eq." + urllib.parse.quote(str(row["id"]), safe=""), patch,
                           prefer="return=minimal")
                if p.get("ok"):
                    pushed += 1
                else:
                    errors.append(p.get("error"))
        except Exception as e:
            errors.append(str(e))
    db.set_setting("supabase_last_sync", db.now())
    out = {"ok": True, "added": added, "updated": updated, "pushed": pushed, "total": len(rows)}
    if errors:
        out["errors"] = errors[:3]
    return out


def delete_cloud_lead(supabase_id):
    """Delete a form lead in the cloud too (otherwise the next sync re-imports it).
    Cloud rules allow this for admins only."""
    r = _cloud("DELETE", "leads?id=eq." + urllib.parse.quote(str(supabase_id), safe=""),
               prefer="return=representation")
    if not r.get("ok"):
        return r
    if not r.get("data"):
        return {"ok": False, "error": "Only an admin can delete leads that came from the public form."}
    return {"ok": True}
