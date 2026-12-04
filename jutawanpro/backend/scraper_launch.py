"""
Jutawanpro - pelancar scraper yang berfungsi dalam mod pembangunan DAN dalam .exe.
Mengimport scraper SEDIA ADA tanpa mengubahnya, dan monkeypatch push_to_sheet
supaya setiap rekod disimpan ke database SQLite (Google Sheet kekal backup).
"""
import os
import sys
import shutil

CSV_NAME = "kawasan_KL_Selangor.csv"
SCRAPER_MODULE = "RentalOwnerFinder_Scraper_KL_Selangor"


def _is_frozen():
    return getattr(sys, "frozen", False)


def _bundled(name):
    base = getattr(sys, "_MEIPASS", None)
    return os.path.join(base, name) if base else None


def _prepare_workdir_and_import():
    """Pulangkan modul scraper yang sudah diimport, dengan CWD betul (ada CSV)."""
    if _is_frozen():
        from backend import database
        workdir = os.path.join(database.data_dir(), "scraper")
        os.makedirs(workdir, exist_ok=True)
        # Salin CSV yang dibungkus ke folder kerja SETIAP kali, supaya senarai
        # kawasan terkini (dalam .exe) sentiasa digunakan — bukan salinan lama.
        dst = os.path.join(workdir, CSV_NAME)
        src = _bundled(CSV_NAME)
        if src and os.path.exists(src):
            shutil.copy(src, dst)
        os.chdir(workdir)
        module = __import__(SCRAPER_MODULE)
    else:
        jut = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # jutawanpro
        parent = os.path.dirname(jut)                                      # RentalOwnerFinder
        os.chdir(parent)
        for p in (parent, jut):
            if p not in sys.path:
                sys.path.insert(0, p)
        module = __import__(SCRAPER_MODULE)
    return module


LAST_SETTINGS_KEY = "scraper_last_settings"
AUTO_REGIONS_KEY = "scraper_auto_regions"
REGIONS = ("KL", "SELANGOR", "PUTRAJAYA")
PURGE_DAYS = 14
AUTO_DEFAULTS = {"areas": [], "deal": "both", "property_type": "ALL", "age": 1, "min_price": 1000}


def _inject_sheet_config(module):
    """The scraper only reads the Sheet webhook from env vars or a baked_config.py
    file next to it, which does not exist inside the installed .exe. Fill it from
    the app's own config (.env in the data folder, then the installer's baked values)."""
    url = getattr(module, "SHEET_WEBHOOK_URL", "") or ""
    sec = getattr(module, "SHEET_SECRET", "") or ""
    if url and sec:
        return
    try:
        from backend import env_config
        url = url or env_config.get("SHEET_WEBHOOK_URL", default="")
        sec = sec or env_config.get("SHEET_SECRET", default="")
    except Exception:
        pass
    if not (url and sec):
        try:
            from backend import baked_config
            b = getattr(baked_config, "BAKED", {}) or {}
            url = url or (b.get("sheet_webhook_url") or "")
            sec = sec or (b.get("sheet_secret") or "")
        except Exception:
            pass
    module.SHEET_WEBHOOK_URL = (url or "").strip()
    module.SHEET_SECRET = (sec or "").strip()


def auto_regions():
    """Negeri chosen for the auto scraper (list), or [] to reuse the last manual run."""
    import json
    from backend import database as db
    try:
        v = json.loads(db.get_setting(AUTO_REGIONS_KEY, "") or "[]")
    except Exception:
        v = []
    return [r for r in REGIONS if r in (v or [])]


def auto_plan():
    """Settings for each auto run: one per chosen negeri (whole negeri, filters from
    the last manual run or defaults), else the last manual run as it was."""
    import json
    from backend import database as db
    try:
        last = json.loads(db.get_setting(LAST_SETTINGS_KEY, "") or "null")
    except Exception:
        last = None
    regions = auto_regions()
    if not regions:
        return [last] if last else []
    base = dict(AUTO_DEFAULTS)
    if last:
        for k in ("deal", "property_type", "age", "min_price"):
            if last.get(k) not in (None, ""):
                base[k] = last[k]
    return [dict(base, ok=True, region=r, areas=[]) for r in regions]


def _use_saved_settings(module, auto):
    """Manual run: remember the settings the agent picked (for auto-run).
    Auto run (--auto): reuse those settings without the dialog and log the end
    popups instead of blocking on them."""
    import json
    from backend import database as db
    orig_choose = module.choose_settings
    if not auto:
        def choose_and_save():
            st = orig_choose()
            if st:
                try:
                    db.set_setting(LAST_SETTINGS_KEY, json.dumps(st, ensure_ascii=False))
                except Exception:
                    pass
            return st
        module.choose_settings = choose_and_save
        return

    plan = auto_plan()
    queue = list(plan)

    def saved():
        if not queue:
            return None
        st = queue.pop(0)
        try:
            module.log(f"Auto scraper: negeri {st.get('region')} ({len(plan) - len(queue)}/{len(plan)})")
        except Exception:
            pass
        return st
    module.choose_settings = saved
    if not plan:
        try:
            module.log("Auto scraper: tiada negeri dipilih dan tiada tetapan manual - pilih negeri di halaman Scraper.")
        except Exception:
            pass

    def quiet_popup(title, msg):
        try:
            module.log(f"[{title}] {msg}")
        except Exception:
            pass
    module.popup = quiet_popup


def _purge_sheet(module):
    """Ask the Google Sheet (Apps Script v3) to drop untouched rows older than
    14 days, like Owner Listing. Older script versions ignore it. Best-effort."""
    try:
        if getattr(module, "SHEET_WEBHOOK_URL", "") and getattr(module, "SHEET_SECRET", ""):
            r = module._post_sheet({"secret": module.SHEET_SECRET, "purge_older_than": PURGE_DAYS})
            if isinstance(r, dict) and "deleted" in r:
                module.log(f"   Google Sheet: {r.get('deleted')} baris lebih {PURGE_DAYS} hari dipadam")
    except Exception as e:
        try:
            module.log(f"   Google Sheet purge dilangkau: {e}")
        except Exception:
            pass


def run_scraper_with_db(auto=None):
    if auto is None:
        auto = "--auto" in sys.argv
    module = _prepare_workdir_and_import()
    from backend import database, repo
    database.init_db()
    _inject_sheet_config(module)
    _use_saved_settings(module, auto)
    _purge_sheet(module)

    orig_push = module.push_to_sheet

    def push_to_db_then_sheet(rows):
        to_sheet = []
        saved = 0
        for r in rows:
            try:
                result = repo.upsert_from_scraper(r)
                if result is not None:
                    to_sheet.append(r)
                    saved += 1
                else:
                    # Langkau: agen (is_known_agent) atau nombor pendua (_phone_taken)
                    try:
                        module.log(f"   ⏭  Langkau (agen/pendua): {r.get('id')}")
                    except Exception:
                        pass
            except Exception as e:
                # Google Sheet is the backup: still send the row so nothing is lost.
                to_sheet.append(r)
                try:
                    module.log(f"   !! Simpan DB gagal untuk {r.get('id')}: {e} (tetap dihantar ke Google Sheet)")
                except Exception:
                    pass
        if saved:
            try:
                module.log(f"   DB tempatan: {saved} rekod disimpan/dikemas kini")
            except Exception:
                pass
        if to_sheet:
            try:
                return orig_push(to_sheet)
            except Exception:
                return True
        return True

    module.push_to_sheet = push_to_db_then_sheet
    # Auto run with several negeri: one full scrape per negeri, one after another.
    runs = max(1, len(auto_plan())) if auto else 1
    for _ in range(runs):
        module.main()

    # Selepas scrape selesai, terus Cloud Sync ke Supabase supaya listing masuk ke
    # apps (PWA/mobile) tanpa perlu klik manual. Best-effort: kalau sesi agent tak
    # tersedia dalam proses berasingan ini, ia gagal senyap & pengguna klik Cloud Sync.
    try:
        from backend import cloud, auth
        try:
            module.log("   Menyegerak ke Supabase (Cloud Sync automatik)...")
        except Exception:
            pass
        r = cloud.sync_all() if auth.is_admin_pc() else cloud.sync_all_user()
        try:
            if (r or {}).get("ok"):
                module.log(f"   Cloud Sync OK - dihantar: {(r or {}).get('pushed', {})}")
            else:
                module.log(f"   Cloud Sync: {r}  (kalau gagal, buka app & klik Cloud Sync)")
        except Exception:
            pass
    except Exception as e:
        try:
            module.log(f"   !! Cloud Sync automatik gagal: {e} - buka app & klik Cloud Sync")
        except Exception:
            pass
