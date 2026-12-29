#!/usr/bin/env bash
# 03 - Discover what exists: every manifest ID, everything inside the deployment VPC, every
# resource tagged Project=aws-hpc-parallelcluster and look-alike stacks. Read-only.
# Usage: scripts/03-discover-resources.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm discover --env "$ENV"
