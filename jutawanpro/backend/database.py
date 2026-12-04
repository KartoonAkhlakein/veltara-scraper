"""
Jutawanpro - lapisan database SQLite.
Semua data tempatan disimpan di %LOCALAPPDATA%\\Jutawanpro\\jutawanpro.db
(bila dibungkus sebagai .exe). Semasa pembangunan, ia guna folder data/ dalam projek.

Fasa 0: cipta skema asas + sistem migrasi ringkas (schema_version).
Modul lain akan guna fungsi di sini; scraper asal TIDAK disentuh.
"""
import os
import sqlite3
import datetime
from contextlib import contextmanager

APP_NAME = "Jutawanpro"


def data_dir():
    """Folder tempat DB & backup disimpan. AppData bila .exe, folder projek bila dev."""
    if os.environ.get("JUTAWANPRO_DEV") == "1":
        base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    else:
        base = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_NAME)
    os.makedirs(base, exist_ok=True)
    return base


def db_path():
    return os.path.join(data_dir(), "jutawanpro.db")


@contextmanager
def connect():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---- Migrasi: senarai langkah skema. Tambah langkah baharu di hujung sahaja. ----
MIGRATIONS = []


def migration(fn):
    MIGRATIONS.append(fn)
    return fn


def _column_exists(conn, table, col):
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})").fetchall())


def _add_column(conn, table, coldef):
    """ALTER TABLE ... ADD COLUMN, tetapi langkau jika lajur sudah wujud (idempoten)."""
    col = coldef.split()[0]
    if not _column_exists(conn, table, col):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {coldef}")


@migration
def _m001_initial(conn):
    conn.executescript(
        """
        -- LEADS: pelanggan dari borang awam / dimasukkan sendiri
        CREATE TABLE IF NOT EXISTS leads (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name       TEXT NOT NULL,
            whatsapp        TEXT NOT NULL,
            email           TEXT,
            customer_type   TEXT NOT NULL DEFAULT 'tenant',   -- tenant | buyer
            pref_location   TEXT,
            property_type   TEXT,
            min_budget      INTEGER,
            max_budget      INTEGER,
            bedrooms        INTEGER,
            bathrooms       INTEGER,
            furnishing      TEXT,                              -- fully | partial | unfurnished
            movein_date     TEXT,
            remarks         TEXT,
            status          TEXT NOT NULL DEFAULT 'new',       -- new|contacted|followup|matching|closed|not_interested
            source          TEXT NOT NULL DEFAULT 'manual',    -- form | manual
            consent_pdpa    INTEGER NOT NULL DEFAULT 0,        -- 0/1
            consent_at      TEXT,
            opt_out         INTEGER NOT NULL DEFAULT 0,
            opt_out_at      TEXT,
            supabase_id     TEXT UNIQUE,                       -- untuk sync tanpa pendua
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS lead_notes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id    INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            note       TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        -- LISTINGS: hasil scrape + listing manual agent
        CREATE TABLE IF NOT EXISTS listings (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            source        TEXT NOT NULL DEFAULT 'mudah',       -- mudah | manual
            external_id   TEXT UNIQUE,                         -- id listing Mudah (elak pendua)
            title         TEXT,
            price         INTEGER,
            deal_type     TEXT,                                -- rent | sale
            negeri        TEXT,
            kawasan       TEXT,
            property_type TEXT,
            bedrooms      INTEGER,
            bathrooms     INTEGER,
            size_sqft     INTEGER,
            furnishing    TEXT,
            description   TEXT,
            url           TEXT,
            is_private    INTEGER NOT NULL DEFAULT 0,          -- disimpan sebagai listing peribadi
            scraped_at    TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS listing_photos (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
            path       TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        -- OWNER PROSPECTS: fungsi teras scraper asal (owner untuk ditelefon)
        CREATE TABLE IF NOT EXISTS owner_prospects (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id    INTEGER REFERENCES listings(id) ON DELETE SET NULL,
            external_id   TEXT UNIQUE,
            phone         TEXT,
            title         TEXT,
            price         INTEGER,
            negeri        TEXT,
            kawasan       TEXT,
            property_type TEXT,
            url           TEXT,
            status        TEXT NOT NULL DEFAULT 'belum',       -- belum|dihubungi|setuju|tolak
            notes         TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        );

        -- MATCHING: lead <-> listing
        CREATE TABLE IF NOT EXISTS matches (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id    INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
            score      INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(lead_id, listing_id)
        );

        -- KEMPEN WHATSAPP: rekod siapa terima apa (elak hantar berulang)
        CREATE TABLE IF NOT EXISTS campaign_messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id    INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            listing_id INTEGER REFERENCES listings(id) ON DELETE SET NULL,
            message    TEXT,
            sent_at    TEXT,
            status     TEXT NOT NULL DEFAULT 'queued',        -- queued | sent
            created_at TEXT NOT NULL,
            UNIQUE(lead_id, listing_id)
        );

        -- TETAPAN aplikasi (key-value)
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_leads_status   ON leads(status);
        CREATE INDEX IF NOT EXISTS idx_listings_kaw   ON listings(kawasan);
        CREATE INDEX IF NOT EXISTS idx_prospect_stat  ON owner_prospects(status);
        """
    )


@migration
def _m002_auth(conn):
    """Login: cache untuk login luar talian (7 hari) + barisan rekod login yang belum dihantar."""
    conn.executescript(
        """
        -- Pengguna yang pernah BERJAYA login dalam talian di PC ini.
        -- Password TIDAK disimpan - hanya hash PBKDF2 (untuk semak semasa tiada internet).
        CREATE TABLE IF NOT EXISTS auth_cache (
            username          TEXT PRIMARY KEY,
            user_id           TEXT NOT NULL,
            full_name         TEXT,
            role              TEXT DEFAULT 'user',
            pw_salt           TEXT NOT NULL,
            pw_hash           TEXT NOT NULL,
            last_online_login TEXT NOT NULL
        );

        -- Rekod login/logout menunggu dihantar ke Supabase (bila ada internet + token).
        CREATE TABLE IF NOT EXISTS auth_queue (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL,
            username    TEXT,
            event       TEXT NOT NULL,
            device_name TEXT,
            app_version TEXT,
            event_time  TEXT NOT NULL
        );
        """
    )


@migration
def _m003_agent_filter(conn):
    """Tapisan agen: rekod nombor yang dikesan sebagai ejen hartanah + penanda 'dah disemak'
    pada owner_prospects supaya tidak perlu cari Google berulang kali untuk nombor sama."""
    # Nombor yang telah dikesan sebagai AGEN (bukan owner). Listing berkenaan dipadam.
    # Disimpan supaya scrape akan datang terus buang nombor sama tanpa cari Google semula.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_numbers (
            norm         TEXT PRIMARY KEY,   -- nombor dinormalkan (digit sahaja)
            phone        TEXT,               -- nombor asal seperti dipaparkan
            source_title TEXT,               -- tajuk listing tempat nombor ini dijumpai
            evidence     TEXT,               -- istilah yang padan (cth. "property agent")
            detected_at  TEXT NOT NULL
        )
        """
    )
    # 0 = belum disemak agen, 1 = sudah disemak (dan BUKAN agen).
    _add_column(conn, "owner_prospects", "agent_checked INTEGER NOT NULL DEFAULT 0")


@migration
def _m004_deal_lifecycle(conn):
    """Kitaran hayat deal pada listing (Langkah 5-7): status pemasaran, tarikh viewing,
    maklumat penyewa, tarikh sewaan tamat (untuk peringatan), dan tarikh ditutup."""
    # active | viewing | rented | sold
    _add_column(conn, "listings", "market_status TEXT NOT NULL DEFAULT 'active'")
    _add_column(conn, "listings", "viewing_date TEXT")    # tarikh & masa viewing
    _add_column(conn, "listings", "tenant_name TEXT")     # bakal/penyewa
    _add_column(conn, "listings", "tenant_contact TEXT")
    _add_column(conn, "listings", "tenancy_end TEXT")     # tarikh sewaan tamat (YYYY-MM-DD)
    _add_column(conn, "listings", "closed_at TEXT")       # bila ditanda disewa/dijual
    conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_market ON listings(market_status)")


@migration
def _m005_assignment(conn):
    """Penetapan per-ejen (Fasa 3, Modul 4): simpan UUID ejen (profiles.id) yang
    ditugaskan ke owner/listing. Disegerakkan ke lajur assigned_to di cloud."""
    _add_column(conn, "owner_prospects", "assigned_to TEXT")
    _add_column(conn, "listings", "assigned_to TEXT")


@migration
def _m006_listing_contact(conn):
    """Listing: nombor WhatsApp owner (untuk listing manual / tanpa prospek) dan
    pautan pos media sosial iklan itu. Tempatan sahaja (tidak disegerak ke cloud)."""
    _add_column(conn, "listings", "owner_phone TEXT")
    _add_column(conn, "listings", "social_url TEXT")


@migration
def _m007_lead_sync(conn):
    """Lead: ejen yang ditugaskan + medan baharu borang awam, supaya status/penugasan
    lead boleh disegerak dua hala dengan cloud (telefon <-> desktop)."""
    for coldef in ("assigned_to TEXT", "agent_ref TEXT", "bangsa TEXT", "pet_allowed TEXT",
                   "marital_status TEXT", "children_count INTEGER", "occupation TEXT"):
        _add_column(conn, "leads", coldef)



@migration
def _m008_stable_keys(conn):
    """Owner name (for owners added on the phone) + a stable, globally unique key
    for every manual listing / owner ("app-<uuid>"). The old synthetic key
    "local-<id>" clashed between PCs (two PCs can both have listing #5), which
    mixed up photos and cloud rows."""
    import uuid
    _add_column(conn, "owner_prospects", "full_name TEXT")
    for table in ("listings", "owner_prospects"):
        for (rid,) in conn.execute(
                f"SELECT id FROM {table} WHERE external_id IS NULL OR TRIM(external_id)=''").fetchall():
            conn.execute(f"UPDATE {table} SET external_id=? WHERE id=?", ("app-" + uuid.uuid4().hex, rid))

@migration
def _m009_device_backup(conn):
    """Rekod tempatan untuk backup media peranti (.exe): elak muat naik berulang."""
    conn.execute("""CREATE TABLE IF NOT EXISTS device_backups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sha256 TEXT UNIQUE,
        path TEXT, size_bytes INTEGER, mtime REAL, mime TEXT,
        status TEXT NOT NULL DEFAULT 'done',   -- done | failed | skipped
        drive_id TEXT, last_error TEXT,
        backed_up_at TEXT, created_at TEXT
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS device_backups_status ON device_backups(status)")


@migration
def _m010_wa_contacted(conn):
    """"Already WhatsApp'd" marker. Stamped when the agent taps WhatsApp on an
    owner/listing; synced two-way with cloud (properties.wa_contacted_at /
    owners.wa_contacted_at) so the ✓ badge + sink-to-bottom match the phone."""
    _add_column(conn, "listings", "wa_contacted_at TEXT")
    _add_column(conn, "owner_prospects", "wa_contacted_at TEXT")


@migration
def _m011_owner_blacklist(conn):
    """Veltara v2: owners who DECLINED (pipeline REJECTED) are blacklisted by phone so
    the scraper never re-imports them. Pulled from cloud owner_blacklist on sync."""
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_blacklist (
        norm        TEXT PRIMARY KEY,   -- digit sahaja, awalan 0
        phone       TEXT,
        reason      TEXT,
        created_at  TEXT
    )""")


@migration
def _m012_listed_on(conn):
    """Date the owner posted the ad on Mudah (scraper "listed_on"), shown on
    Owner Listing cards. Must be a NEW migration: databases already at v11 never
    re-run older ones."""
    _add_column(conn, "listings", "listed_on TEXT")


def _user_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _set_user_version(conn, v):
    conn.execute(f"PRAGMA user_version = {int(v)}")


def init_db():
    """Cipta/kemas kini skema ke versi terkini. Selamat dipanggil setiap kali app dibuka."""
    with connect() as conn:
        current = _user_version(conn)
        for i, step in enumerate(MIGRATIONS, start=1):
            if current < i:
                step(conn)
                _set_user_version(conn, i)
    return db_path()


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


# ---- Fungsi tetapan ringkas ----
def get_setting(key, default=None):
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def counts():
    """Ringkasan untuk dashboard (Fasa 0: kembalikan 0 jika kosong)."""
    with connect() as conn:
        def c(sql):
            return conn.execute(sql).fetchone()[0]
        return {
            "leads": c("SELECT COUNT(*) FROM leads"),
            "leads_new": c("SELECT COUNT(*) FROM leads WHERE status='new'"),
            "listings": c("SELECT COUNT(*) FROM listings"),
            "listings_private": c("SELECT COUNT(*) FROM listings WHERE is_private=1"),
            "prospects": c("SELECT COUNT(*) FROM owner_prospects"),
            "closed": c("SELECT COUNT(*) FROM leads WHERE status='closed'"),
        }


if __name__ == "__main__":
    os.environ.setdefault("JUTAWANPRO_DEV", "1")
    path = init_db()
    print("DB sedia di:", path)
    print("Jadual:")
    with connect() as conn:
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            print("  -", r["name"])
    print("Kiraan:", counts())
