#!/usr/bin/env bash
# Shared helpers for the termination scripts. Source this file; do not execute it.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly REPO_ROOT
readonly EXPECTED_REGION="us-east-1"
PYTHON="${PYTHON:-python3}"

log() {
  local level="$1"; shift
  printf 'ts=%s level=%s script=%s msg="%s"\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$level" \
    "$(basename "${BASH_SOURCE[2]:-$0}")" "$*" >&2
}
info() { log INFO "$@"; }
warn() { log WARN "$@"; }
die() { log ERROR "$@"; exit 1; }

require_cmd() {
  local cmd
  for cmd in "$@"; do command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"; done
}

validate_env() {
  case "${1:-}" in
    staging|production) ;;
    *) die "environment must be 'staging' or 'production' (got '${1:-}')" ;;
  esac
}

enforce_region() {
  export AWS_REGION="$EXPECTED_REGION" AWS_DEFAULT_REGION="$EXPECTED_REGION"
}

require_vars() {
  local v
  for v in "$@"; do [[ -n "${!v:-}" ]] || die "environment variable $v is required"; done
}

hpcterm() { (cd "$REPO_ROOT" && "$PYTHON" -m hpcterm "$@"); }
