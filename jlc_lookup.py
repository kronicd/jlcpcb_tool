"""Look parts up in JLCPCB's assembly catalog (the same LCSC numbers), Basic parts first.

    python3 jlc_lookup.py "100nF" 0603          # keyword, optional package filter
    python3 jlc_lookup.py --code C41378174       # one part by LCSC number
    python3 jlc_lookup.py --cost path/to/bom.csv 5 10   # parts cost per board
    python3 jlc_lookup.py --fetch C8959 C83979 [--out DIR]      # footprints, 3D models, symbols, data, datasheets
    python3 jlc_lookup.py --fetch --bom path/to/bom.csv [--out DIR]   # the same for every LCSC number in a BOM

The --cost CSV needs the columns LCSC, Qty, Comment and Designator (one row per part), as KiCad's JLCPCB BOM has.
From github.com/kronicd/jlcpcb_tool (README.md there).

An LCSC number (--code, --cost, or a keyword like C3659325) is looked up on JLCPCB's part-detail endpoint, the one its
part pages use: the search endpoint leaves out parts in some catalog states (the SGP41 on 2026-12-12: in stock and
orderable, status "temporaryNo", and search returned nothing for it). Keyword searches still go through search, so a
part can be missing from those; look it up by its number to be sure.

Ranking: in stock and buyable first, then Basic, then Preferred Extended, then Extended, then the price at 10 pcs.
JLCPCB charges a feeder setup fee for each Extended part type in an assembly order (about $3); Basic parts have none.

PCBA type: "econ" parts go on Economic or Standard assembly, "std-only" parts on Standard assembly only (0201 and
smaller, BGAs, some LGAs such as the ICS-43434: a part page's "PCBA Type: Standard Only"). From the catalog's
componentProductType: 0 and 2 checked against part pages (2026-12-12); anything else shows as "pcba?". --cost names
the parts that keep a board off Economic assembly, and any part short of stock for the run.

Library: "basic", "pref-ext" (Preferred Extended: no feeder fee on Economic assembly) or "extended". "ext?" means
an Extended part whose preferred flag is unknown: only search returns it, and search didn't find the part. --cost
counts those as Extended; check the part page.

Fetch: for each LCSC number, into DIR (default ./lcsc):
    DIR/lcsc.pretty/*.kicad_mod     LCSC's footprint (the one JLCPCB places from: compare it with yours)
    DIR/lcsc.3dshapes/*.wrl, .step  its 3D model
    DIR/lcsc.kicad_sym              its symbol
    DIR/parts/C<n>.json             JLCPCB's catalog data for the part (stock, prices, attributes, datasheet links)
    DIR/datasheets/C<n>_<model>.pdf the datasheet: JLCPCB's own copy (its file store), else LCSC's or the maker's
                                    link where it gives a PDF (when none does, the links are in the .json)
    DIR/index.json                  LCSC number -> footprint, 3D model and symbol names, datasheet file
The footprint, model and symbol come from EasyEDA's API through easyeda2kicad (pip install easyeda2kicad); it is
looked for at $EASYEDA2KICAD, on PATH, then in .toolchain/py/bin/ in the current directory or any above it. EasyEDA
answers 403 when asked too fast: each part is retried with a growing wait. Parts already in DIR are skipped
(--force fetches them again).

Out of stock: "In Stock: 0" on JLCPCB isn't the end. --code and --cost say whether the part can be pre-ordered (bought
now into My Parts Lib, arriving later), from what quantity and at what price. A part that can't be bought at all shows
NOT BUYABLE.

Idle parts: other customers' surplus, resold through JLCPCB (jlcpcb.com/help/article/instructions-for-reselling-idle-
components). --code shows them for the part, and --cost for any part short of stock. They aren't in the catalog's
stock count; buy them before the PCBA order, and they wait in My Parts Lib.
"""
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request

URL = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
DETAIL_URL = "https://cart.jlcpcb.com/shoppingCart/smtGood/getComponentDetail?componentCode="
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
JLC_FILE_URL = "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/"   # + a part's dataManualFileAccessId
IDLE_URL = ("https://jlcpcb.com/api/overseas-smt-component-order-platform/v1/overseasSmtComponentOrder/smtIdleOrderWeb/"
            "selectSmtIdlePublishStock")


def search(keyword, pages=2, size=50):
    out = []
    for page in range(1, pages + 1):
        body = json.dumps({"keyword": keyword, "currentPage": page, "pageSize": size}).encode()
        req = urllib.request.Request(URL, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        data = json.load(urllib.request.urlopen(req, timeout=30))["data"]["componentPageInfo"]
        out += data["list"] or []
        if page * size >= data["total"]:
            break
    return out


def idle(code):
    """other customers' surplus of a part, listed for resale on JLCPCB ("idle parts"): (pieces available, lowest
    price each, listings). The endpoint the part pages use (found in the site's JavaScript, 2026-12-13; undocumented,
    no login needed). These parts are bought first and kept in My Parts Lib, then used in a PCBA order"""
    body = json.dumps({"componentCode": code, "pageNum": 1, "pageSize": 50}).encode()
    req = urllib.request.Request(IDLE_URL, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        lst = json.load(urllib.request.urlopen(req, timeout=30))["data"]["list"] or []
    except Exception:
        return None
    lst = [i for i in lst if (i.get("availableStockNum") or 0) > 0]
    prices = [p["finalSalePrice"] for i in lst for p in i.get("priceList") or [] if p.get("finalSalePrice")]
    return sum(i["availableStockNum"] for i in lst), (min(prices) if prices else None), len(lst)


def idle_text(code):
    r = idle(code)
    if r is None:
        return "idle parts: lookup failed"
    n, low, k = r
    return f"idle parts: {n} from {k} sellers, from ${low:.4f}" if n else "idle parts: none listed"


def detail(code):
    """one part by its LCSC number, from the part-detail endpoint, in the search results' shape; None if unknown"""
    req = urllib.request.Request(DETAIL_URL + code, headers=UA)
    try:
        d = json.load(urllib.request.urlopen(req, timeout=30))
    except Exception:
        return None
    item = d.get("data") if d.get("code") == 200 else None
    if not item or item.get("componentCode") != code:
        return None
    item = dict(item)
    item.setdefault("componentPrices", item.get("prices") or [])
    if not item["componentPrices"]:
        item["componentPrices"] = item.get("prices") or []
    item["isBuyComponent"] = str(item.get("isBuyComponent"))
    item["stockCount"] = item.get("stockCount") or 0
    return item


def is_code(s):
    return len(s) > 1 and s[0] in "Cc" and s[1:].isdigit()


def price(item, qty, key="componentPrices"):
    best = None
    for p in sorted(item.get(key) or [], key=lambda p: p["startNumber"]):
        if p["startNumber"] <= qty:
            best = p["productPrice"]
    return best


def preorder(item):
    """(minimum, price each at the minimum) to pre-order a part into My Parts Lib, or None if it can't be bought.
    From the part pages (checked 2026-12-13 on C42411119: "In Stock: 0, Minimum: 31", and pre-order offered):
    isBuyComponent "1" means it can be bought even at 0 stock; preMinPurchaseNum is the minimum then, and
    buyComponentPrices the price list (unsorted). canPresaleNumber says nothing useful (search gave -8 for that part)"""
    if item.get("isBuyComponent") != "1":
        return None
    n = item.get("preMinPurchaseNum") or item.get("minPurchaseNum") or 1
    return n, price(item, n, "buyComponentPrices") or price(item, n)


def preorder_text(item):
    if item.get("isBuyComponent") != "1":
        return "pre-order: no" + (f' ({item["noBuyReason"]})' if item.get("noBuyReason") else "")
    n, each = preorder(item)
    return f"pre-order: yes, from {n} at ${each or 0:.4f} each (into My Parts Lib)"


def lib(item):
    if item["componentLibraryType"] == "base":
        return "basic"
    flag = item.get("preferredComponentFlag")
    if flag is None:  # the detail endpoint lacks it, and search didn't return the part
        return "ext?"
    return "pref-ext" if flag else "extended"


def pcba(item):
    """the assembly service that can place it: componentProductType 0 = Economic and Standard, 2 = Standard only"""
    return {0: "econ", 2: "std-only"}.get(item.get("componentProductType"), "pcba?")


def rank(item):
    ok = item["stockCount"] > 0 and item.get("isBuyComponent") == "1"
    return (not ok, {"basic": 0, "pref-ext": 1, "ext?": 2, "extended": 2}[lib(item)], price(item, 10) or 9e9)


def row(item):
    status = item.get("componentStatus")
    return {"lcsc": item["componentCode"], "model": item["componentModelEn"], "brand": item["componentBrandEn"],
            "package": item["componentSpecificationEn"], "lib": lib(item), "pcba": pcba(item), "stock": item["stockCount"],
            "buyable": item.get("isBuyComponent") == "1", "p1": price(item, 1), "p10": price(item, 10),
            "describe": (item.get("describe") or "")[:110],
            "status": status if status and status not in ("normal", "yes") else ""}


def lookup(keyword, package=None, n=5):
    if is_code(keyword):
        hit = by_code(keyword.upper())
        return [row(hit)] if hit else []
    items = search(keyword)
    if package:
        items = [i for i in items if package.lower() in (i["componentSpecificationEn"] or "").lower()]
    return [row(i) for i in sorted(items, key=rank)[:n]]


def by_code(code):
    """the detail endpoint first (it has every part); search for the preferred-extended flag it may lack"""
    item = detail(code)
    hits = [i for i in search(code, pages=1) if i["componentCode"] == code]
    if item is None:
        return hits[0] if hits else None
    for k in ("preferredComponentFlag", "buyComponentPrices"):  # only search has these
        if hits and item.get(k) is None:
            item[k] = hits[0].get(k)
    return item


def cost(bom_path, runs):
    import csv
    lines = list(csv.DictReader(open(bom_path)))
    items = {l["LCSC"]: by_code(l["LCSC"]) for l in lines if l["LCSC"]}
    print(f'{"LCSC":>10} {"lib":9} {"pcba":8} {"qty":>3} {"stock":>8}  {"each@1":>7}  part')
    for l in lines:
        i = items.get(l["LCSC"])
        if not i:
            print(f'{l["LCSC"] or "-":>10} {"?":9} {"":8} {l["Qty"]:>3} {"":>8}  {"":>7}  {l["Comment"]}  NO PART')
            continue
        st = row(i)["status"]
        print(f'{l["LCSC"]:>10} {lib(i):9} {pcba(i):8} {l["Qty"]:>3} {i["stockCount"]:>8}  ${price(i, 1) or 0:>6.4f}  {l["Comment"]}'
              f'{"  (catalog status: " + st + ")" if st else ""}{"" if i.get("isBuyComponent") == "1" else "  NOT BUYABLE"}')
    for boards in runs:
        total, ext = 0.0, set()
        for l in lines:
            i = items.get(l["LCSC"])
            if not i:
                continue
            n = int(l["Qty"]) * boards
            total += (price(i, n) or 0) * n
            if lib(i) in ("extended", "ext?"):
                ext.add(l["LCSC"])
        print(f"{boards} boards: parts ${total:.2f} (${total / boards:.2f} per board), "
              f"{len(ext)} Extended part types (JLCPCB adds a feeder fee per type, about $3 each)")
        short = [f'{l["Designator"]} {l["LCSC"]} ({items[l["LCSC"]]["stockCount"]} for {int(l["Qty"]) * boards})'
                 for l in lines if items.get(l["LCSC"]) and items[l["LCSC"]]["stockCount"] < int(l["Qty"]) * boards]
        if short:
            print(f"  SHORT of stock for {boards}: " + ", ".join(short) + " (JLCPCB also orders a few extras)")
            for l in lines:
                i = items.get(l["LCSC"])
                if i and i["stockCount"] < int(l["Qty"]) * boards:
                    print(f'    {l["Designator"]} {l["LCSC"]}: {preorder_text(i)}; {idle_text(l["LCSC"])}')
    std = [f'{l["Designator"]} {l["LCSC"]}' for l in lines if items.get(l["LCSC"]) and pcba(items[l["LCSC"]]) != "econ"]
    print("PCBA type: " + ("every part can go on Economic assembly" if not std else
                           "Standard assembly needed for: " + ", ".join(std)))


# --- fetching footprints, models, symbols, data and datasheets ------------------------------------------------------
def easyeda2kicad():
    """$EASYEDA2KICAD, then PATH, then .toolchain/py/bin/ in the current directory or any above it"""
    found = [os.environ.get("EASYEDA2KICAD"), shutil.which("easyeda2kicad")]
    d = os.path.abspath(os.getcwd())
    while True:
        found.append(os.path.join(d, ".toolchain", "py", "bin", "easyeda2kicad"))
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    return next((c for c in found if c and os.path.exists(c)), None)


def download_pdf(url, path):
    """True if url gives a PDF (LCSC often answers with a page or a placeholder instead)"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://jlcpcb.com/"})
        data = urllib.request.urlopen(req, timeout=60).read()
    except Exception:
        return False
    if not data.startswith(b"%PDF") or b"default_" in url.encode():
        return False
    with open(path, "wb") as f:
        f.write(data)
    return True


def fetch(codes, out, force=False):
    import time
    tool = easyeda2kicad()
    os.makedirs(os.path.join(out, "parts"), exist_ok=True)
    os.makedirs(os.path.join(out, "datasheets"), exist_ok=True)
    ipath = os.path.join(out, "index.json")
    index = json.load(open(ipath)) if os.path.exists(ipath) else {}
    if not tool:
        print("fetch: no easyeda2kicad (pip install easyeda2kicad): "
              "catalog data and datasheets only")
    for code in codes:
        code = code.upper()
        have = index.get(code, {})
        need_cad = force or not have.get("footprint")
        if not need_cad and have.get("datasheet") and not force:
            print(f"{code:>10} already fetched: {have.get('footprint')}, {have.get('datasheet')}")
            continue
        item = detail(code)
        entry = dict(have)
        if item:
            with open(os.path.join(out, "parts", code + ".json"), "w") as f:
                json.dump(item, f, indent=1, sort_keys=True)
            entry["model"] = item.get("componentModelEn")
            ds = os.path.join(out, "datasheets", f"{code}_{re.sub(r'[^A-Za-z0-9.+-]', '_', entry['model'] or '')}.pdf")
            # JLCPCB's own copy first (its file store hands out the PDF; LCSC's page usually doesn't)
            fid = item.get("dataManualFileAccessId")
            links = [u for u in ((JLC_FILE_URL + str(fid)) if fid else None, item.get("dataManualUrl"),
                                 item.get("dataManualOfficialLink")) if u]
            if any(download_pdf(u, ds) for u in links):
                entry["datasheet"] = os.path.relpath(ds, out)
                entry.pop("datasheet_links", None)
            else:
                entry["datasheet_links"] = links
        else:
            print(f"{code:>10} not in JLCPCB's catalog")
        if tool and need_cad:
            for attempt in range(5):
                p = subprocess.run([tool, "--lcsc_id", code, "--full", "--output", os.path.join(out, "lcsc"),
                                    "--overwrite"], capture_output=True, text=True, cwd=out)
                log = p.stdout + p.stderr
                if "403" not in log and "Failed to fetch" not in log:
                    break
                time.sleep(10 * (attempt + 1))  # (EasyEDA's rate limit)
            for key, pat in (("footprint", r"Footprint name: (.+)"), ("model3d", r"3D model name: (.+)"),
                             ("symbol", r"Symbol name ?: (.+)")):
                m = re.search(pat, log)
                if m:
                    entry[key] = m.group(1).strip()
            if "footprint" not in entry:
                entry["error"] = (log.strip().splitlines() or ["no output"])[-1]
            else:
                entry.pop("error", None)
        index[code] = entry
        with open(ipath, "w") as f:
            json.dump(index, f, indent=1, sort_keys=True)
        got = [k for k in ("footprint", "model3d", "symbol", "datasheet") if entry.get(k)]
        print(f"{code:>10} {entry.get('model') or '?':28} {', '.join(got) or 'nothing'}"
              + (f"  ({entry['error']})" if entry.get("error") else "")
              + ("" if entry.get("datasheet") or not entry.get("datasheet_links") else "  (datasheet: link only)"))


def bom_codes(path):
    return sorted({r["LCSC"].strip().upper() for r in csv.DictReader(open(path)) if r.get("LCSC", "").strip()})


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print(__doc__.strip())
        sys.exit(0 if len(sys.argv) > 1 else 2)
    if sys.argv[1] == "--cost" and len(sys.argv) < 3 or sys.argv[1] == "--code" and len(sys.argv) < 3:
        sys.exit(f"{sys.argv[1]} needs an argument; see --help")
    if sys.argv[1] == "--cost":
        cost(sys.argv[2], [int(a) for a in sys.argv[3:]] or [5])
        sys.exit()
    if sys.argv[1] == "--fetch":
        args, out, codes, force = sys.argv[2:], "lcsc", [], False
        while args:
            a = args.pop(0)
            if a == "--out":
                out = args.pop(0)
            elif a == "--bom":
                codes += bom_codes(args.pop(0))
            elif a == "--force":
                force = True
            else:
                codes.append(a)
        if not codes:
            sys.exit("--fetch needs LCSC numbers or --bom; see --help")
        fetch(codes, os.path.abspath(out), force)
        sys.exit()
    if sys.argv[1] == "--code":
        hit = by_code(sys.argv[2].upper())
        res = [row(hit)] if hit else []
    else:
        res = lookup(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    for r in res:
        print(f'{r["lcsc"]:>10} {r["lib"]:9} {r["pcba"]:8} {r["stock"]:>8} ${r["p1"]}/{r["p10"]} {r["model"]} [{r["package"]}] {r["brand"]}'
              f'{"" if r["buyable"] else " NOT BUYABLE"}{" (catalog status: " + r["status"] + ")" if r["status"] else ""}'
              f'\n{"":12}{r["describe"]}')
        if sys.argv[1] == "--code":
            if not r["stock"]:
                print(f'{"":12}{preorder_text(hit)}')
            print(f'{"":12}{idle_text(r["lcsc"])}')
