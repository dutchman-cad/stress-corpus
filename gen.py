#!/usr/bin/env python3
"""Deterministic generator for the stress corpus.

Items come from kernel axes, not object categories:

  operation x surface x topology x gap x scale x order x placement

Coverage, in this order (lowest IDs first):
  1. a seeded three-wise covering array over operation x topology x order
     (every feasible combination of those three appears in some item);
  2. a seeded all-pairs pass over all seven axes (every feasible pair of
     values from two different axes appears in some item);
  3. seeded random extra combinations up to COUNT.

Each item also carries an "expected" object computed from the same numbers
that appear in the brief: bodies, refusal_ok, and volume_mm3 only where it is
closed form for that exact combination (it is left out otherwise).

Writes items.jsonl: one JSON object per line.

No network, no AI. Same seed, same file, byte for byte:  python3 gen.py
"""
import hashlib
import itertools
import json
import math
import random
import sys
from decimal import Decimal

SEED = 20261116
COUNT = 10000

TOL = Decimal("1e-5")   # the kernel tolerance, absolute, in mm

# Contact-type topology values: the ones where "how far from touching" is a question.
CONTACT = [
    "tangent edges", "coplanar faces", "vertex on an edge",
    "thin wall near tolerance", "feature at a seam or pole", "self-touching body",
]
# Absolute gaps in mm. Positive = clear of the contact, negative = overlapping it.
GAPS = {
    "exact": Decimal("0"), "+1e-7": Decimal("1e-7"), "+1e-6": Decimal("1e-6"),
    "+tol": Decimal("1e-5"), "+2\u00b7tol": Decimal("2e-5"), "+1e-4": Decimal("1e-4"),
    "-1e-6": Decimal("-1e-6"), "-tol": Decimal("-1e-5"),
}
PLACEMENTS = ["origin", "rotated", "far", "rotated + far"]
# Placement is applied to the whole finished item, about / from the origin.
ROT_X, ROT_Z, FAR_MM = 17, 31, 10000
# Weights for the random fill only (the covering sets use every value). A contact
# topology is as likely as any other topology, whatever its number of gap values.
PLACEMENT_WEIGHT = {"origin": 6, "rotated": 1.5, "far": 1.5, "rotated + far": 1}

AXES = {
    "operation": [
        "extrude", "cut", "revolve", "sweep", "loft", "shell",
        "fillet (constant)", "fillet (variable)", "chamfer", "draft",
        "pattern (linear)", "pattern (circular)", "pattern (along a path)",
        "mirror", "boolean join", "boolean cut", "boolean intersect",
        "thread", "sheet-metal flange", "sheet-metal bend", "split",
        "offset face",
    ],
    "surface": ["plane", "cylinder", "cone", "sphere", "torus", "spline"],
    "topology": [
        "clean", "tangent edges", "coplanar faces", "vertex on an edge",
        "thin wall near tolerance", "feature at a seam or pole",
        "self-touching body", "multiple bodies", "edge chain around a corner",
    ],
    "gap": list(GAPS) + ["none"],
    "scale": ["tiny", "normal", "huge", "extreme ratio"],
    "order": [
        "none", "before fillet", "after fillet", "before shell",
        "after shell", "before pattern", "after pattern",
    ],
    "placement": PLACEMENTS,
}
KEYS = list(AXES)
IOP, ISU, ITO, IGAP, ISC, IOR, IPL = range(7)


def feasible(row):
    op, su, to, gp, sc, orr, pl = row
    if (to in CONTACT) != (gp != "none"):
        return False
    if op.startswith("sheet-metal"):
        if su not in ("plane", "spline") or orr in ("before shell", "after shell"):
            return False
        if to == "thin wall near tolerance":
            return False
    if op == "thread" and su not in ("plane", "cylinder", "cone"):
        return False
    if op == "draft" and su in ("sphere", "torus"):
        return False
    if to == "feature at a seam or pole" and su == "plane":
        return False
    if to == "edge chain around a corner" and su not in ("plane", "cylinder", "spline"):
        return False
    if op == "shell" and orr in ("before shell", "after shell"):
        return False
    if op.startswith("fillet") and orr in ("before fillet", "after fillet"):
        return False
    if op.startswith("pattern") and orr in ("before pattern", "after pattern"):
        return False
    return True


# ------------------------------------------------------------------ numbers
def sig(x, n=2):
    if x == 0:
        return 0.0
    return round(x, -int(math.floor(math.log10(abs(x)))) + (n - 1))


def fmt(x):
    x = sig(x, 3) if abs(x) < 1e6 else x
    if x == int(x) and abs(x) < 1e9:
        return str(int(x))
    s = ("%.6f" % x).rstrip("0").rstrip(".")
    return s


# ------------------------------------------------------------------ bodies
TUBE_T = {"tiny": 0.2, "normal": 1.5, "huge": 6, "extreme ratio": 1}


def body(surface, scale, sheet, rng):
    """Return dict: text, F (face name), C (centre phrase), hu, Wmin, H, loop."""
    d = {"F": "top face", "loop": None, "C": None, "z0": 0.0}
    if sheet:
        A, B = {"tiny": (4, 3), "normal": (60, 40), "huge": (2400, 1600),
                "extreme ratio": (1000, 200)}[scale]
        T = TUBE_T[scale]
        if surface == "plane":
            d["text"] = ("a flat %s × %s mm sheet of thickness %s mm, centred on the origin in X and Y, "
                         "with its bottom face on Z = 0 (it fills Z = 0 to %s mm)") % (fmt(A), fmt(B), fmt(T), fmt(T))
            d["Wmin"], d["hu"] = min(A, B), A / 2.0
        else:
            d["text"] = ("a flat sheet of thickness %s mm with a closed spline outline (see below), centred on the origin in X and Y, "
                         "with its bottom face on Z = 0 (it fills Z = 0 to %s mm)") % (fmt(T), fmt(T))
            d["Wmin"], d["hu"] = 0.8 * B, A / 2.0
            d["text"] += spline_text(A, B)
        d["H"] = T
        d["fh"] = sig(0.15 * d["Wmin"])
        d["A"] = A
        d["T"] = T
    elif surface == "plane":
        A, B, H = {"tiny": (4, 3, 2), "normal": (60, 40, 25), "huge": (2400, 1600, 1000),
                   "extreme ratio": (1000, 200, 1)}[scale]
        d["text"] = "a %s × %s × %s mm block, centred on the origin and resting on Z = 0" % (fmt(A), fmt(B), fmt(H))
        d.update(Wmin=min(A, B), hu=A / 2.0, H=H, rims=[(math.hypot(A / 2.0, B / 2.0), 0.0), (math.hypot(A / 2.0, B / 2.0), H)])
    elif surface == "cylinder":
        D, H = {"tiny": (3, 4), "normal": (40, 60), "huge": (1200, 2400),
                "extreme ratio": (1, 1000)}[scale]
        d["text"] = "a Ø%s × %s mm cylinder with a vertical axis through the origin, resting on Z = 0" % (fmt(D), fmt(H))
        d.update(Wmin=D, hu=D / 2.0, H=H, rims=[(D / 2.0, 0.0), (D / 2.0, H)])
    elif surface == "cone":
        D1, D2, H = {"tiny": (4, 2, 3), "normal": (50, 20, 50), "huge": (2000, 800, 2000),
                     "extreme ratio": (6, 1, 1000)}[scale]
        d["text"] = "a cone frustum with a vertical axis through the origin, Ø%s mm at the bottom (Z = 0), Ø%s mm at the top, %s mm tall" % (fmt(D1), fmt(D2), fmt(H))
        d.update(Wmin=D2, hu=D2 / 2.0, H=H, rims=[(D1 / 2.0, 0.0), (D2 / 2.0, H)])
    elif surface == "sphere":
        D = {"tiny": 4, "normal": 50, "huge": 2400, "extreme ratio": 1000}[scale]
        R = D / 2.0
        if scale == "extreme ratio":
            fr = 0.5
            k = math.sqrt(R * R - fr * fr)
            flat = 1.0
            gap = R - k
            cut = ("the plane Z = %s mm, which is %s mm below the pole and leaves a flat of Ø%s mm" % (
                ("%.7f" % k).rstrip("0"), ("%.5f" % gap).rstrip("0"), fmt(flat)))
        else:
            k = 0.6 * R
            flat = 2 * math.sqrt(R * R - k * k)
            cut = "the plane Z = %s mm, leaving a flat of Ø%s mm" % (fmt(k), fmt(flat))
        d["text"] = "a sphere of Ø%s mm centred on the origin, with the top removed by %s; the body is the part below that plane" % (fmt(D), cut)
        d.update(Wmin=flat, hu=flat / 2.0, H=R + k, F="flat cap face", z0=-R,
                 rims=[(R, 0.0), (0.0, -R), (flat / 2.0, k)],
                 pole=R - k, edge_deg=math.degrees(math.asin(flat / 2.0 / R)))
    elif surface == "torus":
        Dm, Dt = {"tiny": (3.6, 1.2), "normal": (60, 16), "huge": (3000, 800),
                  "extreme ratio": (1000, 1)}[scale]
        d["text"] = ("the upper half (Z ≥ 0) of a torus about the Z axis: centre-circle Ø%s mm, tube Ø%s mm, "
                     "cut by the plane Z = 0, so the body has a flat annular face at Z = 0") % (fmt(Dm), fmt(Dt))
        d.update(Wmin=Dt, hu=Dt / 2.0, H=Dt / 2.0, F="flat cut face",
                 C="the point on the centre circle of the flat cut face at +X (X = %s mm, Y = 0)" % fmt(Dm / 2.0),
                 loop="both edge loops (inner and outer circle) of the flat cut face")
    else:  # spline
        A, B, H = {"tiny": (4, 3, 2), "normal": (60, 40, 25), "huge": (2400, 1600, 1000),
                   "extreme ratio": (1000, 200, 1)}[scale]
        d["text"] = "a %s mm tall extrusion, from Z = 0, of a closed spline outline (see below)%s" % (fmt(H), spline_text(A, B))
        d.update(Wmin=0.8 * B, hu=A / 2.0, H=H, rims=[(math.hypot(A / 2.0, B / 2.0), 0.0), (math.hypot(A / 2.0, B / 2.0), H)])
    if d["C"] is None:
        d["C"] = "the centre of the %s" % d["F"]
    if d["loop"] is None:
        d["loop"] = "the outer edge loop of the %s" % d["F"]
    return d


def spline_text(A, B):
    pts = []
    for k in range(8):
        th = k * math.pi / 4
        f = 1 + 0.1 * math.sin(3 * th)
        pts.append("(%s, %s)" % (fmt(0.5 * A * f * math.cos(th)), fmt(0.5 * B * f * math.sin(th))))
    return " [a closed periodic cubic spline through the points (X, Y) mm: %s]" % ", ".join(pts)


# ------------------------------------------------------------------ steps
def ex(x):
    """Exact number (no significant-figure rounding), for tangent/edge positions."""
    x = round(x, 6)
    return str(int(x)) if x == int(x) else ("%.6f" % x).rstrip("0").rstrip(".")


def inset(hu, e):
    """Offset along +X, from the local origin, for a small feature that must not touch the edge."""
    return hu - 0.1 * e if hu <= 1.2 * e else 0.6 * hu


def D(x):
    """Exact decimal for a float that was built from short decimal numbers."""
    return Decimal(repr(round(float(x), 9)))


def fd(x):
    """Format a Decimal in plain notation (no exponent), exact."""
    t = format(x.normalize(), "f")
    return "0" if t in ("-0", "") else t


def notch_cut(b, su, e, s, dd):
    """How far (mm) a seam notch, Ø s and dd deep, cut down from the outer edge of the face after the
    body was hollowed to walls of sig(0.06 e), reaches past the wall into the void. 0: its side only
    touches the void (the cylinder); less than 0: it stays in the wall. The void's top is w under the
    face, so a notch no deeper than that never reaches it. Where the side is vertical (cylinder,
    spline) or turns inward below the face (the half torus) the notch reaches s/2 - w past the wall.
    A cone's and a sphere's side turn outward below the face, so the void widens under the notch and
    the notch reaches furthest past the wall at its bottom (a sphere: at most at its equator)."""
    w = pf(sig(0.06 * e))
    if dd <= w:
        return dd - w
    if su == "cone":
        (R1, _), (R2, H) = b["rims"]
        k = (R1 - R2) / H
        return s / 2.0 + k * dd - w * math.sqrt(1 + k * k)
    if su == "sphere":
        R, (Rt, kc) = b["rims"][0][0], b["rims"][2]
        z = max(kc - dd, 0.0)
        return math.sqrt((R - w) ** 2 - z * z) - (Rt - s / 2.0)
    return s / 2.0 - w


def prelude(topo, b, e, scale, g):
    """Setup step that creates the topology situation. Sizes from e.

    g is the gap in mm (Decimal, absolute): positive = clear of the contact,
    negative = overlapping it. It is None for topologies without a contact."""
    F, hu, C = b["F"], b["hu"], b["C"]
    s = sig(0.12 * e)
    h = sig(0.12 * e)
    u0 = ex(inset(hu, e))
    dd = fmt(0.5 * min(b["H"], e))
    if topo == "clean":
        return ""
    ag = fd(abs(g)) if g is not None else ""
    if topo == "tangent edges":
        x = fd(D(hu) - D(s) / 2 - g)
        if g == 0:
            tail = "so its side is exactly tangent to the face's outer edge."
        elif g > 0:
            tail = "so its side is %s mm inside the face's outer edge." % ag
        else:
            tail = "so its side overhangs the face's outer edge by %s mm." % ag
        return ("Add a \u00d8%s mm boss, %s mm tall, on the %s with its centre %s mm from %s toward +X, %s" % (
            fmt(s), fmt(h), F, x, C, tail))
    if topo == "coplanar faces":
        if g == 0:
            tail = "so the two pad tops are exactly coplanar and the two pads touch face to face."
            second = "a second identical pad"
        elif g > 0:
            second = "a second pad of the same footprint that is %s mm taller" % ag
            tail = "so its top sits %s mm above the first pad's top and the two pads touch face to face." % ag
        else:
            second = "a second pad of the same footprint that is %s mm shorter" % ag
            tail = "so its top sits %s mm below the first pad's top and the two pads touch face to face." % ag
        return ("Add a %s \u00d7 %s mm square pad, %s mm tall, on the %s with its centre %s mm from %s toward +X, "
                "and %s directly beside it toward +Y sharing one side face, %s" % (
                    fmt(s), fmt(s), fmt(h), F, u0, C, second, tail))
    if topo == "vertex on an edge":
        if g == 0:
            tail = "with its +X corner vertex exactly on the face's outer edge at the +X point."
        elif g > 0:
            tail = "with its +X corner vertex %s mm inside the face's outer edge at the +X point." % ag
        else:
            tail = "with its +X corner vertex %s mm beyond the face's outer edge at the +X point." % ag
        return ("Add a %s \u00d7 %s mm square pad, %s mm tall, on the %s, rotated 45\u00b0 about the vertical axis, %s" % (
            fmt(s), fmt(s), fmt(h), F, tail))
    if topo == "thin wall near tolerance":
        x = fd(D(hu) - g - D(s) / 2)
        if g == 0:
            tail = "so the hole's side is exactly tangent to the outer edge (no wall)."
        elif g > 0:
            tail = "so only a %s mm wall remains between the hole and the outer edge." % ag
        else:
            tail = "so the hole breaks out through the outer edge, %s mm beyond it." % ag
        return ("Drill a \u00d8%s mm blind hole, %s mm deep, in the %s with its centre %s mm from %s toward +X, %s" % (
            fmt(s), dd, F, x, C, tail))
    if topo == "feature at a seam or pole":
        seam = {"cylinder": "the cylinder's 0\u00b0 seam line (at +X)",
                "cone": "the cone's 0\u00b0 seam line (at +X)",
                "sphere": "the sphere's 0\u00b0 meridian seam (at +X)",
                "torus": "the torus's 0\u00b0 meridian seam (at +X)",
                "spline": "the point where the periodic spline closes (the +X point)"}[b["su"]]
        y = fd(D(s) / 2 + g)
        if g == 0:
            tail = "so its side lies exactly on the seam."
        elif g > 0:
            tail = "so its nearest side is %s mm clear of the seam." % ag
        else:
            tail = "so its nearest side overlaps the seam by %s mm." % ag
        return ("Cut a \u00d8%s mm notch, %s mm deep, centred on the outer edge of the %s, %s mm along that edge "
                "toward +Y from %s, %s" % (fmt(s), dd, F, y, seam, tail))
    if topo == "self-touching body":
        ap = fd(D(s) + g)
        if g == 0:
            tail = "so they touch along a single vertical line while both fuse to the face (the body touches itself there)."
        elif g > 0:
            tail = "so a %s mm gap separates them while both fuse to the face." % ag
        else:
            tail = "so they overlap by %s mm while both fuse to the face." % ag
        return ("Add two \u00d8%s mm cylinders, %s mm tall, standing on the %s with centres %s mm from %s toward +X "
                "and %s mm apart in Y, %s" % (fmt(s), fmt(h), F, u0, C, ap, tail))
    if topo == "multiple bodies":
        gap = sig(0.1 * e)
        return ("Add a separate \u00d8%s mm cylinder body, %s mm tall, standing on Z = 0 with its nearest side %s mm outside "
                "the body toward +X, and do not merge it." % (fmt(s), fmt(h), fmt(gap)))
    if topo == "edge chain around a corner":
        return ("Cut a %s \u00d7 %s mm square notch, %s mm deep, with its centre exactly on the outer edge of the %s at +Y "
                "(the notch corners turn the edge chain)." % (fmt(s), fmt(s), dd, F))
    raise ValueError(topo)


def pattern_step(b, e):
    F, C = b["F"], b["C"]
    d, p, dep = sig(0.1 * e), sig(0.15 * e), sig(0.4 * min(b["H"], e))
    u = ex(inset(b["hu"], e))
    return ("cut a \u00d8%s mm hole, %s mm deep, in the %s %s mm from %s toward -X, then repeat it "
            "in a linear pattern of 3 along Y at %s mm pitch, so the holes are at Y = -%s, 0 and +%s mm" % (
                fmt(d), fmt(dep), F, u, C, fmt(p), fmt(p), fmt(p)))


# Topologies whose prelude stands pads, bosses or cylinders on the top face.
PADS_ON_FACE = ("tangent edges", "coplanar faces", "vertex on an edge", "self-touching body")


def intersect_dia(b, hollowed):
    """Diameter of the sphere a boolean intersect keeps the body inside of. It reaches the
    features, which sit up to hu from the axis and on the top face. On a hollowed body it also
    contains the widest rim, so the sphere only rounds the body and never cuts a thin wall free."""
    reach = 1.1 * math.sqrt(b["hu"] ** 2 + (b["H"] / 2.0) ** 2)
    dia = max(1.2 * math.sqrt(b["Wmin"] ** 2 + b["H"] ** 2), 2 * reach)
    if hollowed:
        zc = b["z0"] + b["H"] / 2.0   # the bounding-box centre
        far = max(math.hypot(r, z - zc) for r, z in b["rims"])
        dia = max(dia, 2 * 1.05 * far)
    return dia


def offset_dist(b, e, to):
    """How far an offset face step moves the face outward."""
    if to in PADS_ON_FACE:
        return sig(0.5 * sig(0.12 * e))   # half the pad height: the pads stay proud of the moved face
    return sig(0.4 * min(b["H"], e))


def op_step(op, b, e, scale, to=None, g=None, hollowed=False):
    F, C, loop = b["F"], b["C"], b["loop"]
    tor = b["su"] == "torus"   # its flat face faces -Z, the body is above it
    d = sig(0.1 * e)
    dep = sig(0.4 * min(b["H"], e))
    r = sig(0.07 * e)
    w = sig(0.05 * e)
    c = sig(0.05 * e)
    p = sig(0.15 * e)
    if op == "extrude":
        return "Extrude a Ø%s mm circle sketched at %s %s %s mm to add a boss." % (
            fmt(d), C, "downward, away from the body (toward -Z)," if tor else "upward", fmt(dep))
    if op == "cut":
        return "Cut a Ø%s mm hole at %s, %s mm deep." % (fmt(d), C, fmt(dep))
    if op == "revolve":
        g = sig(0.04 * e)
        return ("Sketch a %s × %s mm square whose centre is %s mm from the vertical axis through %s, and revolve it 360° "
                "about that axis to cut a ring groove into the %s." % (fmt(g), fmt(g), fmt(1.5 * d), C, F))
    if op == "sweep":
        return ("Sweep a Ø%s mm circle along a 90° arc of radius %s mm that leaves %s going straight %s and ends heading toward +Y, "
                "to add a bent tube." % (fmt(d), fmt(3 * d), C, "down, away from the body" if tor else "up"))
    if op == "loft":
        return ("Loft a neck %s mm tall from a %s × %s mm square sketched at %s to a Ø%s mm circle on a plane %s mm %s." % (
            fmt(dep), fmt(d), fmt(d), C, fmt(d), fmt(dep),
            "below it (toward -Z, away from the body)" if tor else "above it"))
    if op == "shell":
        return "Hollow the body to %s mm walls, removing the %s." % (fmt(w), F)
    if op == "fillet (constant)":
        return "Fillet %s with a constant %s mm radius." % (loop, fmt(r))
    if op == "fillet (variable)":
        return ("Fillet %s with a variable radius: %s mm at the +X point, rising linearly to %s mm at the opposite point." % (
            loop, fmt(r), fmt(2 * r)))
    if op == "chamfer":
        return "Chamfer %s with an unequal chamfer, %s mm down the side and %s mm across the face." % (loop, fmt(c), fmt(2 * c))
    if op == "draft":
        return "Draft all side faces by 3°, with the bottom face as the neutral plane, so the body narrows toward the %s." % F
    if op == "pattern (linear)":
        return "Cut a Ø%s mm hole at %s, %s mm deep, then repeat it in a linear pattern of 3 along Y at %s mm pitch, so the holes are at Y = -%s, 0 and +%s mm." % (
            fmt(d), C, fmt(dep), fmt(p), fmt(p), fmt(p))
    if op == "pattern (circular)":
        return ("Cut a Ø%s mm hole %s mm deep, centred %s mm from the vertical axis through %s, then repeat it 6 times in a circular pattern about that axis." % (
            fmt(d), fmt(dep), fmt(1.5 * d), C))
    if op == "pattern (along a path)":
        return ("Cut a Ø%s mm hole %s mm deep at %s, then repeat it 4 times, %s mm apart measured along a path, following an arc "
                "in the %s that curves toward +Y with a %s mm radius." % (fmt(d), fmt(dep), C, fmt(p), F, fmt(4 * p)))
    if op == "mirror":
        return ("Add a %s × %s mm square boss, %s mm tall, centred %s mm from %s toward +Y, then mirror it across the XZ plane through the face centre." % (
            fmt(d), fmt(d), fmt(dep), fmt(1.5 * d), C))
    if op == "boolean join":
        return "Make a separate Ø%s mm sphere centred on the %s at %s and join it to the body." % (fmt(2 * d), F, C)
    if op == "boolean cut":
        return "Make a separate Ø%s mm cylinder, %s mm long, lying along the Y axis with its axis %s mm %s at %s, and subtract it from the body." % (
            fmt(2 * d), fmt(8 * d), fmt(d / 2.0),
            "above the %s (inside the body)" % F if tor else "below the %s" % F, C)
    if op == "boolean intersect":
        if b["su"] == "torus":
            return ("Make a separate sphere of Ø%s mm centred on %s, and keep only the intersection of the body with it." % (
                fmt(1.2 * b["Wmin"]), C))
        dia = intersect_dia(b, hollowed)
        return ("Make a separate sphere of Ø%s mm centred on the body's bounding-box centre, and keep only the intersection of the body with it." % (
            fmt(dia)))
    if op == "thread":
        n, pi, ln = {"tiny": (1.6, 0.35, 1.6), "normal": (12, 1.75, 14), "huge": (100, 6, 120),
                     "extreme ratio": (1, 0.25, 0.5)}[scale]
        if b["su"] == "cylinder" and n >= b["Wmin"]:
            # #115: the boss is as wide as the cylinder, so its side runs on into the cylinder's side
            return ("Add a Ø%s mm boss, %s mm tall, at %s and model an M%s × %s external thread over the boss only, "
                    "with a %s mm chamfer at the tip. The boss is as wide as the cylinder, so its side runs on into the "
                    "cylinder's side: the thread stops where the boss starts, %s mm below its tip." % (
                        fmt(n), fmt(ln), C, fmt(n), fmt(pi), fmt(pi), fmt(ln)))
        return ("Add a Ø%s mm boss, %s mm tall, at %s and model an M%s × %s external thread over its full length, "
                "with a %s mm chamfer at the tip." % (fmt(n), fmt(ln), C, fmt(n), fmt(pi), fmt(pi)))
    if op == "sheet-metal flange":
        if b["su"] == "plane":
            where = "along the +X edge"
        else:
            where = "along the spline edge between the outline points at -45° and +45° (around +X)"
        return ("Bend a %s mm tall flange up 90° %s, with an inside bend radius of %s mm (the thickness) and a K-factor of 0.44." % (
            fmt(b["fh"]), where, fmt(b["T"])))
    if op == "sheet-metal bend":
        x = sig(0.2 * b["A"])
        return ("Fold the part of the sheet beyond X = %s mm up by 90° about the straight bend line X = %s mm (parallel to Y), "
                "inside radius %s mm, K-factor 0.44." % (fmt(x), fmt(x), fmt(b["T"])))
    if op == "split":
        z = sig(b["z0"] + 0.5 * b["H"], 4)
        return "Split the body with the plane Z = %s mm into two bodies and keep both." % fmt(z)
    if op == "offset face":
        return "Offset the %s outward by %s mm (move the face along its normal, keeping the side faces connected)." % (
            F, fmt(offset_dist(b, e, to)))
    raise ValueError(op)


def fillet_r(op, which, e):
    """Radius of the loop fillet an order step adds. which is "first" (the fillet is
    done before the operation) or "last". A shell that removes the face leaves a rim
    one wall wide: a fillet after it is half the wall, one before it is twice the wall,
    so the inner radius never drops to zero."""
    if op == "shell":
        return sig(0.1 * e) if which == "first" else sig(0.025 * e)
    return sig(0.05 * e)


def hollow(b, e, op, to):
    t = "Hollow the %s to %s mm walls leaving a closed internal void (no face removed)." % (
        "upper body (the one above the split plane)" if op == "split" else
        "main body (not the separate cylinder)" if to == "multiple bodies" else "body", fmt(sig(0.06 * e)))
    if op == "split":
        t += " Leave the lower body as it is."
    return t


def order_before(order, b, e, op=None, to=None):
    if order == "after fillet":
        return "Fillet %s with %s mm." % (b["loop"], fmt(fillet_r(op, "first", e)))
    if order == "after shell":
        return hollow(b, e, None, to)
    if order == "after pattern":
        return cap(pattern_step(b, e)) + "."
    return ""


def order_after(order, b, e, op=None, to=None):
    up = " on the upper body (the one with the original top face)" if op == "split" else ""
    if order == "before fillet":
        return "Fillet %s%s with %s mm." % (b["loop"], up, fmt(fillet_r(op, "last", e)))
    if order == "before shell":
        return hollow(b, e, op, to)
    if order == "before pattern":
        return cap(pattern_step(b, e)) + (up or "") + "."
    return ""


def cap(t):
    return t[0].upper() + t[1:]


OBJECTS = {
    "plane": ["bracket", "spacer block", "shim", "label plate", "tile", "panel", "base plate", "bookend"],
    "cylinder": ["peg", "rod", "knob blank", "pin", "spacer", "handle", "bushing", "bollard"],
    "cone": ["funnel", "nozzle", "lamp shade", "traffic cone", "tip"],
    "sphere": ["ball", "bead", "dome cover", "finial", "ball joint housing"],
    "torus": ["ring", "O-ring seat", "hoop", "bangle", "donut"],
    "spline": ["guitar pick", "leaf", "paddle", "pebble", "key fob", "cam"],
}


# ------------------------------------------------------------------ placement
def rot_axes():
    a, c = math.radians(ROT_X), math.radians(ROT_Z)
    ca, sa, cc, sc_ = math.cos(a), math.sin(a), math.cos(c), math.sin(c)
    xi = (cc, sc_, 0.0)
    zi = (sc_ * sa, -cc * sa, ca)
    return xi, zi


def vec(v):
    return "(" + ", ".join(("%.6f" % x if abs(x) > 5e-7 else "0") for x in v) + ")"


def placement_text(pl):
    xi, zi = rot_axes()
    rot = ("rotate everything %d\u00b0 about X, then %d\u00b0 about Z, both through the origin (right-hand rule): "
           "the original X axis then points along %s and the original Z axis along %s" % (ROT_X, ROT_Z, vec(xi), vec(zi)))
    far = "the original origin lands at (%d, 0, 0)" % FAR_MM
    if pl == "origin":
        return ""
    if pl == "rotated":
        return "Finally, " + rot + "."
    if pl == "far":
        return "Finally, move everything %d mm along +X: %s." % (FAR_MM, far)
    return "Finally, " + rot + "; then move everything %d mm along +X: %s." % (FAR_MM, far)


# ------------------------------------------------------------------ expected values
def pf(x):
    """The number as printed in a brief."""
    return float(fmt(x))


def geom(surface, scale, sheet):
    """Body volume (closed form, or None) and the top-face footprint."""
    if sheet or surface == "spline":
        return {"V0": None, "shape": None}
    if surface == "plane":
        A, B, H = {"tiny": (4, 3, 2), "normal": (60, 40, 25), "huge": (2400, 1600, 1000),
                   "extreme ratio": (1000, 200, 1)}[scale]
        return {"V0": A * B * H, "shape": ("rect", A / 2.0, B / 2.0), "A": A, "B": B, "H": H}
    if surface == "cylinder":
        Dm, H = {"tiny": (3, 4), "normal": (40, 60), "huge": (1200, 2400),
                 "extreme ratio": (1, 1000)}[scale]
        return {"V0": math.pi * Dm * Dm / 4 * H, "shape": ("disc", Dm / 2.0), "R": Dm / 2.0, "H": H}
    if surface == "cone":
        D1, D2, H = {"tiny": (4, 2, 3), "normal": (50, 20, 50), "huge": (2000, 800, 2000),
                     "extreme ratio": (6, 1, 1000)}[scale]
        v = math.pi * H / 12.0 * (D1 * D1 + D1 * D2 + D2 * D2)
        return {"V0": v, "shape": ("disc", D2 / 2.0), "R1": D1 / 2.0, "R2": D2 / 2.0, "H": H}
    if surface == "sphere":
        Dm = {"tiny": 4, "normal": 50, "huge": 2400, "extreme ratio": 1000}[scale]
        R = Dm / 2.0
        if scale == "extreme ratio":
            k = math.sqrt(R * R - 0.25)
            hc = 0.25 / (R + k)
            flat = 1.0
        else:
            k = 0.6 * R
            hc = R - k
            flat = 2 * math.sqrt(R * R - k * k)
        v = 4.0 / 3.0 * math.pi * R ** 3 - math.pi * hc * hc * (3 * R - hc) / 3.0
        return {"V0": v, "shape": ("disc", flat / 2.0)}
    Dm, Dt = {"tiny": (3.6, 1.2), "normal": (60, 16), "huge": (3000, 800),
              "extreme ratio": (1000, 1)}[scale]
    return {"V0": math.pi ** 2 * (Dm / 2.0) * (Dt / 2.0) ** 2, "shape": ("disc", Dt / 2.0)}


def inside(shape, disc):
    x, y, r = disc
    if shape[0] == "rect":
        return abs(x) + r <= shape[1] and abs(y) + r <= shape[2]
    return math.hypot(x, y) + r <= shape[1]


def lens(r, dist):
    if dist >= 2 * r:
        return 0.0
    return 2 * r * r * math.acos(dist / (2 * r)) - dist / 2.0 * math.sqrt(4 * r * r - dist * dist)


def rim_fillet(R, r):
    """Volume removed by a constant fillet of radius r on a cylinder's top rim."""
    A = (1 - math.pi / 4) * r * r
    xbar = (r * r * r / 2 - math.pi * r * r / 4 * (r - 4 * r / (3 * math.pi))) / A
    return 2 * math.pi * (R - xbar) * A


def expected_for(row, g, b, e, geo, hit=False):
    """The expected object for an item. Volume only where closed form."""
    op, su, to, gp, sc, orr, pl = row
    bodies = 1 + (1 if to == "multiple bodies" else 0) + (1 if op == "split" else 0)
    if to == "thin wall near tolerance":
        refusal = g < TOL
    elif to in CONTACT:
        refusal = abs(g) < TOL
    else:
        refusal = False
    if hit or (op == "sheet-metal flange" and su == "spline"):
        refusal = True      # a partial flange on a curved edge, or a fillet that runs into a feature
    out = {}
    v = volume_for(row, g, b, e, geo)
    if v is not None:
        out["volume_mm3"] = float("%.9g" % v)
    out["bodies"] = bodies
    out["refusal_ok"] = bool(refusal)
    return out


def volume_for(row, g, b, e, geo):
    op, su, to, gp, sc, orr, pl = row
    V = geo["V0"]
    shape = geo["shape"]
    if V is None or op.startswith("sheet-metal"):
        return None
    gf = float(g) if g is not None else 0.0
    hu, H = b["hu"], b["H"]
    feats = []      # (discs, must_be_inside_face)
    rim = []        # radii of rim modifications
    s = pf(sig(0.12 * e))
    h = pf(sig(0.12 * e))
    dd = pf(0.5 * min(H, e))
    # ---- topology
    if to == "tangent edges":
        V += math.pi * s * s / 4 * h
        feats.append(([(hu - s / 2.0 - gf, 0.0, s / 2.0)], False))
    elif to == "coplanar faces":
        u0 = float(ex(inset(hu, e)))
        V += s * s * (2 * h + gf)
        feats.append(([(u0, 0.0, s / math.sqrt(2)), (u0, s, s / math.sqrt(2))], False))
    elif to == "vertex on an edge":
        V += s * s * h
        feats.append(([(hu - gf - s / math.sqrt(2), 0.0, s / math.sqrt(2))], False))
    elif to == "thin wall near tolerance":
        if gf < 0 or su == "torus":
            return None
        V -= math.pi * s * s / 4 * dd
        feats.append(([(hu - gf - s / 2.0, 0.0, s / 2.0)], False))
    elif to == "self-touching body":
        u0 = float(ex(inset(hu, e)))
        ap = s + gf
        V += (2 * math.pi * (s / 2.0) ** 2 - lens(s / 2.0, ap)) * h
        feats.append(([(u0, ap / 2.0, s / 2.0), (u0, -ap / 2.0, s / 2.0)], False))
    elif to == "multiple bodies":
        V += math.pi * s * s / 4 * h
    elif to == "edge chain around a corner":
        if shape[0] != "rect":
            return None
        V -= s * s / 2 * dd
        feats.append(([(0.0, shape[2], s / math.sqrt(2))], False))
    elif to == "feature at a seam or pole":
        return None
    # ---- order step
    d, p, dep = pf(sig(0.1 * e)), pf(sig(0.15 * e)), pf(sig(0.4 * min(H, e)))
    if orr in ("before pattern", "after pattern"):
        u = float(ex(inset(hu, e)))
        V -= 3 * math.pi * d * d / 4 * dep
        feats.append(([(-u, y, d / 2.0) for y in (-p, 0.0, p)], True))
    elif orr in ("before shell", "after shell"):
        return None
    elif orr in ("before fillet", "after fillet"):
        rim.append(("fillet", pf(sig(0.05 * e))))
    # ---- operation
    r = pf(sig(0.07 * e))
    w = pf(sig(0.05 * e))
    c = pf(sig(0.05 * e))
    top = None
    if op == "extrude":
        V += math.pi * d * d / 4 * dep
        feats.append(([(0.0, 0.0, d / 2.0)], True))
    elif op == "cut":
        V -= math.pi * d * d / 4 * dep
        feats.append(([(0.0, 0.0, d / 2.0)], True))
    elif op == "sweep":
        V += math.pi * d * d / 4 * (math.pi / 2 * 3 * d)
        feats.append(([(0.0, 0.0, d / 2.0)], True))
    elif op == "pattern (linear)":
        V -= 3 * math.pi * d * d / 4 * dep
        feats.append(([(0.0, y, d / 2.0) for y in (-p, 0.0, p)], True))
    elif op == "pattern (circular)":
        V -= 6 * math.pi * d * d / 4 * dep
        feats.append(([(0.0, 0.0, 2 * d)], True))
    elif op == "mirror":
        V += 2 * d * d * dep
        feats.append(([(0.0, 1.5 * d, d / math.sqrt(2)), (0.0, -1.5 * d, d / math.sqrt(2))], True))
    elif op == "boolean join":
        V += 2.0 / 3.0 * math.pi * d ** 3
        feats.append(([(0.0, 0.0, d)], True))
    elif op == "boolean cut":
        V -= 8 * d * d * d * (2 * math.pi / 3 + math.sqrt(3) / 4)
        feats.append(([(0.0, y * d, d) for y in (-3, -1, 1, 3)], True))
    elif op == "split":
        pass
    elif op in ("shell", "offset face", "fillet (constant)", "chamfer"):
        top = op
    else:
        return None
    # ---- surface restrictions
    if su == "torus":
        if to not in ("clean", "multiple bodies") or orr in ("before fillet", "after fillet"):
            return None
        if op not in ("cut", "pattern (linear)", "pattern (circular)", "boolean join", "split"):
            return None
    if top:
        if orr != "none" or to not in ("clean", "multiple bodies"):
            return None
        if top == "shell":
            if su == "plane":
                A, B, Hh = geo["A"], geo["B"], geo["H"]
                V = geo["V0"] - (A - 2 * w) * (B - 2 * w) * (Hh - w) if to == "clean" else None
                if V is None:
                    return None
                return V
            if su == "cylinder" and to == "clean":
                R, Hh = geo["R"], geo["H"]
                return geo["V0"] - math.pi * (R - w) ** 2 * (Hh - w)
            return None
        if top == "offset face":
            dep_o = dep
            if su == "plane":
                V += geo["A"] * geo["B"] * dep_o
            elif su == "cylinder":
                V += math.pi * geo["R"] ** 2 * dep_o
            elif su == "cone":
                R1, R2, Hh = geo["R1"], geo["R2"], geo["H"]
                R2n = R2 - dep_o * (R1 - R2) / Hh
                if R2n <= 0:
                    return None
                V += math.pi * dep_o / 3.0 * (R2 * R2 + R2 * R2n + R2n * R2n)
            else:
                return None
            return V
        if su != "cylinder" or to != "clean":
            return None
        rim.append((top, r if top == "fillet (constant)" else c))
    # ---- rim modifications (cylinder, clean, only one)
    if rim:
        if len(rim) != 1 or su != "cylinder":
            return None
        kind, rr = rim[0]
        R = geo["R"]
        for discs, _ in feats:
            for (x, y, q) in discs:
                if math.hypot(x, y) + q > R - 2.5 * 0.07 * e:
                    return None
        if kind == "chamfer":
            V -= 2 * math.pi * (R - 2 * rr / 3.0) * rr * rr
        else:
            V -= rim_fillet(R, rr)
    # ---- containment and overlap
    for discs, need in feats:
        if need:
            for dsc in discs:
                if not inside(shape, dsc):
                    return None
    for i in range(len(feats)):
        for j in range(i + 1, len(feats)):
            for (x1, y1, r1) in feats[i][0]:
                for (x2, y2, r2) in feats[j][0]:
                    if math.hypot(x1 - x2, y1 - y2) <= r1 + r2:
                        return None
    return V


# ------------------------------------------------------------------ brief
FEATURE = {"tangent edges": "boss", "coplanar faces": "pads", "vertex on an edge": "pad",
           "self-touching body": "cylinders", "thin wall near tolerance": "hole"}


ROUND_FACE = ("cylinder", "cone", "sphere")   # the face the features stand on is a disc about C


def feature_far(to, b, e, g):
    """How far the prelude feature reaches from C toward +X, measured along the face (for a round
    face, along the radius to its edge), or None when the topology adds no such feature."""
    hu = b["hu"]
    s = sig(0.12 * e)
    if to in ("tangent edges", "vertex on an edge", "thin wall near tolerance"):
        return hu - float(g)
    if to in ("coplanar faces", "self-touching body"):
        u0 = float(ex(inset(hu, e)))
        far = u0 + s / 2.0
        if b["su"] in ROUND_FACE:
            # the face is a disc of radius hu about C: measure to its edge along the radius
            if to == "coplanar faces":
                far = math.hypot(u0 + s / 2.0, 1.5 * s)      # the second pad's outer +Y corner
            else:
                far = math.hypot(u0, (s + float(g)) / 2.0) + s / 2.0
        return far
    return None


def in_reach(to, b, e, g, reach):
    """True when the prelude feature stands within reach of the face's outer edge,
    so a fillet or chamfer of that edge runs into it."""
    if to in ("tangent edges", "vertex on an edge", "thin wall near tolerance"):
        return float(g) < reach
    far = feature_far(to, b, e, g)
    return far is not None and far > b["hu"] - reach


DRAFT_DEG = 3.0   # the angle op_step asks for
SMOOTH_DEG = 0.1  # two faces that meet within this angle of tangent leave no edge to round or chamfer
BLENDS = ("fillet (constant)", "fillet (variable)", "chamfer")
NOTCHED = ("edge chain around a corner", "feature at a seam or pole")   # preludes that cut a notch in the loop


def draft_closes_at(su, scale):
    """Height (mm above the bottom face) where a DRAFT_DEG draft about the bottom face brings the
    side of a cylinder or cone frustum to the axis, or None when that is above the top face (or the
    body is not round). The drafted side's radius at height z is R1 - z*tan(atan(k) + a), with k the
    cone's own slope (0 for a cylinder): below the top face, the body ends in a point there and the
    top face is gone."""
    if su == "cylinder":
        Dm, H = {"tiny": (3, 4), "normal": (40, 60), "huge": (1200, 2400), "extreme ratio": (1, 1000)}[scale]
        R1, k = Dm / 2.0, 0.0
    elif su == "cone":
        D1, D2, H = {"tiny": (4, 2, 3), "normal": (50, 20, 50), "huge": (2000, 800, 2000),
                     "extreme ratio": (6, 1, 1000)}[scale]
        R1, k = D1 / 2.0, (D1 - D2) / 2.0 / H
    else:
        return None
    z = R1 / math.tan(math.atan(k) + math.radians(DRAFT_DEG))
    return z if z <= H else None


def impossible(row, b, e, walled=False):
    """Sentences for a brief whose steps ask for something that cannot be built as written, so a
    refusal is also correct. Each one is geometry from the item's own numbers. walled: the brief
    already says the draft closes a hollowed body's wall (at a smaller angle still)."""
    op, su, to, gp, sc, orr, pl = row
    out = []
    if (su == "sphere" and b["edge_deg"] < SMOOTH_DEG
            and (op in BLENDS or orr in ("before fillet", "after fillet"))
            and not (op == "shell" and orr == "before fillet")):
        # the cap's edge is the loop every fillet and chamfer step works on (a shell that removes the
        # cap first leaves a rim instead, square to the sphere, and that edge is sharp)
        out.append("The flat cap face meets the sphere at only %s\u00b0, so the edge between them is smooth and "
                   "there is nothing to round or chamfer: a refusal is also correct." % ("%.3g" % b["edge_deg"]))
    if op == "chamfer" and orr == "after fillet" and to not in NOTCHED:
        # a notch cut after the round (step 2) leaves sharp edges in the loop, and the chamfer of that
        # tangent chain can be built (SolidCraft 0.54.0, tangency-labs/solidcraft#24995)
        out.append("Step (1) already rounded this loop: the faces along the rounded edge meet tangentially, "
                   "so a chamfer has nothing to cut there and a refusal is also correct.")
    if op == "draft" and not walled:
        z = draft_closes_at(su, sc)
        if z is not None:
            out.append("A %s\u00b0 draft brings the side to the axis %s mm above the bottom face, so the body "
                       "ends there and never reaches the %s: a refusal is also correct." % (fmt(DRAFT_DEG), fmt(z), b["F"]))
    if op == "offset face" and su == "sphere" and offset_dist(b, e, to) >= b["pole"]:
        out.append("The sphere's pole is only %s mm above the %s, so the sphere ends before it reaches the "
                   "moved face: a refusal is also correct." % (fmt(b["pole"]), b["F"]))
    return out


def draft_wall_limit(su, scale, H, w):
    """Largest draft angle (degrees) of the outer sides that keeps a wall on a body that was
    hollowed first (a closed void, walls w). The drafted side moves inward by z*tan(a) at height z
    and the cavity's top rim sits at z = H - w, so it closes the wall where the side reaches that
    rim. Plane, cylinder and spline bodies have vertical sides: tan(a) = w / (H - w). A cone
    frustum has its sides offset by w along the normal: the rim radius is
    r(H - w) - w*sqrt(1 + k^2) and the side reaches it at atan((R1 - rim) / (H - w)) - atan(k)."""
    if su == "cone":
        D1, D2, Hc = {"tiny": (4, 2, 3), "normal": (50, 20, 50), "huge": (2000, 800, 2000),
                      "extreme ratio": (6, 1, 1000)}[scale]
        R1, R2 = D1 / 2.0, D2 / 2.0
        k = (R1 - R2) / Hc
        rim = R1 - k * (Hc - w) - w * math.sqrt(1 + k * k)
        if rim <= 0:
            return None
        return math.degrees(math.atan((R1 - rim) / (Hc - w)) - math.atan(k))
    if su in ("plane", "cylinder", "spline"):
        return math.degrees(math.atan(w / (H - w)))
    return None


def brief_for(row):
    op, su, to, gp, sc, orr, pl = row
    rng = random.Random(int(hashlib.sha256(("%d:%s" % (SEED, "|".join(row))).encode()).hexdigest()[:16], 16))
    sheet = op.startswith("sheet-metal")
    b = body(su, sc, sheet, rng)
    b["su"] = su
    if su == "torus" and op in ("extrude", "sweep", "loft", "boolean cut"):
        # these steps say which way is up or down: the flat face faces -Z
        b["text"] += " (the flat face faces down, toward -Z, and the body lies above it)"
    e = min(b["Wmin"], 4 * b["H"])
    g = GAPS.get(gp)
    obj = rng.choice(OBJECTS[su]) if rng.random() < 0.6 else ""
    head = ("Like a %s: model " % obj) if obj else "Model "
    steps = [order_before(orr, b, e, op, to), prelude(to, b, e, sc, g), op_step(op, b, e, sc, to, g, orr == "after shell"),
             order_after(orr, b, e, op, to)]
    hit = False
    if to in FEATURE:
        rr = None
        if op in ("fillet (constant)", "fillet (variable)", "chamfer"):
            k = {"fillet (constant)": 0.07, "fillet (variable)": 0.14, "chamfer": 0.1}[op]
            rr, idx = k * e, 2
        elif orr == "before fillet":
            rr, idx = fillet_r(op, "last", e), 3
        if rr is not None and in_reach(to, b, e, g, rr):
            hit = True
            steps[idx] += (" The %s stands within the fillet's reach, so the fillet runs into it: "
                           "round the edge up to it, or refuse if that cannot be built." % FEATURE[to]
                           ).replace("fillet", "chamfer" if op == "chamfer" else "fillet")
    steps = [x for x in steps if x]
    text = head + b["text"] + "."
    if len(steps) == 1:
        text += " " + steps[0]
    else:
        text += " " + " ".join("(%d) %s" % (i + 1, x) for i, x in enumerate(steps))
    exp = expected_for(row, g, b, e, geom(su, sc, sheet), hit)
    walled = False
    if op == "draft" and orr == "after shell":
        w = pf(sig(0.06 * e))
        lim = draft_wall_limit(su, sc, b["H"], w)
        if lim is not None and DRAFT_DEG >= lim:
            walled = True
            exp["refusal_ok"] = True
            text += (" A draft past about %s\u00b0 closes this %s mm wall, so a refusal is also correct."
                     % (("%.3g" % lim), fmt(w)))
    for why in impossible(row, b, e, walled):
        exp["refusal_ok"] = True
        text += " " + why
    if (orr == "after shell" and to == "feature at a seam or pole" and op in ("fillet (constant)", "fillet (variable)")
            and notch_cut(b, su, e, sig(0.12 * e), 0.5 * min(b["H"], e)) > float(TOL)):
        # #218: the notch opens the void under the face, and the round's contact line on the notch's
        # side lies r under the face, below the w wall, where that side is gone
        exp["refusal_ok"] = True
        text += (" The notch reaches past the %s mm wall into the void, and the round (%s mm%s) is wider than that wall, "
                 "so where the notch opens the void the round has no face to roll on: a refusal is also correct."
                 % (fmt(sig(0.06 * e)), fmt(sig(0.07 * e)), " or more" if op == "fillet (variable)" else ""))
    if (orr == "after shell" and to == "feature at a seam or pole" and op in BLENDS and su in ("cylinder", "spline")
            and abs(notch_cut(b, su, e, sig(0.12 * e), 0.5 * min(b["H"], e))) <= float(TOL)):
        # #218: with vertical sides the notch's radius equals the wall, so its side touches the void along a
        # vertical line; the fillet or chamfer above it leaves that line (the half torus's wall is thicker)
        exp["refusal_ok"] = True
        text += (" The notch's radius equals the %s mm wall, so its side touches the void along a line, where the "
                 "wall is 0 mm thick, and no solid can have that: a refusal is also correct." % fmt(sig(0.06 * e)))
    if op == "chamfer" and orr == "after fillet" and to == "edge chain around a corner":
        # #123: the square notch cut through the round leaves its side walls under the round's trace, which
        # reaches the outer side r under the face; a chamfer c down the side with c = r ends exactly there
        c, r = pf(sig(0.05 * e)), pf(fillet_r(op, "first", e))
        if c >= r:
            exp["refusal_ok"] = True
            text += (" The chamfer's %s mm down the side equals the %s mm round, so on the notch's side walls it ends "
                     "exactly where the round meets the outer side, with no gap: a refusal is also correct." % (fmt(c), fmt(r)))
        if su == "cylinder":
            s, R = pf(sig(0.12 * e)), b["hu"]
            room = math.sqrt((R - r) ** 2 - (R - s / 2.0) ** 2) - s / 2.0   # the top face beside the notch
            if 2 * c > room:
                exp["refusal_ok"] = True
                text += (" Beside the notch the top face reaches only %s mm past its side walls, less than the %s mm "
                         "across the face: a refusal is also correct." % (fmt(room), fmt(2 * c)))
    if (orr == "after shell" and to == "edge chain around a corner" and op == "thread" and su == "cylinder"
            and abs(pf(sig(0.12 * e)) / 2.0 - pf(sig(0.06 * e))) <= float(TOL)):
        # #218: the square notch reaches in s/2 = w, so its back wall is tangent to the void's side along a line
        exp["refusal_ok"] = True
        text += (" The notch reaches %s mm in, the same as the wall, so its back wall touches the void along a line, "
                 "where the wall is 0 mm thick, and no solid can have that: a refusal is also correct."
                 % fmt(pf(sig(0.12 * e)) / 2.0))
    if (op == "shell" and orr == "after fillet" and to in FEATURE and to != "thin wall near tolerance"
            and not (su == "sphere" and b["edge_deg"] < SMOOTH_DEG)
            and in_reach(to, b, e, g, fillet_r(op, "first", e))):
        # tangency-labs/solidcraft#25732: the feature stands on the face the hollow removes and reaches
        # past the round's tangent edge, so it overhangs the round, whose surface leaves the face's plane
        # tangentially there. If the void runs up to that plane, the wall under it ends at the tangent
        # edge, and the feature meets the rest of the body only along that curve
        r = fillet_r(op, "first", e)
        past = r - (b["hu"] - feature_far(to, b, e, g))
        feat = FEATURE[to]
        many = to in ("coplanar faces", "self-touching body")
        exp["refusal_ok"] = True
        text += (" Step (1)'s %s mm round moves the %s's outer edge %s mm inward, and the %s %s %s mm past that "
                 "edge, over the round, which falls away from the face's plane there. If hollowing takes the void "
                 "up to the removed face's plane, the wall ends at that edge, and the %s would touch the rest of "
                 "the body only along the curve where %s underside%s meet%s the round: a refusal is also correct."
                 % (fmt(r), b["F"], fmt(r), feat, "reach" if many else "reaches",
                    ("%.5f" % past).rstrip("0").rstrip("."), feat, "their" if many else "its", "s" if many else "", "" if many else "s"))
    pt = placement_text(pl)
    if pt:
        text += " " + pt
    return obj, text, exp


# ------------------------------------------------------------------ coverage
def all_rows():
    return [r for r in itertools.product(*[AXES[k] for k in KEYS]) if feasible(r)]


def pairs_of(row):
    return [((i, row[i]), (j, row[j])) for i, j in itertools.combinations(range(len(row)), 2)]


def triple_of(row):
    return (row[IOP], row[ITO], row[IOR])


def greedy(rows, rng):
    """Three-wise over operation x topology x order, then pairwise over all axes.
    Returns (chosen row indices with their kind, #triples, #pairs)."""
    by_triple = {}
    pairs = set()
    for ri, r in enumerate(rows):
        by_triple.setdefault(triple_of(r), []).append(ri)
        pairs.update(pairs_of(r))
    uncovered = set(pairs)
    chosen = []

    def take(ri, kind):
        chosen.append((ri, kind))
        for p in pairs_of(rows[ri]):
            uncovered.discard(p)

    def gain(ri):
        return sum(1 for p in pairs_of(rows[ri]) if p in uncovered)

    triples = sorted(by_triple)
    rng.shuffle(triples)
    for t in triples:
        cands = by_triple[t]
        cands = rng.sample(cands, min(60, len(cands)))
        take(max(cands, key=gain), "threewise")
    # pairwise over everything
    idx = {r: n for n, r in enumerate(rows)}
    while uncovered:
        target = rng.choice(sorted(uncovered))
        (i, a), (j, bb) = target
        cands = []
        for _ in range(4000):
            r = [rng.choice(AXES[k]) for k in KEYS]
            r[i], r[j] = a, bb
            r = tuple(r)
            if feasible(r):
                cands.append(r)
                if len(cands) >= 60:
                    break
        if not cands:
            cands = [r for r in itertools.product(*[([a] if k == i else [bb] if k == j else AXES[KEYS[k]])
                                                    for k in range(len(KEYS))]) if feasible(r)]
            cands = rng.sample(cands, min(60, len(cands)))
        take(max((idx[r] for r in cands), key=gain), "pairwise")
    return chosen, len(by_triple), len(pairs)


def main(out="items.jsonl"):
    rng = random.Random(SEED)
    rows = all_rows()
    chosen, ntrip, npairs = greedy(rows, rng)
    kinds = {}
    seen_rows = set()
    first = []
    for ri, k in chosen:
        if ri not in seen_rows:
            seen_rows.add(ri)
            first.append(ri)
            kinds[ri] = k
    nthree = sum(1 for ri in first if kinds[ri] == "threewise")
    print("feasible rows:", len(rows), "triples:", ntrip, "pairs:", npairs,
          "threewise items:", nthree, "pairwise items:", len(first) - nthree, file=sys.stderr)
    # random fill, weighted on placement
    rest_idx = [i for i in range(len(rows)) if i not in seen_rows]
    weights = [PLACEMENT_WEIGHT[rows[i][IPL]] / (len(GAPS) if rows[i][ITO] in CONTACT else 1) for i in rest_idx]
    draw = rng.choices(rest_idx, weights=weights, k=3 * COUNT)
    order = first[:]
    taken = set(first)
    for i in draw:
        if len(order) >= COUNT:
            break
        if i not in taken:
            taken.add(i)
            order.append(i)
    if len(order) < COUNT:
        sys.exit("not enough feasible rows: %d" % len(order))
    order = order[:COUNT]
    rng.shuffle(order)      # covering items spread over every batch
    seen = set()
    n = 0
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        for ri in order:
            r = rows[ri]
            obj, brief, exp = brief_for(r)
            if brief in seen:
                continue
            seen.add(brief)
            n += 1
            kind = kinds.get(ri, "random")
            item = {"id": "S%04d" % n, "operation": r[IOP], "surface": r[ISU], "topology": r[ITO],
                    "gap": r[IGAP], "scale": r[ISC], "order": r[IOR], "placement": r[IPL],
                    "object": obj, "coverage": kind, "pairwise": kind != "random",
                    "brief": brief, "expected": exp}
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            if n == COUNT:
                break
    if n < COUNT:
        sys.exit("only %d unique items" % n)
    print("wrote", n, "items to", out, file=sys.stderr)


HEADER = (
    "Claim this batch by assigning it to yourself (or comment \"claiming\" and a maintainer will assign you). "
    "Tick each item as you finish it and close the issue when all are ticked. "
    "Results go in `results/batch-%(nn)s.jsonl`; put each failure and its signature in the results, see the README.\n\n"
    "Placement: an item that ends in [rotated], [far] or [rotated + far] has one last step, applied to the whole finished part. "
    "Rotated: %(rot)s. Far: move everything %(far)d mm along +X, so the original origin lands at (%(far)d, 0, 0). "
    "Rotated + far: rotate first, then move.\n\n"
)


def batch_body(items, n):
    xi, zi = rot_axes()
    rot = ("rotate everything %d\u00b0 about X, then %d\u00b0 about Z, both through the origin (right-hand rule); "
           "the original X axis then points along %s and the original Z axis along %s" % (ROT_X, ROT_Z, vec(xi), vec(zi)))
    out = HEADER % {"nn": "%02d" % n, "rot": rot, "far": FAR_MM}
    lines = []
    for it in items:
        brief = it["brief"]
        if it["placement"] != "origin":
            brief = brief.rsplit(" Finally, ", 1)[0] + " [%s]" % it["placement"]
        lines.append("- [ ] %s \u00b7 %s" % (it["id"], brief))
    return out + "\n".join(lines) + "\n"


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "batch":
        # python3 gen.py batch N [items.jsonl]: print the body of batch issue N (1-100)
        n = int(sys.argv[2])
        with open(sys.argv[3] if len(sys.argv) > 3 else "items.jsonl", encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh]
        sys.stdout.write(batch_body(rows[(n - 1) * 100:n * 100], n))
    else:
        main(*sys.argv[1:2])
