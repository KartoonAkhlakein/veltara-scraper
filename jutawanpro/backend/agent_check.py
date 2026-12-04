"""
Jutawanpro - Tapisan Agen (Langkah 2).

Semak setiap nombor owner_prospect yang belum disemak melalui carian Google.
Jika hasil carian menunjukkan nombor itu milik AGEN hartanah (bukan owner),
listing itu DIPADAM automatik dan nombor direkod dalam agent_numbers supaya
scrape akan datang terus membuangnya tanpa carian Google semula.

Dibuka dalam proses/tetingkap berasingan (sama seperti scraper) supaya:
  - guna Chromium Playwright yang sama,
  - ada konsol untuk selesaikan CAPTCHA jika Google minta,
  - app utama kekal responsif.

Logik pengelasan diambil daripada phone_agent_checker.py pengguna.
"""
from urllib.parse import quote

# Istilah yang menandakan nombor itu milik AGEN / perunding (bukan owner).
AGENT_TERMS = [
    "property agent", "real estate agent", "property negotiator",
    "real estate negotiator", "ejen hartanah", "perunding hartanah",
    "ren number", "ren no", "property consultant", "negotiator",
    "iqi", "propnex", "property agent malaysia",
]

# Petunjuk Google sedang minta pengesahan manusia.
CAPTCHA_HINTS = [
    "unusual traffic", "our systems have detected",
    "captcha", "not a robot", "trafik luar biasa",
]


def classify(text):
    """Pulangkan (is_agent, matched_term) berdasarkan teks hasil carian."""
    low = (text or "").lower()
    for term in AGENT_TERMS:
        if term in low:
            return True, term
    return False, ""


def _has_captcha(text):
    low = (text or "").lower()
    return any(h in low for h in CAPTCHA_HINTS)


def run_agent_check():
    """Pintu masuk (dipanggil oleh app.py --check-agents atau run_agent_check.py)."""
    import sys, io
    # Build windowed boleh beri sys.stdout/stderr = None -> print() akan ralat.
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()

    from backend import database, repo
    database.init_db()

    # 1) Buang serta-merta prospek yang nombornya sudah dikenali sebagai agen
    #    (tanpa carian Google) - menjimatkan kuota & elak CAPTCHA.
    pending = repo.unchecked_prospects()
    to_google = []
    pre_removed = 0
    for p in pending:
        nrm = repo.norm_phone(p.get("phone"))
        if nrm and repo.is_known_agent(nrm):
            repo.remove_prospect_as_agent(p["id"], p.get("listing_id"))
            pre_removed += 1
        else:
            to_google.append(p)

    print("=" * 56)
    print("  JUTAWANPRO - TAPISAN AGEN")
    print("=" * 56)
    if pre_removed:
        print(f"{pre_removed} listing dibuang terus (nombor agen sudah dikenali).")
    if not to_google:
        print("Tiada nombor baharu untuk disemak. Selesai.")
        _pause()
        return

    print(f"{len(to_google)} nombor akan disemak melalui carian Google.")
    print("Jika Google minta pengesahan (CAPTCHA), selesaikan dalam browser,")
    print("kemudian tekan Enter di tetingkap ini untuk sambung.\n")

    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    removed = 0
    kept = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False, timeout=30000)
        page = browser.new_page()
        page.set_default_timeout(12000)

        for i, p in enumerate(to_google, start=1):
            phone = (p.get("phone") or "").strip()
            title = p.get("title") or ""
            nrm = repo.norm_phone(phone)
            url = "https://www.google.com/search?q=" + quote(f'"{phone}"')
            print(f"[{i}/{len(to_google)}] {phone}", end="  ")

            is_agent, term = False, ""
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1500)
                text = page.locator("body").inner_text()

                if _has_captcha(text):
                    # Tiada stdin dalam build windowed - jangan guna input().
                    # Tetingkap Chromium kelihatan: pengguna selesaikan CAPTCHA di situ,
                    # kita pantau halaman sehingga ia hilang (maks ~3 minit).
                    print("   Google minta pengesahan (CAPTCHA). Selesaikan dalam "
                          "tetingkap browser; ia akan sambung sendiri...")
                    solved = False
                    for _ in range(60):
                        page.wait_for_timeout(3000)
                        try:
                            text = page.locator("body").inner_text()
                        except Exception:
                            continue
                        if not _has_captcha(text):
                            solved = True
                            break
                    if not solved:
                        print("(CAPTCHA tidak selesai dalam masa - dilangkau, tak dipadam)")
                        continue

                is_agent, term = classify(text)
            except PWTimeout:
                print("(tamat masa - dilangkau, tak dipadam)")
                continue
            except Exception as e:
                print(f"(ralat: {e} - dilangkau)")
                continue

            if is_agent:
                repo.record_agent_number(nrm, phone, title, term)
                repo.remove_prospect_as_agent(p["id"], p.get("listing_id"))
                removed += 1
                print(f"-> AGEN ({term}) : listing dipadam")
            else:
                repo.mark_prospect_checked(p["id"])
                kept += 1
                print("-> owner : disimpan")

            page.wait_for_timeout(800)

        browser.close()

    print("\n" + "-" * 56)
    print(f"Selesai. Owner disimpan: {kept}  |  Agen dibuang: {removed + pre_removed}")
    print("-" * 56)
    _pause()


def _pause():
    """Tunggu pengguna sebelum tutup. Dalam build windowed tiada stdin, jadi
    input() membangkitkan RuntimeError/OSError - tangkap semua dan langkau."""
    try:
        input("\nTekan Enter untuk tutup tetingkap ini...")
    except Exception:
        # Tiada konsol interaktif - biar tetingkap tutup sendiri.
        pass


if __name__ == "__main__":
    run_agent_check()
