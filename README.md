# Veltara scraper (GitHub Actions)

Generated from the `jutawanpro` repo by `tools/export_cloud_scraper.py` - edit there, not here.

Runs the Mudah.my scraper every 12 hours (8 am and 8 pm Malaysia time) on GitHub's
servers, then sends the results to the Google Sheet and Supabase, exactly like the
desktop app's auto scraper.

- Run now: Actions tab > Veltara scraper > Run workflow.
- Log of each run: open the run > Artifacts > scraper-log.
- Change negeri / filters: Settings > Secrets and variables > Actions > Variables
  (`SCRAPER_REGIONS` e.g. `KL,SELANGOR`; `SCRAPER_DEAL`, `SCRAPER_TYPE`, `SCRAPER_AGE`, `SCRAPER_MIN_PRICE`).
- Secrets: `VELTARA_USER`, `VELTARA_PASSWORD` (agent account the bot signs in with),
  `SHEET_WEBHOOK_URL`, `SHEET_SECRET`.
- Telegram (optional): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT` (told at once),
  `TELEGRAM_AGENTS_CHAT` (told 60 minutes later). The admin is also told if a run fails.
- This repo is public: owner phone numbers never reach the job log; the log is shown
  and saved with phone numbers masked (`mask_log.py`).
