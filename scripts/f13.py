#!/usr/bin/env python3
"""BlackRock 13F-HR (quarterly, whole firm): shares held in the watched companies, per quarter.
Writes data/f13.json = {"updated":..., "tickers": {NVDA: {"cusips":[..], "quarters":[{period,filed,accession,shares,value}]}}}"""
import json, os, re, sys, time
from datetime import date
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker

DEFAULT_CUSIPS = {"NVDA": ["67066G104"], "TSLA": ["88160R101"], "AAPL": ["037833100"], "MSFT": ["594918104"], "AMZN": ["023135106"]}


def tag(block, name):
    m = re.search(r"<(?:\w+:)?%s\b[^>]*>\s*([^<]*?)\s*</" % name, block, re.I)
    return m.group(1) if m else None


def parse_infotable(text, wanted):
    """Sum shares/value per wanted CUSIP. Options (putCall) and bond principal (PRN) are excluded."""
    out = {}
    for m in re.finditer(r"<(?:\w+:)?infoTable\b[^>]*>(.*?)</(?:\w+:)?infoTable>", text, re.S | re.I):
        b = m.group(1)
        cusip = (tag(b, "cusip") or "").replace(" ", "").upper()
        if cusip not in wanted or tag(b, "putCall"):
            continue
        if (tag(b, "sshPrnamtType") or "SH").upper() != "SH":
            continue
        try:
            sh = float((tag(b, "sshPrnamt") or "0").replace(",", ""))
            val = float((tag(b, "value") or "0").replace(",", ""))
        except ValueError:
            continue
        o = out.setdefault(cusip, {"shares": 0.0, "value": 0.0, "name": (tag(b, "nameOfIssuer") or "").strip()})
        o["shares"] += sh; o["value"] += val
    return out


_SUFFIX = r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings?|group|the|class|cl|com|common|stock|shares|new|de|nv|n v|sa|ag|ads|adr|lp|llc)\b"


def norm_name(n):
    return re.sub(r"\s+", " ", re.sub(_SUFFIX, " ", re.sub(r"[^a-z0-9 ]", " ", (n or "").lower()))).strip()


def name_index(text):
    """normalised issuer name -> {cusip: shares} over every plain-share row of one 13F information table."""
    out = {}
    for m in re.finditer(r"<(?:\w+:)?infoTable\b[^>]*>(.*?)</(?:\w+:)?infoTable>", text, re.S | re.I):
        b = m.group(1)
        if tag(b, "putCall") or (tag(b, "sshPrnamtType") or "SH").upper() != "SH":
            continue
        cu = (tag(b, "cusip") or "").replace(" ", "").upper()
        try:
            sh = float((tag(b, "sshPrnamt") or "0").replace(",", ""))
        except ValueError:
            continue
        d = out.setdefault(norm_name(tag(b, "nameOfIssuer")), {})
        d[cu] = d.get(cu, 0.0) + sh
    return out


def filing_files(cik, acc):
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
    idx = json.loads(tracker.http_get(base + "index.json"))
    names = [i["name"] for i in idx.get("directory", {}).get("item", [])]
    return [base + n for n in names if n.lower().endswith(".xml") and "primary_doc" not in n.lower()]


def run(cfg, filings, data_dir, errors, since="2024-01-01"):
    path = os.path.join(data_dir, "f13.json")
    state = json.load(open(path)) if os.path.exists(path) else {"tickers": {}}
    if state.get("v") != 2:  # v2: security IDs are checked against the company name; redo all quarters once
        state = {"tickers": {}, "v": 2}
    tick = state.setdefault("tickers", {})
    cusips = {t: set(v) for t, v in {**DEFAULT_CUSIPS, **(cfg.get("_cusips") or {}), **(cfg.get("watch_cusip") or {})}.items()}
    for f in filings:  # also learn CUSIPs from the 13G filings we already read
        if f.get("watch") and f.get("cusip"):
            cusips.setdefault(f["watch"], set()).add(f["cusip"])
    for t, v in (cfg.get("watch_cusip") or {}).items():
        cusips[t] = set(v)  # an explicit override replaces anything learned automatically
    watch = set(cfg.get("watch") or {})
    cusips = {t: c for t, c in cusips.items() if t in watch}
    for t in list(tick):
        if t not in watch:
            del tick[t]  # no longer watched
    for t, e in tick.items():  # keep an ID found by name once it has produced real holdings
        if t in watch and e.get("cusip_source") == "matched by company name" and e.get("cusips") and any(q["shares"] > 0 for q in e.get("quarters", [])) and t not in (cfg.get("watch_cusip") or {}):
            cusips[t] = set(e["cusips"])
    wanted = {c: t for t, cs in cusips.items() for c in cs}
    titles = cfg.get("_titles") or {}
    # no security ID yet, or the ID we have never shows up as a holding: match by company name instead
    need_names = {t for t in watch if titles.get(t) and (not cusips.get(t) or (tick.get(t, {}).get("quarters") and not any(q["shares"] > 0 for q in tick[t]["quarters"])) or tick.get(t, {}).get("mismatch")) and t not in (cfg.get("watch_cusip") or {})}
    for t in watch:
        e = tick.setdefault(t, {"quarters": []}); e["cusips"] = sorted(cusips.get(t, []))
    seen = set(state.get("seen", []))
    best = {}  # one 13F-HR per quarter: the latest filed
    for cik in cfg.get("f13_cik", ["0001364742", "0002012383"]):
        try:
            js = json.loads(tracker.http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
        except Exception as e:
            errors.append(f"13F list {cik}: {e}"); continue
        pages = [js.get("filings", {}).get("recent", {})]
        for ext in js.get("filings", {}).get("files", []):  # older filings live in extra pages
            if ext.get("filingTo", "9999") >= since:
                try:
                    pages.append(json.loads(tracker.http_get(f"https://data.sec.gov/submissions/{ext['name']}")))
                    time.sleep(0.2)
                except Exception as e:
                    errors.append(f"13F list {ext.get('name')}: {e}")
        for rec in pages:
            for i, form in enumerate(rec.get("form", [])):
                per = (rec.get("reportDate") or [""] * len(rec["form"]))[i]
                if form.upper() == "13F-HR" and per and per >= since:
                    cand = dict(period=per, filed=rec["filingDate"][i], accession=rec["accessionNumber"][i], cik=cik)
                    if per not in best or cand["filed"] > best[per]["filed"]:
                        best[per] = cand
    if need_names and best:  # find security IDs by company name in the newest filing
        latest = best[max(best)]
        try:
            idx = {}
            for url in filing_files(latest["cik"], latest["accession"]):
                for k, d in name_index(tracker.http_get(url).decode("utf-8", "replace")).items():
                    for cu, sh in d.items():
                        idx.setdefault(k, {})[cu] = idx.get(k, {}).get(cu, 0.0) + sh
            for t in need_names:
                key = norm_name(titles[t])
                cand = idx.get(key)
                if not cand and key:  # e.g. "asml" vs "asml hldg": a unique name starting with ours
                    starts = [k for k in idx if k.startswith(key + " ")]
                    if len(starts) == 1:
                        cand = idx[starts[0]]
                if cand:
                    cu = max(cand, key=cand.get)
                    if cusips.get(t) != {cu}:
                        tick[t]["quarters"] = []; tick[t]["names"] = []  # redo every quarter with the corrected security ID
                    tick[t].pop("mismatch", None)
                    cusips[t] = {cu}; wanted[cu] = t; tick[t]["cusip_source"] = "matched by company name"
                else:  # leave a hint so a failed match can be diagnosed
                    first = key.split(" ")[0] if key else ""
                    tick[t]["name_hint"] = {"looked_for": key, "similar": sorted(k for k in idx if first and k.startswith(first))[:4]}
        except Exception as e:
            errors.append(f"13F name match: {e}")
    for t in watch:
        tick[t]["cusips"] = sorted(cusips.get(t, []))
    new = 0
    for per, c in sorted(best.items()):
        if all(any(q["period"] == per and q["accession"] == c["accession"] for q in tick[t]["quarters"]) for t in watch):
            continue  # every watched company already has this quarter from this filing
        try:
            tot, names = {}, {}
            for url in filing_files(c["cik"], c["accession"]):
                for cu, v in parse_infotable(tracker.http_get(url).decode("utf-8", "replace"), wanted).items():
                    o = tot.setdefault(cu, {"shares": 0.0, "value": 0.0})
                    o["shares"] += v["shares"]; o["value"] += v["value"]
                    if v.get("name"):
                        names.setdefault(cu, v["name"])
                time.sleep(0.2)
        except Exception as e:
            errors.append(f"13F {c['accession']}: {e}"); continue
        mult = 1000 if per < "2023-01-01" else 1  # value was reported in $ thousands before 2023
        for t, cs in cusips.items():
            first = norm_name(titles.get(t, ""))[:5]
            good = {cu for cu in cs if cu in names and first and norm_name(names[cu])[:5] == first}
            if not good and first and any(cu in names for cu in cs):
                tick[t]["mismatch"] = True  # the IDs we have belong to other companies: match by name next run
            else:
                tick[t].pop("mismatch", None)
            if good:  # a learned ID that belongs to some other company must not be counted
                cs = good
                cusips[t] = good
            sh = sum(tot.get(cu, {}).get("shares", 0) for cu in cs)
            val = sum(tot.get(cu, {}).get("value", 0) for cu in cs) * mult
            qs = tick[t]["quarters"]
            qs[:] = [q for q in qs if q["period"] != per]
            qs.append(dict(period=per, filed=c["filed"], accession=c["accession"], shares=sh, value=val))
            qs.sort(key=lambda q: q["period"])
            found = [] if tick[t].get("mismatch") else sorted({names[cu] for cu in cs if cu in names})
            if found:
                tick[t]["names"] = sorted(set(tick[t].get("names", [])) | set(found))
        seen.add(c["accession"]); new += 1
    for t in watch:
        tick[t]["cusips"] = sorted(cusips.get(t, []))
    state["seen"] = sorted(seen); state["updated"] = date.today().isoformat()
    os.makedirs(data_dir, exist_ok=True)
    json.dump(state, open(path, "w"), separators=(",", ":"))
    return {"f13_quarters": len(best), "f13_new": new}
