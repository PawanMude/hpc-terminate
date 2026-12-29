#!/usr/bin/env bash
# 04 - Classify every resource as OWNED, PROTECTED, UNKNOWN or MISSING. Read-only.
# Exits non-zero if anything blocks deletion (the plan would be BLOCKED).
# Usage: scripts/04-verify-ownership.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm ownership --env "$ENV" || die "ownership could not be proven for every resource; nothing will be deleted"
