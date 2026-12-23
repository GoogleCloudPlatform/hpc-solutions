# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Main controller loop for the AlphaEvolve experiment orchestration."""

import asyncio
import copy
import inspect
import json
import logging
import os
import re
import signal
from typing import Any, Callable, Dict, List, Optional

from .client import AlphaEvolveClient
from .config import ControllerConfig
from .execution import ExecutionEngine, DistributedEngine, SlurmEngine
from .experiment import AlphaEvolveExperiment
from .utils import read_file_from_gcs, write_file_to_gcs, delete_file_from_gcs, get_positive_int_env
from .workers import SamplingWorker

logger = logging.getLogger(__name__)


class AlphaEvolveController:
  """Controller for AlphaEvolve experiments, managing client, experiment, and engine.

  Attributes:
    client: The AlphaEvolveClient instance for Discovery Engine API communication.
    experiment: The AlphaEvolveExperiment instance tracking experiment lifecycle.
    config: The ControllerConfig instance containing validated settings and defaults.
    project_id: Google Cloud project ID.
    bucket_name: The name of the GCS bucket to use for storing experiment data.
    user_experiment_name: Identifier for the user optimization experiment.
    evaluation_mode: The evaluation mode of the controller ('batch' or 'slurm').
    engine: The ExecutionEngine instance (DistributedEngine or SlurmEngine) managing jobs and Pub/Sub notifications.
  """

  def __init__(
      self,
      client: Optional[AlphaEvolveClient] = None,
      config: Optional[ControllerConfig] = None,
  ):
    """Initializes the AlphaEvolveController with optional client and config.

    Args:
      client: Optional AlphaEvolveClient instance. If not provided, created from config.
      config: Optional ControllerConfig instance. If not provided, parsed from environment.
    """
    self.experiment: Optional[AlphaEvolveExperiment] = None
    self.config = config or ControllerConfig.from_env()

    self.project_id = self.config.project_id
    self.bucket_name = self.config.bucket_name
    self.user_experiment_name = self.config.user_experiment_name
    self.evaluation_mode = self.config.evaluation_mode

    # Fallback for Client
    if client:
      self.client = client
    else:
      logger.info("Client not provided, creating from configuration.")
      self.client = AlphaEvolveClient(
          project_id=self.config.project_id,
          location=self.config.location,
          collection=self.config.collection,
          engine=self.config.engine,
          assistant=self.config.assistant,
          base_url=self.config.base_url,
      )

    # Create Engine in __init__ based on evaluation_mode ('batch' or 'slurm')
    if self.evaluation_mode == "slurm":
      logger.info(
          "ENGINE: SlurmEngine (Pub/Sub + Slurm REST API) created by Controller in __init__"
      )
      self.engine = SlurmEngine(config=self.config)
    else:
      logger.info(
          "ENGINE: Distributed (Pub/Sub + Cloud Batch) created by Controller in __init__"
      )
      batch_params: Dict[str, Any] = {}
      if self.config.evaluation_machine_type.startswith("n1-"):
        batch_params["accelerator_count"] = self.config.accelerator_count
        batch_params["accelerator_type"] = self.config.accelerator_type
      self.engine = DistributedEngine(
          project_id=self.config.project_id,
          batch_notification_sub=self.config.pubsub_subscription,
          bucket_name=self.config.bucket_name,
          programs_dir=self.config.programs_dir,
          batch_params=batch_params,
          user_experiment_name=self.config.user_experiment_name,
          delete_succeeded_jobs=self.config.delete_succeeded_jobs,
          deployment_name=self.config.deployment_name,
      )

  async def run_loop(
      self,
      evaluator_function: Optional[Callable] = None,
      exp_config: Optional[Dict[str, Any]] = None,
      initial_program: Optional[Dict[str, Any]] = None,
      experiment: Optional[AlphaEvolveExperiment] = None,
      num_samplers: Optional[int] = None
  ):
    """Starts or resumes the experiment and the chosen ExecutionEngine.

    Args:
      evaluator_function: The evaluation function (required if experiment is None).
      exp_config: The experiment configuration (required if experiment is None).
      initial_program: The initial program content (required if experiment is None).
      experiment: Optional AlphaEvolveExperiment instance.
      num_samplers: Optional number of samplers to use.

    Returns:
      The AlphaEvolveExperiment instance.
    """
    # Fallback for Experiment (Create or Resume)

    if experiment:
        self.experiment = experiment
    else:
        logger.info("Experiment not provided, resolving create/resume state.")
        if not evaluator_function or not exp_config or not initial_program:
            raise ValueError("Must provide evaluator_function, exp_config, and initial_program if experiment is None")

        if exp_config is not None:
            exp_config = copy.deepcopy(exp_config)

        # Validate run_settings
        run_settings = exp_config.get("run_settings")
        if run_settings and isinstance(run_settings, dict):
            max_programs = run_settings.get("max_programs")
            concurrency = run_settings.get("concurrency")
            if max_programs is not None:
                try:
                    max_programs_val = int(max_programs)
                except (ValueError, TypeError):
                    raise ValueError(f"run_settings.max_programs must be an integer, got {max_programs}")
                if max_programs_val <= 0:
                    raise ValueError(f"run_settings.max_programs must be strictly positive, got {max_programs}")
            if concurrency is not None:
                try:
                    concurrency_val = int(concurrency)
                except (ValueError, TypeError):
                    raise ValueError(f"run_settings.concurrency must be an integer, got {concurrency}")
                if concurrency_val <= 0:
                    raise ValueError(f"run_settings.concurrency must be strictly positive, got {concurrency}")

            # Validate and translate max_duration
            max_duration = run_settings.get("max_duration")
            max_hours = None
            if max_duration is not None:
                if isinstance(max_duration, str) and max_duration.endswith("s") and max_duration[:-1].isdigit():
                    max_seconds = int(max_duration[:-1])
                    max_hours = max_seconds // 3600
                    if max_hours < 1 or max_hours > 24 or max_seconds % 3600 != 0:
                        raise ValueError(f"run_settings.max_duration must be between 1 and 24 hours inclusive, got {max_duration}")
                else:
                    try:
                        max_hours = int(max_duration)
                    except (ValueError, TypeError):
                        raise ValueError(f"run_settings.max_duration must be an integer hour (1-24), got {max_duration!r}")
                    if max_hours < 1 or max_hours > 24:
                        raise ValueError(f"run_settings.max_duration must be between 1 and 24 hours inclusive, got {max_duration}")
                # Translate to protobuf Duration string (seconds)
                run_settings["max_duration"] = f"{max_hours * 3600}s"

            # Validate and translate idle_timeout
            idle_timeout = run_settings.get("idle_timeout")
            if idle_timeout is not None:
                if isinstance(idle_timeout, str) and idle_timeout.endswith("s") and idle_timeout[:-1].isdigit():
                    idle_seconds = int(idle_timeout[:-1])
                    idle_hours = idle_seconds // 3600
                    if idle_hours < 1 or idle_seconds % 3600 != 0:
                        raise ValueError(f"run_settings.idle_timeout must be at least 1 hour, got {idle_timeout}")
                else:
                    try:
                        idle_hours = int(idle_timeout)
                    except (ValueError, TypeError):
                        raise ValueError(f"run_settings.idle_timeout must be an integer hour, got {idle_timeout!r}")
                    if idle_hours < 1:
                        raise ValueError(f"run_settings.idle_timeout must be at least 1 hour, got {idle_timeout}")

                effective_max = max_hours if max_hours is not None else 6
                if idle_hours >= effective_max:
                    raise ValueError(f"run_settings.idle_timeout ({idle_timeout}) must be strictly less than run_settings.max_duration ({effective_max})")
                # Translate to protobuf Duration string (seconds)
                run_settings["idle_timeout"] = f"{idle_hours * 3600}s"

        max_programs_evaluated = self.config.max_programs_evaluated

        # Check for resume state on GCS
        experiment_data = read_file_from_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json")

        self.experiment = AlphaEvolveExperiment(self.client, evaluator_function, max_programs_evaluated)

        if experiment_data:
            logger.info("Resuming experiment from GCS state.")
            self.experiment.session_name = experiment_data["session_name"]
            self.experiment.experiment_name = experiment_data["experiment_name"]
            self.experiment.initial_program = experiment_data["initial_program"]
            try:
                self.experiment.resume_experiment()
            except Exception as e:
                if "Experiment is failed" in str(e):
                    logger.info("Deleting failed/unresumable experiment state file from GCS.")
                    delete_file_from_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json")
                raise e

            experiment_state = self.experiment.get_experiment().get("state")
            if experiment_state == "COMPLETED":
                logger.info("Experiment is completed. No further action can be taken to resume it.")
                delete_file_from_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json")
                return
        else:
            logger.info("Creating new experiment.")
            try:
                self.experiment.create_experiment(exp_config)
            except Exception as e:
                logger.error("Failed to create experiment: %s", e)
                raise Exception(f"Failed to create experiment at AlphaEvolve API. Please verify that your Engine and Session are correctly configured, and that your GCP project is allow-listed to access AlphaEvolve. Details: {e}") from e

            try:
                self.experiment.create_initial_program(initial_program)
            except Exception as e:
                if "Unexpected content on the same line as EVOLVE-BLOCK-START" in str(e):
                    error_msg = "EVOLVE-BLOCK-START markers must be on their own lines without leading or trailing text."
                    logger.error("Failed to create initial program: %s", error_msg)
                    raise ValueError(error_msg) from e
                elif "INVALID_ARGUMENT" in str(e):
                    error_msg = (
                        "Failed to create initial program due to INVALID_ARGUMENT at AlphaEvolve API. "
                        "This usually indicates that the initial program payload structure or content is invalid. "
                        "Please verify that all file paths are correct and contents are valid for the specified language."
                    )
                    logger.error("Failed to create initial program: %s", error_msg)
                    raise ValueError(error_msg) from e
                else:
                    error_msg = f"Failed to create initial program: {e}"
                    logger.error(error_msg)
                    raise Exception(error_msg) from e
            self.experiment.start_experiment()
            logger.info("Experiment started: %s", self.experiment.experiment_name)

            current_experiment = {
                "session_name": self.experiment.session_name,
                "experiment_name": self.experiment.experiment_name,
                "initial_program": initial_program,
            }
            write_file_to_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json", json.dumps(current_experiment))

    # Now we definitely have an experiment and a client in self.

    if num_samplers is None:
        num_samplers = self.config.num_samplers

    poll_interval = self.config.poll_interval

    evaluator_func = self.experiment.evaluator_client
    client_evaluator_method = evaluator_func.__name__

    try:
        function_file = inspect.getfile(evaluator_func)
        client_evaluator_script = os.path.splitext(function_file)[0]
    except Exception as e:
        logger.warning("Could not determine evaluator script path via inspect: %s", e)
        client_evaluator_script = None

    logger.info("Configuring engine evaluator metadata in run_loop")
    self.engine.configure_evaluator(
        client_evaluator_script=client_evaluator_script,
        client_evaluator_method=client_evaluator_method,
        region=self.config.region,
    )

    # Register graceful shutdown signal handlers so the controller exits
    # cleanly on SIGTERM/SIGINT while leaving in-flight evaluator jobs active
    # for Pub/Sub collection on resume.
    stop_event = asyncio.Event()
    registered_signals: List[signal.Signals] = []
    loop = asyncio.get_running_loop()

    def _handle_shutdown_signal(sig_name: str) -> None:
      logger.warning("Received %s; initiating graceful controller shutdown.", sig_name)
      stop_event.set()

    sampler_tasks: List[asyncio.Task[Any]] = []
    try:
      for sig in (signal.SIGTERM, signal.SIGINT):
        try:
          loop.add_signal_handler(sig, _handle_shutdown_signal, sig.name)
          registered_signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
          pass

      # Initialize the engine
      await self.engine.start(self.experiment)

      # Start the Sampler tasks
      logger.info("Starting %d Sampler (polling) tasks.", num_samplers)
      sampler_tasks = [
          asyncio.create_task(SamplingWorker(self.experiment, self.engine, poll_interval=poll_interval).run())
          for _ in range(num_samplers)
      ]

      # Main wait loop until experiment criteria are met or termination signal arrives
      while not stop_event.is_set():
        # Monitor sampler tasks liveness and auto-restart dead ones
        for i, task in enumerate(sampler_tasks):
          if task.done():
            exc = task.exception() if not task.cancelled() else None
            if exc and any(err in str(exc) for err in ["403", "401", "Permission", "Forbidden", "denied"]):
              logger.error("Sampler task %d failed with unrecoverable permission error: %s", i, exc)
              raise exc
            logger.warning("Sampler task %d died unexpectedly (error: %s). Restarting sampler...", i, exc)
            sampler_tasks[i] = asyncio.create_task(
                SamplingWorker(self.experiment, self.engine, poll_interval=poll_interval).run()
            )

        # We terminate if experiment state is marked as COMPLETE by AE or we reach the specified max programs evaluated
        try:
          if self.experiment.stopping_criteria_met():
            logger.info("Stopping criteria met.")
            # Delete only when Experiment is marked as COMPLETE by AE
            exp_data = self.experiment.get_experiment()
            if exp_data and exp_data.get("state") == "COMPLETED":
              delete_file_from_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json")
            break
        except Exception as e:
          if "Experiment is FAILED" in str(e):
            logger.info("Deleting failed experiment state file from GCS.")
            delete_file_from_gcs(self.bucket_name, f"{self.user_experiment_name}/current_experiment.json")
          raise e
        try:
          await asyncio.wait_for(stop_event.wait(), timeout=15)
        except asyncio.TimeoutError:
          pass

    finally:
      for sig in registered_signals:
        try:
          loop.remove_signal_handler(sig)
        except (NotImplementedError, RuntimeError, ValueError):
          pass
      # Graceful shutdown
      logger.info("Shutting down controller...")

      # Stop samplers and wait for in-flight dispatches to unwind before
      # stopping the engine so no Slurm jobs are orphaned.
      for task in sampler_tasks:
        task.cancel()
      await asyncio.gather(*sampler_tasks, return_exceptions=True)

      # Stop the engine
      await self.engine.stop()
      logger.info("All workers and samplers terminated.")

  def list_programs(self, params: Dict[str, Any]):
      if not self.experiment:
          raise ValueError("Experiment has not been initialized.")
      return self.experiment.list_programs(params=params)