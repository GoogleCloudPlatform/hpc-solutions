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
"""Clean-room parametric 3D smartphone OpenRADIOSS solid-mesh generator.

Generates a conformal 7-part 8-node hexahedral (`/BRICK`, HEPH `Isolid=24`)
smartphone assembly and multi-orientation 1.5 m drop-test OpenRADIOSS decks
strictly grounded in published drop-test standards and materials handbooks:
  - Drop test protocol (1.5 m free-fall, v_0 = 5.425 m/s, multi-orientation
    corner and face impacts): IEC 60068-2-31 (Procedure 1) & MIL-STD-810H
    Method 516.8 (Procedure IV: Transit Drop).
  - Internal PCB/IC shock metrics: JEDEC JESD22-B111 board-level drop test.
  - Component material properties: aluminosilicate cover glass (E = 70 GPa,
    nu = 0.23), PC/ABS-to-TPU housing polymer (E = 600..3200 MPa, MatWeb /
    polymer handbooks), FR-4 fiberglass PCB (IPC-4101, E = 18 GPa), silicon IC
    packages (E = 110 GPa), and homogenized Li-ion pouch cell (Sahraei et al.,
    J. Power Sources, 2012, E = 500 MPa).

Unit system: ton (Mg), mm, s (Force: N, Stress/Modulus: MPa, Energy: mJ).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import pathlib
import numpy as np

# Smartphone physical envelope (canonical compact slab: 60 x 120 x 6.6 mm)
HALF_WIDTH_X_MM = 30.0
HALF_LENGTH_Y_MM = 60.0
BEZEL_RAIL_WIDTH_MM = 2.0
Z_LEVELS_MM: tuple[float, ...] = (0.0, 1.0, 2.4, 4.0, 5.6, 6.6)
CORNER_SUPERELLIPSE_P = 6.0

# Conformal structured hexahedral grid (16 x 32 x 5 = 2,560 8-node /BRICK elems)
NX_CELLS = 16
NY_CELLS = 32
NZ_CELLS = len(Z_LEVELS_MM) - 1  # 5 vertical layers


def _axis_stations(half_span: float, n_cells: int, rail_width: float) -> tuple[float, ...]:
  """Builds 1D stations with sleek outer bezel rails and uniform interior cells."""
  inner_half = half_span - rail_width
  n_inner = n_cells - 2
  inner = [
      -inner_half + 2.0 * inner_half * k / n_inner for k in range(n_inner + 1)
  ]
  return (-half_span, *inner, half_span)


X_STATIONS_MM: tuple[float, ...] = _axis_stations(
    HALF_WIDTH_X_MM, NX_CELLS, BEZEL_RAIL_WIDTH_MM
)
Y_STATIONS_MM: tuple[float, ...] = _axis_stations(
    HALF_LENGTH_Y_MM, NY_CELLS, BEZEL_RAIL_WIDTH_MM
)

# Drop physics constants (IEC 60068-2-31 / MIL-STD-810H 1.5 m drop)
DROP_VELOCITY_MM_S = 5424.94  # sqrt(2 * 9.81 * 1.5 m) = 5.42494 m/s
GRAVITY_MM_S2 = 9810.0
HOUSING_DENSITY_G_MM3 = 1.1e-3  # 1.1e-9 ton/mm^3 = 1.1 g/cm^3

# Clean sequential Part IDs for the 7-part smartphone assembly
PART_LCD_SCREEN = 1
PART_COVER_REAR = 2
PART_BATTERY = 3
PART_MAIN_PCB = 4
PART_IC_PACKAGES = 5
PART_CAMERA_MODULE = 6
PART_MIDFRAME_CARRIER = 7

PCB_IC_PART_IDS: tuple[int, ...] = (PART_MAIN_PCB, PART_IC_PACKAGES)

# (part_id, part_name, prop_id, mat_id)
PART_SPECS: tuple[tuple[int, str, int, int], ...] = (
    (PART_LCD_SCREEN, "LCD_Cover_Glass", 1, 2),
    (PART_COVER_REAR, "Housing_Polymer", 2, 1),
    (PART_BATTERY, "LiIon_Battery_Pouch", 1, 3),
    (PART_MAIN_PCB, "Main_PCB_FR4", 1, 4),
    (PART_IC_PACKAGES, "SoC_IC_Packages", 1, 5),
    (PART_CAMERA_MODULE, "Camera_Module", 1, 6),
    (PART_MIDFRAME_CARRIER, "Midframe_Carrier", 1, 7),
)


def _rounded_xy(u_x: float, u_y: float) -> tuple[float, float]:
  """Maps normalized [-1, 1]^2 coordinates onto a super-elliptic smartphone planform."""
  if abs(u_x) < 1e-12 and abs(u_y) < 1e-12:
    return 0.0, 0.0
  # Blend square interior cleanly into a p=6 super-ellipse at the outer perimeter
  r_inf = max(abs(u_x), abs(u_y))
  r_p = (abs(u_x) ** CORNER_SUPERELLIPSE_P + abs(u_y) ** CORNER_SUPERELLIPSE_P) ** (
      1.0 / CORNER_SUPERELLIPSE_P
  )
  # Smooth radial factor active primarily near corners (r_inf / r_p <= 1.0)
  blend = r_inf ** 2
  scale = (1.0 - blend) + blend * (r_inf / max(r_p, 1e-12))
  return (
      u_x * scale * HALF_WIDTH_X_MM,
      u_y * scale * HALF_LENGTH_Y_MM,
  )


def _assign_cell_part_id(ix: int, iy: int, iz: int) -> int:
  """Assigns each structured brick cell to one of the 7 smartphone parts."""
  is_perim = ix in (0, NX_CELLS - 1) or iy in (0, NY_CELLS - 1)
  if iz == 0 or is_perim:
    return PART_COVER_REAR
  if iz == NZ_CELLS - 1:
    return PART_LCD_SCREEN
  if iy <= 19:
    return PART_BATTERY
  if iz == 1:
    return PART_MAIN_PCB
  if iz == 2:
    if ix <= 5 and iy >= 25:
      return PART_CAMERA_MODULE
    return PART_IC_PACKAGES
  return PART_MIDFRAME_CARRIER


def _hexahedron_volume_mm3(verts: np.ndarray) -> float:
  """Computes exact signed volume of an 8-node brick split into 5 tetrahedra."""
  # Standard 5-tet decomposition of hexahedron (0..7)
  tets = (
      (0, 1, 3, 4),
      (1, 2, 3, 6),
      (1, 4, 5, 6),
      (3, 4, 6, 7),
      (1, 3, 4, 6),
  )
  vol6 = 0.0
  for a, b, c, d in tets:
    v1 = verts[b] - verts[a]
    v2 = verts[c] - verts[a]
    v3 = verts[d] - verts[a]
    vol6 += float(np.dot(np.cross(v1, v2), v3))
  return vol6 / 6.0


def build_parametric_phone_mesh(
    params: Mapping[str, float],
    custom_morph_fn: Callable[..., tuple[float, float, float]] | None = None,
) -> dict[str, object]:
  """Builds the 7-part morphed 3D hexahedral smartphone mesh and exact mass.

  Only exterior surface nodes belonging exclusively to `Part 2 (cover_rear)`
  are displaced, preserving conformal interface nodes shared with internal
  components (`lcd_screen`, `battery`, `main_pcb`, `ic_packages`,
  `camera_module`, `midframe_carrier`) so zero penetrations or inversions occur.

  Args:
    params: Sanitized mapping of 3D housing morph and material parameters.
    custom_morph_fn: Optional callable `fn(x, y, z, region) -> (dx, dy, dz)`.

  Returns:
    Dictionary containing morphed node coordinates, brick connectivity,
    exterior node sets, housing mass, and minimum hexahedron volume.

  Raises:
    RuntimeError: If any hexahedral element inverts or collapses below the
      positive Jacobian volume threshold.
  """
  corner_xy = float(params["corner_bumper_xy_mm"])
  corner_z = float(params["corner_bumper_z_mm"])
  bezel_lip = float(params["bezel_lip_height_mm"])
  side_flare = float(params["side_rail_flare_mm"])
  rear_arch = float(params["rear_arch_thickness_mm"])
  rib_amp = float(params["rear_rib_depth_mm"])
  rib_freq = float(params["rear_rib_freq"])

  # 1. Generate baseline conformal node grid
  node_grid: dict[tuple[int, int, int], int] = {}
  base_coords: dict[int, tuple[float, float, float]] = {}
  exterior_housing_nids: set[int] = set()
  exterior_all_nids: set[int] = set()
  nid = 1
  for iz in range(NZ_CELLS + 1):
    z_val = Z_LEVELS_MM[iz]
    for iy in range(NY_CELLS + 1):
      u_y = Y_STATIONS_MM[iy] / HALF_LENGTH_Y_MM
      for ix in range(NX_CELLS + 1):
        u_x = X_STATIONS_MM[ix] / HALF_WIDTH_X_MM
        x_val, y_val = _rounded_xy(u_x, u_y)
        node_grid[(ix, iy, iz)] = nid
        base_coords[nid] = (x_val, y_val, z_val)

        on_outer_xy = ix in (0, NX_CELLS) or iy in (0, NY_CELLS)
        on_bottom = iz == 0
        on_top = iz == NZ_CELLS
        if on_outer_xy or on_bottom:
          exterior_housing_nids.add(nid)
          exterior_all_nids.add(nid)
        elif on_top:
          exterior_all_nids.add(nid)
        nid += 1

  # 2. Build 8-node /BRICK elements per part (standard right-handed ordering)
  part_bricks: dict[int, list[tuple[int, int, int, int, int, int, int, int, int]]] = {
      pid: [] for pid, _, _, _ in PART_SPECS
  }
  eid = 1
  for iz in range(NZ_CELLS):
    for iy in range(NY_CELLS):
      for ix in range(NX_CELLS):
        pid = _assign_cell_part_id(ix, iy, iz)
        n1 = node_grid[(ix, iy, iz)]
        n2 = node_grid[(ix + 1, iy, iz)]
        n3 = node_grid[(ix + 1, iy + 1, iz)]
        n4 = node_grid[(ix, iy + 1, iz)]
        n5 = node_grid[(ix, iy, iz + 1)]
        n6 = node_grid[(ix + 1, iy, iz + 1)]
        n7 = node_grid[(ix + 1, iy + 1, iz + 1)]
        n8 = node_grid[(ix, iy + 1, iz + 1)]
        part_bricks[pid].append((eid, n1, n2, n3, n4, n5, n6, n7, n8))
        eid += 1

  # 3. Apply 3D protective housing morphing strictly on exterior housing nodes
  coords: dict[int, tuple[float, float, float]] = dict(base_coords)
  z_top = Z_LEVELS_MM[-1]

  for cur_nid in exterior_housing_nids:
    x, y, z = base_coords[cur_nid]
    xn = abs(x) / HALF_WIDTH_X_MM
    yn = abs(y) / HALF_LENGTH_Y_MM
    sx = 1.0 if x >= 0.0 else -1.0
    sy = 1.0 if y >= 0.0 else -1.0

    # Smooth corner lobe across the 4 rounded corners (xn > 0.65, yn > 0.72)
    cx = max(0.0, min(1.0, (xn - 0.65) / 0.30))
    cy = max(0.0, min(1.0, (yn - 0.72) / 0.24))
    corner_lobe = math.sin(0.5 * math.pi * cx) * math.sin(0.5 * math.pi * cy)

    # Outer side-wall ring indicator (1.0 on outer perimeter walls, 0.0 on interior backplate)
    on_outer_wall = (xn > 0.94) or (yn > 0.97)
    rim_factor = 1.0 if on_outer_wall else max(
        0.0, min(1.0, max((xn - 0.80) / 0.14, (yn - 0.88) / 0.09))
    )
    perimeter_ring = max(rim_factor, corner_lobe)

    # Radial X/Y expansion (active on outer perimeter wall nodes only so backplate
    # interior grid stays uniform and non-sheared)
    if on_outer_wall:
      z_corner_bias = max(0.25, min(1.0, (z_top - 1.0 - z) / 3.5))
      radial_xy = side_flare * rim_factor + corner_xy * corner_lobe * z_corner_bias
      dx = sx * radial_xy * (0.60 * xn + 0.40 * perimeter_ring)
      dy = sy * radial_xy * (0.60 * yn + 0.40 * perimeter_ring)
    else:
      dx = 0.0
      dy = 0.0

    # Decoupled +Z screen-protecting raised bezel lip on top outer rim (z >= 5.6 mm)
    if z >= Z_LEVELS_MM[-2] - 1e-6 and on_outer_wall:
      top_factor = (z - Z_LEVELS_MM[-2]) / max(z_top - Z_LEVELS_MM[-2], 1e-6)
      dz_top = (bezel_lip * perimeter_ring + 0.55 * corner_z * corner_lobe) * top_factor
    else:
      dz_top = 0.0

    # Decoupled -Z rear backplate arch, sinusoidal shock ribs & lower corner cushion
    if z <= Z_LEVELS_MM[1] + 1e-6:
      bot_factor = max(0.0, (Z_LEVELS_MM[1] - z) / max(Z_LEVELS_MM[1], 1e-6))
      arch_profile = math.cos(0.5 * math.pi * min(1.0, xn)) * math.cos(
          0.5 * math.pi * min(1.0, yn)
      )
      rib_wave = (
          rib_amp
          * 0.5
          * (1.0 + math.cos(2.0 * math.pi * rib_freq * y / HALF_LENGTH_Y_MM))
      )
      dz_bot = -(
          rear_arch * (0.35 + 0.65 * arch_profile)
          + rib_wave
          + corner_z * corner_lobe
      ) * bot_factor
    else:
      dz_bot = 0.0

    dz = dz_top + dz_bot

    if custom_morph_fn is not None:
      if corner_lobe > 0.35:
        region = "corner"
      elif on_outer_wall and z >= Z_LEVELS_MM[-2] - 1e-6:
        region = "bezel_rim"
      else:
        region = "backplate"
      cdx, cdy, cdz = custom_morph_fn(x, y, z, region)
      fcdx, fcdy, fcdz = float(cdx), float(cdy), float(cdz)
      if not (
          math.isfinite(fcdx) and math.isfinite(fcdy) and math.isfinite(fcdz)
      ):
        raise ValueError(
            "custom_morph_fn returned non-finite offsets:"
            f" ({fcdx}, {fcdy}, {fcdz})"
        )
      if on_outer_wall:
        dx += float(np.clip(fcdx, -1.5, 1.5))
        dy += float(np.clip(fcdy, -1.5, 1.5))
      dz += float(np.clip(fcdz, -1.0, 1.0))

    # Clamp negative shrinkage so exterior wall never collapses onto interior interface
    if on_outer_wall:
      dx = max(-0.8, dx) if sx > 0 else min(0.8, dx)
      dy = max(-0.8, dy) if sy > 0 else min(0.8, dy)
    if z <= 1e-6:
      dz = min(0.55, dz)  # preserves >= 0.65 mm backplate thickness
    elif z >= z_top - 1e-6:
      dz = max(-0.35, dz)

    coords[cur_nid] = (x + dx, y + dy, z + dz)

  # 4. Exact hexahedral volume integration for Part 2 housing mass and validity check
  housing_vol_mm3 = 0.0
  inverted_count = 0
  for _, n1, n2, n3, n4, n5, n6, n7, n8 in part_bricks[PART_COVER_REAR]:
    verts = np.array(
        [coords[n] for n in (n1, n2, n3, n4, n5, n6, n7, n8)],
        dtype=np.float64,
    )
    vol = _hexahedron_volume_mm3(verts)
    if vol <= 0.0:
      inverted_count += 1
    housing_vol_mm3 += abs(vol)

  if inverted_count > 0:
    raise RuntimeError(
        f"Candidate morphing inverted {inverted_count} hexahedral elements in"
        " Part 2 (cover_rear)."
    )

  housing_mass_g = housing_vol_mm3 * HOUSING_DENSITY_G_MM3

  # Compute fixed internal assembly mass (Parts 1, 3..7)
  part_densities_g_mm3 = {
      PART_LCD_SCREEN: 2.50e-3,
      PART_BATTERY: 2.20e-3,
      PART_MAIN_PCB: 1.85e-3,
      PART_IC_PACKAGES: 2.33e-3,
      PART_CAMERA_MODULE: 2.70e-3,
      PART_MIDFRAME_CARRIER: 1.75e-3,
  }
  internal_mass_g = 0.0
  for pid, rho_g in part_densities_g_mm3.items():
    p_vol = 0.0
    for _, n1, n2, n3, n4, n5, n6, n7, n8 in part_bricks[pid]:
      verts = np.array(
          [coords[n] for n in (n1, n2, n3, n4, n5, n6, n7, n8)],
          dtype=np.float64,
      )
      p_vol += abs(_hexahedron_volume_mm3(verts))
    internal_mass_g += p_vol * rho_g

  return {
      "coords": coords,
      "part_bricks": part_bricks,
      "exterior_nids": sorted(exterior_all_nids),
      "housing_mass_g": housing_mass_g,
      "internal_mass_g": internal_mass_g,
      "total_elements": eid - 1,
  }


def _format_id_list(ids: list[int], per_line: int = 10) -> list[str]:
  """Formats integer IDs in OpenRADIOSS 10-character fixed-width columns."""
  return [
      "".join(f"{val:10d}" for val in ids[i : i + per_line])
      for i in range(0, len(ids), per_line)
  ]


def write_parametric_phone_orientation_decks(
    case_dir: pathlib.Path,
    case_tag: str,
    normal: tuple[float, float, float],
    t_end_s: float,
    mesh: Mapping[str, object],
    params: Mapping[str, float],
) -> tuple[pathlib.Path, pathlib.Path]:
  """Writes OpenRADIOSS starter (_0000.rad) & engine (_0001.rad) for one drop angle."""
  case_dir.mkdir(parents=True, exist_ok=True)
  coords: dict[int, tuple[float, float, float]] = mesh["coords"]  # type: ignore[assignment]
  part_bricks: dict[int, list[tuple[int, ...]]] = mesh["part_bricks"]  # type: ignore[assignment]
  exterior_nids: list[int] = mesh["exterior_nids"]  # type: ignore[assignment]

  nx, ny, nz = normal
  norm_len = math.sqrt(nx * nx + ny * ny + nz * nz)
  nx, ny, nz = nx / norm_len, ny / norm_len, nz / norm_len

  # Auto-align rigid floor plane 0.01 mm ahead of closest exterior node along n
  projs: dict[int, float] = {}
  min_proj = 1e9
  min_nid = exterior_nids[0]
  for cur_nid in exterior_nids:
    x, y, z = coords[cur_nid]
    p = x * nx + y * ny + z * nz
    projs[cur_nid] = p
    if p < min_proj:
      min_proj = p
      min_nid = cur_nid

  x0, y0, z0 = coords[min_nid]
  xm, ym, zm = x0 - 0.01 * nx, y0 - 0.01 * ny, z0 - 0.01 * nz
  xm1, ym1, zm1 = xm + nx, ym + ny, zm + nz
  rwall_nids = [
      cur_nid for cur_nid in exterior_nids if projs[cur_nid] <= min_proj + 15.0
  ]

  e_mod = float(params["housing_modulus_mpa"])
  nu_val = float(params["housing_poisson"])
  yield_scale = float(params["housing_yield_scale"])
  qa = float(params["viscosity_qa"])
  qb = float(params["viscosity_qb"])

  vx = -DROP_VELOCITY_MM_S * nx
  vy = -DROP_VELOCITY_MM_S * ny
  vz = -DROP_VELOCITY_MM_S * nz

  all_part_ids = [pid for pid, _, _, _ in PART_SPECS]
  all_nids = sorted(coords)

  lines: list[str] = [
      "#RADIOSS STARTER",
      "# Clean-Room IEC 60068-2-31 / MIL-STD-810H Parametric 3D Smartphone Drop Model",
      "/BEGIN",
      f"{case_tag:<20}",
      "      2022         0",
      "                  Mg                  mm                   s",
      "                  Mg                  mm                   s",
      # Reference PC/ABS ductile polymer stress-strain table (/FUNCT/1)
      "/FUNCT/1",
      "Housing_Polymer_Yield_Curve",
      f"{0.0:20.6f}{45.0:20.6f}",
      f"{0.05:20.6f}{50.0:20.6f}",
      f"{0.15:20.6f}{55.0:20.6f}",
      f"{0.35:20.6f}{60.0:20.6f}",
      f"{0.60:20.6f}{65.0:20.6f}",
      # Gravity constant unit curve (/FUNCT/2)
      "/FUNCT/2",
      "Gravity_Constant_Curve",
      f"{0.0:20.6f}{1.0:20.6f}",
      f"{1.0:20.6f}{1.0:20.6f}",
      # Material 1: Protective Polymer Housing (/MAT/PLAS_TAB/1, tunable E, Nu, Fscale)
      "/MAT/PLAS_TAB/1",
      "Housing_Polymer",
      "#              RHO_I",
      "             1.10E-9                   0",
      "#                  E                  Nu               EPS_p               EPS_t               EPS_m",
      f"{e_mod:20.6f}{nu_val:20.6f}                 0.0                 0.0                 0.0",
      "#  N_funct   Fsmooth               Chard               F_cut             EPS_f1             EPS_f2",
      "         1         0                 0.0                 0.0                 0.0                 0.0",
      "#              V_fac             C_hard2                VP",
      "                 0.0                 0.0         0",
      "#  fct_ID1",
      "         1",
      "#           Eps_dot1",
      "                 0.0",
      "#           Fscale_1",
      f"{yield_scale:20.6f}",
      # Material 2: Aluminosilicate Cover Glass (E = 70,000 MPa, nu = 0.23)
      "/MAT/ELAST/2",
      "Aluminosilicate_Glass",
      "#              RHO_I",
      "             2.50E-9                   0",
      "#                  E                  Nu",
      "             70000.0                0.23",
      # Material 3: Homogenized Li-ion Pouch Battery (Sahraei et al. 2012)
      "/MAT/PLAS_JOHNS/3",
      "LiIon_Pouch_Cell",
      "#              RHO_I",
      "             2.20E-9                   0",
      "#                  E                  Nu     Iflag",
      "               500.0                0.30         0",
      "#                  a                   b                   n           EPS_p_max            SIG_max0",
      "                25.0                40.0                0.45                 0.0                 0.0",
      "#                  c           EPS_DOT_0       ICC   Fsmooth               F_cut               Chard",
      "                 0.0                 0.0         0         0                 0.0                 0.0",
      "#                  m              T_melt              rhoC_p                 T_r",
      "                 1.0              1000.0                 0.0               298.0",
      # Material 4: FR-4 Epoxy Fiberglass PCB (IPC-4101 / JEDEC JESD22-B111)
      "/MAT/ELAST/4",
      "FR4_PCB",
      "#              RHO_I",
      "             1.85E-9                   0",
      "#                  E                  Nu",
      "             18000.0                0.18",
      # Material 5: Silicon / EMC IC Packages
      "/MAT/ELAST/5",
      "Silicon_IC_Package",
      "#              RHO_I",
      "             2.33E-9                   0",
      "#                  E                  Nu",
      "            110000.0                0.28",
      # Material 6: Aluminum Camera Module Housing
      "/MAT/ELAST/6",
      "Aluminum_Camera",
      "#              RHO_I",
      "             2.70E-9                   0",
      "#                  E                  Nu",
      "             70000.0                0.33",
      # Material 7: Internal Magnesium/Polymer Display Midframe Carrier
      "/MAT/ELAST/7",
      "Midframe_Carrier",
      "#              RHO_I",
      "             1.75E-9                   0",
      "#                  E                  Nu",
      "             10000.0                0.30",
      # Property 1: Standard HEPH 8-node brick for internal & glass parts
      "/PROP/SOLID/1",
      "Prop_Internal_Solid",
      "#   Isolid    Ismstr   Icpre   Itetra4   Itetra10    Imas   Iframe",
      "        24         2       0         0         0       0        0",
      "#                 qa                  qb                   h            Lambda_V               Mu_V",
      "                1.10                0.05                 0.0                 0.0                 0.0",
      "#    dn_v       dtmin   Istrain",
      "                 0.0         0",
      # Property 2: Tunable HEPH 8-node brick for Part 2 Polymer Housing (qa, qb)
      "/PROP/SOLID/2",
      "Prop_Housing_Solid",
      "#   Isolid    Ismstr   Icpre   Itetra4   Itetra10    Imas   Iframe",
      "        24         2       0         0         0       0        0",
      "#                 qa                  qb                   h            Lambda_V               Mu_V",
      f"{qa:20.6f}{qb:20.6f}                 0.0                 0.0                 0.0",
      "#    dn_v       dtmin   Istrain",
      "                 0.0         0",
  ]

  for pid, pname, prop_id, mat_id in PART_SPECS:
    lines.extend([
        f"/PART/{pid}",
        pname,
        "#    prop_ID     mat_ID  subset_ID",
        f"{prop_id:10d}{mat_id:10d}         0",
    ])

  lines.append("/NODE")
  for cur_nid in all_nids:
    x, y, z = coords[cur_nid]
    lines.append(f"{cur_nid:10d}{x:20.6f}{y:20.6f}{z:20.6f}")

  for pid, _, _, _ in PART_SPECS:
    elems = part_bricks[pid]
    if not elems:
      continue
    lines.append(f"/BRICK/{pid}")
    for e_tuple in elems:
      lines.append("".join(f"{val:10d}" for val in e_tuple))

  lines.extend([
      "/GRNOD/NODE/1",
      "All_Phone_Nodes",
      *_format_id_list(all_nids),
      "/GRNOD/NODE/99",
      "RWALL_Impact_Nodes",
      *_format_id_list(rwall_nids),
      "/INIVEL/TRA/1",
      "Drop_Impact_Velocity_1_5m",
      "#                 Vx                  Vy                  Vz   Gnod_id   Skew_id",
      f"{vx:20.6f}{vy:20.6f}{vz:20.6f}         1         0",
      "/GRAV/1",
      "Gravity_X",
      "#  fct_IDt       Dir   skew_ID   sens_ID   grnod_ID                                     Ascale_x            Fscale_y",
      f"         2         X         0         0         1                             0.0{-GRAVITY_MM_S2 * nx:20.6f}",
      "/GRAV/2",
      "Gravity_Y",
      "#  fct_IDt       Dir   skew_ID   sens_ID   grnod_ID                                     Ascale_x            Fscale_y",
      f"         2         Y         0         0         1                             0.0{-GRAVITY_MM_S2 * ny:20.6f}",
      "/GRAV/3",
      "Gravity_Z",
      "#  fct_IDt       Dir   skew_ID   sens_ID   grnod_ID                                     Ascale_x            Fscale_y",
      f"         2         Z         0         0         1                             0.0{-GRAVITY_MM_S2 * nz:20.6f}",
      "/RWALL/PLANE/1",
      "Rigid_Floor_Plane",
      "#  node_ID     Slide grnod_ID1 grnod_ID2",
      "         0         2        99         0",
      "#           D_search                fric            Diameter                ffac       ifq",
      "                 4.0                0.30                 0.0                 0.0         0",
      "#                 XM                  YM                  ZM",
      f"{xm:20.6f}{ym:20.6f}{zm:20.6f}",
      "#               X_M1                Y_M1                Z_M1",
      f"{xm1:20.6f}{ym1:20.6f}{zm1:20.6f}",
      "/TH/PART/1",
      "Phone_Parts_TH",
      "DEF",
      *_format_id_list(all_part_ids),
      "/TH/RWALL/2",
      "Rigid_Floor_TH",
      "FNX       FNY       FNZ       FTX       FTY       FTZ",
      "         1",
      "/END",
      "",
  ])

  rad_0000 = case_dir / f"{case_tag}_0000.rad"
  rad_0001 = case_dir / f"{case_tag}_0001.rad"
  rad_0000.write_text("\n".join(lines), encoding="utf-8")

  anim_dt = max(t_end_s / 5.0, 5.0e-5)
  rad_0001.write_text(
      f"/RUN/{case_tag}/1/\n"
      f"{t_end_s:.6f}\n"
      "/VERS/2022\n"
      "/ANIM/DT\n"
      f"0.0 {anim_dt:.6f}\n"
      "/ANIM/ELEM/VONM\n"
      "/ANIM/ELEM/EPSP\n"
      "/ANIM/VECT/DISP\n"
      "/ANIM/VECT/VEL\n"
      "/PRINT/-200\n"
      "/TFILE/0\n"
      "5e-6\n"
      "/DT/NODA/CST/0\n"
      "0.9 1.5e-7\n",
      encoding="utf-8",
  )

  return rad_0000, rad_0001
