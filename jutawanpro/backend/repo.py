"""
Jutawanpro - lapisan data untuk Listings & Owner Prospek.
Semua fungsi guna database.connect(). Tiada kesan pada scraper asal.
"""
import re
from . import database as db


def norm_phone(p):
    """Nombor telefon -> digit sahaja (untuk perbandingan). Buang 60/+60 awalan -> 0."""
    d = re.sub(r"\D", "", str(p or ""))
    if d.startswith("60"):
        d = "0" + d[2:]
    return d


def _phone_taken(conn, nrm, except_ext):
    """Satu-owner-satu-nombor: adakah nombor (dinormalkan) ini sudah dimiliki oleh
    prospek LAIN (external_id berbeza)? Digunakan untuk langkau listing baharu yang
    nombornya sudah wujud, supaya tiada pendua owner.
    Optimized: single SQL query with LIMIT 1 instead of full Python loop."""
    if not nrm:
        return False
    row = conn.execute(
        """SELECT 1 FROM owner_prospects
           WHERE external_id != ?
           AND REPLACE(REPLACE(REPLACE(REPLACE(phone, '+60', ''), '60', ''), ' ', ''), '-', '') = ?
           LIMIT 1""",
        (except_ext, nrm)
    ).fetchone()
    return row is not None

# Status owner prospek yang sah (padan dengan skema)
PROSPECT_STATUS = ["belum", "dihubungi", "setuju", "tolak"]

# Peta jenis transaksi dari scraper ("Sewa"/"Jual") -> simpanan dalaman
_DEAL = {"sewa": "rent", "jual": "sale", "rent": "rent", "sale": "sale"}


def _deal_type(val):
    return _DEAL.get(str(val or "").strip().lower(), "")


# ========================= DARIPADA SCRAPER =========================
def upsert_from_scraper(row):
    """Terima satu rekod scraper (dict) -> simpan ke `listings` + `owner_prospects`.
    Idempoten ikut external_id (id listing Mudah), jadi tiada pendua walau di-scrape semula."""
    ext = str(row.get("id") or "").strip()
    if not ext:
        return None
    # Langkau terus nombor yang sudah dikenali sebagai AGEN (tapisan Langkah 2):
    # tidak dicipta sebagai listing/prospect langsung, tiada carian Google diperlukan.
    nrm = norm_phone(row.get("phone"))
    if nrm and is_known_agent(nrm):
        return None
    # Veltara v2: owner yang pernah MENOLAK (disenarai hitam) tidak diimport semula.
    if nrm and is_blacklisted_owner(nrm):
        return None
    deal = _deal_type(row.get("type"))
    price = row.get("price") or 0
    try:
        price = int(price)
    except (TypeError, ValueError):
        price = 0
    ts = db.now()
    with db.connect() as conn:
        # --- listings ---
        existing = conn.execute("SELECT id FROM listings WHERE external_id=?", (ext,)).fetchone()
        desc = (row.get("description") or "") or None
        listed = (str(row.get("listed_on") or "").strip()[:10]) or None
        if existing:
            listing_id = existing["id"]
            # Jangan kosongkan description sedia ada jika scrape baharu tiada teks.
            conn.execute(
                """UPDATE listings SET title=?, price=?, deal_type=?, negeri=?, kawasan=?,
                   property_type=?, url=?, description=COALESCE(?, description),
                   listed_on=COALESCE(?, listed_on), scraped_at=?, updated_at=? WHERE id=?""",
                (row.get("title"), price, deal, row.get("negeri"), row.get("kawasan"),
                 row.get("property_type"), row.get("url"), desc, listed, ts, ts, listing_id),
            )
        else:
            # Satu-owner-satu-nombor: kalau nombor telefon ini sudah dimiliki oleh
            # listing lain, langkau terus listing baharu ini (tiada pendua owner).
            # Re-scrape listing SAMA (external_id sedia ada) tetap dikemas kini di atas.
            if nrm and _phone_taken(conn, nrm, ext):
                return None
            cur = conn.execute(
                """INSERT INTO listings(source, external_id, title, price, deal_type, negeri,
                   kawasan, property_type, url, description, listed_on, scraped_at, created_at, updated_at)
                   VALUES('mudah',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ext, row.get("title"), price, deal, row.get("negeri"), row.get("kawasan"),
                 row.get("property_type"), row.get("url"), desc, listed, ts, ts, ts),
            )
            listing_id = cur.lastrowid

        # --- owner_prospects (jangan tindih status/nota sedia ada) ---
        prospect = conn.execute("SELECT id FROM owner_prospects WHERE external_id=?", (ext,)).fetchone()
        if prospect:
            conn.execute(
                """UPDATE owner_prospects SET listing_id=?, phone=?, title=?, price=?, negeri=?,
                   kawasan=?, property_type=?, url=?, updated_at=? WHERE external_id=?""",
                (listing_id, row.get("phone"), row.get("title"), price, row.get("negeri"),
                 row.get("kawasan"), row.get("property_type"), row.get("url"), ts, ext),
            )
        else:
            conn.execute(
                """INSERT INTO owner_prospects(listing_id, external_id, phone, title, price, negeri,
                   kawasan, property_type, url, status, notes, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'belum','',?,?)""",
                (listing_id, ext, row.get("phone"), row.get("title"), price, row.get("negeri"),
                 row.get("kawasan"), row.get("property_type"), row.get("url"), ts, ts),
            )
    return listing_id


# ========================= OWNER PROSPEK =========================
def list_prospects(search="", status=""):
    q = "SELECT * FROM owner_prospects WHERE 1=1"
    args = []
    if status:
        q += " AND status=?"; args.append(status)
    if search:
        like = f"%{search.strip()}%"
        q += " AND (title LIKE ? OR kawasan LIKE ? OR phone LIKE ? OR external_id LIKE ? OR full_name LIKE ?)"
        args += [like, like, like, like, like]
    # A "taken" owner (assigned to an agent AND already linked to a listing) lives
    # in the Listings tab only, so it drops out of the owner call-list here.
    q += (" AND NOT (assigned_to IS NOT NULL AND TRIM(assigned_to) <> '' "
          "AND listing_id IS NOT NULL)")
    q += " ORDER BY datetime(created_at) DESC LIMIT 1000"
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def update_prospect(pid, fields):
    allowed = {"status", "notes", "phone", "assigned_to"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?"); args.append(v)
    if not sets:
        return {"ok": False, "error": "no fields"}
    args += [db.now(), pid]
    with db.connect() as conn:
        conn.execute(f"UPDATE owner_prospects SET {','.join(sets)}, updated_at=? WHERE id=?", args)
        # Take ownership cascades: claiming the owner assigns its linked listing to
        # the same agent, so the two always share an owner.
        if "assigned_to" in fields:
            row = conn.execute("SELECT listing_id FROM owner_prospects WHERE id=?", (pid,)).fetchone()
            if row and row["listing_id"]:
                conn.execute("UPDATE listings SET assigned_to=?, updated_at=? WHERE id=?",
                             (fields["assigned_to"], db.now(), row["listing_id"]))
    return {"ok": True}


def get_prospect(pid):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM owner_prospects WHERE id=?", (pid,)).fetchone()
        return dict(row) if row else None


def delete_prospect(pid):
    with db.connect() as conn:
        conn.execute("DELETE FROM owner_prospects WHERE id=?", (pid,))
    return {"ok": True}


# ========================= TAPISAN AGEN (Langkah 2) =========================
def is_blacklisted_owner(norm):
    """True jika nombor (dinormalkan) ada dalam owner_blacklist (owner menolak)."""
    if not norm:
        return False
    try:
        with db.connect() as conn:
            return conn.execute("SELECT 1 FROM owner_blacklist WHERE norm=?", (norm,)).fetchone() is not None
    except Exception:
        return False


def is_known_agent(norm):
    """Nombor (dinormalkan) ini sudah dikesan sebagai agen sebelum ini?"""
    if not norm:
        return False
    with db.connect() as conn:
        return conn.execute("SELECT 1 FROM agent_numbers WHERE norm=?", (norm,)).fetchone() is not None


def unchecked_prospects():
    """Prospek yang belum disemak agen DAN ada nombor telefon."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, listing_id, phone, title FROM owner_prospects "
            "WHERE agent_checked=0 AND phone IS NOT NULL AND TRIM(phone)<>'' "
            "ORDER BY datetime(created_at) DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def mark_prospect_checked(pid):
    with db.connect() as conn:
        conn.execute("UPDATE owner_prospects SET agent_checked=1, updated_at=? WHERE id=?", (db.now(), pid))


def record_agent_number(norm, phone, title="", evidence=""):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO agent_numbers(norm, phone, source_title, evidence, detected_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(norm) DO UPDATE SET "
            "phone=excluded.phone, source_title=excluded.source_title, evidence=excluded.evidence",
            (norm, phone, title, evidence, db.now()),
        )


def remove_prospect_as_agent(pid, listing_id=None):
    """Padam prospek agen + listing berkaitan (auto-padam ikut spesifikasi Langkah 2)."""
    with db.connect() as conn:
        conn.execute("DELETE FROM owner_prospects WHERE id=?", (pid,))
        if listing_id:
            conn.execute("DELETE FROM listings WHERE id=?", (listing_id,))
    return {"ok": True}


def agent_filter_stats():
    with db.connect() as conn:
        unchecked = conn.execute(
            "SELECT COUNT(*) FROM owner_prospects WHERE agent_checked=0 "
            "AND phone IS NOT NULL AND TRIM(phone)<>''"
        ).fetchone()[0]
        agents = conn.execute("SELECT COUNT(*) FROM agent_numbers").fetchone()[0]
        total = conn.execute(
            "SELECT COUNT(*) FROM owner_prospects WHERE phone IS NOT NULL AND TRIM(phone)<>''"
        ).fetchone()[0]
    return {"unchecked": unchecked, "agents_removed": agents, "total": total,
            "checked": total - unchecked}


def reset_agent_checks():
    """Tandakan SEMUA nombor owner sebagai 'belum disemak' supaya Tapisan Agen
    boleh dijalankan semula ke atasnya (cth. selepas senarai istilah agen dikemas kini)."""
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE owner_prospects SET agent_checked=0, updated_at=? "
            "WHERE agent_checked<>0 AND phone IS NOT NULL AND TRIM(phone)<>''", (db.now(),))
        return {"ok": True, "reset": cur.rowcount}


def prospect_status_counts():
    with db.connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) c FROM owner_prospects GROUP BY status").fetchall()
    out = {s: 0 for s in PROSPECT_STATUS}
    for r in rows:
        out[r["status"]] = r["c"]
    out["total"] = sum(out[s] for s in PROSPECT_STATUS)
    return out


# ========================= LISTINGS =========================
def list_listings(search="", deal_type="", source="", private_only=False, market=""):
    """market: '' / 'open' = aktif+viewing (belum ditutup); 'archive' = disewa/dijual;
    atau satu status khusus (active|viewing|rented|sold)."""
    # owner_wa = nombor owner pada listing, atau (jika kosong) dari prospek berkaitan.
    q = ("SELECT *, COALESCE(NULLIF(TRIM(owner_phone), ''), (SELECT p.phone FROM owner_prospects p "
         "WHERE p.listing_id = listings.id AND p.phone IS NOT NULL AND TRIM(p.phone) <> '' LIMIT 1)) AS owner_wa "
         "FROM listings WHERE 1=1")
    args = []
    if deal_type:
        q += " AND deal_type=?"; args.append(deal_type)
    if source:
        q += " AND source=?"; args.append(source)
    if private_only:
        q += " AND is_private=1"
    if market == "archive":
        q += " AND market_status IN ('rented','sold')"
    elif market in ("", "open"):
        q += " AND market_status IN ('active','viewing')"
    elif market in ("active", "viewing", "rented", "sold"):
        q += " AND market_status=?"; args.append(market)
    if search:
        like = f"%{search.strip()}%"
        q += " AND (title LIKE ? OR kawasan LIKE ? OR property_type LIKE ?)"
        args += [like, like, like]
    q += " ORDER BY datetime(COALESCE(scraped_at, created_at)) DESC LIMIT 1000"
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def listing_reminders(within_days=30):
    """Langkah 7: listing yang DISEWA dan tarikh sewaan tamat dalam 'within_days' hari
    (termasuk yang sudah lepas) - supaya agen catch up owner untuk iklan seterusnya."""
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM listings
               WHERE market_status='rented' AND tenancy_end IS NOT NULL AND TRIM(tenancy_end)<>''
                 AND date(tenancy_end) <= date('now','+' || ? || ' days')
               ORDER BY date(tenancy_end) ASC LIMIT 500""",
            (int(within_days),),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # Cari nombor owner dari prospek (jika ada) untuk butang WhatsApp.
        d["owner_phone"] = (d.get("owner_phone") or "").strip() or owner_phone_for_listing(d["id"])
        out.append(d)
    return out


def owner_phone_for_listing(listing_id):
    with db.connect() as conn:
        r = conn.execute(
            "SELECT phone FROM owner_prospects WHERE listing_id=? AND phone IS NOT NULL LIMIT 1",
            (listing_id,),
        ).fetchone()
        return r["phone"] if r else ""


# ========================= TEMPLAT & PROFIL AGEN (Langkah 3-4) =========================
DEFAULT_TEMPLATES = {
    "agent_name": "",
    "agent_phone": "",
    # Langkah 3: mesej WhatsApp kepada OWNER. NOTA: butang WhatsApp owner kini
    # menggunakan templat tetap + identiti per-login dalam jp-shared.js
    # (JPAgents.ownerWaTemplate) supaya nama & agensi ikut ejen yang log masuk.
    # Teks di sini dikekalkan sama untuk paparan editor Settings sahaja.
    "tpl_owner_wa": (
        "Hi,\n\n"
        "Saya {agent_name}, dari {agency}. Saya terjumpa iklan {title} di {kawasan} "
        "dan ingin bertanya sama ada rumah ini masih available?\n"
        "{link}\n\n"
        "Jika masih available saya ada potential tenant untuk disewakan.\n\n"
        "Terima Kasih Tuan/Puan.\n"
        "Saya tunggu maklum balas daripada Tuan/Puan."
    ),
    # Langkah 4: caption untuk blast media sosial.
    "tpl_social": (
        "🏠 UNTUK {deal}\n"
        "📍 {kawasan}, {negeri}\n"
        "💰 RM {price} {price_unit}\n"
        "🛏 {bedrooms} bilik tidur · 🛁 {bathrooms} bilik air\n"
        "🏢 {property_type} · {furnishing}\n\n"
        "Berminat? WhatsApp {agent_name}: {agent_phone}\n"
        "#hartanah #sewa #rumah"
    ),
    # Langkah 7: mesej catch-up owner bila sewaan hampir tamat.
    "tpl_renew": (
        "Salam, saya {agent_name}. Sewaan untuk {title} di {kawasan} dijangka "
        "tamat pada {tenancy_end}. Adakah owner bercadang menyewakan semula?\n\n"
        "Jika ya, saya boleh bantu iklankan semula dan cari penyewa baharu. "
        "Terima kasih."
    ),
    # Follow-up PENYEWA bila sewaan hampir tamat (nak sambung / cari rumah baharu?).
    "tpl_tenant": (
        "Salam {tenant_name}, saya {agent_name}. Sewaan anda di {title} ({kawasan}) "
        "dijangka tamat pada {tenancy_end}.\n\n"
        "Adakah anda bercadang menyambung sewaan, atau sedang mencari rumah baharu? "
        "Saya boleh bantu carikan pilihan yang sesuai. Terima kasih."
    ),
}


def get_templates():
    return {k: db.get_setting(k, default) for k, default in DEFAULT_TEMPLATES.items()}


def save_templates(fields):
    for k in DEFAULT_TEMPLATES:
        if k in (fields or {}):
            db.set_setting(k, fields[k] if fields[k] is not None else "")
    return {"ok": True}


def get_listing(lid):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM listings WHERE id=?", (lid,)).fetchone()
        return dict(r) if r else None


def new_app_id():
    """Stable, globally unique key for records created in the app (not from Mudah)."""
    import uuid
    return "app-" + uuid.uuid4().hex


def add_manual_listing(data):
    ts = db.now()
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO listings(source, external_id, title, price, deal_type, negeri, kawasan, property_type,
               bedrooms, bathrooms, size_sqft, furnishing, description, url, is_private, created_at, updated_at)
               VALUES('manual',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (new_app_id(), data.get("title"), _int(data.get("price")), data.get("deal_type"), data.get("negeri"),
             data.get("kawasan"), data.get("property_type"), _int(data.get("bedrooms")),
             _int(data.get("bathrooms")), _int(data.get("size_sqft")), data.get("furnishing"),
             data.get("description"), data.get("url"), 1 if data.get("is_private") else 0, ts, ts),
        )
        return {"ok": True, "id": cur.lastrowid}


def update_listing(lid, fields):
    allowed = {"title", "price", "deal_type", "negeri", "kawasan", "property_type", "bedrooms",
               "bathrooms", "size_sqft", "furnishing", "description", "url", "is_private",
               # kitaran hayat deal (Langkah 5-7)
               "market_status", "viewing_date", "tenant_name", "tenant_contact", "tenancy_end",
               "assigned_to", "owner_phone", "social_url"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            if k in ("price", "bedrooms", "bathrooms", "size_sqft"):
                v = _int(v)
            if k == "is_private":
                v = 1 if v else 0
            sets.append(f"{k}=?"); args.append(v)
    # Set/kosongkan closed_at automatik bila status pemasaran berubah.
    ms = fields.get("market_status")
    if ms in ("rented", "sold"):
        sets.append("closed_at=?"); args.append(db.now())
    elif ms in ("active", "viewing"):
        sets.append("closed_at=?"); args.append(None)
    if not sets:
        return {"ok": False, "error": "no fields"}
    args += [db.now(), lid]
    with db.connect() as conn:
        conn.execute(f"UPDATE listings SET {','.join(sets)}, updated_at=? WHERE id=?", args)
    return {"ok": True}


def mark_wa_contacted(kind, rid):
    """Stamp wa_contacted_at on a listing or owner_prospect (local). The cloud copy
    is stamped separately by cloud.mark_wa_cloud so the ✓ badge is shared with the
    phone. Returns the external_id so the caller can mark the cloud row too."""
    table = "owner_prospects" if kind == "owner" else "listings"
    now = db.now()
    with db.connect() as conn:
        conn.execute(f"UPDATE {table} SET wa_contacted_at=? WHERE id=?", (now, rid))
        row = conn.execute(f"SELECT external_id FROM {table} WHERE id=?", (rid,)).fetchone()
    return {"ok": True, "wa_contacted_at": now, "external_id": (row["external_id"] if row else None)}


def toggle_private(lid):
    with db.connect() as conn:
        conn.execute("UPDATE listings SET is_private = 1 - is_private, updated_at=? WHERE id=?",
                     (db.now(), lid))
    return {"ok": True}


def delete_listing(lid):
    with db.connect() as conn:
        conn.execute("DELETE FROM listings WHERE id=?", (lid,))
    return {"ok": True}


def _int(v):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


# ========================= LEADS =========================
LEAD_STATUS = ["new", "contacted", "followup", "matching", "closed", "not_interested"]
_LEAD_FIELDS = ["full_name", "whatsapp", "email", "customer_type", "pref_location",
                "property_type", "min_budget", "max_budget", "bedrooms", "bathrooms",
                "furnishing", "movein_date", "remarks", "status", "consent_pdpa", "opt_out",
                "assigned_to"]

# Lead columns that come down from the cloud form (read-only on the desktop).
_LEAD_FORM_EXTRAS = ["agent_ref", "bangsa", "pet_allowed", "marital_status", "children_count", "occupation"]
# Columns kept in sync in BOTH directions (newest edit wins).
LEAD_SYNC_FIELDS = ["status", "assigned_to", "opt_out"]


def list_leads(search="", status="", customer_type=""):
    q = "SELECT * FROM leads WHERE 1=1"
    args = []
    if status:
        q += " AND status=?"; args.append(status)
    if customer_type:
        q += " AND customer_type=?"; args.append(customer_type)
    if search:
        like = f"%{search.strip()}%"
        q += " AND (full_name LIKE ? OR whatsapp LIKE ? OR pref_location LIKE ? OR email LIKE ?)"
        args += [like, like, like, like]
    q += " ORDER BY datetime(created_at) DESC LIMIT 1000"
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def add_lead(data, source="manual"):
    ts = db.now()
    consent = 1 if data.get("consent_pdpa") else 0
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO leads(full_name, whatsapp, email, customer_type, pref_location,
               property_type, min_budget, max_budget, bedrooms, bathrooms, furnishing,
               movein_date, remarks, status, source, consent_pdpa, consent_at, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (data.get("full_name"), data.get("whatsapp"), data.get("email"),
             data.get("customer_type") or "tenant", data.get("pref_location"),
             data.get("property_type"), _int(data.get("min_budget")), _int(data.get("max_budget")),
             _int(data.get("bedrooms")), _int(data.get("bathrooms")), data.get("furnishing"),
             data.get("movein_date"), data.get("remarks"), data.get("status") or "new",
             source, consent, ts if consent else None, ts, ts),
        )
        return {"ok": True, "id": cur.lastrowid}


def update_lead(lid, fields):
    sets, args = [], []
    for k, v in fields.items():
        if k in _LEAD_FIELDS:
            if k in ("min_budget", "max_budget", "bedrooms", "bathrooms"):
                v = _int(v)
            if k in ("consent_pdpa", "opt_out"):
                v = 1 if v else 0
            sets.append(f"{k}=?"); args.append(v)
    if not sets:
        return {"ok": False, "error": "no fields"}
    args += [db.now(), lid]
    with db.connect() as conn:
        conn.execute(f"UPDATE leads SET {','.join(sets)}, updated_at=? WHERE id=?", args)
    return {"ok": True}


def delete_lead(lid):
    with db.connect() as conn:
        conn.execute("DELETE FROM leads WHERE id=?", (lid,))
    return {"ok": True}


def lead_status_counts():
    with db.connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) c FROM leads GROUP BY status").fetchall()
    out = {s: 0 for s in LEAD_STATUS}
    for r in rows:
        if r["status"] in out:
            out[r["status"]] = r["c"]
    out["total"] = sum(out[s] for s in LEAD_STATUS)
    return out


def list_lead_notes(lead_id):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM lead_notes WHERE lead_id=? ORDER BY datetime(created_at) DESC", (lead_id,)).fetchall()]


def add_lead_note(lead_id, note):
    if not (note or "").strip():
        return {"ok": False}
    with db.connect() as conn:
        conn.execute("INSERT INTO lead_notes(lead_id, note, created_at) VALUES(?,?,?)",
                     (lead_id, note.strip(), db.now()))
    return {"ok": True}


# ===================== SYNC DARI SUPABASE =====================
def existing_supabase_ids():
    with db.connect() as conn:
        return {r[0] for r in conn.execute(
            "SELECT supabase_id FROM leads WHERE supabase_id IS NOT NULL").fetchall()}


def add_lead_from_supabase(row):
    """Masukkan satu lead dari Supabase. Idempoten ikut supabase_id."""
    sid = str(row.get("id") or "").strip()
    if not sid:
        return False
    with db.connect() as conn:
        exists = conn.execute("SELECT 1 FROM leads WHERE supabase_id=?", (sid,)).fetchone()
        if exists:
            return False
        ts = db.now()
        conn.execute(
            """INSERT INTO leads(full_name, whatsapp, email, customer_type, pref_location,
               property_type, min_budget, max_budget, bedrooms, bathrooms, furnishing,
               movein_date, remarks, status, source, consent_pdpa, consent_at, opt_out,
               assigned_to, agent_ref, bangsa, pet_allowed, marital_status, children_count, occupation,
               supabase_id, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'form',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row.get("full_name"), row.get("whatsapp"), row.get("email"),
             row.get("customer_type") or "tenant", row.get("pref_location"),
             row.get("property_type"), _int(row.get("min_budget")), _int(row.get("max_budget")),
             _int(row.get("bedrooms")), _int(row.get("bathrooms")), row.get("furnishing"),
             row.get("movein_date"), row.get("remarks"), row.get("status") or "new",
             1 if row.get("consent_pdpa") else 0, row.get("created_at") or ts,
             1 if row.get("opt_out") else 0, row.get("assigned_to"),
             row.get("agent_ref"), row.get("bangsa"), row.get("pet_allowed"), row.get("marital_status"),
             _int(row.get("children_count")), row.get("occupation"),
             sid, row.get("created_at") or ts, row.get("updated_at") or ts),
        )
    return True


def get_lead_by_supabase_id(sid):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leads WHERE supabase_id=?", (str(sid),)).fetchone()
        return dict(r) if r else None


def get_lead(lid):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
        return dict(r) if r else None


def apply_cloud_lead(local_id, row):
    """Cloud copy is newer: take its status / assignment / opt-out (+ form extras).
    updated_at is copied verbatim so both sides compare equal afterwards."""
    sets = ["status=?", "assigned_to=?", "opt_out=?"] + [f"{c}=?" for c in _LEAD_FORM_EXTRAS] + ["updated_at=?"]
    args = [row.get("status") or "new", row.get("assigned_to"), 1 if row.get("opt_out") else 0]
    args += [_int(row.get(c)) if c == "children_count" else row.get(c) for c in _LEAD_FORM_EXTRAS]
    args += [row.get("updated_at") or db.now(), local_id]
    with db.connect() as conn:
        conn.execute(f"UPDATE leads SET {','.join(sets)} WHERE id=?", args)


# ===================== PADANAN & KEMPEN (Fasa 3) =====================
import re as _re


def _norm_txt(s):
    return _re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def match_listings_for_lead(lead_id, limit=50):
    """Cari listing yang sepadan dengan keperluan satu lead, dengan skor %.
    Kriteria: transaksi (sewa/jual), bajet, lokasi, jenis hartanah, bilik tidur."""
    with db.connect() as conn:
        lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
        if not lead:
            return {"ok": False, "error": "Lead not found"}
        lead = dict(lead)
        listings = [dict(r) for r in conn.execute("SELECT * FROM listings").fetchall()]
        sent = {r["listing_id"] for r in conn.execute(
            "SELECT listing_id FROM campaign_messages WHERE lead_id=?", (lead_id,)).fetchall()}

    want_deal = {"tenant": "rent", "buyer": "sale"}.get(lead.get("customer_type"))
    min_b = lead.get("min_budget") or 0
    max_b = lead.get("max_budget") or 0
    loc_tokens = [t for t in _norm_txt(lead.get("pref_location")).split() if len(t) >= 3]
    want_ptype = _norm_txt(lead.get("property_type"))
    want_beds = lead.get("bedrooms") or 0

    results = []
    for l in listings:
        # Transaksi mesti padan (jika listing ada deal_type).
        if want_deal and l.get("deal_type") and l["deal_type"] != want_deal:
            continue
        weight = 0
        got = 0
        reasons = []

        if max_b:
            weight += 40
            price = l.get("price") or 0
            if price and price <= max_b and (not min_b or price >= min_b * 0.8):
                got += 40; reasons.append("bajet")
            elif price and price <= max_b * 1.1:
                got += 20
        if loc_tokens:
            weight += 30
            hay = _norm_txt((l.get("kawasan") or "") + " " + (l.get("negeri") or ""))
            if any(tok in hay for tok in loc_tokens):
                got += 30; reasons.append("lokasi")
        if want_ptype:
            weight += 20
            first = want_ptype.split()[0] if want_ptype.split() else ""
            if first and first in _norm_txt(l.get("property_type")):
                got += 20; reasons.append("jenis")
        if want_beds:
            weight += 10
            if l.get("bedrooms") and l["bedrooms"] >= want_beds:
                got += 10; reasons.append("bilik")

        score = round(got / weight * 100) if weight else 50
        if score <= 0:
            continue
        l["score"] = score
        l["reasons"] = reasons
        l["already_sent"] = l["id"] in sent
        results.append(l)

    results.sort(key=lambda x: (-x["score"], -(x.get("price") or 0)))
    return {"ok": True, "lead": lead, "matches": results[:limit]}


def record_campaign(lead_id, listing_ids, message=""):
    """Tandakan listing telah dihantar kepada lead (elak hantar berulang)."""
    ts = db.now()
    with db.connect() as conn:
        for lid in listing_ids or []:
            conn.execute(
                """INSERT INTO campaign_messages(lead_id, listing_id, message, sent_at, status, created_at)
                   VALUES(?,?,?,?, 'sent', ?)
                   ON CONFLICT(lead_id, listing_id) DO UPDATE SET
                     message=excluded.message, sent_at=excluded.sent_at, status='sent'""",
                (lead_id, lid, message, ts, ts),
            )
        # Naikkan status lead ke 'matching' jika masih awal.
        conn.execute(
            "UPDATE leads SET status='matching', updated_at=? WHERE id=? AND status IN ('new','contacted')",
            (ts, lead_id),
        )
    return {"ok": True, "count": len(listing_ids or [])}


def campaign_history(lead_id):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT cm.*, l.title FROM campaign_messages cm
               LEFT JOIN listings l ON l.id = cm.listing_id
               WHERE cm.lead_id=? ORDER BY datetime(cm.sent_at) DESC""", (lead_id,)).fetchall()]


# ===================== ANALYTICS (Fasa 4) =====================
import datetime as _dt


def _last_months(n=6):
    today = _dt.date.today().replace(day=1)
    out = []
    y, m = today.year, today.month
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12; y -= 1
    return list(reversed(out))


def analytics_data():
    """Kumpulan data untuk Dashboard & Analytics."""
    with db.connect() as conn:
        def rows(sql, args=()):
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

        months = _last_months(6)
        mcount = {r["m"]: r["c"] for r in rows(
            "SELECT substr(created_at,1,7) m, COUNT(*) c FROM leads GROUP BY m")}
        leads_by_month = [{"label": m, "value": mcount.get(m, 0)} for m in months]

        tenant = conn.execute("SELECT COUNT(*) FROM leads WHERE customer_type='tenant'").fetchone()[0]
        buyer = conn.execute("SELECT COUNT(*) FROM leads WHERE customer_type='buyer'").fetchone()[0]

        leads_by_location = rows(
            """SELECT COALESCE(NULLIF(TRIM(pref_location),''),'(tiada)') label, COUNT(*) value
               FROM leads GROUP BY label ORDER BY value DESC LIMIT 6""")

        listings_by_type = rows(
            """SELECT COALESCE(NULLIF(TRIM(property_type),''),'(lain)') label, COUNT(*) value
               FROM listings GROUP BY label ORDER BY value DESC LIMIT 6""")

        funnel_order = ["new", "contacted", "followup", "matching", "closed", "not_interested"]
        fc = {r["status"]: r["c"] for r in rows("SELECT status, COUNT(*) c FROM leads GROUP BY status")}
        lead_funnel = [{"label": s, "value": fc.get(s, 0)} for s in funnel_order]

        campaigns_sent = conn.execute("SELECT COUNT(*) FROM campaign_messages WHERE status='sent'").fetchone()[0]

        totals = {
            "leads": conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0],
            "leads_new": fc.get("new", 0),
            "leads_closed": fc.get("closed", 0),
            "listings": conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0],
            "listings_private": conn.execute("SELECT COUNT(*) FROM listings WHERE is_private=1").fetchone()[0],
            "prospects": conn.execute("SELECT COUNT(*) FROM owner_prospects").fetchone()[0],
            "campaigns_sent": campaigns_sent,
        }

    return {
        "totals": totals,
        "leads_by_month": leads_by_month,
        "leads_by_type": {"tenant": tenant, "buyer": buyer},
        "leads_by_location": leads_by_location,
        "listings_by_type": listings_by_type,
        "lead_funnel": lead_funnel,
    }
