#!/usr/bin/env bash
# 06 - Validate before any destructive phase: the approved plan hash (PLAN_SHA256), the exact
# typed confirmation (CONFIRMATION or this execution's approval comment), and a fresh re-plan
# that must be identical. Any drift stops here.
# Usage: scripts/06-validate-deletion-plan.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
require_vars PLAN_SHA256
hpcterm validate --env "$ENV" || die "deletion plan validation failed; nothing was deleted"
