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
| `lcsc/datasheets/C<n>_<model>.pdf` | the datasheet |
| `lcsc/index.json` | each LCSC number's footprint, 3D model, symbol and datasheet |

Datasheets come from JLCPCB's own file store, which serves the PDF directly. If that fails, the tool tries LCSC's and
the maker's links; the links are kept in the part's `.json` either way. A part whose footprint is already fetched
still gets its datasheet if it's missing.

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
SOIC by 270°, and a USB-C or a module can be offset. `jlc_cpl.py` measures each correction instead of relying on a
lookup table, then writes JLCPCB's placement file (CPL) with the corrections applied.

    KIPY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
    python3 jlc_lookup.py --fetch --bom myboard/bom.csv --out lcsc     # LCSC's footprints first
    $KIPY jlc_cpl.py measure myboard lcsc                              # -> myboard/jlc_cpl.json
    kicad-cli pcb export pos --format csv --units mm -o pos.csv myboard/myboard.kicad_pcb
    python3 jlc_cpl.py apply --pos pos.csv --bom myboard/bom.csv --fixes myboard/jlc_cpl.json --out cpl.csv

`myboard/` is a KiCad project folder holding `myboard.kicad_pcb`, `myboard.kicad_sch` (for the pin names) and a
`bom.csv` with the LCSC and Designator columns. `jlc_cpl.py myboard lcsc`, without `measure`, still works.

### measure

Runs in KiCad's Python. For each assembled part it compares the footprint on the board with LCSC's footprint for its
LCSC number, and finds the rotation (0, 90, 180 or 270°) and origin shift that put LCSC's pads onto yours. Pads are
paired in this order:
1. **By pin name**, where both sides name the pins. Ours come from the schematic (through kicad-cli's netlist), LCSC's
   from its symbol (`lcsc/lcsc.kicad_sym`). Libraries don't always number a part's pins alike: KiCad's LEDs have the
   cathode on pad 1, LCSC's the anode, and pairing by pad number would turn such a part round. `+` and `-` mean anode and
   cathode.
2. **By pad number.** Pad sizes differ between libraries, so pads within 0.5 mm count as matching.
3. **By pad layout**, for footprints numbered differently (a 4-pad button against a 2-pad one, a USB-C's paired pads).

The output says, for each part, which of these matched it and whether the pin names agreed. Shifts under 0.15 mm are
dropped as pad-length noise. It is keyed by KiCad footprint name:

    "SOT-23": {"rotation": 180, "dx": 0, "dy": 0, "lcsc": "C8545"}

- `rotation` is in degrees, anticlockwise.
- `dx` and `dy` are in mm, in the footprint's own frame, y up.

It reports, rather than corrects:
- **No match:** usually a wrong LCSC number or a wrong footprint. Check it by hand.
- **Mirrored:** the footprint matches LCSC's mirror image, so one of them is drawn from the wrong side.
- **Polarity unchecked:** a polarised part (its pins have names, not only numbers) whose pad layout looks the same
  turned half round, and whose pin names couldn't be compared. Which way round it goes then rests on the two
  libraries numbering it alike.

### apply

Plain Python. Turns KiCad's position file into JLCPCB's CPL: JLCPCB's column names, only the parts in the BOM, and each
part's correction added.
- **Top side:** rotation plus the correction; position plus `(dx, dy)` turned by the part's rotation.
- **Bottom side:** rotation is 180 − KiCad's plus the correction, as KiKit's JLCPCB export does. JLCPCB turns a part
  over about its X axis, KiCad about its Y axis. This hasn't been checked against a real order, so `apply` lists the
  bottom-side parts to check in JLCPCB's preview.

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

## Tests

    python3 -m unittest discover -s tests

They need no KiCad, network or easyeda2kicad.
