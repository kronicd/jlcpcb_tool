"""JLCPCB's placement corrections for a board: each assembled part's footprint against LCSC's own footprint for its
LCSC number (the one JLCPCB places from), pad by pad, and the rotation and origin shift that take LCSC's onto ours.

    KIPY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
    python3 jlc_lookup.py --fetch --bom myboard/bom.csv --out lcsc    # LCSC's footprints, first
    $KIPY jlc_cpl.py myboard [lcsc]                                   # -> myboard/jlc_cpl.json

myboard/ is a KiCad project folder: myboard.kicad_pcb, and a bom.csv with the columns LCSC and Designator. To use
the result: each part's rotation plus "rotation", its position plus (dx, dy) turned by its rotation (README.md). The match is by pad number, at the best of 0 / 90 / 180 / 270 degrees
(pad sizes differ between libraries: within 0.5 mm counts); where the two number their pads differently (a button's
4 pads against 2, a USB-C's paired pads), by the pad layout instead, and the result says so. A part whose pads don't
match either way is reported, not corrected: look at it (a wrong LCSC number, or a footprint mirrored or wrong).
"""
import csv
import json
import math
import os
import re
import statistics
import subprocess
import sys

import pcbnew


def pads(fp, numbered):
    out = {} if numbered else []
    for p in fp.Pads():
        if p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH:
            continue
        q = p.GetFPRelativePosition()
        xy = (pcbnew.ToMM(q.x), -pcbnew.ToMM(q.y))      # (y up, as KiCad's placement file is)
        if numbered:
            out.setdefault(p.GetNumber(), []).append(xy)
        else:
            out.append(xy)
    return out


def rot(p, deg):
    a = math.radians(deg)
    return (p[0] * math.cos(a) - p[1] * math.sin(a), p[0] * math.sin(a) + p[1] * math.cos(a))


def norm(name, number=""):
    n = re.sub(r"[~{}\s]", "", name or "").upper()
    if number and n.endswith("_" + number.upper()):
        n = n[:-len(number) - 1]               # (kicad-cli's netlist writes "K_1": the name, then the number)
    return {"CATHODE": "K", "ANODE": "A", "+": "K", "-": "A"}.get(n, n)


def our_pin_names(d, name):
    """ref -> {pad number: pin name}, from the schematic's netlist"""
    cli = os.environ.get("KICAD_CLI") or next((c for c in ("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
                                                           "/usr/bin/kicad-cli") if os.path.exists(c)), "kicad-cli")
    sch, out = os.path.join(d, name + ".kicad_sch"), os.path.join(d, ".jlc_cpl.net")
    names = {}
    if not os.path.exists(sch):
        return names
    subprocess.run([cli, "sch", "export", "netlist", "-o", out, sch], capture_output=True)
    if os.path.exists(out):
        for ref, pin, fn in re.findall(r'\(node\s+\(ref "([^"]+)"\)\s+\(pin "([^"]+)"\)\s+\(pinfunction "([^"]*)"\)',
                                       open(out).read()):
            names.setdefault(ref, {})[pin] = norm(fn, pin)
        os.remove(out)
    return names


def lcsc_pin_names(lib, symbol):
    """{pad number: pin name} for an LCSC symbol in lcsc.kicad_sym"""
    path = os.path.join(lib, "lcsc.kicad_sym")
    if not symbol or not os.path.exists(path):
        return {}
    t = open(path).read()
    i = t.find(f'(symbol "{symbol.replace("/", "_")}"')
    if i < 0:
        return {}
    indent = t[t.rfind("\n", 0, i) + 1:i]          # (the next symbol at the same depth ends this one)
    j = t.find("\n" + indent + "(symbol ", i + 1)
    seg = t[i:j if j > 0 else len(t)]
    return {num: norm(nm) for nm, num in re.findall(r'\(pin \w+ \w+.*?\(name "([^"]*)".*?\(number "([^"]+)"', seg, re.S)}


def renumber_by_name(o, e, ours, theirs):
    """LCSC's pads renumbered to ours wherever the two pin names agree (None if that can't be done cleanly)"""
    if not ours or not theirs:
        return None
    on = {}
    for num, nm in ours.items():
        if nm and nm not in ("NC", "DNC", "~"):
            on.setdefault(nm, []).append(num)
    tn = {}
    for num, nm in theirs.items():
        if nm and nm not in ("NC", "DNC", "~"):
            tn.setdefault(nm, []).append(num)
    common = [n for n in on if n in tn and len(on[n]) == 1 and len(tn[n]) == 1]
    if len(common) < 2:
        return None
    moved = {tn[n][0]: on[n][0] for n in common}
    if all(a == b for a, b in moved.items()):
        return "same"                              # (named alike and numbered alike: the numbers can be trusted)
    out = {}
    for num, xy in e.items():
        if num in moved:
            out[moved[num]] = xy
    return out


def by_number(o, e):
    common = [n for n in o if n in e and n and len(o[n]) == 1 and len(e[n]) == 1]
    if len(common) < 2:
        return None
    best = None
    for r in (0, 90, 180, 270):
        pr = {n: rot(e[n][0], r) for n in common}
        t = (statistics.mean(o[n][0][0] - pr[n][0] for n in common),
             statistics.mean(o[n][0][1] - pr[n][1] for n in common))
        d = max(math.dist((pr[n][0] + t[0], pr[n][1] + t[1]), o[n][0]) for n in common)
        if best is None or d < best[2]:
            best = (r, t, d)
    return best if best[2] <= 0.5 else None


def by_layout(po, pe):
    best = None
    for r in (0, 90, 180, 270):
        pr = [rot(p, r) for p in pe]
        for a in pr:
            for b in po:
                t = (b[0] - a[0], b[1] - a[1])
                d = [min(math.dist((q[0] + t[0], q[1] + t[1]), o) for o in po) for q in pr]
                s = statistics.median(d) + 0.2 * max(d)
                if best is None or s < best[0]:
                    best = (s, r, t, max(d))
    return (best[1], best[2], best[3]) if best and best[3] <= 0.5 else None


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    d = os.path.abspath(sys.argv[1])
    name = os.path.basename(d)
    lib = os.path.abspath(sys.argv[2] if len(sys.argv) > 2 else "lcsc")
    index = json.load(open(os.path.join(lib, "index.json")))
    board = pcbnew.LoadBoard(os.path.join(d, name + ".kicad_pcb"))
    ours = our_pin_names(d, name)
    out_path = os.path.join(d, "jlc_cpl.json")
    old = json.load(open(out_path)) if os.path.exists(out_path) else {}
    result = {"_about": old.get("_about", "JLCPCB's placement corrections per KiCad footprint: tools/jlc_cpl.py")}
    problems = 0
    seen = {}
    for row in csv.DictReader(open(os.path.join(d, "bom.csv"))):
        code = row["LCSC"].strip().upper()
        if not code:
            continue
        refs = [r.strip() for r in row["Designator"].split(",") if r.strip()]
        fpe = index.get(code, {}).get("footprint")
        if not fpe:
            print(f"{refs[0]:6s} {code:9s} no LCSC footprint fetched (jlc_lookup.py --fetch)")
            problems += 1
            continue
        e = pcbnew.FootprintLoad(os.path.join(lib, "lcsc.pretty"), fpe)
        for ref in refs[:1]:                              # (one of each: same footprint, same answer)
            f0 = board.FindFootprintByReference(ref)
            if f0 is None:
                continue
            f = pcbnew.FOOTPRINT(f0)
            f.SetOrientationDegrees(0)
            fp_name = str(f0.GetFPID().GetLibItemName())
            po, pe = pads(f, True), pads(e, True)
            renamed = renumber_by_name(po, pe, ours.get(ref, {}), lcsc_pin_names(lib, index[code].get("symbol")))
            if isinstance(renamed, dict):
                hit, how = by_number(po, renamed), "by pin name (the libraries number the pins differently)"
            else:
                hit = by_number(po, pe)
                how = "by pad number, pin names agree" if renamed == "same" else "by pad number (no pin names to compare)"
            if hit is None:
                hit, how = by_layout(pads(f, False), pads(e, False)), "by pad layout (numbered differently)"
            if hit is None:
                print(f"{ref:6s} {code:9s} {fp_name}: does NOT match LCSC's {fpe}: check it")
                problems += 1
                continue
            r, t, worst = hit
            # (shifts under 0.15 mm are the two libraries' pad lengths, not a different origin)
            fix = {"rotation": r, "dx": round(t[0], 3) if abs(t[0]) >= 0.15 else 0,
                   "dy": round(t[1], 3) if abs(t[1]) >= 0.15 else 0}
            if fp_name in seen and (seen[fp_name][0]["rotation"] != r or
                                    math.dist((seen[fp_name][0]["dx"], seen[fp_name][0]["dy"]), (fix["dx"], fix["dy"])) > 0.2):
                print(f"{ref:6s} {code:9s} {fp_name}: LCSC's footprints disagree ({seen[fp_name][1]} wants "
                      f"{seen[fp_name][0]}, this {fix}): check both")
                problems += 1
            seen.setdefault(fp_name, (fix, code))
            note = f"turn {r:3d}, shift ({fix['dx']:+.2f}, {fix['dy']:+.2f}) mm, pads within {worst:.2f} mm, {how}"
            print(f"{ref:6s} {code:9s} {fp_name[:40]:40s} {note}")
            if r or fix["dx"] or fix["dy"]:
                prev = result.get(fp_name, {}).get("lcsc", "")
                result[fp_name] = dict(fix, lcsc=", ".join(sorted(set(filter(None, prev.split(", ") + [code])))))
    with open(out_path, "w") as fh:
        json.dump(result, fh, indent=1)
        fh.write("\n")
    print(f"jlc_cpl: {len(result) - 1} footprints corrected -> {out_path}" +
          (f"; {problems} to check" if problems else ""))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
