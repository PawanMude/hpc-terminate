#!/usr/bin/env bash
# 07 - Stop Slurm work and the compute fleet, then delete the exact ParallelCluster cluster
# (pcluster delete-cluster) and wait. Ownership is re-checked immediately before each phase.
# Usage: scripts/07-terminate-parallelcluster.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm execute --env "$ENV" --phases quiesce,cluster
