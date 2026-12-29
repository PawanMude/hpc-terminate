#!/usr/bin/env bash
# 02 - Load the environment's manifest from the protected registry and verify its SHA-256,
# KMS signature, contract, account, region and (if given) EXPECTED_DEPLOYMENT_ID. Read-only.
# Usage: scripts/02-load-deployment-manifest.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm load --env "$ENV"
