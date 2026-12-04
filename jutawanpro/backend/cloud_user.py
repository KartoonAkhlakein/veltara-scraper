"""
Jutawanpro - cloud access as the SIGNED-IN agent (not the service key).

Used for the collaborative, online-first CRM modules added in Phase 3
(deals, tasks, documents). It talks to Supabase REST with the current user's
access token, so Row Level Security applies and every PC (admin or family)
works with the same shared data using the agent's own login - no service key.

If the user is offline (no valid token), calls return {"ok": False, offline: True}.
"""
import json
import urllib.request
import urllib.error

from . import auth


def _ctx():
    tok = auth._valid_token()
    if not tok:
        return None
    return auth.supabase_url(), auth.anon_key(), tok


def me_id():
    return auth.SESSION.get("user_id") if auth.SESSION else None


def _req(method, path, body=None, prefer=None):
    ctx = _ctx()
    if not ctx:
        return {"ok": False, "offline": True,
                "error": "Sign in online first - cloud CRM needs internet."}
    url, anon, tok = ctx
    headers = {"apikey": anon, "Authorization": "Bearer " + tok,
               "Content-Type": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url + "/rest/v1/" + path, data=data,
                                 method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            return {"ok": True, "data": json.loads(txt) if txt.strip() else None}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:250]
        return {"ok": False, "error": f"HTTP {e.code}: {body}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def get(path):
    return _req("GET", path)


def insert(table, row, prefer="return=representation"):
    return _req("POST", table, row, prefer=prefer)


def patch(table, match, row, prefer="return=representation"):
    return _req("PATCH", table + "?" + match, row, prefer=prefer)


def delete(table, match):
    return _req("DELETE", table + "?" + match)


# --------------------------------------------------------- Storage (bucket docs)
def storage_put(objpath, data_bytes, content_type):
    """Upload bytes to docs/<objpath>. Overwrites if it exists."""
    ctx = _ctx()
    if not ctx:
        return {"ok": False, "offline": True, "error": "Sign in online first."}
    url, anon, tok = ctx
    req = urllib.request.Request(
        url + "/storage/v1/object/docs/" + objpath, data=data_bytes, method="POST",
        headers={"apikey": anon, "Authorization": "Bearer " + tok,
                 "Content-Type": content_type or "application/octet-stream",
                 "x-upsert": "false"})   # never overwrite an existing file
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
        return {"ok": True, "path": objpath}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:200]}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def storage_sign(objpath, expires=3600):
    """Return a temporary signed URL (full) to view a private file."""
    ctx = _ctx()
    if not ctx:
        return None
    url, anon, tok = ctx
    req = urllib.request.Request(
        url + "/storage/v1/object/sign/docs/" + objpath,
        data=json.dumps({"expiresIn": expires}).encode("utf-8"), method="POST",
        headers={"apikey": anon, "Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            signed = json.loads(r.read().decode("utf-8")).get("signedURL", "")
        return (url + "/storage/v1" + signed) if signed else None
    except Exception:
        return None


def storage_delete(objpath):
    ctx = _ctx()
    if not ctx:
        return {"ok": False, "offline": True}
    url, anon, tok = ctx
    req = urllib.request.Request(
        url + "/storage/v1/object/docs/" + objpath, method="DELETE",
        headers={"apikey": anon, "Authorization": "Bearer " + tok})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}
