"""
Jutawanpro - Tasks / follow-ups (Phase 3), cloud-backed via the agent's login.

A simple to-do with a due date, a done flag and optional notes. Shared by the
team (RLS), visible on desktop and the phone PWA. Uses the existing cloud
'tasks' table - no schema change needed.
"""
from . import cloud_user as cu
import urllib.parse


def _q(v):
    """URL-encode a value used in a REST filter (never trust ids from the UI)."""
    return urllib.parse.quote(str(v), safe="")

_FIELDS = {"title", "due_date", "done", "notes", "assigned_to"}


def _clean(f):
    out = {}
    for k, v in (f or {}).items():
        if k not in _FIELDS:
            continue
        if k == "done":
            v = bool(v)
        if k in ("due_date", "notes") and v == "":
            v = None
        out[k] = v
    return out


def list_tasks():
    # order: not-done first, then by due date (nulls last), then newest.
    r = cu.get("tasks?select=*&order=done.asc,due_date.asc.nullslast,created_at.desc&limit=1000")
    if not r.get("ok"):
        return r
    return {"ok": True, "tasks": r.get("data") or []}


def save_task(fields):
    f = dict(fields or {})
    tid = f.pop("id", None)
    payload = _clean(f)
    if not tid and not (payload.get("title") or "").strip():
        return {"ok": False, "error": "Title is required."}
    if tid:
        r = cu.patch("tasks", "id=eq." + _q(tid), payload)
    else:
        payload.setdefault("done", False)
        payload.setdefault("created_by", cu.me_id())
        if not payload.get("assigned_to"):
            payload["assigned_to"] = cu.me_id()
        r = cu.insert("tasks", payload)
    if not r.get("ok"):
        return r
    data = r.get("data")
    return {"ok": True, "task": (data[0] if isinstance(data, list) and data else data)}


def toggle_task(tid, done):
    r = cu.patch("tasks", "id=eq." + _q(tid), {"done": bool(done)})
    return r if not r.get("ok") else {"ok": True}


def delete_task(tid):
    r = cu.delete("tasks", "id=eq." + _q(tid))
    return r if not r.get("ok") else {"ok": True}
