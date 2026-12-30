# hpc-terminate: safe, approved termination for the AWS HPC proof of concept

This repository **terminates** environments created by
**[PawanMude/hpc](https://github.com/PawanMude/hpc)** (AWS ParallelCluster, Slurm, FSx for Lustre and
one NVIDIA GPU node in `us-east-1`). It never creates HPC infrastructure.

It deletes only resources it can prove were created by the corresponding deployment, after a
read-only dry run, an independent manual approval and an exact typed confirmation. Everything else,
including resources with similar names or tags, is preserved and reported.

> **Status:** code, pipeline definitions and mocked tests are complete. Nothing has been run against
> AWS yet; there is no deployment to terminate until the hpc repository deploys.
>
> **Staging is switched off for now** in the hpc repository to keep the proof of concept cheap, so its
> pipeline deploys production directly. Only `aws-hpc-production-destroy-pipeline` is needed; the
> staging destroy pipeline stays defined and tested for when staging is switched back on. Production
> termination is unchanged: dry run, its own manual approval and the typed confirmation.

## Contents

1. [Relationship with the creation repository](#relationship-with-the-creation-repository)
2. [Manifest contract](#manifest-contract)
3. [Ownership verification](#ownership-verification)
4. [Dry run](#dry-run)
5. [Separate staging and production approvals](#separate-staging-and-production-approvals)
6. [Teardown flows](#teardown-flows)
7. [ParallelCluster termination](#parallelcluster-termination)
8. [FSx deletion](#fsx-deletion)
9. [Dependency-aware cleanup](#dependency-aware-cleanup)
10. [Running it](#running-it)
11. [Testing](#testing)
12. [Recovery](#recovery)
13. [Residual-cost checks](#residual-cost-checks)
14. [Repository layout](#repository-layout)

## Relationship with the creation repository

```mermaid
flowchart LR
    subgraph CREATE["hpc repository (creation only)"]
        DP["aws-hpc-deploy-pipeline"]
    end
    subgraph REG["Protected manifest registry (never deleted)"]
        MAN[("manifests/env/uuid<br/>manifest.json + sha256 + KMS HMAC")]
        TD[("teardown/env/uuid<br/>plan, journal, signed result")]
    end
    subgraph TERM["hpc-terminate repository (termination only)"]
        SP["aws-hpc-staging-destroy-pipeline<br/>staging roles only"]
        PP["aws-hpc-production-destroy-pipeline<br/>production roles only"]
        ENG["hpcterm engine<br/>verify, discover, classify, plan, execute, verify"]
    end
    DP -- "writes signed manifest" --> MAN
    DP -- "stage 14 starts" --> SP
    SP --> ENG
    PP --> ENG
    ENG -- "VerifyMac only" --> MAN
    ENG -- "plan, journal, signed result" --> TD
    TD -- "stage 15 verifies" --> DP
    ENG -- "exact IDs, OWNED only" --> ENV["One environment: cluster, FSx, monitoring, network"]
```

| | hpc | hpc-terminate |
|---|---|---|
| Creates infrastructure | yes | **never** (roles deny it, tests enforce it) |
| Deletes infrastructure | **never** (deploy role denies FSx and stack deletion) | yes, OWNED resources only |
| Manifest key | `kms:GenerateMac` | `kms:VerifyMac` only |
| Teardown key | `kms:VerifyMac` | `kms:GenerateMac` |
| Pipelines | `aws-hpc-deploy-pipeline` | `aws-hpc-staging-destroy-pipeline`, `aws-hpc-production-destroy-pipeline` |

The deploy pipeline's stage 14 starts the staging destroy pipeline (with the V2 pipeline variable
`EXPECTED_DEPLOYMENT_ID`) and its stage 15 refuses to continue to production until this repository has
written a signed teardown result showing staging `COMPLETE`. Production is only ever terminated when a
human starts `aws-hpc-production-destroy-pipeline`.

## Manifest contract

Defined in [contracts/manifest-v1.md](contracts/manifest-v1.md), byte-identical in both repositories
(its SHA-256 is pinned by a test in each).

* `manifests/<env>/current.json` points at `manifests/<env>/<uuid>/manifest.json`.
* `manifest.json.sha256` must equal the SHA-256 of the canonical JSON body.
* `manifest.json.sig.json` holds a KMS HMAC over `aws-hpc-parallelcluster|<env>|<uuid>|<sha256>`.
  Only the creation pipeline can generate it; this repository can only verify it.
* The manifest lists every resource by exact ID with its stack, phase and ownership, the FSx file
  system (ID, ARN, security group, subnet, VPC), the cluster (name, stack ARN, head node), network IDs,
  tags, account, region, source commit and cost estimate.

## Ownership verification

Every discovered resource is classified:

| Status | Meaning | Deleted? |
|---|---|---|
| `OWNED` | exact manifest ID **and** matching DeploymentId tag **and** matching account **and** `us-east-1` **and** live member of the exact recorded stack (creation evidence) **and** matching ownership tags **and** not shared | only these |
| `PROTECTED` | shared, protected, control plane, or another deployment's | never |
| `UNKNOWN` | something does not match, or an unexplained dependency (instance/ENI in the VPC, resource with this DeploymentId but not in the manifest) | never, and it **blocks the whole plan** |
| `MISSING` | in the manifest but already gone | nothing to do |

Tags and names alone are never proof. A stack recreated with the same name but a different stack ID,
an FSx file system with another DeploymentId or in another VPC, or a cluster name now backed by a
different CloudFormation stack are all refused.

## Dry run

`scripts/05-generate-dry-run.sh` (pipeline stage `DryRun`) is strictly read-only:

1. load the environment's manifest; 2. verify checksum and signature; 3. verify account and Region;
4. discover the environment's resources; 5. compare the live inventory with the manifest;
6. classify ownership; 7. build the dependency-ordered deletion plan; 8. write the human-readable
report (`reports/<env>/dry-run-report.md`, also in the registry under `teardown/<env>/<uuid>/dry-run/`);
9. stop for an independent human approval.

All AWS calls pass through guarded clients that raise before a non-read call reaches AWS, and the
dry-run CodeBuild role has no destructive permissions. The report states the number of destructive
calls made (always 0) and the tests prove it.

## Separate staging and production approvals

* Two pipelines, two sets of CodeBuild projects, two sets of IAM roles
  ([infrastructure/iam/teardown-roles.yaml](infrastructure/iam/teardown-roles.yaml), deployed once per
  environment). Destructive permissions cover only `stack/hpc-stg-*` or `stack/hpc-prd-*`, resources
  tagged `Environment=<env>`, and an explicit deny on the other environment.
* Each pipeline has its own `Approval` stage. The approval message shows the environment, the plan
  SHA-256 and the deployment UUID.
* The typed confirmation names the deployment UUID, which differs per environment:

```text
DELETE aws-hpc-parallelcluster <deployment-uuid>
```

* Provide it as the approval comment, or start the pipeline with the `CONFIRMATION` variable. If
  neither matches exactly, nothing is deleted.
* Production also requires `EXPECTED_DEPLOYMENT_ID`, which must equal the registry's current
  production deployment.

A staging approval cannot authorise production: different pipeline, roles, manifest prefix, plan
hash and UUID (covered by tests).

## Teardown flows

### Staging

```mermaid
flowchart TD
    A["Start: deploy pipeline stage 14 or operator"] --> B["Load manifests/staging/current.json"]
    B --> C{"SHA-256 and KMS signature valid?"}
    C -- "no" --> X["Stop: nothing deleted"]
    C -- "yes" --> D{"Account, region, environment and UUID match?"}
    D -- "no" --> X
    D -- "yes" --> E["Read-only discovery and ownership classification"]
    E --> F{"Every target OWNED, no UNKNOWN dependency?"}
    F -- "no" --> X
    F -- "yes" --> G["Dry-run report and plan SHA-256"]
    G --> H{"Staging approval with typed DELETE aws-hpc-parallelcluster uuid"}
    H -- "rejected or wrong text" --> X
    H -- "approved" --> I{"Fresh re-plan identical to approved plan?"}
    I -- "no, drift" --> X
    I -- "yes" --> J["Stop compute fleet, delete exact cluster, wait"]
    J --> K{"No instances left, FSx still OWNED?"}
    K -- "no" --> X
    K -- "yes" --> L["Delete exact FSx file system, wait"]
    L --> M["Delete fsx, monitoring, network stacks in order"]
    M --> N["Verify nothing owned remains; signed teardown result"]
```

### Production

```mermaid
flowchart TD
    A["Operator starts aws-hpc-production-destroy-pipeline<br/>EXPECTED_DEPLOYMENT_ID required"] --> B["Load manifests/production/current.json"]
    B --> C{"Signature valid and pointer UUID equals EXPECTED_DEPLOYMENT_ID?"}
    C -- "no" --> X["Stop: production untouched"]
    C -- "yes" --> D["Read-only discovery, classification, dry-run report"]
    D --> E{"Plan READY?"}
    E -- "BLOCKED" --> X
    E -- "READY" --> F{"Production approval with typed DELETE aws-hpc-parallelcluster uuid"}
    F -- "rejected" --> X
    F -- "approved" --> G{"Re-plan identical and ownership re-proven before each phase?"}
    G -- "no" --> X
    G -- "yes" --> H["Cluster, then FSx, then fsx, monitoring and network stacks"]
    H --> I["Verify and sign teardown result; residual-cost report"]
```

## ParallelCluster termination

1. Stop new work: `pcluster update-compute-fleet --status STOP_REQUESTED`, wait for `STOPPED`.
2. Confirm `pcluster describe-cluster` reports the CloudFormation stack ARN recorded in the manifest.
3. `pcluster delete-cluster` (the supported mechanism) and wait until the cluster no longer exists.

## FSx deletion

The file system was created by its own CloudFormation stack with `DeletionPolicy: Retain`, so deleting
the cluster never deletes it. This repository deletes it only when:

* the cluster stack no longer exists and no instance remains in the deployment VPC (nothing can still
  mount `/fsx`);
* ownership is re-proven immediately before the call: exact ID and ARN, account, region, VPC, subnet,
  DeploymentId and ownership tags, and membership of the recorded fsx stack;
* the plan approved by a human is still the plan computed from fresh discovery.

Then `fsx:DeleteFileSystem` is called for that one ID and the script waits until it is gone. If FSx
deletion fails, execution stops and no networking is deleted. The fsx stack (FSx security group and
Lustre rules) is deleted afterwards.

## Dependency-aware cleanup

| Order | Phase | Action |
|---|---|---|
| 1 | quiesce | stop the compute fleet |
| 2 | cluster | `pcluster delete-cluster` for the exact cluster |
| 3 | fsx-filesystem | delete the exact FSx file system |
| 4 | fsx-stack | delete the exact fsx stack (FSx security group, Lustre rules) |
| 5 | monitoring-stack | delete the exact monitoring stack (budget alert, alarm) |
| 6 | network-stack | delete the exact network stack (VPC, subnets, NAT, EIP, routes, endpoint, client SG) |

Stacks are deleted by exact stack ID after turning off their termination protection. CloudFormation
removes only resources it created, in dependency order. Never deleted: shared IAM roles, AWS
service-linked roles, shared networking, existing S3 buckets, the manifest registry, evidence and audit
records, CodePipeline and CodeBuild resources, GitHub repositories, and resources of any other deployment.

## Running it

### One-time setup (administrator)

After the hpc repository's control plane exists:

```bash
scripts/00-bootstrap-destroy-pipelines.sh
```

### Through the pipelines

```bash
# Staging (normally started by aws-hpc-deploy-pipeline stage 14)
aws codepipeline start-pipeline-execution --name aws-hpc-staging-destroy-pipeline --region us-east-1

# Production: always started by a human, always names the deployment
aws codepipeline start-pipeline-execution --name aws-hpc-production-destroy-pipeline --region us-east-1 \
  --variables name=EXPECTED_DEPLOYMENT_ID,value=<production-uuid>
```

Read the dry-run report, then approve in the console with the comment
`DELETE aws-hpc-parallelcluster <uuid>`.

### By hand (same steps)

```bash
pip install -r requirements-pipeline.txt
export REGISTRY_BUCKET=aws-hpc-pc-registry-<account>-us-east-1
export MANIFEST_SIGNING_KEY_ARN=<ManifestSigningKeyArn> TEARDOWN_SIGNING_KEY_ARN=<TeardownSigningKeyArn>
scripts/01-prerequisites.sh staging
scripts/02-load-deployment-manifest.sh staging
scripts/03-discover-resources.sh staging
scripts/04-verify-ownership.sh staging
scripts/05-generate-dry-run.sh staging            # prints PLAN_SHA256
export PLAN_SHA256=<from the dry run> CONFIRMATION="DELETE aws-hpc-parallelcluster <uuid>"
scripts/06-validate-deletion-plan.sh staging
scripts/07-terminate-parallelcluster.sh staging
scripts/08-delete-owned-fsx.sh staging
scripts/09-delete-owned-networking.sh staging
scripts/10-verify-termination.sh staging
scripts/11-generate-teardown-report.sh staging
```

## Testing

```bash
bash tests/run-static-checks.sh
python -m pytest -q tests
```

All destructive AWS calls are mocked: a stateful fake AWS world ([tests/fakeaws.py](tests/fakeaws.py))
for end-to-end scenarios, and moto for the real boto3 code path. Credentials are forced to inert values
for every test.

| Scenario | Test |
|---|---|
| Correct staging deletion, in dependency order | `test_correct_staging_deletion_in_dependency_order` |
| Correct production deletion, staging untouched | `test_correct_production_deletion_leaves_staging_untouched` |
| Wrong deployment UUID | `test_wrong_deployment_uuid_stops_before_discovery`, `test_wrong_confirmation_uuid_stops` |
| Wrong AWS account | `test_wrong_aws_account_stops` |
| Wrong AWS Region | `test_wrong_region_refused` |
| Missing FSx manifest entry | `test_missing_fsx_manifest_entry_stops` |
| Existing resources with similar names | `test_resources_with_similar_names_are_never_deleted` |
| Shared resource protection | `test_shared_resource_is_protected_and_blocks_plan` |
| Unknown resource protection | `test_unknown_instance_in_vpc_blocks_everything`, `test_unknown_network_interface_blocks` |
| FSx ownership mismatch | `test_fsx_ownership_mismatch_blocks`, `test_fsx_in_different_vpc_blocks` |
| Deletion plan modified after approval | `test_plan_modified_after_approval_stops` |
| Ownership drift between dry run and execution | `test_ownership_drift_between_dry_run_and_execution_stops`, `test_drift_during_execution_stops_before_next_phase` |
| Partial deployment | `test_partial_deployment_without_cluster` |
| Already terminated resources | `test_already_terminated_resources_are_missing_not_errors` |
| Repeated termination | `test_repeated_termination_makes_no_destructive_calls` |
| Interrupted termination | `test_interrupted_termination_requires_new_dry_run_and_resumes_safely` |
| FSx deletion failure | `test_fsx_deletion_failure_stops_before_networking` |
| Dry run makes zero destructive calls | `tests/dry-run/test_dry_run_is_read_only.py` |
| Staging approval cannot authorise production | `test_staging_approval_cannot_authorize_production` |
| Tampered or forged manifest | `test_tampered_manifest_rejected`, `test_forged_manifest_with_recomputed_checksum_rejected` |

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs ShellCheck, yamllint, cfn-lint, the
pipeline generator check, Mermaid parsing, all tests, the secret scan and `pip-audit`, with no AWS
access. Actions are pinned to commit SHAs.

## Recovery

* **Safety stop before any deletion:** read the dry-run report and the log line starting
  `SAFETY STOP`, fix the cause (for example remove a stray instance from the VPC, or correct the
  `EXPECTED_DEPLOYMENT_ID`), and run the pipeline again from the start.
* **Interrupted or failed mid-way:** the journal at `teardown/<env>/<uuid>/journal.json` shows which
  phases completed. Run the pipeline again: the new dry run plans only what remains and needs a new
  approval. Completed phases show as `skip`.
* **`DELETE_FAILED` stack or FSx `FAILED`:** look at the CloudFormation events or the FSx console for
  the cause, resolve it, then re-run. Nothing outside the manifest is ever force-deleted.

## Residual-cost checks

`scripts/10-verify-termination.sh` confirms every manifest resource is gone and that nothing is still
tagged with the DeploymentId. `scripts/11-generate-teardown-report.sh` writes `teardown-report.md`,
`teardown-cost-verification.md` (cost while running, residual cost now, saving; FSx left behind would
cost about $168 per month for 1,200 GiB at the 2026-12-29 us-east-1 rate) and the signed
`teardown-result.json` that the deploy pipeline checks before production. The control plane (about
$4.75 per month) is intentionally kept.

## Repository layout

```text
hpc-terminate/
├── architecture/              Mermaid sources and termination design decisions
├── config/                    termination, staging and production configuration
├── contracts/manifest-v1.md   manifest contract shared with hpc
├── hpcterm/                   engine: manifest, guarded AWS clients, discovery, ownership, plan, ops, reports
├── infrastructure/
│   ├── iam/teardown-roles.yaml
│   └── codepipeline/          staging and production destroy pipelines, teardown-buildspec.yml
├── scripts/                   00 bootstrap, 01-11 teardown steps, generator
├── tests/                     unit, ownership, security, dry-run, destructive-operation-mocks, integration
├── reports/                   generated at run time, ignored by Git
└── .github/workflows/ci.yml
```

## License

[MIT](LICENSE)
