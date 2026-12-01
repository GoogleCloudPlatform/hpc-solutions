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
"""Clean-room parametric OpenRADIOSS bumper beam & crash-box mesh generator.

Generates a conformal 14-part (7 left/right symmetric pairs) QEPH 4-node shell
mesh and complete OpenRADIOSS starter/engine input decks strictly from published
automotive crashworthiness test protocols and steel material handbooks:
  - Impact test envelope & Ø254 mm vertical rigid pole: IIHS Bumper Test
    Protocol, RCAR Bumper Test, FMVSS 581, and ECE R42/R135 pole geometry.
  - Dual-Phase steel material properties (DP600 crash boxes, DP1000 bumper
    beam): WorldAutoSteel Advanced High-Strength Steels (AHSS) Application
    Guidelines & Tarigopula et al. (Int. J. Impact Eng., 2006).

Unit system: kg, mm, ms (Force: kN, Energy: J, Stress/Modulus: GPa, Vel: m/s).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import pathlib

# Clean-room structural dimensions grounded in IIHS / RCAR / FMVSS 581 envelopes
BEAM_HALF_SPAN_MM = 700.0        # Total bumper cross-member span = 1,400 mm
BEAM_DEPTH_MM = 76.0             # Nominal double-cell box X-depth = 76 mm
BEAM_HALF_HEIGHT_MM = 60.0       # Nominal box beam vertical height = 120 mm
BEAM_SWEEP_TIP_MM = 45.0         # Parabolic front-fascia sweep at |Y| = 700 mm
POLE_DIAMETER_MM = 254.0         # Standard 10-inch (254 mm) rigid pole impactor
POLE_INITIAL_GAP_MM = 0.20       # Contact initiates cleanly at t ~ 0.02 ms

# Structured conformal grid parameters (chosen so crash-box perimeters land
# identically on beam_rear nodes with zero tied-interface penetration)
NY_SEGMENTS = 100                # dy = 14.0 mm across 1,400 mm span
NX_BEAM_SEGMENTS = 6             # dx = 12.67 mm across 76 mm box depth
NZ_HALF_SEGMENTS = 4             # dz = 15.0 mm (8 total quads vertically)

# Crash-box stations: Y_rail = +/-546 mm, width = 84 mm (6 quads), height = 90 mm
CB_RIGHT_IY_START = 86           # Y = +504.0 mm
CB_RIGHT_IY_END = 92             # Y = +588.0 mm
CB_LEFT_IY_START = 8             # Y = -588.0 mm
CB_LEFT_IY_END = 14              # Y = -504.0 mm
CB_IZ_START = 1                  # Z = -45.0 mm
CB_IZ_END = 7                    # Z = +45.0 mm
CB_LENGTH_MM = 200.0             # Standard 200 mm axial crush box length
CB_NX_SEGMENTS = 16              # 12.5 mm axial pitch for progressive folding
CENTRAL_SPAN_LIMIT_Y_MM = 504.0  # Unobstructed inner beam span |Y| < 504 mm

# Clean sequential Part IDs (Left / Right symmetric pairs -> 7 shell properties)
PART_SPECS: tuple[tuple[int, str, int, int], ...] = (
    # (part_id, part_name, prop_id, mat_id)  mat 1 = DP600, mat 2 = DP1000
    (1, "CrashBox_Upper_L", 101, 1),
    (2, "CrashBox_Lower_L", 102, 1),
    (3, "Beam_Upper_L", 103, 2),
    (4, "Beam_MidWeb_L", 104, 2),
    (5, "Beam_Lower_L", 105, 2),
    (6, "Beam_Front_L", 106, 2),
    (7, "Beam_Rear_L", 107, 2),
    (8, "CrashBox_Upper_R", 101, 1),
    (9, "CrashBox_Lower_R", 102, 1),
    (10, "Beam_Upper_R", 103, 2),
    (11, "Beam_MidWeb_R", 104, 2),
    (12, "Beam_Lower_R", 105, 2),
    (13, "Beam_Front_R", 106, 2),
    (14, "Beam_Rear_R", 107, 2),
)

PART_GROUPS: dict[str, tuple[int, int]] = {
    "crash_box_upper": (1, 8),
    "crash_box_lower": (2, 9),
    "beam_upper": (3, 10),
    "beam_mid": (4, 11),
    "beam_lower": (5, 12),
    "beam_front": (6, 13),
    "beam_rear": (7, 14),
}

PROP_KEY_SPECS: tuple[tuple[int, str], ...] = (
    (101, "t_crash_box_upper"),
    (102, "t_crash_box_lower"),
    (103, "t_beam_upper"),
    (104, "t_beam_mid"),
    (105, "t_beam_lower"),
    (106, "t_beam_front"),
    (107, "t_beam_rear"),
)


def _beam_front_x_nominal(y_mm: float) -> float:
  """Returns nominal parabolic front-fascia sweep X coordinate (mm)."""
  ratio = abs(y_mm) / BEAM_HALF_SPAN_MM
  return BEAM_SWEEP_TIP_MM * (ratio ** 2)


def _apply_beam_morph(
    x: float,
    y: float,
    z: float,
    is_front_interior: bool,
    is_mid_interior: bool,
    params: Mapping[str, float],
    custom_morph_fn: Callable[..., tuple[float, float, float]] | None,
) -> tuple[float, float, float]:
  """Applies smooth, boundary-safe 3D morphing inside |Y| < 504 mm."""
  ay = abs(y)
  if ay >= CENTRAL_SPAN_LIMIT_Y_MM:
    return x, y, z

  wy = math.cos(0.5 * math.pi * ay / CENTRAL_SPAN_LIMIT_Y_MM) ** 2
  x_front_nom = _beam_front_x_nominal(y)
  x_rear_nom = x_front_nom + BEAM_DEPTH_MM

  arch_mm = float(params["beam_arch_depth_mm"])
  depth_scale = float(params["beam_depth_scale"])
  height_taper = float(params["beam_height_taper"])
  flute_mm = float(params["front_flute_depth_mm"])
  rib_amp_mm = float(params["mid_rib_corrugation_mm"])

  # Scale cross-section depth relative to the rear backing wall
  nx = x_rear_nom + (x - x_rear_nom) * (1.0 + (depth_scale - 1.0) * wy)
  # Forward central arch bow (-X moves toward rigid pole)
  nx -= arch_mm * wy
  ny = y
  nz = z * (1.0 + height_taper * wy)

  # Horizontal stiffening flute on front impact face (vanishes at z=0 and z=+/-H/2)
  if is_front_interior:
    wz = math.sin(math.pi * z / BEAM_HALF_HEIGHT_MM) ** 2
    nx += flute_mm * wy * wz

  # Spanwise vertical corrugation on internal horizontal stiffening web
  if is_mid_interior:
    xi_b = max(0.0, min(1.0, (x - x_front_nom) / BEAM_DEPTH_MM))
    wx_b = math.sin(math.pi * xi_b)
    nz += rib_amp_mm * wy * wx_b * math.cos(
        2.0 * math.pi * y / (0.5 * CENTRAL_SPAN_LIMIT_Y_MM)
    )

  if custom_morph_fn is not None:
    dx_c, dy_c, dz_c = custom_morph_fn(x, y, z, "bumper_beam")
    fdx, fdy, fdz = float(dx_c), float(dy_c), float(dz_c)
    if not (math.isfinite(fdx) and math.isfinite(fdy) and math.isfinite(fdz)):
      raise ValueError(
          f"custom_morph_fn returned non-finite offsets: ({fdx}, {fdy}, {fdz})"
      )
    nx += max(-12.0, min(12.0, fdx)) * wy
    ny += max(-12.0, min(12.0, fdy)) * wy
    z_ratio = min(1.0, abs(z) / BEAM_HALF_HEIGHT_MM)
    nz += max(-12.0, min(12.0, fdz)) * wy * (1.0 - z_ratio ** 4)

  return nx, ny, nz


def _apply_crash_box_morph(
    x: float,
    y: float,
    z: float,
    xi_x: float,
    y_center: float,
    params: Mapping[str, float],
    custom_morph_fn: Callable[..., tuple[float, float, float]] | None,
) -> tuple[float, float, float]:
  """Applies axial taper and alternating crush-trigger beads to crash boxes."""
  if xi_x <= 0.0 or xi_x >= 1.0:
    return x, y, z

  wx = math.sin(math.pi * xi_x) ** 2
  cb_taper = float(params["crash_box_taper"])
  cb_bead_mm = float(params["crash_box_bead_amp_mm"])

  taper_term = cb_taper * (1.0 - 2.0 * xi_x)
  bead_term = (cb_bead_mm / 45.0) * math.sin(3.0 * math.pi * xi_x)

  nx = x
  ny = y_center + (y - y_center) * (1.0 + wx * (taper_term + bead_term))
  nz = z * (1.0 + wx * (taper_term - bead_term))

  if custom_morph_fn is not None:
    dx_c, dy_c, dz_c = custom_morph_fn(x, y, z, "crash_box")
    fdx, fdy, fdz = float(dx_c), float(dy_c), float(dz_c)
    if not (math.isfinite(fdx) and math.isfinite(fdy) and math.isfinite(fdz)):
      raise ValueError(
          f"custom_morph_fn returned non-finite offsets: ({fdx}, {fdy}, {fdz})"
      )
    nx += max(-8.0, min(8.0, fdx)) * wx
    ny += max(-8.0, min(8.0, fdy)) * wx
    nz += max(-8.0, min(8.0, fdz)) * wx

  return nx, ny, nz


def build_parametric_bumper_mesh(
    params: Mapping[str, float],
    custom_morph_fn: Callable[..., tuple[float, float, float]] | None = None,
) -> dict[str, object]:
  """Builds the conformal 14-part parametric bumper beam & crash-box mesh.

  Args:
    params: Sanitized mapping of shell gauge and 3D morph parameters.
    custom_morph_fn: Optional callable `fn(x, y, z, region) -> (dx, dy, dz)`.

  Returns:
    Dictionary with keys:
      - `nodes`: dict[int, tuple[float, float, float]]
      - `part_shells`: dict[int, list[tuple[int, int, int, int, int]]]
        mapping part_id -> list of (elem_id, n1, n2, n3, n4)
      - `rbody_slave_nids`: list[int] (rear crash-box mounting perimeter nodes)
      - `rbody_master_nid`: int
      - `min_x`: float (leading edge X coordinate in mm)
  """
  nodes: dict[int, tuple[float, float, float]] = {}
  part_shells: dict[int, list[tuple[int, int, int, int, int]]] = {
      pid: [] for pid, _, _, _ in PART_SPECS
  }
  next_nid = 1
  next_eid = 1

  nz_total = 2 * NZ_HALF_SEGMENTS
  dy = (2.0 * BEAM_HALF_SPAN_MM) / NY_SEGMENTS
  dz = (2.0 * BEAM_HALF_HEIGHT_MM) / nz_total
  dx_b = BEAM_DEPTH_MM / NX_BEAM_SEGMENTS

  # 1. Create unique conformal bumper beam nodes indexed by (iy, ix, iz)
  # Only wall points are created: ix in {0, NX} or iz in {0, NZ_HALF, NZ_TOTAL}.
  beam_grid: dict[tuple[int, int, int], int] = {}
  for iy in range(NY_SEGMENTS + 1):
    y_nom = -BEAM_HALF_SPAN_MM + iy * dy
    x_front = _beam_front_x_nominal(y_nom)
    for ix in range(NX_BEAM_SEGMENTS + 1):
      x_nom = x_front + ix * dx_b
      for iz in range(nz_total + 1):
        on_front_or_rear = ix in (0, NX_BEAM_SEGMENTS)
        on_horiz_wall = iz in (0, NZ_HALF_SEGMENTS, nz_total)
        if not (on_front_or_rear or on_horiz_wall):
          continue
        z_nom = -BEAM_HALF_HEIGHT_MM + iz * dz
        is_front_int = ix == 0 and iz not in (0, NZ_HALF_SEGMENTS, nz_total)
        is_mid_int = (
            iz == NZ_HALF_SEGMENTS and 0 < ix < NX_BEAM_SEGMENTS
        )
        mx, my, mz = _apply_beam_morph(
            x=x_nom,
            y=y_nom,
            z=z_nom,
            is_front_interior=is_front_int,
            is_mid_interior=is_mid_int,
            params=params,
            custom_morph_fn=custom_morph_fn,
        )
        nodes[next_nid] = (mx, my, mz)
        beam_grid[(iy, ix, iz)] = next_nid
        next_nid += 1

  # 2. Emit bumper beam QEPH shell quads (Left iy < NY/2, Right iy >= NY/2)
  half_ny = NY_SEGMENTS // 2
  for iy in range(NY_SEGMENTS):
    is_right = iy >= half_ny
    p_upper = 10 if is_right else 3
    p_mid = 11 if is_right else 4
    p_lower = 12 if is_right else 5
    p_front = 13 if is_right else 6
    p_rear = 14 if is_right else 7

    # Front & rear vertical walls
    for iz in range(nz_total):
      n1 = beam_grid[(iy, 0, iz)]
      n2 = beam_grid[(iy, 0, iz + 1)]
      n3 = beam_grid[(iy + 1, 0, iz + 1)]
      n4 = beam_grid[(iy + 1, 0, iz)]
      part_shells[p_front].append((next_eid, n1, n2, n3, n4))
      next_eid += 1

      r1 = beam_grid[(iy, NX_BEAM_SEGMENTS, iz)]
      r2 = beam_grid[(iy + 1, NX_BEAM_SEGMENTS, iz)]
      r3 = beam_grid[(iy + 1, NX_BEAM_SEGMENTS, iz + 1)]
      r4 = beam_grid[(iy, NX_BEAM_SEGMENTS, iz + 1)]
      part_shells[p_rear].append((next_eid, r1, r2, r3, r4))
      next_eid += 1

    # Lower, mid-web, and upper horizontal walls
    for ix in range(NX_BEAM_SEGMENTS):
      l1 = beam_grid[(iy, ix, 0)]
      l2 = beam_grid[(iy + 1, ix, 0)]
      l3 = beam_grid[(iy + 1, ix + 1, 0)]
      l4 = beam_grid[(iy, ix + 1, 0)]
      part_shells[p_lower].append((next_eid, l1, l2, l3, l4))
      next_eid += 1

      m1 = beam_grid[(iy, ix, NZ_HALF_SEGMENTS)]
      m2 = beam_grid[(iy, ix + 1, NZ_HALF_SEGMENTS)]
      m3 = beam_grid[(iy + 1, ix + 1, NZ_HALF_SEGMENTS)]
      m4 = beam_grid[(iy + 1, ix, NZ_HALF_SEGMENTS)]
      part_shells[p_mid].append((next_eid, m1, m2, m3, m4))
      next_eid += 1

      u1 = beam_grid[(iy, ix, nz_total)]
      u2 = beam_grid[(iy, ix + 1, nz_total)]
      u3 = beam_grid[(iy + 1, ix + 1, nz_total)]
      u4 = beam_grid[(iy + 1, ix, nz_total)]
      part_shells[p_upper].append((next_eid, u1, u2, u3, u4))
      next_eid += 1

  # 3. Build Left & Right conformal axial crash boxes attached to beam_rear
  x_rear_mount_plane = BEAM_SWEEP_TIP_MM + BEAM_DEPTH_MM + CB_LENGTH_MM
  rbody_slave_nids: list[int] = []

  cb_configs = (
      (False, CB_LEFT_IY_START, CB_LEFT_IY_END, 1, 2),
      (True, CB_RIGHT_IY_START, CB_RIGHT_IY_END, 8, 9),
  )
  for _, iy_lo, iy_hi, p_cb_upper, p_cb_lower in cb_configs:
    # Build ordered closed perimeter index loop of (iy, iz) on beam_rear
    perim_iy_iz: list[tuple[int, int]] = []
    # Bottom edge: left -> right (iz = CB_IZ_START)
    for iy_k in range(iy_lo, iy_hi):
      perim_iy_iz.append((iy_k, CB_IZ_START))
    # Outer/right vertical edge: bottom -> top (iy = iy_hi)
    for iz_k in range(CB_IZ_START, CB_IZ_END):
      perim_iy_iz.append((iy_hi, iz_k))
    # Top edge: right -> left (iz = CB_IZ_END)
    for iy_k in range(iy_hi, iy_lo, -1):
      perim_iy_iz.append((iy_k, CB_IZ_END))
    # Inner/left vertical edge: top -> bottom (iy = iy_lo)
    for iz_k in range(CB_IZ_END, CB_IZ_START, -1):
      perim_iy_iz.append((iy_lo, iz_k))

    n_perim = len(perim_iy_iz)
    y_center = -BEAM_HALF_SPAN_MM + 0.5 * (iy_lo + iy_hi) * dy
    cb_rings: list[list[int]] = []

    # Ring 0 reuses the exact conformal nodes on beam_rear (zero tie gap!)
    ring0 = [beam_grid[(iy_k, NX_BEAM_SEGMENTS, iz_k)] for iy_k, iz_k in perim_iy_iz]
    cb_rings.append(ring0)

    # Rings 1..CB_NX_SEGMENTS extend rearward to the vertical BIW mount plane
    for ix_cb in range(1, CB_NX_SEGMENTS + 1):
      xi_x = ix_cb / float(CB_NX_SEGMENTS)
      ring: list[int] = []
      for p_idx in range(n_perim):
        x0, y0, z0 = nodes[ring0[p_idx]]
        x_nom = (1.0 - xi_x) * x0 + xi_x * x_rear_mount_plane
        mx, my, mz = _apply_crash_box_morph(
            x=x_nom,
            y=y0,
            z=z0,
            xi_x=xi_x,
            y_center=y_center,
            params=params,
            custom_morph_fn=custom_morph_fn,
        )
        nodes[next_nid] = (mx, my, mz)
        ring.append(next_nid)
        if ix_cb == CB_NX_SEGMENTS:
          rbody_slave_nids.append(next_nid)
        next_nid += 1
      cb_rings.append(ring)

    # Emit upper-hat (Z_avg >= 0) and lower-hat (Z_avg < 0) shell elements
    for ix_cb in range(CB_NX_SEGMENTS):
      r_a = cb_rings[ix_cb]
      r_b = cb_rings[ix_cb + 1]
      for p_idx in range(n_perim):
        p_next = (p_idx + 1) % n_perim
        n1, n2 = r_a[p_idx], r_b[p_idx]
        n3, n4 = r_b[p_next], r_a[p_next]
        z_mid = 0.25 * (
            nodes[n1][2] + nodes[n2][2] + nodes[n3][2] + nodes[n4][2]
        )
        pid = p_cb_upper if z_mid >= 0.0 else p_cb_lower
        part_shells[pid].append((next_eid, n1, n2, n3, n4))
        next_eid += 1

  min_x = min(coord[0] for coord in nodes.values())

  # Add RBODY master node behind the crash-box rear mounting plane
  rbody_master_nid = next_nid
  nodes[rbody_master_nid] = (x_rear_mount_plane + 40.0, 0.0, 0.0)

  return {
      "nodes": nodes,
      "part_shells": part_shells,
      "rbody_slave_nids": rbody_slave_nids,
      "rbody_master_nid": rbody_master_nid,
      "min_x": min_x,
  }


def _format_id_list(ids: list[int], per_line: int = 10) -> list[str]:
  """Formats integer node/part IDs in OpenRADIOSS 10-char fixed-width lines."""
  out: list[str] = []
  for idx in range(0, len(ids), per_line):
    chunk = ids[idx : idx + per_line]
    out.append("".join(f"{val:10d}" for val in chunk))
  return out


def write_parametric_bumper_decks(
    run_dir: pathlib.Path,
    params: Mapping[str, float],
    rbody_mass_kg: float,
    initial_velocity_mm_ms: float,
    t_stop_ms: float,
    custom_morph_fn: Callable[..., tuple[float, float, float]] | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
  """Writes clean-room OpenRADIOSS starter (_0000.rad) & engine (_0001.rad)."""
  run_dir.mkdir(parents=True, exist_ok=True)
  mesh = build_parametric_bumper_mesh(
      params=params, custom_morph_fn=custom_morph_fn
  )
  nodes: dict[int, tuple[float, float, float]] = mesh["nodes"]  # type: ignore[assignment]
  part_shells: dict[int, list[tuple[int, int, int, int, int]]] = mesh[
      "part_shells"
  ]  # type: ignore[assignment]
  rbody_slave_nids: list[int] = mesh["rbody_slave_nids"]  # type: ignore[assignment]
  rbody_master_nid: int = mesh["rbody_master_nid"]  # type: ignore[assignment]
  min_x: float = mesh["min_x"]  # type: ignore[assignment]

  pole_radius = 0.5 * POLE_DIAMETER_MM
  rwall_xm = min_x - (pole_radius + POLE_INITIAL_GAP_MM)

  lines: list[str] = [
      "#RADIOSS STARTER",
      "# Clean-Room IIHS/RCAR/FMVSS-581 Parametric Bumper Beam & Crash Box",
      "/BEGIN",
      "bumper",
      "      2022         0",
      "                  kg                  mm                  ms",
      "                  kg                  mm                  ms",
      # Material 1: DP600 Dual-Phase Steel (WorldAutoSteel AHSS Guidelines)
      "/MAT/PLAS_JOHNS/1",
      "DP600_CrashBox_Steel",
      "#              RHO_I",
      "             7.85E-6                   0",
      "#                  E                  Nu     Iflag",
      "               210.0                0.30         0",
      "#                  a                   b                   n           EPS_p_max            SIG_max0",
      "               0.380               0.650                0.36                 0.0                 0.0",
      "#                  c           EPS_DOT_0       ICC   Fsmooth               F_cut               Chard",
      "               0.015               0.001         1         1                 1.0                 0.0",
      "#                  m              T_melt              rhoC_p                 T_r",
      "                 1.0              1800.0                 0.0               298.0",
      # Material 2: DP1000 Dual-Phase Steel (WorldAutoSteel AHSS Guidelines)
      "/MAT/PLAS_JOHNS/2",
      "DP1000_BumperBeam_Steel",
      "#              RHO_I",
      "             7.85E-6                   0",
      "#                  E                  Nu     Iflag",
      "               210.0                0.30         0",
      "#                  a                   b                   n           EPS_p_max            SIG_max0",
      "               0.720               0.780                0.28                 0.0                 0.0",
      "#                  c           EPS_DOT_0       ICC   Fsmooth               F_cut               Chard",
      "               0.012               0.001         1         1                 1.0                 0.0",
      "#                  m              T_melt              rhoC_p                 T_r",
      "                 1.0              1800.0                 0.0               298.0",
  ]

  # 7 Independent Symmetric QEPH Shell Properties (/PROP/SHELL/101..107)
  for prop_id, key in PROP_KEY_SPECS:
    thick = float(params[key])
    lines.extend([
        f"/PROP/SHELL/{prop_id}",
        f"Prop_{key}",
        "#   Ishell    Ismstr     Ish3n    Idril                   P_thickfail",
        "        24         2         2         0                           0.0",
        "#                 hm                  hf                  hr                  dm                  dn",
        "                 0.0                 0.0                 0.0                 0.0                 0.0",
        "#        N   Istrain               Thick              Ashear              Ithick     Iplas",
        f"         5         1{thick:20.6f}                 0.0                   1         1",
    ])

  # 14 Shell Parts
  for pid, pname, prop_id, mat_id in PART_SPECS:
    lines.extend([
        f"/PART/{pid}",
        pname,
        "#    prop_ID     mat_ID  subset_ID",
        f"{prop_id:10d}{mat_id:10d}         0",
    ])

  # Nodes
  lines.append("/NODE")
  for nid in sorted(nodes):
    x, y, z = nodes[nid]
    lines.append(f"{nid:10d}{x:20.10f}{y:20.10f}{z:20.10f}")

  # Shell elements per part
  for pid, _, _, _ in PART_SPECS:
    elems = part_shells[pid]
    if not elems:
      continue
    lines.append(f"/SHELL/{pid}")
    for eid, n1, n2, n3, n4 in elems:
      lines.append(f"{eid:10d}{n1:10d}{n2:10d}{n3:10d}{n4:10d}")

  # Node groups & surfaces
  all_part_ids = [pid for pid, _, _, _ in PART_SPECS]
  all_nids = sorted(nodes)
  rbody_slave_set = set(rbody_slave_nids)
  rwall_free_nids = [
      nid
      for nid in all_nids
      if nid != rbody_master_nid and nid not in rbody_slave_set
  ]
  lines.extend([
      "/GRNOD/PART/1",
      "All_Structure_Nodes",
      *_format_id_list(all_part_ids),
      "/GRNOD/NODE/2",
      "BIW_Mount_Slave_Nodes",
      *_format_id_list(rbody_slave_nids),
      "/GRNOD/NODE/3",
      "BIW_Rbody_Master_Node",
      f"{rbody_master_nid:10d}",
      "/GRNOD/NODE/4",
      "All_Initial_Vel_Nodes",
      *_format_id_list(all_nids),
      "/GRNOD/NODE/5",
      "RWALL_Free_Structure_Nodes",
      *_format_id_list(rwall_free_nids),
      "/SURF/PART/1",
      "All_Structure_Surface",
      *_format_id_list(all_part_ids),
  ])

  # 125 kg Rigid Body-in-White Sled Mass tied to rear crash-box mounts
  lines.extend([
      "/RBODY/1",
      "BIW_Sled_Mass",
      "#     RBID     ISENS     NSKEW    ISPHER                MASS   Gnod_id     IKREM      ICOG   Surf_id",
      f"{rbody_master_nid:10d}         0         0         0{rbody_mass_kg:20.4f}         2         0         1         0",
      "#                Jxx                 Jyy                 Jzz",
      "                 0.0                 0.0                 0.0",
      "#                Jxy                 Jyz                 Jxz",
      "                 0.0                 0.0                 0.0",
      "#  Ioptoff   Iexpams",
      "         0         0",
      # Guide RBODY sled strictly along longitudinal X axis (lock Y, Z, Rx, Ry, Rz)
      "/BCS/1",
      "BIW_Sled_Axial_Guide",
      "#  Tra rot   skew_ID  grnod_ID",
      "   011 111         0         3",
      # Initial velocity Vx = -10.0 m/s (-10.0 mm/ms)
      "/INIVEL/TRA/1",
      "Pole_Impact_Velocity",
      "#                 Vx                  Vy                  Vz   Gnod_id   Skew_id",
      f"{initial_velocity_mm_ms:20.6f}                 0.0                 0.0         4         0",
      # Stationary vertical Ø254 mm cylindrical rigid pole at Y = 0 (ID 99 to keep VTK PART_ID distinct from parts 1..14)
      "/RWALL/CYL/99",
      "Rigid_Pole_254mm",
      "#  node_ID     Slide grnod_ID1 grnod_ID2",
      "         0         2         5         0",
      "#           D_search                fric            Diameter                ffac       ifq",
      f"               100.0                0.20{POLE_DIAMETER_MM:20.4f}                 0.0         0",
      "#                 XM                  YM                  ZM",
      f"{rwall_xm:20.6f}                 0.0              -200.0",
      "#               X_M1                Y_M1                Z_M1",
      f"{rwall_xm:20.6f}                 0.0               200.0",
      # Metallic shell self-contact (/INTER/TYPE7/1)
      "/INTER/TYPE7/1",
      "Structure_Self_Contact",
      "#  Slav_id   Mast_id      Istf      Ithe      Igap                Ibag      Idel     Icurv      Iadm",
      "         1         1         4         0         3                   0         2         0         0",
      "#          Fscalegap             GAP_MAX             Fpenmax",
      "                 0.0                 0.0                 0.0",
      "#              Stmin               Stmax          %mesh_size               dtmin  Irem_gap   Irem_i2",
      "                 0.0                 0.0                 0.4                 0.0         2         0",
      "#              Stfac                Fric              Gapmin              Tstart               Tstop",
      "                 1.0                0.20                 0.8                 0.0                 0.0",
      "#      IBC                        Inacti                VisS                VisF              Bumult",
      "       000                             6                0.05                 0.0                 0.0",
      "#    Ifric    Ifiltr               Xfreq     Iform   sens_ID   fct_IDf             AscaleF   fric_ID",
      "         0         0                 0.0         2         0         0                 0.0         0",
      # Time history requests (unique global TH IDs)
      "/TH/RWALL/1",
      "Rigid_Pole_Force_TH",
      "FNX       FNY       FNZ       FTX       FTY       FTZ",
      "        99",
      "/TH/PART/2",
      "Bumper_Parts_TH",
      "DEF",
      *_format_id_list(all_part_ids),
      "/TH/RBODY/3",
      "BIW_Sled_TH",
      "FX        FY        FZ",
      "         1",
      "/END",
      "",
  ])

  rad_0000 = run_dir / "bumper_0000.rad"
  rad_0001 = run_dir / "bumper_0001.rad"
  rad_0000.write_text("\n".join(lines), encoding="utf-8")

  rad_0001.write_text(
      "/RUN/bumper/1/\n"
      f"                 {t_stop_ms:.1f}\n"
      "/VERS/2022\n"
      "/ANIM/DT\n"
      f"0.0 {t_stop_ms / 2.0:.2f}\n"
      "/ANIM/SHELL/EPSP/ALL\n"
      "/ANIM/VECT/DISP\n"
      "/PRINT/-500\n"
      "/TFILE/0\n"
      "0.1\n"
      "/DT/NODA/CST/0\n"
      "0.9 0.0010\n",
      encoding="utf-8",
  )

  return rad_0000, rad_0001
