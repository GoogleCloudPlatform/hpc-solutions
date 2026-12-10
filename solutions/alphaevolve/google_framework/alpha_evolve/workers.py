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

"""Worker classes for sampling and evaluating programs in the AlphaEvolve system."""

import asyncio
import contextlib
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

_SAFE_JOB_ID_RE = re.compile(r"\A[a-zA-Z0-9._-]+\Z")

from .engine import ExecutionEngine
from .experiment import AlphaEvolveExperiment
from .utils import (
    archive_full_program_dir_gcs,
    check_duplicate_evaluation,
    create_full_programs_path,
    get_program_candidate_file_path,
    get_program_candidate_result_path,
    process_and_log_evaluation,
    read_file_from_gcs,
    sanitize_slurm_candidate_id,
)

logger = logging.getLogger(__name__)


class SamplingWorker:
  """A worker that polls for new programs and dispatches them via an ExecutionEngine.

  Since acquire_programs is sync but fast, we call it directly but
  must sleep if no work is found to yield control to other tasks.

  Attributes:
    experiment: The AlphaEvolveExperiment instance.
    engine: The ExecutionEngine instance.
    poll_interval: The interval to wait between polling for new programs.
  """

  def __init__(
      self,
      experiment: AlphaEvolveExperiment,
      engine: ExecutionEngine,
      poll_interval=4,
  ):
    self.experiment = experiment
    self.ae_client = experiment.client
    self.engine = engine
    self.poll_interval = poll_interval
    # Number of programs to acquire per call to AlphaEvolve API
    self.num_acquired_programs_per_call = 5

  async def run(self):
    while True:
      try:
        # Run sync acquire_programs call off the main asyncio event loop thread
        logger.info("Trying to acquire programs")
        response = await asyncio.to_thread(
            self.experiment.acquire_programs,
            self.num_acquired_programs_per_call,
        )
        if response and "programs" in response:
          programs = response["programs"]
          self.experiment.stats["num_programs_generated"] += len(programs)
          for program in programs:
            logger.info("  Program acquired: %s", program["name"])
            # Dispatch via the abstracted engine (Cloud Batch or Slurm)
            await self.engine.dispatch(program)
        else:
          # No program found: we sleep to pause this loop
          logger.info("  No programs acquired, retrying...")
          await asyncio.sleep(self.poll_interval)

      except asyncio.CancelledError:
        raise
      except Exception as e:
        if any(
            err in str(e)
            for err in ["403", "401", "Permission", "Forbidden", "denied"]
        ):
          logger.error(
              "SamplingWorker encountered unrecoverable permission error. Stopping worker: %s",
              e,
          )
          raise e
        logger.error(
            "SamplingWorker encountered transient error (will retry): %s", e
        )
        await asyncio.sleep(self.poll_interval)


class ResultsListener:
  """Listens for job completion events from Pub/Sub and submits results to AlphaEvolve.

  Both Cloud Batch and Slurm `epilog_pubsub.sh` publish Pub/Sub attributes
  `NewJobState` and `JobName` (plus optional `SlurmJobId` on Slurm). The Slurm
  watchdog reuses `process_job_event()` directly for lost-notification recovery.
  """

  def __init__(
      self,
      experiment: AlphaEvolveExperiment,
      subscriber,
      batch_notification_subscription: str,
      bucket_name: str,
      programs_dir: str,
      batch_client: Any,
      user_experiment_name: str,
      delete_succeeded_jobs: bool,
      expected_job_prefix: Optional[str] = None,
      on_job_done: Optional[Callable[[str], None]] = None,
  ):
    """Initializes the ResultsListener."""
    self.experiment = experiment
    self.ae_client = experiment.client
    self.subscriber = subscriber
    self.batch_notification_subscription = batch_notification_subscription
    self.bucket_name = bucket_name
    self.programs_dir = programs_dir
    self.batch_client = batch_client
    self.user_experiment_name = user_experiment_name
    self.delete_succeeded_jobs = delete_succeeded_jobs
    self.expected_job_prefix = expected_job_prefix
    self.on_job_done = on_job_done
    self._job_locks_guard = threading.Lock()
    self._job_locks: Dict[str, Tuple[threading.Lock, int]] = {}

  @contextlib.contextmanager
  def _job_lock(self, job_id: str):
    """Serializes concurrent completion handling for the same job_id."""
    with self._job_locks_guard:
      lock, refs = self._job_locks.get(job_id, (None, 0))
      if lock is None:
        lock = threading.Lock()
      self._job_locks[job_id] = (lock, refs + 1)
    try:
      with lock:
        yield
    finally:
      with self._job_locks_guard:
        cur_lock, cur_refs = self._job_locks[job_id]
        if cur_refs <= 1:
          self._job_locks.pop(job_id, None)
        else:
          self._job_locks[job_id] = (cur_lock, cur_refs - 1)

  def _notify_job_done(self, job_id: str) -> None:
    if self.on_job_done is not None:
      try:
        self.on_job_done(job_id)
      except Exception as e:
        logger.warning(
            "[Listener] on_job_done callback failed for %s: %s", job_id, e
        )

  def _delete_completed_job(self, job_name: str) -> None:
    delete_fn = getattr(self.batch_client, "delete_job", None)
    if callable(delete_fn):
      delete_fn(job_name)
    else:
      self.batch_client.delete_batch_job(job_name)

  def process_job_event(
      self,
      job_name: str,
      new_state: str,
      slurm_job_id: Optional[str] = None,
  ) -> bool:
    """Processes a single job completion event.

    Args:
      job_name: Full Cloud Batch job resource path or `slurm/<job_id>`.
      new_state: Job state string (e.g., `SUCCEEDED`, `FAILED`).
      slurm_job_id: Optional numeric Slurm job ID for REST accounting lookup.

    Returns:
      True if the event was handled (safe to ack / clear watchdog marker),
      False if a transient error occurred and delivery should be retried.
    """
    if self.expected_job_prefix:
      if not job_name.startswith(self.expected_job_prefix):
        logger.warning(
            "[Listener] Ignoring job %s not matching expected prefix %s.",
            job_name,
            self.expected_job_prefix,
        )
        return True
      suffix = job_name[len(self.expected_job_prefix):]
      if not suffix or "/" in suffix or "\\" in suffix:
        logger.warning(
            "[Listener] Ignoring job %s with invalid suffix after prefix %s.",
            job_name,
            self.expected_job_prefix,
        )
        return True

    job_id = job_name.split("/")[-1]
    if not job_id or job_id in (".", "..") or not _SAFE_JOB_ID_RE.match(job_id):
      logger.warning("[Listener] Ignoring job with unsafe job_id: %r", job_name)
      return True

    if new_state not in ["SUCCEEDED", "FAILED"]:
      logger.info("Ignoring message for job %s with state %s", job_id, new_state)
      return True

    with self._job_lock(job_id):
      return self._process_job_event_locked(
          job_name=job_name,
          job_id=job_id,
          new_state=new_state,
          slurm_job_id=slurm_job_id,
      )

  def _process_job_event_locked(
      self,
      job_name: str,
      job_id: str,
      new_state: str,
      slurm_job_id: Optional[str] = None,
  ) -> bool:
    # Check if this job's program has already been evaluated to prevent duplicate processing.
    # When expected_job_prefix is configured (e.g. "slurm/<deployment>-workers-"),
    # strip it directly so hyphenated and mixed-case candidate IDs stay intact.
    if self.expected_job_prefix:
      event_candidate_id = job_name[len(self.expected_job_prefix):]
    else:
      event_candidate_id = job_id.split("-")[-1]
    if check_duplicate_evaluation(
        self.bucket_name, self.user_experiment_name, event_candidate_id
    ):
      logger.info(
          "[Listener] Program %s (Job %s) already evaluated in results.csv. "
          "Ignoring duplicate message.",
          event_candidate_id,
          job_id,
      )
      self._notify_job_done(job_id)
      return True

    blob_path = create_full_programs_path(
        self.user_experiment_name, self.programs_dir, job_id
    )

    program_name = None
    lock_token = None
    evaluation = None
    eval_time = 0.0
    should_delete_job = False
    result_data = None

    if new_state == "SUCCEEDED":
      logger.info("✅ Job %s SUCCEEDED. Triggering result collection...", job_id)
      program_result_path = get_program_candidate_result_path(blob_path)

      for attempt in range(5):
        result_data = read_file_from_gcs(self.bucket_name, program_result_path)
        if result_data is not None:
          break
        time.sleep(attempt + 1)

      if isinstance(result_data, dict):
        program_name = result_data.get("name")
        lock_token = result_data.get("lockToken")
        evaluation = result_data.get("evaluation")
        eval_time = result_data.get("eval_time", 0.0)
        should_delete_job = self.delete_succeeded_jobs
      elif result_data is not None:
        logger.warning(
            "[Listener] Ignoring malformed non-object result payload for "
            "job %s (got %s).",
            job_id,
            type(result_data).__name__,
        )
        result_data = None
      else:
        logger.error("Error: Failed to read result data for job %s", job_id)

    elif new_state == "FAILED":
      logger.error("❌ Job %s FAILED.", job_id)

    # Handle failure or missing results
    if new_state == "FAILED" or (new_state == "SUCCEEDED" and result_data is None):
      program_data_path = get_program_candidate_file_path(blob_path)
      program_data = read_file_from_gcs(self.bucket_name, program_data_path)

      if not isinstance(program_data, dict):
        logger.error(
            "CRITICAL: Could not read valid program input data from GCS for "
            "job %s. Cannot report failure to AlphaEvolve.",
            job_id,
        )
        self._notify_job_done(job_id)
        return True

      program_name = program_data.get("name")
      lock_token = program_data.get("lockToken")

      scores_list = (
          [{"metric": m, "score": None} for m in self.experiment.metrics_list]
          if self.experiment.metrics_list
          else []
      )

      if new_state == "FAILED":
        if slurm_job_id is not None:
          job_status = self.batch_client.get_job_status(
              job_name, slurm_job_id=slurm_job_id
          )
        else:
          job_status = self.batch_client.get_job_status(job_name)
        if job_status.get("is_spot_preemption"):
          insight_label = "PREEMPTION_ERROR"
          insight_text = (
              "Evaluation failed due to Spot VM preemption starvation: "
              f"{job_status.get('description')}"
          )
        else:
          insight_label = "CRITICAL_ERROR"
          desc = job_status.get("description")
          insight_text = f"Evaluation failed: {desc}" if desc else "Evaluation failed"
          scores_list.append({"metric": "compile_success", "score": 0.0})

        evaluation = {
            "scores": {"scores": scores_list},
            "insights": {
                "insights": [{"label": insight_label, "text": insight_text}]
            },
        }
      else:  # SUCCEEDED but missing results - Uncommon case
        evaluation = {
            "scores": {"scores": scores_list},
            "insights": {"insights": []},
        }
      eval_time = 0.0

    # Verify candidate belongs to this experiment before parsing or submission.
    if not isinstance(program_name, str) or not program_name.startswith(
        f"{self.experiment.experiment_name}/"
    ):
      logger.warning(
          "[Listener] Skipping submission: invalid or foreign program "
          "name: %s vs %s",
          program_name,
          self.experiment.experiment_name,
      )
      self._notify_job_done(job_id)
      return True

    # Common submission logic
    raw_candidate_id = program_name.split("/")[-1] or "unknown"
    candidate_program_id = (
        sanitize_slurm_candidate_id(raw_candidate_id)
        if self.expected_job_prefix
        else raw_candidate_id
    )
    if (
        candidate_program_id != event_candidate_id
        and check_duplicate_evaluation(
            self.bucket_name, self.user_experiment_name, candidate_program_id
        )
    ):
      logger.info(
          "[Listener] Program %s (Job %s) already evaluated in results.csv. "
          "Ignoring duplicate message.",
          candidate_program_id,
          job_id,
      )
      self._notify_job_done(job_id)
      return True

    # Filter evaluation results to only include valid keys
    valid_keys = {"scores", "insights"}
    submission_eval_filtered = {}
    if isinstance(evaluation, dict):
      submission_eval_filtered = {
          k: v for k, v in evaluation.items() if k in valid_keys
      }

    # If the evaluator did not provide scores (e.g. on compilation error or crash),
    # populate the primary metric with None using the controller's known metrics list
    scores_obj = submission_eval_filtered.get("scores")
    if not isinstance(scores_obj, dict):
      scores_obj = {}
      submission_eval_filtered["scores"] = scores_obj
    scores_list = scores_obj.get("scores")
    if not isinstance(scores_list, list) or not scores_list:
      metrics = (
          self.experiment.metrics_list
          if getattr(self.experiment, "metrics_list", None)
          else ["score"]
      )
      scores_obj["scores"] = [{"metric": m, "score": None} for m in metrics]

    logger.info("Filtered evaluation result: %s", submission_eval_filtered)

    submission_eval = {
        "program": program_name,
        "lock_token": lock_token,
        "evaluation": submission_eval_filtered,
    }

    logger.info(
        "[Listener] DEBUG payload: program=%s, lock_token=%s",
        program_name,
        lock_token,
    )
    logger.info(
        "[Listener] Submitting result for: %s | Score %s",
        program_name,
        submission_eval_filtered,
    )

    try:
      self.experiment.submit_program_evaluations([submission_eval])
      self.experiment.stats["num_programs_evaluated"] += 1
      logger.info(
          "[Listener] Submitted results for: %s programs.",
          self.experiment.stats["num_programs_evaluated"],
      )
    except Exception as e:
      if "FAILED_PRECONDITION" in str(e) or "Precondition check failed" in str(
          e
      ):
        logger.info(
            "[Listener] Unrecoverable precondition error. Acknowledging message."
        )
        self._notify_job_done(job_id)
        return True
      logger.error(
          "[Listener] Transient error submitting evaluation: %s. Requesting redelivery.",
          e,
      )
      return False

    # Only reach side-effects if submit_program_evaluations succeeded
    process_and_log_evaluation(
        candidate_program_id,
        evaluation,
        eval_time,
        logger,
        self.bucket_name,
        self.user_experiment_name,
        self.experiment.metrics_list,
    )

    # Move the evaluation data to the old evaluations folder
    archive_full_program_dir_gcs(
        self.bucket_name, self.user_experiment_name, self.programs_dir, job_id
    )

    if should_delete_job:
      self._delete_completed_job(job_name)
    elif new_state == "SUCCEEDED":
      logger.info(
          "Skipping deletion for job %s (_DELETE_SUCCEEDED_JOBS is false)",
          job_id,
      )

    self._notify_job_done(job_id)
    return True

  def callback(self, message):
    """Callback function to process incoming Pub/Sub messages.

    Args:
      message: The Pub/Sub message received.
    """
    try:
      attributes = getattr(message, "attributes", None) or {}
      new_state = attributes.get("NewJobState")
      job_name = attributes.get("JobName") or ""
      slurm_job_id = attributes.get("SlurmJobId")

      if not new_state or not job_name:
        logger.debug("Ignoring Pub/Sub message without NewJobState/JobName.")
        message.ack()
        return

      handled = self.process_job_event(
          job_name=job_name,
          new_state=new_state,
          slurm_job_id=slurm_job_id,
      )
      if handled:
        message.ack()
      else:
        message.nack()
    except Exception as e:
      logger.error("[Listener] Error processing result: %s", e, exc_info=True)
      message.nack()

  def start(self):
    """Starts the Pub/Sub subscriber to listen for messages."""
    logger.info(
        "[Listener] Subscribing to: %s", self.batch_notification_subscription
    )
    return self.subscriber.subscribe(
        self.batch_notification_subscription, callback=self.callback
    )
