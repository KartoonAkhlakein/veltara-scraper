"""
Jutawanpro - LOGIN (user ID + password) melalui Supabase Auth.

- Akaun disimpan di Supabase Auth (pusat). Hanya ADMIN (PC yang ada service key)
  boleh cipta akaun, reset password, dan sekat akaun.
- Setiap login / logout / tutup app direkod ke jadual `login_events` di Supabase
  (siapa, bila, PC mana). Rekod disimpan dulu dalam `auth_queue` tempatan dan
  dihantar bila ada internet + token pengguna itu.
- Tiada internet? Boleh login jika pengguna itu BERJAYA login dalam talian di PC
  ini dalam 7 hari lepas (semak hash PBKDF2 tempatan - password asal tidak disimpan).

User ID dipetakan ke e-mel dalaman "<id>@jutawanpro.local" kerana Supabase Auth
perlukan e-mel. Pengguna hanya nampak/taip user ID.
"""
import os
import re
import json
import base64
import hashlib
import secrets
import datetime
import threading
import urllib.request
import urllib.error

from . import database as db
from . import env_config

# URL + kunci ANON/publishable projek (memang AWAM - sama seperti dalam borang web).
# Jadi PC keluarga tak perlu isi .env untuk login. .env masih boleh menimpa nilai ini.
DEFAULT_SUPABASE_URL = "https://fyurwyspxonpvpvkhvmm.supabase.co"
DEFAULT_ANON_KEY = "sb_publishable_mXWKCsx5L4j4YZ620gNPvQ_svvCDldZ"

EMAIL_DOMAIN = "jutawanpro.local"
OFFLINE_DAYS = 7
PBKDF2_ROUNDS = 200_000
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,29}$")
EVENTS = ("login", "login_offline", "logout", "app_close")

_LOCK = threading.Lock()
SESSION = None  # dict pengguna semasa (lihat _start_session)


class NetError(Exception):
    """Tiada internet / server tidak dapat dihubungi."""


# ---------------- Konfigurasi ----------------
def supabase_url():
    v = env_config.get("SUPABASE_URL", db_key="supabase_url", default="") or DEFAULT_SUPABASE_URL
    return v.strip().rstrip("/")


def anon_key():
    for k in ("SUPABASE_ANON_KEY", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_KEY"):
        v = env_config.get(k, default="")
        if v:
            return v.strip()
    return (db.get_setting("supabase_anon_key", "") or "").strip() or DEFAULT_ANON_KEY


def service_key():
    return (env_config.get("SUPABASE_SERVICE_KEY", db_key="supabase_service_key", default="") or "").strip()


def is_admin_pc():
    """PC admin = PC yang ada service key (hanya PC anda)."""
    return bool(service_key())


def device_name():
    from . import telemetry
    return db.get_setting("telemetry_device_name", "") or telemetry.default_device_name()


def normalize_username(u):
    return (u or "").strip().lower()


def username_to_email(u):
    return f"{normalize_username(u)}@{EMAIL_DOMAIN}"


def _now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt=None):
    return (dt or _now_utc()).isoformat(timespec="seconds")


# ---------------- HTTP ----------------
def _request(method, path, body=None, key=None, bearer=None, timeout=15):
    """Pulangkan (status, json/teks). Raise NetError jika tiada sambungan."""
    key = key or anon_key()
    headers = {"apikey": key, "Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(supabase_url() + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        raise NetError(str(e))
    try:
        return status, (json.loads(raw) if raw else {})
    except ValueError:
        return status, raw


def _err_text(body):
    if isinstance(body, dict):
        return body.get("msg") or body.get("message") or body.get("error_description") or body.get("error") or json.dumps(body)[:200]
    return str(body)[:200]


def _err_code(body):
    if isinstance(body, dict):
        return (body.get("error_code") or body.get("code") or body.get("error") or "")
    return ""


# ---------------- Hash password tempatan (untuk login luar talian) ----------------
def _hash(password, salt_b64):
    salt = base64.b64decode(salt_b64)
    return base64.b64encode(hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)).decode()


def _save_cache(username, user_id, full_name, role, password):
    salt = base64.b64encode(secrets.token_bytes(16)).decode()
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO auth_cache(username, user_id, full_name, role, pw_salt, pw_hash, last_online_login)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(username) DO UPDATE SET user_id=excluded.user_id, full_name=excluded.full_name,
                 role=excluded.role, pw_salt=excluded.pw_salt, pw_hash=excluded.pw_hash,
                 last_online_login=excluded.last_online_login""",
            (username, user_id, full_name, role, salt, _hash(password, salt), _iso()),
        )


def _drop_cache(username):
    with db.connect() as conn:
        conn.execute("DELETE FROM auth_cache WHERE username=?", (username,))


def _get_cache(username):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM auth_cache WHERE username=?", (username,)).fetchone()
    return dict(r) if r else None


# ---------------- Sesi ----------------
def _start_session(user_id, username, full_name, role, mode, tokens=None):
    global SESSION
    tokens = tokens or {}
    SESSION = {
        "user_id": user_id,
        "username": username,
        "full_name": full_name or username,
        "role": role or "user",
        "mode": mode,  # "online" / "offline"
        "access_token": tokens.get("access_token"),
        "refresh_token": tokens.get("refresh_token"),
        "expires_at": _now_utc().timestamp() + int(tokens.get("expires_in") or 0),
        "login_at": _iso(),
    }
    db.set_setting("last_username", username)


def current_user():
    if not SESSION:
        return None
    return {k: SESSION[k] for k in ("user_id", "username", "full_name", "role", "mode", "login_at")}


def current_username():
    return SESSION["username"] if SESSION else ""


def is_logged_in():
    return SESSION is not None


def _meta(user):
    m = (user or {}).get("user_metadata") or {}
    return m.get("username") or (user or {}).get("email", "").split("@")[0], m.get("full_name") or "", m.get("role") or "user"


def _valid_token():
    """Token akses pengguna semasa; segarkan jika hampir tamat. None jika tiada."""
    if not SESSION or not SESSION.get("refresh_token"):
        return None
    if SESSION.get("access_token") and _now_utc().timestamp() < SESSION["expires_at"] - 60:
        return SESSION["access_token"]
    try:
        status, body = _request("POST", "/auth/v1/token?grant_type=refresh_token",
                                {"refresh_token": SESSION["refresh_token"]})
    except NetError:
        return None
    if status == 200 and isinstance(body, dict) and body.get("access_token"):
        SESSION.update(access_token=body["access_token"], refresh_token=body.get("refresh_token"),
                       expires_at=_now_utc().timestamp() + int(body.get("expires_in") or 3600), mode="online")
        return SESSION["access_token"]
    return None


# ---------------- Login / logout ----------------
def login(username, password):
    username = normalize_username(username)
    if not username or not password:
        return {"ok": False, "error": "Please enter your User ID and password."}

    try:
        status, body = _request("POST", "/auth/v1/token?grant_type=password",
                                {"email": username_to_email(username), "password": password})
    except NetError:
        return _offline_login(username, password)

    if status == 200 and isinstance(body, dict) and body.get("access_token"):
        user = body.get("user") or {}
        uname, full_name, role = _meta(user)
        uname = normalize_username(uname) or username
        _save_cache(uname, user.get("id"), full_name, role, password)
        _start_session(user.get("id"), uname, full_name, role, "online", body)
        record_event("login")
        return {"ok": True, "user": current_user()}

    code = _err_code(body)
    if code == "user_banned" or "banned" in _err_text(body).lower():
        _drop_cache(username)
        return {"ok": False, "error": "This account has been BLOCKED by the admin."}
    if status in (400, 401) or code == "invalid_credentials":
        _drop_cache(username)  # password mungkin telah ditukar oleh admin
        return {"ok": False, "error": "Wrong User ID or password."}
    return {"ok": False, "error": f"Server Supabase: {status} {_err_text(body)}"}


def _offline_login(username, password):
    c = _get_cache(username)
    if not c:
        return {"ok": False, "error": "No internet. Offline login is only for users who have "
                                      f"logged in on this PC within the last {OFFLINE_DAYS} days."}
    try:
        last = datetime.datetime.fromisoformat(c["last_online_login"])
    except Exception:
        last = None
    if not last or (_now_utc() - last).days >= OFFLINE_DAYS:
        return {"ok": False, "error": f"No internet, and your last online login was more than {OFFLINE_DAYS} days ago. "
                                      "Please connect to the internet to log in."}
    if not secrets.compare_digest(_hash(password, c["pw_salt"]), c["pw_hash"]):
        return {"ok": False, "error": "Wrong User ID or password."}
    _start_session(c["user_id"], username, c["full_name"], c["role"], "offline")
    record_event("login_offline")
    return {"ok": True, "user": current_user(), "offline": True}


def change_password(current_password, new_password):
    """Tukar password SENDIRI (pengguna yang sedang log masuk).

    Tidak perlukan service key - guna token pengguna, jadi berfungsi di SEMUA PC
    (termasuk PC keluarga). Aliran: admin cipta akaun + password sementara
    (cth 123456789), ejen log masuk, kemudian tukar sendiri di sini.
    """
    if not SESSION:
        return {"ok": False, "error": "Please sign in first."}
    if SESSION.get("mode") == "offline":
        return {"ok": False, "error": "You need an internet connection to change your password."}
    err = _check_password(new_password)
    if err:
        return {"ok": False, "error": err}
    username = SESSION["username"]
    # 1) Sahkan password semasa dengan log masuk semula.
    try:
        status_, body = _request("POST", "/auth/v1/token?grant_type=password",
                                 {"email": username_to_email(username), "password": current_password or ""})
    except NetError:
        return {"ok": False, "error": "No internet. Please try again when you are online."}
    if status_ != 200 or not isinstance(body, dict) or not body.get("access_token"):
        return {"ok": False, "error": "Your current password is incorrect."}
    token = body["access_token"]
    _start_session(SESSION["user_id"], username, SESSION.get("full_name"), SESSION.get("role"), "online", body)
    # 2) Kemas kini password pengguna semasa (tiada service key diperlukan).
    try:
        status2, body2 = _request("PUT", "/auth/v1/user", {"password": new_password}, bearer=token)
    except NetError:
        return {"ok": False, "error": "No internet. Please try again when you are online."}
    if status2 == 200:
        _save_cache(username, SESSION["user_id"], SESSION.get("full_name"), SESSION.get("role"), new_password)
        return {"ok": True}
    if _err_code(body2) == "same_password" or "different from the old" in _err_text(body2).lower():
        return {"ok": False, "error": "The new password must be different from your current one."}
    return {"ok": False, "error": f"{status2} {_err_text(body2)}"}


def logout(event="logout"):
    global SESSION
    if not SESSION:
        return {"ok": True}
    record_event(event, background=False)
    tok = SESSION.get("access_token")
    if tok:
        try:
            _request("POST", "/auth/v1/logout", {}, bearer=tok, timeout=5)
        except NetError:
            pass
    SESSION = None
    return {"ok": True}


# ---------------- Rekod login ----------------
def record_event(event, background=True):
    if not SESSION or event not in EVENTS:
        return
    app_version = db.get_setting("app_version", "") or ""
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO auth_queue(user_id, username, event, device_name, app_version, event_time) VALUES(?,?,?,?,?,?)",
            (SESSION["user_id"], SESSION["username"], event, device_name(), app_version, _iso()),
        )
    if background:
        threading.Thread(target=flush_queue, daemon=True).start()
    else:
        flush_queue(timeout=5)


def flush_queue(timeout=15):
    """Hantar rekod tertangguh MILIK pengguna semasa (RLS: hanya rekod sendiri)."""
    if not _LOCK.acquire(blocking=False):
        return
    try:
        tok = _valid_token()
        if not tok:
            return
        uid = SESSION["user_id"]
        with db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM auth_queue WHERE user_id=? ORDER BY id LIMIT 200", (uid,))]
        if not rows:
            return
        payload = [{k: r[k] for k in ("user_id", "username", "event", "device_name", "app_version", "event_time")}
                   for r in rows]
        try:
            status, _ = _request("POST", "/rest/v1/login_events", payload, bearer=tok, timeout=timeout)
        except NetError:
            return
        if status in (200, 201, 204):
            with db.connect() as conn:
                conn.executemany("DELETE FROM auth_queue WHERE id=?", [(r["id"],) for r in rows])
    except Exception:
        pass
    finally:
        _LOCK.release()


def pending_count():
    with db.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM auth_queue").fetchone()[0]


# ---------------- Status untuk skrin login ----------------
def status():
    out = {
        "logged_in": is_logged_in(),
        "user": current_user(),
        "is_admin_pc": is_admin_pc(),
        "last_username": db.get_setting("last_username", "") or "",
        "needs_first_admin": False,
    }
    if out["is_admin_pc"] and not out["logged_in"]:
        try:
            r = admin_list_users()
            out["needs_first_admin"] = bool(r.get("ok")) and len(r.get("users", [])) == 0
        except Exception:
            pass
    out["can_manage_users"] = bool(out["is_admin_pc"] and out["user"] and out["user"]["role"] == "admin")
    return out


# ---------------- ADMIN (perlu service key) ----------------
def _admin_req(method, path, body=None, timeout=20):
    sk = service_key()
    if not sk:
        return 403, {"msg": "This is not an admin PC (no service key)."}
    return _request(method, path, body, key=sk, bearer=sk, timeout=timeout)


def _require_admin(allow_first=False):
    if not is_admin_pc():
        return "Only the admin PC can manage users."
    if allow_first:
        return None
    if not SESSION or SESSION.get("role") != "admin":
        return "Only a logged-in admin can manage users."
    return None


def _user_row(u):
    uname, full_name, role = _meta(u)
    banned_until = u.get("banned_until")
    banned = False
    if banned_until:
        try:
            banned = datetime.datetime.fromisoformat(banned_until.replace("Z", "+00:00")) > _now_utc()
        except Exception:
            banned = True
    return {"id": u.get("id"), "username": uname, "full_name": full_name, "role": role,
            "banned": banned, "last_sign_in_at": u.get("last_sign_in_at") or "",
            "created_at": u.get("created_at") or ""}


def admin_list_users():
    if not is_admin_pc():
        return {"ok": False, "error": "Admin PC only."}
    try:
        status_, body = _admin_req("GET", "/auth/v1/admin/users?per_page=500")
    except NetError:
        return {"ok": False, "error": "No internet."}
    if status_ != 200 or not isinstance(body, dict):
        return {"ok": False, "error": f"{status_} {_err_text(body)}"}
    users = [_user_row(u) for u in body.get("users", [])
             if (u.get("email") or "").endswith("@" + EMAIL_DOMAIN)]
    users.sort(key=lambda x: (x["role"] != "admin", x["username"]))
    return {"ok": True, "users": users}


def _check_password(pw):
    if not pw or len(pw) < 8:
        return "Password must be at least 8 characters."
    return None


def admin_create_user(username, full_name, password, role="user", first_admin=False):
    if first_admin:
        lst = admin_list_users()
        if not lst.get("ok"):
            return lst
        if lst["users"]:
            return {"ok": False, "error": "The first admin account already exists. Please log in."}
        role = "admin"
    err = _require_admin(allow_first=first_admin)
    if err:
        return {"ok": False, "error": err}
    username = normalize_username(username)
    if not USERNAME_RE.match(username):
        return {"ok": False, "error": "User ID: 3-30 aksara, huruf kecil/nombor/titik/sengkang sahaja (cth: aminah, pc.anak)."}
    err = _check_password(password)
    if err:
        return {"ok": False, "error": err}
    role = "admin" if role == "admin" else "user"
    try:
        status_, body = _admin_req("POST", "/auth/v1/admin/users", {
            "email": username_to_email(username),
            "password": password,
            "email_confirm": True,
            "user_metadata": {"username": username, "full_name": (full_name or "").strip(), "role": role},
        })
    except NetError:
        return {"ok": False, "error": "No internet."}
    if status_ in (200, 201) and isinstance(body, dict) and body.get("id"):
        return {"ok": True, "user": _user_row(body)}
    if status_ == 422 or "already" in _err_text(body).lower():
        return {"ok": False, "error": f"User ID '{username}' is already taken."}
    return {"ok": False, "error": f"{status_} {_err_text(body)}"}


def admin_update_user(user_id, password=None, banned=None, full_name=None, role=None):
    err = _require_admin()
    if err:
        return {"ok": False, "error": err}
    if SESSION and user_id == SESSION["user_id"] and (banned or (role and role != "admin")):
        return {"ok": False, "error": "You cannot block / demote your own admin account."}
    body = {}
    if password:
        e = _check_password(password)
        if e:
            return {"ok": False, "error": e}
        body["password"] = password
    if banned is not None:
        body["ban_duration"] = "876000h" if banned else "none"  # ~100 tahun = sekat
    if full_name is not None or role is not None:
        try:
            s, cur = _admin_req("GET", f"/auth/v1/admin/users/{user_id}")
        except NetError:
            return {"ok": False, "error": "No internet."}
        meta = dict((cur or {}).get("user_metadata") or {}) if isinstance(cur, dict) else {}
        if full_name is not None:
            meta["full_name"] = full_name.strip()
        if role is not None:
            meta["role"] = "admin" if role == "admin" else "user"
        body["user_metadata"] = meta
    if not body:
        return {"ok": True}
    try:
        status_, resp = _admin_req("PUT", f"/auth/v1/admin/users/{user_id}", body)
    except NetError:
        return {"ok": False, "error": "No internet."}
    if status_ == 200:
        return {"ok": True, "user": _user_row(resp) if isinstance(resp, dict) else None}
    return {"ok": False, "error": f"{status_} {_err_text(resp)}"}


def admin_login_events(limit=200, username=""):
    err = _require_admin()
    if err:
        return {"ok": False, "error": err}
    q = f"/rest/v1/login_events?select=*&order=event_time.desc&limit={int(limit)}"
    if username:
        q += "&username=eq." + urllib.request.quote(normalize_username(username))
    try:
        status_, body = _admin_req("GET", q)
    except NetError:
        return {"ok": False, "error": "No internet."}
    if status_ != 200:
        if status_ == 404 or "login_events" in _err_text(body):
            return {"ok": False, "error": "The login_events table does not exist yet. Run supabase/login.sql in Supabase."}
        return {"ok": False, "error": f"{status_} {_err_text(body)}"}
    return {"ok": True, "events": body}


def signup_is_open():
    """True jika pendaftaran awam Supabase masih terbuka (patut DITUTUP)."""
    try:
        status_, body = _request("GET", "/auth/v1/settings", timeout=10)
    except NetError:
        return None
    if status_ == 200 and isinstance(body, dict):
        return not body.get("disable_signup", False)
    return None
