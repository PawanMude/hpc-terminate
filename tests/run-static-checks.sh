#!/usr/bin/env bash
# Static validation for CI and local use. Read-only: never calls AWS.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python3}"
step() { printf '\n==> %s\n' "$*"; }

step "bash -n (syntax)"
mapfile -t SH < <(find scripts tests -name '*.sh' -type f | sort)
for f in "${SH[@]}"; do bash -n "$f"; done
echo "${#SH[@]} shell files OK"

step "ShellCheck"
shellcheck -x -P SCRIPTDIR scripts/*.sh scripts/lib/*.sh tests/*.sh

step "yamllint"
yamllint -c .yamllint.yaml .

step "cfn-lint (CloudFormation templates)"
cfn-lint -r us-east-1 -- infrastructure/*/*.yaml

step "destroy pipelines generated from source of truth"
"$PY" scripts/lib/gen_pipelines.py --check

step "Python syntax"
"$PY" -m compileall -q hpcterm tests scripts/lib

step "Markdown and Mermaid"
"$PY" tests/lint_docs.py

echo
echo "static checks passed"
