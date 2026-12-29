#!/usr/bin/env bash
# 01 - Prerequisites: tools, region, identity and configuration. Read-only.
# Usage: scripts/01-prerequisites.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"
enforce_region
require_cmd aws "$PYTHON" pcluster
require_vars REGISTRY_BUCKET MANIFEST_SIGNING_KEY_ARN
"$PYTHON" -c "import sys; sys.path.insert(0, '$REPO_ROOT'); from hpcterm import config; config.load('$ENV')" \
  || die "termination configuration for $ENV is invalid"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
info "env=$ENV account=$ACCOUNT region=$EXPECTED_REGION pcluster=$(pcluster version 2>/dev/null | tr -d '\n ')"
