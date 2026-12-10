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

"""Abstract base class and backend-agnostic protocols for execution engines."""

import abc
from typing import TYPE_CHECKING, Any, Dict, Optional, Protocol

if TYPE_CHECKING:
  from .experiment import AlphaEvolveExperiment


class JobClient(Protocol):
  """Minimal backend-agnostic job client contract shared by Batch and Slurm."""

  def get_job_status(
      self, job_name: str, slurm_job_id: Optional[str] = None
  ) -> Dict[str, Any]:
    """Returns execution status details (including `is_spot_preemption`)."""
    ...

  def delete_job(self, job_name: str) -> None:
    """Cleans up a completed job resource if applicable for the backend."""
    ...


class ExecutionEngine(abc.ABC):
  """Abstract interface for program execution backends."""

  def configure_evaluator(
      self,
      client_evaluator_script: Optional[str],
      client_evaluator_method: str,
      region: Optional[str] = None,
  ) -> None:
    """Configures evaluator entrypoint metadata prior to `start()`.

    Args:
      client_evaluator_script: Path or module name of the evaluator script.
      client_evaluator_method: Name of the evaluator callable.
      region: Optional execution region.
    """
    return None

  @abc.abstractmethod
  async def start(self, experiment: "AlphaEvolveExperiment"):
    """Initialize the engine and any worker tasks.

    Args:
      experiment: The AlphaEvolveExperiment instance.
    """
    pass

  @abc.abstractmethod
  async def dispatch(self, program: Dict[str, Any]):
    """Send a program for evaluation.

    Args:
      program: A dictionary representing the program to be evaluated.
    """
    pass

  @abc.abstractmethod
  async def stop(self):
    """Clean up and stop worker tasks."""
    pass
