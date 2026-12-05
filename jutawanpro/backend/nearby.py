"""Nearby hotspots for a listing: nearest LRT/MRT/KTM/Monorail stations, malls,
hospitals, universities, schools and highways, with straight-line distance in km.

Source: OpenStreetMap. Nominatim finds the unit from its title/address/area (the
only network call; only those fields are sent, never owner details). The places
come from backend/hotspots.json, downloaded once by tools/build_hotspots.py.

Run by the cloud scraper after each scrape (fill_missing), so every listing in
Owner Listing gets its list once; the app shows it and the AI copies it.
    python -m backend.nearby [limit]     (fills with the signed-in session)
"""
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UA = "Veltara-property-ads/1.0 (+https://veltarapro.vercel.app)"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
# Public Overpass instances, tried in turn: one may refuse (406), time out or be broken.
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
# (key, emoji, Overpass filter, how many, max km)
KINDS = [
    ("rail", "🚆", 'nwr["railway"~"^(station|halt)$"]', 3, 5),
    ("mall", "🛍️", 'nwr["shop"="mall"]', 3, 6),
    ("hospital", "🏥", 'nwr["amenity"="hospital"]', 2, 8),
    ("uni", "🎓", 'nwr["amenity"~"^(university|college)$"]', 2, 8),
    ("school", "🏫", 'nwr["amenity"="school"]', 2, 3),
]
# Words in Mudah titles that only confuse the geocoder.
_NOISE = re.compile(
    r"\b(for|rent|rental|sale|sewa|disewa|dijual|jual|unit|room|bilik|fully|partial(ly)?|full|"
    r"furnish(ed)?|unfurnish(ed)?|basic|cheap|murah|nice|new|renovated|corner|lot|intermediate|"
    r"freehold|leasehold|near|dekat|walking|distance|move|in|ready|available|tenant|tenants?|"
    r"\d+\s*(r|b|bed(room)?s?|bilik|sqft|sf)|rm\s*[\d,.]+k?)\b", re.I)

_last_nominatim = [0.0]
_geo_cache = {}
_near_cache = {}


def _http(url, data=None, timeout=25):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def km(a, b, c, d):
    r = math.pi / 180
    x = math.sin((c - a) * r / 2)
    y = math.sin((d - b) * r / 2)
    return 2 * 6371 * math.asin(math.sqrt(x * x + math.cos(a * r) * math.cos(c * r) * y * y))


def _clean(s):
    s = re.sub(r"[^\w\s,.'/-]", " ", str(s or ""), flags=re.U)
    return re.sub(r"\s+", " ", s).strip(" ,.-")


def geocode(title="", address="", kawasan="", negeri=""):
    """(lat, lon, precise) or None. precise=False when only the area was found."""
    name = _clean(_NOISE.sub(" ", str(title or "")))
    tries = [
        ([address, kawasan, negeri], True),
        ([name, kawasan, negeri], True),
        ([kawasan, negeri], False),
    ]
    seen = set()
    for parts, precise in tries:
        q = ", ".join(p for p in (_clean(x) for x in parts) if p)
        if not q or q in seen or (precise and not _clean(parts[0])):
            continue
        seen.add(q)
        if q in _geo_cache:
            hit = _geo_cache[q]
        else:
            wait = 1.1 - (time.time() - _last_nominatim[0])   # Nominatim: max 1 request/second
            if wait > 0:
                time.sleep(wait)
            _last_nominatim[0] = time.time()
            try:
                j = json.loads(_http(NOMINATIM + "?" + urllib.parse.urlencode(
                    {"format": "jsonv2", "limit": 1, "countrycodes": "my", "q": q}), timeout=15))
            except Exception:
                j = []
            hit = (float(j[0]["lat"]), float(j[0]["lon"])) if j else None
            _geo_cache[q] = hit
        if hit:
            return hit[0], hit[1], precise
    return None


_host_fails = {}   # host -> failures this run (used by tools/build_hotspots.py)
_HOT = {"data": None}


def _rail_name(t, name):
    """'Bangsar' + LRT network tags -> 'LRT Bangsar' (so the ad says which line)."""
    blob = " ".join(str(t.get(k) or "") for k in ("network", "operator", "station", "name"))
    kind = ("Monorail" if re.search(r"monorail", blob, re.I) else
            "MRT" if re.search(r"\bMRT\b|\bsubway\b", blob) else
            "LRT" if re.search(r"\bLRT\b|light_rail", blob, re.I) else
            "KTM" if re.search(r"KTM|Komuter|ETS", blob, re.I) else "")
    if kind and not re.search(r"\b" + kind + r"\b", name, re.I):
        name = kind + " " + name
    return name


def _short(name):
    """'Asia Pacific University ... (APU) - Faculty of Business' -> 'Asia Pacific University ... (APU)'."""
    name = re.split(r"\s+[-–|]\s+", name)[0].strip()
    return name if len(name) <= 48 else name[:46].rstrip() + "…"


# Mis-tagged clinics in the hospital list.
_NOT_HOSPITAL = re.compile(r"\b(clinic|klinik|dental|pergigian|poliklinik|dispensary)\b", re.I)


HOTSPOTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hotspots.json")


def _hotspots():
    """backend/hotspots.json (tools/build_hotspots.py): every hotspot in KL, Selangor and
    Putrajaya, downloaded once, so each listing is measured locally with no map server."""
    if _HOT["data"] is None:
        try:
            with open(HOTSPOTS, encoding="utf-8") as f:
                _HOT["data"] = json.load(f).get("kinds") or {}
        except (OSError, ValueError):
            _HOT["data"] = {}
    return _HOT["data"]


def places(lat, lon):
    """Lines like '🚆 LRT Bangsar · 0.8 km', nearest first within each kind.
    None when the hotspot file is missing."""
    key = (round(lat, 3), round(lon, 3))
    if key in _near_cache:
        return _near_cache[key]
    hot = _hotspots()
    if not hot:
        return None
    out = []
    for kind, emoji, _flt, n, max_km in KINDS:
        best = {}
        # Cheap box first (1 degree ~ 111 km), exact distance only for points inside it.
        box = max_km / 111.0 * 1.1
        for name, la, lo in hot.get(kind) or []:
            if abs(la - lat) > box or abs(lo - lon) > box * 1.01:
                continue
            if kind == "hospital" and _NOT_HOSPITAL.search(name):
                continue
            name = _short(name)
            d = km(lat, lon, la, lo)
            k = name.lower()
            if d <= max_km and (k not in best or d < best[k][1]):
                best[k] = (name, d)     # same name twice (entrances, highway points): nearest
        for name, d in sorted(best.values(), key=lambda x: x[1])[:n]:
            out.append(f"{emoji} {name} · {d:.1f} km")
    _near_cache[key] = out
    return out


def for_listing(p):
    """Text for properties.nearby, '' when nothing found, None when the map was unreachable."""
    at = geocode(p.get("title"), p.get("address"), p.get("kawasan"), p.get("negeri"))
    if not at:
        return ""
    lines = places(at[0], at[1])
    if lines is None:
        return None
    if lines and not at[2]:
        lines = ["≈ " + _clean(p.get("kawasan") or "")] + lines   # measured from the area centre
    return "\n".join(lines)


def fill_missing(url, anon, token, limit=150, budget_s=900, log=print, since=None):
    """Fill properties.nearby for rows that have none yet (newest first).
    since: ISO time; only listings entered from then on (e.g. today only)."""
    h = {"apikey": anon, "Authorization": "Bearer " + token, "Content-Type": "application/json"}
    q = urllib.parse.urlencode({"select": "id,title,address,kawasan,negeri", "nearby_at": "is.null",
                                "order": "entered_at.desc.nullslast", "limit": str(limit)})
    if since:
        q += "&entered_at=gte." + urllib.parse.quote(since)
    try:
        req = urllib.request.Request(f"{url}/rest/v1/properties?{q}", headers=h)
        with urllib.request.urlopen(req, timeout=60) as r:
            rows = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")
        if "nearby" in msg:
            log("Tempat berhampiran: jalankan supabase/veltara_v12.sql dahulu.")
        else:
            log(f"Tempat berhampiran: gagal baca listing (HTTP {e.code}).")
        return 0
    end, done, fails = time.time() + budget_s, 0, 0
    for p in rows:
        if time.time() > end:
            log("Tempat berhampiran: had masa dicapai, sambung larian seterusnya.")
            break
        text = for_listing(p)
        if text is None:
            fails += 1
            if fails >= 3:
                log("Tempat berhampiran: pelayan peta tidak menjawab, cuba larian seterusnya.")
                break
            continue
        body = json.dumps({"nearby": text or None,
                           "nearby_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}).encode()
        try:
            req = urllib.request.Request(f"{url}/rest/v1/properties?id=eq.{urllib.parse.quote(str(p['id']))}",
                                         data=body, method="PATCH", headers=dict(h, Prefer="return=minimal"))
            urllib.request.urlopen(req, timeout=30).read()
            done += 1
        except Exception as e:
            log(f"Tempat berhampiran: gagal simpan satu listing ({e}).")
    log(f"Tempat berhampiran: {done} listing dikemas kini (daripada {len(rows)} yang belum ada).")
    return done


if __name__ == "__main__":
    from backend import cloud_user
    ctx = cloud_user._ctx()
    if not ctx:
        sys.exit("Log masuk ke app dahulu.")
    fill_missing(*ctx, limit=int(sys.argv[1]) if len(sys.argv) > 1 else 150)
