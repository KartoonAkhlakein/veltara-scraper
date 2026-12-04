"""
Jutawanpro - two-way sync between the local SQLite cache and the central
Supabase database (Phase 1: Desktop + Mobile share one "brain").

The desktop ADMIN PC uses the service_role key (stored only in Settings on this
PC) which bypasses RLS, so it can push/pull every row. Mobile (PWA) never uses
this key - it signs in as the agent and PostgREST/RLS scopes its access.

What syncs here (shared data with clean unique keys):
  - listings        <->  properties     (keyed on external_id)
  - agent_numbers   <->  agent_numbers   (keyed on norm)
  - leads           ->   leads           (pull handled by supabase_sync.sync_leads)

Owners/deals/tasks follow in a later phase once mobile (agent login) is in.
Everything uses urllib only - no external dependency.
"""
import io
import json
import datetime
import urllib.request
import urllib.error

from . import database as db
from .supabase_sync import _settings  # reuse url + service key resolution


# ----------------------------------------------- timestamps (last-write-wins)
def _epoch(s):
    """Parse an ISO timestamp to a POSIX epoch (float). Handles both the local
    naive strings the desktop stores (local time) and the tz-aware ones Supabase
    returns ('...+00:00'/'Z'). Returns 0.0 on anything unparseable."""
    if not s:
        return 0.0
    try:
        dt = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return 0.0
    if dt.tzinfo is None:          # desktop naive = local wall-clock time
        dt = dt.astimezone()
    return dt.timestamp()


def _cloud_ts_map(url, key, table):
    """{external_id: updated_at_epoch} for every cloud row (to compare ages)."""
    # Supabase caps a response at 1000 rows, so page through with offset.
    m = {}
    off, page = 0, 1000
    while off < 50000:
        rows = _get(url, key, table, f"select=external_id,updated_at&order=external_id&limit={page}&offset={off}")
        if not isinstance(rows, list):
            break
        for r in rows:
            ext = r.get("external_id")
            if ext:
                m[ext] = _epoch(r.get("updated_at"))
        if len(rows) < page:
            break
        off += page
    return m


# ---------------------------------------------------------------- REST helpers
# When set (agent PCs with no service key), REST calls send apikey=anon +
# Authorization=Bearer <agent token>, so a logged-in agent can sync via RLS.
_BEARER = {"token": None}


def _headers(key, extra=None):
    h = {
        "apikey": key,
        "Authorization": f"Bearer {_BEARER['token'] or key}",
        "Content-Type": "application/json",
    }
    if extra:
        h.update(extra)
    return h


def _get(url, key, table, params=""):
    req = urllib.request.Request(
        f"{url}/rest/v1/{table}?{params}" if params else f"{url}/rest/v1/{table}",
        headers=_headers(key),
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _upsert(url, key, table, rows, on_conflict):
    """Insert-or-update a batch of rows on a unique column. Returns count sent."""
    if not rows:
        return 0
    data = json.dumps(rows).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/rest/v1/{table}?on_conflict={on_conflict}",
        data=data,
        method="POST",
        headers=_headers(key, {
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }),
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        resp.read()
    return len(rows)


def _err(e):
    if isinstance(e, urllib.error.HTTPError):
        body = e.read().decode("utf-8", "replace")[:300]
        return f"HTTP {e.code}: {body}"
    return str(e)


# ------------------------------------------------------------ value converters
def _b(v):
    return bool(v)


def _s(v):
    """Empty string -> None (so Postgres date/timestamp columns don't choke)."""
    v = (v or "")
    v = v.strip() if isinstance(v, str) else v
    return v or None


# ------------------------------------------------------------------ properties
_LISTING_COLS = (
    "id, source, external_id, title, price, deal_type, negeri, kawasan, "
    "property_type, bedrooms, bathrooms, size_sqft, furnishing, description, "
    "url, is_private, market_status, viewing_date, tenant_name, tenant_contact, "
    "tenancy_end, closed_at, assigned_to, wa_contacted_at, listed_on"
)


def _listing_to_property(r):
    # Manual listings may have no Mudah id; give them a stable synthetic key so
    # upsert-on-external_id still de-duplicates them across syncs.
    ext = r["external_id"] or f"local-{r['id']}"
    return {
        "external_id": ext,
        "source": r["source"] or "manual",
        "title": r["title"],
        "price": r["price"],
        "deal_type": r["deal_type"],
        "negeri": r["negeri"],
        "kawasan": r["kawasan"],
        "property_type": r["property_type"],
        "bedrooms": r["bedrooms"],
        "bathrooms": r["bathrooms"],
        "size_sqft": r["size_sqft"],
        "furnishing": r["furnishing"],
        "description": r["description"],
        "url": r["url"],
        "is_private": _b(r["is_private"]),
        "market_status": r["market_status"] or "active",
        "viewing_date": _s(r["viewing_date"]),
        "tenant_name": _s(r["tenant_name"]),
        "tenant_contact": _s(r["tenant_contact"]),
        "tenancy_end": _s(r["tenancy_end"]),
        "closed_at": _s(r["closed_at"]),
        "assigned_to": _s(r["assigned_to"]),
        # wa_contacted_at is added below only when set: a re-scrape must never
        # blank a "WhatsApp'd" stamp made on another device.
        # Carry scraped_at as the cloud updated_at so the next push sees them equal
        # and skips (otherwise every sync re-pushes the same rows).
        "updated_at": _s(r.get("scraped_at")) or _s(r.get("updated_at")),
    }


def _listing_payload(r):
    d = _listing_to_property(r)
    wa = _s(r.get("wa_contacted_at"))
    if wa:
        d["wa_contacted_at"] = wa
    lo = _s(r.get("listed_on"))
    if lo:
        d["listed_on"] = lo[:10]   # only when known: never blank a date set elsewhere
    return d


STALE_NEW_DAYS = 14


def push_properties(url, key):
    cloud_ts = _cloud_ts_map(url, key, "properties")
    stale_cut = datetime.datetime.now().timestamp() - STALE_NEW_DAYS * 86400
    with db.connect() as c:
        rows = [dict(x) for x in c.execute(
            f"SELECT {_LISTING_COLS}, updated_at, scraped_at FROM listings")]
    payload = []
    for r in rows:
        ext = r["external_id"] or f"local-{r['id']}"
        cep = cloud_ts.get(ext)
        # Freshness from scraped_at, NOT updated_at: a cloud PULL rewrites local
        # updated_at back to the cloud's (older) value, which made freshly re-scraped
        # rows look "not newer" so they never pushed (symptom: "Pushed 0 listings").
        # scraped_at is set by the scraper and never overwritten by a pull.
        local_fresh = _epoch(r.get("scraped_at") or r.get("updated_at"))
        if cep is not None and cep >= local_fresh:
            continue
        # Not in the cloud and scraped more than STALE_NEW_DAYS ago: the cloud purged
        # it from Owner Listing (veltara_purge_stale_new) — do not bring it back.
        if cep is None and local_fresh and local_fresh < stale_cut:
            continue
        payload.append(_listing_payload(r))
    # PostgREST bulk upsert needs identical keys per object: one batch per key set
    # (optional wa_contacted_at / listed_on).
    groups = {}
    for d in payload:
        groups.setdefault(tuple(sorted(d)), []).append(d)
    sent = 0
    for batch in groups.values():
        try:
            sent += _upsert(url, key, "properties", batch, "external_id")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            # Cloud not migrated yet (supabase/veltara_v5.sql): send without listed_on.
            if "listed_on" not in body:
                raise urllib.error.HTTPError(e.url, e.code, e.msg, e.headers, io.BytesIO(body.encode("utf-8")))
            for d in batch:
                d.pop("listed_on", None)
            sent += _upsert(url, key, "properties", batch, "external_id")
    return sent


def pull_properties(url, key):
    """Pull cloud properties into the local listings cache (upsert on external_id).
    Only rows that carry an external_id are mapped back; synthetic 'local-*' keys
    that originated here are ignored so we don't duplicate manual rows."""
    rows = _get(url, key, "properties",
                "select=*&order=updated_at.asc&limit=5000")
    if not isinstance(rows, list):
        return 0
    added = 0
    with db.connect() as c:
        local_ts = {r[0]: r[1] for r in c.execute(
            "SELECT external_id, updated_at FROM listings WHERE external_id IS NOT NULL")}
        for p in rows:
            ext = p.get("external_id") or ""
            if not ext or ext.startswith("local-"):
                continue
            # Skip if our local copy is newer/equal (don't overwrite a local edit).
            if ext in local_ts and _epoch(local_ts[ext]) >= _epoch(p.get("updated_at")):
                continue
            now = p.get("updated_at") or db.now()   # keep the cloud timestamp
            cur = c.execute("SELECT id FROM listings WHERE external_id=?", (ext,)).fetchone()
            vals = (
                p.get("source") or "mudah", ext, p.get("title"), p.get("price"),
                p.get("deal_type"), p.get("negeri"), p.get("kawasan"),
                p.get("property_type"), p.get("bedrooms"), p.get("bathrooms"),
                p.get("size_sqft"), p.get("furnishing"), p.get("description"),
                p.get("url"), 1 if p.get("is_private") else 0,
                p.get("market_status") or "active", p.get("viewing_date"),
                p.get("tenant_name"), p.get("tenant_contact"),
                p.get("tenancy_end"), p.get("closed_at"), p.get("assigned_to"),
                p.get("wa_contacted_at"),
            )
            if cur:
                c.execute(
                    "UPDATE listings SET source=?, external_id=?, title=?, price=?, "
                    "deal_type=?, negeri=?, kawasan=?, property_type=?, bedrooms=?, "
                    "bathrooms=?, size_sqft=?, furnishing=?, description=?, url=?, "
                    "is_private=?, market_status=?, viewing_date=?, tenant_name=?, "
                    "tenant_contact=?, tenancy_end=?, closed_at=?, assigned_to=?, wa_contacted_at=?, updated_at=? "
                    "WHERE external_id=?",
                    vals + (now, ext),
                )
            else:
                c.execute(
                    "INSERT INTO listings (source, external_id, title, price, deal_type, "
                    "negeri, kawasan, property_type, bedrooms, bathrooms, size_sqft, "
                    "furnishing, description, url, is_private, market_status, viewing_date, "
                    "tenant_name, tenant_contact, tenancy_end, closed_at, assigned_to, wa_contacted_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    vals + (now, now),
                )
                added += 1
    return added


# ----------------------------------------------------------- owners / prospects
_PROSPECT_COLS = (
    "id, listing_id, external_id, full_name, phone, title, price, negeri, kawasan, "
    "property_type, url, status, notes, agent_checked, assigned_to, wa_contacted_at"
)


def _prospect_to_owner(r):
    ext = r["external_id"] or f"local-{r['id']}"
    return {
        "external_id": ext,
        "source": "manual" if ext.startswith("app-") else "scraper",
        "full_name": _s(r["full_name"]),
        "phone": r["phone"],
        "status": r["status"] or "belum",
        "notes": _s(r["notes"]),
        "title": r["title"],
        "price": r["price"],
        "negeri": r["negeri"],
        "kawasan": r["kawasan"],
        "property_type": r["property_type"],
        "url": r["url"],
        "agent_checked": _b(r["agent_checked"]),
        "assigned_to": _s(r["assigned_to"]),
        "wa_contacted_at": _s(r.get("wa_contacted_at")),
        "updated_at": _s(r.get("_lst_scraped")) or _s(r.get("updated_at")),
    }


def push_owners(url, key):
    cloud_ts = _cloud_ts_map(url, key, "owners")
    with db.connect() as c:
        rows = [dict(x) for x in c.execute(
            f"""SELECT {_PROSPECT_COLS}, updated_at,
                   (SELECT scraped_at FROM listings
                      WHERE listings.id = owner_prospects.listing_id) AS _lst_scraped
               FROM owner_prospects""")]
    payload = []
    for r in rows:
        ext = r["external_id"] or f"local-{r['id']}"
        cep = cloud_ts.get(ext)
        # owner_prospects has no scraped_at; use the linked listing's. See push_properties.
        local_fresh = _epoch(r.get("_lst_scraped") or r.get("updated_at"))
        if cep is not None and cep >= local_fresh:
            continue
        payload.append(_prospect_to_owner(r))
    return _upsert(url, key, "owners", payload, "external_id")


def pull_owners(url, key):
    """Pull cloud owners (scraper call-list) back into local owner_prospects,
    keyed on external_id. Synthetic 'local-*' keys from this PC are skipped."""
    rows = _get(url, key, "owners",
                "select=*&order=updated_at.asc&limit=10000")
    if not isinstance(rows, list):
        return 0
    added = 0
    with db.connect() as c:
        local_ts = {r[0]: r[1] for r in c.execute(
            "SELECT external_id, updated_at FROM owner_prospects WHERE external_id IS NOT NULL")}
        for o in rows:
            ext = o.get("external_id") or ""
            if not ext or ext.startswith("local-"):
                continue
            if ext in local_ts and _epoch(local_ts[ext]) >= _epoch(o.get("updated_at")):
                continue
            now = o.get("updated_at") or db.now()
            cur = c.execute("SELECT id FROM owner_prospects WHERE external_id=?",
                            (ext,)).fetchone()
            vals = (
                ext, o.get("full_name"), o.get("phone"), o.get("title"), o.get("price"),
                o.get("negeri"), o.get("kawasan"), o.get("property_type"),
                o.get("url"), o.get("status") or "belum", o.get("notes"),
                1 if o.get("agent_checked") else 0, o.get("assigned_to"),
                o.get("wa_contacted_at"),
            )
            if cur:
                c.execute(
                    "UPDATE owner_prospects SET external_id=?, full_name=?, phone=?, title=?, price=?, "
                    "negeri=?, kawasan=?, property_type=?, url=?, status=?, notes=?, "
                    "agent_checked=?, assigned_to=?, wa_contacted_at=?, updated_at=? WHERE external_id=?",
                    vals + (now, ext),
                )
            else:
                c.execute(
                    "INSERT INTO owner_prospects (external_id, full_name, phone, title, price, negeri, "
                    "kawasan, property_type, url, status, notes, agent_checked, assigned_to, wa_contacted_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    vals + (now, now),
                )
                added += 1
    return added



def link_owner_listings(url, key):
    """A listing added on the phone is linked to its owner in the cloud
    (properties.owner_id). Mirror that link locally (owner_prospects.listing_id)
    so the desktop shows which owner a listing belongs to. Only fills empty links."""
    props = _get(url, key, "properties", "select=external_id,owner_id&owner_id=not.is.null&limit=5000")
    owners = _get(url, key, "owners", "select=id,external_id&limit=10000")
    if not isinstance(props, list) or not isinstance(owners, list):
        return 0
    owner_ext = {o["id"]: o.get("external_id") for o in owners if o.get("external_id")}
    linked = 0
    with db.connect() as c:
        for p in props:
            oext, pext = owner_ext.get(p.get("owner_id")), p.get("external_id")
            if not oext or not pext:
                continue
            lst = c.execute("SELECT id FROM listings WHERE external_id=?", (pext,)).fetchone()
            if not lst:
                continue
            n = c.execute("UPDATE owner_prospects SET listing_id=? WHERE external_id=? AND listing_id IS NULL",
                          (lst[0], oext)).rowcount
            linked += n
    return linked

# --------------------------------------------------------------- agent_numbers
def push_agent_numbers(url, key):
    with db.connect() as c:
        rows = [dict(x) for x in c.execute(
            "SELECT norm, phone, source_title, evidence, detected_at FROM agent_numbers")]
    payload = [{
        "norm": r["norm"], "phone": r["phone"], "source_title": r["source_title"],
        "evidence": r["evidence"], "detected_at": _s(r["detected_at"]),
    } for r in rows if r["norm"]]
    return _upsert(url, key, "agent_numbers", payload, "norm")


def pull_agent_numbers(url, key):
    rows = _get(url, key, "agent_numbers", "select=*&limit=20000")
    if not isinstance(rows, list):
        return 0
    added = 0
    with db.connect() as c:
        for a in rows:
            norm = a.get("norm")
            if not norm:
                continue
            exists = c.execute("SELECT 1 FROM agent_numbers WHERE norm=?", (norm,)).fetchone()
            c.execute(
                "INSERT INTO agent_numbers (norm, phone, source_title, evidence, detected_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(norm) DO UPDATE SET "
                "phone=excluded.phone, source_title=excluded.source_title, "
                "evidence=excluded.evidence",
                (norm, a.get("phone"), a.get("source_title"), a.get("evidence"),
                 a.get("detected_at") or db.now()),
            )
            if not exists:
                added += 1
    return added


# ------------------------------------------------------------- owner_blacklist
def pull_owner_blacklist(url, key):
    """Mirror cloud owner_blacklist (owners who declined) into the local table so the
    scraper skips them. Exact mirror: a number restored in the app (deleted from the
    cloud list) is removed here too. Best-effort: 0 if the table is not there yet."""
    try:
        rows = _get(url, key, "owner_blacklist", "select=norm,phone,reason,created_at&limit=50000")
    except Exception:
        return 0
    if not isinstance(rows, list):
        return 0
    keep = {r.get("norm") for r in rows if r.get("norm")}
    with db.connect() as c:
        before = {r[0] for r in c.execute("SELECT norm FROM owner_blacklist")}
        for r in rows:
            if not r.get("norm"):
                continue
            c.execute("INSERT INTO owner_blacklist (norm, phone, reason, created_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(norm) DO UPDATE SET phone=excluded.phone, reason=excluded.reason",
                      (r["norm"], r.get("phone"), r.get("reason"), r.get("created_at") or db.now()))
        for n in before - keep:
            c.execute("DELETE FROM owner_blacklist WHERE norm=?", (n,))
    return len(keep - before)


# ------------------------------------------------------------------- top-level
def test_connection():
    url, key = _settings()
    if not url or not key:
        return {"ok": False, "error": "Supabase URL or service key is not set in Settings."}
    try:
        _get(url, key, "properties", "select=id&limit=1")
        return {"ok": True, "message": "Cloud (Supabase CRM) connection OK."}
    except Exception as e:
        return {"ok": False, "error": _err(e)}


def sync_all():
    """Push local -> cloud, then pull cloud -> local, for the shared tables.
    Returns a per-table summary. Safe to run repeatedly (idempotent upserts)."""
    url, key = _settings()
    if not url or not key:
        return {"ok": False, "error": "Supabase URL or service key is not set in Settings."}
    out = {"ok": True, "pushed": {}, "pulled": {}}
    try:
        out["pushed"]["properties"] = push_properties(url, key)
        out["pushed"]["owners"] = push_owners(url, key)
        out["pushed"]["agent_numbers"] = push_agent_numbers(url, key)
        out["pulled"]["properties"] = pull_properties(url, key)
        out["pulled"]["owners"] = pull_owners(url, key)
        out["pulled"]["agent_numbers"] = pull_agent_numbers(url, key)
        out["pulled"]["owner_blacklist"] = pull_owner_blacklist(url, key)
        out["linked"] = link_owner_listings(url, key)
    except Exception as e:
        return {"ok": False, "error": _err(e), "partial": out}
    db.set_setting("cloud_last_sync", db.now())
    out["last_sync"] = db.get_setting("cloud_last_sync", "")
    return out


def delete_ext(table, ext, bearer=None, key=None):
    """Delete a cloud row by external_id. Admin PC: pass the service key; agent:
    pass the anon key + the agent token (RLS allows admin-only delete of owners/
    properties, so an agent call is refused by the server)."""
    import urllib.parse
    if not ext:
        return {"ok": True, "skipped": "no external_id"}
    url, svc = _settings()
    if key is None:
        key = svc
    if not (url and key):
        return {"ok": False, "error": "No cloud key."}
    _BEARER["token"] = bearer
    try:
        req = urllib.request.Request(
            f"{url}/rest/v1/{table}?external_id=eq." + urllib.parse.quote(str(ext), safe=""),
            method="DELETE", headers=_headers(key, {"Prefer": "return=representation"}))
        with urllib.request.urlopen(req, timeout=30) as resp:
            rows = json.loads(resp.read().decode("utf-8", "replace") or "[]")
        return {"ok": True, "deleted": len(rows) if isinstance(rows, list) else 0}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": _err(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        _BEARER["token"] = None


def mark_wa_cloud(kind, ext, when):
    """Stamp wa_contacted_at on the cloud properties/owners row (by external_id), so
    the "already WhatsApp'd" ✓ badge is shared with the phone. Admin PC uses the
    service key; an agent PC uses the signed-in agent token (RLS allows the update).
    Best-effort: returns {ok:False,...} on any problem and the caller ignores it."""
    import urllib.parse
    from . import auth
    if not ext:
        return {"ok": False, "skipped": "no external_id"}
    table = "owners" if kind == "owner" else "properties"
    if auth.is_admin_pc():
        url, key = _settings(); token = None
    else:
        from . import cloud_user
        ctx = cloud_user._ctx()
        if not ctx:
            return {"ok": False, "offline": True}
        url, key, token = ctx
    if not (url and key):
        return {"ok": False, "error": "No cloud key."}
    _BEARER["token"] = token
    try:
        body = json.dumps({"wa_contacted_at": when}).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/rest/v1/{table}?external_id=eq." + urllib.parse.quote(str(ext), safe=""),
            data=body, method="PATCH",
            headers=_headers(key, {"Prefer": "return=minimal"}))
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return {"ok": True}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": _err(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        _BEARER["token"] = None


def sync_all_user():
    """Agent PC (no service key): PUSH scraped owners/listings up AND PULL
    owners/listings/agent_numbers down, using the signed-in agent's token. RLS allows
    authenticated INSERT/UPDATE (team_insert/team_update with check(true)), so scraped
    records reach Supabase -> PWA/mobile without needing the admin service_role key."""
    from . import cloud_user
    ctx = cloud_user._ctx()
    if not ctx:
        return {"ok": False, "offline": True, "error": "Sign in online to sync."}
    url, anon, token = ctx
    out = {"ok": True, "pushed": {}, "pulled": {}}
    _BEARER["token"] = token
    try:
        # Agent PC boleh PUSH juga: RLS benarkan authenticated INSERT/UPDATE pada
        # owners/properties (team_insert/team_update with check(true)). Jadi listing
        # yang di-scrape pada PC ini terus sampai ke Supabase -> muncul di PWA/mobile,
        # tanpa perlukan service_role key. (Delete kekal admin-only, jadi tak disentuh.)
        out["pushed"]["properties"] = push_properties(url, anon)
        out["pushed"]["owners"] = push_owners(url, anon)
        out["pulled"]["properties"] = pull_properties(url, anon)
        out["pulled"]["owners"] = pull_owners(url, anon)
        out["pulled"]["agent_numbers"] = pull_agent_numbers(url, anon)
        out["pulled"]["owner_blacklist"] = pull_owner_blacklist(url, anon)
        out["linked"] = link_owner_listings(url, anon)
    except Exception as e:
        return {"ok": False, "error": _err(e), "partial": out}
    finally:
        _BEARER["token"] = None
    db.set_setting("cloud_last_sync", db.now())
    out["last_sync"] = db.get_setting("cloud_last_sync", "")
    return out
