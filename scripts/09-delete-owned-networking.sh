#!/usr/bin/env bash
# 09 - Delete the exact monitoring and network stacks (CloudFormation removes VPC resources in
# dependency order). Refuses if any unexplained ENI or instance remains in the VPC.
# Usage: scripts/09-delete-owned-networking.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm execute --env "$ENV" --phases monitoring-stack,network-stack
