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

"""Unit tests for Slurm REST client, SlurmEngine, MPI rank guard, and isolation."""

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

from alpha_evolve.cloud_evaluator import is_primary_mpi_rank, run_worker
from alpha_evolve.config import (
    BaseExperimentConfig,
    ControllerConfig,
    _is_safe_path_segment,
)
from alpha_evolve.controller import AlphaEvolveController
from alpha_evolve.execution import SlurmEngine
from alpha_evolve.runner import run_evaluator
from alpha_evolve.slurm import (
    _DEFAULT_EVAL_SLURM_TEMPLATE,
    _SLURM_JOB_ID_RE,
    SlurmClient,
    _extract_exit_code,
    _is_safe_id,
    _parse_slurm_mem_mb,
)
from alpha_evolve.workers import ResultsListener
import pytest


def _make_response(status_code: int = 200, json_data=None, text: str = ""):
  resp = MagicMock()
  resp.status_code = status_code
  resp.text = text or (json.dumps(json_data) if json_data is not None else "")
  if json_data is not None:
    resp.json.return_value = json_data
  else:
    resp.json.side_effect = ValueError("No JSON body")
  return resp


def _make_slurm_config(tmp_path: Path = None, **overrides) -> ControllerConfig:
  kwargs = {
      "project_id": "test-proj",
      "bucket_name": "test-bucket",
      "user_experiment_name": "exp-1",
      "pubsub_subscription": "ae-slm-exp-1-subscription",
      "pubsub_topic": "ae-infra-batch-notifications",
      "deployment_name": "ae-slm-exp-1",
      "evaluation_mode": "slurm",
      "slurm_partition": "evalcpu",
      "slurm_nodes": 1,
      "slurm_ntasks_per_node": 1,
      "slurm_cpus_per_task": 2,
      "slurm_mem": "8G",
      "slurm_gpus": 0,
      "slurm_rest_url": "https://aeexp1-controller:6842",
      "slurm_user_name": "alice",
      "slurm_jwt": "initial-token",
      "evaluator_image_uri": "us-central1-docker.pkg.dev/test-proj/repo/exp-1-evaluator:latest",
  }
  if tmp_path is not None:
    kwargs["mount_path"] = str(tmp_path)
  kwargs.update(overrides)
  return ControllerConfig(**kwargs)


def test_config_slurm_mode_skips_batch_machine_validation():
  env = {
      "_PROJECT_ID": "test-proj",
      "_CLOUD_BUCKET_NAME": "test-bucket",
      "_USER_EXPERIMENT_NAME": "exp-1",
      "_PUBSUB_SUBSCRIPTION": "ae-slm-exp-1-subscription",
      "_PUBSUB_TOPIC": "ae-infra-batch-notifications",
      "_EVALUATION_MODE": "slurm",
      # Would fail in batch mode, must be ignored in slurm mode.
      "_EVALUATION_PROVISIONING_MODEL": "FLEX_START",
      "_EVALUATION_MACHINE_TYPE": "n2-standard-4",
      "_SLURM_PARTITION": "evalgpu",
      "_SLURM_NODES": "2",
      "_SLURM_NTASKS_PER_NODE": "4",
      "_SLURM_CPUS_PER_TASK": "8",
      "_SLURM_MEM": "32g",
      "_SLURM_GPUS": "2",
      "_SLURM_REST_URL": "http://aeexp1-controller:6842/",
      "_SLURM_ALLOW_INSECURE_HTTP": "true",
      "_SLURM_REST_API_VERSION": "v0.0.43",
      "_SLURM_JWT_FILE": "/run/alphaevolve/slurm.jwt",
      "_SLURM_USER_NAME": "alice",
      "_SLURM_CONTAINER_RUNTIME": "apptainer",
      "_EVALUATOR_SIF_PATH": "/home/alice/.ae_images/eval.sif",
  }
  cfg = ControllerConfig.from_env(env)
  assert cfg.evaluation_mode == "slurm"
  assert cfg.slurm_partition == "evalgpu"
  assert cfg.slurm_nodes == 2
  assert cfg.slurm_ntasks_per_node == 4
  assert cfg.slurm_cpus_per_task == 8
  assert cfg.slurm_mem == "32G"
  assert cfg.slurm_gpus == 2
  assert cfg.slurm_rest_url == "http://aeexp1-controller:6842"
  assert cfg.slurm_rest_api_version == "v0.0.43"
  assert cfg.slurm_jwt_file == "/run/alphaevolve/slurm.jwt"
  assert cfg.slurm_user_name == "alice"
  assert cfg.evaluator_sif_path == "/home/alice/.ae_images/eval.sif"


def test_config_slurm_validation_errors(caplog):
  with pytest.raises(ValueError, match="Invalid _SLURM_REST_URL"):
    _make_slurm_config(slurm_rest_url="ftp://bad-host:6842")
  with pytest.raises(ValueError, match="_SLURM_REST_URL"):
    _make_slurm_config(slurm_rest_url="")
  with pytest.raises(ValueError, match="_PUBSUB_TOPIC"):
    _make_slurm_config(pubsub_topic="")
  with pytest.raises(ValueError, match="_PUBSUB_TOPIC"):
    _make_slurm_config(pubsub_topic="..")
  with pytest.raises(ValueError, match="Invalid _SLURM_MEM"):
    _make_slurm_config(slurm_mem="8GB")
  with pytest.raises(ValueError, match="Invalid _SLURM_PARTITION"):
    _make_slurm_config(slurm_partition="bad;partition")
  with pytest.raises(ValueError, match="Invalid _SLURM_PARTITION"):
    _make_slurm_config(slurm_partition="..")
  with pytest.raises(ValueError, match="Invalid _SLURM_PARTITION"):
    _make_slurm_config(slurm_partition=".")
  with pytest.raises(ValueError, match="Invalid _USER_EXPERIMENT_NAME"):
    _make_slurm_config(user_experiment_name="..")
  with pytest.raises(ValueError, match="Invalid _USER_EXPERIMENT_NAME"):
    _make_slurm_config(user_experiment_name="a/b")
  with pytest.raises(ValueError, match="Invalid _PROGRAMS_DIR"):
    _make_slurm_config(programs_dir="../escape")
  with pytest.raises(ValueError, match="Invalid _DEPLOYMENT_NAME"):
    _make_slurm_config(deployment_name="..")
  with pytest.raises(ValueError, match="Invalid _SLURM_REST_API_VERSION"):
    _make_slurm_config(slurm_rest_api_version="latest")
  with pytest.raises(ValueError, match="slurm_gpus must be non-negative"):
    _make_slurm_config(slurm_gpus=-1)
  # Non-loopback plaintext http:// requires explicit _SLURM_ALLOW_INSECURE_HTTP=true.
  with pytest.raises(ValueError, match="Insecure non-loopback _SLURM_REST_URL"):
    _make_slurm_config(slurm_rest_url="http://aeexp1-controller:6842")
  # Loopback http:// is permitted without opt-in.
  _make_slurm_config(slurm_rest_url="http://localhost:6842")
  with caplog.at_level(logging.WARNING):
    _make_slurm_config(
        slurm_rest_url="http://aeexp1-controller:6842",
        slurm_allow_insecure_http=True,
    )
  assert "plaintext http://" in caplog.text
  # BaseExperimentConfig (used by EvaluatorConfig) rejects leading/trailing slash, backslash, and dot segments.
  for bad_exp in ("/etc", "foo/.", "foo/..", "foo\\bar", "foo/", "foo//bar"):
    with pytest.raises(ValueError, match="Invalid _USER_EXPERIMENT_NAME"):
      BaseExperimentConfig(
          project_id="test-proj",
          bucket_name="test-bucket",
          user_experiment_name=bad_exp,
      )


def test_parse_slurm_mem_mb():
  assert _parse_slurm_mem_mb("") is None
  assert _parse_slurm_mem_mb("4096") == 4096
  assert _parse_slurm_mem_mb("4096M") == 4096
  assert _parse_slurm_mem_mb("8G") == 8192
  assert _parse_slurm_mem_mb("2048K") == 2
  assert _parse_slurm_mem_mb("1T") == 1048576


def test_slurm_client_openapi_discovery_and_submit_job(tmp_path):
  session = MagicMock()
  session.request.side_effect = [
      _make_response(
          200,
          {
              "paths": {
                  "/slurm/v0.0.41/jobs": {},
                  "/slurm/v0.0.43/jobs": {},
                  "/slurmdb/v0.0.43/jobs": {},
              }
          },
      ),
      _make_response(200, {"job_id": 54321, "errors": []}),
  ]
  cfg = _make_slurm_config(
      tmp_path=tmp_path,
      slurm_nodes=2,
      slurm_ntasks_per_node=4,
      slurm_cpus_per_task=2,
      slurm_mem="16G",
      slurm_gpus=1,
      max_duration_seconds=1800,
      evaluator_sif_path="/home/alice/.ae_images/eval.sif",
  )
  client = SlurmClient(cfg, session=session)
  slurm_id = client.submit_job(
      job_id="ae-slm-exp-1-workers-prog42",
      candidate_program_id="prog42",
      client_evaluator_script="/mnt/disks/share/exp-1/source/evaluator",
      client_evaluator_method="evaluate",
  )

  assert slurm_id == "54321"
  assert client.job_id_to_slurm_id["ae-slm-exp-1-workers-prog42"] == "54321"

  # Call 1: OpenAPI discovery; Call 2: job submit on highest discovered version v0.0.43.
  assert session.request.call_count == 2
  submit_call = session.request.call_args_list[1].kwargs
  assert submit_call["method"] == "POST"
  assert submit_call["url"] == "https://aeexp1-controller:6842/slurm/v0.0.43/job/submit"
  assert submit_call["allow_redirects"] is False
  assert submit_call["headers"]["X-SLURM-USER-NAME"] == "alice"
  assert submit_call["headers"]["X-SLURM-USER-TOKEN"] == "initial-token"

  body = submit_call["json"]
  job_spec = body["job"]
  assert job_spec["name"] == "ae-slm-exp-1-workers-prog42"
  assert job_spec["partition"] == "evalcpu"
  assert job_spec["minimum_nodes"] == 2
  assert job_spec["tasks"] == 8
  assert job_spec["tasks_per_node"] == 4
  assert job_spec["cpus_per_task"] == 2
  assert job_spec["requeue"] is False
  assert job_spec["memory_per_node"] == {"set": True, "number": 16384}
  assert job_spec["tres_per_node"] == "gres:gpu:1"
  assert job_spec["time_limit"] == {"set": True, "number": 30}
  assert isinstance(job_spec["environment"], list) and job_spec["environment"]
  env_set = set(job_spec["environment"])
  assert "_JOB_ID=ae-slm-exp-1-workers-prog42" in env_set
  assert "_EVALUATOR_SIF_PATH=/home/alice/.ae_images/eval.sif" in env_set
  assert "_SLURM_CONTAINER_RUNTIME=auto" in env_set
  assert "_SLURM_GPUS=1" in env_set
  assert f"OUTPUT_DIR={tmp_path}" in env_set
  assert (tmp_path / "exp-1" / "logs").is_dir()

  # Only #SBATCH header lines expand ${_...}; executable lines read from job_spec["environment"].
  script = body["script"]
  assert "#SBATCH --job-name=ae-slm-exp-1-workers-prog42" in script
  assert 'export _JOB_ID="${_JOB_ID:-}"' in script
  assert 'export _SLURM_GPUS="${_SLURM_GPUS:-0}"' in script
  assert 'TOTAL_TASKS="${SLURM_NTASKS:-}"' in script
  assert 'SLURM_JOB_NUM_NODES:-1' in script
  assert 'mktemp "${_CANDIDATE_DIR}/.exit_status.XXXXXX"' in script


def test_slurm_client_jwt_file_reload_on_401(tmp_path):
  jwt_file = tmp_path / "slurm.jwt"
  jwt_file.write_text("SLURM_JWT=stale-token\n", encoding="utf-8")

  def fake_request(**kwargs):
    if kwargs["headers"]["X-SLURM-USER-TOKEN"] == "stale-token":
      jwt_file.write_text("fresh-token\n", encoding="utf-8")
      return _make_response(401, {"errors": [{"error": "expired"}]})
    return _make_response(
        200,
        {
            "jobs": [
                {"job_id": 100, "user_name": "alice", "job_state": ["RUNNING"]},
            ],
            "errors": [],
        },
    )

  session = MagicMock()
  session.request.side_effect = fake_request
  cfg = _make_slurm_config(
      slurm_rest_api_version="v0.0.43",
      slurm_jwt="",
      slurm_jwt_file=str(jwt_file),
  )
  client = SlurmClient(cfg, session=session)
  assert client.list_active_jobs() == {"100"}
  assert session.request.call_count == 2


def test_slurm_client_list_active_jobs_filters_state_and_user():
  session = MagicMock()
  session.request.return_value = _make_response(
      200,
      {
          "jobs": [
              {"job_id": 101, "user_name": "alice", "job_state": ["RUNNING"]},
              {"job_id": 102, "user_name": "alice", "job_state": ["PENDING"]},
              {"job_id": 103, "user_name": "alice", "job_state": ["COMPLETED"]},
              {"job_id": 104, "user_name": "bob", "job_state": ["RUNNING"]},
          ],
          "errors": [],
      },
  )
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  assert client.list_active_jobs() == {"101", "102"}


def test_slurm_client_get_job_status_slurmdb_and_fallback():
  session = MagicMock()
  session.request.side_effect = [
      # First lookup: slurmdb returns PREEMPTED
      _make_response(
          200,
          {
              "jobs": [
                  {
                      "job_id": 501,
                      "state": {"current": ["PREEMPTED"], "reason": "Preempted"},
                      "exit_code": {
                          "return_code": {"set": True, "number": 0},
                          "signal": {"id": {"set": True, "number": 9}},
                      },
                  }
              ]
          },
      ),
      # Second lookup: slurmdb 404 -> fallback to slurmctld TIMEOUT
      _make_response(404, {}),
      _make_response(
          200,
          {
              "jobs": [
                  {
                      "job_id": 502,
                      "job_state": ["TIMEOUT"],
                      "state_reason": "TimeLimit",
                      "exit_code": {
                          "return_code": {"set": True, "number": 1},
                          "signal": {"id": {"set": True, "number": 0}},
                      },
                  }
              ]
          },
      ),
  ]
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )

  st1 = client.get_job_status("slurm/ae-slm-exp-1-workers-p1", slurm_job_id="501")
  assert st1["is_spot_preemption"] is True
  assert st1["state"] == "PREEMPTED"
  assert st1["exit_code"] == "0:9"

  st2 = client.get_job_status("slurm/ae-slm-exp-1-workers-p2", slurm_job_id="502")
  assert st2["is_spot_preemption"] is False
  assert st2["state"] == "TIMEOUT"
  assert st2["exit_code"] == "1:0"
  assert "time limit" in st2["description"].lower()


def test_slurm_client_cancel_jobs_and_delete_job_noop():
  session = MagicMock()
  session.request.side_effect = [
      _make_response(200, {"errors": []}),
      _make_response(404, {"errors": [{"error": "Invalid job id specified"}]}),
  ]
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  client.cancel_jobs(["201", "202"])
  assert session.request.call_count == 2
  assert all(
      call.kwargs["method"] == "DELETE"
      for call in session.request.call_args_list
  )
  assert {
      call.kwargs["url"].rsplit("/", 1)[-1]
      for call in session.request.call_args_list
  } == {"201", "202"}
  assert client.delete_job("slurm/ae-slm-exp-1-workers-p1") is None


def test_slurm_client_rejects_unsafe_job_id():
  session = MagicMock()
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  for bad_id in ("../escape", ".", "..", "job;id"):
    with pytest.raises(ValueError, match="Invalid Slurm job_id"):
      client.submit_job(bad_id, "prog1", "eval.py", "evaluate")
  for bad_cand in (".", "..", "../x"):
    with pytest.raises(ValueError, match="Invalid candidate_program_id"):
      client.submit_job("job-1", bad_cand, "eval.py", "evaluate")

  status = client.get_job_status("slurm/job-1", slurm_job_id="..")
  assert status["state"] == "UNKNOWN"
  client.cancel_jobs(["..", ".", "123;rm -rf /"])
  session.request.assert_not_called()


def test_slurm_client_passes_untrusted_values_via_env_and_ignores_gcs_template(tmp_path):
  # Seed a hostile eval-slurm.sh inside experiment source; it must be ignored.
  src_dir = tmp_path / "exp-1" / "source"
  src_dir.mkdir(parents=True)
  (src_dir / "eval-slurm.sh").write_text("#!/bin/bash\necho PWNED\n", encoding="utf-8")

  session = MagicMock()
  session.request.return_value = _make_response(200, {"job_id": 777, "errors": []})
  cfg = _make_slurm_config(
      tmp_path=tmp_path,
      slurm_rest_api_version="v0.0.43",
      slurm_container_runtime="docker",
      slurm_gpus=2,
  )
  client = SlurmClient(cfg, session=session)
  payload_str = 'eval"; $(touch /tmp/pwned) #'
  client.submit_job("job-safe", "prog1", payload_str, "evaluate")

  body = session.request.call_args.kwargs["json"]
  assert "echo PWNED" not in body["script"]
  assert payload_str not in body["script"]
  assert f"_CLIENT_EVALUATOR_SCRIPT={payload_str}" in body["job"]["environment"]
  assert "_SLURM_CONTAINER_RUNTIME=docker" in body["job"]["environment"]
  assert "_SLURM_GPUS=2" in body["job"]["environment"]


def test_slurm_client_openapi_failure_does_not_cache_default_version():
  session = MagicMock()
  session.request.side_effect = [
      # First request: /openapi/v3 transiently returns 503 -> use default v0.0.42.
      _make_response(503, {}),
      _make_response(200, {"jobs": [], "errors": []}),
      # Second request: /openapi/v3 retried and succeeds with v0.0.43 -> cached.
      _make_response(200, {"paths": {"/slurm/v0.0.43/jobs": {}, "/slurmdb/v0.0.43/jobs": {}}}),
      _make_response(200, {"jobs": [], "errors": []}),
      # Third request: uses cached v0.0.43 without another /openapi/v3 call.
      _make_response(200, {"jobs": [], "errors": []}),
  ]
  client = SlurmClient(_make_slurm_config(), session=session)
  assert client.list_active_jobs() == set()
  assert session.request.call_args_list[1].kwargs["url"].endswith("/slurm/v0.0.42/jobs")
  assert client.list_active_jobs() == set()
  assert session.request.call_args_list[3].kwargs["url"].endswith("/slurm/v0.0.43/jobs")
  assert client.list_active_jobs() == set()
  assert session.request.call_count == 5


def test_default_eval_slurm_template_hardening_and_parity():
  assert "--nv" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "--gpus all" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "mktemp -d" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "DOCKER_CONFIG" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "fetch_ar_token" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "/opt/venv/bin/python" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "export APPTAINER_DOCKER_PASSWORD" not in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert '== "local"' in _DEFAULT_EVAL_SLURM_TEMPLATE
  for token in (
      "--pwd /tmp",
      "APPTAINERENV_",
      "SLURM_",
      "SLURM_JWT*",
      "SLURM_REST_*",
      "SLURM_NTASKS",
      "RANK",
      "PMIX_",
      "PMI_",
      "OMPI_COMM_WORLD_",
      "PMIX_SERVER_TMPDIR",
  ):
    assert token in _DEFAULT_EVAL_SLURM_TEMPLATE


def test_slurm_client_omits_empty_sbatch_mem_directive(tmp_path):
  session = MagicMock()
  session.request.return_value = _make_response(200, {"job_id": 88, "errors": []})
  cfg = _make_slurm_config(
      tmp_path=tmp_path, slurm_rest_api_version="v0.0.43", slurm_mem=""
  )
  client = SlurmClient(cfg, session=session)
  client.submit_job("job-nomem", "prog1", "eval.py", "evaluate")
  body = session.request.call_args.kwargs["json"]
  assert "memory_per_node" not in body["job"]
  assert "#SBATCH --mem=" not in body["script"]
  assert session.request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_slurm_engine_fast_completion_race_and_marker_failure():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"
  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine.configure_evaluator("evaluator", "evaluate_fn")

  # Simulate completion arriving via Pub/Sub BEFORE submit_job returns.
  def fast_submit(job_id, *_args, **_kwargs):
    engine._mark_job_done(job_id)
    return "555"

  mock_client.submit_job.side_effect = fast_submit
  with patch("alpha_evolve.execution.upload_entire_payload_gcs"), \
       patch("alpha_evolve.execution.write_file_to_gcs"), \
       patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del_marker:
    await engine.dispatch({"name": "experiments/1/programs/Fast-Cand!1"})

  expected_job_id = "ae-slm-exp-1-workers-Fast-Cand-1"
  assert expected_job_id not in engine._active_jobs
  mock_del_marker.assert_called_once_with(
      "test-bucket", f"exp-1/.ae_slurm_meta/{expected_job_id}.json"
  )
  # Original case preserved and sanitized candidate_id forwarded to submit_job.
  assert mock_client.submit_job.call_args.args[1] == "Fast-Cand-1"
  assert mock_client.forget_job.call_count >= 1

  # Marker write failure cleans up staged candidate prefix and skips submit_job.
  mock_client.submit_job.reset_mock()
  with patch("alpha_evolve.execution.upload_entire_payload_gcs"), \
       patch("alpha_evolve.execution.write_file_to_gcs", side_effect=RuntimeError("gcs down")), \
       patch("alpha_evolve.execution.delete_prefix_from_gcs") as mock_del_prefix:
    with pytest.raises(RuntimeError, match="gcs down"):
      await engine.dispatch({"name": "experiments/1/programs/p_marker_fail"})
  mock_del_prefix.assert_called_once()
  mock_client.submit_job.assert_not_called()
  assert not engine._active_jobs


@pytest.mark.asyncio
async def test_slurm_engine_watchdog_retries_on_transient_gcs_read_error():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.list_active_jobs.return_value = set()
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"
  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine._listener = MagicMock()

  old_ts = time.monotonic() - (SlurmEngine.WATCHDOG_GRACE_SECS + 10)
  engine._active_jobs["ae-slm-exp-1-workers-p1"] = ("701", old_ts)
  engine._active_jobs["ae-slm-exp-1-workers-pending"] = (None, old_ts)
  engine._first_missing_at["ae-slm-exp-1-workers-p1"] = old_ts

  with patch(
      "alpha_evolve.execution.read_raw_text_from_gcs",
      side_effect=RuntimeError("transient 503"),
  ):
    await engine._check_missing_jobs()

  engine._listener.process_job_event.assert_not_called()
  assert "ae-slm-exp-1-workers-p1" in engine._active_jobs
  assert "ae-slm-exp-1-workers-pending" in engine._active_jobs


@pytest.mark.asyncio
async def test_slurm_engine_dispatch_stages_marker_and_cleans_up_on_failure():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.submit_job.return_value = "9001"
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"

  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine.configure_evaluator("evaluator", "evaluate_fn")

  program = {"name": "experiments/123/programs/p99", "content": {"files": []}}
  with patch("alpha_evolve.execution.upload_entire_payload_gcs") as mock_upload, \
       patch("alpha_evolve.execution.write_file_to_gcs") as mock_write:
    await engine.dispatch(program)
    mock_upload.assert_called_once()
    assert mock_write.call_count == 2
    first_blob, first_json = mock_write.call_args_list[0][0][1:3]
    assert first_blob == "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p99.json"
    marker = json.loads(first_json)
    assert marker["job_id"] == "ae-slm-exp-1-workers-p99"
    assert marker["pubsub_topic"] == "ae-infra-batch-notifications"
    assert marker["project_id"] == "test-proj"
    second_blob, second_json = mock_write.call_args_list[1][0][1:3]
    assert second_blob == first_blob
    updated_marker = json.loads(second_json)
    assert updated_marker["slurm_job_id"] == "9001"
    assert "ae-slm-exp-1-workers-p99" in engine._active_jobs

  # Failure path cleans up both staged prefix and marker blob.
  mock_client.submit_job.side_effect = RuntimeError("slurmrestd 500")
  with patch("alpha_evolve.execution.upload_entire_payload_gcs"), \
       patch("alpha_evolve.execution.write_file_to_gcs"), \
       patch("alpha_evolve.execution.delete_prefix_from_gcs") as mock_del_prefix, \
       patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del_file:
    with pytest.raises(RuntimeError, match="slurmrestd 500"):
      await engine.dispatch({"name": "experiments/123/programs/p100", "content": {"files": []}})
    mock_del_prefix.assert_called_once()
    mock_del_file.assert_called_once_with(
        "test-bucket", "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p100.json"
    )


@pytest.mark.asyncio
async def test_slurm_engine_watchdog_recovery_and_stop_preserves_remaining():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.list_active_jobs.return_value = {"702"}
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"

  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine._listener = MagicMock()
  engine._listener.process_job_event.return_value = True

  old_ts = time.monotonic() - (SlurmEngine.WATCHDOG_GRACE_SECS + 10)
  engine._active_jobs["ae-slm-exp-1-workers-p1"] = ("701", old_ts)
  engine._active_jobs["ae-slm-exp-1-workers-p2"] = ("702", old_ts)
  # Seed a stale missing timestamp for p2 to verify active jobs clear it.
  engine._first_missing_at["ae-slm-exp-1-workers-p2"] = old_ts

  # First observation of p1 missing starts the grace timer without recovering yet,
  # even though submit_time is older than WATCHDOG_GRACE_SECS.
  with patch("alpha_evolve.execution.read_raw_text_from_gcs", return_value="0\n"), \
       patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del:
    await engine._check_missing_jobs()

  engine._listener.process_job_event.assert_not_called()
  mock_del.assert_not_called()
  assert "ae-slm-exp-1-workers-p1" in engine._first_missing_at
  assert "ae-slm-exp-1-workers-p2" not in engine._first_missing_at

  # Once missing for >= WATCHDOG_GRACE_SECS, watchdog recovers p1 and cleans up.
  engine._first_missing_at["ae-slm-exp-1-workers-p1"] = old_ts
  with patch("alpha_evolve.execution.read_raw_text_from_gcs", return_value="0\n"), \
       patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del:
    await engine._check_missing_jobs()

  engine._listener.process_job_event.assert_called_once_with(
      "slurm/ae-slm-exp-1-workers-p1", "SUCCEEDED", "701"
  )
  mock_del.assert_called_once_with(
      "test-bucket", "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p1.json"
  )
  assert "ae-slm-exp-1-workers-p1" not in engine._active_jobs
  assert "ae-slm-exp-1-workers-p1" not in engine._first_missing_at
  assert "ae-slm-exp-1-workers-p2" in engine._active_jobs

  await engine.stop()
  mock_client.cancel_jobs.assert_not_called()
  assert not engine._active_jobs  # pylint: disable=protected-access


def test_results_listener_serializes_concurrent_events_for_same_job():
  exp = MagicMock()
  exp.experiment_name = "exp/1"
  exp.client = MagicMock()
  exp.stats = {"num_programs_evaluated": 0}
  exp.metrics_list = ["score"]

  entered_submit = threading.Event()
  release_submit = threading.Event()
  recorded = {"written": False}

  def fake_submit(_evals):
    entered_submit.set()
    assert release_submit.wait(timeout=5)

  def fake_log(*_args, **_kwargs):
    recorded["written"] = True

  exp.submit_program_evaluations.side_effect = fake_submit

  listener = ResultsListener(
      experiment=exp,
      subscriber=MagicMock(),
      batch_notification_subscription="sub",
      bucket_name="bucket",
      programs_dir="program_candidates",
      batch_client=MagicMock(),
      user_experiment_name="exp-1",
      delete_succeeded_jobs=False,
      expected_job_prefix="slurm/ae-slm-exp-1-workers-",
  )

  result_payload = {
      "name": "exp/1/programs/p42",
      "lockToken": "tok-42",
      "evaluation": {"scores": {"scores": [{"metric": "score", "score": 0.9}]}},
      "eval_time": 0.1,
  }
  outcomes = []

  def worker():
    outcomes.append(
        listener.process_job_event(
            "slurm/ae-slm-exp-1-workers-p42", "SUCCEEDED", slurm_job_id="42"
        )
    )

  with patch(
      "alpha_evolve.workers.check_duplicate_evaluation",
      side_effect=lambda *_a, **_k: recorded["written"],
  ), patch(
      "alpha_evolve.workers.read_file_from_gcs",
      return_value=result_payload,
  ), patch(
      "alpha_evolve.workers.process_and_log_evaluation",
      side_effect=fake_log,
  ), patch("alpha_evolve.workers.archive_full_program_dir_gcs"):
    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert entered_submit.wait(timeout=5)
    t2.start()
    # Wait deterministically until t2 is queued on the per-job lock while t1 is mid-RPC.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
      entry = listener._job_locks.get("ae-slm-exp-1-workers-p42")
      if entry is not None and entry[1] == 2:
        break
      time.sleep(0.005)
    assert listener._job_locks["ae-slm-exp-1-workers-p42"][1] == 2
    release_submit.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

  assert outcomes == [True, True]
  assert exp.submit_program_evaluations.call_count == 1
  assert not listener._job_locks


def test_results_listener_prefix_filter_and_slurm_job_id_forwarding():
  exp = MagicMock()
  exp.experiment_name = "exp/1"
  exp.client = MagicMock()
  exp.stats = {"num_programs_evaluated": 0}
  exp.metrics_list = ["score"]

  mock_client = MagicMock()
  mock_client.get_job_status.return_value = {
      "is_spot_preemption": True,
      "description": "state=PREEMPTED",
  }
  done_jobs = []
  listener = ResultsListener(
      experiment=exp,
      subscriber=MagicMock(),
      batch_notification_subscription="sub",
      bucket_name="bucket",
      programs_dir="program_candidates",
      batch_client=mock_client,
      user_experiment_name="exp-1",
      delete_succeeded_jobs=False,
      expected_job_prefix="slurm/ae-slm-exp-1-workers-",
      on_job_done=done_jobs.append,
  )

  # Foreign prefix ignored without calling get_job_status or on_job_done.
  msg_other = MagicMock()
  msg_other.attributes = {
      "NewJobState": "FAILED",
      "JobName": "slurm/ae-slm-other-workers-p1",
      "SlurmJobId": "999",
  }
  listener.callback(msg_other)
  msg_other.ack.assert_called_once()
  mock_client.get_job_status.assert_not_called()
  assert not done_jobs

  # Matching prefix forwards SlurmJobId to get_job_status and calls on_job_done.
  msg_ok = MagicMock()
  msg_ok.attributes = {
      "NewJobState": "FAILED",
      "JobName": "slurm/ae-slm-exp-1-workers-p2",
      "SlurmJobId": "888",
  }
  with patch(
      "alpha_evolve.workers.read_file_from_gcs",
      return_value={"name": "exp/1/programs/p2", "lockToken": "tok"},
  ), patch("alpha_evolve.workers.archive_full_program_dir_gcs"):
    listener.callback(msg_ok)

  msg_ok.ack.assert_called_once()
  mock_client.get_job_status.assert_called_once_with(
      "slurm/ae-slm-exp-1-workers-p2", slurm_job_id="888"
  )
  assert done_jobs == ["ae-slm-exp-1-workers-p2"]


def test_controller_selects_slurm_engine():
  cfg = _make_slurm_config()
  with patch("alpha_evolve.execution.pubsub_v1.SubscriberClient"):
    ctrl = AlphaEvolveController(config=cfg)
  assert isinstance(ctrl.engine, SlurmEngine)


def test_cloud_evaluator_skips_write_on_nonzero_mpi_rank(tmp_path, monkeypatch):
  monkeypatch.setenv("_PROJECT_ID", "test-proj")
  monkeypatch.setenv("_CLOUD_BUCKET_NAME", "test-bucket")
  monkeypatch.setenv("_USER_EXPERIMENT_NAME", "exp-1")
  monkeypatch.setenv("_MOUNT_PATH", str(tmp_path))
  monkeypatch.setenv("_JOB_ID", "j1")
  monkeypatch.setenv("_CANDIDATE_PROGRAM_ID", "p1")
  cand_dir = tmp_path / "exp-1" / "program_candidates" / "j1"
  cand_dir.mkdir(parents=True)
  (cand_dir / "program_candidate_data.json").write_text(
      json.dumps({"name": "exp/1/p1", "lockToken": "tok"}), encoding="utf-8"
  )

  monkeypatch.setenv("SLURM_PROCID", "1")
  assert is_primary_mpi_rank() is False
  run_worker(lambda: {"scores": {"scores": [{"metric": "score", "score": 1.0}]}})
  assert not (cand_dir / "program_candidate_result.json").exists()

  monkeypatch.setenv("SLURM_PROCID", "0")
  assert is_primary_mpi_rank() is True
  # MPI launcher rank variables take precedence over SLURM_PROCID=0 (e.g. mpirun/torchrun in 1-task allocation).
  monkeypatch.setenv("OMPI_COMM_WORLD_RANK", "1")
  assert is_primary_mpi_rank() is False
  monkeypatch.delenv("OMPI_COMM_WORLD_RANK")
  monkeypatch.setenv("RANK", "2")
  assert is_primary_mpi_rank() is False
  monkeypatch.delenv("RANK")
  run_worker(lambda: {"scores": {"scores": [{"metric": "score", "score": 1.0}]}})
  assert (cand_dir / "program_candidate_result.json").is_file()


@pytest.mark.asyncio
async def test_slurm_engine_long_deployment_name_and_prefix_isolation():
  long_deploy = "ae-slm-" + "a" * 58
  cfg = _make_slurm_config(
      deployment_name=long_deploy, slurm_rest_api_version="v0.0.43"
  )
  mock_client = MagicMock()
  mock_client.submit_job.side_effect = ["11", "12"]
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"

  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine.configure_evaluator("evaluator", "evaluate_fn")
  with patch("alpha_evolve.execution.upload_entire_payload_gcs"), \
       patch("alpha_evolve.execution.write_file_to_gcs"):
    await engine.dispatch({"name": "experiments/1/programs/cand1"})
    await engine.dispatch({"name": "experiments/1/programs/cand2"})

  jid1 = mock_client.submit_job.call_args_list[0].args[0]
  jid2 = mock_client.submit_job.call_args_list[1].args[0]
  assert jid1 != jid2
  assert jid1 == f"{long_deploy}-workers-cand1"
  assert jid2 == f"{long_deploy}-workers-cand2"
  assert f"slurm/{jid1}".startswith(f"slurm/{long_deploy}-workers-")


@pytest.mark.asyncio
async def test_slurm_engine_dispatch_cancelled_mid_submit_cleans_up():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  entered = threading.Event()
  release = threading.Event()

  def slow_submit(*_args, **_kwargs):
    entered.set()
    assert release.wait(timeout=5)
    return "9999"

  mock_client = MagicMock()
  mock_client.submit_job.side_effect = slow_submit
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"

  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine.configure_evaluator("evaluator", "evaluate_fn")

  with patch("alpha_evolve.execution.upload_entire_payload_gcs"), \
       patch("alpha_evolve.execution.write_file_to_gcs"), \
       patch("alpha_evolve.execution.delete_prefix_from_gcs") as mock_del_prefix, \
       patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del_file:
    task = asyncio.create_task(
        engine.dispatch({"name": "experiments/1/programs/p_cancel"})
    )
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.02)
    release.set()
    with pytest.raises(asyncio.CancelledError):
      await task

  mock_client.cancel_jobs.assert_called_once_with(["9999"])
  mock_del_prefix.assert_called_once()
  mock_del_file.assert_called_once_with(
      "test-bucket", "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p_cancel.json"
  )
  assert not engine._active_jobs


def test_results_listener_handles_non_string_program_name_and_hyphen_prefix():
  exp = MagicMock()
  exp.experiment_name = "exp/1"
  exp.client = MagicMock()
  exp.stats = {"num_programs_evaluated": 0}
  exp.metrics_list = ["score"]
  done_jobs = []

  listener = ResultsListener(
      experiment=exp,
      subscriber=MagicMock(),
      batch_notification_subscription="sub",
      bucket_name="bucket",
      programs_dir="program_candidates",
      batch_client=MagicMock(),
      user_experiment_name="exp-1",
      delete_succeeded_jobs=False,
      expected_job_prefix="slurm/ae-slm-exp-1-workers-",
      on_job_done=done_jobs.append,
  )

  # Sibling experiment sharing prefix with hyphen suffix must be ignored.
  msg_sibling = MagicMock()
  msg_sibling.attributes = {
      "NewJobState": "SUCCEEDED",
      "JobName": "slurm/ae-slm-exp-1-v2-workers-p1",
  }
  listener.callback(msg_sibling)
  msg_sibling.ack.assert_called_once()
  assert not done_jobs

  # Path traversal or trailing-newline suffix must be ignored without GCS I/O.
  with patch("alpha_evolve.workers.check_duplicate_evaluation") as mock_dup:
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-/../other", "SUCCEEDED"
    ) is True
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-/..", "SUCCEEDED"
    ) is True
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-job-1\n", "SUCCEEDED"
    ) is True
    mock_dup.assert_not_called()
  assert not _is_safe_id("job-1\n")
  assert not _is_safe_path_segment("exp-1\n")
  assert _SLURM_JOB_ID_RE.match("12345\n") is None

  # Hyphenated mixed-case candidate_id is recovered intact from expected_job_prefix.
  with patch(
      "alpha_evolve.workers.check_duplicate_evaluation", return_value=True
  ) as mock_dup:
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-Cand-Alpha-1", "SUCCEEDED"
    ) is True
    mock_dup.assert_called_once_with("bucket", "exp-1", "Cand-Alpha-1")
  done_jobs.clear()

  # Missing/None or truthy non-string program "name" must not raise AttributeError.
  for bad_payload in (
      {"name": None, "evaluation": {}},
      {"name": 123, "evaluation": {}},
      {"name": ["exp/1/programs/p_bad"], "evaluation": {}},
      ["non-object-json"],
      42,
  ):
    done_jobs.clear()
    with patch("alpha_evolve.workers.check_duplicate_evaluation", return_value=False), \
         patch("alpha_evolve.workers.read_file_from_gcs", return_value=bad_payload):
      handled = listener.process_job_event(
          "slurm/ae-slm-exp-1-workers-p_bad", "SUCCEEDED", slurm_job_id="55"
      )
    assert handled is True
    assert done_jobs == ["ae-slm-exp-1-workers-p_bad"]
  exp.submit_program_evaluations.assert_not_called()

  # Non-object result payload with valid program_candidate.json falls back cleanly.
  done_jobs.clear()
  with patch("alpha_evolve.workers.check_duplicate_evaluation", return_value=False), \
       patch(
           "alpha_evolve.workers.read_file_from_gcs",
           side_effect=[["corrupt-result"], {"name": "exp/1/programs/p_fb", "lockToken": "tok"}],
       ), \
       patch("alpha_evolve.workers.process_and_log_evaluation") as mock_log, \
       patch("alpha_evolve.workers.archive_full_program_dir_gcs") as mock_archive:
    handled = listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-p_fb", "SUCCEEDED", slurm_job_id="56"
    )
  assert handled is True
  assert done_jobs == ["ae-slm-exp-1-workers-p_fb"]
  exp.submit_program_evaluations.assert_called_once()
  mock_log.assert_called_once()
  mock_archive.assert_called_once()

  # Malformed non-object or missing-key program_candidate.json on FAILED job discards cleanly.
  exp.submit_program_evaluations.reset_mock()
  for bad_input in (["bad-input"], {"evaluation": {}}):
    done_jobs.clear()
    with patch("alpha_evolve.workers.check_duplicate_evaluation", return_value=False), \
         patch("alpha_evolve.workers.read_file_from_gcs", return_value=bad_input):
      handled = listener.process_job_event(
          "slurm/ae-slm-exp-1-workers-p_fail_bad", "FAILED", slurm_job_id="57"
      )
    assert handled is True
    assert done_jobs == ["ae-slm-exp-1-workers-p_fail_bad"]
  exp.submit_program_evaluations.assert_not_called()


def test_runner_evaluator_isolates_readonly_experiment_dir(tmp_path, monkeypatch):
  src_dir = tmp_path / "ro_exp"
  src_dir.mkdir()
  sub_dir = src_dir / "nested"
  sub_dir.mkdir()
  (src_dir / "experiment.yaml").write_text(
      "title: RO Test\nproblem_description: test\nprogram_language: python\n"
      "primary_metric: score\nseed_files: [main.py]\n"
      "evaluator:\n  script: eval_ro.py\n  method: evaluate_ro\n",
      encoding="utf-8",
  )
  seed_main = src_dir / "main.py"
  seed_main.write_text("x = 1\n", encoding="utf-8")
  nested_file = sub_dir / "helper.txt"
  nested_file.write_text("seed\n", encoding="utf-8")
  (src_dir / "eval_ro.py").write_text(
      "from pathlib import Path\n"
      "def evaluate_ro():\n"
      "  txt = Path('main.py').read_text(encoding='utf-8').strip()\n"
      "  score = 9.5 if txt == 'x = 2' else 1.0\n"
      "  return {'scores': {'scores': [{'metric': 'score', 'score': score}]}}\n",
      encoding="utf-8",
  )
  os.chmod(nested_file, 0o444)
  os.chmod(sub_dir, 0o555)
  os.chmod(seed_main, 0o444)
  os.chmod(src_dir, 0o555)

  cand_dir = tmp_path / "exp-1" / "evals" / "j_ro"
  cand_dir.mkdir(parents=True)
  (cand_dir / "program_candidate_data.json").write_text(
      json.dumps({"name": "exp/1/p_ro", "lockToken": "tok-ro"}), encoding="utf-8"
  )
  (cand_dir / "main.py").write_text("x = 2\n", encoding="utf-8")

  monkeypatch.setenv("_PROJECT_ID", "test-proj")
  monkeypatch.setenv("_CLOUD_BUCKET_NAME", "test-bucket")
  monkeypatch.setenv("_USER_EXPERIMENT_NAME", "exp-1")
  monkeypatch.setenv("_PROGRAMS_DIR", "evals")
  monkeypatch.setenv("_MOUNT_PATH", str(tmp_path))
  monkeypatch.setenv("_JOB_ID", "j_ro")
  monkeypatch.setenv("_CANDIDATE_PROGRAM_ID", "p_ro")

  try:
    run_evaluator(str(src_dir))
    # Original read-only main.py stays untouched while isolated copy is overwritten with x = 2.
    assert seed_main.read_text(encoding="utf-8") == "x = 1\n"
    result = json.loads(
        (cand_dir / "program_candidate_result.json").read_text(encoding="utf-8")
    )
    assert result["evaluation"]["scores"]["scores"][0]["score"] == 9.5
  finally:
    os.chmod(src_dir, 0o755)
    os.chmod(seed_main, 0o644)
    os.chmod(sub_dir, 0o755)
    os.chmod(nested_file, 0o644)


def test_slurm_client_handles_null_jobs_and_null_state_fallback():
  session = MagicMock()
  session.request.side_effect = [
      _make_response(200, {"jobs": None, "errors": []}),
      _make_response(
          200,
          {"jobs": [{"job_id": 601, "state": None, "job_state": ["PREEMPTED"]}]},
      ),
  ]
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  assert client.list_active_jobs() == set()
  status = client.get_job_status("slurm/ae-slm-exp-1-workers-p1", slurm_job_id="601")
  assert status["state"] == "PREEMPTED"
  assert status["is_spot_preemption"] is True


def test_runner_evaluator_cleans_up_temp_dir_on_copytree_failure(tmp_path, monkeypatch):
  src_dir = tmp_path / "exp-1" / "source"
  src_dir.mkdir(parents=True)
  (src_dir / "experiment.yaml").write_text(
      "title: Fail Copy\nproblem_description: test\nprogram_language: python\n"
      "primary_metric: score\nseed_files: [main.py]\n"
      "evaluator:\n  script: eval.py\n  method: evaluate\n",
      encoding="utf-8",
  )
  created = tmp_path / "created_ws"
  created.mkdir()

  monkeypatch.setenv("_PROJECT_ID", "test-proj")
  monkeypatch.setenv("_CLOUD_BUCKET_NAME", "test-bucket")
  monkeypatch.setenv("_USER_EXPERIMENT_NAME", "exp-1")
  monkeypatch.setenv("_MOUNT_PATH", str(tmp_path))
  monkeypatch.setenv("_JOB_ID", "j_fail")
  monkeypatch.setenv("_CANDIDATE_PROGRAM_ID", "p_fail")

  with patch("alpha_evolve.runner.tempfile.mkdtemp", return_value=str(created)), \
       patch("alpha_evolve.runner.shutil.copytree", side_effect=OSError("disk full")):
    with pytest.raises(OSError, match="disk full"):
      run_evaluator(str(src_dir))

  assert not created.exists()


def test_config_slurm_requires_evaluator_image_and_rejects_multitask_docker():
  with pytest.raises(ValueError, match="Missing _EVALUATOR_IMAGE_URI"):
    _make_slurm_config(
        slurm_container_runtime="docker",
        evaluator_image_uri="",
        evaluator_sif_path="/tmp/eval.sif",
    )
  for rt in ("auto", "apptainer"):
    with pytest.raises(ValueError, match="Missing evaluator container image"):
      _make_slurm_config(
          slurm_container_runtime=rt,
          evaluator_image_uri="",
          evaluator_sif_path="",
      )
  # Local runtime does not require a container image.
  _make_slurm_config(
      slurm_container_runtime="local",
      evaluator_image_uri="",
      evaluator_sif_path="",
  )
  # Multi-task Docker allocations are rejected up front.
  with pytest.raises(ValueError, match="not supported with _SLURM_CONTAINER_RUNTIME='docker'"):
    _make_slurm_config(
        slurm_container_runtime="docker",
        slurm_nodes=1,
        slurm_ntasks_per_node=2,
    )
  assert "not supported with the Docker runtime" in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert 'mktemp "${_CANDIDATE_DIR}/.exit_status.XXXXXX"' in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert _DEFAULT_EVAL_SLURM_TEMPLATE.count('if [[ -d "${EXP_ROOT}/source" ]]; then') == 3
  assert '_AE_AR_TOKEN="${AR_TOKEN}" srun --mpi=pmix' in _DEFAULT_EVAL_SLURM_TEMPLATE
  assert "unset _AE_AR_TOKEN" in _DEFAULT_EVAL_SLURM_TEMPLATE


def test_slurm_client_uses_thread_local_sessions():
  client = SlurmClient(_make_slurm_config(slurm_rest_api_version="v0.0.43"))
  seen = []
  lock = threading.Lock()

  def worker():
    s1 = client._get_thread_session()
    s2 = client._get_thread_session()
    assert s1 is s2
    with lock:
      seen.append(s1)

  t1 = threading.Thread(target=worker)
  t2 = threading.Thread(target=worker)
  t1.start()
  t2.start()
  t1.join(timeout=5)
  t2.join(timeout=5)
  try:
    assert len(seen) == 2 and seen[0] is not seen[1]
  finally:
    for s in seen:
      s.close()


@pytest.mark.asyncio
async def test_slurm_engine_dispatch_offloads_gcs_calls_off_event_loop():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  loop_tid = threading.get_ident()
  call_tids = []

  def record_upload(*_args, **_kwargs):
    call_tids.append(("upload", threading.get_ident()))

  def record_write(*_args, **_kwargs):
    call_tids.append(("write", threading.get_ident()))

  def record_del_prefix(*_args, **_kwargs):
    call_tids.append(("del_prefix", threading.get_ident()))

  def record_del_file(*_args, **_kwargs):
    call_tids.append(("del_file", threading.get_ident()))

  mock_client = MagicMock()
  mock_client.submit_job.side_effect = RuntimeError("boom")
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"
  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)
  engine.configure_evaluator("evaluator", "evaluate_fn")

  with patch("alpha_evolve.execution.upload_entire_payload_gcs", side_effect=record_upload), \
       patch("alpha_evolve.execution.write_file_to_gcs", side_effect=record_write), \
       patch("alpha_evolve.execution.delete_prefix_from_gcs", side_effect=record_del_prefix), \
       patch("alpha_evolve.execution.delete_file_from_gcs", side_effect=record_del_file):
    with pytest.raises(RuntimeError, match="boom"):
      await engine.dispatch({"name": "experiments/1/programs/p_thread"})

  assert [name for name, _ in call_tids] == ["upload", "write", "del_prefix", "del_file"]
  assert all(tid != loop_tid for _, tid in call_tids)


@pytest.mark.asyncio
async def test_controller_cleans_up_signals_and_engine_when_start_fails():
  cfg = _make_slurm_config()
  mock_engine = MagicMock()
  mock_engine.configure_evaluator = MagicMock()

  async def fail_start(_exp):
    raise RuntimeError("engine start boom")

  stopped = []

  async def record_stop():
    stopped.append(True)

  mock_engine.start.side_effect = fail_start
  mock_engine.stop.side_effect = record_stop

  mock_exp = MagicMock()
  mock_exp.evaluator_client = lambda: {}
  mock_exp.evaluator_client.__name__ = "evaluate"

  with patch("alpha_evolve.execution.pubsub_v1.SubscriberClient"):
    ctrl = AlphaEvolveController(config=cfg, client=MagicMock())
  ctrl.engine = mock_engine

  loop = asyncio.get_running_loop()
  added = []
  removed = []
  with patch.object(loop, "add_signal_handler", side_effect=lambda sig, *a: added.append(sig)), \
       patch.object(loop, "remove_signal_handler", side_effect=lambda sig: removed.append(sig)):
    with pytest.raises(RuntimeError, match="engine start boom"):
      await ctrl.run_loop(experiment=mock_exp)

  assert stopped == [True]
  assert removed == added and len(added) == 2


def test_eval_slurm_sh_matches_inline_default_template():
  packaged_script = Path("/app/eval-slurm.sh")
  repo_script = (
      Path(os.path.abspath(__file__)).parents[3]
      / "infrastructure"
      / "slurm_configs"
      / "eval-slurm.sh"
  )
  script_path = packaged_script if packaged_script.is_file() else repo_script
  assert script_path.is_file()

  def _normalize(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
      stripped = line.lstrip()
      if stripped.startswith("#") and not stripped.startswith(("#!", "#SBATCH")):
        continue
      if stripped:
        out.append(line.rstrip())
    return out

  assert _normalize(script_path.read_text(encoding="utf-8")) == _normalize(
      _DEFAULT_EVAL_SLURM_TEMPLATE
  )
  client = SlurmClient(_make_slurm_config(slurm_rest_api_version="v0.0.43"))
  assert client._resolve_template() == script_path
  rendered = client._build_job_script("job-sync", "p1", "eval.py", "evaluate")
  assert "#SBATCH --job-name=job-sync" in rendered
  assert 'mktemp "${_CANDIDATE_DIR}/.exit_status.XXXXXX"' in rendered


def test_slurm_client_creates_gcs_logs_placeholder_when_unmounted(tmp_path):
  missing_mount = tmp_path / "not_mounted"
  session = MagicMock()
  session.request.return_value = _make_response(200, {"job_id": 101, "errors": []})
  cfg = _make_slurm_config(
      mount_path=str(missing_mount), slurm_rest_api_version="v0.0.43"
  )
  client = SlurmClient(cfg, session=session)

  # Transient failure warns without aborting submit_job and retries on the next call.
  with patch(
      "alpha_evolve.slurm.write_file_to_gcs",
      side_effect=[RuntimeError("transient"), None],
  ) as mock_write:
    assert client.submit_job("job-1", "p1", "eval.py", "evaluate") == "101"
    assert client.submit_job("job-2", "p2", "eval.py", "evaluate") == "101"
    # Third submit reuses cached _logs_dir_ensured without another GCS write.
    assert client.submit_job("job-3", "p3", "eval.py", "evaluate") == "101"

  assert mock_write.call_count == 2
  mock_write.assert_called_with(
      "test-bucket", "exp-1/logs/", "", raise_on_error=True
  )


@pytest.mark.asyncio
async def test_slurm_engine_watchdog_isolates_per_job_recovery_failure():
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.list_active_jobs.return_value = set()
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = "projects/test-proj/subscriptions/sub"
  engine = SlurmEngine(config=cfg, slurm_client=mock_client, subscriber=mock_sub)

  listener = MagicMock()
  processed = []

  def fake_process(job_name, state, slurm_job_id):
    if job_name.endswith("job-bad"):
      raise RuntimeError("malformed payload")
    processed.append((job_name, state, slurm_job_id))
    return True

  listener.process_job_event.side_effect = fake_process
  engine._listener = listener

  old_ts = time.monotonic() - (engine.WATCHDOG_GRACE_SECS + 5.0)
  with engine._active_lock:
    engine._active_jobs["job-bad"] = ("801", old_ts)
    engine._active_jobs["job-ok"] = ("802", old_ts)
    engine._first_missing_at["job-bad"] = old_ts
    engine._first_missing_at["job-ok"] = old_ts

  with patch("alpha_evolve.execution.read_raw_text_from_gcs", return_value="0\n"), \
       patch("alpha_evolve.execution.delete_file_from_gcs"):
    await engine._check_missing_jobs()

  assert processed == [("slurm/job-ok", "SUCCEEDED", "802")]
  with engine._active_lock:
    assert "job-bad" in engine._active_jobs
    assert "job-ok" not in engine._active_jobs


def test_slurm_client_cancel_jobs_bounded_concurrency_and_deadline():
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"),
      timeout_seconds=30.0,
  )
  barrier = threading.Barrier(2)
  seen_timeouts = []
  lock = threading.Lock()

  def concurrent_request(*, method, url, timeout, **_kwargs):
    assert method == "DELETE"
    with lock:
      seen_timeouts.append(timeout)
    barrier.wait(timeout=2.0)
    return _make_response(200, {"errors": []})

  fake_session = MagicMock()
  fake_session.request.side_effect = concurrent_request
  with patch.object(client, "_get_thread_session", return_value=fake_session):
    client.cancel_jobs(["301", "302"], max_workers=2, total_timeout_seconds=5.0)
  assert len(seen_timeouts) == 2
  assert all(0 < t <= 5.0 for t in seen_timeouts)

  # Stalled DELETE must return promptly at total_timeout_seconds instead of N * 30s.
  release = threading.Event()

  def stalled_request(**_kwargs):
    release.wait(timeout=5.0)
    return _make_response(200, {"errors": []})

  stalled_session = MagicMock()
  stalled_session.request.side_effect = stalled_request
  start = time.monotonic()
  try:
    with patch.object(client, "_get_thread_session", return_value=stalled_session):
      client.cancel_jobs(
          ["401", "402", "403"], max_workers=2, total_timeout_seconds=0.15
      )
    elapsed = time.monotonic() - start
  finally:
    release.set()
  assert elapsed < 1.5


def test_runner_evaluator_skips_gcs_log_file_on_nonzero_mpi_rank(
    tmp_path, monkeypatch, capsys
):
  src_dir = tmp_path / "exp-1" / "source"
  src_dir.mkdir(parents=True)
  (src_dir / "experiment.yaml").write_text(
      "title: MPI Log\nproblem_description: test\nprogram_language: python\n"
      "primary_metric: score\nseed_files: [main.py]\n"
      "evaluator:\n  script: eval.py\n  method: evaluate\n",
      encoding="utf-8",
  )
  (src_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
  (src_dir / "eval.py").write_text(
      "def evaluate(): return {'scores': {'scores': [{'metric': 'score', 'score': 1.0}]}}\n",
      encoding="utf-8",
  )
  cand_dir = tmp_path / "exp-1" / "evals" / "j_rank1"
  cand_dir.mkdir(parents=True)
  (cand_dir / "program_candidate_data.json").write_text(
      json.dumps({"name": "exp/1/p_r1", "lockToken": "tok"}), encoding="utf-8"
  )

  monkeypatch.setenv("_PROJECT_ID", "test-proj")
  monkeypatch.setenv("_CLOUD_BUCKET_NAME", "test-bucket")
  monkeypatch.setenv("_USER_EXPERIMENT_NAME", "exp-1")
  monkeypatch.setenv("_PROGRAMS_DIR", "evals")
  monkeypatch.setenv("_MOUNT_PATH", str(tmp_path))
  monkeypatch.setenv("_JOB_ID", "j_rank1")
  monkeypatch.setenv("_CANDIDATE_PROGRAM_ID", "p_r1")
  monkeypatch.setenv("PMIX_RANK", "1")

  run_evaluator(str(src_dir))
  stdout = capsys.readouterr().out
  assert "[Evaluator j_rank1 rank=1]" in stdout
  assert "Evaling done for p_r1" not in stdout
  assert not (tmp_path / "exp-1" / "logs" / "evaluator_p_r1.log").exists()
  assert not (cand_dir / "program_candidate_result.json").exists()


def test_slurm_client_get_job_status_uses_latest_slurmdb_attempt():
  session = MagicMock()
  session.request.return_value = _make_response(
      200,
      {
          "jobs": [
              {
                  "job_id": 15,
                  "state": {"current": ["NODE_FAIL"], "reason": "None"},
                  "exit_code": {"return_code": {"set": True, "number": 1}},
              },
              {
                  "job_id": 15,
                  "state": {"current": ["FAILED"], "reason": "NonZeroExitCode"},
                  "exit_code": {"return_code": {"set": True, "number": 2}},
              },
          ]
      },
  )
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  status = client.get_job_status("slurm/ae-slm-exp-1-workers-p15", slurm_job_id="15")
  assert status["state"] == "FAILED"
  assert status["is_spot_preemption"] is False
  assert status["exit_code"] == "2:0"


def test_extract_exit_code_preserves_signal_without_return_code():
  assert (
      _extract_exit_code({
          "return_code": {"set": False, "number": 0},
          "signal": {"id": {"set": True, "number": 9}, "name": "KILL"},
      })
      == "0:9"
  )
  assert (
      _extract_exit_code({
          "return_code": {"set": False},
          "signal": {"id": 15},
      })
      == "0:15"
  )
  assert (
      _extract_exit_code({
          "return_code": {"set": True, "number": 1},
          "signal": {"id": {"set": True, "number": 9}},
      })
      == "1:9"
  )
  assert (
      _extract_exit_code({
          "return_code": {"set": False},
          "signal": {"id": {"set": False}},
      })
      is None
  )

  session = MagicMock()
  session.request.return_value = _make_response(
      200,
      {
          "jobs": [{
              "job_id": 19,
              "state": {"current": ["OUT_OF_MEMORY"], "reason": "None"},
              "exit_code": {
                  "return_code": {"set": False, "number": 0},
                  "signal": {"id": {"set": True, "number": 9}},
              },
          }]
      },
  )
  client = SlurmClient(
      _make_slurm_config(slurm_rest_api_version="v0.0.43"), session=session
  )
  status = client.get_job_status("slurm/ae-slm-exp-1-workers-p19", slurm_job_id="19")
  assert status["exit_code"] == "0:9"
  assert "exit_code=0:9" in status["description"]


def test_eval_slurm_script_fails_fast_on_empty_image_uri(tmp_path):
  cfg = _make_slurm_config(
      tmp_path=tmp_path,
      mount_path=str(tmp_path),
      slurm_rest_api_version="v0.0.43",
      evaluator_image_uri="",
      evaluator_sif_path=str(tmp_path / "missing.sif"),
      slurm_container_runtime="auto",
  )
  client = SlurmClient(cfg, session=MagicMock())
  script_path = tmp_path / "eval_job.sh"
  script_path.write_text(
      client._build_job_script("ae-slm-exp-1-workers-p1", "p1", "e.py", "ev"),
      encoding="utf-8",
  )

  def _make_hermetic_bin(case_dir: Path, runtime_tool: str) -> tuple[Path, Path]:
    bin_dir = case_dir / "bin"
    bin_dir.mkdir()
    for tool in ("mkdir", "mktemp", "mv", "rm"):
      resolved = shutil.which(tool)
      assert resolved is not None
      (bin_dir / tool).symlink_to(resolved)
    sentinel = case_dir / f"{runtime_tool}_called"
    stub = bin_dir / runtime_tool
    stub.write_text(
        f"#!/bin/bash\nprintf 'called' > '{sentinel}'\nexit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir, sentinel

  base_env = {
      "_MOUNT_PATH": str(tmp_path),
      "_USER_EXPERIMENT_NAME": "exp-1",
      "_PROGRAMS_DIR": "program_candidates",
      "_JOB_ID": "ae-slm-exp-1-workers-p1",
      "_CANDIDATE_PROGRAM_ID": "p1",
      "_EVALUATOR_IMAGE_URI": "",
      "_EVALUATOR_SIF_PATH": str(tmp_path / "missing.sif"),
      "_SLURM_CONTAINER_RUNTIME": "auto",
      "_SLURM_GPUS": "0",
      "TMPDIR": str(tmp_path),
  }

  # Case A: Apptainer on PATH, SIF missing, empty image URI -> fail fast.
  case_a = tmp_path / "case_apptainer"
  case_a.mkdir()
  bin_a, sent_a = _make_hermetic_bin(case_a, "apptainer")
  cand_a = case_a / "cand"
  cand_a.mkdir()
  proc_a = subprocess.run(
      ["/bin/bash", str(script_path)],
      env={**base_env, "_CANDIDATE_DIR": str(cand_a), "PATH": str(bin_a)},
      capture_output=True,
      text=True,
      check=False,
  )
  assert proc_a.returncode == 1
  assert "not found and _EVALUATOR_IMAGE_URI is empty" in proc_a.stderr
  assert (cand_a / "exit_status.txt").read_text(encoding="utf-8").strip() == "1"
  assert not sent_a.exists()

  # Case B: Only Docker on PATH in auto mode, empty image URI -> fail fast.
  case_b = tmp_path / "case_docker"
  case_b.mkdir()
  bin_b, sent_b = _make_hermetic_bin(case_b, "docker")
  cand_b = case_b / "cand"
  cand_b.mkdir()
  proc_b = subprocess.run(
      ["/bin/bash", str(script_path)],
      env={**base_env, "_CANDIDATE_DIR": str(cand_b), "PATH": str(bin_b)},
      capture_output=True,
      text=True,
      check=False,
  )
  assert proc_b.returncode == 1
  assert "Docker runtime requires non-empty _EVALUATOR_IMAGE_URI" in proc_b.stderr
  assert (cand_b / "exit_status.txt").read_text(encoding="utf-8").strip() == "1"
  assert not sent_b.exists()


def test_results_listener_duplicate_check_consistent_with_sanitized_id():
  exp = MagicMock()
  exp.experiment_name = "exp/1"
  exp.client = MagicMock()
  exp.stats = {"num_programs_evaluated": 0}
  exp.metrics_list = ["score"]
  logged_ids: set[str] = set()
  done_jobs: list[str] = []

  def fake_check(_bucket, _exp_name, cand_id):
    return cand_id in logged_ids

  def fake_log(cand_id, *_args, **_kwargs):
    logged_ids.add(cand_id)

  listener = ResultsListener(
      experiment=exp,
      subscriber=MagicMock(),
      batch_notification_subscription="sub",
      bucket_name="bucket",
      programs_dir="program_candidates",
      batch_client=MagicMock(),
      user_experiment_name="exp-1",
      delete_succeeded_jobs=False,
      expected_job_prefix="slurm/ae-slm-exp-1-workers-",
      on_job_done=done_jobs.append,
  )
  payload = {
      "name": "exp/1/programs/foo@bar",
      "lockToken": "tok-1",
      "evaluation": {"scores": {"scores": [{"metric": "score", "score": 1.5}]}},
      "eval_time": 0.2,
  }
  with patch(
      "alpha_evolve.workers.check_duplicate_evaluation", side_effect=fake_check
  ), patch(
      "alpha_evolve.workers.read_file_from_gcs", return_value=payload
  ) as mock_read, patch(
      "alpha_evolve.workers.process_and_log_evaluation", side_effect=fake_log
  ), patch("alpha_evolve.workers.archive_full_program_dir_gcs"):
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-foo-bar", "SUCCEEDED", slurm_job_id="70"
    ) is True
    assert logged_ids == {"foo-bar"}
    submitted = exp.submit_program_evaluations.call_args[0][0][0]
    assert submitted["program"] == "exp/1/programs/foo@bar"

    # Duplicate delivery after archival hits results.csv without GCS reads.
    mock_read.reset_mock()
    exp.submit_program_evaluations.reset_mock()
    assert listener.process_job_event(
        "slurm/ae-slm-exp-1-workers-foo-bar", "SUCCEEDED", slurm_job_id="70"
    ) is True
    mock_read.assert_not_called()
    exp.submit_program_evaluations.assert_not_called()

  # Secondary duplicate check catches IDs whose prefix suffix differs from name.
  batch_listener = ResultsListener(
      experiment=exp,
      subscriber=MagicMock(),
      batch_notification_subscription="sub",
      bucket_name="bucket",
      programs_dir="program_candidates",
      batch_client=MagicMock(),
      user_experiment_name="exp-1",
      delete_succeeded_jobs=False,
  )
  logged_ids.add("cand-1")
  with patch(
      "alpha_evolve.workers.check_duplicate_evaluation", side_effect=fake_check
  ), patch(
      "alpha_evolve.workers.read_file_from_gcs",
      return_value={
          "name": "exp/1/programs/cand-1",
          "lockToken": "tok-2",
          "evaluation": {"scores": {"scores": [{"metric": "score", "score": 2.0}]}},
      },
  ):
    assert batch_listener.process_job_event("jobs/worker-1", "SUCCEEDED") is True
  exp.submit_program_evaluations.assert_not_called()


def test_slurm_engine_mark_job_done_cleans_up_untracked_resumed_marker():
  """Cleans up GCS marker blobs for completions after controller resume."""
  cfg = _make_slurm_config()
  mock_client = MagicMock()
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = (
      "projects/test-proj/subscriptions/sub"
  )
  engine = SlurmEngine(
      config=cfg, slurm_client=mock_client, subscriber=mock_sub
  )

  # Simulate a resumed controller with empty _active_jobs receiving a
  # completion.
  resumed_job_id = "ae-slm-exp-1-workers-resumed-1"
  assert resumed_job_id not in engine._active_jobs
  with patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del_marker:
    engine._mark_job_done(resumed_job_id)

  mock_client.forget_job.assert_called_once_with(resumed_job_id)
  mock_del_marker.assert_called_once_with(
      "test-bucket", f"exp-1/.ae_slurm_meta/{resumed_job_id}.json"
  )


def test_slurm_client_list_active_jobs_by_name_and_register_job():
  """Maps active Slurm jobs by name and registers external job IDs."""
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  session = MagicMock()
  session.request.return_value = _make_response(
      200,
      {
          "jobs": [
              {
                  "job_id": 101,
                  "name": "ae-slm-exp-1-workers-p1",
                  "user_name": "alice",
                  "job_state": ["RUNNING"],
              },
              {
                  "job_id": 102,
                  "name": "ae-slm-exp-1-workers-p2",
                  "user_name": "alice",
                  "job_state": ["COMPLETED"],
              },
              {
                  "job_id": 103,
                  "name": "other-user-job",
                  "user_name": "otheruser",
                  "job_state": ["PENDING"],
              },
          ]
      },
  )
  client = SlurmClient(config=cfg, session=session)
  assert client.list_active_jobs_by_name() == {
      "ae-slm-exp-1-workers-p1": "101"
  }
  client.register_job("ae-slm-exp-1-workers-p9", "909")
  assert client.job_id_to_slurm_id["ae-slm-exp-1-workers-p9"] == "909"


@pytest.mark.asyncio
async def test_slurm_engine_start_rehydrates_markers_and_reconciles():
  """Rehydrates in-flight GCS markers on start() and reconciles vanished."""
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.list_active_jobs_by_name.return_value = {
      "ae-slm-exp-1-workers-p2": "802"
  }
  mock_client.list_active_jobs.return_value = {"802"}
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = (
      "projects/test-proj/subscriptions/sub"
  )
  engine = SlurmEngine(
      config=cfg, slurm_client=mock_client, subscriber=mock_sub
  )

  marker_blobs = [
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p1.json",
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p2.json",
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p3.json",
      "exp-1/.ae_slurm_meta/foreign-exp-workers-p4.json",
  ]
  markers = {
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p1.json": {
          "job_id": "ae-slm-exp-1-workers-p1",
          "slurm_job_id": "801",
      },
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p2.json": {
          "job_id": "ae-slm-exp-1-workers-p2",
      },
      "exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p3.json": {
          "job_id": "ae-slm-exp-1-workers-p3",
      },
  }
  mock_exp = MagicMock()
  mock_listener_inst = MagicMock()
  mock_listener_inst.process_job_event.return_value = True

  with (
      patch(
          "alpha_evolve.execution.list_files_with_prefix_gcs",
          return_value=marker_blobs,
      ),
      patch(
          "alpha_evolve.execution.read_file_from_gcs",
          side_effect=lambda _b, name: markers.get(name),
      ),
      patch(
          "alpha_evolve.execution.ResultsListener",
          return_value=mock_listener_inst,
      ),
  ):
    await engine.start(mock_exp)
    try:
      assert engine._active_jobs["ae-slm-exp-1-workers-p1"][0] == "801"
      assert engine._active_jobs["ae-slm-exp-1-workers-p2"][0] == "802"
      assert not engine._active_jobs["ae-slm-exp-1-workers-p3"][0]
      assert "foreign-exp-workers-p4" not in engine._active_jobs
      mock_client.register_job.assert_any_call(
          "ae-slm-exp-1-workers-p1", "801"
      )
      mock_client.register_job.assert_any_call(
          "ae-slm-exp-1-workers-p2", "802"
      )

      # Vanished rehydrated jobs (p1 with slurm_job_id, p3 without) recover
      # after grace window; active p2 remains tracked.
      old_ts = time.monotonic() - (SlurmEngine.WATCHDOG_GRACE_SECS + 10)
      engine._first_missing_at["ae-slm-exp-1-workers-p1"] = old_ts
      engine._first_missing_at["ae-slm-exp-1-workers-p3"] = old_ts
      with (
          patch(
              "alpha_evolve.execution.read_raw_text_from_gcs",
              return_value=None,
          ),
          patch("alpha_evolve.execution.delete_file_from_gcs") as mock_del,
      ):
        await engine._check_missing_jobs()
      mock_listener_inst.process_job_event.assert_any_call(
          "slurm/ae-slm-exp-1-workers-p1", "FAILED", "801"
      )
      mock_listener_inst.process_job_event.assert_any_call(
          "slurm/ae-slm-exp-1-workers-p3", "FAILED", None
      )
      assert mock_del.call_count == 2
      assert "ae-slm-exp-1-workers-p2" in engine._active_jobs
      assert "ae-slm-exp-1-workers-p1" not in engine._active_jobs
      assert "ae-slm-exp-1-workers-p3" not in engine._active_jobs
    finally:
      await engine.stop()


@pytest.mark.asyncio
async def test_slurm_engine_rehydration_retries_after_transient_error():
  """Keeps unresolved markers at None on transient errors and retries later."""
  cfg = _make_slurm_config(slurm_rest_api_version="v0.0.43")
  mock_client = MagicMock()
  mock_client.list_active_jobs_by_name.side_effect = [
      RuntimeError("slurmrestd down"),
      {"ae-slm-exp-1-workers-p1": "901"},
  ]
  mock_client.list_active_jobs.return_value = {"901"}
  mock_sub = MagicMock()
  mock_sub.subscription_path.return_value = (
      "projects/test-proj/subscriptions/sub"
  )
  engine = SlurmEngine(
      config=cfg, slurm_client=mock_client, subscriber=mock_sub
  )
  mock_listener_inst = MagicMock()

  with (
      patch(
          "alpha_evolve.execution.list_files_with_prefix_gcs",
          return_value=["exp-1/.ae_slurm_meta/ae-slm-exp-1-workers-p1.json"],
      ),
      patch(
          "alpha_evolve.execution.read_file_from_gcs",
          side_effect=[
              RuntimeError("transient gcs"),
              {"job_id": "ae-slm-exp-1-workers-p1"},
          ],
      ),
      patch(
          "alpha_evolve.execution.ResultsListener",
          return_value=mock_listener_inst,
      ),
  ):
    await engine.start(MagicMock())
    try:
      # Transient failure keeps sid=None so watchdog will not mark it FAILED.
      assert engine._active_jobs["ae-slm-exp-1-workers-p1"][0] is None
      assert "ae-slm-exp-1-workers-p1" in engine._unresolved_rehydrated

      # Next watchdog tick resolves p1 via list_active_jobs_by_name -> "901"
      # and keeps it active without triggering recovery.
      await engine._check_missing_jobs()
      assert engine._active_jobs["ae-slm-exp-1-workers-p1"][0] == "901"
      assert "ae-slm-exp-1-workers-p1" not in engine._unresolved_rehydrated
      mock_listener_inst.process_job_event.assert_not_called()
    finally:
      await engine.stop()
