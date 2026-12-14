# jlcpcb_tool

Command-line tools for JLCPCB assembly (PCBA) orders, built around LCSC part numbers.

- **`jlc_lookup.py`**: looks parts up in JLCPCB's assembly catalogue, prices a BOM, and downloads parts' data.
  Plain Python 3, no packages needed.
- **`jlc_cpl.py`**: works out JLCPCB's placement corrections for a KiCad board. It uses KiCad's Python.

## jlc_lookup.py

    python3 jlc_lookup.py "100nF" 0603                 # search: Basic parts first, then Preferred, then Extended
    python3 jlc_lookup.py --code C8959                 # one part by LCSC number: stock, price, pre-order, idle parts
    python3 jlc_lookup.py --cost bom.csv 1 5 10        # parts cost per board for 1, 5 and 10 boards
    python3 jlc_lookup.py --fetch C8959 C83979 --out lcsc
    python3 jlc_lookup.py --fetch --bom bom.csv --out lcsc

`--cost` reads a JLCPCB-style BOM with the columns LCSC, Qty, Comment and Designator.

It also reports:
- **Library type:** Basic, Preferred Extended or Extended. Each Extended type costs about $3 per order in feeder fees.
- **Assembly type:** Economic or Standard Only.
- **Stock:** any part short of stock for the run.
- **Pre-order:** whether an out-of-stock part can still be pre-ordered.

LCSC numbers are looked up on the part-detail endpoint, because JLCPCB's search leaves some parts out.

`--fetch` saves, for each part:

| Path | What |
|---|---|
| `lcsc/lcsc.pretty/*.kicad_mod` | LCSC's footprint: the one JLCPCB places from |
| `lcsc/lcsc.3dshapes/*.wrl`, `.step` | its 3D model |
| `lcsc/lcsc.kicad_sym` | its symbol |
| `lcsc/parts/C<n>.json` | JLCPCB's catalogue data: stock, prices, attributes, datasheet links |
| `lcsc/datasheets/C<n>_<model>.pdf` | the datasheet, when LCSC or the maker serves the PDF itself |
| `lcsc/index.json` | each LCSC number's footprint, 3D model, symbol and datasheet |

Datasheets often can't be downloaded: LCSC frequently serves a web page instead of the PDF. When that happens, the
links are kept in the part's `.json`.

The footprint, model and symbol come from EasyEDA through [easyeda2kicad](https://pypi.org/project/easyeda2kicad/)
(`pip install easyeda2kicad`). The tool looks for it in this order:
1. `$EASYEDA2KICAD`
2. on `PATH`
3. in a `.toolchain/py/bin` folder in the current directory or one of its parents

EasyEDA rate-limits requests and answers 403 when asked too fast, so each part is retried with a growing wait. Parts
already fetched are skipped; `--force` fetches them again.

## jlc_cpl.py

JLCPCB places each part using its own footprint from LCSC. That footprint's 0° and origin can differ from KiCad's, so
a placement file exported from KiCad turns some parts the wrong way. For example, a SOT-23 can be off by 180° and a
SOIC by 270°, and a USB-C or a module can be offset. `jlc_cpl.py` works out each correction instead of relying on a
lookup table:
1. It compares each assembled part's footprint on the board with LCSC's footprint for its LCSC number, pad by pad
   number.
2. It finds the rotation (0, 90, 180 or 270°) and the origin shift that put LCSC's pads onto yours.

Pads are paired by pin name where both libraries name the pins. The names come from your schematic (through
kicad-cli's netlist) and from LCSC's symbol. Libraries don't always number a part's pins alike: KiCad's LEDs have the
cathode on pad 1, LCSC's the anode. Pairing by pad number alone would turn such a part round. The output says, for
each part, whether it was paired by pin name, by pad number with the names agreeing, or by pad number with no names
to compare.

Usage:

    python3 jlc_lookup.py --fetch --bom myboard/bom.csv --out lcsc     # LCSC's footprints first
    $KIPY jlc_cpl.py myboard lcsc                                      # -> myboard/jlc_cpl.json

`myboard/` is a KiCad project folder: it holds `myboard.kicad_pcb` and a `bom.csv` with the LCSC and Designator
columns. `$KIPY` is KiCad's Python. On macOS that's
`/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3`.

The output is keyed by KiCad footprint name:

    "SOT-23": {"rotation": 180, "dx": 0, "dy": 0, "lcsc": "C8545"}

- `rotation` is in degrees, anticlockwise.
- `dx` and `dy` are in mm, in the footprint's own frame, y up.

To apply it to the placement file, add each `rotation` to the part's rotation, and add `(dx, dy)`, turned by the
part's rotation, to its position.

If two footprints number their pads differently (a 4-pad button against a 2-pad symbol, say), they're matched by pad
layout instead, and the output says so. A part that matches neither way is reported rather than corrected: check it
by hand. It usually means a wrong LCSC number, or a mirrored or wrong footprint.

Why this works:
- **Positions:** [JLCPCB's CPL specification](https://jlcpcb.com/help/article/pick-place-file-for-pcb-assembly)
  defines Mid X / Mid Y as the part's centroid, not the footprint's origin. LCSC's footprints have their origin at the
  centre of their pads, to within about 0.15 mm, so the shift from our origin to theirs is the shift to that centroid.
  For a USB-C or ESP32 module, KiCad's origin sits 1.5–3.8 mm from the pad centre.
- **Rotations:** they're anticlockwise, with JLCPCB's own footprint at 0°. That's the same convention as
  [JITX's JLCPCB export](https://docs.jitx.com/en/latest/_modules/jitxlib/jlcpcb/export/orientation.html), which
  measures corrections the same way. The measured results also match the long-used community tables, for example
  [kicad_jlcpcba's rotations.cf](https://github.com/essele/kicad_jlcpcba/blob/master/rotations.cf): SOT-23 180°,
  SOIC-8 / TSSOP / MSOP 270°. Those tables tell a 90° correction from a 270° one, so they confirm the sign.

Still look at JLCPCB's assembly preview before ordering.
