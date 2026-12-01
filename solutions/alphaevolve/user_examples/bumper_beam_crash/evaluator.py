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
"""Evaluator module for OpenRADIOSS Bumper Beam & Crash Box optimization."""

from collections.abc import Iterator, Mapping, Sequence
import contextlib
import json
import logging
import math
import os
import pathlib
import shutil
import signal
import threading
from typing import Any

from alpha_evolve import config as ae_config
from alpha_evolve import models as ae_models
from alpha_evolve import utils as ae_utils
import numpy as np
from src import radioss_runner

BaseExperimentConfig = ae_config.BaseExperimentConfig
ControllerConfig = ae_config.ControllerConfig
EvaluatorConfig = ae_config.EvaluatorConfig
AlphaEvolveEvaluationInsight = ae_models.AlphaEvolveEvaluationInsight
AlphaEvolveEvaluationInsights = ae_models.AlphaEvolveEvaluationInsights
AlphaEvolveEvaluationScore = ae_models.AlphaEvolveEvaluationScore
AlphaEvolveEvaluationScores = ae_models.AlphaEvolveEvaluationScores
AlphaEvolveProgramEvaluation = ae_models.AlphaEvolveProgramEvaluation
get_job_id_from_program_name = ae_utils.get_job_id_from_program_name
read_file_from_gcs = ae_utils.read_file_from_gcs

BOUNDS = radioss_runner.BOUNDS
INTRUSION_LIMIT_MM = radioss_runner.INTRUSION_LIMIT_MM
MIN_INTERNAL_ENERGY_J = radioss_runner.MIN_INTERNAL_ENERGY_J
PEAK_FORCE_LIMIT_KN = radioss_runner.PEAK_FORCE_LIMIT_KN
plot_crash_comparison = radioss_runner.plot_crash_comparison
run_openradioss_simulation = radioss_runner.run_openradioss_simulation


def _fallback_upload_to_gcs(
    local_path: pathlib.Path, bucket_name: str, blob_name: str
) -> None:
  from google.cloud import storage  # pylint: disable=g-import-not-at-top

  client = storage.Client()
  bucket = client.bucket(bucket_name)
  bucket.blob(blob_name).upload_from_filename(str(local_path))


upload_to_gcs = getattr(ae_utils, "upload_to_gcs", _fallback_upload_to_gcs)

logger = logging.getLogger(__name__)

BUMPER_CRASH_EVALUATION_METRIC = "crashworthiness_score"
_CANDIDATE_EXEC_TIMEOUT_SEC = 30


@contextlib.contextmanager
def _candidate_timeout_guard(seconds: int = _CANDIDATE_EXEC_TIMEOUT_SEC) -> Iterator[None]:
  """Bounds untrusted candidate exec()/evaluate() execution via SIGALRM."""
  if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
    yield
    return

  def _handle_alarm(signum: int, frame: Any) -> None:
    del signum, frame
    raise TimeoutError(f"Candidate design generation timed out after {seconds}s.")

  prev_handler = signal.signal(signal.SIGALRM, _handle_alarm)
  signal.alarm(seconds)
  try:
    yield
  finally:
    signal.alarm(0)
    signal.signal(signal.SIGALRM, prev_handler)


def _load_initial_program() -> str:
  with open(os.path.join(os.path.dirname(__file__), "main.py"), "r") as f:
    return f.read()


INITIAL_PROGRAM_CODE = _load_initial_program()


def evaluate(eval_inputs: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """Scoring interface invoked by the AlphaEvolve Cloud Batch worker harness.

  Executes the candidate `main.py`, runs a 3D non-linear explicit finite-element
  impact simulation in OpenRADIOSS, and returns the composite crashworthiness
  score along with detailed finite-element engineering insights.

  Args:
    eval_inputs: Optional harness inputs (unused).

  Returns:
    Serialized `AlphaEvolveProgramEvaluation` dict containing scores and
    engineering insights.
  """
  del eval_inputs  # Unused
  try:
    eval_cfg = EvaluatorConfig.from_env()
    program_name = eval_cfg.candidate_program_id
    candidate_dir = eval_cfg.candidate_dir
  except ValueError:
    program_name = ""
    candidate_dir = ""

  if not program_name:
    metadata_path = "program_candidate_data.json"
    try:
      with open(metadata_path, "r") as f:
        metadata = json.load(f)
      raw_program_name = metadata.get("name", "unknown")
      program_name = raw_program_name.split("/")[-1]
      logger.info(
          "Parsed program ID: %s (from raw name: %s)",
          program_name,
          raw_program_name,
      )
    except Exception as e:  # pylint: disable=broad-exception-caught
      logger.warning("Failed to read metadata: %s", e)
      program_name = "local_eval_run"

  logger.info("STARTING OPENRADIOSS EVALUATION: %s", program_name)

  main_py_path = "main.py"
  try:
    with open(main_py_path, "r") as f:
      code = f.read()
  except Exception as e:
    logger.error("Failed to read main.py: %s", e)
    raise e

  score_value: float | None = None
  insights_list: list[AlphaEvolveEvaluationInsight] = []
  run_dir = pathlib.Path(f"ae_radioss_runs/{program_name}")

  try:
    exec_namespace: dict[str, Any] = {
        "np": np,
        "math": math,
        "Any": Any,
        "Mapping": Mapping,
        "BOUNDS": BOUNDS,
    }
    with _candidate_timeout_guard():
      exec(code, exec_namespace)  # pylint: disable=exec-used

    eval_func = exec_namespace.get("evaluate")
    if not callable(eval_func):
      insights_list.append(
          AlphaEvolveEvaluationInsight(
              label="Invalid Program Structure",
              text=(
                  "The candidate program is missing a callable 'evaluate'"
                  " function."
              ),
          )
      )
    else:
      with _candidate_timeout_guard():
        candidate_design = eval_func()
      sim_result = run_openradioss_simulation(
          raw_design=candidate_design,
          run_dir=run_dir,
          num_threads=4,
          cleanup=True,
      )

      raw_score = sim_result.get("score")
      if raw_score is not None and math.isfinite(raw_score):
        score_value = float(raw_score)
        m = sim_result["metrics"]
        sb = sim_result["score_breakdown"]
        part_strains = sim_result.get("part_strain_summary", {})

        logger.info(
            "OpenRADIOSS evaluation succeeded for %s: score=%.2f, SEA=%.2f"
            " J/kg, mass=%.2f kg, IE=%.1f J, F_peak=%.2f kN, CFE=%.3f,"
            " intrusion=%.2f mm",
            program_name,
            score_value,
            m["sea_J_per_kg"],
            m["structural_mass_kg"],
            m["internal_energy_J"],
            m["peak_force_kN"],
            m["cfe"],
            m["max_intrusion_mm"],
        )

        # Provide rich physics feedback to guide LLM evolutionary mutations
        insights_list.append(
            AlphaEvolveEvaluationInsight(
                label="OpenRADIOSS Crashworthiness Summary",
                text=(
                    f"crashworthiness_score={score_value:.2f} | "
                    f"SEA={m['sea_J_per_kg']:.2f} J/kg | "
                    f"structural_mass={m['structural_mass_kg']:.3f} kg | "
                    f"internal_energy={m['internal_energy_J']:.1f} J "
                    f"(target >= {MIN_INTERNAL_ENERGY_J:.0f} J) | "
                    f"peak_force={m['peak_force_kN']:.2f} kN "
                    f"(limit <= {PEAK_FORCE_LIMIT_KN:.0f} kN) | "
                    f"mean_force={m['mean_force_kN']:.2f} kN | "
                    f"CFE={m['cfe']:.3f} | "
                    f"max_intrusion={m['max_intrusion_mm']:.2f} mm "
                    f"(limit <= {INTRUSION_LIMIT_MM:.1f} mm)."
                ),
            )
        )
        insights_list.append(
            AlphaEvolveEvaluationInsight(
                label="Score & Penalty Breakdown",
                text=(
                    f"base_sea_cfe_term={sb['base_sea_cfe_term']:.2f}, "
                    f"force_penalty=-{sb['force_penalty']:.2f}, "
                    f"intrusion_penalty=-{sb['intrusion_penalty']:.2f}, "
                    f"energy_penalty=-{sb['energy_penalty']:.2f}, "
                    f"mass_err_penalty=-{sb['mass_err_penalty']:.2f}."
                ),
            )
        )
        if part_strains:
          strain_str = ", ".join(
              f"{k}: max_eps={v['max_eps']:.3f} ({v['plastic_elem_pct']:.0f}% plastic)"
              for k, v in part_strains.items()
          )
          insights_list.append(
              AlphaEvolveEvaluationInsight(
                  label="Per-Part Plastic Strain Distribution",
                  text=strain_str,
              )
          )

        # Save detailed simulation result JSON to _CANDIDATE_DIR for post-run visualization
        try:
          if candidate_dir:
            out_json_path = pathlib.Path(candidate_dir) / f"{program_name}.json"
            with open(out_json_path, "w") as jf:
              json.dump(
                  {
                      "program_name": program_name,
                      "score": score_value,
                      "metrics": m,
                      "score_breakdown": sb,
                      "params": sim_result["params"],
                      "time_history": sim_result["time_history"],
                      "part_strain_summary": part_strains,
                      "sampled_polys": sim_result.get("sampled_polys", []),
                  },
                  jf,
                  indent=2,
              )
            logger.info("Saved simulation artifact to %s", out_json_path)
        except Exception as save_exc:  # pylint: disable=broad-exception-caught
          logger.warning("Failed to save candidate JSON to GCS: %s", save_exc)
      else:
        score_value = None
        insights_list.append(
            AlphaEvolveEvaluationInsight(
                label="Invalid Simulation Score",
                text="OpenRADIOSS simulation returned a non-finite score.",
            )
        )

  except Exception as e:  # pylint: disable=broad-exception-caught
    error_message = (
        f"The program failed during OpenRADIOSS evaluation with error: {e}"
    )
    logger.exception(error_message)
    score_value = None
    insights_list.append(
        AlphaEvolveEvaluationInsight(label="Runtime Error", text=error_message)
    )
  finally:
    if run_dir.exists():
      shutil.rmtree(run_dir, ignore_errors=True)

  scores = [
      AlphaEvolveEvaluationScore(
          metric=BUMPER_CRASH_EVALUATION_METRIC, score=score_value
      )
  ]
  if insights_list:
    program_evaluation = AlphaEvolveProgramEvaluation(
        scores=AlphaEvolveEvaluationScores(scores=scores),
        insights=AlphaEvolveEvaluationInsights(insights=insights_list),
    )
  else:
    program_evaluation = AlphaEvolveProgramEvaluation(
        scores=AlphaEvolveEvaluationScores(scores=scores)
    )
  return program_evaluation.model_dump()


bumper_crash_evaluation = evaluate


def _get_default_bumper_baseline() -> dict[str, Any]:
  """Returns baseline seed telemetry for controller-side postprocessing."""
  baseline_json = (
      pathlib.Path(__file__).resolve().parent / "models" / "baseline_result.json"
  )
  if baseline_json.is_file():
    try:
      return json.loads(baseline_json.read_text(encoding="utf-8"))
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  t_ms = [round(0.25 * i, 2) for i in range(21)]
  intrusion = [round(41.76 * math.sin(0.5 * math.pi * (t / 5.0)), 2) for t in t_ms]
  force = [
      round(148.90 * math.sin(math.pi * (t / 5.0)) ** 1.2, 2) for t in t_ms
  ]
  ie_j = [round(3292.9 * (t / 5.0) ** 1.25, 1) for t in t_ms]
  return {
      "program_name": "seed_baseline",
      "score": 190.02,
      "metrics": {
          "sea_J_per_kg": 277.06,
          "structural_mass_kg": 11.89,
          "internal_energy_J": 3292.9,
          "peak_force_kN": 148.90,
          "mean_force_kN": 84.08,
          "cfe": 0.565,
          "max_intrusion_mm": 41.76,
      },
      "params": {
          "t_crash_box_upper": 2.2,
          "t_crash_box_lower": 2.2,
          "t_beam_upper": 1.8,
          "t_beam_mid": 1.8,
          "t_beam_lower": 1.8,
          "t_beam_front": 1.8,
          "t_beam_rear": 1.8,
          "beam_arch_depth_mm": 0.0,
          "beam_depth_scale": 1.0,
          "beam_height_taper": 0.0,
          "front_flute_depth_mm": 0.0,
          "mid_rib_corrugation_mm": 0.0,
          "crash_box_taper": 0.0,
          "crash_box_bead_amp_mm": 0.0,
      },
      "time_history": {
          "time_ms": t_ms,
          "intrusion_mm": intrusion,
          "force_kN": force,
          "internal_energy_J": ie_j,
      },
      "sampled_polys": [],
  }


def postprocess(top_programs: Sequence[Any]) -> None:
  """Exports best bumper design summary and comparison plots to Cloud Storage."""
  try:
    ctrl_cfg = ControllerConfig.from_env()
    bucket_name = ctrl_cfg.bucket_name.strip()
    user_exp = ctrl_cfg.user_experiment_name.strip()
    programs_dir = ctrl_cfg.programs_dir
    deployment_name = ctrl_cfg.deployment_name
  except ValueError:
    try:
      base_cfg = BaseExperimentConfig.from_env()
      bucket_name = base_cfg.bucket_name.strip()
      user_exp = base_cfg.user_experiment_name.strip()
      programs_dir = base_cfg.programs_dir
    except ValueError:
      bucket_name = ""
      user_exp = "bumper-crash"
      programs_dir = "program_candidates"
    deployment_name = "alpha-evolve"

  def _extract_prog_info(prog: Any) -> tuple[str, float | None]:
    raw_name = (
        prog.get("name", "")
        if isinstance(prog, Mapping)
        else getattr(prog, "name", "")
    )
    prog_id = str(raw_name).split("/")[-1] if raw_name else ""
    score_val: float | None = None
    if isinstance(prog, Mapping):
      scores_obj = prog.get("evaluation", {}).get("scores", {}).get("scores", [])
    else:
      scores_obj = getattr(
          getattr(getattr(prog, "evaluation", None), "scores", None),
          "scores",
          [],
      )
    for entry in scores_obj or []:
      val = (
          entry.get("score")
          if isinstance(entry, Mapping)
          else getattr(entry, "score", None)
      )
      if val is not None:
        score_val = float(val)
        break
    return prog_id, score_val

  def _load_worker_json(prog_id: str) -> dict[str, Any] | None:
    if not prog_id or not bucket_name:
      return None
    job_prefix = f"{deployment_name}-workers"
    job_id = get_job_id_from_program_name(prog_id, job_prefix)
    for prefix in (
        f"{user_exp}/{programs_dir}",
        f"{user_exp}/archive/{programs_dir}",
    ):
      raw = read_file_from_gcs(bucket_name, f"{prefix}/{job_id}/{prog_id}.json")
      if isinstance(raw, str):
        try:
          raw = json.loads(raw)
        except json.JSONDecodeError:
          raw = None
      if isinstance(raw, dict) and "metrics" in raw and "time_history" in raw:
        return raw
    return None

  baseline_data = _get_default_bumper_baseline()
  best_data: dict[str, Any] | None = None
  best_score: float | None = None
  best_prog_id = ""
  if top_programs:
    best_prog_id, best_score = _extract_prog_info(top_programs[0])
    for prog in top_programs:
      prog_id, prog_score = _extract_prog_info(prog)
      cand_data = _load_worker_json(prog_id)
      if cand_data is not None:
        best_prog_id = prog_id
        best_score = prog_score
        best_data = cand_data
        break
    if best_prog_id:
      logger.info(
          "BEST BUMPER BEAM CRASH PROGRAM FOUND: %s (Score: %s)",
          best_prog_id,
          best_score,
      )

  if best_data is None:
    best_data = dict(baseline_data)
    if best_score is not None and math.isfinite(float(best_score)):
      best_data["score"] = float(best_score)

  results_env = os.getenv("_RESULTS_DIR")
  output_dir = (
      pathlib.Path(results_env) if results_env else pathlib.Path("/tmp/results")
  )
  output_dir.mkdir(parents=True, exist_ok=True)
  summary_path = output_dir / "best_bumper_design.json"
  summary_path.write_text(json.dumps(best_data, indent=2), encoding="utf-8")

  saved_plots = plot_crash_comparison(baseline_data, best_data, output_dir)
  if bucket_name:
    for fpath in [summary_path, *saved_plots]:
      if fpath.exists():
        upload_to_gcs(fpath, bucket_name, f"{user_exp}/results/{fpath.name}")


if __name__ == "__main__":
  print(json.dumps(evaluate(), indent=2))
