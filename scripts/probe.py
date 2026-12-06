#!/usr/bin/env python3
"""One-off probe: who files 13D/13G for given companies? Lists filings ABOUT each issuer
(from the issuer's own SEC listing) and reads each filing header for the filer's name + CIK.
Writes data/probe.json so BlackRock filer IDs we don't watch can be discovered."""
import json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker

ISSUERS = {"NVDA": "1045810", "TSLA": "1318605", "AAPL": "320193", "MSFT": "789019", "AMZN": "1018724"}
SINCE = "2022-01-01"


def listings(cik, since=None):
    since = since or SINCE
    js = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"))
    yield js
    for ext in js.get("filings", {}).get("files", []):
        if ext.get("filingTo", "9999") >= since:
            time.sleep(0.2)
            yield {"name": js.get("name"), "filings": {"recent": json.loads(tracker.http_get(f"https://data.sec.gov/submissions/{ext['name']}"))}}


def parse_filers(header):
    """Filer name/CIK pairs from the 'FILED BY' blocks of an SGML header."""
    out = []
    for blk in re.split(r"FILED BY:", header)[1:]:
        blk = re.split(r"SUBJECT COMPANY:|FILER:", blk)[0]
        n = re.search(r"COMPANY CONFORMED NAME:\s*(.+)", blk)
        c = re.search(r"CENTRAL INDEX KEY:\s*(\d+)", blk)
        if n:
            out.append({"name": n.group(1).strip(), "cik": (c.group(1).lstrip("0") if c else None)})
    return out


def probe(issuers, per_issuer=80):
    res, filers = {}, {}
    for tick, cik in issuers.items():
        item = {"cik": cik, "name": None, "filings": [], "error": None}
        res[tick] = item
        try:
            rows = []
            for js in listings(cik):
                item["name"] = item["name"] or js.get("name")
                rec = js.get("filings", {}).get("recent", {})
                for i, form in enumerate(rec.get("form", [])):
                    if ("13G" in form.upper() or "13D" in form.upper()) and rec["filingDate"][i] >= SINCE:
                        rows.append((rec["filingDate"][i], form, rec["accessionNumber"][i]))
            rows.sort(reverse=True)
            item["total_13dg_since"] = len(rows)
            for filed, form, acc in rows[:per_issuer]:
                url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}.txt"
                try:
                    fl = parse_filers(tracker.http_get(url, {"Range": "bytes=0-12000"}).decode("utf-8", "replace"))
                except Exception as e:
                    fl = [{"name": f"(header error: {e})", "cik": None}]
                time.sleep(0.2)
                item["filings"].append({"filed": filed, "form": form, "accession": acc, "filers": fl})
                for f in fl:
                    k = (f["cik"], f["name"])
                    filers[k] = filers.get(k, 0) + 1
        except Exception as e:
            item["error"] = str(e)
    summary = sorted(({"cik": k[0], "name": k[1], "filings": v} for k, v in filers.items()), key=lambda x: -x["filings"])
    return {"issuers": res, "filers": summary, "blackrock_filers": [s for s in summary if "blackrock" in (s["name"] or "").lower()]}


if __name__ == "__main__":
    out = probe(ISSUERS)
    os.makedirs("data", exist_ok=True)
    json.dump(out, open("data/probe.json", "w"), indent=1)
    for t, i in out["issuers"].items():
        print(t, i["name"], "| 13D/G filings since", SINCE, ":", i.get("total_13dg_since"), "| error:", i["error"])
    print("BlackRock filer IDs seen:", out["blackrock_filers"])
