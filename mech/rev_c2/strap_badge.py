"""strap_badge.py - strap badge: a square plate with the blue Backplane logo that clips onto the strap.

The owner wears the band with the case under the wrist, so the outside of the wrist shows only strap and
buckle. This badge slides onto the strap next to the buckle, for looks (videos); it does not carry load.

  clip    like a pod's strap clip, but around the strap the other way: the plate is on the outside of the
          strap and two ears reach under its edges on the skin side. Looser than a pod (0.5 mm more slot
          height, 1 mm more width) so it slides on easily. As long along the strap as a pod is wide.
  plate   square, rounded corners, chamfered top edge
  logo    raised 0.36 mm on the top face

Printed top face up (the visible side is the smooth top layer, not the bed texture): the ears stand on the
bed and the plate needs support under it. One filament: the print pauses when the logo starts so the spool
can be swapped to blue.

Run: unset DISPLAY WAYLAND_DISPLAY; QT_QPA_PLATFORM=offscreen timeout 300 /usr/bin/freecad mech/rev_c2/strap_badge.py
"""
import os, sys, math
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import FreeCAD, Part
import c2 as R
import params as P
from lid_mark import LOGO_OUTLINES

V = FreeCAD.Vector

CLIP_L = P.POD_SHELL_W          # 8.0 along the strap, like a pod
SLOT_W = P.STRAP_W + 1.0        # 23.0: looser than a pod (22.6)
SLOT_H = P.STRAP_T + 0.65       # 2.5: looser than a pod (2.15)
EAR_T = 1.2                     # ear under the strap (on the bed when printed)
EAR_IN = 2.6                    # how far each ear reaches under the strap edge
WALL_T = 1.4
PLATE = 27.0                    # square plate
PLATE_T = 1.66                  # puts the top of the plate on the 0.12 mm layer grid (z = 5.36)
PLATE_R = 2.5
TOP_CHAM = 0.5
LOGO_W = 16.0
LOGO_H = 0.36                   # three 0.12 mm layers
LAYER0, LAYER = 0.20, 0.12


def build_badge():
    """Print orientation: Z = 0 on the bed (the ears), plate on top. X across the strap, Y along it."""
    hw, hl = SLOT_W / 2 + WALL_T, CLIP_L / 2
    z_slot0, z_slot1 = EAR_T, EAR_T + SLOT_H
    z_top = z_slot1 + PLATE_T
    clip = R.box(-hw, hw, -hl, hl, 0.0, z_slot1 + 0.01)
    clip = clip.cut(R.box(-SLOT_W / 2, SLOT_W / 2, -hl - 1, hl + 1, z_slot0, z_slot1 + 1))       # the strap
    gap = SLOT_W / 2 - EAR_IN
    clip = clip.cut(R.box(-gap, gap, -hl - 1, hl + 1, -1, z_slot0 + 0.01))                       # opening between the ears
    for s in (1, -1):                                                                            # lead-in on the ear tips
        clip = clip.cut(R.prism_xz([(s * gap, -0.01), (s * (gap + 0.5), -0.01), (s * gap, 0.5)], -hl - 1, hl + 1))
    clip = R.fillet_edges(clip, 0.8, lambda e: e.BoundBox.YLength > CLIP_L - 1e-3 and abs(abs(e.BoundBox.Center.x) - hw) < 1e-3
                          and e.BoundBox.ZMax < 0.01)
    plate = R.rrect(PLATE, PLATE, PLATE_R, z_slot1, z_top)
    plate = R.chamfer_edges(plate, TOP_CHAM, lambda e: e.BoundBox.ZMin > z_top - 1e-6)
    badge = clip.fuse(plate).removeSplitter()
    return badge, z_top


def build_logo(z0):
    faces = [Part.Face(Part.makePolygon([V(x, -y, 0) for x, y in o] + [V(o[0][0], -o[0][1], 0)])) for o in LOGO_OUTLINES]
    logo = faces[0].extrude(V(0, 0, LOGO_H)).fuse([f.extrude(V(0, 0, LOGO_H)) for f in faces[1:]]).removeSplitter()
    s = LOGO_W / logo.BoundBox.XLength
    m = FreeCAD.Matrix()
    m.scale(s, s, 1.0)
    logo = logo.transformGeometry(m)
    bb = logo.BoundBox
    logo.translate(V(-bb.Center.x, -bb.Center.y, z0 - bb.ZMin))
    return logo


def logo_layer_z(z_top):
    """Top Z of the first logo layer: the pause goes in before this layer is printed."""
    n = math.floor((z_top - LAYER0) / LAYER + 1e-6)
    assert abs(LAYER0 + n * LAYER - z_top) < 1e-6, "plate top must sit on the layer grid"
    return round(z_top + LAYER, 2)


if not getattr(sys, 'neurband_lib', False):
    log = R.Log('strap_badge')
    badge, z_top = build_badge()
    logo = build_logo(z_top)
    R.check(badge, 'strap_badge', log)
    bb = badge.BoundBox
    log(f"  badge {bb.XLength:.1f} x {bb.YLength:.1f} x {z_top:.2f} mm (+{LOGO_H} logo); strap slot {SLOT_W:.1f} x {SLOT_H:.2f}, "
        f"ears reach {EAR_IN} mm under the strap edges; clip {CLIP_L} mm along the strap")
    log(f"  logo {logo.BoundBox.XLength:.1f} x {logo.BoundBox.YLength:.1f} mm; top of the plate at z = {z_top:.2f}, pause before the layer at z = {logo_layer_z(z_top):.2f}")
    R.save('strap_badge', [('strap_badge', badge, R.C_LID), ('logo', logo, R.C_INLAY)], log)
    R.finish(log)
