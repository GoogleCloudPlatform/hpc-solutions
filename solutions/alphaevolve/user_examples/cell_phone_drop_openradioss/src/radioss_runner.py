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
"""OpenRADIOSS multi-orientation 1.5 m smartphone drop runner and scorer.

Evaluates a clean-room Apache-2.0 7-part 3D hexahedral smartphone assembly
grounded in IEC 60068-2-31, MIL-STD-810H Method 516.8, and JEDEC JESD22-B111
across two concurrent 1.5 m drop orientations (`corner_drop` and
`screen_slap_drop`) in OpenRADIOSS. Also supports Bring-Your-Own-Model (BYOM)
evaluation of user-supplied `.rad` decks via `PHONE_MODEL_PATH`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from concurrent import futures
import contextlib
import csv
import glob
import math
import os
import pathlib
import shutil
import signal
import subprocess
import threading
import time
from typing import Any

import numpy as np

from src import phone_mesh_generator

PART_BATTERY = phone_mesh_generator.PART_BATTERY
PART_COVER_REAR = phone_mesh_generator.PART_COVER_REAR
PART_LCD_SCREEN = phone_mesh_generator.PART_LCD_SCREEN
PCB_IC_PART_IDS = phone_mesh_generator.PCB_IC_PART_IDS
build_parametric_phone_mesh = phone_mesh_generator.build_parametric_phone_mesh
write_parametric_phone_orientation_decks = (
    phone_mesh_generator.write_parametric_phone_orientation_decks
)

# Engineering limits and reference constants for the 1.5 m smartphone drop suite
BASELINE_HOUSING_MASS_G = 11.65
FIXED_INTERNAL_MASS_G = 77.23

LCD_PEAK_STRESS_LIMIT_MPA = 32.0
LCD_P99_STRESS_LIMIT_MPA = 30.0
PCB_STRESS_LIMIT_MPA = 15.0
BATTERY_STRESS_LIMIT_MPA = 19.0
PEAK_FORCE_LIMIT_N = 900.0
HOUSING_MASS_BUDGET_G = 16.50

# Dual-orientation 1.5 m drop load cases (IEC 60068-2-31 / MIL-STD-810H):
# 1. Angled bottom-left-rear corner impact (T = 0.35 ms)
# 2. Oblique screen-down face/edge slap impact (T = 0.35 ms)
DROP_ORIENTATIONS: tuple[tuple[str, tuple[float, float, float], float], ...] = (
    ("corner_drop", (0.590034, 0.647240, 0.482638), 0.00035),
    ("screen_slap_drop", (0.120000, 0.100000, -0.987674), 0.00035),
)

BOUNDS: dict[str, tuple[float, float]] = {
    "corner_bumper_xy_mm": (-0.5, 3.0),
    "corner_bumper_z_mm": (-0.5, 2.0),
    "bezel_lip_height_mm": (-0.3, 2.0),
    "side_rail_flare_mm": (-0.5, 2.0),
    "rear_arch_thickness_mm": (-0.4, 1.8),
    "rear_rib_depth_mm": (0.0, 0.8),
    "rear_rib_freq": (2.0, 8.0),
    "housing_modulus_mpa": (600.0, 3200.0),
    "housing_poisson": (0.32, 0.46),
    "housing_yield_scale": (0.45, 1.50),
    "viscosity_qa": (0.50, 2.50),
    "viscosity_qb": (0.01, 0.25),
}

BASELINE_PARAMS: dict[str, float] = {
    "corner_bumper_xy_mm": 0.0,
    "corner_bumper_z_mm": 0.0,
    "bezel_lip_height_mm": 0.0,
    "side_rail_flare_mm": 0.0,
    "rear_arch_thickness_mm": 0.0,
    "rear_rib_depth_mm": 0.0,
    "rear_rib_freq": 4.0,
    "housing_modulus_mpa": 2000.0,
    "housing_poisson": 0.40,
    "housing_yield_scale": 1.00,
    "viscosity_qa": 1.10,
    "viscosity_qb": 0.05,
}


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
    if not cand:
      continue
    p = pathlib.Path(cand)
    if (p / "exec" / "starter_linux64_gf_sp").exists():
      return p
  raise FileNotFoundError(
      "Could not locate OpenRADIOSS binaries. Set OPENRADIOSS_PATH or install"
      " OpenRADIOSS under /opt/OpenRadioss."
  )


def resolve_custom_model_path(
    model_path: str | pathlib.Path | None = None,
) -> pathlib.Path | None:
  """Resolves optional BYOM user-supplied OpenRADIOSS `.rad` deck path."""
  raw = model_path if model_path is not None else os.environ.get("PHONE_MODEL_PATH", "").strip()
  if not raw:
    return None
  resolved = pathlib.Path(raw)
  if not resolved.is_file():
    raise FileNotFoundError(
        f"BYOM PHONE_MODEL_PATH file does not exist: {resolved}"
    )
  return resolved


def validate_and_sanitize_params(
    raw_design: Mapping[str, Any],
) -> tuple[dict[str, float], Callable[..., Any] | None, list[str]]:
  """Validates and clips candidate design parameters against BOUNDS."""
  if not isinstance(raw_design, Mapping):
    raise ValueError("Design must be a mapping/dictionary.")

  params: dict[str, float] = {}
  warnings: list[str] = []
  for key, (low, high) in BOUNDS.items():
    if key not in raw_design:
      raise ValueError(f"Missing required design parameter: '{key}'")
    val = float(raw_design[key])
    if not math.isfinite(val):
      raise ValueError(f"Non-finite parameter '{key}': {val}")
    if val < low or val > high:
      warnings.append(f"Clipped '{key}'={val:.4f} to [{low}, {high}]")
    params[key] = float(np.clip(val, low, high))

  custom_morph_fn = raw_design.get("custom_morph_fn")
  if custom_morph_fn is not None and not callable(custom_morph_fn):
    raise ValueError("'custom_morph_fn' must be callable if provided.")

  return params, custom_morph_fn, warnings


def _prepare_byom_orientation_decks(
    byom_path: pathlib.Path,
    case_dir: pathlib.Path,
    case_tag: str,
    t_end_s: float,
    params: Mapping[str, float],
) -> tuple[pathlib.Path, pathlib.Path]:
  """Stages a user-supplied BYOM `.rad` deck and updates /MAT/PLAS_TAB/1 if present."""
  case_dir.mkdir(parents=True, exist_ok=True)
  lines = byom_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)

  # Rewrite runname in /BEGIN to match case_tag
  for idx, line in enumerate(lines):
    if line.strip() == "/BEGIN" and idx + 1 < len(lines):
      lines[idx + 1] = f"{case_tag:<20}\n"
      break

  # Apply polymer material parameters onto /MAT/PLAS_TAB/1 if present
  e_mod = float(params["housing_modulus_mpa"])
  nu_val = float(params["housing_poisson"])
  yield_scale = float(params["housing_yield_scale"])
  for idx, line in enumerate(lines):
    if line.strip() == "/MAT/PLAS_TAB/1":
      num_seen = 0
      j = idx + 2
      while j < len(lines) and not lines[j].startswith("/"):
        if not lines[j].startswith("#") and lines[j].strip():
          num_seen += 1
          if num_seen == 2:
            lines[j] = (
                f"{e_mod:20.6f}{nu_val:20.6f}                 0.0"
                "                 0.0                 0.0\n"
            )
          elif num_seen == 7:
            lines[j] = f"{yield_scale:20.6f}\n"
            break
        j += 1
      break

  rad_0000 = case_dir / f"{case_tag}_0000.rad"
  rad_0001 = case_dir / f"{case_tag}_0001.rad"
  rad_0000.write_text("".join(lines), encoding="utf-8")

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


def _parse_vtk_stress_and_strain(vtk_path: pathlib.Path) -> dict[str, float]:
  """Extracts per-part von Mises stress & plastic strain statistics from VTK."""
  lines = vtk_path.read_text(encoding="utf-8", errors="replace").splitlines()
  n_cells = 0
  for line in lines:
    if line.startswith("CELLS "):
      n_cells = int(line.split()[1])
      break
  if n_cells <= 0:
    raise RuntimeError(f"Could not read CELLS count from {vtk_path}")

  def _read_scalar(name: str, dtype: Any = float) -> np.ndarray:
    for idx, line in enumerate(lines):
      if line.startswith(f"SCALARS {name} "):
        vals: list[str] = []
        j = idx + 2
        while len(vals) < n_cells and j < len(lines):
          vals.extend(lines[j].split())
          j += 1
        return np.array(vals[:n_cells], dtype=dtype)
    raise RuntimeError(f"Missing scalar {name} in {vtk_path}")

  pids = _read_scalar("PART_ID", np.int32)
  vonm = _read_scalar("3DELEM_Von_Mises", np.float64)
  epsp = _read_scalar("3DELEM_Plastic_Strain", np.float64)

  lcd_mask = pids == PART_LCD_SCREEN
  cov_mask = pids == PART_COVER_REAR
  bat_mask = pids == PART_BATTERY
  pcb_mask = np.isin(pids, PCB_IC_PART_IDS)

  v_lcd = vonm[lcd_mask] if np.any(lcd_mask) else vonm
  v_cov = vonm[cov_mask] if np.any(cov_mask) else vonm
  v_bat = vonm[bat_mask] if np.any(bat_mask) else np.zeros(1)
  v_pcb = vonm[pcb_mask] if np.any(pcb_mask) else np.zeros(1)
  e_cov = epsp[cov_mask] if np.any(cov_mask) else epsp

  return {
      "lcd_peak_stress_mpa": float(np.max(v_lcd)),
      "lcd_p99_stress_mpa": float(np.percentile(v_lcd, 99)),
      "lcd_mean_stress_mpa": float(np.mean(v_lcd)),
      "housing_peak_stress_mpa": float(np.max(v_cov)),
      "housing_max_plastic_strain": float(np.max(e_cov)),
      "battery_peak_stress_mpa": float(np.max(v_bat)),
      "battery_p99_stress_mpa": float(np.percentile(v_bat, 99)),
      "pcb_peak_stress_mpa": float(np.max(v_pcb)),
      "pcb_p99_stress_mpa": float(np.percentile(v_pcb, 99)),
  }


def _find_part_ie_series(
    headers: list[str], rows: np.ndarray, keywords: tuple[str, ...]
) -> np.ndarray:
  """Sums per-part internal-energy columns matching any header keyword."""
  total = np.zeros(rows.shape[0], dtype=np.float64)
  matched = False
  for idx, hdr in enumerate(headers):
    h_up = hdr.upper()
    if "IE" not in h_up.split():
      continue
    if any(kw.upper() in h_up for kw in keywords):
      total += rows[:, idx]
      matched = True
  return total if matched else np.zeros(rows.shape[0], dtype=np.float64)


def _run_single_orientation(
    case_name: str,
    normal: tuple[float, float, float],
    t_end_s: float,
    run_dir: pathlib.Path,
    mesh: Mapping[str, object] | None,
    params: Mapping[str, float],
    openradioss_root: pathlib.Path,
    threads: int = 2,
    byom_path: pathlib.Path | None = None,
) -> dict[str, Any]:
  """Executes Starter + Engine + CSV/VTK post-processing for one drop angle."""
  case_dir = run_dir / case_name
  case_dir.mkdir(parents=True, exist_ok=True)

  if byom_path is not None:
    _prepare_byom_orientation_decks(
        byom_path=byom_path,
        case_dir=case_dir,
        case_tag=case_name,
        t_end_s=t_end_s,
        params=params,
    )
  else:
    if mesh is None:
      raise ValueError("Parametric mesh must be provided when byom_path is None.")
    write_parametric_phone_orientation_decks(
        case_dir=case_dir,
        case_tag=case_name,
        normal=normal,
        t_end_s=t_end_s,
        mesh=mesh,
        params=params,
    )

  env = os.environ.copy()
  env["OPENRADIOSS_PATH"] = str(openradioss_root)
  env["RAD_CFG_PATH"] = str(openradioss_root / "hm_cfg_files")
  ext_hm = openradioss_root / "extlib" / "hm_reader" / "linux64"
  ext_h3d = openradioss_root / "extlib" / "h3d" / "lib" / "linux64"
  env["LD_LIBRARY_PATH"] = f"{ext_hm}:{ext_h3d}:{env.get('LD_LIBRARY_PATH', '')}"
  env["OMP_NUM_THREADS"] = str(threads)
  env["OMP_STACKSIZE"] = "400m"

  starter_bin = openradioss_root / "exec" / "starter_linux64_gf_sp"
  engine_bin = openradioss_root / "exec" / "engine_linux64_gf_sp"
  th_to_csv_bin = openradioss_root / "exec" / "th_to_csv_linux64_gf"
  anim_to_vtk_bin = openradioss_root / "exec" / "anim_to_vtk_linux64_gf"

  t0 = time.time()
  st_proc = subprocess.run(
      [str(starter_bin), "-i", f"{case_name}_0000.rad", "-np", "1"],
      cwd=case_dir,
      env=env,
      capture_output=True,
      text=True,
      timeout=60,
      check=False,
  )
  st_out_path = case_dir / f"{case_name}_0000.out"
  st_out = (
      st_out_path.read_text(encoding="utf-8", errors="replace")
      if st_out_path.exists()
      else st_proc.stdout
  )
  if st_proc.returncode != 0 or "ERROR TERMINATION" in st_out:
    raise RuntimeError(
        f"Starter failed on {case_name} (rc={st_proc.returncode}):\n{st_out[-1000:]}"
    )

  en_proc = subprocess.run(
      [str(engine_bin), "-i", f"{case_name}_0001.rad", "-nt", str(threads)],
      cwd=case_dir,
      env=env,
      capture_output=True,
      text=True,
      timeout=180,
      check=False,
  )
  en_out_path = case_dir / f"{case_name}_0001.out"
  en_out = (
      en_out_path.read_text(encoding="utf-8", errors="replace")
      if en_out_path.exists()
      else en_proc.stdout
  )
  if "NORMAL TERMINATION" not in en_out:
    raise RuntimeError(
        f"Engine failed on {case_name} (rc={en_proc.returncode}):\n{en_out[-1000:]}"
    )

  subprocess.run(
      [str(th_to_csv_bin), f"{case_name}T01"],
      cwd=case_dir,
      env=env,
      capture_output=True,
      text=True,
      timeout=30,
      check=True,
  )

  # Sample peak stresses across all post-impact animation frames (A002..A00N)
  anim_files = sorted(
      p for p in case_dir.glob(f"{case_name}A*") if not p.name.endswith(".vtk")
  )
  if not anim_files:
    raise RuntimeError(f"No animation files produced for {case_name}")
  sample_anims = anim_files[1:] if len(anim_files) > 1 else anim_files

  vtk_stats: dict[str, float] | None = None
  for anim_file in sample_anims:
    vtk_path = case_dir / f"{anim_file.name}.vtk"
    with open(vtk_path, "w", encoding="utf-8") as vf:
      subprocess.run(
          [str(anim_to_vtk_bin), anim_file.name],
          cwd=case_dir,
          env=env,
          stdout=vf,
          stderr=subprocess.DEVNULL,
          timeout=30,
          check=True,
      )
    cur_stats = _parse_vtk_stress_and_strain(vtk_path)
    if vtk_stats is None:
      vtk_stats = cur_stats
    else:
      vtk_stats = {k: max(vtk_stats[k], cur_stats[k]) for k in vtk_stats}

  assert vtk_stats is not None

  # Remove binary restart files immediately to conserve scratch disk
  for rst_file in glob.glob(str(case_dir / "*.rst")):
    try:
      os.remove(rst_file)
    except OSError:
      pass

  elapsed_s = time.time() - t0

  # Parse time-history CSV by header names
  csv_path = case_dir / f"{case_name}T01.csv"
  with open(csv_path, "r", encoding="utf-8") as f:
    raw_rows = list(csv.reader(f))
  headers = raw_rows[0]
  rows = np.array(
      [[float(x) for x in r] for r in raw_rows[1:] if r], dtype=np.float64
  )
  if rows.shape[0] < 5:
    raise RuntimeError(f"Insufficient time-history rows in {csv_path}")

  t_s = rows[:, 0]
  ie_total_mj = rows[:, 1]
  ke_total_mj = rows[:, 2]
  ie_lcd_mj = _find_part_ie_series(headers, rows, ("LCD_COVER_GLASS", "LCD_SCREEN"))
  ie_housing_mj = _find_part_ie_series(headers, rows, ("HOUSING_POLYMER", "COVER_REAR"))
  ie_battery_mj = _find_part_ie_series(headers, rows, ("LIION_BATTERY", "BATTERY"))
  ie_pcb_mj = _find_part_ie_series(headers, rows, ("MAIN_PCB", "SOC_IC", "PCB"))

  rw_cols = [
      i for i, h in enumerate(headers)
      if "RIGID_FLOOR" in h.upper() or "RIGIDWALL" in h.upper() or "RWALL" in h.upper()
  ]
  dt = np.diff(t_s)
  if len(rw_cols) >= 3:
    imp_vec = rows[:, rw_cols[:3]]
    f_mag_n = np.linalg.norm(np.diff(imp_vec, axis=0) / dt[:, None], axis=1)
  else:
    # Momentum-rate fallback if a BYOM deck omits /TH/RWALL
    mom_vec = rows[:, 3:6]
    f_mag_n = np.linalg.norm(np.diff(mom_vec, axis=0) / dt[:, None], axis=1)
  forces_n = np.concatenate([[0.0], f_mag_n])

  f_peak = float(np.max(f_mag_n))
  f_mean = float(np.mean(f_mag_n))
  ie_cov_max = float(np.max(ie_housing_mj))
  ie_lcd_max = float(np.max(ie_lcd_mj))
  ie_bat_max = float(np.max(ie_battery_mj))
  ie_pcb_max = float(np.max(ie_pcb_mj))
  denom_ie = max(1e-6, ie_cov_max + ie_lcd_max + ie_bat_max + ie_pcb_max)
  housing_share = ie_cov_max / denom_ie

  case_metrics = {
      "peak_force_n": round(f_peak, 2),
      "mean_force_n": round(f_mean, 2),
      "ie_housing_mj": round(ie_cov_max, 3),
      "ie_lcd_mj": round(ie_lcd_max, 3),
      "ie_battery_mj": round(ie_bat_max, 4),
      "ie_pcb_mj": round(ie_pcb_max, 4),
      "housing_energy_share": round(housing_share, 4),
      "lcd_peak_stress_mpa": round(vtk_stats["lcd_peak_stress_mpa"], 2),
      "lcd_p99_stress_mpa": round(vtk_stats["lcd_p99_stress_mpa"], 2),
      "lcd_mean_stress_mpa": round(vtk_stats["lcd_mean_stress_mpa"], 2),
      "housing_peak_stress_mpa": round(vtk_stats["housing_peak_stress_mpa"], 2),
      "housing_max_plastic_strain": round(
          vtk_stats["housing_max_plastic_strain"], 4
      ),
      "battery_peak_stress_mpa": round(vtk_stats["battery_peak_stress_mpa"], 2),
      "battery_p99_stress_mpa": round(vtk_stats["battery_p99_stress_mpa"], 2),
      "pcb_peak_stress_mpa": round(vtk_stats["pcb_peak_stress_mpa"], 2),
      "pcb_p99_stress_mpa": round(vtk_stats["pcb_p99_stress_mpa"], 2),
      "solver_elapsed_s": round(elapsed_s, 2),
  }

  time_history = {
      "time_ms": [round(float(x * 1e3), 4) for x in t_s],
      "force_n": [round(float(x), 2) for x in forces_n],
      "ie_housing_mj": [round(float(x), 3) for x in ie_housing_mj],
      "ie_lcd_mj": [round(float(x), 3) for x in ie_lcd_mj],
      "ie_battery_mj": [round(float(x), 4) for x in ie_battery_mj],
      "ie_pcb_mj": [round(float(x), 4) for x in ie_pcb_mj],
      "ie_total_mj": [round(float(x), 2) for x in ie_total_mj],
      "ke_total_mj": [round(float(x), 2) for x in ke_total_mj],
  }

  return {
      "metrics": case_metrics,
      "time_history": time_history,
  }


def compute_drop_protection_score(
    metrics: Mapping[str, float],
) -> dict[str, float]:
  """Computes the composite multi-orientation `drop_protection_score`."""
  housing_share = float(metrics["housing_energy_share"])
  spec_cushion = float(metrics["specific_cushion_energy_mj_per_g"])
  mean_lcd_peak = float(metrics["mean_lcd_peak_stress_mpa"])
  mean_lcd_p99 = float(metrics["mean_lcd_p99_stress_mpa"])
  total_ie_lcd = float(metrics["total_ie_lcd_mj"])
  mean_f_peak = float(metrics["mean_peak_force_n"])

  worst_lcd_peak = float(metrics["lcd_peak_stress_mpa"])
  worst_lcd_p99 = float(metrics["lcd_p99_stress_mpa"])
  worst_pcb_peak = float(metrics["pcb_peak_stress_mpa"])
  worst_bat_peak = float(metrics["battery_peak_stress_mpa"])
  worst_f_peak = float(metrics["peak_force_n"])
  housing_mass_g = float(metrics["housing_mass_g"])

  cushion_reward = 45.0 * housing_share + 0.35 * spec_cushion
  stress_reduction_reward = (
      1.20 * max(0.0, 50.0 - mean_lcd_peak)
      + 1.40 * max(0.0, 48.0 - mean_lcd_p99)
      + 0.80 * max(0.0, 60.0 - total_ie_lcd)
  )
  force_reduction_reward = 0.08 * max(0.0, 750.0 - mean_f_peak)

  lcd_stress_penalty = (
      1.50 * max(0.0, worst_lcd_peak - LCD_PEAK_STRESS_LIMIT_MPA)
      + 1.80 * max(0.0, worst_lcd_p99 - LCD_P99_STRESS_LIMIT_MPA)
  )
  pcb_battery_penalty = (
      1.20 * max(0.0, worst_pcb_peak - PCB_STRESS_LIMIT_MPA)
      + 1.50 * max(0.0, worst_bat_peak - BATTERY_STRESS_LIMIT_MPA)
  )
  force_penalty = 0.12 * max(0.0, worst_f_peak - PEAK_FORCE_LIMIT_N)
  mass_penalty = (
      8.0 * max(0.0, housing_mass_g - HOUSING_MASS_BUDGET_G)
      + 1.2 * max(0.0, housing_mass_g - BASELINE_HOUSING_MASS_G)
  )

  total_score = (
      cushion_reward
      + stress_reduction_reward
      + force_reduction_reward
      - lcd_stress_penalty
      - pcb_battery_penalty
      - force_penalty
      - mass_penalty
  )
  return {
      "drop_protection_score": round(float(total_score), 4),
      "cushion_reward": round(float(cushion_reward), 4),
      "stress_reduction_reward": round(float(stress_reduction_reward), 4),
      "force_reduction_reward": round(float(force_reduction_reward), 4),
      "lcd_stress_penalty": round(float(lcd_stress_penalty), 4),
      "pcb_battery_penalty": round(float(pcb_battery_penalty), 4),
      "force_penalty": round(float(force_penalty), 4),
      "mass_penalty": round(float(mass_penalty), 4),
  }


def run_openradioss_drop_suite(
    raw_design: Mapping[str, Any],
    run_dir: pathlib.Path,
    threads_per_case: int = 2,
    cleanup: bool = True,
    model_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Runs the dual-orientation OpenRADIOSS cell phone drop suite in parallel."""
  params, custom_morph_fn, warnings = validate_and_sanitize_params(raw_design)
  openradioss_root = find_openradioss_root()
  byom_path = resolve_custom_model_path(model_path)

  if run_dir.exists():
    shutil.rmtree(run_dir, ignore_errors=True)
  run_dir.mkdir(parents=True, exist_ok=True)

  try:
    t_suite_start = time.time()
    if byom_path is not None:
      mesh = None
      housing_mass_g = BASELINE_HOUSING_MASS_G
      internal_mass_g = FIXED_INTERNAL_MASS_G
      geometry_source = f"byom:{byom_path.name}"
    else:
      morph_guard = (
          _morph_timeout_guard()
          if custom_morph_fn is not None
          else contextlib.nullcontext()
      )
      with morph_guard:
        mesh = build_parametric_phone_mesh(
            params=params, custom_morph_fn=custom_morph_fn
        )
      housing_mass_g = float(mesh["housing_mass_g"])  # type: ignore[arg-type]
      internal_mass_g = float(mesh["internal_mass_g"])  # type: ignore[arg-type]
      geometry_source = "clean_room_iec60068_mil810h_parametric"

    def _worker(
        spec: tuple[str, tuple[float, float, float], float],
    ) -> tuple[str, dict[str, Any]]:
      cname, normal, t_end = spec
      res = _run_single_orientation(
          case_name=cname,
          normal=normal,
          t_end_s=t_end,
          run_dir=run_dir,
          mesh=mesh,
          params=params,
          openradioss_root=openradioss_root,
          threads=threads_per_case,
          byom_path=byom_path,
      )
      return cname, res

    cases: dict[str, Any] = {}
    with futures.ThreadPoolExecutor(max_workers=len(DROP_ORIENTATIONS)) as pool:
      for cname, res in pool.map(_worker, DROP_ORIENTATIONS):
        cases[cname] = res

    c_m = cases["corner_drop"]["metrics"]
    s_m = cases["screen_slap_drop"]["metrics"]

    total_ie_housing_mj = c_m["ie_housing_mj"] + s_m["ie_housing_mj"]
    total_ie_lcd_mj = c_m["ie_lcd_mj"] + s_m["ie_lcd_mj"]
    spec_cushion = total_ie_housing_mj / max(0.5, housing_mass_g)
    mean_housing_share = 0.5 * (
        c_m["housing_energy_share"] + s_m["housing_energy_share"]
    )

    metrics = {
        "housing_mass_g": round(housing_mass_g, 4),
        "total_phone_mass_g": round(housing_mass_g + internal_mass_g, 4),
        "total_ie_housing_mj": round(total_ie_housing_mj, 3),
        "total_ie_lcd_mj": round(total_ie_lcd_mj, 3),
        "specific_cushion_energy_mj_per_g": round(spec_cushion, 3),
        "housing_energy_share": round(mean_housing_share, 4),
        "peak_force_n": round(
            max(c_m["peak_force_n"], s_m["peak_force_n"]), 2
        ),
        "mean_peak_force_n": round(
            0.5 * (c_m["peak_force_n"] + s_m["peak_force_n"]), 2
        ),
        "lcd_peak_stress_mpa": round(
            max(c_m["lcd_peak_stress_mpa"], s_m["lcd_peak_stress_mpa"]), 2
        ),
        "mean_lcd_peak_stress_mpa": round(
            0.5 * (c_m["lcd_peak_stress_mpa"] + s_m["lcd_peak_stress_mpa"]), 2
        ),
        "lcd_p99_stress_mpa": round(
            max(c_m["lcd_p99_stress_mpa"], s_m["lcd_p99_stress_mpa"]), 2
        ),
        "mean_lcd_p99_stress_mpa": round(
            0.5 * (c_m["lcd_p99_stress_mpa"] + s_m["lcd_p99_stress_mpa"]), 2
        ),
        "pcb_peak_stress_mpa": round(
            max(c_m["pcb_peak_stress_mpa"], s_m["pcb_peak_stress_mpa"]), 2
        ),
        "pcb_p99_stress_mpa": round(
            max(c_m["pcb_p99_stress_mpa"], s_m["pcb_p99_stress_mpa"]), 2
        ),
        "battery_peak_stress_mpa": round(
            max(c_m["battery_peak_stress_mpa"], s_m["battery_peak_stress_mpa"]),
            2,
        ),
        "housing_peak_stress_mpa": round(
            max(c_m["housing_peak_stress_mpa"], s_m["housing_peak_stress_mpa"]),
            2,
        ),
        "housing_max_plastic_strain": round(
            max(
                c_m["housing_max_plastic_strain"],
                s_m["housing_max_plastic_strain"],
            ),
            4,
        ),
        "suite_elapsed_s": round(time.time() - t_suite_start, 2),
    }

    score_breakdown = compute_drop_protection_score(metrics)
    return {
        "score": score_breakdown["drop_protection_score"],
        "geometry_source": geometry_source,
        "metrics": metrics,
        "score_breakdown": score_breakdown,
        "params": params,
        "warnings": warnings,
        "cases": cases,
    }
  finally:
    if cleanup and run_dir.exists():
      shutil.rmtree(run_dir, ignore_errors=True)


def plot_phone_drop_comparison(
    baseline_data: Mapping[str, Any],
    best_data: Mapping[str, Any],
    output_dir: pathlib.Path,
) -> list[pathlib.Path]:
  """Generates light-theme engineering comparison plots for Baseline vs. Evolved Phone."""
  import matplotlib  # pylint: disable=g-import-not-at-top

  matplotlib.use("Agg")
  import matplotlib.pyplot as plt  # pylint: disable=g-import-not-at-top

  output_dir.mkdir(parents=True, exist_ok=True)
  saved_files: list[pathlib.Path] = []

  b_c = baseline_data["cases"]["corner_drop"]
  e_c = best_data["cases"]["corner_drop"]
  b_s = baseline_data["cases"]["screen_slap_drop"]
  e_s = best_data["cases"]["screen_slap_drop"]
  b_m = baseline_data["metrics"]
  e_m = best_data["metrics"]
  b_score = baseline_data["score"]
  e_score = best_data["score"]

  fig, axes = plt.subplots(2, 2, figsize=(15, 11), facecolor="white")

  # Panel (0, 0): Corner Drop Impact Force vs. Time
  ax = axes[0, 0]
  ax.plot(
      b_c["time_history"]["time_ms"],
      b_c["time_history"]["force_n"],
      "--",
      color="#d95f02",
      linewidth=2.2,
      label=f"Baseline Corner Drop (F_peak={b_c['metrics']['peak_force_n']:.1f} N)",
  )
  ax.plot(
      e_c["time_history"]["time_ms"],
      e_c["time_history"]["force_n"],
      "-",
      color="#1b9e77",
      linewidth=2.6,
      label=f"AlphaEvolve Best Corner Drop (F_peak={e_c['metrics']['peak_force_n']:.1f} N)",
  )
  ax.axhline(
      PEAK_FORCE_LIMIT_N,
      color="#b22222",
      linestyle=":",
      linewidth=1.5,
      label=f"Peak Force Limit ({PEAK_FORCE_LIMIT_N:.0f} N)",
  )
  ax.set_xlabel("Time (ms)", fontsize=11)
  ax.set_ylabel("Rigid-Floor Impact Force (N)", fontsize=11)
  ax.set_title("Load Case 1: Angled Corner Drop Impact Force", fontsize=13, fontweight="bold")
  ax.grid(True, linestyle="--", alpha=0.4)
  ax.legend(fontsize=9.5)

  # Panel (0, 1): Screen Slap Drop Impact Force vs. Time
  ax = axes[0, 1]
  ax.plot(
      b_s["time_history"]["time_ms"],
      b_s["time_history"]["force_n"],
      "--",
      color="#d95f02",
      linewidth=2.2,
      label=f"Baseline Screen Slap (F_peak={b_s['metrics']['peak_force_n']:.1f} N)",
  )
  ax.plot(
      e_s["time_history"]["time_ms"],
      e_s["time_history"]["force_n"],
      "-",
      color="#2b5c8f",
      linewidth=2.6,
      label=f"AlphaEvolve Best Screen Slap (F_peak={e_s['metrics']['peak_force_n']:.1f} N)",
  )
  ax.set_xlabel("Time (ms)", fontsize=11)
  ax.set_ylabel("Rigid-Floor Impact Force (N)", fontsize=11)
  ax.set_title("Load Case 2: Screen-Down Slap Drop Impact Force", fontsize=13, fontweight="bold")
  ax.grid(True, linestyle="--", alpha=0.4)
  ax.legend(fontsize=9.5)

  # Panel (1, 0): Component Von Mises Stress Comparison (MPa)
  ax = axes[1, 0]
  comp_labels = [
      "LCD Peak\n(Corner)",
      "LCD p99\n(Corner)",
      "LCD Peak\n(Slap)",
      "LCD p99\n(Slap)",
      "PCB/IC Peak\n(Worst)",
      "Battery Peak\n(Worst)",
  ]
  b_stresses = [
      b_c["metrics"]["lcd_peak_stress_mpa"],
      b_c["metrics"]["lcd_p99_stress_mpa"],
      b_s["metrics"]["lcd_peak_stress_mpa"],
      b_s["metrics"]["lcd_p99_stress_mpa"],
      b_m["pcb_peak_stress_mpa"],
      b_m["battery_peak_stress_mpa"],
  ]
  e_stresses = [
      e_c["metrics"]["lcd_peak_stress_mpa"],
      e_c["metrics"]["lcd_p99_stress_mpa"],
      e_s["metrics"]["lcd_peak_stress_mpa"],
      e_s["metrics"]["lcd_p99_stress_mpa"],
      e_m["pcb_peak_stress_mpa"],
      e_m["battery_peak_stress_mpa"],
  ]
  x_pos = np.arange(len(comp_labels))
  width = 0.36
  ax.bar(
      x_pos - width / 2,
      b_stresses,
      width,
      color="#e07a5f",
      edgecolor="black",
      label=f"Baseline (Mass={b_m['housing_mass_g']:.2f} g)",
  )
  ax.bar(
      x_pos + width / 2,
      e_stresses,
      width,
      color="#2b5c8f",
      edgecolor="black",
      label=f"AlphaEvolve Best (Mass={e_m['housing_mass_g']:.2f} g)",
  )
  ax.set_xticks(x_pos)
  ax.set_xticklabels(comp_labels, fontsize=9.5)
  ax.set_ylabel("Von Mises Stress (MPa)", fontsize=11)
  ax.set_ylim(0.0, max(max(b_stresses), max(e_stresses)) * 1.22)
  ax.set_title("Per-Component Von Mises Stress Reduction", fontsize=13, fontweight="bold")
  ax.grid(True, axis="y", linestyle="--", alpha=0.4)
  ax.legend(fontsize=9.5, loc="upper right")

  # Panel (1, 1): Relative Improvement Summary (%)
  ax = axes[1, 1]
  metric_names = [
      "Protection Score\n(higher=better)",
      "LCD Glass Strain E\n(mJ, lower=better)",
      "Mean LCD Peak\n(MPa, lower=better)",
      "Mean LCD p99\n(MPa, lower=better)",
      "Mean Peak Force\n(N, lower=better)",
  ]
  b_vals = [
      b_score,
      b_m["total_ie_lcd_mj"],
      b_m["mean_lcd_peak_stress_mpa"],
      b_m["mean_lcd_p99_stress_mpa"],
      b_m["mean_peak_force_n"],
  ]
  e_vals = [
      e_score,
      e_m["total_ie_lcd_mj"],
      e_m["mean_lcd_peak_stress_mpa"],
      e_m["mean_lcd_p99_stress_mpa"],
      e_m["mean_peak_force_n"],
  ]
  y_pos = np.arange(len(metric_names))
  pct_changes = [
      100.0 * (e - b) / max(abs(b), 1e-6) for b, e in zip(b_vals, e_vals)
  ]
  colors = [
      "#1b9e77" if (i == 0 and p > 0) or (i > 0 and p < 0) else "#d95f02"
      for i, p in enumerate(pct_changes)
  ]
  bars = ax.barh(y_pos, pct_changes, color=colors, edgecolor="black", alpha=0.88)
  ax.axvline(0.0, color="black", linewidth=1.0)
  ax.set_yticks(y_pos)
  ax.set_yticklabels(metric_names, fontsize=10)
  ax.set_xlabel("Relative Change vs. Baseline (%)", fontsize=11)
  ax.set_title("Multi-Orientation Drop Protection Gains", fontsize=13, fontweight="bold")
  ax.grid(True, axis="x", linestyle="--", alpha=0.4)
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
  x_right_pad = max(60.0, 0.42 * max(pct_changes))
  ax.set_xlim(min(0.0, min(pct_changes)) - 15.0, max(pct_changes) + x_right_pad)

  fig.suptitle(
      "OpenRADIOSS Cell Phone Drop Test Optimization — "
      f"Protection Score: {b_score:.2f} -> {e_score:.2f}",
      fontsize=15,
      fontweight="bold",
  )
  fig.tight_layout(rect=[0, 0, 1, 0.96])
  resp_path = output_dir / "phone_drop_response_comparison.png"
  fig.savefig(resp_path, dpi=250, facecolor="white")
  plt.close(fig)
  saved_files.append(resp_path)
  return saved_files
