# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Clean-room FIA 2017 parametric 3D Formula 1 STL generator & legality checker.

Constructs a watertight, 6-solid half-car open-wheel Formula 1 CAD geometry
(`chassis`, `underbody`, `frontWing`, `rearWing`, `frontWheel`, `rearWheel`)
strictly from published aerodynamic regulations and analytical wing theory:
  - Dimensional envelopes & legality guardrails: 2017 FIA Formula One Technical
    Regulations (Art. 3.2 overall 2,000 mm max width, Art. 3.3 1,800 mm delta
    front wing & Y250 neutral central section, Art. 3.5.3 175 x 1,050 mm rear
    diffuser box, Art. 3.6 950 x 800 mm swept dual-element rear wing, Art. 3.7
    1,600 mm step-plane floor & reference plank, and Art. 12.4 wide 305/405 mm
    Ø660 mm tires).
  - Inverted multi-element wing profiles: analytical NACA 4-digit cambered
    airfoil equations (Abbott & von Doenhoff, Theory of Wing Sections, 1959).
  - Ground-effect Venturi, rake, and race-car aerodynamics setup: Katz, Race
    Car Aerodynamics (2nd ed., Bentley Publishers, 2006).

Also supports Bring-Your-Own-Model (BYOM) via `F1_CAD_STL_PATH` or `cad_stl_path`
for evaluating custom user-supplied 6-solid watertight F1 ASCII STL geometries.
"""

from __future__ import annotations

from collections.abc import Mapping
import io
import math
import pathlib
from typing import Any

import numpy as np

REQUIRED_PARAMETERS: tuple[str, ...] = (
    "front_ride_height_mm",
    "rear_ride_height_mm",
    "diffuser_angle_deg",
    "diffuser_strake_height_mm",
    "fw_flap_angle_deg",
    "fw_outwash_toe_deg",
    "rw_aoa_deg",
    "sidepod_undercut_ratio",
)

EXPECTED_SOLIDS: tuple[str, ...] = (
    "chassis",
    "underbody",
    "frontWing",
    "rearWing",
    "frontWheel",
    "rearWheel",
)

# Published FIA 2017 open-wheel F1 regulation geometry constants (SI meters)
WHEELBASE_M = 3.500
TIRE_RADIUS_M = 0.330
FRONT_TIRE_Y_IN = 0.645
FRONT_TIRE_Y_OUT = 0.950   # 305 mm wide front tire (FIA 2017)
REAR_TIRE_Y_IN = 0.595
REAR_TIRE_Y_OUT = 1.000    # 405 mm wide rear tire (2,000 mm overall max width)
FRONT_WING_HALF_SPAN_M = 0.900  # 1,800 mm front wing width (Art. 3.3.1)
FLOOR_HALF_WIDTH_M = 0.800      # 1,600 mm floor width (Art. 3.7.1)
DIFFUSER_HALF_WIDTH_M = 0.525   # 1,050 mm rear diffuser box (Art. 3.5.3)
DIFFUSER_X_START_M = 3.250
DIFFUSER_X_END_M = 3.775        # 525 mm diffuser expansion length
REAR_WING_HALF_SPAN_M = 0.475   # 950 mm rear wing width (Art. 3.6)


# ---------------------------------------------------------------------------
# Watertight Analytical Mesh Primitives (Pure NumPy, Outward-Normal Manifold)
# ---------------------------------------------------------------------------


def _ensure_outward_winding(
    verts: np.ndarray, tris: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
  """Ensures closed triangle mesh has positive enclosed signed volume."""
  tv = verts[tris]
  vol6 = float(np.sum(np.einsum("ij,ij->i", np.cross(tv[:, 0], tv[:, 1]), tv[:, 2])))
  if vol6 < 0.0:
    tris = tris[:, [0, 2, 1]].copy()
  return verts.astype(np.float32), tris.astype(np.int32)


def _build_lofted_solid(rings: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
  """Stitches M closed (K, 3) cross-section rings into a watertight mesh."""
  m_rings = len(rings)
  k_pts = rings[0].shape[0]
  verts_list = [r.astype(np.float64) for r in rings]
  c_start = rings[0].mean(axis=0, keepdims=True)
  c_end = rings[-1].mean(axis=0, keepdims=True)
  verts = np.vstack(verts_list + [c_start, c_end])
  idx_start_c = m_rings * k_pts
  idx_end_c = idx_start_c + 1

  tris: list[tuple[int, int, int]] = []
  # Side quads between consecutive rings
  for i in range(m_rings - 1):
    off0 = i * k_pts
    off1 = (i + 1) * k_pts
    for j in range(k_pts):
      jn = (j + 1) % k_pts
      a, b = off0 + j, off0 + jn
      c, d = off1 + jn, off1 + j
      tris.append((a, b, c))
      tris.append((a, c, d))

  # Start cap (ring 0)
  for j in range(k_pts):
    jn = (j + 1) % k_pts
    tris.append((idx_start_c, jn, j))

  # End cap (ring M-1)
  off_last = (m_rings - 1) * k_pts
  for j in range(k_pts):
    jn = (j + 1) % k_pts
    tris.append((idx_end_c, off_last + j, off_last + jn))

  return _ensure_outward_winding(verts, np.array(tris, dtype=np.int32))


def _build_box_solid(
    x0: float, x1: float, y0: float, y1: float, z0: float, z1: float
) -> tuple[np.ndarray, np.ndarray]:
  """Creates a closed outward-oriented rectangular prism."""
  r0 = np.array([[x0, y0, z0], [x0, y1, z0], [x0, y1, z1], [x0, y0, z1]])
  r1 = np.array([[x1, y0, z0], [x1, y1, z0], [x1, y1, z1], [x1, y0, z1]])
  return _build_lofted_solid([r0, r1])


def _naca_4digit_closed_loop(
    m_camber: float,
    p_pos: float,
    thickness: float,
    chord: float,
    n_half: int = 12,
    inverted: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
  """Returns closed (2*n_half, 2) NACA 4-digit airfoil loop in local (x, z).

  Uses the classical analytical NACA 4-digit thickness and camber equations
  (Abbott & von Doenhoff, 1959) with a closed trailing edge (-0.1036*x^4)
  and cosine spacing for crisp leading-edge curvature.

  Args:
    m_camber: Maximum camber as a fraction of chord.
    p_pos: Chordwise location of maximum camber (0 < p_pos < 1).
    thickness: Maximum airfoil thickness as a fraction of chord.
    chord: Airfoil chord length in meters.
    n_half: Number of cosine-spaced points per upper/lower surface.
    inverted: If True, invert camber for negative lift (downforce).

  Returns:
    Tuple `(x_loop, z_loop)` of closed perimeter coordinates in meters.
  """
  beta = np.linspace(0.0, math.pi, n_half + 1)
  xc = 0.5 * (1.0 - np.cos(beta))  # 0 (LE) -> 1 (TE)
  yt = 5.0 * thickness * (
      0.2969 * np.sqrt(np.maximum(xc, 0.0))
      - 0.1260 * xc
      - 0.3516 * xc**2
      + 0.2843 * xc**3
      - 0.1036 * xc**4
  )
  # Ensure finite non-zero thickness at trailing edge to guarantee watertight loft
  yt = np.maximum(yt, 0.004 * (1.0 - 0.5 * xc))

  yc = np.zeros_like(xc)
  dyc = np.zeros_like(xc)
  if m_camber > 1e-6 and 0.05 < p_pos < 0.95:
    front = xc < p_pos
    back = ~front
    yc[front] = (m_camber / p_pos**2) * (2.0 * p_pos * xc[front] - xc[front] ** 2)
    dyc[front] = (2.0 * m_camber / p_pos**2) * (p_pos - xc[front])
    yc[back] = (m_camber / (1.0 - p_pos) ** 2) * (
        (1.0 - 2.0 * p_pos) + 2.0 * p_pos * xc[back] - xc[back] ** 2
    )
    dyc[back] = (2.0 * m_camber / (1.0 - p_pos) ** 2) * (p_pos - xc[back])

  theta = np.arctan(dyc)
  xu = xc - yt * np.sin(theta)
  zu = yc + yt * np.cos(theta)
  xl = xc + yt * np.sin(theta)
  zl = yc - yt * np.cos(theta)

  if inverted:
    zu = -zu
    zl = -zl

  # Closed counter-clockwise loop: TE -> upper -> LE -> lower -> TE (no duplicates)
  x_loop = np.concatenate([xu[::-1], xl[1:-1]]) * chord
  z_loop = np.concatenate([zu[::-1], zl[1:-1]]) * chord
  return x_loop, z_loop


def _rotate_xz(
    x: np.ndarray, z: np.ndarray, angle_deg: float, piv_x: float = 0.0, piv_z: float = 0.0
) -> tuple[np.ndarray, np.ndarray]:
  """Rotates 2D (x, z) coordinates nose-down (positive downforce incidence)."""
  rad = math.radians(angle_deg)
  ca, sa = math.cos(rad), math.sin(rad)
  dx = x - piv_x
  dz = z - piv_z
  # Positive angle_deg raises trailing edge (+x -> +z) for inverted downforce wing
  return piv_x + dx * ca - dz * sa, piv_z + dx * sa + dz * ca


def _build_tube_solid(
    p0: np.ndarray, p1: np.ndarray, rx: float, rz: float, n_seg: int = 8
) -> tuple[np.ndarray, np.ndarray]:
  """Builds a streamlined airfoil-elliptic strut between 3D points p0 and p1."""
  axis = p1 - p0
  length = float(np.linalg.norm(axis))
  if length < 1e-6:
    return _build_box_solid(
        float(p0[0]), float(p0[0]) + 0.01,
        float(p0[1]), float(p0[1]) + 0.01,
        float(p0[2]), float(p0[2]) + 0.01,
    )
  u_vec = axis / length
  ref = np.array([1.0, 0.0, 0.0]) if abs(u_vec[0]) < 0.85 else np.array([0.0, 0.0, 1.0])
  e1 = np.cross(u_vec, ref)
  e1 /= np.linalg.norm(e1)
  e2 = np.cross(u_vec, e1)
  e2 /= np.linalg.norm(e2)

  angles = np.linspace(0.0, 2.0 * math.pi, n_seg, endpoint=False)
  ring_local = (
      (rx * np.cos(angles))[:, None] * e1[None, :]
      + (rz * np.sin(angles))[:, None] * e2[None, :]
  )
  return _build_lofted_solid([p0[None, :] + ring_local, p1[None, :] + ring_local])


def _sprung_transform(
    verts: np.ndarray, front_rh_m: float, rear_rh_m: float
) -> np.ndarray:
  """Applies FIA sprung chassis ride-height and Venturi pitch-rake transform."""
  theta = math.atan2(rear_rh_m - front_rh_m, WHEELBASE_M)
  ct, st = math.cos(theta), math.sin(theta)
  out = verts.astype(np.float64, copy=True)
  dx = out[:, 0]
  dz = out[:, 2]
  out[:, 0] = dx * ct - dz * st
  out[:, 2] = front_rh_m + dx * st + dz * ct
  return out.astype(np.float32)


def _suspension_blend_transform(
    verts: np.ndarray,
    y_in: float,
    y_out: float,
    front_rh_m: float,
    rear_rh_m: float,
) -> np.ndarray:
  """Blends suspension arm vertices smoothly from sprung chassis to unsprung hub."""
  sv = _sprung_transform(verts, front_rh_m, rear_rh_m)
  uv = verts.astype(np.float32, copy=True)
  w = np.clip((np.abs(verts[:, 1]) - y_in) / max(y_out - y_in, 1e-4), 0.0, 1.0)[:, None]
  return ((1.0 - w) * sv + w * uv).astype(np.float32)


# ---------------------------------------------------------------------------
# FIA 2017 Legality Guardrails
# ---------------------------------------------------------------------------


def compute_fia_legality_metrics(
    params: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> dict[str, Any]:
  """Validates candidate parameters against bounds and FIA 2017 regulations."""
  if not isinstance(params, Mapping):
    return {"valid": False, "reason": "Candidate parameters must be a dict."}

  bounds = spec["design_bounds"]
  clean: dict[str, float] = {}
  for key in REQUIRED_PARAMETERS:
    if key not in params:
      return {"valid": False, "reason": f"Missing required parameter '{key}'."}
    try:
      val = float(params[key])
    except (TypeError, ValueError):
      return {"valid": False, "reason": f"Non-numeric parameter '{key}'."}
    if not math.isfinite(val):
      return {"valid": False, "reason": f"Non-finite parameter '{key}'={val}."}
    lo, hi = float(bounds[key][0]), float(bounds[key][1])
    if val < lo - 1e-6 or val > hi + 1e-6:
      return {
          "valid": False,
          "reason": f"Parameter '{key}'={val:.4f} outside bounds [{lo}, {hi}].",
      }
    clean[key] = val

  rules = spec["fia_2017_guardrails"]
  h_f = clean["front_ride_height_mm"]
  h_r = clean["rear_ride_height_mm"]
  diff_deg = clean["diffuser_angle_deg"]
  strake_h = clean["diffuser_strake_height_mm"]
  undercut = clean["sidepod_undercut_ratio"]

  eps = 1e-5
  # 1. Dynamic plank bottoming & positive Venturi rake check
  min_hf = float(rules["min_front_plank_clearance_mm"])
  if h_f < min_hf - eps:
    return {
        "valid": False,
        "reason": (
            f"Plank bottoming violation: front_ride_height_mm={h_f:.2f} mm < "
            f"{min_hf:.1f} mm dynamic FIA titanium skid-block clearance."
        ),
    }

  min_rake_delta = float(rules["min_positive_rake_delta_mm"])
  if h_r < h_f + min_rake_delta - eps:
    return {
        "valid": False,
        "reason": (
            f"Negative/flat rake hazard: rear_ride_height_mm={h_r:.2f} mm must "
            f"exceed front_ride_height_mm={h_f:.2f} mm by >= {min_rake_delta:.1f} mm."
        ),
    }

  # 2. FIA 2017 Art. 3.5.3 Rear Diffuser 175 mm Box Height Limit
  diff_len = float(rules["diffuser_expansion_length_mm"])
  step_off = float(rules["diffuser_step_offset_mm"])
  max_diff_box = float(rules["max_diffuser_box_height_mm"])
  diffuser_box_height_mm = step_off + diff_len * math.tan(math.radians(diff_deg))
  if diffuser_box_height_mm > max_diff_box + eps:
    return {
        "valid": False,
        "reason": (
            f"FIA Art. 3.5.3 diffuser box violation: diffuser_box_height_mm="
            f"{diffuser_box_height_mm:.2f} mm > {max_diff_box:.1f} mm "
            f"(diffuser_angle_deg={diff_deg:.2f} deg)."
        ),
    }

  # 3. Diffuser longitudinal strake ground-scrape clearance
  min_strake_clear = float(rules["min_strake_ground_clearance_mm"])
  z_ref_at_kick_mm = h_f + (DIFFUSER_X_START_M / WHEELBASE_M) * (h_r - h_f)
  strake_clearance_mm = z_ref_at_kick_mm + 10.0 - strake_h
  if strake_clearance_mm < min_strake_clear - eps:
    return {
        "valid": False,
        "reason": (
            f"Diffuser strake ground-strike violation: clearance="
            f"{strake_clearance_mm:.2f} mm < {min_strake_clear:.1f} mm."
        ),
    }

  # 4. V6 Turbo-Hybrid + ERS Sidepod Radiator Cooling Duct Area
  min_rad_area = float(rules["min_sidepod_radiator_inlet_area_m2"])
  radiator_area_m2 = 0.145 * (1.0 - 0.82 * undercut)
  if radiator_area_m2 < min_rad_area - eps:
    return {
        "valid": False,
        "reason": (
            f"Power-unit thermal starvation: radiator_inlet_area_m2="
            f"{radiator_area_m2:.4f} m^2 < {min_rad_area:.4f} m^2 "
            f"(sidepod_undercut_ratio={undercut:.3f})."
        ),
    }

  rake_angle_deg = math.degrees(math.atan2(h_r - h_f, WHEELBASE_M * 1000.0))
  return {
      "valid": True,
      "reason": "OK",
      "clean_parameters": clean,
      "rake_angle_deg": round(rake_angle_deg, 4),
      "diffuser_box_height_mm": round(diffuser_box_height_mm, 3),
      "strake_clearance_mm": round(strake_clearance_mm, 3),
      "radiator_inlet_area_m2": round(radiator_area_m2, 5),
  }


# ---------------------------------------------------------------------------
# Component Builders (Each Component is a Closed Watertight Sub-Mesh)
# ---------------------------------------------------------------------------


def _build_monocoque_fuselage() -> tuple[np.ndarray, np.ndarray]:
  """Builds the centerline nose cone, monocoque, airbox & 2017 shark-fin."""
  # Each station: (x_m, half_width_y, z_bottom, z_top, super_p)
  # Crafted for an authentic 2017 low-nose, teardrop airbox, shark-fin profile.
  stations = [
      (-0.94, 0.055, 0.148, 0.188, 2.2),  # FIA front nose tip
      (-0.80, 0.100, 0.142, 0.232, 2.4),  # Nose cone forward
      (-0.52, 0.148, 0.152, 0.320, 2.6),  # Mid nose bulkhead
      (-0.20, 0.192, 0.160, 0.425, 2.8),  # Pre-axle nose taper
      (0.00, 0.220, 0.162, 0.495, 2.8),  # Front axle bulkhead (A-A)
      (0.42, 0.268, 0.078, 0.575, 3.0),  # Front survival cell / footwell
      (0.88, 0.295, 0.050, 0.600, 3.2),  # Cockpit leading coaming
      (1.25, 0.302, 0.045, 0.565, 3.0),  # Cockpit mid (recessed shoulder)
      (1.62, 0.290, 0.045, 0.640, 2.8),  # Headrest surround rise
      (1.84, 0.255, 0.048, 0.925, 2.4),  # Overhead roll-hoop airbox intake
      (2.08, 0.232, 0.052, 0.895, 2.3),  # Airbox shoulder transition
      (2.42, 0.192, 0.056, 0.835, 2.2),  # Engine cover + dorsal shark fin
      (2.82, 0.145, 0.068, 0.775, 2.1),  # Rear engine cover taper
      (3.18, 0.102, 0.105, 0.720, 2.0),  # Gearbox casing + shark fin rear
      (3.36, 0.082, 0.140, 0.420, 2.0),  # Shark-fin trailing cutoff
      (3.54, 0.058, 0.180, 0.310, 2.0),  # Rear impact structure / tail cone
  ]
  k_pts = 28
  phi = np.linspace(-0.5 * math.pi, 0.5 * math.pi, k_pts)
  rings: list[np.ndarray] = []
  for x_s, wy, zb, zt, sp in stations:
    zc = 0.5 * (zb + zt)
    hz = 0.5 * (zt - zb)
    cp = np.cos(phi)
    sp_sin = np.sin(phi)
    y_ring = wy * (np.maximum(cp, 0.0) ** (2.0 / sp))
    y_ring[0] = 0.0
    y_ring[-1] = 0.0
    z_ring = zc + hz * np.sign(sp_sin) * (np.abs(sp_sin) ** (2.0 / sp))

    # Taper upper airbox roll hoop smoothly into a narrow overhead intake
    if 1.75 <= x_s <= 2.12:
      hi = z_ring > 0.62
      u_hi = np.clip((z_ring[hi] - 0.62) / max(zt - 0.62, 0.05), 0.0, 1.0)
      y_ring[hi] *= 0.48 + 0.52 * (1.0 - u_hi) ** 1.2
      y_ring[-1] = 0.0
    # Sculpt crisp thin 2017 shark-fin blade above the engine cover spine
    elif 2.12 < x_s <= 3.30:
      z_spine = 0.54 - 0.18 * ((x_s - 2.12) / 1.18)
      fin_mask = z_ring > z_spine
      u_fin = np.clip((z_ring[fin_mask] - z_spine) / max(zt - z_spine, 0.05), 0.0, 1.0)
      y_ring[fin_mask] = np.minimum(
          y_ring[fin_mask], 0.012 + wy * ((1.0 - u_fin) ** 2.6)
      )
      y_ring[-1] = 0.0
    ring = np.column_stack([np.full(k_pts, x_s), y_ring, z_ring])
    rings.append(ring)
  return _build_lofted_solid(rings)


def _build_sidepod_and_undercut(undercut_ratio: float) -> tuple[np.ndarray, np.ndarray]:
  """Builds sculpted right-hand V6 sidepod with parametric Coke-bottle undercut."""
  uc_eff = float(np.clip(undercut_ratio, 0.05, 0.60))
  stations = [
      (1.06, 0.255, 0.665, 0.165, 0.530, 0.40),
      (1.18, 0.245, 0.705, 0.105, 0.555, 0.75),
      (1.38, 0.238, 0.720, 0.072, 0.552, 0.95),
      (1.65, 0.230, 0.710, 0.064, 0.530, 1.00),
      (1.95, 0.205, 0.660, 0.060, 0.488, 1.00),
      (2.28, 0.165, 0.560, 0.060, 0.425, 0.90),
      (2.62, 0.122, 0.425, 0.062, 0.348, 0.75),
      (2.92, 0.088, 0.285, 0.072, 0.280, 0.50),
      (3.16, 0.065, 0.175, 0.095, 0.228, 0.25),
      (3.32, 0.055, 0.105, 0.125, 0.195, 0.10),
  ]
  k_pts = 28
  ang = np.linspace(0.0, 2.0 * math.pi, k_pts, endpoint=False)
  rings: list[np.ndarray] = []
  for x_s, y_in, y_out_b, zb, zt, uw in stations:
    y_out = y_out_b * (1.0 - 0.18 * (uc_eff - 0.15) * uw)
    yc = 0.5 * (y_in + y_out)
    hy = max(0.025, 0.5 * (y_out - y_in))
    zc = 0.5 * (zb + zt)
    hz = max(0.025, 0.5 * (zt - zb))

    ca = np.cos(ang)
    sa = np.sin(ang)
    yr = yc + hy * np.sign(ca) * (np.abs(ca) ** 0.68)
    zr = zc + hz * np.sign(sa) * (np.abs(sa) ** 0.68)

    # Parametric lower-outer undercut recess (ca > 0, sa < 0)
    lower_outer = np.maximum(0.0, ca) * np.maximum(0.0, -sa)
    yr -= (0.24 * uc_eff * uw) * hy * lower_outer
    zr += (0.14 * uc_eff * uw) * hz * lower_outer

    rings.append(np.column_stack([np.full(k_pts, x_s), yr, zr]))
  return _build_lofted_solid(rings)


def _build_driver_helmet_and_visor() -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds sculpted driver helmet shell and tinted visor inside cockpit."""
  cx, cz = 1.46, 0.645
  r_x, r_y, r_z = 0.135, 0.115, 0.125
  n_lat = 10
  n_lon = 14
  rings: list[np.ndarray] = []
  for i in range(1, n_lat):
    lat = -0.45 * math.pi + 0.90 * math.pi * (i / n_lat)
    cl, sl = math.cos(lat), math.sin(lat)
    lon = np.linspace(-0.5 * math.pi, 0.5 * math.pi, n_lon)
    xs = cx + r_x * cl * np.sin(lon)
    ys = np.maximum(0.0, r_y * cl * np.cos(lon))
    ys[0] = 0.0
    ys[-1] = 0.0
    zs = cz + r_z * sl
    rings.append(np.column_stack([xs, ys, np.full(n_lon, zs)]))
  hv, ht = _build_lofted_solid(rings)

  # Tinted visor band across front-upper hemisphere
  vr0 = np.array([
      [cx - 0.138, 0.000, cz + 0.005],
      [cx - 0.105, 0.092, cz + 0.005],
      [cx - 0.095, 0.098, cz + 0.055],
      [cx - 0.128, 0.000, cz + 0.055],
  ])
  vr1 = np.array([
      [cx - 0.115, 0.000, cz + 0.008],
      [cx - 0.088, 0.080, cz + 0.008],
      [cx - 0.080, 0.085, cz + 0.052],
      [cx - 0.108, 0.000, cz + 0.052],
  ])
  vv, vt = _build_lofted_solid([vr0, vr1])
  return [
      ("chassis", 0, hv, ht),
      ("chassis", 5, vv, vt),
  ]


def _build_front_wing_parts(
    fw_flap_deg: float, fw_outwash_toe_deg: float
) -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds 2017 FIA delta multi-element front wing, cascade flap & endplate."""
  parts: list[tuple[str, int, np.ndarray, np.ndarray]] = []
  # 1. Delta-swept mainplane (Y = 0.00 .. 0.89 m, 12.5 deg FIA 2017 arrow sweep)
  y_stations = np.linspace(0.0, FRONT_WING_HALF_SPAN_M - 0.012, 13)
  main_rings: list[np.ndarray] = []
  for y_s in y_stations:
    # Neutral Y250 central section transitions smoothly to cambered outer wing
    out_w = float(np.clip((y_s - 0.20) / 0.10, 0.0, 1.0))
    chord = 0.31 + 0.04 * out_w
    camber = 0.015 + 0.045 * out_w
    aoa = 3.5 + 4.5 * out_w
    x_le = -1.04 + 0.22 * y_s
    z_le = 0.058 + 0.018 * (1.0 - out_w)
    xl, zl = _naca_4digit_closed_loop(camber, 0.42, 0.12, chord, n_half=10, inverted=True)
    xr, zr = _rotate_xz(xl, zl, aoa)
    main_rings.append(np.column_stack([x_le + xr, np.full_like(xr, y_s), z_le + zr]))
  mv, mt = _build_lofted_solid(main_rings)
  parts.append(("frontWing", 0, mv, mt))

  # 2. Slotted upper cascade flap (Y = 0.22 .. 0.885 m) governed by fw_flap_angle_deg
  y_flap = np.linspace(0.22, FRONT_WING_HALF_SPAN_M - 0.014, 10)
  flap_rings: list[np.ndarray] = []
  for y_s in y_flap:
    u_span = (y_s - 0.22) / (FRONT_WING_HALF_SPAN_M - 0.234)
    chord = 0.24 * (1.0 - 0.12 * u_span)
    x_le = -0.82 + 0.22 * y_s
    z_le = 0.095 + 0.020 * math.sin(math.pi * u_span)
    xl, zl = _naca_4digit_closed_loop(0.06, 0.40, 0.11, chord, n_half=9, inverted=True)
    # Taper incidence slightly near tip for realistic 2017 outwash vortex shedding
    local_flap_deg = fw_flap_deg * (1.0 - 0.14 * u_span)
    xr, zr = _rotate_xz(xl, zl, local_flap_deg)
    flap_rings.append(np.column_stack([x_le + xr, np.full_like(xr, y_s), z_le + zr]))
  fv, ft = _build_lofted_solid(flap_rings)
  parts.append(("frontWing", 0, fv, ft))

  # 3. Outer secondary cascade winglet (Y = 0.54 .. 0.86 m)
  y_cas = np.linspace(0.54, 0.86, 5)
  cas_rings: list[np.ndarray] = []
  for y_s in y_cas:
    x_le = -0.68 + 0.22 * y_s
    z_le = 0.165 + 0.002 * fw_flap_deg
    xl, zl = _naca_4digit_closed_loop(0.05, 0.40, 0.12, 0.13, n_half=7, inverted=True)
    xr, zr = _rotate_xz(xl, zl, min(32.0, fw_flap_deg + 4.0))
    cas_rings.append(np.column_stack([x_le + xr, np.full_like(xr, y_s), z_le + zr]))
  cv, ct = _build_lofted_solid(cas_rings)
  parts.append(("frontWing", 0, cv, ct))

  # 4. Outwash-toed endplate & footplate at Y ~ 0.89 m rotated by fw_outwash_toe_deg
  toe_rad = math.radians(fw_outwash_toe_deg)
  x_ep_le = -0.86
  x_ep_te = -0.36
  y_ep_in = FRONT_WING_HALF_SPAN_M - 0.018
  ep_thick = 0.018
  x_ep_s = np.linspace(x_ep_le, x_ep_te, 5)
  ep_rings: list[np.ndarray] = []
  for x_s in x_ep_s:
    u_x = (x_s - x_ep_le) / (x_ep_te - x_ep_le)
    # Outward yaw deflection proportional to fw_outwash_toe_deg
    dy_out = (x_s - x_ep_le) * math.sin(toe_rad)
    y0 = y_ep_in + dy_out
    y1 = y0 + ep_thick
    z0 = 0.042
    z1 = 0.165 + 0.115 * (u_x ** 0.85)
    ep_rings.append(np.array([
        [x_s, y0, z0],
        [x_s, y1, z0],
        [x_s, y1, z1],
        [x_s, y0, z1],
    ]))
  ev, et = _build_lofted_solid(ep_rings)
  parts.append(("frontWing", 0, ev, et))

  # Nose mounting pylons connecting front wing Y250 section cleanly to nose underside
  pv, pt = _build_box_solid(-0.88, -0.60, 0.055, 0.078, 0.068, 0.175)
  parts.append(("chassis", 4, pv, pt))
  return parts


def _build_underbody_and_diffuser(
    diffuser_angle_deg: float, strake_height_mm: float
) -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds FIA reference plank, 1,600 mm step floor, Art. 3.5.3 diffuser & strakes."""
  parts: list[tuple[str, int, np.ndarray, np.ndarray]] = []

  # 1. Central FIA reference-plane skid plank & T-tray splitter (Y = 0 .. 0.15 m)
  plank_v, plank_t = _build_box_solid(0.36, DIFFUSER_X_START_M + 0.04, 0.0, 0.150, 0.000, 0.028)
  parts.append(("underbody", 0, plank_v, plank_t))

  # 2. FIA step-plane Venturi floor (Y = 0.145 .. 0.800 m, tapered ahead of rear tire)
  floor_stations = [
      (0.68, 0.140, 0.560, 0.020, 0.058),
      (0.95, 0.140, FLOOR_HALF_WIDTH_M, 0.020, 0.056),
      (1.85, 0.140, FLOOR_HALF_WIDTH_M, 0.020, 0.056),
      (2.75, 0.140, FLOOR_HALF_WIDTH_M, 0.020, 0.056),
      (3.02, 0.140, 0.610, 0.020, 0.056),   # Rear tire cutout clearance
      (DIFFUSER_X_START_M + 0.01, 0.140, DIFFUSER_HALF_WIDTH_M, 0.020, 0.056),
  ]
  fl_rings: list[np.ndarray] = []
  for x_s, y0, y1, z0, z1 in floor_stations:
    fl_rings.append(np.array([
        [x_s, y0, z0],
        [x_s, y1, z0],
        [x_s, y1, z1],
        [x_s, y0, z1],
    ]))
  fv, ft = _build_lofted_solid(fl_rings)
  parts.append(("underbody", 0, fv, ft))

  # 3. FIA Art. 3.5.3 Rear Diffuser Tunnel (X = 3.250 .. 3.775 m, Y = 0 .. 0.525 m)
  diff_rad = math.radians(diffuser_angle_deg)
  z_exit_roof = 0.020 + (DIFFUSER_X_END_M - DIFFUSER_X_START_M) * math.tan(diff_rad)
  x_diff = np.linspace(DIFFUSER_X_START_M, DIFFUSER_X_END_M, 8)
  diff_rings: list[np.ndarray] = []
  for x_s in x_diff:
    u = (x_s - DIFFUSER_X_START_M) / (DIFFUSER_X_END_M - DIFFUSER_X_START_M)
    # Smooth kick-line fillet transitioning into linear expansion roof
    z_bot = 0.020 + (z_exit_roof - 0.020) * (u ** 1.08)
    z_top = z_bot + 0.036
    diff_rings.append(np.array([
        [x_s, 0.0, z_bot],
        [x_s, DIFFUSER_HALF_WIDTH_M, z_bot],
        [x_s, DIFFUSER_HALF_WIDTH_M, z_top],
        [x_s, 0.0, z_top],
    ]))
  dv, dt = _build_lofted_solid(diff_rings)
  parts.append(("underbody", 0, dv, dt))

  # Diffuser outer vertical sidewall sealing tunnel edge (Y = 0.507 .. 0.525 m)
  sw_rings: list[np.ndarray] = []
  for x_s in (DIFFUSER_X_START_M, DIFFUSER_X_END_M):
    u = (x_s - DIFFUSER_X_START_M) / (DIFFUSER_X_END_M - DIFFUSER_X_START_M)
    z_top = 0.056 + (z_exit_roof - 0.020) * u
    z_bot = 0.012
    sw_rings.append(np.array([
        [x_s, DIFFUSER_HALF_WIDTH_M - 0.018, z_bot],
        [x_s, DIFFUSER_HALF_WIDTH_M, z_bot],
        [x_s, DIFFUSER_HALF_WIDTH_M, z_top],
        [x_s, DIFFUSER_HALF_WIDTH_M - 0.018, z_top],
    ]))
  swv, swt = _build_lofted_solid(sw_rings)
  parts.append(("underbody", 0, swv, swt))

  # 4. Three longitudinal vortex-sealing diffuser strakes scaled by strake_height_mm
  strk_m = strake_height_mm * 1e-3
  for y_strake in (0.175, 0.340, 0.490):
    st_rings: list[np.ndarray] = []
    for x_s in np.linspace(DIFFUSER_X_START_M - 0.02, DIFFUSER_X_END_M - 0.01, 5):
      u = max(0.0, (x_s - DIFFUSER_X_START_M) / (DIFFUSER_X_END_M - DIFFUSER_X_START_M))
      z_roof = 0.024 + (z_exit_roof - 0.020) * (u ** 1.08)
      z_tip = max(0.010 - strk_m, z_roof - strk_m * (0.45 + 0.55 * u))
      z_top_s = max(z_roof + 0.012, z_tip + 0.018)
      st_rings.append(np.array([
          [x_s, y_strake - 0.008, z_tip],
          [x_s, y_strake + 0.008, z_tip],
          [x_s, y_strake + 0.008, z_top_s],
          [x_s, y_strake - 0.008, z_top_s],
      ]))
    sv, st = _build_lofted_solid(st_rings)
    parts.append(("underbody", 0, sv, st))

  return parts


def _build_rear_wing_parts(
    rw_aoa_deg: float,
) -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds FIA 2017 950 mm swept dual-element rear wing, DRS flap & endplates."""
  parts: list[tuple[str, int, np.ndarray, np.ndarray]] = []
  y_span = np.linspace(0.0, REAR_WING_HALF_SPAN_M - 0.014, 9)

  # 1. Lower mainplane (inverted NACA 6414) pitched with 0.45 * (rw_aoa - 22)
  main_aoa = 10.0 + 0.45 * (rw_aoa_deg - 22.0)
  main_rings: list[np.ndarray] = []
  for y_s in y_span:
    # Subtle 2017 spoon-wing center dip for diffuser-coupled upwash extraction
    spoon_dz = -0.022 * math.cos(0.5 * math.pi * y_s / REAR_WING_HALF_SPAN_M) ** 2
    xl, zl = _naca_4digit_closed_loop(0.065, 0.42, 0.13, 0.34, n_half=10, inverted=True)
    xr, zr = _rotate_xz(xl, zl, main_aoa, piv_x=0.12, piv_z=0.0)
    main_rings.append(
        np.column_stack([3.48 + xr, np.full_like(xr, y_s), 0.615 + spoon_dz + zr])
    )
  mv, mt = _build_lofted_solid(main_rings)
  parts.append(("rearWing", 0, mv, mt))

  # 2. Slotted upper DRS flap (inverted NACA 5412) pitched directly with rw_aoa_deg
  flap_aoa = 20.0 + 0.85 * (rw_aoa_deg - 22.0)
  flap_rings: list[np.ndarray] = []
  for y_s in y_span:
    xl, zl = _naca_4digit_closed_loop(0.055, 0.40, 0.11, 0.22, n_half=9, inverted=True)
    xr, zr = _rotate_xz(xl, zl, flap_aoa, piv_x=0.05, piv_z=0.0)
    flap_rings.append(
        np.column_stack([3.76 + xr, np.full_like(xr, y_s), 0.720 + zr])
    )
  fv, ft = _build_lofted_solid(flap_rings)
  parts.append(("rearWing", 0, fv, ft))

  # 3. 2017 FIA rearward-slanted endplate (Y = 0.458 .. 0.475 m)
  ep_z = np.linspace(0.32, 0.83, 6)
  ep_rings: list[np.ndarray] = []
  for z_s in ep_z:
    u_z = (z_s - 0.32) / (0.83 - 0.32)
    x_le = 3.38 + 0.18 * u_z
    x_te = 3.84 + 0.22 * u_z
    ep_rings.append(np.array([
        [x_le, REAR_WING_HALF_SPAN_M - 0.017, z_s],
        [x_le, REAR_WING_HALF_SPAN_M, z_s],
        [x_te, REAR_WING_HALF_SPAN_M, z_s],
        [x_te, REAR_WING_HALF_SPAN_M - 0.017, z_s],
    ]))
  ev, et = _build_lofted_solid(ep_rings)
  parts.append(("rearWing", 0, ev, et))

  # 4. Central swan-neck mounting pylon
  pv, pt = _build_box_solid(3.38, 3.60, 0.0, 0.016, 0.25, 0.65)
  parts.append(("rearWing", 4, pv, pt))
  return parts


def _build_bargeboards_and_suspension(
    front_rh_m: float, rear_rh_m: float
) -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds 2017 bargeboards and kinematic double-wishbone carbon suspension."""
  parts: list[tuple[str, int, np.ndarray, np.ndarray]] = []

  # 1. Sculpted 2017 bargeboard turning vane (sprung chassis, carbon mat_id=4)
  bb_rings = [
      np.array([[0.52, 0.34, 0.045], [0.52, 0.36, 0.045], [0.52, 0.36, 0.24], [0.52, 0.34, 0.24]]),
      np.array([[0.82, 0.46, 0.045], [0.82, 0.48, 0.045], [0.82, 0.48, 0.36], [0.82, 0.46, 0.36]]),
      np.array([[1.08, 0.56, 0.045], [1.08, 0.58, 0.045], [1.08, 0.58, 0.42], [1.08, 0.56, 0.42]]),
  ]
  bbv, bbt = _build_lofted_solid(bb_rings)
  parts.append(("chassis", 4, _sprung_transform(bbv, front_rh_m, rear_rh_m), bbt))

  # 2. Front double-wishbone arms + pushrod (blended sprung -> unsprung hub)
  front_links = (
      (np.array([-0.24, 0.19, 0.44]), np.array([0.00, 0.65, 0.43])),
      (np.array([0.24, 0.22, 0.45]), np.array([0.00, 0.65, 0.43])),
      (np.array([-0.22, 0.18, 0.21]), np.array([0.00, 0.65, 0.22])),
      (np.array([0.24, 0.21, 0.21]), np.array([0.00, 0.65, 0.22])),
      (np.array([0.16, 0.21, 0.47]), np.array([0.02, 0.64, 0.23])),  # pushrod
  )
  for p0, p1 in front_links:
    lv, lt = _build_tube_solid(p0, p1, rx=0.024, rz=0.011, n_seg=8)
    lv_m = _suspension_blend_transform(lv, 0.18, 0.64, front_rh_m, rear_rh_m)
    parts.append(("chassis", 4, lv_m, lt))

  # 3. Rear double-wishbone arms + pullrod (blended sprung -> unsprung rear hub)
  rear_links = (
      (np.array([3.20, 0.09, 0.39]), np.array([3.50, 0.60, 0.43])),
      (np.array([3.52, 0.07, 0.37]), np.array([3.50, 0.60, 0.43])),
      (np.array([3.22, 0.10, 0.16]), np.array([3.50, 0.60, 0.22])),
      (np.array([3.54, 0.07, 0.18]), np.array([3.50, 0.60, 0.22])),
      (np.array([3.28, 0.10, 0.17]), np.array([3.48, 0.59, 0.42])),  # pullrod
  )
  for p0, p1 in rear_links:
    lv, lt = _build_tube_solid(p0, p1, rx=0.024, rz=0.012, n_seg=8)
    lv_m = _suspension_blend_transform(lv, 0.08, 0.59, front_rh_m, rear_rh_m)
    parts.append(("chassis", 4, lv_m, lt))

  return parts


def _build_wheel_assembly(
    solid_name: str,
    x_axle: float,
    y_in: float,
    y_out: float,
    for_cfd: bool,
) -> list[tuple[str, int, np.ndarray, np.ndarray]]:
  """Builds a closed Ø660 mm open-wheel F1 tire, 13-inch rim & sidewall accent."""
  parts: list[tuple[str, int, np.ndarray, np.ndarray]] = []
  z_axle = TIRE_RADIUS_M
  r_outer = TIRE_RADIUS_M
  n_circ = 32
  theta = np.linspace(0.0, 2.0 * math.pi, n_circ, endpoint=False)
  ct, st = np.cos(theta), np.sin(theta)

  # Revolved tire carcass along Y with rounded shoulders and 13-inch bead recess
  width = y_out - y_in
  y_fracs = (0.00, 0.05, 0.16, 0.50, 0.84, 0.95, 1.00)
  r_scales = (0.64, 0.91, 0.992, 1.000, 0.992, 0.91, 0.64)
  tire_rings: list[np.ndarray] = []
  for yf, rs in zip(y_fracs, r_scales):
    y_val = y_in + yf * width
    r_now = r_outer * rs
    xs = x_axle + r_now * ct
    zs = z_axle + r_now * st
    # Ground contact patch: extend slightly below z=0 for clean snappyHexMesh
    # intersection in CFD, or sit flush on z=0.000 in 3D studio rendering
    if for_cfd:
      zs = np.where(zs < 0.010, -0.016, zs)
    else:
      zs = np.maximum(zs, 0.0)
    tire_rings.append(np.column_stack([xs, np.full(n_circ, y_val), zs]))
  tv, tt = _build_lofted_solid(tire_rings)
  parts.append((solid_name, 1, tv, tt))

  if not for_cfd:
    # Render-only visual detail: hollow annular sidewall accent stripe (no center cap!)
    r_in_st, r_out_st = 0.212, 0.236
    y_st_back, y_st_front = y_out - 0.008, y_out + 0.004
    stripe_verts = np.zeros((n_circ * 4, 3), dtype=np.float64)
    stripe_tris: list[tuple[int, int, int]] = []
    for k in range(n_circ):
      c_k, s_k = float(ct[k]), float(st[k])
      stripe_verts[4 * k + 0] = [x_axle + r_in_st * c_k, y_st_back, z_axle + r_in_st * s_k]
      stripe_verts[4 * k + 1] = [x_axle + r_out_st * c_k, y_st_back, z_axle + r_out_st * s_k]
      stripe_verts[4 * k + 2] = [x_axle + r_out_st * c_k, y_st_front, z_axle + r_out_st * s_k]
      stripe_verts[4 * k + 3] = [x_axle + r_in_st * c_k, y_st_front, z_axle + r_in_st * s_k]
      kn = (k + 1) % n_circ
      for f_i in range(4):
        f_n = (f_i + 1) % 4
        a, b = 4 * k + f_i, 4 * k + f_n
        c, d = 4 * kn + f_n, 4 * kn + f_i
        stripe_tris.append((a, b, c))
        stripe_tris.append((a, c, d))
    sv, st_idx = _ensure_outward_winding(stripe_verts, np.array(stripe_tris, dtype=np.int32))
    parts.append((solid_name, 2, sv, st_idx))

    # Recessed dark inner wheel well backing + 13-inch forged alloy rim & 5 spokes
    well_rings = [
        np.column_stack([x_axle + 0.172 * ct, np.full(n_circ, y_out - 0.065), z_axle + 0.172 * st]),
        np.column_stack([x_axle + 0.172 * ct, np.full(n_circ, y_out - 0.025), z_axle + 0.172 * st]),
    ]
    wv, wt = _build_lofted_solid(well_rings)
    parts.append((solid_name, 4, wv, wt))

    # Metallic outer rim lip (hollow annulus r = 0.156 .. 0.180)
    lip_verts = np.zeros((n_circ * 4, 3), dtype=np.float64)
    lip_tris: list[tuple[int, int, int]] = []
    for k in range(n_circ):
      c_k, s_k = float(ct[k]), float(st[k])
      lip_verts[4 * k + 0] = [x_axle + 0.156 * c_k, y_out - 0.032, z_axle + 0.156 * s_k]
      lip_verts[4 * k + 1] = [x_axle + 0.182 * c_k, y_out - 0.032, z_axle + 0.182 * s_k]
      lip_verts[4 * k + 2] = [x_axle + 0.182 * c_k, y_out + 0.002, z_axle + 0.182 * s_k]
      lip_verts[4 * k + 3] = [x_axle + 0.156 * c_k, y_out + 0.002, z_axle + 0.156 * s_k]
      kn = (k + 1) % n_circ
      for f_i in range(4):
        f_n = (f_i + 1) % 4
        a, b = 4 * k + f_i, 4 * k + f_n
        c, d = 4 * kn + f_n, 4 * kn + f_i
        lip_tris.append((a, b, c))
        lip_tris.append((a, c, d))
    lv, lt = _ensure_outward_winding(lip_verts, np.array(lip_tris, dtype=np.int32))
    parts.append((solid_name, 3, lv, lt))

    # 5 forged alloy spokes + center-lock hub
    for sp_k in range(5):
      ang_sp = 2.0 * math.pi * sp_k / 5.0
      p_hub = np.array([x_axle, y_out - 0.010, z_axle])
      p_rim = np.array([
          x_axle + 0.165 * math.cos(ang_sp),
          y_out - 0.008,
          z_axle + 0.165 * math.sin(ang_sp),
      ])
      spv, spt = _build_tube_solid(p_hub, p_rim, rx=0.014, rz=0.010, n_seg=6)
      parts.append((solid_name, 3, spv, spt))

    hub_rings = [
        np.column_stack([x_axle + 0.048 * ct, np.full(n_circ, y_out - 0.024), z_axle + 0.048 * st]),
        np.column_stack([x_axle + 0.036 * ct, np.full(n_circ, y_out + 0.006), z_axle + 0.036 * st]),
    ]
    hv, ht = _build_lofted_solid(hub_rings)
    parts.append((solid_name, 3, hv, ht))

    # Inner carbon brake-duct scoop
    bdv, bdt = _build_box_solid(
        x_axle - 0.14, x_axle + 0.11, y_in - 0.045, y_in + 0.01, 0.18, 0.44
    )
    parts.append((solid_name, 4, bdv, bdt))

  return parts


def _assemble_f1_parts(
    params: Mapping[str, float], for_cfd: bool
) -> list[dict[str, Any]]:
  """Assembles all parametric FIA 2017 F1 sub-meshes in world coordinates."""
  h_f = float(params["front_ride_height_mm"]) * 1e-3
  h_r = float(params["rear_ride_height_mm"]) * 1e-3
  diff_deg = float(params["diffuser_angle_deg"])
  strk_h_mm = float(params["diffuser_strake_height_mm"])
  fw_flap = float(params["fw_flap_angle_deg"])
  fw_toe = float(params["fw_outwash_toe_deg"])
  rw_aoa = float(params["rw_aoa_deg"])
  uc = float(params["sidepod_undercut_ratio"])

  raw_sprung: list[tuple[str, int, np.ndarray, np.ndarray, bool]] = []
  # (solid_name, mat_id, verts, tris, is_centerline)
  fv, ft = _build_monocoque_fuselage()
  raw_sprung.append(("chassis", 0, fv, ft, True))

  spv, spt = _build_sidepod_and_undercut(uc)
  raw_sprung.append(("chassis", 0, spv, spt, False))

  for sname, mid, v, t in _build_driver_helmet_and_visor():
    raw_sprung.append((sname, mid, v, t, True))

  for sname, mid, v, t in _build_front_wing_parts(fw_flap, fw_toe):
    raw_sprung.append((sname, mid, v, t, False))

  for sname, mid, v, t in _build_underbody_and_diffuser(diff_deg, strk_h_mm):
    raw_sprung.append((sname, mid, v, t, False))

  for sname, mid, v, t in _build_rear_wing_parts(rw_aoa):
    raw_sprung.append((sname, mid, v, t, False))

  assembled: list[dict[str, Any]] = []
  part_id = 1
  for sname, mid, v, t, is_cl in raw_sprung:
    v_xfm = _sprung_transform(v, h_f, h_r)
    if not for_cfd and sname == "underbody":
      v_xfm[:, 2] = np.maximum(v_xfm[:, 2], 0.002)
    assembled.append({
        "part_id": part_id,
        "solid": sname,
        "mat_id": mid,
        "is_centerline": is_cl,
        "verts": v_xfm,
        "tris": t,
    })
    part_id += 1

  # Bargeboards & kinematic wishbones (already world-transformed)
  for sname, mid, v, t in _build_bargeboards_and_suspension(h_f, h_r):
    assembled.append({
        "part_id": part_id,
        "solid": sname,
        "mat_id": mid,
        "is_centerline": False,
        "verts": v,
        "tris": t,
    })
    part_id += 1

  # Unsprung rotating front & rear FIA 2017 wide tires
  for sname, mid, v, t in _build_wheel_assembly(
      "frontWheel", 0.0, FRONT_TIRE_Y_IN, FRONT_TIRE_Y_OUT, for_cfd=for_cfd
  ):
    assembled.append({
        "part_id": part_id,
        "solid": sname,
        "mat_id": mid,
        "is_centerline": False,
        "verts": v,
        "tris": t,
    })
    part_id += 1

  for sname, mid, v, t in _build_wheel_assembly(
      "rearWheel", WHEELBASE_M, REAR_TIRE_Y_IN, REAR_TIRE_Y_OUT, for_cfd=for_cfd
  ):
    assembled.append({
        "part_id": part_id,
        "solid": sname,
        "mat_id": mid,
        "is_centerline": False,
        "verts": v,
        "tris": t,
    })
    part_id += 1

  return assembled


def build_f1_parametric_stl(
    params: Mapping[str, float],
    stl_path: pathlib.Path,
) -> dict[str, Any]:
  """Builds the 6-solid watertight FIA 2017 half-car F1 ASCII STL."""
  parts = _assemble_f1_parts(params, for_cfd=True)
  solids_tris: dict[str, list[np.ndarray]] = {s: [] for s in EXPECTED_SOLIDS}
  for item in parts:
    v = item["verts"]
    t = item["tris"]
    solids_tris[item["solid"]].append(v[t])

  stl_path = pathlib.Path(stl_path)
  stl_path.parent.mkdir(parents=True, exist_ok=True)

  solid_counts: dict[str, int] = {}
  fmt = (
      "  facet normal %.5e %.5e %.5e\n"
      "    outer loop\n"
      "      vertex %.5e %.5e %.5e\n"
      "      vertex %.5e %.5e %.5e\n"
      "      vertex %.5e %.5e %.5e\n"
      "    endloop\n  endfacet"
  )

  with stl_path.open("wb") as f_out:
    for sname in EXPECTED_SOLIDS:
      f_out.write(f"solid {sname}\n".encode("ascii"))
      groups = solids_tris[sname]
      if groups:
        tris = np.vstack(groups)
        tv0, tv1, tv2 = tris[:, 0], tris[:, 1], tris[:, 2]
        n = np.cross(tv1 - tv0, tv2 - tv0)
        ln = np.linalg.norm(n, axis=1)
        ok = ln > 1e-12
        t_ok = tris[ok]
        n_ok = n[ok] / ln[ok, None]
        solid_counts[sname] = int(len(t_ok))
        buf = np.column_stack([n_ok, t_ok.reshape(-1, 9)])
        sio = io.BytesIO()
        np.savetxt(sio, buf, fmt=fmt)
        f_out.write(sio.getvalue())
      else:
        solid_counts[sname] = 0
      f_out.write(f"endsolid {sname}\n".encode("ascii"))

  return {
      "stl_path": str(stl_path),
      "solid_triangle_counts": solid_counts,
      "total_triangles": int(sum(solid_counts.values())),
  }


def build_f1_render_mesh(
    params: Mapping[str, float],
    include_left_half: bool = True,
    decimate_stride: int = 1,
) -> list[dict[str, Any]]:
  """Returns full-car morphed FIA 2017 parametric F1 meshes for 3D Z-buffering."""
  parts = _assemble_f1_parts(params, for_cfd=False)
  meshes: list[dict[str, Any]] = []
  for item in parts:
    verts = item["verts"]
    tris = item["tris"]
    if decimate_stride > 1 and len(tris) > 64:
      tris = tris[::decimate_stride]
    meshes.append({
        "part_id": item["part_id"],
        "solid": item["solid"],
        "mat_id": item["mat_id"],
        "verts": verts,
        "tris": tris,
    })
    if include_left_half:
      v_lh = verts.copy()
      v_lh[:, 1] = -v_lh[:, 1]
      t_lh = tris[:, [0, 2, 1]].copy()
      meshes.append({
          "part_id": item["part_id"],
          "solid": item["solid"],
          "mat_id": item["mat_id"],
          "verts": v_lh,
          "tris": t_lh,
      })
  return meshes


def verify_stl_watertight(stl_path: pathlib.Path) -> dict[str, Any]:
  """Validates 6-solid closure, finite facets, signed volume & F1 bounds on STL."""
  stl_path = pathlib.Path(stl_path)
  if not stl_path.is_file():
    return {"watertight": False, "reason": f"Missing STL file: {stl_path}"}

  text = stl_path.read_text(encoding="utf-8", errors="replace")
  if not text.strip():
    return {"watertight": False, "reason": "Empty STL file."}

  solids_closed: list[str] = []
  current_solid: str | None = None
  solid_facets = 0
  total_facets = 0
  vol6 = 0.0
  v_buf: list[tuple[float, float, float]] = []
  min_xyz = [1e30, 1e30, 1e30]
  max_xyz = [-1e30, -1e30, -1e30]

  for raw in text.splitlines():
    line = raw.strip()
    if not line:
      continue
    if line.startswith("solid "):
      if current_solid is not None:
        return {
            "watertight": False,
            "reason": f"Nested or unclosed solid block '{current_solid}'.",
        }
      current_solid = line.split(None, 1)[1].strip()
      solid_facets = 0
      vol6 = 0.0
      v_buf.clear()
    elif line.startswith("vertex "):
      if current_solid is None:
        return {
            "watertight": False,
            "reason": "Vertex encountered outside solid block.",
        }
      toks = line.split()
      if len(toks) < 4:
        return {"watertight": False, "reason": f"Malformed vertex line: {line}"}
      try:
        vx, vy, vz = float(toks[1]), float(toks[2]), float(toks[3])
      except ValueError:
        return {"watertight": False, "reason": f"Non-float vertex: {line}"}
      if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
        return {"watertight": False, "reason": "Non-finite STL vertex."}
      min_xyz[0] = min(min_xyz[0], vx)
      min_xyz[1] = min(min_xyz[1], vy)
      min_xyz[2] = min(min_xyz[2], vz)
      max_xyz[0] = max(max_xyz[0], vx)
      max_xyz[1] = max(max_xyz[1], vy)
      max_xyz[2] = max(max_xyz[2], vz)
      v_buf.append((vx, vy, vz))
      if len(v_buf) == 3:
        v0, v1, v2 = v_buf[0], v_buf[1], v_buf[2]
        v_buf.clear()
        solid_facets += 1
        total_facets += 1
        vol6 += (
            (v0[1] * v1[2] - v0[2] * v1[1]) * v2[0]
            + (v0[2] * v1[0] - v0[0] * v1[2]) * v2[1]
            + (v0[0] * v1[1] - v0[1] * v1[0]) * v2[2]
        )
    elif line.startswith("endsolid"):
      if current_solid is None:
        return {
            "watertight": False,
            "reason": "Unexpected endsolid without matching solid.",
        }
      end_parts = line.split(None, 1)
      end_name = end_parts[1].strip() if len(end_parts) > 1 else current_solid
      if end_name != current_solid:
        return {
            "watertight": False,
            "reason": (
                f"Mismatched endsolid '{end_name}' for solid '{current_solid}'."
            ),
        }
      if v_buf:
        return {
            "watertight": False,
            "reason": f"Incomplete facet in solid '{current_solid}'.",
        }
      if solid_facets < 20:
        return {
            "watertight": False,
            "reason": (
                f"Solid '{current_solid}' has insufficient facets ({solid_facets})."
            ),
        }
      if vol6 <= 0.0:
        return {
            "watertight": False,
            "reason": (
                f"Solid '{current_solid}' has non-positive enclosed volume."
            ),
        }
      solids_closed.append(current_solid)
      current_solid = None

  if current_solid is not None:
    return {
        "watertight": False,
        "reason": f"Truncated STL: solid '{current_solid}' missing endsolid.",
    }

  missing = [s for s in EXPECTED_SOLIDS if s not in solids_closed]
  if missing:
    return {
        "watertight": False,
        "reason": f"Missing required STL solids: {missing}",
    }

  if (
      min_xyz[0] < -1.6
      or max_xyz[0] > 4.6
      or max_xyz[1] > 1.25
      or max_xyz[2] > 1.35
  ):
    return {
        "watertight": False,
        "reason": f"STL bounding box out of F1 physical envelope: {min_xyz}..{max_xyz}",
    }

  return {
      "watertight": True,
      "solids": solids_closed,
      "total_facets": total_facets,
  }
