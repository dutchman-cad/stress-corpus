## FreeCAD macro generator: skipped 4,787 -> 1,011

`freecad.py` now maps the closed shell (hollow with no face removed), body split, face offset, path pattern and modeled thread, and fixes the edge lookup after an earlier blend and equal-distance chamfers. `tools/fc_stage.py` runs only the FreeCAD stage (macro build + volume/body check against `expected`) so the column can be re-measured without Dutchman or SolidCraft.

FreeCAD 1.1.4, all 10,000 items, FreeCAD stage only:

| | before | after |
|---|---|---|
| skipped (no mapping) | 4,787 | 1,011 |
| source-failed | 1,626 | 3,087 |
| built and matching `expected` | 3,587 | 5,902 |

One item built before and fails now (S9899, a PartDesign Thickness that is valid on some runs only; the code path is unchanged).

By group (items formerly skipped, or failing with "no Edge at"):

| group | now built | source-failed | still skipped |
|---|---|---|---|
| closed shell, no removed faces (2,513) | 1,356 | 1,052 | 105 |
| split body (488) | 354 | 134 | 0 |
| offset face (472) | 185 | 140 | 147 |
| path pattern (296) | 171 | 125 | 0 |
| modeled thread (259) | 216 | 43 | 0 |
| "no Edge at" (138) | 33 | 105 | 0 |

How each maps (documented FreeCAD API only; no FreeCAD source or third-party converter read):
- Closed shell: a `Part::Offset` of the tip (value -t, trying arc/intersection joins until one is valid) is the base of a tool body; a PartDesign Boolean cut hollows the body. Part step, so `"history": "partial"`.
- Split: each body subtracts the other half-space with a PartDesign SubtractiveBox; the second body's base is a `Part::Compound` of the first tip (`"history": "partial"`). Total volume matches `expected` (S0095).
- Offset face: Pad/Pocket with the face as profile, taper = the cone's half-angle (0 for prisms); matches the closed-form volume (S9211). Faces whose sides are spheres or tori stay skipped.
- Path pattern: one Pad/Pocket per station along the arc. Thread: an ISO 60 degree profile on a SubtractiveHelix.
- Edge lookup: when an earlier fillet/chamfer removed the pick point, the pick resolves to the outer wire of the planar face holding that point.

Still failing in FreeCAD (kernel or tolerance, not the generator): fillet/chamfer "command not done" (688), Thickness (226), Draft (306), inner offset of a sphere cap or of bodies with features narrower than the wall (about 1,050), tangent-edge chamfer after a fillet ("No edges specified"). The Dutchman and SolidCraft stages were not re-run.

Tests: `python3 -m unittest discover -s tests` (45 tests; with `FREECAD_CMD` set, the real FreeCAD history tests also pass, including the four new operations).
