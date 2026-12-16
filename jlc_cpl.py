"""JLCPCB's placement corrections for a KiCad board, and a JLCPCB placement file (CPL) with them applied.

    KIPY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
    python3 jlc_lookup.py --fetch --bom myboard/bom.csv --out lcsc     # LCSC's footprints, first
    $KIPY jlc_cpl.py measure myboard [lcsc]                            # -> myboard/jlc_cpl.json
    python3 jlc_cpl.py apply --pos pos.csv --bom bom.csv --fixes myboard/jlc_cpl.json --out cpl.csv

measure (KiCad's Python): each assembled part's footprint on the board against LCSC's own footprint for its LCSC
number, the one JLCPCB places from, and the rotation and origin shift that take LCSC's onto ours. myboard/ is a KiCad
project folder: myboard.kicad_pcb, myboard.kicad_sch (for the pin names), and a bom.csv with the columns LCSC and
Designator. (`jlc_cpl.py myboard` alone still means measure.)

apply (plain Python): KiCad's position file (kicad-cli pcb export pos --format csv --units mm) to JLCPCB's CPL:
JLCPCB's column names, only the parts in the BOM, and each part's correction added. Top side: rotation + the
correction, position + the shift turned with the part. Bottom side: rotation 180 - KiCad's + the correction, as
KiKit's JLCPCB export does (JLCPCB turns a part over about its X axis, KiCad about its Y axis); not yet checked
against a real JLCPCB order here, so the run lists the bottom parts to check in JLCPCB's preview.

How measure pairs the pads:
- by pin name where both sides name them: ours from the schematic (kicad-cli's netlist), LCSC's from its symbol
  (lcsc/lcsc.kicad_sym). Libraries don't always number a part's pins alike: KiCad's LEDs have K on pad 1, LCSC's
  A, and pairing by number would turn such a part round
- else by pad number, at the best of 0 / 90 / 180 / 270 degrees (pad sizes differ between libraries: within 0.5 mm
  counts)
- else by the pad layout (a button's 4 pads against 2, a USB-C's paired pads)
What it reports rather than corrects:
- a part that matches no way: a wrong LCSC number, or a wrong footprint
- a footprint that matches LCSC's mirror image: drawn from the wrong side
- a polarised part (its pins have names, not just numbers) with a pad layout that looks the same turned half round,
  whose pin names couldn't be compared: which way round it goes then rests on the two libraries numbering it alike
"""
import csv
import json
import math
import os
import re
import statistics
import subprocess
import sys

pcbnew = None                                     # (imported by measure only: apply runs on any Python)


# --- geometry -----------------------------------------------------------------------------------------------------
def rot(p, deg):
    a = math.radians(deg)
    return (p[0] * math.cos(a) - p[1] * math.sin(a), p[0] * math.sin(a) + p[1] * math.cos(a))


def mirror(pads_by_number):
    return {n: [(-x, y) for x, y in pts] for n, pts in pads_by_number.items()}


def by_number(o, e, tol=0.5):
    """(rotation, shift, worst mm) taking e's pads onto o's, pad number to pad number; None if no fit within tol"""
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
    return best if best[2] <= tol else None


def by_layout(po, pe, tol=0.5):
    """the same from pad positions alone (lists of points)"""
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
    return (best[1], best[2], best[3]) if best and best[3] <= tol else None


# --- pin names ----------------------------------------------------------------------------------------------------
NO_NAME = ("", "NC", "DNC", "~")


def norm(name, number=""):
    n = re.sub(r"[~{}\s]", "", name or "").upper()
    if number and n.endswith("_" + number.upper()):
        n = n[:-len(number) - 1]               # (kicad-cli's netlist writes "K_1": the name, then the number)
    # (+ is the anode and - the cathode, as on any polarised part: it was the other way round until 2026-12-16, which turned
    # a SOD-123 Schottky, LCSC C8598, half round: its pad 1 is named "-" and carries the silkscreen's cathode bar)
    return {"CATHODE": "K", "ANODE": "A", "+": "A", "-": "K"}.get(n, n)


def symmetric(points, tol=0.3):
    """the pad layout looks the same turned half round: the layout alone can't say which way round it goes"""
    if len(points) < 2:
        return False
    cx = statistics.mean(p[0] for p in points)
    cy = statistics.mean(p[1] for p in points)
    c = [(x - cx, y - cy) for x, y in points]
    return all(min(math.dist((-x, -y), q) for q in c) <= tol for x, y in c)


def polarised(names):
    """pins named (K / A, +, VIN ...), not just numbered: which way round the part goes matters"""
    real = [n for n in names.values() if n not in NO_NAME]
    return bool(real) and not all(n.isdigit() for n in real)


def compare_names(e, ours, theirs):
    """How LCSC's pin numbering relates to ours, by pin name:
    ("renumbered", e with LCSC's pads renumbered to ours) where the names put them on other numbers,
    ("same", None) where the names agree with the numbering, ("conflict", None) where names can't be reconciled,
    ("none", None) where there are fewer than two names in common"""
    on, tn = {}, {}
    for num, nm in (ours or {}).items():
        if nm not in NO_NAME:
            on.setdefault(nm, set()).add(num)
    for num, nm in (theirs or {}).items():
        if nm not in NO_NAME:
            tn.setdefault(nm, set()).add(num)
    common = [n for n in on if n in tn]
    if len(common) < 2:
        return "none", None
    # pins named once on each side decide; names used for several pins (GND x 3, I/O1 x 2) only when nothing else
    unique = [n for n in common if len(on[n]) == 1 and len(tn[n]) == 1]
    if len(unique) >= 2:
        if all(on[n] == tn[n] for n in unique):
            return "same", None
        moved = {next(iter(tn[n])): next(iter(on[n])) for n in unique}
        return "renumbered", {moved[num]: xy for num, xy in e.items() if num in moved}
    if all(on[n] == tn[n] for n in common):
        return "same", None
    return "conflict", None


def our_pin_names(d, name):
    """ref -> {pad number: pin name}, from the schematic's netlist (kicad-cli)"""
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
    """{pad number: pin name} for an LCSC symbol in lib/lcsc.kicad_sym"""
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


# --- measuring one part -----------------------------------------------------------------------------------------
def match(po, pe, ours=None, theirs=None, layout=None):
    """Our pads po and LCSC's pe ({number: [(x, y) mm, y up]}), our pin names and LCSC's. Returns
    (fix or None, how, warnings): fix = (rotation, (dx, dy), worst mm)."""
    warn = []
    kind, renamed = compare_names(pe, ours, theirs)
    if kind == "renumbered":
        fix, how = by_number(po, renamed), "by pin name (the libraries number the pins differently)"
    else:
        fix = by_number(po, pe)
        how = {"same": "by pad number, pin names agree", "conflict": "by pad number (pin names don't reconcile)",
               "none": "by pad number (no pin names to compare)"}[kind]
        if fix and kind in ("none", "conflict") and polarised(ours or {}) and \
                symmetric([p for v in po.values() for p in v]):
            warn.append("polarised, and its pin names couldn't be checked against LCSC's: "
                        "check which way round it sits in JLCPCB's preview")
    if fix is None:
        # (before falling back to the layout, which a mirror image of a symmetric package would also fit)
        mirrored = by_number(po, mirror(renamed if kind == "renumbered" else pe))
        if mirrored:
            return None, "matches LCSC's footprint mirrored: one of the two is drawn from the wrong side", warn
        lo = layout or ([p for v in po.values() for p in v], [p for v in pe.values() for p in v])
        fix, how = by_layout(*lo), "by pad layout (numbered differently)"
        if fix and polarised(ours or {}) and symmetric(lo[0]):
            warn.append("polarised, and matched by pad layout alone: check which way round it sits in the preview")
    if fix is None:
        return None, "matches LCSC's footprint no way: a wrong LCSC number, or a wrong footprint", warn
    return fix, how, warn


def tidy(fix):
    """(shifts under 0.15 mm are the two libraries' pad lengths, not a different origin)"""
    r, t, worst = fix
    return {"rotation": r, "dx": round(t[0], 3) if abs(t[0]) >= 0.15 else 0,
            "dy": round(t[1], 3) if abs(t[1]) >= 0.15 else 0}


def fp_pads(fp, numbered):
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


def measure(d, lib):
    global pcbnew
    import pcbnew as _p
    pcbnew = _p
    name = os.path.basename(d)
    index = json.load(open(os.path.join(lib, "index.json")))
    board = pcbnew.LoadBoard(os.path.join(d, name + ".kicad_pcb"))
    ours = our_pin_names(d, name)
    out_path = os.path.join(d, "jlc_cpl.json")
    old = json.load(open(out_path)) if os.path.exists(out_path) else {}
    result = {"_about": old.get("_about", "JLCPCB's placement corrections per KiCad footprint (jlc_cpl.py measure: "
                                          "github.com/kronicd/jlcpcb_tool)")}
    problems, warnings, seen = 0, 0, {}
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
        theirs = lcsc_pin_names(lib, index[code].get("symbol"))
        for ref in refs[:1]:                              # (one of each: same footprint, same answer)
            f0 = board.FindFootprintByReference(ref)
            if f0 is None:
                continue
            f = pcbnew.FOOTPRINT(f0)
            if f.IsFlipped():                             # (a bottom part: compared as drawn, top side up)
                f.Flip(f.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            f.SetOrientationDegrees(0)
            fp_name = str(f0.GetFPID().GetLibItemName())
            fix, how, warn = match(fp_pads(f, True), fp_pads(e, True), ours.get(ref, {}), theirs,
                                   (fp_pads(f, False), fp_pads(e, False)))
            if fix is None:
                print(f"{ref:6s} {code:9s} {fp_name}: {how} ({fpe}): check it")
                problems += 1
                continue
            c = tidy(fix)
            if fp_name in seen and (seen[fp_name][0]["rotation"] != c["rotation"] or
                                    math.dist((seen[fp_name][0]["dx"], seen[fp_name][0]["dy"]), (c["dx"], c["dy"])) > 0.2):
                print(f"{ref:6s} {code:9s} {fp_name}: LCSC's footprints disagree ({seen[fp_name][1]} wants "
                      f"{seen[fp_name][0]}, this {c}): check both")
                problems += 1
            seen.setdefault(fp_name, (c, code))
            print(f"{ref:6s} {code:9s} {fp_name[:40]:40s} turn {c['rotation']:3d}, shift ({c['dx']:+.2f}, "
                  f"{c['dy']:+.2f}) mm, pads within {fix[2]:.2f} mm, {how}")
            for w in warn:
                print(f"{'':16s} WARNING: {w}")
                warnings += 1
            if c["rotation"] or c["dx"] or c["dy"]:
                prev = result.get(fp_name, {}).get("lcsc", "")
                result[fp_name] = dict(c, lcsc=", ".join(sorted(set(filter(None, prev.split(", ") + [code])))))
    with open(out_path, "w") as fh:
        json.dump(result, fh, indent=1)
        fh.write("\n")
    print(f"jlc_cpl: {len(result) - 1} footprints corrected -> {out_path}"
          + (f"; {problems} to check" if problems else "") + (f"; {warnings} warnings" if warnings else ""))
    return 1 if problems else 0


# --- applying ---------------------------------------------------------------------------------------------------
def place(x, y, rotation, side, fix):
    """KiCad's placement (mm, y up, degrees counter-clockwise, "top" / "bottom") to JLCPCB's, with a correction"""
    bottom = side.lower().startswith("b")
    r, dx, dy = (fix or {}).get("rotation", 0), (fix or {}).get("dx", 0), (fix or {}).get("dy", 0)
    a = math.radians(rotation)
    x += dx * math.cos(a) - dy * math.sin(a)            # (the shift is in the footprint's frame: turned with it)
    y += dx * math.sin(a) + dy * math.cos(a)
    out = ((180 - rotation) if bottom else rotation) + r
    return x, y, out % 360, "Bottom" if bottom else "Top"


def apply(pos_rows, designators, fixes):
    """KiCad position-file rows (Ref, Package, PosX, PosY, Rot, Side) to CPL rows for the designators in the BOM.
    Returns (rows, corrected refs, bottom refs)."""
    rows, fixed, bottom = [], [], []
    for r in pos_rows:
        if r["Ref"] not in designators:
            continue
        f = fixes.get(r["Package"])
        x, y, rotation, side = place(float(r["PosX"]), float(r["PosY"]), float(r["Rot"]), r["Side"], f)
        if f:
            fixed.append(r["Ref"])
        if side == "Bottom":
            bottom.append(r["Ref"])
        rows.append([r["Ref"], f"{x:.6f}mm", f"{y:.6f}mm", f"{rotation:.6f}", side])
    return rows, fixed, bottom


def apply_cli(args):
    opts = {}
    while args:
        a = args.pop(0)
        if a in ("--pos", "--bom", "--fixes", "--out"):
            opts[a[2:]] = args.pop(0)
        else:
            sys.exit(f"apply: unknown argument {a}")
    if not {"pos", "bom", "out"} <= set(opts):
        sys.exit("apply needs --pos, --bom and --out (and --fixes, the jlc_cpl.json)")
    designators = set()
    for row in csv.DictReader(open(opts["bom"])):
        designators.update(r.strip() for r in row["Designator"].split(",") if r.strip())
    fixes = {}
    if opts.get("fixes") and os.path.exists(opts["fixes"]):
        fixes = {k: v for k, v in json.load(open(opts["fixes"])).items() if not k.startswith("_")}
    pos = list(csv.DictReader(open(opts["pos"])))
    rows, fixed, bottom = apply(pos, designators, fixes)
    with open(opts["out"], "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
        w.writerows(rows)
    missing = designators - {r["Ref"] for r in pos}
    print(f"cpl: {len(rows)} parts, {len(fixed)} turned / moved for JLCPCB's footprints"
          + (f"; in the BOM but not on the board: {', '.join(sorted(missing))}" if missing else ""))
    if bottom:
        print(f"cpl: {len(bottom)} on the bottom ({', '.join(bottom[:12])}{' ...' if len(bottom) > 12 else ''}): "
              "the bottom-side convention is KiKit's, not yet checked against an order here: check them in JLCPCB's "
              "preview")
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        sys.exit(0 if a else 2)
    if a[0] == "apply":
        sys.exit(apply_cli(a[1:]))
    if a[0] == "measure":
        a = a[1:]
    if not a:
        sys.exit("measure needs the board's folder; see --help")
    sys.exit(measure(os.path.abspath(a[0]), os.path.abspath(a[1] if len(a) > 1 else "lcsc")))
