#!/usr/bin/env bash
# 08 - After the cluster is gone and no instance remains in the VPC, re-verify FSx ownership and
# delete only the exact file system in the approved manifest, wait, then delete its stack (SG).
# Usage: scripts/08-delete-owned-fsx.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm execute --env "$ENV" --phases fsx-filesystem,fsx-stack
