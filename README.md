# BlackRock Tracker

Phone-friendly web app (installable PWA) to track changes in BlackRock/iShares holdings and 13F filings. Import iShares holdings CSVs daily; data stays in your browser.

## Automation
`.github/workflows/daily.yml` runs `scripts/fetch.py` on weekdays and commits iShares holdings snapshots and BlackRock 13D/13G filings to `data/`. The app reads them automatically.
- Add more ETFs in `data/config.json` (paste the "Download holdings" link from the fund page).
- Optional: add a repo secret `TRACKER_CONTACT` ("Your Name you@example.com") — the SEC asks for a contact.
- Run it now: Actions tab, "Daily BlackRock data", Run workflow.
