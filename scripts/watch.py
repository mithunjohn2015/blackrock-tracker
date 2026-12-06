#!/usr/bin/env python3
"""Turn a plain list of tickers into SEC company IDs (CIK) and security IDs (CUSIP).
- CIK: SEC's official ticker list (https://www.sec.gov/files/company_tickers.json)
- CUSIP: config override, else read from recent 13D/13G filings about the company, else (in f13.py) matched by name in BlackRock's 13F."""
import json, os, re, sys, time
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker, probe


def resolve(cfg, data_dir, errors):
    path = os.path.join(data_dir, "watch_resolved.json")
    st = json.load(open(path)) if os.path.exists(path) else {}
    st.setdefault("resolved", {}); st.setdefault("unresolved", {}); st.setdefault("cusips", {})
    skip = {t.upper() for t in cfg.get("watch_skip", [])}
    explicit = {t.upper(): str(c) for t, c in (cfg.get("watch") or {}).items()}
    wanted = [t.upper() for t in cfg.get("watch_tickers", [])]
    need = [t for t in wanted if t not in skip and t not in explicit and t not in st["resolved"]]
    if need:
        try:
            js = json.loads(tracker.http_get("https://www.sec.gov/files/company_tickers.json"))
            idx = {v["ticker"].upper(): (str(v["cik_str"]), v["title"]) for v in js.values()}
            for t in need:
                hit = idx.get(t) or idx.get(t.replace(".", "-")) or idx.get(t.replace("-", "."))
                if hit:
                    st["resolved"][t] = {"cik": hit[0], "title": hit[1]}; st["unresolved"].pop(t, None)
                else:
                    st["unresolved"][t] = "not in the SEC ticker list (not a US-listed SEC filer, or a fund)"
        except Exception as e:
            errors.append(f"ticker list: {e}")
    for t in skip:
        st["unresolved"][t] = "skipped on purpose (ETF, foreign/OTC listing or crypto: no BlackRock stock filings to read)"
        st["resolved"].pop(t, None)
    watch = dict(explicit)
    for t, v in st["resolved"].items():
        if t in wanted and t not in skip:
            watch.setdefault(t, v["cik"])
    cfg["watch"] = watch
    cfg["_titles"] = {t: v["title"] for t, v in st["resolved"].items()}
    st["watch"] = sorted(watch)
    json.dump(st, open(path, "w"), indent=1)
    return st


def derive_cusips(cfg, st, errors, parse_doc, data_dir, limit=3, retry_days=7):
    """Security IDs from the newest XML-format 13D/13G filings about each company (any filer)."""
    overrides = {t.upper(): v for t, v in (cfg.get("watch_cusip") or {}).items()}
    since = "2024-12-01"
    for t, cik in cfg["watch"].items():
        if t in overrides:
            continue
        old = st["cusips"].get(t)
        if old and (old.get("cusips") or old.get("tried", "") > (date.today() - timedelta(days=retry_days)).isoformat()):
            continue
        found = set()
        try:
            rows = []
            for js in probe.listings(cik, since):
                rec = js.get("filings", {}).get("recent", {})
                docs = rec.get("primaryDocument", [])
                for i, form in enumerate(rec.get("form", [])):
                    f = form.upper()
                    if ("13G" in f or "13D" in f) and i < len(docs) and docs[i].lower().endswith(".xml"):
                        rows.append((rec["filingDate"][i], rec["accessionNumber"][i], docs[i]))
            for _, acc, doc in sorted(rows, reverse=True)[:limit]:
                raw = re.sub(r"^xsl[^/]*/", "", doc)
                url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{raw}"
                d = parse_doc(tracker.http_get(url).decode("utf-8", "replace"))
                if d.get("cusip"):
                    found.add(d["cusip"])
                time.sleep(0.2)
        except Exception as e:
            errors.append(f"cusip {t}: {e}")
        st["cusips"][t] = {"cusips": sorted(found), "tried": date.today().isoformat(), "source": "13G filings" if found else None}
    json.dump(st, open(os.path.join(data_dir, "watch_resolved.json"), "w"), indent=1)
    out = {t: list(v) for t, v in overrides.items()}
    for t, v in st["cusips"].items():
        if t in cfg["watch"] and t not in out and v.get("cusips"):
            out[t] = v["cusips"]
    return out
