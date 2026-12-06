#!/usr/bin/env python3
"""BlackRock activity tracker.

Sources
  1. iShares daily ETF holdings  -> snapshot each day, diff share counts (buys/sells)
  2. SEC EDGAR Schedule 13D/13G  -> new/changed >5% stakes filed by BlackRock

Usage
  python tracker.py snapshot                 # download today's holdings for configured ETFs
  python tracker.py diff IVV                 # compare the two latest snapshots
  python tracker.py diff IVV --from 2026-11-01 --to 2026-12-04
  python tracker.py diff IVV --days 30       # monthly view: latest vs ~30 days earlier
  python tracker.py filings --days 30        # recent 13D/13G filings by BlackRock
  python tracker.py report --days 1          # snapshot + diffs + filings, as markdown

Set TRACKER_CONTACT="Your Name you@example.com" -- SEC requires a contact in the User-Agent.
"""
import argparse, csv, io, json, os, re, sqlite3, sys, time
import urllib.request
from datetime import date, datetime, timedelta

DB_PATH = os.environ.get("TRACKER_DB", "tracker.db")
CONFIG_PATH = os.environ.get("TRACKER_CONFIG", "config.json")

DEFAULT_CONFIG = {
    # ticker -> iShares holdings CSV URL. IVV/IWM URLs are from the iShares site's
    # "Download holdings" links; verify them (and add more) by copying the link from each fund page.
    "etfs": {
        "IVV": "https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf/1467271812596.ajax?fileType=csv&fileName=IVV_holdings&dataType=fund",
        "IWM": "https://www.ishares.com/us/products/239710/ishares-russell-2000-etf/1467271812596.ajax?fileType=csv&fileName=IWM_holdings&dataType=fund",
    },
    # BlackRock, Inc. filer CIKs on EDGAR (old and post-2024 entity). Add others as needed.
    "cik": ["0001364742", "0002012383"],
    "forms": ["SC 13G", "SC 13G/A", "SC 13D", "SC 13D/A",
              "SCHEDULE 13G", "SCHEDULE 13G/A", "SCHEDULE 13D", "SCHEDULE 13D/A"],
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        cfg.update(json.load(open(CONFIG_PATH)))
    return cfg


def http_get(url, headers=None, retries=3):
    ua = os.environ.get("TRACKER_CONTACT", "blackrock-tracker (set TRACKER_CONTACT)")
    req = urllib.request.Request(url, headers={"User-Agent": ua, **(headers or {})})
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(2 ** i)


# ---------- iShares parsing ----------
def _num(s):
    s = (s or "").strip().replace(",", "")
    if s in ("", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_ishares_csv(text):
    """Return (as_of_date_iso, rows). Rows: dict(ticker,name,sector,asset_class,shares,market_value,weight)."""
    text = text.lstrip("﻿")
    lines = text.splitlines()
    as_of = None
    for ln in lines[:15]:
        m = re.match(r'\s*"?Fund Holdings as of"?\s*,\s*"?([^"]+?)"?\s*,*\s*$', ln)
        if m:
            as_of = datetime.strptime(m.group(1).strip(), "%b %d, %Y").date().isoformat()
            break
    hdr = next((i for i, ln in enumerate(lines) if ln.startswith("Ticker,") or ln.startswith('"Ticker"')), None)
    if as_of is None or hdr is None:
        raise ValueError("Unrecognised iShares holdings format (no as-of date or header row)")
    rows = []
    for r in csv.DictReader(io.StringIO("\n".join(lines[hdr:]))):
        t = (r.get("Ticker") or "").strip()
        if not t or r.get("Quantity") is None:  # footer disclaimers
            continue
        shares = _num(r.get("Quantity"))
        if shares is None:
            continue
        rows.append(dict(ticker=t, name=(r.get("Name") or "").strip(),
                         sector=(r.get("Sector") or "").strip(),
                         asset_class=(r.get("Asset Class") or "").strip(),
                         shares=shares, market_value=_num(r.get("Market Value")),
                         weight=_num(r.get("Weight (%)"))))
    return as_of, rows


# ---------- storage ----------
def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS holdings(
        etf TEXT, as_of TEXT, ticker TEXT, name TEXT, sector TEXT, asset_class TEXT,
        shares REAL, market_value REAL, weight REAL, PRIMARY KEY(etf, as_of, ticker, name))""")
    con.execute("""CREATE TABLE IF NOT EXISTS filings(
        accession TEXT PRIMARY KEY, cik TEXT, form TEXT, filed TEXT, subject TEXT, url TEXT)""")
    return con


def store_snapshot(con, etf, as_of, rows):
    con.execute("DELETE FROM holdings WHERE etf=? AND as_of=?", (etf, as_of))
    con.executemany("INSERT OR REPLACE INTO holdings VALUES(?,?,?,?,?,?,?,?,?)",
                    [(etf, as_of, r["ticker"], r["name"], r["sector"], r["asset_class"],
                      r["shares"], r["market_value"], r["weight"]) for r in rows])
    con.commit()


def cmd_snapshot(args):
    cfg, con = load_config(), db()
    for etf in (args.etfs or cfg["etfs"]):
        url = cfg["etfs"].get(etf)
        if not url:
            print(f"{etf}: no URL in config", file=sys.stderr); continue
        try:
            as_of, rows = parse_ishares_csv(http_get(url).decode("utf-8", "replace"))
        except Exception as e:
            print(f"{etf}: FAILED {e}", file=sys.stderr); continue
        store_snapshot(con, etf, as_of, rows)
        print(f"{etf}: stored {len(rows)} holdings as of {as_of}")


# ---------- diff ----------
def load_snapshot(con, etf, as_of):
    out = {}
    for t, n, sh, mv in con.execute(
            "SELECT ticker,name,shares,market_value FROM holdings WHERE etf=? AND as_of=?", (etf, as_of)):
        out[(t, n)] = (sh, mv)
    return out


def diff_snapshots(old, new):
    """Per-holding share change. Returns list of dicts sorted by abs(market value change) desc.
    Note: for index ETFs most share changes are creation/redemption (investor flows), not discretionary."""
    res = []
    for key in set(old) | set(new):
        o_sh, _ = old.get(key, (0.0, None))
        n_sh, n_mv = new.get(key, (0.0, None))
        d = n_sh - o_sh
        if d == 0:
            continue
        price = (n_mv / n_sh) if n_sh and n_mv else None
        if price is None and o_sh and old[key][1]:
            price = old[key][1] / o_sh
        status = "NEW" if key not in old else "EXITED" if key not in new else ("BUY" if d > 0 else "SELL")
        res.append(dict(ticker=key[0], name=key[1], status=status, old=o_sh, new=n_sh,
                        delta=d, pct=(d / o_sh * 100) if o_sh else None,
                        value=(d * price) if price else None))
    res.sort(key=lambda r: abs(r["value"] or 0), reverse=True)
    return res


def pick_dates(con, etf, frm, to, days):
    dates = [r[0] for r in con.execute(
        "SELECT DISTINCT as_of FROM holdings WHERE etf=? ORDER BY as_of", (etf,))]
    if len(dates) < 2:
        raise SystemExit(f"Need at least 2 snapshots for {etf}; have {len(dates)}. Run `snapshot` on different days.")
    new = to or dates[-1]
    if frm:
        old = frm
    elif days:
        target = (date.fromisoformat(new) - timedelta(days=days)).isoformat()
        older = [d for d in dates if d <= target]
        old = older[-1] if older else dates[0]
    else:
        old = [d for d in dates if d < new][-1]
    for d in (old, new):
        if d not in dates:
            raise SystemExit(f"No snapshot for {d}. Available: {dates[0]} .. {dates[-1]}")
    return old, new


def fmt_money(v):
    return "n/a" if v is None else f"{v/1e6:+,.1f}M"


def render_diff(etf, old_d, new_d, diffs, top):
    out = [f"### {etf}: {old_d} -> {new_d}  ({len(diffs)} changed positions)", "",
           "| Status | Ticker | Name | Shares chg | % chg | ~Value chg |", "|---|---|---|---:|---:|---:|"]
    for r in diffs[:top]:
        pct = "new" if r["pct"] is None else f"{r['pct']:+.2f}%"
        out.append(f"| {r['status']} | {r['ticker']} | {r['name'][:32]} | {r['delta']:+,.0f} | {pct} | {fmt_money(r['value'])} |")
    return "\n".join(out)


def cmd_diff(args):
    con = db()
    old_d, new_d = pick_dates(con, args.etf, args.frm, args.to, args.days)
    diffs = diff_snapshots(load_snapshot(con, args.etf, old_d), load_snapshot(con, args.etf, new_d))
    print(render_diff(args.etf, old_d, new_d, diffs, args.top))


# ---------- EDGAR 13D/13G ----------
def parse_submissions(js, forms, since):
    rec = js.get("filings", {}).get("recent", {})
    cik = str(js.get("cik", "")).zfill(10)
    out = []
    for i, form in enumerate(rec.get("form", [])):
        filed = rec["filingDate"][i]
        if form.upper() in forms and filed >= since:
            acc = rec["accessionNumber"][i]
            docs = rec.get("primaryDocument", [])
            out.append(dict(accession=acc, cik=cik, form=form, filed=filed,
                            doc=docs[i] if i < len(docs) else "",
                            url=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}-index.htm"))
    return out


def parse_subject(header_text):
    """Subject company name from an EDGAR SGML submission header."""
    m = re.search(r"SUBJECT COMPANY:.*?COMPANY CONFORMED NAME:\s*(.+)", header_text, re.S)
    return m.group(1).split("\n")[0].strip() if m else ""


def fetch_subject(f):
    acc = f["accession"]
    url = f"https://www.sec.gov/Archives/edgar/data/{int(f['cik'])}/{acc.replace('-', '')}/{acc}.txt"
    try:
        return parse_subject(http_get(url, {"Range": "bytes=0-6000"}).decode("utf-8", "replace"))
    except Exception:
        return ""


def cmd_filings(args, quiet=False):
    cfg, con = load_config(), db()
    since = (date.today() - timedelta(days=args.days)).isoformat()
    forms = {f.upper() for f in cfg["forms"]}
    new = []
    for cik in cfg["cik"]:
        try:
            js = json.loads(http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
        except Exception as e:
            print(f"CIK {cik}: FAILED {e}", file=sys.stderr); continue
        for f in parse_submissions(js, forms, since):
            if con.execute("SELECT 1 FROM filings WHERE accession=?", (f["accession"],)).fetchone():
                continue
            f["subject"] = fetch_subject(f)
            time.sleep(0.2)  # SEC fair-access limit is 10 req/s
            con.execute("INSERT INTO filings VALUES(?,?,?,?,?,?)",
                        (f["accession"], f["cik"], f["form"], f["filed"], f["subject"], f["url"]))
            new.append(f)
    con.commit()
    rows = con.execute("SELECT filed,form,subject,url FROM filings WHERE filed>=? ORDER BY filed DESC", (since,)).fetchall()
    lines = [f"### BlackRock 13D/13G filings since {since} ({len(new)} new)", "",
             "| Filed | Form | Subject company | Link |", "|---|---|---|---|"]
    lines += [f"| {a} | {b} | {c or '?'} | {d} |" for a, b, c, d in rows]
    print("\n".join(lines))


def cmd_report(args):
    cmd_snapshot(argparse.Namespace(etfs=None))
    con = db()
    for etf in load_config()["etfs"]:
        try:
            o, n = pick_dates(con, etf, None, None, args.days if args.days > 1 else None)
        except SystemExit as e:
            print(e); continue
        print(); print(render_diff(etf, o, n, diff_snapshots(load_snapshot(con, etf, o), load_snapshot(con, etf, n)), args.top))
    print(); cmd_filings(argparse.Namespace(days=max(args.days, 7)))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot"); s.add_argument("etfs", nargs="*"); s.set_defaults(fn=cmd_snapshot)
    d = sub.add_parser("diff"); d.add_argument("etf")
    d.add_argument("--from", dest="frm"); d.add_argument("--to"); d.add_argument("--days", type=int)
    d.add_argument("--top", type=int, default=25); d.set_defaults(fn=cmd_diff)
    f = sub.add_parser("filings"); f.add_argument("--days", type=int, default=30); f.set_defaults(fn=cmd_filings)
    r = sub.add_parser("report"); r.add_argument("--days", type=int, default=1)
    r.add_argument("--top", type=int, default=15); r.set_defaults(fn=cmd_report)
    a = p.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
