"""
RentalOwnerFinder - versi baru: KL + SELANGOR + PUTRAJAYA, terus ke Google Sheets.
Tiada CSV listing; ID pendua disemak terus daripada Google Sheets.
Jika Chromium tertutup/crash, scraper cuba membuka semula browser sehingga 3 kali.

Setup (sekali): pip install playwright  &&  playwright install chromium
Run: F5 dalam Spyder (script buka tetingkap sendiri). Log penuh disimpan dalam scraper_log.txt.
"""
import json
import urllib.request
from urllib.parse import quote_plus
import os
import random
import re
import time
from collections import Counter
from datetime import timedelta, datetime, date

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError

# ====================== CONFIG ======================
LOG_FILE = "scraper_log.txt"

MAX_AGE_DAYS = 1
MIN_PRICE = 1000
MAX_PAGES_PER_AREA = 5
STOP_AFTER_OLD = 8
DELAY = (4.0, 9.0)  # Cooldown antara listing (perlahan & rawak = lebih selamat dari ban)
INCLUDE_RENT = True
INCLUDE_SALE = True
ONLY_AREAS = []
SELECTED_REGION = "KL"
SELECTED_PROPERTY_TYPES = ["ALL"]
CUSTOM_URLS = []
AREA_OPTIONS = {
 "KL": ["Wangsa Maju", "Ampang", "Setapak", "Cheras", "Bukit Jalil", "Kepong", "Mont Kiara", "Segambut", "Titiwangsa", "KLCC", "Bangsar", "Sentul", "Sri Petaling", "Sungai Besi", "Old Klang Road", "Desa ParkCity", "Setiawangsa", "Keramat", "Brickfields", "KL Sentral",
        "Taman Melawati", "Desa Pandan"],
 "SELANGOR": ["Kajang", "Bangi", "Semenyih", "Ampang", "Shah Alam", "Petaling Jaya", "Puchong", "Cyberjaya", "Cheras", "Seri Kembangan", "Rawang", "Klang", "Subang Jaya", "USJ", "Damansara", "Selayang", "Gombak", "Kota Damansara", "Bandar Baru Bangi", "Balakong", "Sepang", "Putra Heights", "Kuala Selangor", "Banting", "Sungai Buloh",
              "Hulu Langat", "Bandar Saujana Putra", "Pandan Indah", "Pandan Jaya", "Pandan Perdana"],
 "PUTRAJAYA": [f"Presint {i}" for i in range(1, 21)]
}
MAX_PAGES_FALLBACK = 8
KEYWORDS_PER_SUB = 3     # berapa nama dicari untuk subregion yang tiada halaman sendiri
SLUG_CACHE_FILE = "kawasan_slug_cache.json"   # ingat kawasan yang tiada halaman sendiri di Mudah
MAX_SLUGS_PER_SUB = 4
PROPERTY_CATEGORY_PATHS = {"ALL": ["properties"], "LAND": ["land"], "HOME": ["apartment-condominium", "houses"], "SHOP": ["commercial-properties", "shop-lot"], "OFFICE": ["commercial-properties"], "INDUSTRIAL": ["commercial-properties"], "ROOM": ["rooms"]}

# Secrets: read from env vars (production) OR from baked_config.py (installed exe)
import os
SHEET_WEBHOOK_URL = os.environ.get("SHEET_WEBHOOK_URL", "")
SHEET_SECRET = os.environ.get("SHEET_SECRET", "")

# Fallback: read from baked_config.py (when running in installed .exe)
if not SHEET_WEBHOOK_URL or not SHEET_SECRET:
    try:
        # Try to import baked_config (only available in installed version)
        baked_path = os.path.join(os.path.dirname(__file__), "backend", "baked_config.py")
        if os.path.exists(baked_path):
            import sys
            sys.path.insert(0, os.path.dirname(baked_path))
            import importlib.util
            spec = importlib.util.spec_from_file_location("baked_config", baked_path)
            baked = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(baked)
            BAKED = getattr(baked, "BAKED", {}) or {}
            SHEET_WEBHOOK_URL = SHEET_WEBHOOK_URL or BAKED.get("sheet_webhook_url", "")
            SHEET_SECRET = SHEET_SECRET or BAKED.get("sheet_secret", "")
    except Exception:
        pass

# Validasi awal
if not SHEET_WEBHOOK_URL or not SHEET_SECRET:
    print("AMARAN: SHEET_WEBHOOK_URL atau SHEET_SECRET tidak diset.")
    print("Set environment variables: setx SHEET_WEBHOOK_URL ... & setx SHEET_SECRET ...")
    print("Atau pastikan data/.env wujud dengan kegunaan yang betul.")

# ====================================================

ROOM_URL_HINTS = ["room-for-rent", "bilik-sewa"]
ROOM_TITLE_RE = re.compile(
    r"(bilik\s*(sewa|untuk\s*disewa|master|medium|small|single|besar|kecil|tengah)|sewa\s*bilik|"
    r"\b(master|medium|small|single|big|middle|mid|female|male|couple|share|sharing|queen|king)\s*room\b|"
    r"\broom\s*(for|to\s*let|rent|rental|available|@|at|in|near|sewa)\b|^\s*room\b|\broom\s*$|"
    r"roommate|co-?living|homestay|bed\s*space|bedspace|hostel)",
    re.I,
)
ROOM_BODY_RE = re.compile(r"(room\s*for\s*rent|room\s*rental|bilik\s*sewa|sewa\s*bilik|bed\s*space)", re.I)
PHONE_BUTTON_RE = re.compile(r"(show\s*phone|view\s*phone|show\s*number|tunjuk|reveal|call|telefon|phone)", re.I)
PHONE_RE = re.compile(r"(?<![\d*])(?:(?:\+?60|0)1\d[-\s]?\d{3,4}[-\s]?\d{4}|(?:\+?60|0)[3-9][-\s]?\d{7,8})(?![\d*])")
MASKED_RE = re.compile(r"0\d{1,2}[\d\s-]{3,8}\*{2,}")
LISTING_HREF_RE = re.compile(r"-\d{6,}\.htm")
AGENT_RE = re.compile(r"listed[^\n]{0,40}by\s*(company|agent|agency|dealer)", re.I)

PROPERTY_TYPES = [
    ("Apartment/Condo", r"apartment|condo|condominium|residensi|residence|service[d]? residence|flat|pangsapuri|studio|soho"),
    ("Townhouse", r"townhouse|town house"),
    ("Semi-D", r"semi[- ]?d(etached)?"),
    ("Bungalow", r"bungalow|banglo"),
    ("Terrace/Link", r"terrace|teres|link house|cluster|double storey|single storey|2[- ]?storey|1[- ]?storey"),
    ("Kedai/Komersial", r"shop|kedai|office|pejabat|warehouse|gudang|factory|kilang|commercial"),
    ("Tanah", r"\bland\b|tanah"),
]

FIELDS = ["id", "posted", "negeri", "kawasan", "title", "price", "property_type",
          "type", "phone", "url", "status", "notes"]

_reasons = Counter()

# Chromium tidak akan dibuka semula secara automatik jika pengguna menutupnya.
_PLAYWRIGHT = None
_CTX = None
_PAGE = None


def log(msg):
    print(msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%H:%M:%S} {msg}\n")
    except Exception:
        pass


def popup(title, msg):
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        messagebox.showinfo(title, msg, parent=root)
        root.destroy()
    except Exception:
        input(f"{msg}\nTekan Enter... ")


def listing_id(url):
    m = re.search(r"-(\d{6,})\.htm", url)
    return m.group(1) if m else url


def parse_price(text):
    m = re.search(r"RM\s?([\d,]+)", text)
    return int(m.group(1).replace(",", "")) if m else 0


MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "mei": 5, "jun": 6, "jul": 7,
          "aug": 8, "ogos": 8, "sep": 9, "oct": 10, "okt": 10, "nov": 11, "dec": 12, "dis": 12}
_MON = r"(jan|feb|mar|apr|may|mei|jun|jul|aug|ogos|sep|oct|okt|nov|dec|dis)[a-z]*"


def _age_from(seg):
    seg = seg.lower()
    if re.search(r"today|just now|hari ini|\d+\s*(min|hour|hr|jam|minit)|\ban?\s+(minute|hour)s?\s+ago", seg):
        return 0
    if re.search(r"yesterday|semalam", seg):
        return 1
    d = re.search(r"(\d+)\s*(day|hari)", seg)
    if d:
        return int(d.group(1))
    # "1 week ago" / "a week ago" / "3 weeks ago" / "2 months ago" / "1 year ago"
    # Mesti diikuti "ago"/"lalu" supaya "2 months deposit" dalam tajuk tidak dikira.
    w = re.search(r"\b(\d+|an?|one|se)\s*(week|minggu|month|bulan|year|tahun)s?\s+(?:ago|(?:yang\s+)?lalu)", seg)
    if w:
        n = int(w.group(1)) if w.group(1).isdigit() else 1
        unit = w.group(2)
        days = 7 if unit in ("week", "minggu") else 30 if unit in ("month", "bulan") else 365
        return n * days
    dt = re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", seg)
    if dt:
        try:
            return (date.today() - date(int(dt.group(3)), int(dt.group(2)), int(dt.group(1)))).days
        except ValueError:
            pass
    dm = re.search(r"(\d{1,2})\s+" + _MON + r"(?:\s+(\d{4}))?", seg)
    if dm:
        try:
            yr = int(dm.group(3)) if dm.group(3) else date.today().year
            posted = date(yr, MONTHS[dm.group(2)], int(dm.group(1)))
            if posted > date.today():
                posted = date(posted.year - 1, posted.month, posted.day)
            return (date.today() - posted).days
        except (ValueError, KeyError):
            pass
    return None


def parse_age(body):
    """Return (umur_hari, label). umur_hari None kalau tak jumpa."""
    head = body[:6000]
    m = re.search(r"(?:listed|posted|disiarkan|dikemaskini)\s*(?:on|pada)?[:,\s]*([^\n]{0,40})", head, re.I)
    if m:
        age = _age_from(m.group(1))
        if age is not None:
            label = re.split(r"\s*by\s*(?:private|company|agent|agency|dealer)", m.group(1), flags=re.I)[0]
            return age, label.strip(" ,")[:30]
    # fallback: "Today, 10:32" / "Yesterday, 15:20" / "30 Sep, 09:00" di mana-mana
    m = re.search(r"\b(today|yesterday|hari ini|semalam)\s*,?\s*\d{1,2}:\d{2}", head, re.I)
    if m:
        return _age_from(m.group(1)), m.group(0)[:30]
    m = re.search(r"\b\d{1,2}\s+" + _MON + r"(?:\s+\d{4})?\s*,\s*\d{1,2}:\d{2}", head, re.I)
    if m:
        return _age_from(m.group(0)), m.group(0)[:30]
    return None, ""


def detect_property_type(title, body):
    m = re.search(r"property type\s*[:\n]+\s*([^\n]{2,40})", body, re.I)
    if m:
        return m.group(1).strip()
    for name, pat in PROPERTY_TYPES:
        if re.search(pat, title, re.I):
            return name
    for name, pat in PROPERTY_TYPES:
        if re.search(pat, body[:2500], re.I):
            return name
    return ""



# ====================== KAWASAN (dari CSV) ======================
import csv

KAWASAN_CSV = "kawasan_KL_Selangor.csv"
_GENERIC_TAIL = re.compile(
    r"\s+(town|area|precinct|enclave|periphery|beach area|local townships|"
    r"villages and agricultural areas|paddy farming zones|foothills|border)$", re.I)
_SKIP_TERM = re.compile(
    r"^(section|seksyen|zone|sector|ss|usj|bu|site|flagship|phase|fasa|kg\.?)\b|^\d|^[A-Z]$|"
    r"^(city centre|town|kl side|selangor side|kl)$", re.I)
_AMBIGUOUS = {"petaling", "batu", "bandar", "labu", "rasa", "meru", "api-api"}


def _split_top(text, seps=(",",)):
    """Split on commas that are not inside brackets."""
    out, depth, cur = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        if ch in seps and depth == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    out.append(cur)
    return [x.strip() for x in out if x.strip()]


def _clean(term):
    t = re.sub(r"\s+", " ", term).strip(" .")
    for _ in range(2):
        t = _GENERIC_TAIL.sub("", t).strip()
    t = re.sub(r"^(Dato'|Datuk)\s+", "", t)
    t = re.sub(r"\s+(seksyen|section)\s+\S+$", "", t, flags=re.I)   # "Shah Alam Seksyen U1" -> "Shah Alam"
    return t


def _terms_from(item, allow_inner=True):
    """'Puchong (Bandar Puteri, Puchong Utama)' -> ['Puchong', 'Bandar Puteri', 'Puchong Utama']"""
    terms = []
    m = re.match(r"^(.*?)\s*\((.*)\)\s*(.*)$", item)
    if m:
        main, inner = (m.group(1) + " " + m.group(3)).strip(), m.group(2)
    else:
        main, inner = item, ""
    for part in re.split(r"\s+/\s+|\s+&\s+", main):
        terms.append(_clean(part))
    if allow_inner and inner:
        for part in _split_top(inner):
            part = _clean(part)
            if len(part.split()) >= 2:   # skip one-word project names like "Horizon"
                terms.append(part)
    out = []
    for t in terms:
        if t.lower().startswith("bandar baru "):     # "Bandar Baru Bangi" -> also "Bangi"
            out.append(t[len("Bandar Baru "):])
        out.append(t)
    return [t for t in out if t and len(t) >= 3 and not _SKIP_TERM.search(t)
            and t.lower() not in _AMBIGUOUS]


def load_kawasan(path=KAWASAN_CSV):
    """{'KL': [{'district', 'subs': [{'name','hint','terms','slug'}]}], 'SELANGOR': [...], 'PUTRAJAYA': [...]}"""
    data = {"KL": [], "SELANGOR": [], "PUTRAJAYA": []}
    if not os.path.exists(path):
        return data
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    for row in rows[1:]:
        if len(row) < 4 or not row[2].strip():
            continue
        state, district, sub, hoods = (x.strip() for x in row[:4])
        st = state.lower()
        region = ("KL" if "kuala lumpur" in st else "SELANGOR" if "selangor" in st
                  else "PUTRAJAYA" if "putrajaya" in st else None)
        if not region:
            continue
        is_mukim = sub.lower().startswith("mukim ")
        sub_core = sub[6:] if is_mukim else sub
        sub_terms = []
        for piece in _split_top(sub_core):
            sub_terms += _terms_from(piece, allow_inner=True)
        hood_terms = []
        for piece in _split_top(hoods):
            hood_terms += _terms_from(piece)
        terms = list(dict.fromkeys(sub_terms + hood_terms))
        slug_term = sub_terms[0] if sub_terms else ""
        districts = data[region]
        d = next((x for x in districts if x["district"] == district), None)
        if not d:
            d = {"district": district, "subs": []}
            districts.append(d)
        display = sub_core.strip()          # "Mukim Kajang" -> "Kajang"
        d["subs"].append({"district": district, "name": display, "hint": hoods,
                          "terms": terms, "slug": slug_term})
    return data


def _fallback_kawasan():
    """Kalau CSV tiada, guna senarai ringkas AREA_OPTIONS (satu kawasan = satu subregion)."""
    data = {}
    for region, names in AREA_OPTIONS.items():
        data[region] = [{"district": "Kawasan", "subs": [
            {"district": "Kawasan", "name": n, "hint": "", "terms": [n], "slug": n} for n in names]}]
    return data


KAWASAN = load_kawasan() or {}
if not any(KAWASAN.get(r) for r in ("KL", "SELANGOR", "PUTRAJAYA")):
    KAWASAN = _fallback_kawasan()

_SLUG_SKIP = re.compile(r"^(taman|jalan|kampung|kg|lorong|flat|plaza|pekan|kem|endah|lake|pinggiran|"
                        r"connaught|solaris|faber|happy|robson|mentari|dataran|suasana|queensville)\b", re.I)


def slug_candidates(sub):
    """Nama yang mungkin ada halaman sendiri di Mudah (cth. selangor-kajang)."""
    out = []
    if sub.get("slug"):
        out.append(sub["slug"])
    for t in sub["terms"]:
        if len(out) >= MAX_SLUGS_PER_SUB:
            break
        if t not in out and not _SLUG_SKIP.search(t) and len(t.split()) <= 3 and not re.search(r"\d", t):
            out.append(t)
    return out


def _area_patterns(subs):
    """subs = senarai subregion (dict). Pulangkan corak, paling spesifik dahulu."""
    pats = []
    for sub in subs:
        label = sub["name"] if sub["district"] == "Kawasan" else f"{sub['district']} > {sub['name']}"
        for name in sub["terms"]:
            words = r"[\s-]+".join(re.escape(w) for w in name.split())
            pats.append((re.compile(r"(?<![\w])" + words + r"(?![\w])", re.I), label, name))
    return sorted(pats, key=lambda x: -len(x[2]))


_pat_cache = {}


def match_area(text, subs):
    """Pulangkan label 'Daerah > Subregion' yang disebut dalam teks, atau ''."""
    key = tuple(f"{x['district']}|{x['name']}" for x in subs)
    if key not in _pat_cache:
        _pat_cache.clear()
        _pat_cache[key] = _area_patterns(subs)
    # Mudah menulis lokasi sebagai "Projek, Kawasan, Negeri", jadi nama kawasan
    # yang paling HUJUNG menang (nama projek seperti "...Semarak" datang dahulu).
    best = None
    for pat, label, term in _pat_cache[key]:
        for m in pat.finditer(text or ""):
            cand = (m.end(), len(term), label)
            if best is None or cand[:2] > best[:2]:
                best = cand
    return best[2] if best else ""


def slug_text(url):
    """'.../fully-furnished-...-presint-9-putrajaya-116217771.htm' -> 'fully furnished ... presint 9 putrajaya'"""
    s = (url or "").split("?")[0].rstrip("/").split("/")[-1]
    s = re.sub(r"-?\d{6,}\.htm$", "", s)
    return s.replace("-", " ")


def detect_listing_area(body, title, region, selected_areas=None, extra=None):
    """Kenal pasti kawasan daripada label lokasi dan tajuk; elak cari seluruh deskripsi."""
    selected_areas = selected_areas or []
    candidates = selected_areas if selected_areas else all_subs(region)
    lines = [re.sub(r"\s+", " ", x).strip() for x in (body or "").splitlines()]
    # Utamakan nilai berhampiran label lokasi/alamat, bukan semua teks iklan.
    snippets = []
    for i, line in enumerate(lines):
        if re.match(r"^(location|region|address|lokasi|alamat)\s*:?$", line, re.I):
            snippets.extend(lines[i+1:i+3])
        elif re.match(r"^(location|region|address|lokasi|alamat)\s*:\s*.+", line, re.I):
            snippets.append(re.split(r":", line, 1)[1].strip())
    snippets.append(title or "")
    snippets.extend(extra or [])  # cth. baris H1 "Nama Projek, Kawasan, Negeri"
    # Padanan nama kawasan dalam snippet lokasi/tajuk sahaja.
    for snippet in snippets:
        found = match_area(snippet, candidates)
        if found:
            return found
    return ""


def all_subs(region):
    return [sub for d in KAWASAN.get(region, []) for sub in d["subs"]]


def area_slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def detect_state(region):
    return {"KL": "Kuala Lumpur", "SELANGOR": "Selangor", "PUTRAJAYA": "Putrajaya"}.get(region, region)


def owner_url(u):
    if "adsby=" in u:
        return u
    return u + ("&" if "?" in u else "?") + "adsby=false"


_pause_count = 0
REST_EVERY = 25                 # rehat panjang setiap N listing (anti-ban)
REST_SECONDS = (30.0, 75.0)


def pause():
    global _pause_count
    time.sleep(random.uniform(*DELAY))
    _pause_count += 1
    if _pause_count % REST_EVERY == 0:
        rest = random.uniform(*REST_SECONDS)
        try:
            log(f"   ...rehat {int(rest)}s (anti-ban) selepas {_pause_count} listing")
        except Exception:
            pass
        time.sleep(rest)


CARD_JS = r"""() => {
  const out = [], seen = new Set();
  document.querySelectorAll('a[href]').forEach(a => {
    if (!/-\d{6,}\.htm/.test(a.href)) return;
    const href = a.href.split('?')[0];
    if (seen.has(href)) return;
    seen.add(href);
    let el = a, text = a.innerText || '';
    for (let i = 0; i < 6 && el.parentElement; i++) {
      el = el.parentElement;
      const t = el.innerText || '';
      if (t.length > 700) break;
      text = t;
      if (/RM\s?\d/.test(t)) break;
    }
    out.push({href: href, text: text});
  });
  return out;
}"""


def collect_links(page, base_url, max_pages, known_ids=None, region_slug=None):
    # region_slug: when an AREA-slug page (e.g. kuala-lumpur-klcc) has no dedicated
    # listing on Mudah, Mudah redirects it to the whole-region page (kuala-lumpur).
    # If given, we detect that redirect on page 1 and return None so the caller can
    # route the area to a name search instead of re-scanning the entire region —
    # that is why the old flow appeared to "check KL many times".
    seen, ordered = set(), []
    known_ids = {str(x).strip() for x in (known_ids or set())}
    for n in range(1, max_pages + 1):
        url = base_url if n == 1 else f"{base_url}{'&' if '?' in base_url else '?'}o={n}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if region_slug and n == 1:
                landed = re.sub(r"^https?://(www\.)?mudah\.my/", "", page.url, flags=re.I)
                first_seg = landed.split("/")[0].split("?")[0]
                if first_seg == region_slug:
                    log(f"   (dialih ke halaman wilayah /{region_slug}/ — tiada halaman kawasan khas)")
                    return None
            page.mouse.wheel(0, 6000)
            page.wait_for_timeout(1200)
        except PWTimeout:
            log(f"   !! timeout membuka halaman {url}; berhenti mengumpul link untuk kawasan ini")
            break
        except PWError as e:
            if "closed" in str(e).lower() or "target page" in str(e).lower():
                log("   !! Chromium ditutup. Scraper akan berhenti dan tidak membuka tetingkap baharu.")
                raise RuntimeError("Chromium ditutup oleh pengguna. Scraping dihentikan.")
            log(f"   !! ralat Chromium ketika mengumpul link: {e}")
            break
        cards = page.evaluate(CARD_JS)
        new = [c for c in cards if c["href"] not in seen]
        if not new:
            if n == 1:
                log(f"   !! 0 listing di page 1. URL: {page.url} | tajuk: {page.title()} | kad: {len(cards)}")
            break
        seen.update(c["href"] for c in new)
        ordered.extend(new)
        log(f"   page {n}: {len(new)} listing")
        # Jika semua kad unik pada halaman ini sudah wujud dalam Google Sheet,
        # anggap halaman seterusnya lebih lama dan berhenti untuk jimat masa.
        page_ids = [listing_id(c["href"]) for c in new]
        if known_ids and page_ids and all(x in known_ids for x in page_ids):
            log("   semua listing pada halaman ini sudah pernah direkod; berhenti pagination")
            break
        pause()
    return ordered


PHONE_WAIT_SECONDS = 90  # beri masa 90 saat untuk klik butang nombor telefon

# --- Auto-klik nombor (mod perlahan, tanpa klik manusia). False = balik manual. ---
AUTO_CLICK_PHONE = True
AUTO_PHONE_REVEAL_WAIT = 45   # saat tunggu nombor muncul (beri masa selesai reCAPTCHA jika keluar)
AUTO_PHONE_NOBTN_WAIT = 8     # saat tunggu kalau butang tak dijumpai

WATCH_CLICK_JS = """() => {
    // Pasang listener sekali bagi setiap halaman iklan.
    if (window.__phoneWatch) return;
    window.__phoneClick = false;
    window.__phoneWatch = true;
    document.addEventListener('click', (e) => {
        let el = e.target;
        // Periksa elemen yang diklik dan beberapa parent; teks butang kadang-kadang berada pada span.
        for (let i = 0; el && i < 6; i++, el = el.parentElement) {
            const t = ((el.innerText || el.textContent || '') + ' ' +
                       (el.getAttribute && (el.getAttribute('href') || '') || '') + ' ' +
                       (el.getAttribute && (el.getAttribute('aria-label') || '') || '') + ' ' +
                       (el.getAttribute && (el.getAttribute('data-testid') || '') || '')).toLowerCase();
            if (t.includes('*') || t.includes('contact') || t.includes('tel:') ||
                t.includes('call') || t.includes('phone') || t.includes('show number') ||
                t.includes('view number') || t.includes('reveal number') ||
                t.includes('nombor') || t.includes('telefon')) {
                window.__phoneClick = true;
                break;
            }
        }
    }, true);
    // C: butang / kekunci LANGKAU (listing tak menarik -> terus ke iklan seterusnya)
    window.__phoneSkip = false;
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') window.__phoneSkip = true;
    }, true);
    const b = document.createElement('button');
    b.textContent = '\u23ED Langkau (Esc)';
    b.title = 'Langkau iklan ini tanpa ambil nombor';
    b.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:2147483647;' +
        'padding:12px 18px;font:600 15px Segoe UI,Arial,sans-serif;color:#fff;' +
        'background:#d95926;border:0;border-radius:10px;cursor:pointer;' +
        'box-shadow:0 4px 14px rgba(0,0,0,.35)';
    b.addEventListener('click', (e) => { e.stopPropagation(); window.__phoneSkip = true; }, true);
    (document.body || document.documentElement).appendChild(b);
}"""

SKIPPED = "__LANGKAU__"   # nilai khas: pengguna tekan Langkau


def _mobile_in_text(numbers):
    """A: pilih nombor TELEFON BIMBIT (01x) yang owner sendiri tulis dalam iklan."""
    for n in sorted(numbers):
        d = normalize_phone(n)
        if d.startswith("01") and 10 <= len(d) <= 11:
            return d
    return ""


def _numbers_on_page(page):
    try:
        body = page.inner_text("body")
    except Exception:
        return set()
    return {re.sub(r"[^\d+]", "", m.group(0)) for m in PHONE_RE.finditer(body)}


def _looks_like_captcha(page):
    """Kesan HANYA halaman BLOCK sebenar (bukan reCAPTCHA biasa untuk reveal nombor,
    yang memang ada pada setiap iklan). Ketat supaya tak tersilap trigger."""
    try:
        u = (page.url or "").lower()
        if "/px/" in u or "/captcha" in u or "/challenge" in u or "access-denied" in u or "/blocked" in u:
            return True
        el = page.query_selector("#px-captcha")   # PerimeterX block Mudah
        if el:
            try:
                return bool(el.is_visible())
            except Exception:
                return True
        return False
    except Exception:
        return False


def _captcha_backoff(page, where=""):
    """Kalau CAPTCHA muncul, berhenti sekejap (cool-down) supaya tak hammer & tak
    kena ban. Tetingkap Chromium kelihatan, jadi anda boleh selesaikan sementara."""
    if not _looks_like_captcha(page):
        return False
    wait = random.uniform(60, 130)
    try:
        log(f"   !! CAPTCHA dikesan {where} — berhenti {int(wait)}s (selesaikan dalam Chromium kalau ada). Anti-ban.")
    except Exception:
        pass
    time.sleep(wait)
    return True


_FIND_PHONE_BTN_JS = r"""() => {
    // Butang reveal Mudah = butang MERAH yang papar nombor bertopeng, cth "016335****".
    const phoneMask = /0\d[\d\s().-]{2,}(\*{2,}|x{2,}|•{2,}|×{2,})/i;  // "016335****"
    const phoneLoose = /\b0\d[\d\s().-]{3,9}/;                                   // "016335" (mask ikut CSS)
    const kws = ['show phone','view phone','show number','reveal number',
                 'tunjuk nombor','lihat nombor','papar nombor'];
    const btns = Array.from(document.querySelectorAll('button, a, [role="button"]'));
    let best = null;
    for (const el of btns) {
        const r = el.getBoundingClientRect();
        if (r.width < 20 || r.height < 12) continue;            // butang sebenar & kelihatan
        const t = ((el.innerText || el.textContent || '') + ' ' +
                   (el.getAttribute('aria-label') || '')).trim();
        if (!t) continue;
        const low = t.toLowerCase();
        if (low.includes('chat') || low.includes('langkau') || low.includes('whatsapp') ||
            low.includes('share') || low.includes('report') || low.includes('profile')) continue;
        if (phoneMask.test(t) || kws.some(k => low.includes(k)) ||
            (phoneLoose.test(t) && t.length < 25)) {
            best = el; break;
        }
    }
    if (!best) return false;
    best.setAttribute('data-autophone', '1');
    best.scrollIntoView({block: 'center'});
    return true;
}"""


def _auto_click_phone(page):
    """Cari & klik butang nombor sendiri — nombor bertopeng '012-xxx ****' atau
    label 'show phone / tunjuk nombor'. Guna logik sama macam klik manusia.
    Pulang True kalau diklik; False kalau butang tak dijumpai."""
    try:
        page.mouse.wheel(0, random.randint(200, 650))          # scroll macam manusia
    except Exception:
        pass
    page.wait_for_timeout(random.randint(2500, 6000))          # jeda perlahan & rawak
    try:
        found = page.evaluate(_FIND_PHONE_BTN_JS)
    except Exception:
        found = False
    if not found:
        try:
            log("     > Auto-klik: butang nombor TAK dijumpai pada iklan ini")
        except Exception:
            pass
        return False
    try:
        page.wait_for_timeout(random.randint(500, 1500))
        page.locator("[data-autophone='1']").first.click(timeout=4000)
        try:
            log("     > Auto-klik: butang nombor dijumpai & diklik")
        except Exception:
            pass
        return True
    except Exception:
        return False


def get_phone(page):
    """Tunggu ANDA klik butang nombor telefon dalam Chromium, kemudian baca nombor
    yang dipaparkan. Skrip tidak klik butang itu sendiri.
    A: jika owner sudah tulis nombor bimbit dalam iklan, guna terus (tak perlu klik).
    C: butang oren 'Langkau' / kekunci Esc dalam Chromium = langkau iklan."""
    try:
        page.bring_to_front()
        _captcha_backoff(page, "pada iklan")
        before = _numbers_on_page(page)   # nombor yang sudah tertulis dalam iklan
        in_desc = _mobile_in_text(before)
        if in_desc:
            log(f"     > Nombor dijumpai dalam deskripsi iklan: {in_desc} (tak perlu klik)")
            return in_desc
        page.evaluate(WATCH_CLICK_JS)
        page.evaluate("() => { window.__phoneSkip = false; }")   # mula bersih untuk iklan ini
    except Exception:
        return ""
    if AUTO_CLICK_PHONE:
        if _auto_click_phone(page):
            log(f"     > Auto-klik butang nombor (mod perlahan) — tunggu {AUTO_PHONE_REVEAL_WAIT}s untuk nombor muncul")
            deadline = time.time() + AUTO_PHONE_REVEAL_WAIT
        else:
            log(f"     > Butang nombor tak dijumpai untuk auto-klik; langkau dalam {AUTO_PHONE_NOBTN_WAIT}s (atau klik sendiri)")
            deadline = time.time() + AUTO_PHONE_NOBTN_WAIT
    else:
        print(f"     > KLIK butang nombor telefon dalam tetingkap Chromium yang sedang terbuka. Masa diberi: {PHONE_WAIT_SECONDS} saat. Tak menarik? Klik butang oren 'Langkau' / tekan Esc dalam Chromium. Jangan tutup Chromium.", flush=True)
        deadline = time.time() + PHONE_WAIT_SECONDS
    click_time = None
    while time.time() < deadline:
        try:
            if page.evaluate("() => window.__phoneSkip === true"):
                return SKIPPED
            new = _numbers_on_page(page) - before
            if new:
                return sorted(new)[0]
            if click_time is None and page.evaluate("() => window.__phoneClick === true"):
                click_time = time.time()
                deadline = max(deadline, click_time + 2)
            if click_time and time.time() - click_time > 1.5:
                el = page.query_selector("a[href^='tel:']")
                if el:
                    num = re.sub(r"[^\d+]", "", (el.get_attribute("href") or "").replace("tel:", ""))
                    if len(re.sub(r"\D", "", num)) >= 9:
                        return num
        except Exception:
            pass
        time.sleep(0.2)
    return ""


def is_room_slug(url):
    """URL slug mengandungi token 'room' (bukan bedroom) atau 'bilik-sewa' / 'sewa-bilik'."""
    slug = url.split("?")[0].rstrip("/").split("/")[-1]
    slug = re.sub(r"-\d{6,}\.htm$", "", slug).lower()
    if re.search(r"bilik-sewa|sewa-bilik|room-for-rent|room-rental|bed-?space", slug):
        return True
    toks = slug.split("-")
    for i, t in enumerate(toks):
        if t in ("room", "rooms") and not (i > 0 and toks[i - 1].isdigit()):
            return True
    return False


ROOM_LABEL_RE = re.compile(
    r"(property\s*type|category|kategori|jenis[^\n:]{0,15})\s*[:\n]+\s*[^\n]{0,30}(room|bilik)", re.I
)


_debug_count = {"tarikh": 0, "phone": 0}


def _dump_debug(page, url, body, kind):
    """Debug dinyahaktifkan supaya fail debug TXT/PNG tidak dicipta."""
    return


def get_title(page):
    t = ""
    og = page.query_selector("meta[property='og:title']")
    if og:
        t = (og.get_attribute("content") or "").strip()
    if not t:
        h1 = page.query_selector("h1")
        t = h1.inner_text().strip() if h1 else ""
    if not t:
        t = page.title()
    return re.sub(r"\s*[|\-\u2013]\s*mudah\.my\s*$", "", t, flags=re.I).strip()


def get_price(page, body):
    """Ambil harga iklan utama, bukan anggaran ansuran/loan bulanan."""
    # Utamakan elemen harga yang dipaparkan pada halaman. Abaikan teks
    # seperti "Est RM 4,194/month" dan kalkulator pinjaman.
    try:
        candidates = page.evaluate(r"""() => {
          const out = [];
          const money = /^RM\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?$/i;
          const bad = /(month|monthly|per month|calculator|loan|instalment|installment|ansuran|sebulan|\best\b)/i;
          const selectors = [
            '[data-testid*="price" i]', '[class*="price" i]',
            '[itemprop="price"]', 'h1', 'h2', 'strong', 'span', 'div'
          ];
          const seen = new Set();
          for (const selector of selectors) {
            for (const el of document.querySelectorAll(selector)) {
              if (seen.has(el)) continue;
              seen.add(el);
              const text = (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ');
              if (!money.test(text) || bad.test(text)) continue;
              const rect = el.getBoundingClientRect();
              if (!rect.width || !rect.height) continue;
              const style = getComputedStyle(el);
              const cls = String(el.className || '') + ' ' + String(el.getAttribute('data-testid') || '');
              const font = parseFloat(style.fontSize) || 0;
              const score = (/(price|amount)/i.test(cls) ? 1000 : 0) + font * 10 + Math.min(rect.width, 500) / 100;
              out.push({text, score, top: rect.top});
            }
          }
          out.sort((a,b) => b.score - a.score || a.top - b.top);
          return out.slice(0, 20).map(x => x.text);
        }""")
        for raw in candidates or []:
            match = re.fullmatch(r"RM\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", str(raw).strip(), re.I)
            if match:
                value = int(float(match.group(1).replace(",", "")))
                if value > 0:
                    return value
    except Exception:
        pass

    # Fallback: semak baris satu demi satu. Jangan ambil anggaran loan.
    lines = [re.sub(r"\s+", " ", line).strip() for line in (body or "").splitlines()]
    for line in lines:
        if not line or re.search(
            r"(month|monthly|per month|calculator|loan|instalment|installment|ansuran|sebulan|\best\b)",
            line, re.I
        ):
            continue
        match = re.fullmatch(r"RM\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", line, re.I)
        if match:
            try:
                value = int(float(match.group(1).replace(",", "")))
                if value > 0:
                    return value
            except ValueError:
                pass
    return 0


def normalize_phone(value):
    """Pastikan nombor telefon Malaysia disimpan sebagai teks dengan 0 di depan."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits:
        return ""
    if digits.startswith("60"):
        digits = "0" + digits[2:]
    elif digits.startswith("1") and len(digits) in (9, 10):
        digits = "0" + digits
    return digits


def scrape_listing(page, url, area, kind):
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(900)
    body = page.inner_text("body")

    age, posted_label = parse_age(body)
    if age is None:
        return None, "tarikh tak jumpa"
    if age > MAX_AGE_DAYS:
        return None, "terlalu lama"
    if AGENT_RE.search(body):
        return None, "bukan owner"
    if SELECTED_PROPERTY_TYPES != ["ALL"] and SELECTED_PROPERTY_TYPES != ["ROOM"] and any(h in url for h in ROOM_URL_HINTS):
        return None, "bilik sewa"

    title = get_title(page)
    h1el = page.query_selector("h1")
    h1txt = h1el.inner_text().strip() if h1el else ""
    if SELECTED_PROPERTY_TYPES != ["ALL"] and SELECTED_PROPERTY_TYPES != ["ROOM"]:
        if ROOM_TITLE_RE.search(title) or ROOM_TITLE_RE.search(h1txt) or ROOM_BODY_RE.search(body[:2500]): return None, "bilik sewa"
        if is_room_slug(url) or ROOM_LABEL_RE.search(body[:4000]): return None, "bilik sewa"

    price = get_price(page, body)
    if price < MIN_PRICE:
        return None, f"harga rendah/tak jumpa (RM{price})"

    if ONLY_AREAS and not detect_listing_area(body, title, SELECTED_REGION, ONLY_AREAS, [h1txt, slug_text(url)]):
        return None, "luar kawasan dipilih"

    raw_phone = get_phone(page)
    if raw_phone == SKIPPED:
        return None, "dilangkau oleh anda"
    phone = normalize_phone(raw_phone)
    if not phone:
        mk = MASKED_RE.search(page.inner_text("body"))
        return None, "tiada nombor (tak diklik dalam masa)" + (f" (masih masked: {mk.group(0)})" if mk else "")

    listing_area = detect_listing_area(body, title, SELECTED_REGION, ONLY_AREAS, [h1txt, slug_text(url)])
    if ONLY_AREAS and not listing_area:
        return None, "luar kawasan dipilih"
    listing_area = listing_area or "Tidak dikenal pasti"
    # Petikan BAHAGIAN DESCRIPTION sahaja (seperti dibulatkan di Mudah) untuk
    # penjana iklan AI (Gemini). Mula dari tajuk, kemudian potong di permulaan
    # seksyen lain (Property Details / Facilities / Amenities / About / dll.)
    # supaya Gemini tidak terambil maklumat salah dari bahagian lain laman.
    _idx = body.find(title) if title else -1
    _desc_src = body[_idx:] if _idx != -1 else body
    _start = len(title or "")
    _cut = len(_desc_src)
    for _m in ("Property Details", "Butiran Hartanah", "Facilities", "Kemudahan",
               "Amenities", "About ", "Mengenai ", "Share This Ad", "Kongsi Iklan",
               "Report This Ad", "Laporkan Iklan", "SHOW LESS", "SHOW ALL", "Download App"):
        _i = _desc_src.find(_m, _start)
        if _i != -1:
            _cut = min(_cut, _i)
    description = re.sub(r"[ 	]+", " ", _desc_src[:_cut]).strip()[:2500]
    return {
        "id": listing_id(url),
        "posted": date.today().strftime("%d/%m/%Y"),  # Tarikh scraper ambil listing
        # Tarikh sebenar owner naikkan iklan di Mudah (dari "Posted ..."/umur iklan).
        "listed_on": (date.today() - timedelta(days=int(age or 0))).isoformat(),
        "negeri": detect_state(SELECTED_REGION),
        "kawasan": listing_area,
        "title": title,
        "description": description,
        "price": price,
        "property_type": detect_property_type(title, body),
        "type": kind,
        "phone": phone,
        "url": url,
        "status": "belum",
        "notes": "",
    }, "ok"


_sheet_stats = {"ok": 0, "fail": 0, "err": ""}
_seen_this_run = set()


def _post_sheet(payload_dict):
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(
        SHEET_WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        res = json.loads(raw)
    except ValueError:
        raise RuntimeError(
            "Google bagi halaman login/error, bukan jawapan Apps Script. "
            "Pastikan Deploy > Web app > 'Who has access' = Anyone, dan guna URL yang berakhir /exec"
        )
    # Do not hide the actual Apps Script response behind "tak tahu".
    # This helps distinguish a tab/subzone routing issue from a response-schema mismatch.
    if res.get("ok") is False:
        detail = res.get("error") or res.get("message") or res.get("details") or res
        raise RuntimeError("Apps Script menolak data: " + json.dumps(detail, ensure_ascii=False)[:2500])
    if res.get("ok") is True or res.get("success") is True or str(res.get("status", "")).lower() in ("ok", "success", "completed"):
        return res
    # Keep the full response visible if Apps Script uses a different response format.
    raise RuntimeError("Format respons Apps Script tidak dikenali: " + json.dumps(res, ensure_ascii=False)[:2500])


def push_to_sheet(rows):
    """Hantar listing terus ke Google Sheets."""
    if not SHEET_WEBHOOK_URL or not rows:
        return False
    try:
        log("   Hantar ke Google Sheets: " + ", ".join(
            f"{r.get('id', '?')} [{r.get('negeri', '?')} / {r.get('kawasan', '?')}]" for r in rows
        ))
        result = _post_sheet({"secret": SHEET_SECRET, "rows": rows})
        added = result.get("added")
        skipped = result.get("skipped")
        failed = result.get("failed")
        if added is not None or skipped is not None or failed is not None:
            log(f"   Google Sheet respons: {json.dumps(result, ensure_ascii=False)[:3500]}")
            if failed:
                _sheet_stats["fail"] += int(failed)
                _sheet_stats["err"] = "Apps Script melaporkan baris gagal; semak details dalam respons doPost"
                return False
            _sheet_stats["ok"] += int(added or 0)
        else:
            _sheet_stats["ok"] += len(rows)
        return True
    except Exception as e:
        _sheet_stats["fail"] += len(rows)
        if str(e) != _sheet_stats["err"]:
            _sheet_stats["err"] = str(e)
            log(f"   !! Gagal hantar ke Google Sheet: {e}")
        return False


def check_sheet():
    """Ambil semua ID daripada Google Sheet. Gagal baca = hentikan scraper (fail-safe)."""
    if not SHEET_WEBHOOK_URL:
        msg = "SHEET_WEBHOOK_URL kosong. Scraper dihentikan supaya tidak scrape tanpa semakan ID Google Sheet."
        log("Google Sheet: GAGAL - " + msg)
        popup("Scraper dihentikan", msg)
        return None
    try:
        _post_sheet({"secret": SHEET_SECRET, "ping": True})
        result = _post_sheet({"secret": SHEET_SECRET, "list_ids": True})
        ids = result.get("ids")
        if not isinstance(ids, list):
            raise RuntimeError("Apps Script tidak memulangkan senarai ID. Kemas kini Code.gs dan deploy versi baharu.")
        ids = {str(x).strip() for x in ids if str(x).strip()}
        log(f"Google Sheet: sambungan OK | {len(ids)} ID sedia ada dibaca")
        return ids
    except Exception as e:
        log(f"Google Sheet: GAGAL - {e}")
        popup("Scraper dihentikan - Google Sheet GAGAL",
              f"Tak dapat membaca ID daripada Google Sheet:\n\n{e}\n\n"
              "Scraper dihentikan untuk elakkan iklan lama diproses semula. Semak Apps Script dan deploy semula.")
        return None


CARD_AGE_HINT = re.compile(
    r"today|yesterday|hari ini|semalam|(\d+|\ban?)\s*(hours?|hrs?|mins?|minutes?|days?|weeks?|months?|years?)\s*ago|"
    r"\d{1,2}\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s*,", re.I)


def prefilter(link, card_text):
    """Tapis dari kad senarai supaya listing bilik / harga rendah / lama TAK dibuka langsung."""
    if SELECTED_PROPERTY_TYPES != ["ALL"] and SELECTED_PROPERTY_TYPES != ["ROOM"]:
        if is_room_slug(link): return "bilik sewa"
        t = card_text or ""
        if ROOM_TITLE_RE.search(t) or ROOM_BODY_RE.search(t): return "bilik sewa"
    else: t = card_text or ""
    price = parse_price(t)
    if 0 < price < MIN_PRICE:
        return "harga rendah"
    # Kad penuh (ada harga) sentiasa tunjuk lokasi; kalau tiada satu pun kawasan
    # dipilih disebut, iklan itu memang di luar kawasan - tak perlu dibuka.
    if (ONLY_AREAS and re.search(r"RM\s?\d", t) and not match_area(t, ONLY_AREAS)
            and not match_area(slug_text(link), ONLY_AREAS)):
        return "luar kawasan dipilih"
    if CARD_AGE_HINT.search(t):
        age = _age_from(t)
        if age is not None and age > MAX_AGE_DAYS:
            return "terlalu lama"
    return None


def choose_settings():
    import tkinter as tk
    from tkinter import ttk, messagebox
    result = {"ok": False}
    root = tk.Tk()
    root.title("RentalOwnerFinder - Tetapan Scraping")
    root.geometry("760x800")
    root.minsize(640, 640)
    root.attributes("-topmost", True)

    region = tk.StringVar(value="KL")
    deal = tk.StringVar(value="both")
    ptype = tk.StringVar(value="ALL")
    age = tk.StringVar(value="1")
    price = tk.StringVar(value="1000")

    ttk.Label(root, text="RentalOwnerFinder", font=("Segoe UI", 15, "bold")).pack(pady=(12, 2))
    ttk.Label(root, text="Pilih wilayah, kawasan dan jenis hartanah").pack(pady=(0, 4))
    frm = ttk.Frame(root, padding=(14, 4))
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)

    # ---- Wilayah ----
    ttk.Label(frm, text="Wilayah").grid(row=0, column=0, sticky="w", pady=6, padx=(0, 16))
    region_box = ttk.Combobox(frm, textvariable=region, values=["KL", "SELANGOR", "PUTRAJAYA"], state="readonly", width=27)
    region_box.grid(row=0, column=1, sticky="ew", pady=6)

    # ---- Kawasan: daerah > subregion ----
    area_frame = ttk.LabelFrame(frm, text="Kawasan", padding=8)
    area_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(0, 6))
    frm.rowconfigure(1, weight=1)

    tools = ttk.Frame(area_frame)
    tools.pack(fill="x")
    count_lbl = ttk.Label(tools, text="", font=("Segoe UI", 9, "bold"))
    count_lbl.pack(side="left")

    holder = ttk.Frame(area_frame)
    holder.pack(fill="both", expand=True, pady=(6, 0))
    canvas = tk.Canvas(holder, highlightthickness=0)
    scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
    inner = ttk.Frame(canvas)
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    win = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
    canvas.configure(yscrollcommand=scroll.set)
    canvas.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

    sub_vars = []      # [(sub dict, BooleanVar)]
    sections = []      # [(button, [BooleanVar])]

    def refresh(*_):
        n = sum(v.get() for _, v in sub_vars)
        count_lbl.config(text=(f"{n} subregion dipilih" if n else
                               "Tiada dipilih = cari SELURUH wilayah"))
        for btn, vs in sections:
            btn.config(text="Kosongkan" if vs and all(v.get() for v in vs) else "Pilih semua")

    def toggle_section(vs):
        target = not all(v.get() for v in vs)
        for v in vs:
            v.set(target)

    def short(text, n=70):
        text = re.sub(r"\s+", " ", text or "")
        return text if len(text) <= n else text[:n - 1].rstrip(" ,") + "…"

    def fill(*_):
        for w in inner.winfo_children():
            w.destroy()
        sub_vars.clear()
        sections.clear()
        for d in KAWASAN.get(region.get(), []):
            box = ttk.LabelFrame(inner, padding=(8, 4))
            box.pack(fill="x", padx=2, pady=4)
            head = ttk.Frame(box)
            head.pack(fill="x")
            ttk.Label(head, text=d["district"], font=("Segoe UI", 10, "bold")).pack(side="left")
            vs = []
            btn = ttk.Button(head, text="Pilih semua", width=12)
            btn.pack(side="right")
            for sub in d["subs"]:
                v = tk.BooleanVar(value=False)
                v.trace_add("write", refresh)
                vs.append(v)
                sub_vars.append((sub, v))
                row = ttk.Frame(box)
                row.pack(fill="x")
                ttk.Checkbutton(row, text=sub["name"], variable=v).pack(side="left")
                if sub.get("hint"):
                    ttk.Label(row, text="  " + short(sub["hint"]), foreground="#777777").pack(side="left")
            btn.config(command=lambda vs=vs: toggle_section(vs))
            sections.append((btn, vs))
        canvas.yview_moveto(0)
        refresh()

    def set_all(value):
        for _, v in sub_vars:
            v.set(value)

    ttk.Button(tools, text="Kosongkan semua", command=lambda: set_all(False)).pack(side="right")
    ttk.Button(tools, text="Pilih semua wilayah", command=lambda: set_all(True)).pack(side="right", padx=6)
    region_box.bind("<<ComboboxSelected>>", fill)

    # ---- Pilihan lain ----
    options = [
        ("Transaksi", deal, ["both", "rent", "sale"]),
        ("Property type (HOME = Apartment + House)", ptype, ["ALL", "LAND", "HOME", "SHOP", "OFFICE", "INDUSTRIAL", "ROOM"]),
        ("Umur iklan (hari)", age, ["0", "1", "7", "30"]),
    ]
    for i, (label, var, values) in enumerate(options, start=2):
        ttk.Label(frm, text=label).grid(row=i, column=0, sticky="w", pady=5, padx=(0, 16))
        ttk.Combobox(frm, textvariable=var, values=values, state="readonly", width=27).grid(
            row=i, column=1, sticky="ew", pady=5)
    ttk.Label(frm, text="Harga minimum (RM)").grid(row=5, column=0, sticky="w", pady=5, padx=(0, 16))
    ttk.Entry(frm, textvariable=price, width=30).grid(row=5, column=1, sticky="ew", pady=5)

    fill()

    def submit():
        try:
            minimum = int(price.get().replace(",", "").strip())
            days = int(age.get())
            if minimum < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Tetapan tidak sah", "Harga minimum mesti nombor 0 atau lebih.", parent=root)
            return
        chosen = [sub for sub, v in sub_vars if v.get()]
        result.update(ok=True, region=region.get(), areas=chosen, deal=deal.get(),
                      property_type=ptype.get(), age=days, min_price=minimum)
        root.destroy()

    bar = ttk.Frame(root, padding=10)
    bar.pack(fill="x")
    ttk.Button(bar, text="Mula scraping", command=submit).pack(side="right")
    ttk.Button(bar, text="Batal", command=root.destroy).pack(side="right", padx=8)
    root.mainloop()
    return result if result.get("ok") else None


def category_paths(settings):
    """[(jenis 'Sewa'/'Jual', 'properties-for-rent'), ...] ikut transaksi & property type."""
    out = []
    transactions = []
    if settings["deal"] in ("both", "rent"): transactions.append(("Sewa", "for-rent"))
    if settings["deal"] in ("both", "sale"): transactions.append(("Jual", "for-sale"))
    for kind, suffix in transactions:
        for cat in PROPERTY_CATEGORY_PATHS.get(settings["property_type"], ["properties"]):
            if cat == "rooms":
                if suffix == "for-sale": continue
                out.append((kind, "rooms-for-rent"))
            else:
                out.append((kind, f"{cat}-{suffix}"))
    return out


def region_slug(region):
    return {"KL": "kuala-lumpur", "SELANGOR": "selangor", "PUTRAJAYA": "putrajaya"}.get(region, "selangor")


def build_targets(settings):
    """Kekal untuk keserasian: sasaran seluruh wilayah (tanpa kawasan)."""
    rs = region_slug(settings["region"])
    return [(settings["region"], kind, f"https://www.mudah.my/{rs}/{path}")
            for kind, path in category_paths(settings)]


def load_slug_cache():
    try:
        with open(SLUG_CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_slug_cache(cache):
    try:
        with open(SLUG_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=1, sort_keys=True)
    except Exception:
        pass


def page_has_no_results(page, slug):
    """Betul-betul tiada halaman kawasan ini (bukan sebab CAPTCHA / page gagal)."""
    try:
        body = page.inner_text("body")[:5000].lower()
        url = page.url.lower()
    except Exception:
        return False
    if "no matching results" in body or "tiada hasil" in body:
        return True
    return slug not in url        # Mudah alih ke halaman lain = slug tidak wujud


def process_links(page, links, label, kind, known_ids):
    """Buka setiap link, tapis, hantar ke Google Sheet. Pulangkan bilangan disimpan."""
    saved = 0
    consecutive_old = 0
    for card in links:
        link = card["href"]
        lid = listing_id(link)
        if lid in known_ids or lid in _seen_this_run:
            continue
        card_text = card.get("text", "")
        skip = prefilter(link, card_text)
        # Tandakan selepas penapisan awal supaya iklan yang boleh dicuba semula tidak terkunci.
        _seen_this_run.add(lid)
        if skip:
            _reasons[skip + " (tak dibuka)"] += 1
            log(f"   - skip {lid}: {skip} (dari senarai, tak dibuka)")
            if skip == "terlalu lama":
                consecutive_old += 1
                if consecutive_old >= STOP_AFTER_OLD:
                    log("   (listing seterusnya dah lama, hentikan kategori ini)")
                    break
            continue
        try:
            row, why = scrape_listing(page, link, label, kind)
        except PWError as e:
            if "closed" in str(e).lower() or "target page" in str(e).lower():
                log("   !! Chromium ditutup. Scraper akan berhenti dan tidak membuka tetingkap baharu.")
                raise RuntimeError("Chromium ditutup oleh pengguna. Scraping dihentikan.")
            _reasons["error"] += 1
            log(f"   x error {lid}: {e}")
            continue
        except Exception as e:
            _reasons["error"] += 1
            log(f"   x error {lid}: {e}")
            continue
        if row:
            row["phone"] = normalize_phone(str(row.get("phone", "")))
            consecutive_old = 0
            in_sheet = push_to_sheet([row])
            if in_sheet:
                known_ids.add(lid)
                saved += 1
            else:
                log(f"   !! Listing {lid} tidak disimpan ke Google Sheets; ID tidak ditanda supaya boleh dicuba semula.")
            log(f"   + [{row['posted']}] {row['title'][:40]} | RM{row['price']} | "
                f"{row['property_type']} | {row['negeri']} / {row['kawasan']} | {row['phone']}"
                f"{' | sheet OK' if in_sheet else ''}")
        else:
            _reasons[re.sub(r"\s*\(.*\)$", "", why)] += 1
            log(f"   - skip {lid}: {why}")
            if why == "terlalu lama":
                consecutive_old += 1
                if consecutive_old >= STOP_AFTER_OLD:
                    log("   (listing seterusnya dah lama, hentikan kategori ini)")
                    break
            else:
                consecutive_old = 0
        pause()
    return saved


def main():
    global MAX_AGE_DAYS, MIN_PRICE, INCLUDE_RENT, INCLUDE_SALE, ONLY_AREAS, SELECTED_REGION, SELECTED_PROPERTY_TYPES
    global _PLAYWRIGHT, _CTX, _PAGE
    settings = choose_settings()
    if not settings: return
    SELECTED_REGION = settings["region"]; ONLY_AREAS = settings["areas"]
    SELECTED_PROPERTY_TYPES = [settings["property_type"]]; MAX_AGE_DAYS = settings["age"]; MIN_PRICE = settings["min_price"]
    INCLUDE_RENT = settings["deal"] in ("both", "rent"); INCLUDE_SALE = settings["deal"] in ("both", "sale")
    area_txt = (", ".join(f"{x['district']} > {x['name']}" for x in ONLY_AREAS)
                if ONLY_AREAS else "SELURUH wilayah")
    log(f"Tetapan: {settings['region']} | kawasan={area_txt} | transaksi={settings['deal']} | "
        f"jenis={settings['property_type']} | umur={MAX_AGE_DAYS} hari | min RM{MIN_PRICE}")
    log(f"=== Run {datetime.now():%Y-%m-%d %H:%M} | Mode: terus ke Google Sheets ===")
    saved = 0
    browser_interrupted = False
    sheet_ids = check_sheet()
    if sheet_ids is None:
        return
    known_ids = set(sheet_ids)
    log(f"ID sedia ada dalam Google Sheet: {len(known_ids)}")
    selected_areas = list(ONLY_AREAS)
    rs = region_slug(SELECTED_REGION)
    slug_cache = load_slug_cache()

    with sync_playwright() as p:
        _PLAYWRIGHT = p
        _CTX = p.chromium.launch_persistent_context(
            "mudah_profile", headless=False, viewport={"width": 1280, "height": 900}
        )
        _PAGE = _CTX.pages[0] if _CTX.pages else _CTX.new_page()
        ctx = _CTX
        page = _PAGE
        page.goto("https://www.mudah.my", wait_until="domcontentloaded")
        popup("Scraper - tunggu kau",
              "Kalau ada CAPTCHA / popup dalam Chromium, selesaikan dulu.\n\n"
              "Bila siap, tekan OK untuk mula scrape.")

        try:
            for kind, path in category_paths(settings):
                log(f"Kategori Mudah diproses: {path}")
                if not selected_areas:
                    # Tiada kawasan dipilih: cari seluruh wilayah (seperti dulu).
                    url = f"https://www.mudah.my/{rs}/{path}"
                    log(f"\n== {SELECTED_REGION} ({kind}) ==")
                    links = collect_links(page, owner_url(url), MAX_PAGES_PER_AREA, known_ids)
                    page = _PAGE
                    log(f"   jumpa {len(links)} link")
                    saved += process_links(page, links, SELECTED_REGION, kind, known_ids)
                    page = _PAGE
                    continue

                if SELECTED_REGION == "PUTRAJAYA":
                    # Mudah tiada halaman khas setiap presint (semua dialih ke /putrajaya/).
                    # Jadi buat SATU pusingan seluruh Putrajaya, simpan hanya presint dipilih.
                    url = f"https://www.mudah.my/{rs}/{path}"
                    log(f"\n== PUTRAJAYA ({kind}) - tapis {len(selected_areas)} presint ==")
                    # Semua presint dipilih = seluruh Putrajaya: jangan tapis (ramai iklan
                    # tak sebut "Presint X", cth. "Pangsapuri Putra Harmoni, Putrajaya").
                    all_selected = len(selected_areas) >= len(all_subs("PUTRAJAYA"))
                    ONLY_AREAS = [] if all_selected else selected_areas
                    links = collect_links(page, owner_url(url), MAX_PAGES_PER_AREA, known_ids)
                    page = _PAGE
                    log(f"   jumpa {len(links)} link")
                    saved += process_links(page, links, SELECTED_REGION, kind, known_ids)
                    page = _PAGE
                    ONLY_AREAS = selected_areas
                    continue

                # Satu carian untuk setiap halaman kawasan Mudah yang berkaitan
                # dengan subregion dipilih (cth. selangor-kajang, selangor-bangi).
                covered = set()          # subregion yang ada sekurang-kurangnya satu halaman
                tried = set()
                for sub in selected_areas:
                    for name in slug_candidates(sub):
                        slug = f"{rs}-{area_slug(name)}"
                        if slug in tried:
                            if slug_cache.get(slug):
                                covered.add(id(sub))
                            continue
                        tried.add(slug)
                        if slug_cache.get(slug) is False:
                            continue      # sudah tahu: tiada halaman ini di Mudah
                        url = f"https://www.mudah.my/{slug}/{path}"
                        log(f"\n== {name}, {SELECTED_REGION} ({kind}) ==")
                        ONLY_AREAS = selected_areas
                        links = collect_links(page, owner_url(url), MAX_PAGES_PER_AREA, known_ids, region_slug=rs)
                        page = _PAGE
                        if links is None:
                            # Mudah redirected this area slug to the whole-region page:
                            # no dedicated area page, so remember that and let the name
                            # search below handle it (avoids re-scanning all of KL).
                            slug_cache[slug] = False
                            save_slug_cache(slug_cache)
                            log(f"   (Mudah tiada halaman khas untuk {name}; akan cari ikut nama)")
                            continue
                        if not links:
                            if page_has_no_results(page, slug):
                                slug_cache[slug] = False
                                save_slug_cache(slug_cache)
                                log(f"   (Mudah tiada halaman khas untuk {name})")
                            continue
                        slug_cache[slug] = True
                        save_slug_cache(slug_cache)
                        covered.add(id(sub))
                        log(f"   jumpa {len(links)} link")
                        saved += process_links(page, links, name, kind, known_ids)
                        page = _PAGE

                # Subregion tanpa halaman sendiri di Mudah: cari ikut NAMA subregion
                # (sama seperti taip dalam kotak "Search Cities"), bukan seluruh wilayah.
                no_page = [sub for sub in selected_areas if id(sub) not in covered]
                searched = set()
                for sub in no_page:
                    for name in slug_candidates(sub)[:KEYWORDS_PER_SUB]:
                        if name.lower() in searched:
                            continue
                        searched.add(name.lower())
                        url = f"https://www.mudah.my/{rs}/{path}?q={quote_plus(name)}"
                        log(f"\n== Carian '{name}', {SELECTED_REGION} ({kind}) ==")
                        ONLY_AREAS = [sub]   # simpan hanya listing yang betul-betul di subregion ini
                        links = collect_links(page, owner_url(url), MAX_PAGES_PER_AREA, known_ids)
                        page = _PAGE
                        log(f"   jumpa {len(links)} link")
                        saved += process_links(page, links, sub["name"], kind, known_ids)
                        page = _PAGE
                    ONLY_AREAS = selected_areas
        except RuntimeError as e:
            log(f"   !! Scraping dihentikan dengan selamat: {e}")
            browser_interrupted = True
        try:
            if _CTX is not None:
                _CTX.close()
        except Exception:
            pass

    if browser_interrupted:
        log("Scraper berhenti awal kerana Chromium/page ditutup.")

    sheet_line = ""
    if SHEET_WEBHOOK_URL:
        sheet_line = (f"Google Sheet: {_sheet_stats['ok']} berjaya, {_sheet_stats['fail']} gagal"
                      + (f" ({_sheet_stats['err']})" if _sheet_stats["err"] else "") + "\n\n")
    # Nombor telefon yang tidak ditemui tetap direkod dalam log, tetapi
    # tidak dipaparkan sebagai amaran dalam popup ringkasan.
    visible_reasons = [
        (k, v) for k, v in _reasons.most_common()
        if "tiada nombor" not in k.lower() and "phone" not in k.lower()
    ]
    summary = "\n".join(f"  {k}: {v}" for k, v in visible_reasons) or "  (tiada sebab skip untuk dipaparkan)"
    status_line = "Scraping berhenti awal kerana tetingkap Chromium ditutup.\n\n" if browser_interrupted else ""
    msg = (f"{status_line}Proses selesai.\n\n{saved} listing baru dihantar ke Google Sheets\n\n{sheet_line}"
           f"Listing yang di-skip (sebab):\n{summary}\n\nLog penuh: {LOG_FILE}")
    log("\n" + msg)
    popup("Scraper - siap", msg)


def _in_asyncio_loop():
    import asyncio
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    os.chdir(here)
    if _in_asyncio_loop():
        import subprocess
        import sys
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            cwd=here,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        print("Scraper dibuka dalam tetingkap baru. Tunggu popup 'Scraper - tunggu kau'.")
    else:
        import traceback
        try:
            main()
        except Exception:
            err = traceback.format_exc()
            log("\n===== ERROR =====\n" + err)
            popup("Scraper - ERROR", err[-900:])