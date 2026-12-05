"""Veltara scraper on a server (GitHub Actions), no PC needed.

Runs the SAME scraper and the SAME pipeline as the desktop auto scraper
(backend/scraper_launch.run_scraper_with_db): Mudah.my -> local SQLite ->
Google Sheet -> Cloud Sync to Supabase, signed in as a normal agent account.

Settings come from environment variables (set in .github/workflows/scrape.yml
and the repo's Actions secrets):
    VELTARA_USER, VELTARA_PASSWORD      agent account the bot signs in with (secrets)
    SHEET_WEBHOOK_URL, SHEET_SECRET     Google Sheet Apps Script (secrets)
    SCRAPER_REGIONS   KL,SELANGOR,PUTRAJAYA (comma list; default KL)
    SCRAPER_DEAL      both | rent | sale     (default both)
    SCRAPER_TYPE      ALL or a property type (default ALL)
    SCRAPER_AGE       max listing age in days (default 1)
    SCRAPER_MIN_PRICE minimum price RM        (default 1000)
    SCRAPER_AREAS_KL, SCRAPER_AREAS_SELANGOR, SCRAPER_AREAS_PUTRAJAYA
                      optional ";"-separated area names from kawasan_KL_Selangor.csv
                      (column "Subdistrict / Major Area"); empty = the whole negeri
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
# Fresh data folder inside the checkout (the runner is wiped after every job).
os.environ.setdefault("LOCALAPPDATA", os.path.join(ROOT, ".data"))
sys.path.insert(0, os.path.join(ROOT, "jutawanpro"))

from backend import auth, cloud, database as db, scraper_launch as sl  # noqa: E402


class MudahBlocked(BaseException):
    """Raised to stop the run when Mudah.my keeps showing its block page."""


class TimeUp(BaseException):
    """Raised when the run's time budget is spent, so it can still sync to Supabase
    before GitHub's job timeout kills it (a killed job never syncs)."""


BLOCK_LIMIT = 3     # block pages in one run before we stop (do not keep hammering)


def be_gentle(scraper):
    """Server runs are slower and more careful than the PC: nobody is there to solve
    a CAPTCHA, so pace requests further apart and stop early if Mudah blocks us."""
    scraper.DELAY = (6.0, 12.0)            # PC: 4-9 s between listings
    scraper.REST_EVERY = 20                 # PC: long rest every 25 listings
    scraper.REST_SECONDS = (45.0, 100.0)    # PC: 30-75 s
    hits = {"n": 0}
    orig = scraper._captcha_backoff

    def guarded(page, where=""):
        hit = orig(page, where)
        if hit:
            hits["n"] += 1
            if hits["n"] >= BLOCK_LIMIT:
                scraper.log(f"!! Mudah.my menyekat {hits['n']} kali - larian dihentikan awal (cuba lagi larian seterusnya).")
                raise MudahBlocked()
        return hit
    scraper._captcha_backoff = guarded

    # Time budget: stop at the next log line once it is spent.
    budget = float(env("SCRAPER_BUDGET_MIN", "150") or 150) * 60
    deadline = time.time() + budget
    orig_log = scraper.log

    def timed_log(msg):
        orig_log(msg)
        if time.time() > deadline and not hits.get("timeup"):
            hits["timeup"] = True
            orig_log(f"!! Had masa {budget / 60:.0f} minit dicapai - berhenti dan sync ke Supabase.")
            raise TimeUp()
    scraper.log = timed_log
    return hits


def accept_terms():
    """The bot account must have accepted the current Terms of Use, or Supabase's
    terms_gate rejects every listing it syncs (HTTP 403). Accept the current version
    for the bot each run, so a new Terms version never silently stops the scraper."""
    from backend import terms
    st = terms.refresh()
    if st.get("accepted"):
        return True
    if st.get("version"):
        r = terms.accept(st["version"])
        print("Terma versi", st["version"], "diterima untuk akaun bot:", "OK" if r.get("ok") else r.get("error"))
        return bool(r.get("ok"))
    print("!! Tidak dapat semak Terma:", st.get("error"))
    return False


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def main():
    db.init_db()
    db.set_setting("telemetry_device_name", "GitHub Actions scraper")

    user, pw = env("VELTARA_USER"), os.environ.get("VELTARA_PASSWORD") or ""
    if not user or not pw:
        print("!! VELTARA_USER / VELTARA_PASSWORD secret belum diisi.")
        return 1
    r = auth.login(user, pw)
    if not r.get("ok"):
        print("!! Log masuk gagal:", r.get("error"))
        return 1
    print("Log masuk sebagai", (r.get("user") or {}).get("username"))
    accept_terms()

    regions = [x.strip().upper() for x in env("SCRAPER_REGIONS", "KL").split(",") if x.strip()]
    regions = [x for x in regions if x in sl.REGIONS] or ["KL"]
    db.set_setting(sl.AUTO_REGIONS_KEY, json.dumps(regions))
    db.set_setting(sl.LAST_SETTINGS_KEY, json.dumps({
        "ok": True, "region": regions[0], "areas": [],
        "deal": env("SCRAPER_DEAL", "both"), "property_type": env("SCRAPER_TYPE", "ALL"),
        "age": int(env("SCRAPER_AGE", "1") or 1), "min_price": int(env("SCRAPER_MIN_PRICE", "1000") or 0),
    }))
    base = json.loads(db.get_setting(sl.LAST_SETTINGS_KEY))

    # Area list per negeri (same choice as "Pilih Kawasan" on the PC).
    os.chdir(ROOT)                                   # the scraper reads its CSV from here
    scraper = __import__(sl.SCRAPER_MODULE)
    plan = []
    for reg in regions:
        want = [x.strip().lower() for x in env("SCRAPER_AREAS_" + reg).split(";") if x.strip()]
        subs = [s for d in scraper.KAWASAN.get(reg, []) for s in d["subs"]]
        areas = [s for s in subs if s["name"].lower() in want] if want else []
        missing = sorted(set(want) - {s["name"].lower() for s in areas})
        if missing:
            print(f"!! {reg}: kawasan tidak dijumpai dalam CSV: {', '.join(missing)}")
        plan.append(dict(base, region=reg, areas=areas))
        print(f"{reg}: " + (", ".join(s["name"] for s in areas) if areas else "SELURUH negeri"))
    sl.auto_plan = lambda: [dict(p) for p in plan]
    hits = be_gentle(scraper)

    # Pull first: agent numbers, blacklist and existing units, so the scraper skips
    # agents and duplicate owners exactly like it does on the PC.
    pre = cloud.sync_all_user()
    print("Sync awal:", "OK" if pre.get("ok") else pre.get("error"))
    with db.connect() as c:
        before = {r[0] for r in c.execute("SELECT external_id FROM listings WHERE external_id IS NOT NULL")}

    blocked = False
    try:
        sl.run_scraper_with_db(auto=True)
    except (MudahBlocked, TimeUp) as e:
        blocked = isinstance(e, MudahBlocked)
    # Always a final sync, and remember whether it worked: a failed sync means the
    # new listings never reached Veltara, so agents must not be told about them.
    r = cloud.sync_all_user()
    sync_error = "" if r.get("ok") else str(r.get("error") or "sync gagal")[:300]
    print("Sync akhir:", "OK" if not sync_error else sync_error)

    # Summary for the Telegram notice (counts only - no owner details).
    with db.connect() as c:
        rows = [tuple(r) for r in c.execute("SELECT external_id, negeri FROM listings WHERE external_id IS NOT NULL")]
    new = [(e, n or "") for e, n in rows if e not in before]
    by = {}
    for _e, n in new:
        k = "KL" if "kuala lumpur" in n.lower() or n.upper() == "KL" else (n.title() or "Lain-lain")
        by[k] = by.get(k, 0) + 1
    with open(os.path.join(ROOT, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"new": len(new), "by_region": by, "regions": regions,
                   "blocked": blocked, "block_pages": hits["n"],
                   "time_up": bool(hits.get("timeup")), "sync_error": sync_error}, f)
    print(f"Listing baru dalam larian ini: {len(new)} {by}")

    # Nearby hotspots (LRT/MRT, mall, hospital...) for listings that have none yet.
    # Measured against backend/hotspots.json; only the geocoder is online (1 request/s).
    try:
        from backend import cloud_user, nearby
        ctx = cloud_user._ctx()
        if ctx:
            # Only recent listings: older ones were left without a list on purpose.
            import datetime
            since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            nearby.fill_missing(*ctx, limit=int(env("NEARBY_LIMIT", "300") or 300), budget_s=900, since=since)
    except Exception as e:
        print("Tempat berhampiran gagal:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
