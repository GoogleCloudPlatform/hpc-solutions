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

# Google-maintained distroless Python 3 base; the server uses only the Python
# standard library, so nothing is installed from PyPI. The :nonroot tag tracks
# upstream distroless security patches; pin a @sha256: digest if you need a
# frozen base image.
FROM gcr.io/distroless/python3-debian12:nonroot
WORKDIR /app
COPY csw_batch_mcp/ ./csw_batch_mcp/
ENV PYTHONUNBUFFERED=1 PORT=8080
CMD ["-m", "csw_batch_mcp.mcp"]
