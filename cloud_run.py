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

ROOT = os.path.dirname(os.path.abspath(__file__))
# Fresh data folder inside the checkout (the runner is wiped after every job).
os.environ.setdefault("LOCALAPPDATA", os.path.join(ROOT, ".data"))
sys.path.insert(0, os.path.join(ROOT, "jutawanpro"))

from backend import auth, cloud, database as db, scraper_launch as sl  # noqa: E402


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

    # Pull first: agent numbers, blacklist and existing units, so the scraper skips
    # agents and duplicate owners exactly like it does on the PC.
    pre = cloud.sync_all_user()
    print("Sync awal:", "OK" if pre.get("ok") else pre)

    sl.run_scraper_with_db(auto=True)

    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM listings WHERE scraped_at >= datetime('now','-1 day')").fetchone()[0]
    print(f"Listing di-scrape dalam larian ini: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
