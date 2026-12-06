#!/usr/bin/env python3
"""Bygger juksa-data fra Fiskeridirektoratets apne fangstdata (sluttseddel).

Laster ned en zip-fil per ar, plukker ut juksa/pilk (redskapskode 33) levert
til Norges Rafisklag (salgslag 7) og Surofi (Sunnmore og Romsdal, salgslag 6),
og skriver en liten JSON-fil som nettsiden bruker.
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime, timezone

BASE_URL = "https://register.fiskeridir.no/uttrekk/"
JUKSA = {"33"}
GARN = {"20", "21", "22"}
ALLGEAR = {"2", "3"}   # salgslag der alle redskaper og arter tas med (Fiskehav)
MINE = set()   # registreringsmerker (normalisert) som får full seddelliste i mine.json
SALGSLAG = {"6": "Surofi", "7": "Norges Råfisklag", "3": "Fiskehav (Rogaland)", "2": "Fiskehav (Skagerak)", "8": "Norges Sildesalgslag"}

# Kolonnenavn slik de er dokumentert. Sammenligningen ignorerer store/sma
# bokstaver, mellomrom og tegnsetting, og ae/o/a tas for ae/o/a.
COLS = {
    "redskap_kode": ["redskapkode"],
    "redskap": ["redskap"],
    "salgslag_kode": ["salgslagkode"],
    "salgslag": ["salgslag"],
    "dokument": ["dokumentnummer"],
    "landingsdato": ["landingsdato"],
    "fangstdato": ["sistefangstdato", "fangstdato"],
    "ho_kode": ["hovedomradekode"],
    "ho": ["hovedomrade"],
    "lok_kode": ["lokasjonkode"],
    "lat": ["latlokasjon"],
    "lon": ["lonlokasjon"],
    "lat_ho": ["lathovedomrade"],
    "lon_ho": ["lonhovedomrade"],
    "kommune": ["landingskommune"],
    "fylke": ["landingsfylke"],
    "mottak": ["mottaksstasjon"],
    "art": ["artfdir"],
    "art_kode": ["artfdirkode"],
    "rundvekt": ["rundvekt"],
    "produktvekt": ["produktvekt"],
    "navn": ["fartoynavn"],
    "reg": ["registreringsmerkeseddel", "registreringsmerke"],
    "lengde": ["storstelengde"],
    "dokumenttype": ["dokumenttypekode", "dokumenttype"],
    "linje": ["linjenummer"],
}
REQUIRED = ["salgslag_kode", "redskap_kode"]
# Reservelete: hvis eksakt navn ikke finnes, ta forste kolonne som inneholder alle ordene
TOKENS = {
    "redskap_kode": ["redskap", "kode"],
    "salgslag_kode": ["salgslag", "kode"],
    "ho_kode": ["hovedomrade", "kode"],
    "lok_kode": ["lokasjon", "kode"],
    "rundvekt": ["rundvekt"],
}

TRANS = str.maketrans({"æ": "ae", "ø": "o", "å": "a", "é": "e"})


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower().translate(TRANS))


def find_columns(header):
    normed = [norm(h) for h in header]
    idx = {}
    for key, cands in COLS.items():
        found = None
        for c in cands:
            if c in normed:
                found = normed.index(c)
                break
        if found is None:
            for c in cands:
                for i, n in enumerate(normed):
                    if n.startswith(c) and len(n) <= len(c) + 6:
                        found = i
                        break
                if found is not None:
                    break
        if found is None and key in TOKENS:
            for i, n in enumerate(normed):
                if all(t in n for t in TOKENS[key]):
                    found = i
                    break
        if found is not None:
            idx[key] = found
    return idx


def code(v):
    v = (v or "").strip()
    if v.endswith(".0"):
        v = v[:-2]
    return v.lstrip("0") or ("0" if v else "")


def num(v):
    v = (v or "").strip().replace(" ", "").replace(" ", "")
    if not v:
        return None
    v = v.replace(",", ".")
    try:
        return float(v)
    except ValueError:
        return None


def parse_date(v):
    v = (v or "").strip()
    if not v:
        return None
    v = v.split(" ")[0].split("T")[0]
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def download(url, dest):
    last = None
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "juksa-analyse/1.0"})
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            return True
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"  forsøk {attempt} feilet: {e}", flush=True)
            time.sleep(5 * attempt)
    print(f"  ga opp: {last}", flush=True)
    return False


def norm_reg(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def year_week(d):
    year, week = d.year, d.isocalendar()[1]
    if d.month == 1 and week >= 52:
        week = 1
    elif d.month == 12 and week == 1:
        week = 52
    return year, week


def process_zip(zpath):
    """Leser en ar-fil og returnerer aggregerte juksa-rader."""
    agg = defaultdict(lambda: [0.0, set()])
    other = {}
    mine_rows = []
    max_landing = None
    total_lines = 0
    kept = 0
    with zipfile.ZipFile(zpath) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".csv")] or z.namelist()
        with z.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
            reader = csv.reader(text, delimiter=";", quotechar='"')
            header = next(reader)
            idx = find_columns(header)
            missing = [k for k in REQUIRED if k not in idx]
            if "rundvekt" not in idx and "produktvekt" not in idx:
                missing.append("rundvekt")
            if missing:
                raise SystemExit(
                    "Fant ikke kolonner: %s\nOverskrifter i filen: %s" % (missing, header)
                )
            print("  kolonner funnet:", {k: header[i] for k, i in idx.items()}, flush=True)
            g = lambda row, k: row[idx[k]] if k in idx and idx[k] < len(row) else ""  # noqa: E731
            for row in reader:
                total_lines += 1
                red = code(g(row, "redskap_kode"))
                sl = code(g(row, "salgslag_kode"))
                rname = (g(row, "redskap") or "").strip()
                art = (g(row, "art") or g(row, "art_kode") or "Ukjent").strip()
                is_juksa = red in JUKSA
                # Norges Sildesalgslag: makrell tatt på garn eller dorg
                is_mak = (sl == "8" and "makrell" in art.lower() and not is_juksa and
                          (red in GARN or "dorg" in rname.lower() or "garn" in rname.lower()))
                is_all = sl in ALLGEAR
                if MINE and norm_reg(g(row, "reg")) in MINE:
                    dm = parse_date(g(row, "fangstdato")) or parse_date(g(row, "landingsdato"))
                    my, mw = year_week(dm) if dm else (None, None)
                    mine_rows.append([
                        g(row, "dokument"), g(row, "linje"), g(row, "dokumenttype"),
                        (g(row, "landingsdato") or "").strip(), (g(row, "fangstdato") or "").strip(), my, mw,
                        art, rname or red, red, sl, (g(row, "rundvekt") or "").strip(), (g(row, "produktvekt") or "").strip(),
                        (g(row, "mottak") or "").strip(), (g(row, "kommune") or "").strip(),
                        "%s-%s" % (code(g(row, "ho_kode")) or "?", code(g(row, "lok_kode")) or "?"),
                        (g(row, "navn") or "").strip(), (g(row, "reg") or "").strip(),
                        1 if (is_juksa or is_mak or is_all) else 0,
                    ])
                if not (is_juksa or is_mak or is_all):
                    continue
                gear = "Juksa/pilk" if is_juksa else (rname or ("Redskap " + red)).capitalize()
                kg = num(g(row, "rundvekt")) if "rundvekt" in idx else None
                if kg is None:
                    kg = num(g(row, "produktvekt"))
                if not kg or kg <= 0:
                    continue
                if sl not in SALGSLAG:
                    if not is_juksa:
                        continue
                    other[sl or "?"] = other.get(sl or "?", 0) + kg
                    continue
                d_catch = parse_date(g(row, "fangstdato"))
                d_land = parse_date(g(row, "landingsdato"))
                d = d_catch or d_land
                if not d:
                    continue
                year, week = d.year, d.isocalendar()[1]
                if d.month == 1 and week >= 52:   # begynnelsen av januar hører til dette året
                    week = 1
                elif d.month == 12 and week == 1:  # slutten av desember likeså
                    week = 52
                if d_land and (max_landing is None or d_land > max_landing):
                    max_landing = d_land
                ho = code(g(row, "ho_kode"))
                lok = code(g(row, "lok_kode"))
                lat, lon = num(g(row, "lat")), num(g(row, "lon"))
                if lat is None or lon is None:
                    lat, lon = num(g(row, "lat_ho")), num(g(row, "lon_ho"))
                area = "%s-%s" % (ho or "?", lok or "?") if ho else "uoppgitt"
                lengde = num(g(row, "lengde"))
                key = (
                    year, week, art, area, ho, (g(row, "ho") or "").strip(),
                    round(lat, 3) if lat is not None else None,
                    round(lon, 3) if lon is not None else None,
                    (g(row, "kommune") or "").strip(), (g(row, "fylke") or "").strip(),
                    (g(row, "mottak") or "").strip(), (g(row, "reg") or "").strip(),
                    (g(row, "navn") or "").strip(), lengde, sl, gear,
                )
                a = agg[key]
                a[0] += kg
                a[1].add(g(row, "dokument") or id(row))
                kept += 1
    print("  %d linjer lest, %d juksa-linjer, %d grupper" % (total_lines, kept, len(agg)), flush=True)
    rows = [list(k) + [round(v[0]), len(v[1])] for k, v in agg.items()]
    return {"maxLanding": max_landing.isoformat() if max_landing else None, "rows": rows, "other": {k: round(v) for k, v in other.items()}, "mine": mine_rows}


def get_year(year, args, refresh):
    cache = os.path.join(args.cache_dir, "agg5_%d.json" % year) if args.cache_dir else None
    if cache and os.path.exists(cache) and not refresh:
        print("%d: bruker lagret resultat" % year, flush=True)
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    url = "%sfangstdata_%d.csv.zip" % (args.base_url, year)
    print("%d: laster ned %s" % (year, url), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        zpath = os.path.join(tmp, "f.zip")
        if not download(url, zpath):
            return None
        res = process_zip(zpath)
    if cache:
        os.makedirs(args.cache_dir, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    return res


BUYER_URL = "https://api.fiskeridir.no/buyer-api/v1/locations"


def load_buyer_names(cache_dir):
    """Henter godkjenningsnummer -> kjopernavn fra Fiskeridirektoratets kjoperregister.
    Feiler stille: uten navn viser siden bare godkjenningsnummeret."""
    cache = os.path.join(cache_dir, "buyers.json") if cache_dir else None
    try:
        locs, page = [], 1
        while page <= 80:
            url = "%s?page=%d&per_page=1000" % (BUYER_URL, page)
            req = urllib.request.Request(url, headers={"User-Agent": "juksa-analyse/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.load(r)
            if not data:
                break
            locs += data
            if len(data) < 1000:
                break
            page += 1
        byid = {l.get("locationId"): l for l in locs}
        names = {}
        for l in locs:
            nums = [n.strip().upper().replace(" ", "") for n in (l.get("approvalNumbers") or "").split(",") if n.strip()]
            if not nums:
                continue
            name, p, hops = l.get("name"), l, 0
            while not name and p.get("parent") in byid and hops < 5:
                p = byid[p["parent"]]
                name = p.get("name")
                hops += 1
            if name:
                for n in nums:
                    names.setdefault(n, name)
        print("Kjøperregisteret: %d steder, %d godkjenningsnumre med navn" % (len(locs), len(names)), flush=True)
        if cache and names:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False)
        return names
    except Exception as e:  # noqa: BLE001
        print("Kjøperregisteret kunne ikke leses (%s). Viser bare numre." % e, flush=True)
        if cache and os.path.exists(cache):
            with open(cache, encoding="utf-8") as f:
                return json.load(f)
        return {}


def build(results, buyer_names=None):
    sp_l, ar_l, ko_l, mo_l, ve_l, ge_l = [], [], [], [], [], []
    sp_i, ar_i, ko_i, mo_i, ve_i, ge_i = {}, {}, {}, {}, {}, {}

    def get(index, lst, key, val):
        if key not in index:
            index[key] = len(lst)
            lst.append(val)
        return index[key]

    out_rows = []
    latest = None
    other_total = {}
    for res in results:
        if res.get("maxLanding") and (latest is None or res["maxLanding"] > latest):
            latest = res["maxLanding"]
        for k, v in (res.get("other") or {}).items():
            other_total[k] = other_total.get(k, 0) + v
        for r in res["rows"]:
            (year, week, art, area, ho, ho_name, lat, lon, kom, fyl, mot, reg, navn, lengde, sl, gear, kg, docs) = r
            si = get(sp_i, sp_l, art, art)
            ai = get(ar_i, ar_l, area, {"k": area, "lat": lat, "lon": lon, "ho": ho, "hoName": ho_name})
            ki = get(ko_i, ko_l, (kom, fyl), {"n": kom or "Ukjent", "f": fyl or "Ukjent"})
            mi = get(mo_i, mo_l, mot, mot or "Ukjent")
            vi = get(ve_i, ve_l, (reg, navn), {"reg": reg, "n": navn or reg or "Ukjent", "len": lengde})
            if lengde and not ve_l[vi]["len"]:
                ve_l[vi]["len"] = lengde
            gi = get(ge_i, ge_l, gear, gear)
            out_rows.append([year, week, si, ai, ki, mi, vi, kg, docs, int(sl), gi])
    years = sorted({r[0] for r in out_rows})
    mottak_navn = {}
    for m in mo_l:
        key = (m or "").strip().upper().replace(" ", "")
        nm = (buyer_names or {}).get(key)
        if nm:
            mottak_navn[m] = nm
    return {
        "mottakNavn": mottak_navn,
        "meta": {
            "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
            "andreSalgslag": other_total,
            "latestLanding": latest,
            "years": years,
            "rows": len(out_rows),
            "kilde": "Fiskeridirektoratet, åpne fangstdata (sluttseddel), NLOD",
        },
        "salgslag": {str(k): v for k, v in SALGSLAG.items()},
        "redskap": ge_l,
        "species": sp_l,
        "areas": ar_l,
        "kommuner": ko_l,
        "mottak": mo_l,
        "vessels": ve_l,
        "rows": out_rows,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site/data/juksa.json")
    ap.add_argument("--years", type=int, default=5, help="antall ar (inkl. inneværende)")
    ap.add_argument("--refresh-years", type=int, default=2, help="antall siste ar som lastes ned på nytt hver gang")
    ap.add_argument("--cache-dir", default="cache")
    ap.add_argument("--base-url", default=BASE_URL)
    ap.add_argument("--mine", default="VA0009K", help="registreringsmerker (komma) som får full seddelliste")
    ap.add_argument("--this-year", type=int, default=date.today().year)
    args = ap.parse_args()
    if not args.base_url.endswith("/"):
        args.base_url += "/"
    MINE.update(norm_reg(x) for x in args.mine.split(",") if x.strip())

    years = list(range(args.this_year - args.years + 1, args.this_year + 1))
    results = []
    for y in years:
        refresh = y > args.this_year - args.refresh_years
        res = get_year(y, args, refresh)
        if res is None:
            print("ADVARSEL: fikk ikke hentet %d" % y, flush=True)
            continue
        results.append(res)
    if not results:
        sys.exit("Ingen data hentet.")
    data = build(results, load_buyer_names(args.cache_dir))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    mine_all = []
    for res in results:
        mine_all += res.get("mine") or []
    mine_path = os.path.join(os.path.dirname(args.out) or ".", "mine.json")
    with open(mine_path, "w", encoding="utf-8") as f:
        json.dump({"updated": data["meta"]["updated"], "cols": ["dok", "linje", "type", "landet", "fanget", "ar", "uke", "art", "redskap", "redskapKode", "salgslagKode", "rund", "produkt", "mottak", "kommune", "felt", "navn", "reg", "iVerktoy"], "rows": mine_all}, f, ensure_ascii=False, separators=(",", ":"))
    print("Skrev %s: %d sedelrader for egne båter" % (mine_path, len(mine_all)), flush=True)
    print("Skrev %s: %d rader, siste landing %s" % (args.out, data["meta"]["rows"], data["meta"]["latestLanding"]))


if __name__ == "__main__":
    main()
