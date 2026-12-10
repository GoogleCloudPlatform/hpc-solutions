/**
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

variable "bucket_name" {
  description = "Target GCS bucket name where experiment configurations are stored."
  type        = string
}

variable "user_experiment_name" {
  description = "The user experiment name."
  type        = string
}

variable "evaluation_mode" {
  description = "Evaluation execution mode ('batch' or 'slurm')."
  type        = string
  default     = "batch"
  nullable    = false
  validation {
    condition     = contains(["batch", "slurm"], var.evaluation_mode)
    error_message = "Invalid evaluation_mode '${var.evaluation_mode}'. Supported modes are: 'batch', 'slurm'."
  }
}

variable "slurm_cluster_name" {
  description = "Optional Slurm cluster name used to render login-node SSH instructions in 'slurm' mode."
  type        = string
  default     = ""
  nullable    = false
}

variable "zone" {
  description = "Optional GCP zone used to render login-node SSH instructions in 'slurm' mode."
  type        = string
  default     = ""
  nullable    = false
}
