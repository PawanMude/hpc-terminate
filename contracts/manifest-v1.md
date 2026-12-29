# Deployment manifest contract v1 (shared with hpc-terminate)

This file is byte-identical in both repositories. Its SHA-256 is pinned in each repository's
tests, so a change here must be made in both repositories at once.

## Location (protected registry bucket)

| Object | Key |
|---|---|
| Manifest | `manifests/<environment>/<deployment_id>/manifest.json` |
| Checksum | `manifests/<environment>/<deployment_id>/manifest.json.sha256` |
| Signature | `manifests/<environment>/<deployment_id>/manifest.json.sig.json` |
| Current pointer | `manifests/<environment>/current.json` |
| Teardown result | `teardown/<environment>/<deployment_id>/teardown-result.json` (+ `.sig.json`) |

## Integrity

* Body: canonical JSON (`sort_keys`, separators `,` and `:`, ASCII).
* Checksum: lowercase hex SHA-256 of the body.
* Signature: KMS `GenerateMac`, `HMAC_SHA_256`, over the ASCII message
  `aws-hpc-parallelcluster|<environment>|<deployment_id>|<sha256>`, stored as
  `{"algorithm", "key_id", "message", "mac_b64", "signed_at"}`.
* Teardown results are signed with a different key over
  `aws-hpc-parallelcluster|teardown|<environment>|<deployment_id>|<sha256>`.

## Required fields

`schema_version` ("1.0"), `project` ("aws-hpc-parallelcluster"), `environment` (staging|production),
`deployment_id` (UUIDv4), `aws_account_id`, `aws_region` ("us-east-1"), `source`
(`repository`, `commit_sha`), `created_at`, `tags` (six ownership tags), `stacks`
(`network`, `fsx`, `monitoring`: `stack_name`, `stack_id`, `outputs`), `network`, `fsx`
(`file_system_id`, `arn`, `security_group_id`, `subnet_ids`, `vpc_id`, `deployment_type`,
`storage_capacity_gib`), `cluster` (`name`, `stack_id`, `head_node_instance_id`, ...),
`resources[]`, `phase_dependencies`, `protected_resources[]`, `cost_estimate`.

Each `resources[]` entry: `type`, `id` (exact physical ID), `logical_id`, `stack`, `stack_id`,
`created_at`, `ownership` ("OWNED"), `deletion_eligible` (bool), `deletion_phase`.

Deletion phases, in order: `quiesce`, `cluster`, `fsx-filesystem`, `fsx-stack`,
`monitoring-stack`, `network-stack`. Exactly one `AWS::FSx::FileSystem` entry, whose `id` equals
`fsx.file_system_id`, in phase `fsx-filesystem`.
