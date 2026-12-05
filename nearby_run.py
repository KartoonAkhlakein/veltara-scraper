"""Fill the nearby-hotspot list (LRT/MRT, mall, hospital...) for listings, without
scraping Mudah. Run from the Actions tab ("Nearby hotspots" workflow).

    NEARBY_SINCE   YYYY-MM-DD, Malaysia time (default: today) - only listings entered from then
    NEARBY_LIMIT   max listings this run (default 500)

Signs in as the same agent account as the scraper, so it fills the listings that
account can see (Owner Listing). Prints counts only, never listing details.
"""
import datetime
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("LOCALAPPDATA", os.path.join(ROOT, ".data"))
sys.path.insert(0, os.path.join(ROOT, "jutawanpro"))

from backend import auth, cloud_user, database as db, nearby  # noqa: E402

MYT = datetime.timezone(datetime.timedelta(hours=8))


def main():
    db.init_db()
    user, pw = (os.environ.get("VELTARA_USER") or "").strip(), os.environ.get("VELTARA_PASSWORD") or ""
    if not user or not pw:
        print("!! VELTARA_USER / VELTARA_PASSWORD secret belum diisi.")
        return 1
    r = auth.login(user, pw)
    if not r.get("ok"):
        print("!! Log masuk gagal:", r.get("error"))
        return 1
    sys.path.insert(0, ROOT)
    from cloud_run import accept_terms
    accept_terms()
    day = (os.environ.get("NEARBY_SINCE") or "").strip() or datetime.datetime.now(MYT).strftime("%Y-%m-%d")
    since = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=MYT).astimezone(datetime.timezone.utc)
    print("Isi tempat berhampiran untuk listing sejak", day, "(waktu Malaysia)")
    ctx = cloud_user._ctx()
    if not ctx:
        print("!! Tiada sesi.")
        return 1
    # Counts and dates only (public log): what this account can see.
    import json, urllib.request
    url, anon, tok = ctx
    req = urllib.request.Request(url + "/rest/v1/properties?select=entered_at,nearby_at,pipeline_status&order=entered_at.desc&limit=5",
                                 headers={"apikey": anon, "Authorization": "Bearer " + tok})
    try:
        rows = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
        print("Listing terbaru yang akaun ini nampak:", [(r.get("entered_at"), r.get("pipeline_status"), bool(r.get("nearby_at"))) for r in rows])
    except Exception as e:
        print("Semakan gagal:", str(e)[:200])
    nearby.fill_missing(*ctx, limit=int(os.environ.get("NEARBY_LIMIT") or 500), budget_s=1500,
                        since=since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
