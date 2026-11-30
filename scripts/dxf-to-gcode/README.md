# dxf-to-gcode

Turns a DXF drawing into G-code for a pen plotter built on an **Ender 3 V3 SE**
(pen clamped where the nozzle was; Z axis lifts/lowers the pen).

## Install & run

```
pip install ezdxf
python dxf_to_gcode.py drawing.dxf
```

That writes `drawing.gcode` next to the DXF. The drawing's lower-left corner is placed at (0, 0) of the
plate, with no fitting or centering (add `--fit` / `--center` if you want those). Copy it to the printer's SD card and print it.
Useful options: `--z-down`, `--z-up`, `--draw-speed`, `--units`, `--flip-y`,
`--manual-z` (see `--help`).

## What it handles
LINE, ARC, CIRCLE, ELLIPSE, SPLINE, LWPOLYLINE/POLYLINE (incl. arc bulges), and blocks
(INSERT) — curves are flattened to short segments. TEXT/POINT are skipped (explode text to
curves in your CAD program first). Strokes are reordered nearest-neighbour to cut pen-up travel.
Layers/colors are ignored: everything is drawn with one pen.

## Pen setup (do this once)
1. Mount the pen so the tip is a few mm below where the nozzle tip was, spring-loaded if possible.
2. Remove/raise nothing else; heaters are turned off by the G-code.
3. **Z heights.** The script does a normal `G28` (the CR Touch probes the bed centre), then
   uses Z = **14.0 mm** with the pen on the paper (work) and **17.0 mm** with it lifted
   (travel). Change them with `--z-down` / `--z-up`; lower `--z-down` a fraction of a mm to
   press harder. Make sure the pen can't hit the bed anywhere, including the probe point at
   the bed centre. `--manual-z` homes X/Y only and treats the Z at start as the travel height.
4. **Pen offset & work area.** The pen sits 1.75" right of and 1.25" toward the front of the
   nozzle, but the bed plate was moved to compensate, so the software offset is 0: the pen at
   nozzle (0, 0) is the bottom-left (0, 0) of the paper area, and the usable area is
   **185 × 220 mm** (`--work-w`, `--work-h`). The drawing area defaults to that (no margin).
   If the plate is ever moved back, use `--pen-offset-x 44.45 --pen-offset-y -31.75`.
5. Tape the paper down inside that reachable area.

## Draw the outer edge of the usable area
```
python dxf_to_gcode.py --perimeter
```
Writes `pen_perimeter.gcode`: a rectangle around the full usable area, (0, 0) to (185, 220) mm.
Handy for checking paper placement. `--perimeter-inset 3` pulls it in 3 mm if the carriage bumps
its limits at the very edge.

It also writes `pen_perimeter.dxf` (millimetres, bottom-left at (0, 0)): one layer,
`PEN_DRAWABLE_AREA`, the 185 x 220 rectangle. Open it in CAD as a reference to design inside.

## Setup pause
Every file starts by moving the pen to the front-left corner (0, 0), lowering it onto the
paper, and pausing (`M0`). Use that time to change the speed % or nudge Z from the printer's
menu, then click to start. `--no-pause` skips it.

## Printers
Pick the machine with `--printer` (default `ender3v3se`):

| `--printer` | Bed travel | Usable area from (0, 0) | Z up / Z down |
|---|---|---|---|
| `ender3v3se` | 220 x 220 | 185 x 220 mm (X x Y) | 17 / 14, measured |
| `cr10` | 300 x 300 | 290 x 300 mm (X x Y) | 5 / 0, pen starts on the paper |

**CR-10 start:** put the pen resting on the paper before you press print. That height is
Z 0 (pen down) and pen-up is Z 5. The file never homes Z; it sets Z0 where the pen is, lifts the
pen 5 mm, *then* homes X/Y so the pen can't drag across the paper. Speeds default to
(draw 3500, travel 9000, Z 3000 mm/min); the printer may cap Z below that on its own. Use
`--z-mode home` for a normal full homing instead.

Curves: arcs and splines are flattened to short segments (max error 0.05 mm, `--flatten`) and
every point is kept; nothing is added. Before drawing:
- **Duplicates removed:** a stroke that repeats another one (same points, either direction) is
  dropped so nothing is drawn twice (`--keep-duplicates` to turn off).
- **Joined:** strokes whose ends meet (`--join-tol`, 0.1 mm) become one so the pen lifts less.

CR-10 drawing speed is fast (3500 mm/min) except:
- **Pointy corners** (inside angle under `--corner-angle`, 45 degrees; a square corner is 90):
  `--corner-speed` 250, for `--corner-dist` 2 mm before and after the corner.
- **Long straight lines** (`--long-line-length` 50 mm or more): `--long-line-speed` 800, so the ink
  doesn't dry and go faint.
Set a speed to 0 to turn that rule off. `--join-tol 0` draws every stroke separately.
`--simplify <mm>` is an optional point-thinning extra, off by default. Ender defaults: no joining,
no slowdowns.

Perimeter files: `python dxf_to_gcode.py --printer cr10 --perimeter` writes
`pen_perimeter_cr10.gcode/.dxf`.
Home the pen clear of the bed first: with a pen sticking out below the nozzle, X/Y homing
at low Z can drag it across the paper.

## Layers of one drawing (`--align-to`)
Every file is placed so its drawing's lower-left corner is (0, 0). That's right when each layer
has the same corner marks, but a layer without them (e.g. `str_orange.dxf`) would be shifted to the
corner and no longer line up with the others. Pass any file from the same set to keep the shared frame:
`python dxf_to_gcode.py --printer cr10 str_orange.dxf --align-to str_blk.dxf`
