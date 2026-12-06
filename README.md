# BlackRock Tracker

Phone-friendly web app (installable PWA) to track changes in BlackRock/iShares holdings and 13F filings. Import iShares holdings CSVs daily; data stays in your browser.

## Automation
`.github/workflows/daily.yml` runs `scripts/fetch.py` on weekdays and commits BlackRock 13D/13G filings to `data/`. iShares holdings are NOT fetched or stored here; the app downloads them directly in the user's browser. The app reads them automatically.
- Optional: add a repo secret `TRACKER_CONTACT` ("Your Name you@example.com") — the SEC asks for a contact.
- Run it now: Actions tab, "Daily BlackRock data", Run workflow.
