#!/usr/bin/env bash
# 00 - ONE-TIME bootstrap of the two destroy pipelines, run by an administrator after the hpc
# repository's control plane exists (it provides the registry, keys, artifact bucket and the
# GitHub connection). Creates IAM roles and pipelines only - never HPC infrastructure.
# Usage: scripts/00-bootstrap-destroy-pipelines.sh
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(dirname "$0")/lib/common.sh"
enforce_region
require_cmd aws
R=aws-hpc-control-plane-registry
out() { aws cloudformation describe-stacks --stack-name "$1" --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue | [0]" --output text; }
REG="$(out $R RegistryBucketName)"; ART="$(out $R ArtifactBucketName)"; KEY="$(out $R RegistryKeyArn)"
MSK="$(out $R ManifestSigningKeyArn)"; TSK="$(out $R TeardownSigningKeyArn)"; CONN="$(out $R GitHubConnectionArn)"
[[ "$REG" != "None" && -n "$REG" ]] || die "run the hpc repository's scripts/00-bootstrap-control-plane.sh first"
TAGS=(Project=aws-hpc-parallelcluster Component=control-plane Protected=true)

for ENV in staging production; do
  IAM="aws-hpc-terminate-control-plane-iam-$ENV"
  aws cloudformation deploy --stack-name "$IAM" --template-file "$REPO_ROOT/infrastructure/iam/teardown-roles.yaml" \
    --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --tags "${TAGS[@]}" "Environment=$ENV" \
    --parameter-overrides "Environment=$ENV" "RegistryBucketName=$REG" "RegistryKeyArn=$KEY" \
      "ManifestSigningKeyArn=$MSK" "TeardownSigningKeyArn=$TSK" "ArtifactBucketName=$ART" "CodeConnectionArn=$CONN"
  PIPE="aws-hpc-terminate-control-plane-pipeline-$ENV"
  aws cloudformation deploy --stack-name "$PIPE" --template-file "$REPO_ROOT/infrastructure/codepipeline/$ENV-destroy-pipeline.yaml" \
    --no-fail-on-empty-changeset --tags "${TAGS[@]}" "Environment=$ENV" \
    --parameter-overrides "PipelineRoleArn=$(out "$IAM" PipelineRoleArn)" "ReadOnlyRoleArn=$(out "$IAM" ReadOnlyRoleArn)" \
      "TeardownRoleArn=$(out "$IAM" TeardownRoleArn)" "ArtifactBucketName=$ART" "RegistryBucketName=$REG" \
      "RegistryKeyArn=$KEY" "ManifestSigningKeyArn=$MSK" "TeardownSigningKeyArn=$TSK" "CodeConnectionArn=$CONN"
  for s in "$IAM" "$PIPE"; do
    aws cloudformation update-termination-protection --stack-name "$s" --enable-termination-protection >/dev/null
  done
  info "aws-hpc-$ENV-destroy-pipeline ready"
done
