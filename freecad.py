#!/usr/bin/env python3
"""Generate parametric FreeCAD macros, then exercise FreeCAD → Dutchman → SolidCraft.

Geometry numbers and step ordering come from gen via scripts.script_for. No FreeCAD
implementation sources are used. See README for the documented API references.
"""
import argparse
from contextlib import contextmanager
import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import signal
import shutil
import zipfile
import subprocess
import sys
import tempfile

import gen
import scripts
from tools.common import volume_matches

Unsupported = scripts.Unsupported

# This source is embedded in every macro so it also runs independently of this repo.
RUNTIME = r'''
import FreeCAD as App
import Part
import Sketcher
import math
import json
import os
import traceback
V = App.Vector
doc = App.newDocument("Corpus")
bodies = {}
named = {}
boss = {}
arcs = {}
body = None
last = None
sk = None
step = "initialise"

def new_body(name):
    global body, last
    body = doc.addObject("PartDesign::Body", name)
    bodies[name] = body
    last = None

def sketch(origin=(0,0,0), x=(1,0,0), y=(0,1,0), name="Sketch"):
    s = body.newObject("Sketcher::SketchObject", name)
    vx, vy = V(*x), V(*y)
    s.Placement = App.Placement(V(*origin), App.Rotation(vx, vy, vx.cross(vy), "ZXY"))
    return s

def polygon(s, pts, rectangle=False):
    ids = []
    for a,b in zip(pts, pts[1:]+pts[:1]):
        ids.append(s.addGeometry(Part.LineSegment(V(*a,0), V(*b,0)),False))
    if rectangle:
        for i in range(4):
            s.addConstraint(Sketcher.Constraint("Coincident",ids[i],2,ids[(i+1)%4],1))
            s.addConstraint(Sketcher.Constraint("Horizontal" if i%2==0 else "Vertical",ids[i]))
        s.addConstraint(Sketcher.Constraint("Distance",ids[0],abs(pts[1][0]-pts[0][0])))
        s.addConstraint(Sketcher.Constraint("Distance",ids[1],abs(pts[2][1]-pts[1][1])))
        s.addConstraint(Sketcher.Constraint("DistanceX",ids[0],1,pts[0][0]))
        s.addConstraint(Sketcher.Constraint("DistanceY",ids[0],1,pts[0][1]))
    else:
        for i in ids:
            for point,xy in ((1,pts[ids.index(i)]),(2,pts[(ids.index(i)+1)%len(pts)])):
                s.addConstraint(Sketcher.Constraint("DistanceX",i,point,xy[0]))
                s.addConstraint(Sketcher.Constraint("DistanceY",i,point,xy[1]))

def rect(s,a,b):
    polygon(s,[a,[b[0],a[1]],b,[a[0],b[1]]],True)

def circle(s,c,r):
    i = s.addGeometry(Part.Circle(V(*c,0),V(0,0,1),r),False)
    s.addConstraint(Sketcher.Constraint("Radius",i,r))
    if c == [0,0] or c == (0,0):
        s.addConstraint(Sketcher.Constraint("Coincident",i,3,-1,1))
    else:
        s.addConstraint(Sketcher.Constraint("DistanceX",i,3,c[0]))
        s.addConstraint(Sketcher.Constraint("DistanceY",i,3,c[1]))

def finish(f):
    global last
    doc.recompute()
    if f.Shape.isNull() or not f.Shape.isValid() or 'Invalid' in f.State:
        raise RuntimeError(f.Name + ": " + str(f.State) + " " + str(f.getStatusString()))
    if last: last.Visibility = False
    last = f
    body.Tip = f
    return f

def extrusion(s,length,cut=False,reverse=False,name=None):
    f = body.newObject("PartDesign::Pocket" if cut else "PartDesign::Pad", name or ("Pocket" if cut else "Pad"))
    f.Profile = s
    f.Length = length
    f.Reversed = reverse
    finish(f)
    s.Visibility = False
    return f

def revolve(s,cut=False):
    f = body.newObject("PartDesign::Groove" if cut else "PartDesign::Revolution","Groove" if cut else "Revolution")
    f.Profile = s
    f.ReferenceAxis = (s,["V_Axis"])
    f.Angle = 360
    finish(f)
    s.Visibility = False
    return f

def edge_index(shape,edge):
    for i,e in enumerate(shape.Edges):
        if e.isSame(edge): return i
    raise RuntimeError("edge not in shape")

def loop_edges(shape,p):
    """After an earlier blend the loop's old pick point is off the model. Resolve 'the outer edge loop
    of the top face' as the outer wire of the planar face whose plane holds the point, nearest to it."""
    tol = max(1e-6,shape.BoundBox.DiagonalLength*1e-8)
    best = None
    for f in shape.Faces:
        if f.Surface.__class__.__name__ != "Plane": continue
        n = f.normalAt(0,0)
        if abs((V(*p)-f.CenterOfMass).dot(n)) > max(tol,1e-6*shape.BoundBox.DiagonalLength): continue
        d = f.distToShape(Part.Vertex(V(*p)))[0]
        if best is None or d < best[0]: best = (d,f)
    if best is None: return None
    return [edge_index(shape,e) for e in best[1].OuterWire.Edges]

def picks(points,kind):
    shape = last.Shape
    seq = shape.Edges if kind == "Edge" else shape.Faces
    names = []
    for p in points:
        distances = [g.distToShape(Part.Vertex(V(*p)))[0] for g in seq]
        j = min(range(len(seq)),key=lambda i:distances[i])
        if distances[j] > max(1e-6,shape.BoundBox.DiagonalLength*1e-8):
            found = loop_edges(shape,p) if kind == "Edge" else None
            if not found: raise RuntimeError("no " + kind + " at " + str(p))
            idx = found
        else: idx = [j]
        for j in idx:
            name = kind + str(j+1)
            if name not in names: names.append(name)
    return names

def origin_feature(b,role):
    for o in b.Origin.OriginFeatures:
        if o.Role == role: return o
    raise RuntimeError("no origin feature " + role)

def half_space_cut(b,origin,normal,side,big):
    """Subtract the half-space on one side of a plane from body b (a PartDesign SubtractiveBox)."""
    global body,last
    body = b
    last = b.Tip
    f = b.newObject("PartDesign::SubtractiveBox","Split")
    f.Length = f.Width = 2*big
    f.Height = big
    rot = App.Rotation(V(0,0,1),V(*normal))
    local = V(-big,-big,0 if side > 0 else -big)
    f.AttachmentSupport = [(origin_feature(b,"XY_Plane"),"")]
    f.MapMode = "FlatFace"
    f.AttachmentOffset = App.Placement(V(*origin) + rot.multVec(local),rot)
    finish(f)

def offset_face(p):
    """Move a planar face along its normal, the side faces following. A PartDesign Pad whose profile is
    the face itself, tapered by the side faces' own angle (a cone's half-angle, 0 for a prism); a
    negative distance is the matching Pocket."""
    shape = last.Shape
    names = picks(p["faces"],"Face")
    if len(names) != 1: raise RuntimeError("offset face: expected one face")
    fi = int(names[0][4:]) - 1
    face = shape.Faces[fi]
    if face.Surface.__class__.__name__ != "Plane":
        raise RuntimeError("offset face: " + face.Surface.__class__.__name__ + " face is not planar")
    n = face.normalAt(0,0)
    tapers = set()
    for e in face.OuterWire.Edges:
        for g in shape.ancestorsOfType(e,Part.Face):
            if g.isSame(face): continue
            kind = g.Surface.__class__.__name__
            if kind == "Plane" and abs(g.normalAt(0,0).dot(n)) < 1e-9: tapers.add(0.0)
            elif kind == "Cylinder" and abs(abs(g.Surface.Axis.dot(n)) - 1) < 1e-9: tapers.add(0.0)
            elif kind == "Cone" and abs(abs(g.Surface.Axis.dot(n)) - 1) < 1e-9:
                tapers.add(round(math.degrees(math.atan(math.tan(g.Surface.SemiAngle)*g.Surface.Axis.dot(n))),9))
            elif kind == "SurfaceOfExtrusion" and abs(abs(g.Surface.Direction.dot(n)) - 1) < 1e-9: tapers.add(0.0)
            else: raise RuntimeError("offset face: side face is a " + kind + ", not a prism or cone")
    if len(tapers) > 1: raise RuntimeError("offset face: side faces taper differently " + str(sorted(tapers)))
    d = p["distance"]
    f = body.newObject("PartDesign::Pad" if d > 0 else "PartDesign::Pocket","OffsetFace")
    f.Profile = (last,[names[0]])
    f.Length = abs(d)
    f.Reversed = d < 0
    f.TaperAngle = tapers.pop() if tapers else 0.0
    finish(f)

def path_pattern(p):
    """Repeat a cylinder cut or boss along an arc: PartDesign has no pattern along a path, so each
    further station is the same sketch moved onto the path (one real Pad/Pocket per station)."""
    global last
    feature = named[p["features"][0]]
    if feature.TypeId not in ("PartDesign::Pad","PartDesign::Pocket"):
        raise RuntimeError("path pattern: unsupported feature " + feature.TypeId)
    ps, c, a, b = arcs[p["path"][0]]
    t0 = math.atan2(a[1]-c[1],a[0]-c[0])
    r = math.dist(c,a)
    def at(s):
        return ps.Placement.multVec(V(c[0]+r*math.cos(t0+s/r),c[1]+r*math.sin(t0+s/r),0))
    origin = at(0)
    src = feature.Profile[0]
    for k in range(1,p["count"]):
        delta = at(k*p["distance"]/(p["count"]-1)) - origin
        s = body.newObject("Sketcher::SketchObject","PathSketch")
        s.Placement = App.Placement(src.Placement.Base + delta,src.Placement.Rotation)
        for g in src.Geometry:
            circle(s,[g.Center.x,g.Center.y],g.Radius)
        f = body.newObject(feature.TypeId,"PathStation")
        f.Profile = s
        f.Length = feature.Length
        f.Reversed = feature.Reversed
        finish(f)
        s.Visibility = False

def thread(p):
    """Modeled external thread on the last Z boss: an ISO 60 degree groove (depth 0.6134 x pitch)
    swept along a helix of the designation's pitch with a PartDesign SubtractiveHelix."""
    pitch = float(p["designation"].split("x")[1])
    r, h, base = boss["radius"], boss["height"], boss["base"]
    depth = 0.61343*pitch
    e = 0.1*pitch                      # the groove starts outside the crests, so it cuts them clean
    half = math.tan(math.radians(30))
    z0 = pitch/2                       # start the groove clear of the plate the boss stands on
    s = sketch((base[0],base[1],base[2]),(1,0,0),(0,0,1),"ThreadProfile")
    polygon(s,[[r-depth,z0],[r+e,z0-(depth+e)*half],[r+e,z0+(depth+e)*half]])
    doc.recompute()
    f = body.newObject("PartDesign::SubtractiveHelix","Thread")
    f.Profile = s
    f.ReferenceAxis = (s,["V_Axis"])
    f.Mode = 0
    f.Pitch = pitch
    f.Height = h - z0
    f.Angle = 0
    finish(f)
    s.Visibility = False

def split_body(p):
    """Two bodies, the halves either side of the plane: the second body starts from the first one's
    tip (its base feature), then each body subtracts the half-space that belongs to the other."""
    global body,last
    src = bodies[p["body"]]
    big = 4*(src.Shape.BoundBox.DiagonalLength + V(*p["plane"]["origin"]).Length) + 1
    # A Part::Compound of the tip (parametric: it follows the first body) is the second body's base.
    copy = doc.addObject("Part::Compound","SplitSource")
    copy.Links = [src.Tip]
    copy.Visibility = False   # a base feature is hidden, like the Part::Offset void tool in closed_shell
    doc.recompute()
    other = doc.addObject("PartDesign::Body",p["body"] + " (1)")
    other.BaseFeature = copy
    doc.recompute()
    bodies[other.Name] = other
    other.Label = p["body"] + " (1)"
    bodies[p["body"] + " (1)"] = bodies.pop(other.Name)
    half_space_cut(src,p["plane"]["origin"],p["plane"]["normal"],+1,big)
    half_space_cut(other,p["plane"]["origin"],p["plane"]["normal"],-1,big)
    body = src
    last = src.Tip

def closed_shell(t):
    """Hollow the body with a closed void: cut the body's own inward offset from it.

    PartDesign::Thickness needs a face to remove, so the void is the Part::Offset (-t) of the
    current tip, wrapped as the base feature of a tool body and subtracted with a PartDesign
    Boolean. The offset is a Part workbench feature, so the history is partial (the record carries "history": "partial")."""
    global last
    src = last
    off = None
    # Part::Offset options, most exact first: a true offset (arc or sharp corners), then the face-by-face
    # "Intersection" offsets that survive features narrower than the wall.
    for join,inter in (("Arc",False),("Intersection",False),("Arc",True),("Intersection",True)):
        trial = doc.addObject("Part::Offset","InnerOffset")
        trial.Source = src
        trial.Value = -t
        trial.Mode = "Skin"
        trial.Join = join
        trial.Fill = False
        trial.Intersection = inter
        trial.SelfIntersection = False
        doc.recompute()
        sh = trial.Shape
        if (not sh.isNull() and sh.isValid() and len(sh.Solids) > 0
                and 0 < sh.Volume < src.Shape.Volume):
            off = trial
            break
        doc.removeObject(trial.Name)
    if off is None:
        raise RuntimeError("inner offset: no valid offset of " + src.Name + " at " + str(t))
    tool = doc.addObject("PartDesign::Body","Void")
    tool.BaseFeature = off
    doc.recompute()
    f = body.newObject("PartDesign::Boolean","Hollow")
    f.Group = [tool]
    f.Type = 1
    finish(f)
    tool.Visibility = False
    off.Visibility = False

def primitive(cmd,p):
    global body,last
    op = p.get("operation","new")
    target = bodies.get(p.get("targets",["Part"])[0])
    boolean = (op == "intersect" or (cmd == "solid.sphere" and op != "new")
               or (cmd == "solid.cylinder" and p.get("axis") == "Y" and op == "cut"))
    if op == "new" or boolean:
        new_body(p.get("body_name","Tool"))
    elif target:
        body = target
        last = body.Tip
    cut = op == "cut" and not boolean
    if cmd == "solid.box":
        x,y,z = p["corner"]
        s = sketch((0,0,z))
        rect(s,[x,y],[x+p["length"],y+p["width"]])
        # Pocket runs into the sketch; this box extends above its corner.
        extrusion(s,p["height"],cut,cut,p.get("name"))
    elif cmd == "solid.cylinder":
        axis = p.get("axis","Z")
        boss.update(radius=p["radius"],height=p["height"],base=p["base"])
        s = sketch(p["base"],(1,0,0),(0,0,-1) if axis == "Y" else (0,1,0))
        circle(s,[0,0],p["radius"])
        extrusion(s,p["height"],cut,cut,p.get("name"))
    elif cmd == "solid.cone":
        s = sketch(p["base"],(1,0,0),(0,0,1))
        polygon(s,[[0,0],[p["radius"],0],[p["top_radius"],p["height"]],[0,p["height"]]])
        revolve(s)
    elif cmd == "solid.sphere":
        r = p["radius"]
        s = sketch(p["center"],(1,0,0),(0,0,1))
        i = s.addGeometry(Part.Arc(V(0,-r,0),V(r,0,0),V(0,r,0)),False)
        s.addConstraint(Sketcher.Constraint("Radius",i,r))
        s.addConstraint(Sketcher.Constraint("Coincident",i,3,-1,1))
        s.addConstraint(Sketcher.Constraint("PointOnObject",i,1,-2))
        s.addConstraint(Sketcher.Constraint("PointOnObject",i,2,-2))
        j = s.addGeometry(Part.LineSegment(V(0,r,0),V(0,-r,0)),False)
        s.addConstraint(Sketcher.Constraint("Coincident",j,1,i,2))
        s.addConstraint(Sketcher.Constraint("Coincident",j,2,i,1))
        revolve(s)
    elif cmd == "solid.torus":
        s = sketch(p["center"],(1,0,0),(0,0,1))
        circle(s,[p["major"],0],p["minor"])
        revolve(s)
    if p.get("name"): named[p["name"]] = last
    if boolean:
        tool = body
        body = target
        last = body.Tip
        f = body.newObject("PartDesign::Boolean","Boolean")
        f.Group = [tool]
        f.Type = {"join":0,"cut":1,"intersect":2}[op]
        finish(f)
        bodies.pop(tool.Name,None)
        tool.Visibility = False

def execute(cmd,p):
    global body,last,sk
    if cmd == "sketch.create" and body is None:
        new_body("Part")
    if cmd in ("sketch.create","solid.thread","solid.pattern.path","solid.fillet","solid.chamfer","solid.shell","solid.draft","solid.mirror","solid.offset_face") and "Part" in bodies:
        body = bodies["Part"]
        last = body.Tip
    if cmd in ("solid.box","solid.cylinder","solid.cone","solid.sphere","solid.torus"):
        primitive(cmd,p)
    elif cmd == "sketch.create":
        q = p["plane"]
        sk = sketch(q["origin"],q["x_dir"],q["y_dir"],p["name"])
        named[p["name"]] = sk
    elif cmd == "sketch.rectangle.two_point": rect(sk,p["p0"],p["p1"])
    elif cmd == "sketch.circle.center": circle(sk,p["center"],p["radius"])
    elif cmd == "sketch.spline.fit_point":
        curve = Part.BSplineCurve()
        curve.interpolate([V(*q,0) for q in p["points"]],PeriodicFlag=True)
        i = sk.addGeometry(curve,False)
        sk.addConstraint(Sketcher.Constraint("Block",i))
    elif cmd == "sketch.arc.center_point":
        c,a,b = p["center"],p["start"],p["end"]
        t0 = math.atan2(a[1]-c[1],a[0]-c[0])
        t1 = math.atan2(b[1]-c[1],b[0]-c[0])
        while t1 <= t0: t1 += 2*math.pi
        r = math.dist(c,a)
        mid = V(c[0]+r*math.cos((t0+t1)/2),c[1]+r*math.sin((t0+t1)/2),0)
        i = sk.addGeometry(Part.Arc(V(*a,0),mid,V(*b,0)),False)
        sk.addConstraint(Sketcher.Constraint("Block",i))
        if "id" in p: arcs[p["id"]] = (sk,c,a,b)
    elif cmd == "sketch.finish": doc.recompute()
    elif cmd == "solid.extrude":
        extrusion(named[p["sketch"]],p["distance"],p["operation"] == "cut")
    elif cmd == "solid.revolve": revolve(named[p["sketch"]],p["operation"] == "cut")
    elif cmd in ("solid.fillet","solid.chamfer"):
        edges = picks(p["edges"],"Edge")
        f = body.newObject("PartDesign::Fillet" if cmd == "solid.fillet" else "PartDesign::Chamfer","Blend")
        f.Base = (last,edges)
        if cmd == "solid.fillet": f.Radius = p["radius"]
        else:
            f.Size = p["distance"]
            if "distance2" in p:
                f.ChamferType = "Two distances"
                f.Size2 = p["distance2"]
        finish(f)
    elif cmd == "solid.shell" and not p["faces"]:
        closed_shell(p["thickness"])
    elif cmd == "solid.shell":
        faces = picks(p["faces"],"Face")
        f = body.newObject("PartDesign::Thickness","Thickness")
        f.Base = (last,faces)
        f.Value = p["thickness"]
        f.Reversed = True
        finish(f)
    elif cmd == "solid.draft":
        faces = picks(p["faces"],"Face")
        f = body.newObject("PartDesign::Draft","Draft")
        f.Base = (last,faces)
        f.Angle = float(p["angle"].split()[0])
        f.NeutralPlane = (doc.getObject("XY_Plane"),[""])
        f.PullDirection = (doc.getObject("Z_Axis"),[""])
        finish(f)
    elif cmd == "solid.pattern.path": path_pattern(p)
    elif cmd.startswith("solid.pattern."):
        feature = named[p["features"][0]]
        circular = cmd.endswith("circular")
        f = body.newObject("PartDesign::PolarPattern" if circular else "PartDesign::LinearPattern","Pattern")
        f.Originals = [feature]
        if circular:
            f.Axis = (doc.getObject("Z_Axis"),[""])
            f.Angle = 360
            f.Occurrences = p["count"]
        else:
            f.Direction = (doc.getObject("Y_Axis"),[""])
            f.Length = (p["count1"]-1)*p["spacing1"]
            f.Occurrences = p["count1"]
        finish(f)
    elif cmd == "solid.split_body": split_body(p)
    elif cmd == "solid.thread": thread(p)
    elif cmd == "solid.offset_face": offset_face(p)
    elif cmd == "solid.mirror":
        f = body.newObject("PartDesign::Mirrored","Mirror")
        f.Originals = [named[p["features"][0]]]
        f.MirrorPlane = (doc.getObject("XZ_Plane"),[""])
        finish(f)
    elif cmd == "solid.sweep":
        f = body.newObject("PartDesign::AdditivePipe","Sweep")
        f.Profile = named[p["sketch"]]
        f.Spine = (named[p["path_sketch"]],["Edge1"])
        finish(f)
        named[p["sketch"]].Visibility = False
        named[p["path_sketch"]].Visibility = False
    elif cmd == "solid.loft":
        sections = [named[x["sketch"]] for x in p["sections"]]
        f = body.newObject("PartDesign::AdditiveLoft","Loft")
        f.Profile = sections[0]
        f.Sections = sections[1:]
        finish(f)
        for s in sections: s.Visibility = False
    elif cmd == "solid.combine":
        body = bodies[p["target"]]
        last = body.Tip
        tools = [bodies[x] for x in p["tools"]]
        f = body.newObject("PartDesign::Boolean","Boolean")
        f.Group = tools
        f.Type = {"join":0,"cut":1,"intersect":2}[p["operation"]]
        finish(f)
        for name in p["tools"]:
            bodies.pop(name).Visibility = False
    elif cmd == "solid.move":
        for name in p["bodies"]:
            b = bodies[name]
            if "translate" in p: t = App.Placement(V(*p["translate"]),App.Rotation())
            else:
                rotation = App.Rotation(V(*p["axis"]),float(p["angle"].split()[0]))
                origin = V(*p["origin"])
                t = App.Placement(origin-rotation.multVec(origin),rotation)
            b.Placement = t.multiply(b.Placement)
        doc.recompute()
    else: raise RuntimeError("unimplemented command " + cmd)
'''

SUPPORTED = {
    "solid.box", "solid.cylinder", "solid.cone", "solid.sphere", "solid.torus",
    "sketch.create", "sketch.rectangle.two_point", "sketch.circle.center", "sketch.finish",
    "sketch.spline.fit_point", "sketch.arc.center_point", "solid.mirror", "solid.sweep",
    "solid.extrude", "solid.revolve", "solid.fillet", "solid.chamfer", "solid.shell", "solid.draft",
    "solid.pattern.rectangular", "solid.pattern.circular", "solid.loft", "solid.combine", "solid.move",
    "solid.split_body", "solid.offset_face", "solid.pattern.path", "solid.thread",
}


def macro_for(item):
    """Return a standalone macro, or name the first step without a faithful mapping."""
    spec = scripts.script_for(item)
    for c in spec["commands"]:
        cmd, p = c["command"], c["params"]
        if cmd not in SUPPORTED:
            raise Unsupported(cmd + ": no PartDesign mapping yet")
        if cmd == "solid.fillet" and p.get("type") == "variable":
            raise Unsupported("solid.fillet: variable radius along a loop")
        if cmd == "solid.shell" and not p["faces"]:
            pass  # mapped by closed_shell(); the record is marked "history": "partial"
        if cmd == "solid.offset_face" and item["surface"] in ("sphere","torus"):
            raise Unsupported("solid.offset_face: the side faces are " + item["surface"] + " surfaces that a planar face offset cannot extend with a straight taper")
        if cmd == "solid.pattern.circular" and p["axis"] != "Z":
            raise Unsupported("solid.pattern.circular: offset axis")
    # json is stored as a Python string, avoiding JSON's null/true in Python code.
    source = RUNTIME + '\ncommands = json.loads(' + repr(json.dumps(spec["commands"])) + ')\n'
    source += '''try:
    for command in commands:
        step = command["command"]
        execute(step,command["params"])
    step = "save/export"
    doc.recompute()
    for b in bodies.values():
        if b.Tip is None or b.Shape.isNull() or not b.Shape.isValid():
            raise RuntimeError("invalid final body " + b.Name)
    doc.saveAs(os.path.abspath(ITEM_ID + ".FCStd"))
    Part.export(list(bodies.values()),os.path.abspath(ITEM_ID + ".step"))
    with open(ITEM_ID + ".built.json","w") as f:
        json.dump({"version":"FreeCAD " + ".".join(App.Version()[:3]),
                   "bodies":sum(len(b.Shape.Solids) for b in bodies.values()),
                   "volume_mm3":sum(b.Shape.Volume for b in bodies.values())},f)
except Exception as e:
    with open(ITEM_ID + ".error.txt","w") as f:
        f.write(str(e) + " @ " + step)
    traceback.print_exc()
finally:
    App.closeDocument(doc.Name)
'''
    return 'ITEM_ID = ' + repr(item['id']) + '\n' + source


def partial_history(spec):
    """Steps that cannot be a PartDesign feature on their own (a Part workbench offset feeds them)."""
    return any(c["command"] == "solid.split_body" or (c["command"] == "solid.shell" and not c["params"]["faces"])
               for c in spec["commands"])


def record(item):
    try:
        rec = dict(id=item["id"], macro=macro_for(item), unsupported=None, expected=item["expected"])
        if partial_history(scripts.script_for(item)):
            rec["history"] = "partial"
        return rec
    except Unsupported as why:
        return dict(id=item["id"], macro=None, unsupported=str(why), expected=item["expected"])


def write(path, chosen):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    n = ok = 0
    with open(path, "w", encoding="utf-8") as f:
        for item in chosen:
            rec = record(item)
            f.write(json.dumps(rec) + "\n")
            n += 1
            ok += rec["macro"] is not None
    print(f"wrote {n} items to {path}: {ok} macros, {n-ok} unsupported", file=sys.stderr)


def process(args, cwd, timeout):
    """Bound the whole process group, including children of AppImage launchers."""
    p = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise
    return p.returncode, out, err


def history_counts(data):
    """Use Dutchman's reported conversion mode, not an inferred mapped/total ratio."""
    if not isinstance(data, dict):
        return None
    h = data.get("history")
    if not isinstance(h, dict):
        return None
    return {"mapped": h["mapped"], "total": h["total"],
            "partial": data.get("mode") == "partial_history"}


def final_shape_design(source, destination):
    """Exclude the editable prefix marked history_hidden in Dutchman's .sc.

    Observed in Dutchman 0.2.10: partial_history places the editable prefix in
    a history_hidden component and the final geometry in public import features.
    Preserve those imports, blobs, placements and public assembly occurrences.
    Never select a body by its display name, order, size, or proximity to expected.
    """
    with zipfile.ZipFile(source) as zin:
        doc = json.loads(zin.read("document.json"))
        components = doc.get("components", [])
        hidden = {c["id"] for c in components if c.get("history_hidden") is True}
        if not hidden:
            raise ValueError("partial history has no history_hidden component")
        while True:
            descendants = {c["id"] for c in components if c.get("parent") in hidden}
            if descendants <= hidden:
                break
            hidden.update(descendants)
        public = [f for f in doc["features"] if f.get("component", 0) not in hidden]
        imports = [f for f in public if f.get("type") == "import" and not f.get("suppressed", False)]
        if not imports or len(imports) != len(public):
            raise ValueError("partial history public features are not exclusively final imports")
        if not all(f.get("step_blob") in zin.namelist() for f in imports):
            raise ValueError("final import has no embedded STEP blob")
        doc["features"] = imports
        doc["components"] = [c for c in components if c["id"] not in hidden]
        removed_occurrences = {o["id"] for o in doc.get("occurrences", []) if o.get("component") in hidden}
        doc["occurrences"] = [o for o in doc.get("occurrences", []) if o["id"] not in removed_occurrences]
        # Visibility references to the removed prefix do not belong to the measured copy.
        doc.pop("visibility", None)
        with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for entry in zin.infolist():
                if entry.filename == "document.json":
                    zout.writestr(entry.filename, json.dumps(doc))
                else:
                    zout.writestr(entry, zin.read(entry.filename))
    return [{"id": f["id"], "name": f.get("name", "")} for f in imports]


def measurement_detail(source, converted):
    return (f"source: {source['volume_mm3']:.12g} mm³, {source['bodies']} bodies; "
            f"converted: {converted['volume_mm3']:.12g} mm³, {converted['bodies']} bodies")


def compare(expected, measured):
    if measured.get("bodies") != expected.get("bodies"):
        return False
    want = expected.get("volume_mm3")
    return want is None or ("volume_mm3" in measured and volume_matches(measured["volume_mm3"], want))


def run_one(rec, args, versions, root):
    # An item owns its directory; success, refusal, exception and timeout all clean it.
    with tempfile.TemporaryDirectory(prefix=rec["id"] + "-", dir=root) as item_root:
        return build_one(rec, args, versions, item_root)


def build_one(rec, args, versions, root):
    result = dict(id=rec["id"], pipeline="freecad-dutchman", version="; ".join(versions.values()),
                  versions=dict(versions), build=versions["dutchman"], link="")
    if not rec["macro"]:
        return dict(result, outcome="skipped", signature=rec["unsupported"])
    work = Path(root) / rec["id"]
    work.mkdir()
    iid = rec["id"]
    macro = work / (iid + ".py")
    macro.write_text(rec["macro"], encoding="utf-8")
    stage = "FreeCAD build"
    try:
        code, out, err = process([args.freecad, str(macro)], work, args.timeout)
        built = work / (iid + ".built.json")
        if code or not built.exists() or not all((work / (iid + ext)).exists() for ext in (".FCStd", ".step")):
            error = work / (iid + ".error.txt")
            sig = error.read_text() if error.exists() else (scripts.first_error(err + out) or f"exit {code}") + " @ " + stage
            return dict(result, outcome="source-failed", signature=sig)
        source = json.loads(built.read_text())
        result["versions"]["freecad"] = source.pop("version")
        result["version"] = "; ".join(result["versions"].values())
        result["source_measured"] = source
        if not compare(rec["expected"], source):
            return dict(result, outcome="source-failed",
                        signature=f"source measured {source}; expected {rec['expected']} @ FreeCAD build")
        stage = "dutchman convert"
        code, out, err = process([args.dutchman, "convert", str(work / (iid + ".FCStd")),
                                  str(work / (iid + ".sc")), "--json"], work, args.timeout)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        result["history"] = history_counts(data)
        result["conversion"] = {k: v for k, v in data.items() if k not in ("names", "history")} if data else None
        if code:
            return failed(result, code, err + out, rec["expected"], stage)
        stage = "select final imported shape"
        if data is None or data.get("mode") not in ("history", "partial_history", "geometry"):
            return dict(result, outcome="crash", signature="missing or unknown Dutchman conversion mode @ " + stage)
        design = work / (iid + ".sc")
        if data["mode"] == "partial_history":
            design = work / (iid + "-final.sc")
            result["history"]["final_imports"] = final_shape_design(work / (iid + ".sc"), design)
        stage = "solidcraft-cli run"
        code, out, err = process([args.cli, "run", str(design), "--param-check", "strict"], work, args.timeout)
        if code:
            return failed(result, code, err + out, rec["expected"], stage)
        got = scripts.measured(out)
        if not got or got[0] is None or got[1] is None:
            return dict(result, outcome="crash", signature="built, but printed no summary @ " + stage)
        meas = got[2]
        if not compare(rec["expected"], meas):
            return dict(result, outcome="wrong-result", measured=meas,
                        detail=measurement_detail(source, meas),
                        signature=f"measured {meas}; expected {rec['expected']} @ result")
        return dict(result, outcome="correct", measured=meas,
                    detail="volume and body count" if "volume_mm3" in rec["expected"] else "body count only; geometry not inspected")
    except subprocess.TimeoutExpired:
        return dict(result, outcome="source-failed" if stage == "FreeCAD build" else "hang",
                    signature=f"no result within {args.timeout} s @ {stage}")
    except (ValueError, KeyError, zipfile.BadZipFile) as e:
        return dict(result, outcome="crash", signature=str(e) + " @ " + stage)
    except OSError as e:
        return dict(result, outcome="source-failed" if stage == "FreeCAD build" else "crash", signature=str(e) + " @ " + stage)


def failed(result, code, text, expected, stage):
    outcome = "crash" if code < 0 or "panick" in text.lower() else (
        "correct-refusal" if expected.get("refusal_ok") else "wrong-refusal")
    return dict(result, outcome=outcome, signature=(scripts.first_error(text) or f"exit {code}") + " @ " + stage)


def check_disk(root, minimum_gb):
    # Keep one GB of admission headroom above the requested floor for four builders.
    free = shutil.disk_usage(root).free / 1024**3
    if free < minimum_gb + 1:
        raise OSError(f"{root}: {free:.2f} GiB free; need {minimum_gb + 1:g} GiB "
                      f"to preserve {minimum_gb:g} GiB free; resume after freeing space")


@contextmanager
def result_log(path):
    """Lock one append-only batch log and repair only an interrupted final write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        f.seek(0)
        seen = set()
        while True:
            start = f.tell()
            line = f.readline()
            if not line:
                break
            try:
                rec = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                if not line.endswith(b"\n") and not f.read(1):
                    f.truncate(start)
                    break
                raise ValueError(f"{path}: malformed completed result line")
            if rec.get("pipeline") != "freecad-dutchman" or not rec.get("outcome"):
                raise ValueError(f"{path}: unexpected result record")
            if rec["id"] in seen:
                raise ValueError(f"{path}: duplicate completed ID {rec['id']}")
            seen.add(rec["id"])
            if not line.endswith(b"\n"):
                f.seek(0, os.SEEK_END)
                f.write(b"\n")
        f.seek(0, os.SEEK_END)
        yield f, seen


def run_batch(args, recs, path, versions):
    counts = {}
    root = Path(args.work_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    with result_log(path) as (f, finished):
        pending = [r for r in recs if r["id"] not in finished]
        if not pending:
            print(f"{path}: all {len(recs)} IDs already finished", file=sys.stderr)
            return
        check_disk(root, args.min_free_gb)
        with tempfile.TemporaryDirectory(prefix="run-", dir=root) as tmp, \
                ThreadPoolExecutor(max_workers=args.jobs) as pool:
            # Bounded submission prevents an entire corpus of item directories or
            # macros from waiting on disk. Completed IDs are not generated again.
            todo = iter(pending)
            active = {}
            def submit_next():
                item = next(todo, None)
                if item is None:
                    return
                check_disk(root, args.min_free_gb)
                rec = record(item) if "macro" not in item else item
                active[pool.submit(run_one, rec, args, versions, tmp)] = rec["id"]
            for _ in range(args.jobs):
                submit_next()
            while active:
                future = next(as_completed(active))
                res = future.result()
                del active[future]
                f.write((json.dumps(res) + "\n").encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
                counts[res["outcome"]] = counts.get(res["outcome"], 0) + 1
                print(res["id"], res["outcome"], file=sys.stderr, flush=True)
                submit_next()
    print(f"{path}: appended {sum(counts.values())} items, skipped {len(recs)-len(pending)} finished: {counts}",
          file=sys.stderr, flush=True)


def run(args):
    versions = {"freecad": scripts.cli_version(args.freecad) or "FreeCAD unknown",
                "dutchman": scripts.cli_version(args.dutchman) or "Dutchman unknown",
                "solidcraft": scripts.cli_version(args.cli) or "SolidCraft unknown"}
    if args.all_batches:
        corpus = list(scripts.items())
        root = Path(args.work_dir).expanduser()
        for batch in range(1, 101):
            chosen = [it for it in corpus if 100*(batch-1) < int(it["id"][1:]) <= 100*batch]
            run_batch(args, chosen, root / "results" / f"fc-batch-{batch:02d}.jsonl", versions)
    else:
        recs = [json.loads(l) for l in Path(args.run).read_text().splitlines() if l.strip()]
        run_batch(args, recs, Path(args.results or "fc-check.jsonl").expanduser(), versions)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--batch", type=int, choices=range(1,101), metavar="N")
    mode.add_argument("--run", metavar="FILE")
    mode.add_argument("--all-batches", action="store_true", help="generate pending IDs and resume batches 01–100")
    parser.add_argument("--freecad")
    parser.add_argument("--dutchman")
    parser.add_argument("--cli")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--results")
    parser.add_argument("--work-dir", default="~/xpswork/fc-corpus")
    parser.add_argument("--min-free-gb", type=float, default=20)
    args = parser.parse_args(argv)
    if args.jobs < 1 or args.timeout <= 0 or args.min_free_gb < 0:
        parser.error("--jobs and --timeout must be positive; --min-free-gb must be nonnegative")
    if args.run or args.all_batches:
        if args.all_batches and args.results:
            parser.error("--all-batches writes per-batch results under --work-dir/results")
        if not all((args.freecad,args.dutchman,args.cli)):
            parser.error("--run needs --freecad, --dutchman and --cli")
        for key in ("freecad","dutchman","cli"):
            value = os.path.expanduser(getattr(args,key))
            if os.path.sep in value: value = os.path.abspath(value)
            setattr(args,key,value)
        run(args)
    else:
        chosen = scripts.items()
        if args.batch:
            chosen = (it for it in chosen if 100*(args.batch-1) < int(it["id"][1:]) <= 100*args.batch)
        write(f"freecad/batch-{args.batch:02d}.jsonl" if args.batch else "freecad.jsonl", chosen)


if __name__ == "__main__":
    main()
