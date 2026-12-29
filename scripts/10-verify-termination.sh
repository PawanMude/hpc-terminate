#!/usr/bin/env bash
# 10 - Verify every manifest resource is gone and nothing is still tagged with the DeploymentId.
# Read-only. Exits non-zero if the teardown is INCOMPLETE.
# Usage: scripts/10-verify-termination.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm verify --env "$ENV" || die "teardown verification is INCOMPLETE; see reports/$ENV/teardown-result.json"
