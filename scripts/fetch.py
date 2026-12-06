#!/usr/bin/env python3
"""Daily job: download iShares holdings + SEC 13D/13G list into data/ (read by the web app).
Writes data/<ETF>/<as_of>.json, data/index.json, data/filings.json, data/status.json.
One failing source never stops the others."""
import json, os, sys, time
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def fetch_etfs(cfg, data_dir, errors):
    for etf, url in cfg["etfs"].items():
        text = ""
        try:
            text = tracker.http_get(url).decode("utf-8", "replace")
            as_of, rows = tracker.parse_ishares_csv(text)
            if not rows:
                raise ValueError("no rows parsed")
            path = os.path.join(data_dir, etf, f"{as_of}.json")
            if not os.path.exists(path):  # as-of date unchanged on weekends/holidays
                write_json(path, {"asOf": as_of, "rows": [[r["ticker"], r["name"], r["shares"], r["market_value"]] for r in rows]})
                print(f"{etf}: saved {len(rows)} holdings for {as_of}")
            else:
                print(f"{etf}: {as_of} already stored")
        except Exception as e:
            snip = " ".join(text.split())[:160]
            msg = f"{etf}: {e}" + (f" | got {len(text)} chars starting: {snip}" if text else "")
            errors.append(msg); print(msg, file=sys.stderr)


def build_index(data_dir):
    idx = {}
    for etf in sorted(os.listdir(data_dir)):
        p = os.path.join(data_dir, etf)
        if os.path.isdir(p):
            ds = sorted(f[:-5] for f in os.listdir(p) if f.endswith(".json"))
            if ds:
                idx[etf] = ds
    write_json(os.path.join(data_dir, "index.json"), idx)


def fetch_filings(cfg, data_dir, errors, days=90, max_new=30):
    path = os.path.join(data_dir, "filings.json")
    known = {f["accession"]: f for f in (json.load(open(path)) if os.path.exists(path) else [])}
    since = (date.today() - timedelta(days=days)).isoformat()
    forms = {f.upper() for f in cfg["forms"]}
    new = 0
    for cik in cfg["cik"]:
        try:
            js = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
            for f in tracker.parse_submissions(js, forms, since):
                if f["accession"] in known or new >= max_new:
                    continue
                f["subject"] = tracker.fetch_subject(f); new += 1; time.sleep(0.2)
                known[f["accession"]] = f
        except Exception as e:
            errors.append(f"filings {cik}: {e}"); print(f"filings {cik}: FAILED {e}", file=sys.stderr)
    out = sorted(known.values(), key=lambda f: f["filed"], reverse=True)[:300]
    write_json(path, out); print(f"filings: {new} new, {len(out)} kept")


def main(data_dir="data"):
    cfg = json.load(open(os.path.join(data_dir, "config.json")))
    errors = []
    fetch_etfs(cfg, data_dir, errors)
    build_index(data_dir)
    fetch_filings(cfg, data_dir, errors)
    write_json(os.path.join(data_dir, "status.json"), {"updated": date.today().isoformat(), "errors": errors})


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data")
