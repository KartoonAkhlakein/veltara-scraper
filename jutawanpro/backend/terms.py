"""
Jutawanpro - Terms & Conditions gate (desktop).

The T&C text, the current version and every acceptance live in Supabase
(supabase/terms.sql). Supabase itself blocks CRM data for users who have not
accepted (RLS "terms_gate"); this module adds the same gate to the desktop's
own API so the local database is also locked until the user accepts.

Offline: a user who accepted the current version on this PC before may keep
working (same as the 7-day offline login). A user who never accepted on this
PC must go online once to read and accept.
"""
from . import auth
from . import database as db

PLATFORM = "desktop"


def _cache_key(uid):
    return f"terms_ok:{uid}"


def _set_session_ok(ok):
    if auth.SESSION is not None:
        auth.SESSION["terms_ok"] = bool(ok)


def is_ok():
    return bool(auth.SESSION and auth.SESSION.get("terms_ok"))


def _rpc(name, body=None):
    tok = auth._valid_token()
    if not tok:
        raise auth.NetError("offline")
    status, data = auth._request("POST", f"/rest/v1/rpc/{name}", body or {}, bearer=tok)
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f"{status} {auth._err_text(data)}")
    return data


def _remember(uid, st):
    db.set_setting("terms_current_version", st.get("version") or "")
    if st.get("accepted"):
        db.set_setting(_cache_key(uid), st.get("version") or "")


def refresh():
    """Called right after login. Sets SESSION['terms_ok'] from the server, or
    from this PC's cache when offline."""
    if not auth.SESSION:
        return {"ok": False}
    uid = auth.SESSION["user_id"]
    try:
        st = _rpc("terms_status")
        _remember(uid, st)
        _set_session_ok(st.get("accepted"))
        return {"ok": True, **st}
    except auth.NetError:
        cur = db.get_setting("terms_current_version", "")
        mine = db.get_setting(_cache_key(uid), "")
        _set_session_ok(bool(cur) and mine == cur)
        return {"ok": True, "offline": True, "accepted": is_ok(), "version": cur}
    except Exception as e:
        _set_session_ok(False)
        return {"ok": False, "error": str(e)}


def status():
    """For the T&C screen: current text + whether this user accepted it."""
    if not auth.SESSION:
        return {"ok": False, "error": "Please log in first."}
    r = refresh()
    if r.get("offline") and not r.get("accepted"):
        r["error"] = "No internet connection."
    return r


def accept(version):
    if not auth.SESSION:
        return {"ok": False, "error": "Please log in first."}
    try:
        st = _rpc("accept_terms", {"p_platform": PLATFORM, "p_version": version or ""})
    except auth.NetError:
        return {"ok": False, "error": "No internet connection. Your agreement was not saved."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if not st.get("accepted"):
        return {"ok": False, "error": "The agreement was not saved. Please try again."}
    _remember(auth.SESSION["user_id"], st)
    _set_session_ok(True)
    return {"ok": True, **st}
