#!/usr/bin/env bash
# 05 - Build the dependency-ordered deletion plan and the human-readable dry-run report.
# Strictly read-only (guarded clients block every destructive call). Prints the plan SHA-256.
# Usage: scripts/05-generate-dry-run.sh <staging|production>
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
ENV="${1:-}"; validate_env "$ENV"; enforce_region
hpcterm dry-run --env "$ENV" || die "dry run reported a BLOCKED plan or a safety stop"
info "dry-run report: reports/$ENV/dry-run-report.md  plan sha256: $(cat "$REPO_ROOT/reports/$ENV/PLAN_SHA256")"
