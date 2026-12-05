"""Telegram notice after a scrape.
    python notify.py admin    -> admin chat now (also writes the agents' text to $GITHUB_OUTPUT)
    python notify.py agents   -> agents group (the workflow runs it 60 minutes later)
    python notify.py failed   -> admin chat: the scrape failed
Secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_CHAT, TELEGRAM_AGENTS_CHAT. Missing -> skipped."""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))


def send(chat, text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not chat:
        print("Telegram belum diset - dilangkau.")
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
        print("Telegram:", "OK" if json.load(r).get("ok") else "gagal")


def load_summary():
    try:
        return json.load(open(os.path.join(ROOT, "summary.json"), encoding="utf-8"))
    except Exception:
        return {}


def summary_text():
    s = load_summary()
    n = int(s.get("new") or 0)
    if not n:
        return ""
    parts = ", ".join(f"{k} {v}" for k, v in sorted((s.get("by_region") or {}).items(), key=lambda x: -x[1]))
    return (f"Veltara: {n} listing owner baru dari Mudah.my" + (f" ({parts})" if parts else "") +
            ".\nBuka Veltara > 1. Owner Listing untuk WhatsApp owner.")


def main(who):
    if who == "failed":
        url = f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
        send(os.environ.get("TELEGRAM_ADMIN_CHAT", ""), "Veltara: scraper GAGAL pada " + datetime.now().strftime("%d/%m %I:%M %p") + ".\n" + url)
        return 0
    if who == "agents":
        text = os.environ.get("AGENTS_TEXT", "").strip()
        if text:
            send(os.environ.get("TELEGRAM_AGENTS_CHAT", ""), text)
        return 0
    text = summary_text()
    s = load_summary()
    if s.get("sync_error"):
        # The listings never reached Veltara: tell the admin, not the agents.
        send(os.environ.get("TELEGRAM_ADMIN_CHAT", ""), "Veltara: AMARAN - " + str(s.get("new") or 0) +
             " listing baru TIDAK sampai ke Veltara (sync ke Supabase gagal).\n" + str(s["sync_error"])[:300])
        text = ""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("agents_text<<EOF_VELTARA\n" + text + "\nEOF_VELTARA\n")
    s = load_summary()
    warn = ("\n\nAmaran: Mudah.my menyekat larian ini (" + str(s.get("block_pages")) +
            " kali), jadi ia berhenti awal. Larian seterusnya akan cuba lagi.") if s.get("blocked") else ""
    if s.get("time_up"):
        warn += "\n\nNota: had masa larian dicapai, jadi sebahagian kawasan tidak sempat diimbas kali ini."
    if not text and not warn:
        print("Tiada listing baru - tiada notifikasi.")
        return 0
    send(os.environ.get("TELEGRAM_ADMIN_CHAT", ""), "[ADMIN - 1 jam sebelum ejen]\n" + (text or "Veltara: tiada listing baru.") + warn)
    return 0


if __name__ == "__main__":
    sys.exit(main((sys.argv[1:] or ["admin"])[0]))
