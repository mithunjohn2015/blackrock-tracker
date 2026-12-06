#!/usr/bin/env python3
"""Daily job: download iShares holdings + SEC 13D/13G list into data/ (read by the web app).
Writes data/<ETF>/<as_of>.json, data/index.json, data/filings.json, data/status.json.
One failing source never stops the others."""
import json, os, re, sys, time
from html import unescape
from urllib.parse import urljoin
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def find_download_link(html, base_url):
    """The 'Download holdings' link on an iShares fund page (a .ajax URL with fileType=csv)."""
    pat = r'(?:href|data-href)=["\']([^"\']*fileType=csv[^"\']*)["\']'
    for m in re.finditer(pat, html):
        href = unescape(m.group(1))
        if "dataType=fund" in href or "holdings" in href.lower():
            return urljoin(base_url, href)
    return None


def fetch_etfs(cfg, data_dir, errors):
    for etf, url in cfg["etfs"].items():
        text = ""
        try:
            text = tracker.http_get(url).decode("utf-8", "replace")
            if text.lstrip().lower().startswith(("<!doctype html", "<html")):
                link = find_download_link(text, url)  # got the fund page: follow its own download link
                if not link:
                    raise ValueError("got the fund web page and found no holdings download link in it")
                text = tracker.http_get(link).decode("utf-8", "replace")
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
            if text.lstrip().lower().startswith(("<!doctype html", "<html")):
                k = text.find("fileType")
                snip = " ".join(text[max(0, k - 150):k + 200].split()) if k >= 0 else snip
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



def _num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def parse_doc(text):
    """Pull BlackRock's stake out of a Schedule 13G/13D document (EDGAR XML, or older HTML/text)."""
    def tag(pat):
        m = re.search(r"<(?:\w+:)?(?:%s)\b[^>]*>\s*([^<]+?)\s*</" % pat, text, re.I)
        return m.group(1) if m else None
    pct = _num(tag(r"classPercent|percentOfClass|percentClass\w*"))
    sh = _num(tag(r"\w*aggregate\w*(?:shares|amount)\w*"))
    issuer = tag(r"issuerName")
    icik = tag(r"issuerCik")
    cusip = tag(r"issuerCusip\w*|cusip\w*")
    if pct is None or sh is None:  # older text/HTML filings
        plain = unescape(re.sub(r"<[^>]+>", " ", text))
        if pct is None:
            m = re.search(r"percent of class[^0-9]{0,250}?([0-9]+(?:\.[0-9]+)?)\s*%", plain, re.I | re.S)
            pct = _num(m.group(1)) if m else None
        if sh is None:
            m = re.search(r"aggregate amount beneficially owned[^0-9]{0,250}?([0-9][0-9,]*)", plain, re.I | re.S)
            sh = _num(m.group(1)) if m else None
    return dict(pct=pct, shares=sh, issuer=issuer, icik=(icik or "").lstrip("0") or None,
                cusip=(cusip or "").replace(" ", "").upper() or None)


def enrich(f, notes):
    """Fetch the filing's main document and record the stake size."""
    f["tried"] = True; f["v"] = 2
    doc = re.sub(r"^xsl[^/]*/", "", f.get("doc") or "")  # raw XML instead of the rendered page
    if not doc:
        notes.append(f"{f['accession']}: no document name"); return
    url = f"https://www.sec.gov/Archives/edgar/data/{int(f['cik'])}/{f['accession'].replace('-', '')}/{doc}"
    try:
        d = parse_doc(tracker.http_get(url).decode("utf-8", "replace"))
    except Exception as e:
        notes.append(f"{f['accession']}: {e}"); return
    if d["pct"] is None and d["shares"] is None:
        notes.append(f"{f['accession']}: no stake found in {doc}")
    f.update({k: v for k, v in d.items() if v is not None})
    if d["issuer"] and not f.get("subject"):
        f["subject"] = d["issuer"]


def issuer_key(f):
    return f.get("cusip") or f.get("icik") or re.sub(r"[^a-z0-9]", "", (f.get("subject") or "").lower()) or None


def is_fund(f):
    n = (f.get("subject") or "").lower()
    return n.startswith("ishares") or " etf" in n or n.endswith(" etf")


def add_direction(filings):
    """Compare each filing with BlackRock's previous filing for the same security.
    dir: up / down / same / first / exit (stake now 0, i.e. below 5%) / etf (BlackRock's own fund)."""
    last = {}
    for f in sorted(filings, key=lambda x: (x["filed"], x["accession"])):
        for k in ("dir", "prev_pct", "prev_shares", "new"):
            f.pop(k, None)
        if f.get("pct") is None and f.get("shares") is None:
            continue
        if is_fund(f):
            f["dir"] = "etf"; continue
        k = issuer_key(f)
        if k is None:
            continue
        prev = last.get(k)
        zero = (f.get("pct") == 0) or (f.get("pct") is None and f.get("shares") == 0)
        if prev is not None:
            f["prev_pct"], f["prev_shares"] = prev.get("pct"), prev.get("shares")
        if zero:
            f["dir"] = "exit"
        elif prev is None:
            f["dir"] = "first"
        else:
            both_sh = f.get("shares") is not None and prev.get("shares") is not None
            a, b = (f["shares"], prev["shares"]) if both_sh else (f.get("pct"), prev.get("pct"))
            f["dir"] = "same" if a is None or b is None or a == b else "up" if a > b else "down"
            if f["dir"] == "up" and (prev.get("pct") == 0 or prev.get("shares") == 0):
                f["new"] = True
        last[k] = f


def fetch_filings(cfg, data_dir, errors, days=400, max_new=80, max_enrich=150):
    path = os.path.join(data_dir, "filings.json")
    known = {f["accession"]: f for f in (json.load(open(path)) if os.path.exists(path) else [])}
    since = (date.today() - timedelta(days=days)).isoformat()
    forms = {f.upper() for f in cfg["forms"]}
    new = 0
    for cik in cfg["cik"]:
        try:
            js = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
            for f in tracker.parse_submissions(js, forms, since):
                k = known.get(f["accession"])
                if k is not None:  # saved by an older version without its document name: fill in and retry
                    if not k.get("doc") and f.get("doc"):
                        k["doc"] = f["doc"]
                        if k.get("pct") is None and k.get("shares") is None:
                            k["tried"] = False
                    continue
                if new >= max_new:
                    continue
                f["subject"] = tracker.fetch_subject(f); new += 1; time.sleep(0.2)
                known[f["accession"]] = f
        except Exception as e:
            errors.append(f"filings {cik}: {e}"); print(f"filings {cik}: FAILED {e}", file=sys.stderr)
    notes, todo = [], [f for f in known.values() if not f.get("tried") or f.get("v") != 2]
    todo.sort(key=lambda f: f["filed"], reverse=True)
    for f in todo[:max_enrich]:
        enrich(f, notes); time.sleep(0.2)
    out = sorted(known.values(), key=lambda f: f["filed"], reverse=True)[:1500]
    add_direction(out)
    write_json(path, out)
    got = sum(1 for f in out if f.get("pct") is not None or f.get("shares") is not None)
    print(f"filings: {new} new, {len(out)} kept, {got} with stake data, {len(notes)} notes")
    return {"filings": len(out), "with_stake": got, "with_cusip": sum(1 for f in out if f.get("cusip")), "notes": notes[:5]}


def main(data_dir="data"):
    cfg = json.load(open(os.path.join(data_dir, "config.json")))
    errors = []
    fetch_etfs(cfg, data_dir, errors)
    build_index(data_dir)
    info = fetch_filings(cfg, data_dir, errors) or {}
    write_json(os.path.join(data_dir, "status.json"), {"updated": date.today().isoformat(), "errors": errors, **info})


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data")
