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

locals {
  login_vm_hint = var.slurm_cluster_name != "" ? "${var.slurm_cluster_name}-login-001" : "<slurm-login-vm>"
  zone_flag     = var.zone != "" ? " --zone=${var.zone}" : " --zone=<zone>"

  batch_banner = <<-EOT

\033[1;33m====================================================================\033[0m
\033[1;32m==== How to run your experiment in the Notebook ====\033[0m
All configurations have been natively saved to GCS under: \033[1;34mgs://${var.bucket_name}/${var.user_experiment_name}/\033[0m

Please open the Jupyter Notebook and follow these steps under the 'Show how change experiment run' section:

1. Go to the section: \033[1;36m'Adjust environment variables on the Notebook'\033[0m.
2. Run the interactive cell: \033[1;36m'Run this cell to specify the experiment...'\033[0m.
3. Select the option corresponding to: \033[1;36m'${var.user_experiment_name}'\033[0m.
   This will dynamically load all of your GCS environment variables!
\033[1;33m====================================================================\033[0m
EOT

  slurm_banner = <<-EOT

\033[1;33m====================================================================\033[0m
\033[1;32m==== How to run your AlphaEvolve experiment on Slurm ====\033[0m
All configurations have been saved to GCS under: \033[1;34mgs://${var.bucket_name}/${var.user_experiment_name}/\033[0m

1. Connect to the private Slurm login node over IAP SSH:
   \033[1;36mgcloud compute ssh ${local.login_vm_hint}${local.zone_flag} --tunnel-through-iap\033[0m
2. Submit the containerized controller job (connects to slurmrestd via JWT):
   \033[1;36msbatch /opt/alphaevolve/controller-slurm.sh ${var.user_experiment_name}\033[0m
3. Check job status with \033[1;36msqueue --me\033[0m and monitor trajectories in Colab Enterprise
   by selecting experiment \033[1;36m'${var.user_experiment_name}'\033[0m.
\033[1;33m====================================================================\033[0m
EOT

  banner = var.evaluation_mode == "slurm" ? local.slurm_banner : local.batch_banner
}

resource "terraform_data" "display_instructions" {
  input = {
    bucket_name          = var.bucket_name
    user_experiment_name = var.user_experiment_name
    evaluation_mode      = var.evaluation_mode
    slurm_cluster_name   = var.slurm_cluster_name
    zone                 = var.zone
  }

  provisioner "local-exec" {
    command = <<-EOT
      printf '%b\n' "$BANNER" > /dev/tty 2>&1 || printf '%b\n' "$BANNER"
    EOT

    environment = {
      BANNER = local.banner
    }
  }
}
