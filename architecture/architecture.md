# Termination architecture

Diagrams: [termination-architecture.mmd](termination-architecture.mmd),
[staging-teardown.mmd](staging-teardown.mmd), [production-teardown.mmd](production-teardown.mmd).

## TD-1 Separation from creation

This repository never creates HPC infrastructure: its roles explicitly deny CreateStack,
CreateFileSystem, RunInstances, CreateVpc and similar, and a test scans the code for creation calls.
The creation repository's deploy role explicitly denies deleting FSx and environment stacks.

## TD-2 The manifest is the only source of truth

The registry pointer `manifests/<env>/current.json` names one deployment. The manifest must pass:
SHA-256 checksum, KMS `VerifyMac` (the termination roles cannot `GenerateMac` with the manifest key, so
they cannot forge one), the v1 contract (exactly one FSx entry, ARN consistent with account/region,
no duplicate IDs, every entry OWNED with a known phase), and the context check (environment, caller
account, `us-east-1`, optional/required `EXPECTED_DEPLOYMENT_ID`).

## TD-3 Ownership is proven, never assumed

A resource is OWNED only if all of: exact manifest ID; matching DeploymentId tag (taggable types);
matching account; `us-east-1`; creation evidence (a live member of the exact stack ID recorded in the
manifest, or a node carrying the recorded cluster name); matching Project/Environment/ManagedBy/
CreatedByScript tags; and nothing marking it shared or protected. Otherwise it is PROTECTED,
UNKNOWN or MISSING. Look-alike stacks and resources of other deployments are reported and preserved.
Unexplained instances or network interfaces inside the deployment VPC, or resources carrying the
DeploymentId but absent from the manifest, block the whole plan.

## TD-4 Guarded clients make the dry run read-only by construction

All AWS calls go through `GuardedClients`. In READ_ONLY mode only describe/list/get/verify calls and
writes under `teardown/` in the registry are allowed; anything else raises before reaching AWS.
In EXECUTE mode a destructive call is allowed only for its own phase (for example
`fsx.delete_file_system` only in `fsx-filesystem`). The pcluster CLI runner applies the same rule.
The dry-run CodeBuild project also uses a role without destructive permissions (defense in depth).

## TD-5 Approval is bound to the plan

The dry run exports `PLAN_SHA256` and `DEPLOYMENT_ID` as CodeBuild variables; the manual approval shows
them; the Terminate action receives them from the pipeline (not from an editable file). Execution
recomputes the plan from fresh discovery and stops if the hash differs (plan edited after approval,
or ownership drift). The plan hash excludes timestamps and compute nodes that ParallelCluster scales
up and down on its own.

Typed confirmation `DELETE aws-hpc-parallelcluster <uuid>` comes from the `CONFIRMATION` pipeline
variable (CodePipeline V2) or from the approval comment of **this** execution's ManualApproval action
(`GetPipelineState` `latestExecution.summary`, checked against the current pipeline execution ID).
If neither matches exactly, execution stops. The approval-comment path relies on `summary` carrying
the reviewer's comment; verify this on the first real run, and if it is empty, start the pipeline with
the `CONFIRMATION` variable instead (fail closed either way).

## TD-6 Staging and production are independent

Two pipelines, two sets of CodeBuild projects, two sets of roles (one template deployed per
environment). Destructive permissions are limited to `stack/hpc-<stg|prd>-*`, resources tagged
`Environment=<env>`, and ParallelCluster IAM/Lambda/DynamoDB names with the environment's prefix, plus
an explicit deny on the other environment's tag. Manifest reads are limited to `manifests/<env>/*`.
Production additionally requires `EXPECTED_DEPLOYMENT_ID`.

## TD-7 Dependency-aware order

quiesce (stop compute fleet) -> cluster (`pcluster delete-cluster`, after checking its CloudFormation
stack ARN equals the manifest) -> FSx file system (only once the cluster stack is gone and no instance
remains in the VPC; ownership re-proven) -> fsx stack (security group and Lustre rules; FSx has
`DeletionPolicy: Retain`, so the stack is deleted only after the file system) -> monitoring stack ->
network stack (CloudFormation removes VPC resources in dependency order; refused if any unexplained ENI
or instance remains). Ownership is re-checked from scratch immediately before every phase.

## TD-8 Safe to re-run

Every phase records `started`, `completed`, `skipped` or `FAILED` in a journal in the registry.
Missing resources are MISSING, not errors, so a repeated run makes no destructive call. After an
interruption the approved plan no longer matches reality, so a new dry run and approval are required;
the new plan contains only what is left.
