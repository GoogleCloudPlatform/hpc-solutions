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
"""OpenRADIOSS structural crashworthiness runner for parametric bumper beams.

Evaluates a clean-room Apache-2.0 14-part (7 left/right symmetric pairs)
IIHS/RCAR/FMVSS-581 automotive bumper beam and crash-box assembly (DP600 crash
boxes + DP1000 double-cell bumper beam) impacting a vertical Ø254 mm rigid pole
at 10 m/s in OpenRADIOSS. Also supports Bring-Your-Own-Model (BYOM) evaluation
of custom user-supplied OpenRADIOSS `.rad` decks via `BUMPER_MODEL_PATH`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import contextlib
import csv
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import threading
import time
from typing import Any

import numpy as np

from src import bumper_mesh_generator

PART_GROUPS = bumper_mesh_generator.PART_GROUPS
POLE_DIAMETER_MM = bumper_mesh_generator.POLE_DIAMETER_MM
PROP_KEY_SPECS = bumper_mesh_generator.PROP_KEY_SPECS
write_parametric_bumper_decks = (
    bumper_mesh_generator.write_parametric_bumper_decks
)

# Canonical parameter bounds: (min_val, max_val, baseline_val)
PARAMETER_SPEC: dict[str, tuple[float, float, float]] = {
    # 7 Symmetric Shell Part Gauges (mm)
    "t_crash_box_upper": (0.8, 3.5, 2.2),  # Parts 1 & 8 (DP600)
    "t_crash_box_lower": (0.8, 3.5, 2.2),  # Parts 2 & 9 (DP600)
    "t_beam_upper": (0.8, 3.5, 1.8),       # Parts 3 & 10 (DP1000)
    "t_beam_mid": (0.8, 3.5, 1.8),         # Parts 4 & 11 (DP1000 central web)
    "t_beam_lower": (0.8, 3.5, 1.8),       # Parts 5 & 12 (DP1000)
    "t_beam_front": (0.8, 3.5, 1.8),       # Parts 6 & 13 (DP1000 impact face)
    "t_beam_rear": (0.8, 3.5, 1.8),        # Parts 7 & 14 (DP1000 backing wall)
    # 7 Continuous 3D Nodal Geometry Morphing Parameters
    "beam_arch_depth_mm": (-20.0, 25.0, 0.0),      # Forward arch bow at Y=0 (mm)
    "beam_depth_scale": (0.75, 1.35, 1.0),         # Central box X-depth multiplier
    "beam_height_taper": (-0.25, 0.25, 0.0),       # Central vertical Z-height taper
    "front_flute_depth_mm": (-12.0, 12.0, 0.0),    # Front face stiffening flute (mm)
    "mid_rib_corrugation_mm": (-15.0, 15.0, 0.0),  # Internal web corrugation (mm)
    "crash_box_taper": (-0.15, 0.15, 0.0),         # Crash-box axial flare/taper
    "crash_box_bead_amp_mm": (-6.0, 6.0, 0.0),     # Alternating crush-trigger beads (mm)
}

PARAMETER_KEYS: list[str] = list(PARAMETER_SPEC.keys())
BASELINE_PARAMS: dict[str, float] = {
    k: spec[2] for k, spec in PARAMETER_SPEC.items()
}
BOUNDS: dict[str, tuple[float, float]] = {
    k: (spec[0], spec[1]) for k, spec in PARAMETER_SPEC.items()
}

# Crashworthiness objective constants (IIHS/RCAR 36 km/h rigid pole impact)
RBODY_IMPACTOR_MASS_KG = 125.0
INITIAL_VELOCITY_MM_MS = -10.0  # -10.0 mm/ms = -10.0 m/s (36 km/h pole impact)
SIMULATION_TSTOP_MS = 5.0
PEAK_FORCE_LIMIT_KN = 115.0
INTRUSION_LIMIT_MM = 43.0
MIN_INTERNAL_ENERGY_J = 2500.0
_MORPH_EXEC_TIMEOUT_SEC = 30


@contextlib.contextmanager
def _morph_timeout_guard(
    seconds: int = _MORPH_EXEC_TIMEOUT_SEC,
) -> Iterator[None]:
  """Bounds untrusted candidate custom_morph_fn execution via SIGALRM."""
  if (
      not hasattr(signal, "SIGALRM")
      or threading.current_thread() is not threading.main_thread()
  ):
    yield
    return

  def _handle_alarm(signum: int, frame: Any) -> None:
    del signum, frame
    raise TimeoutError(
        f"Candidate custom_morph_fn timed out after {seconds}s."
    )

  prev_handler = signal.signal(signal.SIGALRM, _handle_alarm)
  signal.alarm(seconds)
  try:
    yield
  finally:
    signal.alarm(0)
    signal.signal(signal.SIGALRM, prev_handler)


def find_openradioss_root() -> pathlib.Path:
  """Locates the OpenRADIOSS installation directory."""
  candidates = [
      os.environ.get("OPENRADIOSS_PATH", ""),
      "/opt/OpenRadioss",
      "/app/OpenRadioss",
  ]
  for cand in candidates:
    if cand and (pathlib.Path(cand) / "exec" / "starter_linux64_gf_sp").exists():
      return pathlib.Path(cand)
  raise FileNotFoundError(
      "Could not locate OpenRADIOSS binaries (starter_linux64_gf_sp). "
      "Set OPENRADIOSS_PATH or install under /opt/OpenRadioss."
  )


def resolve_custom_model_path(
    model_path: str | pathlib.Path | None = None,
) -> pathlib.Path | None:
  """Resolves optional BYOM user-supplied OpenRADIOSS `.rad` deck path."""
  raw = model_path if model_path is not None else os.environ.get("BUMPER_MODEL_PATH", "").strip()
  if not raw:
    return None
  resolved = pathlib.Path(raw)
  if not resolved.is_file():
    raise FileNotFoundError(
        f"BYOM BUMPER_MODEL_PATH file does not exist: {resolved}"
    )
  return resolved


def validate_and_sanitize_params(
    raw_design: Mapping[str, Any],
) -> tuple[
    dict[str, float],
    Callable[..., tuple[float, float, float]] | None,
    list[str],
]:
  """Validates candidate design parameters against physical bounds."""
  if not isinstance(raw_design, Mapping):
    raise ValueError(
        f"Design output must be a dict/Mapping, got {type(raw_design).__name__}"
    )

  params: dict[str, float] = {}
  warnings: list[str] = []

  for key, (low, high, default_val) in PARAMETER_SPEC.items():
    val = raw_design.get(key, default_val)
    try:
      fval = float(val)
    except (TypeError, ValueError) as exc:
      raise ValueError(f"Parameter '{key}' is not a valid float: {val}") from exc
    if not math.isfinite(fval):
      raise ValueError(f"Parameter '{key}' is non-finite: {fval}")
    if fval < low or fval > high:
      warnings.append(
          f"Parameter '{key}'={fval:.4f} outside [{low}, {high}]; clipped."
      )
      fval = max(low, min(high, fval))
    params[key] = fval

  custom_morph_fn = raw_design.get("custom_morph_fn")
  if custom_morph_fn is not None and not callable(custom_morph_fn):
    raise ValueError("'custom_morph_fn' must be callable if provided.")

  return params, custom_morph_fn, warnings


def _prepare_byom_deck(
    custom_model_path: pathlib.Path,
    run_dir: pathlib.Path,
    params: Mapping[str, float],
) -> tuple[pathlib.Path, pathlib.Path]:
  """Stages a user-supplied BYOM `.rad` deck, normalizing runname and shell gauges."""
  run_dir.mkdir(parents=True, exist_ok=True)
  lines = custom_model_path.read_text(encoding="utf-8", errors="replace").splitlines(
      keepends=True
  )

  # Normalize /BEGIN runname to "bumper" for Starter/Engine outputs.
  for idx, line in enumerate(lines):
    if line.strip().upper() == "/BEGIN":
      j = idx + 1
      while j < len(lines) and (
          lines[j].lstrip().startswith("#") or not lines[j].strip()
      ):
        j += 1
      if j < len(lines) and not lines[j].lstrip().startswith("/"):
        lines[j] = "bumper\n"
      break

  # Update matching /PROP/SHELL/101..107 thicknesses if the BYOM deck defines them
  prop_map = {f"/PROP/SHELL/{pid}": float(params[key]) for pid, key in PROP_KEY_SPECS}
  idx = 0
  while idx < len(lines):
    header = lines[idx].strip()
    if header in prop_map and idx + 7 < len(lines):
      thick = prop_map[header]
      # Locate the thickness card line (3rd numeric line after /PROP/SHELL/<id>)
      num_seen = 0
      j = idx + 2
      while j < len(lines) and not lines[j].startswith("/"):
        if not lines[j].startswith("#") and lines[j].strip():
          num_seen += 1
          if num_seen == 3:
            lines[j] = (
                f"         5         1{thick:20.6f}                 0.0"
                "                   1         1\n"
            )
            break
        j += 1
    idx += 1

  rad_0000 = run_dir / "bumper_0000.rad"
  rad_0001 = run_dir / "bumper_0001.rad"
  rad_0000.write_text("".join(lines), encoding="utf-8")

  # Check for a companion *_0001.rad next to the user's BYOM deck
  companion_0001 = custom_model_path.with_name(
      custom_model_path.name.replace("_0000.rad", "_0001.rad")
  )
  if companion_0001 != custom_model_path and companion_0001.is_file():
    engine_lines = companion_0001.read_text(
        encoding="utf-8", errors="replace"
    ).splitlines(keepends=True)
    for idx, line in enumerate(engine_lines):
      m_run = re.match(
          r"^/RUN/[^/\s]+(?:/(\d+))?/?$", line.strip(), flags=re.IGNORECASE
      )
      if m_run:
        run_num = m_run.group(1) or "1"
        engine_lines[idx] = f"/RUN/bumper/{run_num}/\n"
        break
    rad_0001.write_text("".join(engine_lines), encoding="utf-8")
  else:
    rad_0001.write_text(
        "/RUN/bumper/1/\n"
        f"                 {SIMULATION_TSTOP_MS:.1f}\n"
        "/VERS/2022\n"
        "/ANIM/DT\n"
        f"0.0 {SIMULATION_TSTOP_MS / 2.0:.2f}\n"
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


def _parse_starter_structural_mass(
    starter_out_path: pathlib.Path,
) -> float | None:
  """Parses exact unscaled total mass from starter .out and subtracts RBODY mass."""
  if not starter_out_path.exists():
    return None
  lines = starter_out_path.read_text(encoding="utf-8", errors="replace").splitlines()
  for idx, line in enumerate(lines):
    if "TOTAL MASS AND MASS CENTER" in line:
      for j in range(idx + 1, min(idx + 8, len(lines))):
        toks = lines[j].split()
        if len(toks) >= 4:
          try:
            total_mass = float(toks[0])
            return max(0.1, total_mass - RBODY_IMPACTOR_MASS_KG)
          except ValueError:
            continue
  return None


def _parse_vtk_plastic_strain_and_mesh(
    vtk_path: pathlib.Path,
) -> dict[str, Any]:
  """Extracts per-part plastic strain stats and compact top-view mesh snapshot."""
  if not vtk_path.exists():
    return {}

  lines = vtk_path.read_text(encoding="utf-8", errors="replace").splitlines()

  points: list[list[float]] = []
  cells: list[list[int]] = []
  part_ids: list[int] = []
  eps_u: list[float] = []
  eps_l: list[float] = []

  mode: str | None = None
  pts_remaining = 0
  cells_remaining = 0

  for raw_line in lines:
    s = raw_line.strip()
    if not s:
      continue
    if s.startswith("POINTS "):
      pts_remaining = int(s.split()[1])
      mode = "points"
      continue
    elif s.startswith("CELLS "):
      cells_remaining = int(s.split()[1])
      mode = "cells"
      continue
    elif s.startswith("CELL_TYPES") or s.startswith("POINT_DATA"):
      mode = None
      continue
    elif s.startswith("SCALARS PART_ID"):
      mode = "part"
      continue
    elif s.startswith("SCALARS 2DELEM_Plastic_Strain_Upper"):
      mode = "eps_u"
      continue
    elif s.startswith("SCALARS 2DELEM_Plastic_Strain_Lower"):
      mode = "eps_l"
      continue
    elif (
        s.startswith("SCALARS ")
        or s.startswith("VECTORS ")
        or s.startswith("TENSORS ")
    ):
      mode = None
      continue
    elif s.startswith("LOOKUP_TABLE"):
      continue

    if mode == "points" and pts_remaining > 0:
      toks = [float(x) for x in s.split()]
      for k in range(0, len(toks), 3):
        points.append([toks[k], toks[k + 1], toks[k + 2]])
        pts_remaining -= 1
    elif mode == "cells" and cells_remaining > 0:
      toks = [int(x) for x in s.split()]
      n_verts = toks[0]
      cells.append(toks[1 : 1 + n_verts])
      cells_remaining -= 1
    elif mode == "part":
      part_ids.extend(int(float(x)) for x in s.split())
    elif mode == "eps_u":
      eps_u.extend(float(x) for x in s.split())
    elif mode == "eps_l":
      eps_l.extend(float(x) for x in s.split())

  part_eps: dict[int, list[float]] = {}
  elem_eps: list[float] = []
  for p, eu, el in zip(part_ids, eps_u, eps_l):
    e_val = max(eu, el)
    elem_eps.append(e_val)
    part_eps.setdefault(p, []).append(e_val)

  part_strain_summary: dict[str, dict[str, float]] = {}
  for gname, (p_left, p_right) in PART_GROUPS.items():
    vals = part_eps.get(p_left, []) + part_eps.get(p_right, [])
    if vals:
      plastic_cnt = sum(1 for v in vals if v > 1e-3)
      part_strain_summary[gname] = {
          "max_eps": round(max(vals), 4),
          "mean_eps": round(sum(vals) / len(vals), 5),
          "plastic_elem_pct": round(100.0 * plastic_cnt / len(vals), 1),
      }

  # Extract top-view (X, Y) shell polygons for controller comparison plots
  top_shell_set = {1, 3, 4, 6, 7, 8, 10, 11, 13, 14}
  sampled_polys: list[dict[str, Any]] = []
  for idx in range(min(len(cells), len(part_ids), len(elem_eps))):
    pid = part_ids[idx]
    if part_strain_summary and pid not in top_shell_set:
      continue
    cell = cells[idx]
    if len(cell) not in (3, 4):
      continue
    xy = [[round(points[v][0], 1), round(points[v][1], 1)] for v in cell]
    sampled_polys.append({
        "xy": xy,
        "p": pid,
        "eps": round(elem_eps[idx], 4),
    })
  sampled_polys.sort(key=lambda item: item["eps"])

  return {
      "part_strain_summary": part_strain_summary,
      "sampled_polys": sampled_polys,
  }


def _find_csv_column(
    headers: list[str],
    keywords: tuple[str, ...],
    fallback_idx: int | None = None,
) -> int | None:
  """Locates a column index in OpenRADIOSS th_to_csv output by header match."""
  upper_headers = [h.upper() for h in headers]
  for kw in keywords:
    kw_up = kw.upper()
    for idx, hdr in enumerate(upper_headers):
      if kw_up in hdr:
        return idx
  return fallback_idx if fallback_idx is not None and fallback_idx < len(headers) else None


def compute_crashworthiness_score(metrics: Mapping[str, float]) -> dict[str, float]:
  """Computes the composite crashworthiness score and individual penalty terms.

  Maximizes Specific Energy Absorption (SEA = E_internal / m_structural) and
  Crush Force Efficiency (CFE = F_mean / F_peak), subject to engineering
  penalties on excessive peak impact force, pole intrusion, and energy shortfall.

  Args:
    metrics: Simulation summary metrics dictionary containing `sea_J_per_kg`,
      `cfe`, `peak_force_kN`, `max_intrusion_mm`, `internal_energy_J`, and
      optional `mass_scaling_pct`.

  Returns:
    Dictionary with `crashworthiness_score`, `base_sea_cfe_term`, and
    individual penalty components.
  """
  sea = float(metrics["sea_J_per_kg"])
  cfe = float(metrics["cfe"])
  f_peak = float(metrics["peak_force_kN"])
  intrusion = float(metrics["max_intrusion_mm"])
  e_int = float(metrics["internal_energy_J"])
  mass_err_pct = float(metrics.get("mass_scaling_pct", 0.0))

  base_term = sea * (0.70 + 0.30 * cfe)
  force_penalty = 1.5 * max(0.0, f_peak - PEAK_FORCE_LIMIT_KN)
  intrusion_penalty = 15.0 * max(0.0, intrusion - INTRUSION_LIMIT_MM)
  energy_penalty = 0.08 * max(0.0, MIN_INTERNAL_ENERGY_J - e_int)
  mass_err_penalty = 10.0 * max(0.0, mass_err_pct - 2.0)

  total_score = (
      base_term
      - force_penalty
      - intrusion_penalty
      - energy_penalty
      - mass_err_penalty
  )
  return {
      "crashworthiness_score": float(total_score),
      "base_sea_cfe_term": float(base_term),
      "force_penalty": float(force_penalty),
      "intrusion_penalty": float(intrusion_penalty),
      "energy_penalty": float(energy_penalty),
      "mass_err_penalty": float(mass_err_penalty),
  }


def run_openradioss_simulation(
    raw_design: Mapping[str, Any],
    run_dir: pathlib.Path,
    num_threads: int = 4,
    cleanup: bool = True,
    model_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Runs a complete OpenRADIOSS starter + engine + post-processing workflow.

  By default generates a clean-room Apache-2.0 parametric IIHS/RCAR/FMVSS-581
  bumper beam and crash-box assembly. If `model_path` or `BUMPER_MODEL_PATH` is
  set, evaluates that user-supplied BYOM OpenRADIOSS starter deck instead.

  Args:
    raw_design: Candidate design mapping of shell gauges and morph parameters.
    run_dir: Working directory for OpenRADIOSS starter/engine files.
    num_threads: Number of OpenMP solver threads.
    cleanup: Whether to delete `run_dir` after parsing results.
    model_path: Optional BYOM OpenRADIOSS starter deck path override.

  Returns:
    Dictionary containing validity status, crash metrics, curves, and score.
  """
  params, custom_morph_fn, warnings = validate_and_sanitize_params(raw_design)
  openradioss_root = find_openradioss_root()
  byom_path = resolve_custom_model_path(model_path)

  if run_dir.exists():
    shutil.rmtree(run_dir)
  run_dir.mkdir(parents=True, exist_ok=True)

  try:
    if byom_path is not None:
      _prepare_byom_deck(custom_model_path=byom_path, run_dir=run_dir, params=params)
      geometry_source = f"byom:{byom_path.name}"
    else:
      morph_guard = (
          _morph_timeout_guard()
          if custom_morph_fn is not None
          else contextlib.nullcontext()
      )
      with morph_guard:
        write_parametric_bumper_decks(
            run_dir=run_dir,
            params=params,
            rbody_mass_kg=RBODY_IMPACTOR_MASS_KG,
            initial_velocity_mm_ms=INITIAL_VELOCITY_MM_MS,
            t_stop_ms=SIMULATION_TSTOP_MS,
            custom_morph_fn=custom_morph_fn,
        )
      geometry_source = "clean_room_iihs_rcar_parametric"

    env = os.environ.copy()
    env["OPENRADIOSS_PATH"] = str(openradioss_root)
    env["RAD_CFG_PATH"] = str(openradioss_root / "hm_cfg_files")
    ext_hm = openradioss_root / "extlib" / "hm_reader" / "linux64"
    ext_h3d = openradioss_root / "extlib" / "h3d" / "lib" / "linux64"
    env["LD_LIBRARY_PATH"] = (
        f"{ext_hm}:{ext_h3d}:{env.get('LD_LIBRARY_PATH', '')}"
    )
    env["OMP_STACKSIZE"] = "400m"

    starter_bin = openradioss_root / "exec" / "starter_linux64_gf_sp"
    engine_bin = openradioss_root / "exec" / "engine_linux64_gf_sp"
    th_to_csv_bin = openradioss_root / "exec" / "th_to_csv_linux64_gf"
    anim_to_vtk_bin = openradioss_root / "exec" / "anim_to_vtk_linux64_gf"

    t_start = time.time()
    starter_proc = subprocess.run(
        [str(starter_bin), "-i", "bumper_0000.rad", "-np", "1"],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    starter_out_path = run_dir / "bumper_0000.out"
    starter_out = (
        starter_out_path.read_text(encoding="utf-8", errors="replace")
        if starter_out_path.exists()
        else starter_proc.stdout
    )
    if starter_proc.returncode != 0 or "ERROR(S) DETECTED" in starter_out:
      raise RuntimeError(
          f"OpenRADIOSS starter failed (rc={starter_proc.returncode}):\n"
          f"{starter_out[-1200:]}"
      )

    engine_proc = subprocess.run(
        [str(engine_bin), "-i", "bumper_0001.rad", "-nt", str(num_threads)],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    engine_out_path = run_dir / "bumper_0001.out"
    engine_out = (
        engine_out_path.read_text(encoding="utf-8", errors="replace")
        if engine_out_path.exists()
        else engine_proc.stdout
    )
    if "NORMAL TERMINATION" not in engine_out:
      raise RuntimeError(
          f"OpenRADIOSS engine did not terminate normally:\n{engine_out[-1200:]}"
      )

    subprocess.run(
        [str(th_to_csv_bin), "bumperT01"],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    vtk_info: dict[str, Any] = {}
    anim_files = sorted(
        p for p in run_dir.glob("bumperA*") if not p.name.endswith(".vtk")
    )
    if anim_files:
      anim_final = anim_files[-1]
      vtk_path = run_dir / f"{anim_final.name}.vtk"
      with open(vtk_path, "w", encoding="utf-8") as vf:
        subprocess.run(
            [str(anim_to_vtk_bin), anim_final.name],
            cwd=run_dir,
            env=env,
            stdout=vf,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
      vtk_info = _parse_vtk_plastic_strain_and_mesh(vtk_path)

    elapsed_s = time.time() - t_start

    # Parse time-history CSV robustly by header column name
    csv_path = run_dir / "bumperT01.csv"
    with open(csv_path, "r", encoding="utf-8") as f:
      raw_rows = list(csv.reader(f))
    if len(raw_rows) < 11:
      raise RuntimeError(
          f"Time-history CSV has insufficient rows ({len(raw_rows) - 1})"
      )
    headers = raw_rows[0]
    rows = [[float(x) for x in r] for r in raw_rows[1:] if r]

    t_col = _find_csv_column(headers, ("TIME",), fallback_idx=0) or 0
    ie_col = _find_csv_column(headers, ("INTERNAL ENERGY",), fallback_idx=1) or 1
    ke_col = _find_csv_column(headers, ("KINETIC ENERGY",), fallback_idx=2) or 2
    px_col = _find_csv_column(headers, ("X-MOMENTUM",), fallback_idx=3) or 3
    m_col = _find_csv_column(headers, ("MASS",), fallback_idx=6) or 6
    sp_col = _find_csv_column(headers, ("SPRING ENERGY",), fallback_idx=10)
    ct_col = _find_csv_column(headers, ("CONTACT ENERGY",), fallback_idx=11)
    hg_col = _find_csv_column(headers, ("HOURGLASS ENERGY",), fallback_idx=12)
    rw_col = _find_csv_column(
        headers, ("RIGID_POLE", "RWALL", "POLE"), fallback_idx=None
    )
    rb_col = _find_csv_column(headers, ("BIW_SLED", "RBODY"), fallback_idx=None)

    t_arr = [r[t_col] for r in rows]
    ie_arr = [r[ie_col] for r in rows]
    ke_arr = [r[ke_col] for r in rows]
    px_arr = [r[px_col] for r in rows]
    m_arr = [r[m_col] for r in rows]
    spring_e_arr = [r[sp_col] for r in rows] if sp_col is not None else [0.0] * len(rows)
    contact_e_arr = [r[ct_col] for r in rows] if ct_col is not None else [0.0] * len(rows)
    hourglass_e_arr = [r[hg_col] for r in rows] if hg_col is not None else [0.0] * len(rows)
    rw_imp_arr = [r[rw_col] for r in rows] if rw_col is not None else None
    rbody_f_arr = [abs(r[rb_col]) for r in rows] if rb_col is not None else [0.0] * len(rows)

    starter_struct_mass = _parse_starter_structural_mass(starter_out_path)
    if starter_struct_mass is None:
      starter_struct_mass = max(0.1, m_arr[0] - RBODY_IMPACTOR_MASS_KG)

    mass_scaling_pct = (
        100.0
        * max(0.0, m_arr[-1] - (RBODY_IMPACTOR_MASS_KG + starter_struct_mass))
        / (RBODY_IMPACTOR_MASS_KG + starter_struct_mass)
    )

    forces_kn = [0.0]
    intrusion_mm = [0.0]
    vel_m_s = [px_arr[0] / m_arr[0]]
    for i in range(1, len(rows)):
      dt = t_arr[i] - t_arr[i - 1]
      v_curr = px_arr[i] / m_arr[i]
      vel_m_s.append(v_curr)
      if dt > 1e-9:
        if rw_imp_arr is not None:
          f_rw = max(0.0, -(rw_imp_arr[i] - rw_imp_arr[i - 1]) / dt)
        else:
          # Momentum-rate fallback if a BYOM deck omits /TH/RWALL
          f_rw = max(0.0, (px_arr[i] - px_arr[i - 1]) / dt)
        forces_kn.append(f_rw)
        v_avg = 0.5 * (abs(v_curr) + abs(vel_m_s[i - 1]))
        intrusion_mm.append(intrusion_mm[-1] + v_avg * dt)
      else:
        forces_kn.append(forces_kn[-1])
        intrusion_mm.append(intrusion_mm[-1])

    final_ie = ie_arr[-1]
    sea = final_ie / starter_struct_mass
    f_peak = max(forces_kn[1:])
    f_mean = sum(forces_kn[1:]) / len(forces_kn[1:])
    cfe = f_mean / f_peak if f_peak > 1e-6 else 0.0
    max_intrusion = intrusion_mm[-1]

    metrics = {
        "structural_mass_kg": round(starter_struct_mass, 4),
        "internal_energy_J": round(final_ie, 2),
        "sea_J_per_kg": round(sea, 3),
        "peak_force_kN": round(f_peak, 3),
        "mean_force_kN": round(f_mean, 3),
        "cfe": round(cfe, 4),
        "max_intrusion_mm": round(max_intrusion, 3),
        "final_velocity_m_s": round(vel_m_s[-1], 3),
        "hourglass_energy_J": round(hourglass_e_arr[-1], 2),
        "spring_energy_J": round(spring_e_arr[-1], 2),
        "contact_energy_J": round(contact_e_arr[-1], 2),
        "mass_scaling_pct": round(mass_scaling_pct, 4),
        "solver_elapsed_s": round(elapsed_s, 2),
    }
    score_breakdown = compute_crashworthiness_score(metrics)

    time_history = {
        "time_ms": [round(x, 4) for x in t_arr],
        "force_kN": [round(x, 3) for x in forces_kn],
        "intrusion_mm": [round(x, 3) for x in intrusion_mm],
        "internal_energy_J": [round(x, 2) for x in ie_arr],
        "kinetic_energy_J": [round(x, 2) for x in ke_arr],
        "velocity_m_s": [round(x, 3) for x in vel_m_s],
        "rbody_force_kN": [round(x, 3) for x in rbody_f_arr],
    }

    return {
        "score": score_breakdown["crashworthiness_score"],
        "geometry_source": geometry_source,
        "metrics": metrics,
        "score_breakdown": score_breakdown,
        "params": params,
        "warnings": warnings,
        "time_history": time_history,
        "part_strain_summary": vtk_info.get("part_strain_summary", {}),
        "sampled_polys": vtk_info.get("sampled_polys", []),
    }
  finally:
    if cleanup and run_dir.exists():
      shutil.rmtree(run_dir, ignore_errors=True)


def plot_crash_comparison(
    baseline_data: Mapping[str, Any],
    best_data: Mapping[str, Any],
    output_dir: pathlib.Path,
) -> list[pathlib.Path]:
  """Generates engineering comparison plots for Baseline vs. Evolved Bumper."""
  import matplotlib  # pylint: disable=g-import-not-at-top

  matplotlib.use("Agg")
  from matplotlib.collections import PolyCollection  # pylint: disable=g-import-not-at-top
  import matplotlib.pyplot as plt  # pylint: disable=g-import-not-at-top

  output_dir.mkdir(parents=True, exist_ok=True)
  saved_files: list[pathlib.Path] = []

  b_th = baseline_data["time_history"]
  e_th = best_data["time_history"]
  b_m = baseline_data["metrics"]
  e_m = best_data["metrics"]
  b_score = baseline_data["score"]
  e_score = best_data["score"]

  # 1. 4-Panel Crashworthiness Response Comparison
  fig, axes = plt.subplots(2, 2, figsize=(15, 11))

  # Panel (0, 0): Rigid-Pole Impact Force vs. Pole Intrusion
  ax = axes[0, 0]
  ax.plot(
      b_th["intrusion_mm"],
      b_th["force_kN"],
      "r--",
      linewidth=2.0,
      label=f"Baseline (F_peak={b_m['peak_force_kN']:.1f} kN, CFE={b_m['cfe']:.2f})",
  )
  ax.plot(
      e_th["intrusion_mm"],
      e_th["force_kN"],
      "b-",
      linewidth=2.5,
      label=f"AlphaEvolve Best (F_peak={e_m['peak_force_kN']:.1f} kN, CFE={e_m['cfe']:.2f})",
  )
  ax.axhline(
      PEAK_FORCE_LIMIT_KN,
      color="darkred",
      linestyle=":",
      alpha=0.8,
      label=f"Peak Force Limit ({PEAK_FORCE_LIMIT_KN:.0f} kN)",
  )
  ax.axvline(
      INTRUSION_LIMIT_MM,
      color="darkorange",
      linestyle=":",
      alpha=0.8,
      label=f"Intrusion Limit ({INTRUSION_LIMIT_MM:.1f} mm)",
  )
  ax.set_xlabel("Rigid-Pole Intrusion / Crush Displacement (mm)", fontsize=11)
  ax.set_ylabel("Rigid-Wall Impact Force (kN)", fontsize=11)
  ax.set_title("Force vs. Crush Displacement (OpenRADIOSS)", fontsize=13)
  ax.grid(True, linestyle="--", alpha=0.5)
  ax.legend(fontsize=9)

  # Panel (0, 1): Internal Energy Absorption vs. Time
  ax = axes[0, 1]
  ax.plot(
      b_th["time_ms"],
      b_th["internal_energy_J"],
      "r--",
      linewidth=2.0,
      label=(
          f"Baseline (IE={b_m['internal_energy_J']:.0f} J,"
          f" SEA={b_m['sea_J_per_kg']:.1f} J/kg)"
      ),
  )
  ax.plot(
      e_th["time_ms"],
      e_th["internal_energy_J"],
      "g-",
      linewidth=2.5,
      label=(
          f"AlphaEvolve Best (IE={e_m['internal_energy_J']:.0f} J,"
          f" SEA={e_m['sea_J_per_kg']:.1f} J/kg)"
      ),
  )
  ax.axhline(
      MIN_INTERNAL_ENERGY_J,
      color="gray",
      linestyle=":",
      alpha=0.8,
      label=f"Target Min IE ({MIN_INTERNAL_ENERGY_J:.0f} J)",
  )
  ax.set_xlabel("Time (ms)", fontsize=11)
  ax.set_ylabel("Absorbed Internal Energy (J)", fontsize=11)
  ax.set_title("Plastic & Strain Energy Absorption vs. Time", fontsize=13)
  ax.grid(True, linestyle="--", alpha=0.5)
  ax.legend(fontsize=9)

  # Panel (1, 0): 7 Symmetric Shell Gauges Comparison
  ax = axes[1, 0]
  gauge_keys = [
      "t_crash_box_upper",
      "t_crash_box_lower",
      "t_beam_upper",
      "t_beam_mid",
      "t_beam_lower",
      "t_beam_front",
      "t_beam_rear",
  ]
  gauge_labels = [
      "CB Upper\n(DP600)",
      "CB Lower\n(DP600)",
      "Beam Upper\n(DP1000)",
      "Beam Mid\n(DP1000)",
      "Beam Lower\n(DP1000)",
      "Beam Front\n(DP1000)",
      "Beam Rear\n(DP1000)",
  ]
  x_pos = np.arange(len(gauge_keys))
  width = 0.36
  b_gauges = [baseline_data["params"][k] for k in gauge_keys]
  e_gauges = [best_data["params"][k] for k in gauge_keys]
  ax.bar(
      x_pos - width / 2,
      b_gauges,
      width,
      color="#888888",
      edgecolor="black",
      label=f"Baseline (Mass={b_m['structural_mass_kg']:.2f} kg)",
  )
  ax.bar(
      x_pos + width / 2,
      e_gauges,
      width,
      color="#1f77b4",
      edgecolor="black",
      label=f"AlphaEvolve Best (Mass={e_m['structural_mass_kg']:.2f} kg)",
  )
  ax.set_xticks(x_pos)
  ax.set_xticklabels(gauge_labels, fontsize=9)
  ax.set_ylabel("Shell Thickness (mm)", fontsize=11)
  ax.set_title("Optimized 7-Part Shell Thickness Distribution", fontsize=13)
  ax.grid(True, axis="y", linestyle="--", alpha=0.5)
  ax.legend(fontsize=9)

  # Panel (1, 1): Relative Improvement Summary
  ax = axes[1, 1]
  metric_names = [
      "Crash Score",
      "SEA (J/kg)",
      "CFE (%)",
      "Peak Force\n(kN, lower=better)",
      "Struct Mass\n(kg, lower=better)",
  ]
  b_vals = [
      b_score,
      b_m["sea_J_per_kg"],
      b_m["cfe"] * 100.0,
      b_m["peak_force_kN"],
      b_m["structural_mass_kg"],
  ]
  e_vals = [
      e_score,
      e_m["sea_J_per_kg"],
      e_m["cfe"] * 100.0,
      e_m["peak_force_kN"],
      e_m["structural_mass_kg"],
  ]
  y_pos = np.arange(len(metric_names))
  pct_changes = [
      100.0 * (e - b) / max(abs(b), 1e-6) for b, e in zip(b_vals, e_vals)
  ]
  colors = [
      "#2ca02c" if (i < 3 and p > 0) or (i >= 3 and p < 0) else "#d62728"
      for i, p in enumerate(pct_changes)
  ]
  bars = ax.barh(y_pos, pct_changes, color=colors, edgecolor="black", alpha=0.85)
  ax.axvline(0.0, color="black", linewidth=1.0)
  ax.set_yticks(y_pos)
  ax.set_yticklabels(metric_names, fontsize=10)
  ax.set_xlabel("Relative Change vs. Baseline (%)", fontsize=11)
  ax.set_title("AlphaEvolve Crashworthiness Improvement Breakdown", fontsize=13)
  ax.grid(True, axis="x", linestyle="--", alpha=0.5)
  for bar, pct, bv, ev in zip(bars, pct_changes, b_vals, e_vals):
    ax.text(
        max(0.0, pct) + 2.0,
        bar.get_y() + bar.get_height() / 2.0,
        f"{pct:+.1f}% ({bv:.1f} -> {ev:.1f})",
        va="center",
        ha="left",
        fontsize=9,
        fontweight="bold",
    )
  ax.set_xlim(min(0.0, min(pct_changes)) - 10.0, max(pct_changes) + 48.0)

  fig.suptitle(
      f"OpenRADIOSS Bumper Beam & Crash Box Optimization — "
      f"Score: {b_score:.2f} -> {e_score:.2f}",
      fontsize=15,
      fontweight="bold",
  )
  fig.tight_layout(rect=[0, 0, 1, 0.96])
  resp_path = output_dir / "crash_response_comparison.png"
  fig.savefig(resp_path, dpi=250)
  plt.close(fig)
  saved_files.append(resp_path)

  # 2. Deformed FEA Mesh Comparison (Top-View X-Y colored by Plastic Strain)
  if baseline_data.get("sampled_polys") and best_data.get("sampled_polys"):
    fig, axes = plt.subplots(1, 2, figsize=(15, 7), sharey=True)
    pole_r = 0.5 * POLE_DIAMETER_MM
    all_x: list[float] = []
    all_y: list[float] = []
    for d in (baseline_data, best_data):
      for p in d["sampled_polys"]:
        for pt in p["xy"]:
          all_x.append(pt[0])
          all_y.append(pt[1])
    x_lo = min(all_x) - 2.0 * pole_r - 20.0
    x_hi = max(all_x) + 40.0
    y_abs = max(abs(min(all_y)), abs(max(all_y))) + 60.0

    for ax, data, label in [
        (axes[0], baseline_data, "Baseline Bumper Structure"),
        (axes[1], best_data, "AlphaEvolve Optimized Structure"),
    ]:
      polys = [p["xy"] for p in data["sampled_polys"]]
      strains = np.array([p["eps"] for p in data["sampled_polys"]])
      coll = PolyCollection(
          polys,
          array=strains,
          cmap="turbo",
          edgecolors="face",
          linewidths=0.15,
          clim=(0.0, 0.25),
      )
      ax.add_collection(coll)
      # Draw rigid pole circle (Ø254 mm) centered at impact interface
      theta = np.linspace(0, 2 * np.pi, 100)
      front_center_xs: list[float] = []
      poly_xs: list[float] = []
      for poly in polys:
        for pt in poly:
          poly_xs.append(pt[0])
          if abs(pt[1]) < 80.0:
            front_center_xs.append(pt[0])
      pole_contact_x = (
          min(front_center_xs) if front_center_xs else min(poly_xs)
      )
      pole_xc = pole_contact_x - pole_r
      ax.plot(
          pole_xc + pole_r * np.cos(theta),
          pole_r * np.sin(theta),
          "k--",
          linewidth=2.0,
          label="254mm Rigid Pole",
      )
      ax.set_xlim(x_lo, x_hi)
      ax.set_ylim(-y_abs, y_abs)
      ax.set_aspect("equal")
      m = data["metrics"]
      ax.set_title(
          f"{label}\nScore={data['score']:.1f} | SEA={m['sea_J_per_kg']:.1f} J/kg | "
          f"Mass={m['structural_mass_kg']:.2f} kg | F_peak={m['peak_force_kN']:.1f} kN",
          fontsize=11,
      )
      ax.set_xlabel("Longitudinal X (mm)", fontsize=11)
      ax.grid(True, linestyle="--", alpha=0.4)
      ax.legend(loc="upper right", fontsize=9)
    axes[0].set_ylabel("Lateral Span Y (mm)", fontsize=11)
    cbar = fig.colorbar(coll, ax=axes.ravel().tolist(), shrink=0.85, pad=0.02)
    cbar.set_label("Equivalent Plastic Strain (EPSP)", fontsize=11)
    mesh_path = output_dir / "bumper_deformed_mesh_comparison.png"
    fig.savefig(mesh_path, dpi=250, bbox_inches="tight")
    plt.close(fig)
    saved_files.append(mesh_path)

  return saved_files
