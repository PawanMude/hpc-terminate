#!/usr/bin/env bash
# 11 - Teardown report, teardown-cost-verification.md and the signed teardown-result.json
# (read by aws-hpc-deploy-pipeline's production readiness stage).
# Usage: scripts/11-generate-teardown-report.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
require_vars TEARDOWN_SIGNING_KEY_ARN
hpcterm report --env "$ENV"
