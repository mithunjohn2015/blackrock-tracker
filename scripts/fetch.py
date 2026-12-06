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
    except Exception as e:  # temporary SEC error: try again on later runs (up to 3 times)
        notes.append(f"{f['accession']}: {e}")
        f["err"] = f.get("err", 0) + 1
        if f["err"] < 3:
            f["tried"] = False
        return
    if d["pct"] is None and d["shares"] is None:
        notes.append(f"{f['accession']}: no stake found in {doc}")
    f.update({k: v for k, v in d.items() if v is not None})
    if d["issuer"] and not f.get("subject"):
        f["subject"] = d["issuer"]
    if not f.get("subject"):
        f["subject"] = tracker.fetch_subject(f)


def issuer_key(f):
    return f.get("icik") or f.get("cusip") or re.sub(r"[^a-z0-9]", "", (f.get("subject") or "").lower()) or None


def is_fund(f):
    n = (f.get("subject") or "").lower()
    return n.startswith("ishares") or " etf" in n or n.endswith(" etf")


def add_direction(filings):
    """Compare each filing with BlackRock's previous filing for the same security.
    dir: up / down / same / first / exit (stake now 0, i.e. below 5%) / etf (BlackRock's own fund)."""
    last = {}
    def first_word(f):
        w = re.sub(r"[^a-z0-9 ]", " ", (f.get("subject") or "").lower()).split()
        return w[0] if w else None
    def zero_of(f):
        return (f.get("pct") == 0) or (f.get("pct") is None and f.get("shares") == 0)
    # same day, same company: one filing at 0% and another with a stake = restructure / new security, not a real exit
    groups = {}
    for f in filings:
        if f.get("pct") is None and f.get("shares") is None:
            continue
        for key in (f.get("icik"), first_word(f)):
            if key:
                groups.setdefault((key, f["filed"]), []).append(f)
    switch = {id(f) for g in groups.values() if any(zero_of(x) for x in g) and any(not zero_of(x) for x in g) for f in g if zero_of(f)}
    for f in sorted(filings, key=lambda x: (x["filed"], x["accession"])):
        for k in ("dir", "prev_pct", "prev_shares", "new", "split"):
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
        if id(f) in switch:
            f["dir"] = "switch"; continue  # neutral: doesn't reset the company's history
        if zero:
            f["dir"] = "exit"
        elif prev is None:
            f["dir"] = "first"
        else:
            both_sh = f.get("shares") is not None and prev.get("shares") is not None
            a, b = (f["shares"], prev["shares"]) if both_sh else (f.get("pct"), prev.get("pct"))
            if both_sh and f.get("pct") and prev.get("pct") and prev["shares"] and f["shares"]:
                r_sh, r_pct = f["shares"] / prev["shares"], f["pct"] / prev["pct"]
                if max(r_sh / r_pct, r_pct / r_sh) > 1.5:  # shares moved far more than the % stake: stock split
                    a, b = f["pct"], prev["pct"]; f["split"] = True
            f["dir"] = "same" if a is None or b is None or a == b else "up" if a > b else "down"
            if f["dir"] == "up" and (prev.get("pct") == 0 or prev.get("shares") == 0):
                f["new"] = True
        last[k] = f


def fetch_watch(cfg, known, data_dir, errors):
    """Always find BlackRock's 13D/13G filings about watched companies, however old.
    Uses each company's own SEC listing, then reads each filing header to see who filed it."""
    import probe
    watch = cfg.get("watch") or {}
    since = cfg.get("watch_since", "2022-01-01")
    cache_path = os.path.join(data_dir, "watch_cache.json")
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    added = 0
    names = {}
    for tick, cik in watch.items():
        try:
            for js in probe.listings(cik, since):
                names.setdefault(tick, js.get("name"))
                rec = js.get("filings", {}).get("recent", {})
                for i, form in enumerate(rec.get("form", [])):
                    up = form.upper()
                    if not ("13G" in up or "13D" in up) or rec["filingDate"][i] < since:
                        continue
                    acc = rec["accessionNumber"][i]
                    if acc in known or acc in cache:
                        continue
                    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}.txt"
                    try:
                        filers = probe.parse_filers(tracker.http_get(url, {"Range": "bytes=0-12000"}).decode("utf-8", "replace"))
                    except Exception as e:
                        errors.append(f"watch {tick} {acc}: {e}"); continue
                    time.sleep(0.2)
                    is_br = any("blackrock" in (x["name"] or "").lower() for x in filers)
                    cache[acc] = 1 if is_br else 0
                    if is_br:
                        docs = rec.get("primaryDocument", [])
                        known[acc] = dict(accession=acc, cik=str(cik).zfill(10), form=form, filed=rec["filingDate"][i],
                                          doc=docs[i] if i < len(docs) else "", subject=(js.get("name") or tick), watch=tick,
                                          url=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}-index.htm")
                        added += 1
        except Exception as e:
            errors.append(f"watch {tick}: {e}")
    write_json(cache_path, cache)
    cfg["_watch_names"] = names
    return added


def fetch_filings(cfg, data_dir, errors, days=400, max_new=3000, max_enrich=400):
    path = os.path.join(data_dir, "filings.json")
    known = {f["accession"]: f for f in (json.load(open(path)) if os.path.exists(path) else [])}
    since = (date.today() - timedelta(days=days)).isoformat()
    forms = {f.upper() for f in cfg["forms"]}
    new = 0
    for cik in cfg["cik"]:
        try:
            js = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
            lists = [js]
            for ext in js.get("filings", {}).get("files", []):  # older filings live in extra files
                if ext.get("filingTo", "9999") >= since:
                    try:
                        old = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/{ext['name']}"))
                        lists.append({"cik": js.get("cik"), "filings": {"recent": old}}); time.sleep(0.2)
                    except Exception as e:
                        errors.append(f"filings list {ext.get('name')}: {e}")
            for f in (x for l in lists for x in tracker.parse_submissions(l, forms, since)):
                k = known.get(f["accession"])
                if k is not None:  # saved by an older version without its document name: fill in and retry
                    if not k.get("doc") and f.get("doc"):
                        k["doc"] = f["doc"]
                        if k.get("pct") is None and k.get("shares") is None:
                            k["tried"] = False
                    continue
                if new >= max_new:
                    continue
                f["subject"] = ""; new += 1  # name comes from the document itself (see enrich)
                known[f["accession"]] = f
        except Exception as e:
            errors.append(f"filings {cik}: {e}"); print(f"filings {cik}: FAILED {e}", file=sys.stderr)
    watched = fetch_watch(cfg, known, data_dir, errors)
    notes, todo = [], [f for f in known.values() if not f.get("tried") or f.get("v") != 2]
    todo.sort(key=lambda f: f["filed"], reverse=True)
    for f in todo[:max_enrich]:
        enrich(f, notes); time.sleep(0.2)
    out = sorted(known.values(), key=lambda f: f["filed"], reverse=True)[:4000]
    add_direction(out)
    write_json(path, out)
    got = sum(1 for f in out if f.get("pct") is not None or f.get("shares") is not None)
    print(f"filings: {new} new, {len(out)} kept, {got} with stake data, {len(notes)} notes")
    return {"filings": len(out), "watched_added": watched, "watch_names": cfg.get("_watch_names", {}), "with_stake": got, "with_cusip": sum(1 for f in out if f.get("cusip")), "notes": notes[:5]}


def main(data_dir="data"):
    cfg = json.load(open(os.path.join(data_dir, "config.json")))
    errors = []
    resolved = None
    try:
        import watch
        resolved = watch.resolve(cfg, data_dir, errors)           # tickers -> company IDs
        cfg["_cusips"] = watch.derive_cusips(cfg, resolved, errors, parse_doc, data_dir)  # -> security IDs
    except Exception as e:
        errors.append(f"watch setup: {e}")
    fetch_etfs(cfg, data_dir, errors)
    build_index(data_dir)
    info = fetch_filings(cfg, data_dir, errors) or {}
    try:
        import f13
        flist = json.load(open(os.path.join(data_dir, "filings.json")))
        info.update(f13.run(cfg, flist, data_dir, errors))
        info.update(f13.run(cfg, flist, data_dir, errors))  # second pass redoes any ticker re-matched by name in the first
    except Exception as e:
        errors.append(f"13F: {e}")
    write_json(os.path.join(data_dir, "status.json"), {"updated": date.today().isoformat(), "errors": errors, "unresolved": (resolved or {}).get("unresolved", {}), **info})


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data")
