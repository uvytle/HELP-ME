#!/usr/bin/env python3
"""Convert a DXF drawing into G-code for a pen plotter built on an Ender 3 V3 SE or CR-10
(choose with --printer ender3v3se | cr10).

The pen replaces the hotend. "Pen up / pen down" is done with the Z axis, so no
servo or extra hardware is needed. No heaters are turned on and nothing extrudes.

Usage:
    python dxf_to_gcode.py drawing.dxf                 # writes drawing.gcode
    python dxf_to_gcode.py drawing.dxf -o out.gcode

Run with --help for all options. See README.md for pen setup.
"""
import argparse
import math
import sys
from pathlib import Path

try:
    import ezdxf
    from ezdxf import disassemble
    from ezdxf.path import make_path
except ImportError:
    sys.exit("Missing dependency. Install it with:  pip install ezdxf")

# $INSUNITS code -> millimetres per drawing unit
UNIT_TO_MM = {0: 1.0, 1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 8: 0.0254}

# Per-printer settings. bed = nozzle travel in X and Y (mm); work_w/work_h = usable paper
# area measured from the bottom-left (0, 0) with the pen attached; z_up/z_down = pen
# travel/work heights (mm). Pick one with --printer; any of these can still be overridden
# by flags. "z_measured": False means the Z heights are placeholders.
PRINTERS = {
    "ender3v3se": dict(label="Ender 3 V3 SE", bed=220.0, work_w=185.0, work_h=220.0,
                       z_up=17.0, z_down=14.0, z_measured=True, z_mode="home",
                       draw_speed=2000, travel_speed=6000, z_speed=1500,
                       join_tol=0.0, corner_speed=0, long_line_speed=0),
    # CR-10: Z 0 is wherever the pen is resting on the paper when the print starts
    # (nothing homes Z); pen-up is 5 mm above that. Moves between strokes are fast, but
    # drawing is slow because the attachment wiggles at speed.
    "cr10": dict(label="Ender CR-10", bed=300.0, work_w=290.0, work_h=300.0,
                 z_up=5.0, z_down=0.0, z_measured=True, z_mode="paper",
                 draw_speed=3500, travel_speed=9000, z_speed=3000,
                 join_tol=0.1, corner_speed=250, long_line_speed=800),
}
BED = PRINTERS["ender3v3se"]["bed"]  # only used by tools that import this module directly

# The pen is physically 1.75" right of and 1.25" toward the front of the nozzle, but the
# bed plate has been moved to compensate. So the pen at nozzle (0, 0) is the bottom-left
# (0, 0) of the usable paper area, and no software offset is needed (default 0). If the
# plate is ever put back, pass --pen-offset-x 44.45 --pen-offset-y -31.75 instead.
PEN_OFFSET_X = 0.0
PEN_OFFSET_Y = 0.0

# Usable plate area, mm, measured from the bottom-left corner (0, 0).
WORK_W = 185.0
WORK_H = 220.0


def collect_polylines(msp, flatten_dist):
    """Return a list of polylines ([(x, y), ...], is_closed) in drawing units.

    recursive_decompose explodes INSERT (blocks), hatches' edges, dimensions, etc.
    into plain primitives; make_path + flattening turns arcs, circles, ellipses,
    splines and polylines (incl. bulges) into straight segments.
    """
    out = []
    for e in disassemble.recursive_decompose(msp):
        try:
            path = make_path(e)
        except TypeError:
            continue  # TEXT, POINT, etc. - not drawable as strokes
        for sub in path.sub_paths():
            pts = [(v.x, v.y) for v in sub.flattening(flatten_dist)]
            if len(pts) >= 2:
                closed = math.dist(pts[0], pts[-1]) < 1e-6
                out.append((pts, closed))
    return out


def bounds(polys):
    xs = [p[0] for pl, _ in polys for p in pl]
    ys = [p[1] for pl, _ in polys for p in pl]
    return min(xs), min(ys), max(xs), max(ys)


def _rdp(pts, tol):
    """Ramer-Douglas-Peucker on an open point list (iterative, keeps both ends)."""
    n = len(pts)
    if n < 3:
        return list(pts)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = pts[a]
        bx, by = pts[b]
        dx, dy = bx - ax, by - ay
        seg = math.hypot(dx, dy)
        far, far_d = -1, tol
        for i in range(a + 1, b):
            px, py = pts[i]
            if seg < 1e-12:
                d = math.hypot(px - ax, py - ay)
            else:
                d = abs(dx * (ay - py) - (ax - px) * dy) / seg
            if d > far_d:
                far, far_d = i, d
        if far >= 0:
            keep[far] = True
            stack += [(a, far), (far, b)]
    return [p for p, k in zip(pts, keep) if k]


def simplify_polylines(polys, tol):
    """Thin out the many tiny segments that flattened curves produce. Keeps every shape
    within `tol` mm of the original. Closed loops are split at their farthest point so
    both ends of the loop survive."""
    if tol <= 0:
        return polys
    out = []
    for pl, closed in polys:
        if len(pl) < 3:
            out.append((pl, closed))
        elif closed:
            k = max(range(1, len(pl) - 1), key=lambda i: math.dist(pl[0], pl[i])) if len(pl) > 3 else 1
            a = _rdp(pl[:k + 1], tol)
            b = _rdp(pl[k:], tol)
            out.append((a[:-1] + b, True))
        else:
            out.append((_rdp(pl, tol), False))
    return out


def join_polylines(polys, tol):
    """Chain open strokes whose ends touch (within `tol` mm) into single longer strokes,
    so the pen lifts less. No points are dropped or moved: each stroke's points are kept
    exactly and only the touching end points are merged. A chain that comes back to its
    own start becomes a closed loop."""
    if tol <= 0 or len(polys) < 2:
        return polys

    def key(p):
        return (math.floor(p[0] / tol), math.floor(p[1] / tol))

    pieces = {i: [list(pl), c] for i, (pl, c) in enumerate(polys)}
    grid = {}

    def add(i, e):
        p = pieces[i][0][0 if e == 0 else -1]
        grid.setdefault(key(p), set()).add((i, e))

    def drop(i, e):
        p = pieces[i][0][0 if e == 0 else -1]
        grid[key(p)].discard((i, e))

    def nearest_end(p):
        kx, ky = key(p)
        best, best_d = None, tol
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j, e in grid.get((kx + dx, ky + dy), ()):
                    q = pieces[j][0][0 if e == 0 else -1]
                    d = math.hypot(p[0] - q[0], p[1] - q[1])
                    if d <= best_d:
                        best, best_d = (j, e), d
        return best

    for i, (pl, c) in enumerate(polys):
        if not c:
            add(i, 0)
            add(i, 1)

    for i in list(pieces):
        if i not in pieces or pieces[i][1]:
            continue
        drop(i, 0)
        drop(i, 1)
        pts = pieces[i][0]
        for flip in (False, True):
            if flip:
                pts.reverse()
            while True:
                hit = nearest_end(pts[-1])
                if hit is None:
                    break
                j, e = hit
                drop(j, 0)
                drop(j, 1)
                seg = pieces[j][0]
                pts.extend((seg if e == 0 else seg[::-1])[1:])
                del pieces[j]
        if len(pts) > 2 and math.dist(pts[0], pts[-1]) <= tol:
            pts[-1] = pts[0]
            pieces[i][1] = True
        else:
            add(i, 0)
            add(i, 1)
    return [(pl, c) for pl, c in pieces.values()]


def transform(polys, scale, dx, dy):
    return [([(x * scale + dx, y * scale + dy) for x, y in pl], c) for pl, c in polys]


def order_polylines(polys, start=(0.0, 0.0)):
    """Greedy nearest-neighbour ordering to cut pen-up travel. Open paths may be
    reversed; closed paths are left alone (the pen just starts at one end).

    Endpoints live in a coarse grid so each lookup only scans nearby cells; a plain
    scan of every stroke per step is far too slow for drawings with 10k+ strokes."""
    n = len(polys)
    if n == 0:
        return []
    xs = [p[0] for pl, _ in polys for p in (pl[0], pl[-1])]
    ys = [p[1] for pl, _ in polys for p in (pl[0], pl[-1])]
    x0, y0 = min(xs), min(ys)
    w, h = max(xs) - x0, max(ys) - y0
    cell = max(math.sqrt(max(w * h, 1e-9) / n) * 2, 1e-3, max(w, h) / 2000)
    gx, gy = int(w / cell) + 1, int(h / cell) + 1

    grid = {}
    for i, (pl, closed) in enumerate(polys):
        ends = [(pl[0], False)] if closed else [(pl[0], False), (pl[-1], True)]
        for (x, y), rev in ends:
            grid.setdefault((int((x - x0) / cell), int((y - y0) / cell)), []).append((i, rev, x, y))

    used = [False] * n
    ordered = []
    cur = start
    rmax = max(gx, gy)
    for _ in range(n):
        cx = min(max(int((cur[0] - x0) / cell), 0), gx - 1)
        cy = min(max(int((cur[1] - y0) / cell), 0), gy - 1)
        best = None
        best_d = float("inf")
        r = 0
        while r <= rmax:
            if best is not None and best_d <= (r - 1) * cell:
                break
            if r == 0:
                cells = [(cx, cy)]
            else:
                cells = ([(cx + dx, cy + dy) for dx in range(-r, r + 1) for dy in (-r, r)]
                         + [(cx + dx, cy + dy) for dy in range(-r + 1, r) for dx in (-r, r)])
            for key in cells:
                lst = grid.get(key)
                if not lst:
                    continue
                lst[:] = [e for e in lst if not used[e[0]]]
                for i, rev, x, y in lst:
                    d = math.hypot(cur[0] - x, cur[1] - y)
                    if d < best_d:
                        best, best_d = (i, rev), d
            r += 1
        i, rev = best
        used[i] = True
        pl, closed = polys[i]
        if rev:
            pl = pl[::-1]
        ordered.append((pl, closed))
        cur = pl[-1]
    return ordered


def nozzle_xy(x, y, args):
    """Convert a wanted pen-tip position to the nozzle position the printer must go to."""
    return x - args.pen_offset_x, y - args.pen_offset_y


def pen_reachable(args):
    """(x0, y0, x1, y1) of the usable pen area: the work area, trimmed to where the
    nozzle can actually go (0..BED) once any software pen offset is applied."""
    return (max(0.0, args.pen_offset_x), max(0.0, args.pen_offset_y),
            min(args.work_w, args.bed + args.pen_offset_x), min(args.work_h, args.bed + args.pen_offset_y))


def write_reference_dxf(path, rect):
    """Reference drawing in mm: the usable pen rectangle, bottom-left at (0, 0)."""
    doc = ezdxf.new("R2010")
    doc.units = 4  # millimetres
    doc.header["$MEASUREMENT"] = 1
    doc.layers.add("PEN_DRAWABLE_AREA", color=1)
    msp = doc.modelspace()
    x0, y0, x1, y1 = rect
    msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True,
                       dxfattribs={"layer": "PEN_DRAWABLE_AREA"})
    doc.saveas(path)


def heaters_off(w):
    """Hotend and bed to 0 C (and fan off) so nothing warms or warps the paper."""
    w("M104 S0 ; hotend off\n")
    w("M140 S0 ; bed off\n")
    w("M107 ; fan off\n")


def _turn_deg(a, b, c):
    """How many degrees the path turns at b (0 = straight on, 180 = full U-turn)."""
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    l1, l2 = math.hypot(*v1), math.hypot(*v2)
    if l1 < 1e-9 or l2 < 1e-9:
        return 0.0
    cosv = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    return math.degrees(math.acos(cosv))


def corner_flags(pl, closed, max_inside_deg):
    """True for each vertex that is a pointy corner: the two lines meet at an inside
    angle smaller than max_inside_deg (a square corner is 90, a spike is near 0)."""
    min_turn = 180.0 - max_inside_deg
    n = len(pl)
    flags = [False] * n
    for i in range(1, n - 1):
        flags[i] = _turn_deg(pl[i - 1], pl[i], pl[i + 1]) > min_turn
    if closed and n > 3:
        flags[0] = flags[-1] = _turn_deg(pl[-2], pl[0], pl[1]) > min_turn
    return flags


def long_line_flags(pl, min_len, straight_deg=1.0):
    """For each segment: True if it belongs to a straight run (consecutive vertices turning
    less than straight_deg) whose total length is at least min_len mm."""
    n = len(pl) - 1
    flags = [False] * n
    k = 0
    while k < n:
        j, total = k, math.dist(pl[k], pl[k + 1])
        while j + 1 < n and _turn_deg(pl[j], pl[j + 1], pl[j + 2]) < straight_deg:
            j += 1
            total += math.dist(pl[j], pl[j + 1])
        if total >= min_len:
            for m in range(k, j + 1):
                flags[m] = True
        k = j + 1
    return flags


def stroke_moves(pl, closed, args):
    """[(x, y, feed)] for a stroke. Normal (fast) drawing speed, except:
      * `corner_dist` mm either side of a pointy corner -> `corner_speed` (a lot slower)
      * long straight lines (>= `long_line_length` mm) -> `long_line_speed`, because the
        ink dries and the line comes out light when it's drawn fast.
    Extra points are only ever inserted along existing segments, so the path itself is
    unchanged."""
    draw = args.draw_speed
    slow, d = args.corner_speed, args.corner_dist
    long_speed = args.long_line_speed
    use_corner = bool(slow) and slow < draw
    use_long = bool(long_speed) and long_speed < draw
    if not (use_corner or use_long):
        return [(x, y, draw) for x, y in pl[1:]]
    cflags = corner_flags(pl, closed, args.corner_angle) if use_corner else [False] * len(pl)
    lflags = long_line_flags(pl, args.long_line_length) if use_long else [False] * (len(pl) - 1)
    moves = []
    for k in range(len(pl) - 1):
        a, b = pl[k], pl[k + 1]
        s0, s1 = cflags[k], cflags[k + 1]
        base = long_speed if lflags[k] else draw
        length = math.dist(a, b)
        if not (s0 or s1):
            moves.append((b[0], b[1], base))
        elif length <= (d if s0 else 0) + (d if s1 else 0):
            moves.append((b[0], b[1], slow))
        else:
            def at(t):
                return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if s0:
                x, y = at(d / length)
                moves.append((x, y, slow))
            if s1:
                x, y = at(1 - d / length)
                moves.append((x, y, base))
                moves.append((b[0], b[1], slow))
            else:
                moves.append((b[0], b[1], base))
    return moves


def dedupe_polylines(polys, tol=0.01):
    """Remove strokes that are exact duplicates of an earlier one (same points, same or
    reversed direction, and for closed loops any starting point), so nothing is drawn twice.
    Returns (kept, removed_count)."""
    seen = set()
    kept = []

    def q(p):
        return (round(p[0] / tol), round(p[1] / tol))

    for pl, closed in polys:
        pts = [q(p) for p in pl]
        if closed and len(pts) > 2:
            ring = pts[:-1]
            s = min(range(len(ring)), key=lambda i: ring[i])
            fwd = ring[s:] + ring[:s]
            rev = fwd[:1] + fwd[:0:-1]
            key = ("c", min(tuple(fwd), tuple(rev)))
        else:
            key = ("o", min(tuple(pts), tuple(pts[::-1])))
        if key in seen:
            continue
        seen.add(key)
        kept.append((pl, closed))
    return kept, len(polys) - len(kept)


def write_gcode(polys, args, out):
    w = out.write
    w("; Pen plotter G-code generated by dxf_to_gcode.py\n")
    w(f"; pen up Z={args.z_up}  pen down Z={args.z_down}  draw F={args.draw_speed}  travel F={args.travel_speed}\n")
    w("G21 ; millimetres\n")
    w("G90 ; absolute positioning\n")
    heaters_off(w)
    if args.z_mode == "home":
        w("G28 ; home all axes (Z uses the probe, so the bed centre is probed)\n")
    else:
        # The pen is resting on the paper when the print starts: call that Z = pen-down, lift
        # it BEFORE homing so X/Y homing can't drag it across the paper, and never home Z.
        w("M211 S0 ; software endstops off so Z can sit at / below 0\n")
        w(f"G92 Z{args.z_down} ; pen is on the paper right now: this height is Z{args.z_down}\n")
        w(f"G0 Z{args.z_up} F{args.z_speed} ; lift the pen before homing X/Y\n")
        w("G28 X Y ; home X/Y only; Z is never homed\n")
    w(f"G0 Z{args.z_up} F{args.z_speed} ; pen up\n")
    if not args.no_pause:
        # Park the pen on the front-left corner of the area it can reach, touching the
        # paper, and wait so speed and Z height can be tuned from the printer's menu.
        rx0, ry0, _, _ = pen_reachable(args)
        px, py = nozzle_xy(rx0, ry0, args)
        w(f"G0 X{px:.3f} Y{py:.3f} F{args.travel_speed} ; front-left corner for setup\n")
        w(f"G1 Z{args.z_down} F{args.z_speed} ; pen down so you can check the height\n")
        w("M0 Adjust speed and Z height, then click to start\n")
        w(f"G0 Z{args.z_up} F{args.z_speed} ; pen up\n")

    pen_down = False
    pos = None
    for pl, closed in polys:
        x0, y0 = pl[0]
        if pos is None or args.join_tol <= 0 or math.dist(pos, (x0, y0)) > args.join_tol:
            if pen_down:
                w(f"G0 Z{args.z_up} F{args.z_speed}\n")
                pen_down = False
            nx, ny = nozzle_xy(x0, y0, args)
            w(f"G0 X{nx:.3f} Y{ny:.3f} F{args.travel_speed}\n")
        if not pen_down:
            w(f"G1 Z{args.z_down} F{args.z_speed}\n")
            pen_down = True
            cur_feed = None
        for x, y, feed in stroke_moves(pl, closed, args):
            nx, ny = nozzle_xy(x, y, args)
            f = f" F{feed}" if feed != cur_feed else ""
            cur_feed = feed
            w(f"G1 X{nx:.3f} Y{ny:.3f}{f}\n")
        pos = pl[-1]

    w(f"G0 Z{args.z_up} F{args.z_speed} ; pen up\n")
    w(f"G0 X0 Y{args.bed - 20:.0f} F{args.travel_speed} ; park out of the way\n")
    heaters_off(w)
    w("M84 ; motors off\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dxf", nargs="?", help="input DXF (not needed with --perimeter)")
    ap.add_argument("--perimeter", action="store_true",
                    help="no DXF: draw a rectangle around the outermost area the pen can reach")
    ap.add_argument("--perimeter-inset", type=float, default=0.0,
                    help="pull the --perimeter rectangle in by this many mm (default 0 = the very edge)")
    ap.add_argument("-o", "--output", help="output .gcode (default: next to the DXF)")
    ap.add_argument("--units", choices=["auto", "mm", "cm", "in", "ft", "m"], default="auto",
                    help="DXF drawing units. auto = read from file, assume mm if unset")
    ap.add_argument("--scale", type=float, default=1.0, help="extra scale factor (default 1)")
    ap.add_argument("--fit", action="store_true", help="scale down (never up) to fit the drawing area")
    ap.add_argument("--center", action="store_true", help="centre the drawing in the drawing area")
    ap.add_argument("--printer", choices=sorted(PRINTERS), default="ender3v3se",
                    help="printer profile: bed size, usable area and default Z heights (default ender3v3se)")
    ap.add_argument("--work-w", type=float, help="usable width from the bottom-left, mm (default: from --printer)")
    ap.add_argument("--work-h", type=float, help="usable height from the bottom-left, mm (default: from --printer)")
    ap.add_argument("--pen-offset-x", type=float, default=PEN_OFFSET_X,
                    help="software correction: pen tip is this many mm RIGHT of the nozzle. Default 0 "
                         "because the bed plate was moved to compensate (physical offset is 44.45 = 1.75in)")
    ap.add_argument("--pen-offset-y", type=float, default=PEN_OFFSET_Y,
                    help="software correction: pen tip is this many mm BEHIND the nozzle (negative = toward "
                         "the front). Default 0, see above (physical offset is -31.75 = 1.25in)")
    ap.add_argument("--origin-x", type=float, help="drawing area left edge, mm (default: reachable area + 5)")
    ap.add_argument("--origin-y", type=float, help="drawing area front edge, mm (default: reachable area + 5)")
    ap.add_argument("--area-w", type=float, help="drawing area width, mm (default: reachable area - 10)")
    ap.add_argument("--area-h", type=float, help="drawing area height, mm (default: reachable area - 10)")
    ap.add_argument("--z-up", type=float, help="Z travel height, pen lifted (default: from --printer)")
    ap.add_argument("--z-down", type=float,
                    help="Z work height, pen on paper (default: from --printer; lower it a fraction of a mm to press harder)")
    ap.add_argument("--draw-speed", type=int, help="drawing feedrate mm/min (default: from --printer)")
    ap.add_argument("--travel-speed", type=int, help="pen-up feedrate mm/min (default: from --printer)")
    ap.add_argument("--z-speed", type=int, help="Z feedrate mm/min (default: from --printer)")
    ap.add_argument("--simplify", type=float, default=0.0,
                    help="OPTIONAL: drop curve points that deviate less than this many mm from a straight "
                         "line (default 0 = off, every point of every curve is kept)")
    ap.add_argument("--flatten", type=float, default=0.05,
                    help="max curve error in mm when approximating arcs/splines (default 0.05)")
    ap.add_argument("--join-tol", type=float,
                    help="strokes whose ends are within this many mm are joined into one so the pen doesn't "
                         "lift between them; 0 = off, every stroke drawn separately (default: from --printer)")
    ap.add_argument("--corner-speed", type=int,
                    help="feedrate mm/min used just before and after a pointy corner; 0 = off "
                         "(default: from --printer)")
    ap.add_argument("--corner-angle", type=float, default=45.0,
                    help="a corner is pointy if its inside angle is smaller than this many degrees "
                         "(default 45; a square corner is 90)")
    ap.add_argument("--corner-dist", type=float, default=2.0,
                    help="how many mm before and after a pointy corner to slow down (default 2)")
    ap.add_argument("--long-line-speed", type=int,
                    help="feedrate mm/min for long straight lines (ink dries if drawn fast); 0 = off "
                         "(default: from --printer)")
    ap.add_argument("--long-line-length", type=float, default=50.0,
                    help="a straight line at least this many mm long counts as long (default 50)")
    ap.add_argument("--keep-duplicates", action="store_true",
                    help="don't remove strokes that duplicate another stroke")
    ap.add_argument("--z-mode", choices=["home", "paper"],
                    help="home = full G28 (probes Z). paper = the pen rests on the paper at start and "
                         "that height is Z-down; only X/Y are homed (default: from --printer)")
    ap.add_argument("--no-pause", action="store_true",
                    help="skip the setup pause at the front-left corner before drawing starts")
    ap.add_argument("--flip-y", action="store_true", help="mirror Y (if your drawing comes out upside-down)")
    ap.add_argument("--align-to", metavar="OTHER.dxf",
                    help="use the lower-left corner of OTHER.dxf's drawing as (0, 0) instead of this file's "
                         "own. For layers of one drawing, so a layer without corner marks isn't shifted "
                         "to the corner")
    args = ap.parse_args()

    prof = PRINTERS[args.printer]
    args.bed = prof["bed"]
    placeholder_z = not prof["z_measured"] and args.z_up is None and args.z_down is None
    for key in ("work_w", "work_h", "z_up", "z_down", "z_mode", "draw_speed", "travel_speed", "z_speed",
                "join_tol", "corner_speed", "long_line_speed"):
        if getattr(args, key) is None:
            setattr(args, key, prof[key])
    if placeholder_z:
        print(f"WARNING: {prof['label']} Z heights ({args.z_down} on paper / {args.z_up} lifted) are "
              "placeholders, not measured. Set the real ones with --z-down and --z-up.", file=sys.stderr)

    rx0, ry0, rx1, ry1 = pen_reachable(args)

    if args.perimeter:
        i = args.perimeter_inset
        x0, y0, x1, y1 = rx0 + i, ry0 + i, rx1 - i, ry1 - i
        polys = [([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], True)]
        out_path = Path(args.output) if args.output else Path("pen_perimeter.gcode" if args.printer == "ender3v3se" else f"pen_perimeter_{args.printer}.gcode")
        with open(out_path, "w", newline="\n") as f:
            write_gcode(polys, args, f)
        print(f"Wrote {out_path}: rectangle X {x0:.2f}-{x1:.2f}, Y {y0:.2f}-{y1:.2f} mm "
              f"({x1 - x0:.1f} x {y1 - y0:.1f})")
        dxf_path = out_path.with_suffix(".dxf")
        write_reference_dxf(dxf_path, (x0, y0, x1, y1))
        print(f"Wrote {dxf_path}: same rectangle, in millimetres")
        return

    if not args.dxf:
        ap.error("give a DXF file, or use --perimeter")
    doc = ezdxf.readfile(args.dxf)
    if args.units == "auto":
        mm_per_unit = UNIT_TO_MM.get(doc.header.get("$INSUNITS", 0), 1.0)
    else:
        mm_per_unit = {"mm": 1.0, "cm": 10.0, "in": 25.4, "ft": 304.8, "m": 1000.0}[args.units]

    polys = collect_polylines(doc.modelspace(), args.flatten / mm_per_unit)
    if not polys:
        sys.exit("No drawable geometry found in the DXF (text and points are skipped).")

    if args.flip_y:
        polys = [([(x, -y) for x, y in pl], c) for pl, c in polys]

    margin = 0.0
    if args.origin_x is None:
        args.origin_x = rx0 + margin
    if args.origin_y is None:
        args.origin_y = ry0 + margin
    if args.area_w is None:
        args.area_w = rx1 - rx0 - 2 * margin
    if args.area_h is None:
        args.area_h = ry1 - ry0 - 2 * margin

    scale = mm_per_unit * args.scale
    minx, miny, maxx, maxy = bounds(polys)
    w, h = (maxx - minx) * scale, (maxy - miny) * scale
    if args.fit and (w > args.area_w or h > args.area_h):
        scale *= min(args.area_w / w, args.area_h / h)
        w, h = (maxx - minx) * scale, (maxy - miny) * scale
    ox = args.origin_x + ((args.area_w - w) / 2 if args.center else 0)
    oy = args.origin_y + ((args.area_h - h) / 2 if args.center else 0)
    ref_x, ref_y = minx, miny
    if args.align_to:
        # Several DXFs that are layers of one drawing share a frame. Put (0, 0) at the
        # lower-left corner of the reference file's drawing instead of this file's own, so
        # a layer with fewer shapes (e.g. no corner marks) still lands where it belongs.
        ref = ezdxf.readfile(args.align_to)
        ref_polys = collect_polylines(ref.modelspace(), args.flatten / mm_per_unit)
        if not ref_polys:
            sys.exit(f"No drawable geometry found in --align-to file {args.align_to}")
        if args.flip_y:
            ref_polys = [([(x, -y) for x, y in pl], c) for pl, c in ref_polys]
        ref_x, ref_y, _, _ = bounds(ref_polys)
        print(f"Aligned to {Path(args.align_to).name}: this drawing's lower-left sits at "
              f"({(minx - ref_x) * scale:.2f}, {(miny - ref_y) * scale:.2f}) mm")
    polys = transform(polys, scale, ox - ref_x * scale, oy - ref_y * scale)

    fx0, fy0, fx1, fy1 = bounds(polys)
    if fx0 < rx0 - 1e-6 or fy0 < ry0 - 1e-6 or fx1 > rx1 + 1e-6 or fy1 > ry1 + 1e-6:
        sys.exit(f"Drawing ({fx1 - fx0:.1f} x {fy1 - fy0:.1f} mm) is outside the area the pen can reach "
                 f"(X {rx0:.1f}-{rx1:.1f}, Y {ry0:.1f}-{ry1:.1f} mm, because of the pen offset). "
                 "Use --fit or --scale.")

    if args.simplify > 0:
        polys = simplify_polylines(polys, args.simplify)
    if not args.keep_duplicates:
        polys, n_dup = dedupe_polylines(polys)
        print(f"Removed {n_dup} duplicate strokes")
    if args.join_tol > 0:
        n_before = len(polys)
        polys = join_polylines(polys, args.join_tol)
        print(f"Joined touching strokes: {n_before} -> {len(polys)}")
    polys = order_polylines(polys)
    out_path = Path(args.output) if args.output else Path(args.dxf).with_suffix(".gcode")
    with open(out_path, "w", newline="\n") as f:
        write_gcode(polys, args, f)

    print(f"Pen can reach X {rx0:.1f}-{rx1:.1f}, Y {ry0:.1f}-{ry1:.1f} mm (offset X{args.pen_offset_x:+.2f} Y{args.pen_offset_y:+.2f})")
    print(f"Wrote {out_path}: {len(polys)} strokes, drawing {fx1 - fx0:.1f} x {fy1 - fy0:.1f} mm "
          f"at X{fx0:.1f}-{fx1:.1f} Y{fy0:.1f}-{fy1:.1f}")


if __name__ == "__main__":
    main()

