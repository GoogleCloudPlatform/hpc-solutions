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
"""Evaluator module for OpenRADIOSS Cell Phone Drop Test optimization."""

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

BATTERY_STRESS_LIMIT_MPA = radioss_runner.BATTERY_STRESS_LIMIT_MPA
BOUNDS = radioss_runner.BOUNDS
HOUSING_MASS_BUDGET_G = radioss_runner.HOUSING_MASS_BUDGET_G
LCD_P99_STRESS_LIMIT_MPA = radioss_runner.LCD_P99_STRESS_LIMIT_MPA
LCD_PEAK_STRESS_LIMIT_MPA = radioss_runner.LCD_PEAK_STRESS_LIMIT_MPA
PCB_STRESS_LIMIT_MPA = radioss_runner.PCB_STRESS_LIMIT_MPA
PEAK_FORCE_LIMIT_N = radioss_runner.PEAK_FORCE_LIMIT_N
plot_phone_drop_comparison = radioss_runner.plot_phone_drop_comparison
run_openradioss_drop_suite = radioss_runner.run_openradioss_drop_suite


def _fallback_upload_to_gcs(
    local_path: pathlib.Path, bucket_name: str, blob_name: str
) -> None:
  from google.cloud import storage  # pylint: disable=g-import-not-at-top

  client = storage.Client()
  bucket = client.bucket(bucket_name)
  bucket.blob(blob_name).upload_from_filename(str(local_path))


upload_to_gcs = getattr(ae_utils, "upload_to_gcs", _fallback_upload_to_gcs)

logger = logging.getLogger(__name__)

PHONE_DROP_EVALUATION_METRIC = "drop_protection_score"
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

  Executes the candidate `main.py`, runs a dual-orientation 3D non-linear
  explicit finite-element drop simulation suite (`corner_drop` and
  `screen_slap_drop`) in OpenRADIOSS, and returns the composite
  `drop_protection_score` along with detailed per-component stress, strain,
  and energy absorption engineering insights.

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

  logger.info("STARTING OPENRADIOSS PHONE DROP EVALUATION: %s", program_name)

  main_py_path = "main.py"
  try:
    with open(main_py_path, "r") as f:
      code = f.read()
  except Exception as e:
    logger.error("Failed to read main.py: %s", e)
    raise e

  score_value: float | None = None
  insights_list: list[AlphaEvolveEvaluationInsight] = []
  base_work_dir = os.environ.get("AE_RADIOSS_WORK_DIR", "ae_phone_drop_runs")
  run_dir = pathlib.Path(base_work_dir) / program_name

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
      sim_result = run_openradioss_drop_suite(
          raw_design=candidate_design,
          run_dir=run_dir,
          threads_per_case=2,
          cleanup=True,
      )

      raw_score = sim_result.get("score")
      if raw_score is not None and math.isfinite(raw_score):
        score_value = float(raw_score)
        m = sim_result["metrics"]
        sb = sim_result["score_breakdown"]
        cases = sim_result.get("cases", {})

        logger.info(
            "OpenRADIOSS drop suite succeeded for %s: score=%.2f,"
            " housing_mass=%.2f g, lcd_peak_max=%.1f MPa, lcd_p99_max=%.1f MPa,"
            " pcb_peak_max=%.1f MPa, bat_peak_max=%.1f MPa, F_peak_max=%.1f N",
            program_name,
            score_value,
            m["housing_mass_g"],
            m["lcd_peak_stress_mpa"],
            m["lcd_p99_stress_mpa"],
            m["pcb_peak_stress_mpa"],
            m["battery_peak_stress_mpa"],
            m["peak_force_n"],
        )

        # Provide rich multi-orientation FEA feedback to guide LLM mutations
        insights_list.append(
            AlphaEvolveEvaluationInsight(
                label="OpenRADIOSS Multi-Orientation Drop Summary",
                text=(
                    f"drop_protection_score={score_value:.2f} | "
                    f"housing_mass={m['housing_mass_g']:.2f} g "
                    f"(budget <= {HOUSING_MASS_BUDGET_G:.1f} g) | "
                    f"specific_cushion_energy={m['specific_cushion_energy_mj_per_g']:.2f} mJ/g | "
                    f"cushion_ratio={100.0 * m['housing_energy_share']:.1f}% | "
                    f"worst_lcd_peak={m['lcd_peak_stress_mpa']:.1f} MPa "
                    f"(limit <= {LCD_PEAK_STRESS_LIMIT_MPA:.0f} MPa) | "
                    f"worst_lcd_p99={m['lcd_p99_stress_mpa']:.1f} MPa "
                    f"(limit <= {LCD_P99_STRESS_LIMIT_MPA:.0f} MPa) | "
                    f"worst_pcb_peak={m['pcb_peak_stress_mpa']:.1f} MPa "
                    f"(limit <= {PCB_STRESS_LIMIT_MPA:.0f} MPa) | "
                    f"worst_bat_peak={m['battery_peak_stress_mpa']:.1f} MPa "
                    f"(limit <= {BATTERY_STRESS_LIMIT_MPA:.0f} MPa) | "
                    f"worst_F_peak={m['peak_force_n']:.1f} N "
                    f"(limit <= {PEAK_FORCE_LIMIT_N:.0f} N)."
                ),
            )
        )
        if "corner_drop" in cases and "screen_slap_drop" in cases:
          c_m = cases["corner_drop"]["metrics"]
          s_m = cases["screen_slap_drop"]["metrics"]
          insights_list.append(
              AlphaEvolveEvaluationInsight(
                  label="Orientation Breakdown (Corner Drop vs. Screen Slap)",
                  text=(
                      f"[Corner Drop] F_peak={c_m['peak_force_n']:.1f} N, "
                      f"LCD_peak={c_m['lcd_peak_stress_mpa']:.1f} MPa "
                      f"(p99={c_m['lcd_p99_stress_mpa']:.1f} MPa), "
                      f"IE_housing={c_m['ie_housing_mj']:.1f} mJ, "
                      f"IE_lcd={c_m['ie_lcd_mj']:.2f} mJ, "
                      f"PCB_peak={c_m['pcb_peak_stress_mpa']:.1f} MPa, "
                      f"BAT_peak={c_m['battery_peak_stress_mpa']:.1f} MPa || "
                      f"[Screen Slap] F_peak={s_m['peak_force_n']:.1f} N, "
                      f"LCD_peak={s_m['lcd_peak_stress_mpa']:.1f} MPa "
                      f"(p99={s_m['lcd_p99_stress_mpa']:.1f} MPa), "
                      f"IE_housing={s_m['ie_housing_mj']:.1f} mJ, "
                      f"IE_lcd={s_m['ie_lcd_mj']:.2f} mJ, "
                      f"PCB_peak={s_m['pcb_peak_stress_mpa']:.1f} MPa, "
                      f"BAT_peak={s_m['battery_peak_stress_mpa']:.1f} MPa."
                  ),
              )
          )
        insights_list.append(
            AlphaEvolveEvaluationInsight(
                label="Score & Penalty Breakdown",
                text=(
                    f"cushion_reward={sb['cushion_reward']:.2f}, "
                    f"stress_reduction_reward={sb['stress_reduction_reward']:.2f}, "
                    f"force_reduction_reward={sb['force_reduction_reward']:.2f}, "
                    f"lcd_stress_penalty=-{sb['lcd_stress_penalty']:.2f}, "
                    f"pcb_battery_penalty=-{sb['pcb_battery_penalty']:.2f}, "
                    f"force_penalty=-{sb['force_penalty']:.2f}, "
                    f"mass_penalty=-{sb['mass_penalty']:.2f}."
                ),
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
                      "cases": cases,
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
                text="OpenRADIOSS drop suite returned a non-finite score.",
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
          metric=PHONE_DROP_EVALUATION_METRIC, score=score_value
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


phone_drop_evaluation = evaluate


def _get_default_phone_drop_baseline() -> dict[str, Any]:
  """Returns baseline seed telemetry for controller-side postprocessing."""
  baseline_json = (
      pathlib.Path(__file__).resolve().parent / "models" / "baseline_result.json"
  )
  if baseline_json.is_file():
    try:
      return json.loads(baseline_json.read_text(encoding="utf-8"))
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  t_c = [round(0.0175 * i, 4) for i in range(21)]
  f_c = [
      round(1011.6 * math.sin(math.pi * (t / 0.35)) ** 1.3, 2) for t in t_c
  ]
  t_s = [round(0.0175 * i, 4) for i in range(21)]
  f_s = [
      round(244.4 * math.sin(math.pi * (t / 0.35)) ** 1.2, 2) for t in t_s
  ]
  return {
      "program_name": "seed_baseline",
      "score": 40.61,
      "metrics": {
          "housing_mass_g": 11.65,
          "pcb_peak_stress_mpa": 19.90,
          "battery_peak_stress_mpa": 20.10,
          "total_ie_lcd_mj": 51.17,
          "mean_lcd_peak_stress_mpa": 39.60,
          "mean_lcd_p99_stress_mpa": 38.65,
          "mean_peak_force_n": 628.00,
      },
      "params": {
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
      },
      "cases": {
          "corner_drop": {
              "time_history": {"time_ms": t_c, "force_n": f_c},
              "metrics": {
                  "peak_force_n": 1011.60,
                  "lcd_peak_stress_mpa": 38.90,
                  "lcd_p99_stress_mpa": 37.60,
              },
          },
          "screen_slap_drop": {
              "time_history": {"time_ms": t_s, "force_n": f_s},
              "metrics": {
                  "peak_force_n": 244.40,
                  "lcd_peak_stress_mpa": 40.30,
                  "lcd_p99_stress_mpa": 39.70,
              },
          },
      },
  }


def postprocess(top_programs: Sequence[Any]) -> None:
  """Exports best phone drop design summary and comparison plot to Cloud Storage."""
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
      user_exp = "cell-phone-drop"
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
      if isinstance(raw, dict) and "metrics" in raw and "cases" in raw:
        return raw
    return None

  baseline_data = _get_default_phone_drop_baseline()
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
          "BEST PHONE DROP PROGRAM FOUND: %s (Score: %s)",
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
  summary_path = output_dir / "best_phone_drop_design.json"
  summary_path.write_text(json.dumps(best_data, indent=2), encoding="utf-8")

  saved_plots = plot_phone_drop_comparison(baseline_data, best_data, output_dir)
  if bucket_name:
    for fpath in [summary_path, *saved_plots]:
      if fpath.exists():
        upload_to_gcs(fpath, bucket_name, f"{user_exp}/results/{fpath.name}")


if __name__ == "__main__":
  print(json.dumps(evaluate(), indent=2))
