"""Deletion plan: dependency-ordered, built only from OWNED targets, hashed for approval binding.

The plan hash covers everything that decides WHAT gets deleted (deployment, account, region,
manifest checksum, every target and its classification, blockers) and nothing volatile
(timestamps, instance states). If anything relevant changes between the dry run and execution,
the hash changes and execution stops.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .common import MISSING, OWNED, PHASES, PROJECT, canonical_json, confirmation_phrase, sha256_hex, utc_now

PHASE_ACTIONS = {
    "quiesce": "Stop new Slurm work and stop the compute fleet (pcluster update-compute-fleet STOP_REQUESTED); capture final sacct/logs",
    "cluster": "Delete the exact ParallelCluster cluster with pcluster delete-cluster and wait for completion",
    "fsx-filesystem": "Verify no cluster nodes remain, re-verify ownership, delete the exact FSx file system, wait",
    "fsx-stack": "Delete the exact fsx CloudFormation stack (FSx security group and Lustre rules)",
    "monitoring-stack": "Delete the exact monitoring CloudFormation stack (budget alert, FSx alarm)",
    "network-stack": "Delete the exact network CloudFormation stack (VPC, subnets, NAT, EIP, routes, endpoint, client SG)",
}


def build(manifest: Dict[str, Any], manifest_sha256: str, classification: Dict[str, Any]) -> Dict[str, Any]:
    stacks = classification["stacks"]
    items = classification["items"]
    phases: List[Dict[str, Any]] = []

    def targets(phase: str) -> List[Dict[str, str]]:
        return sorted(({"id": i["id"], "type": i["type"], "status": i["status"]}
                       for i in items if i["phase"] == phase), key=lambda t: (t["type"], t["id"]))

    cluster_owned = stacks.get("cluster", {}).get("status") == OWNED
    for phase in PHASES:
        if phase == "quiesce":
            primary = {"id": manifest.get("cluster", {}).get("name"), "status": stacks.get("cluster", {}).get("status", MISSING)}
            ts = [{"id": primary["id"] or "-", "type": "AWS::ParallelCluster::Cluster", "status": primary["status"]}]
        elif phase == "cluster":
            # Only the cluster itself is hashed; its nodes and volumes are removed by ParallelCluster
            # and may legitimately scale up or down between the dry run and execution.
            ts = [t for t in targets("cluster") if t["type"] == "AWS::ParallelCluster::Cluster"]
        elif phase == "fsx-filesystem":
            ts = targets("fsx-filesystem")
        else:
            key = phase.replace("-stack", "")
            st = stacks.get(key, {"status": MISSING, "stack_id": None})
            ts = [{"id": st.get("stack_id") or "-", "type": "AWS::CloudFormation::Stack", "status": st["status"]}] + targets(phase)
        primary_status = ts[0]["status"] if ts else MISSING
        if phase in ("quiesce", "cluster"):
            primary_status = stacks.get("cluster", {}).get("status", MISSING) if manifest.get("cluster") else MISSING
        action = "execute" if primary_status == OWNED else ("skip" if primary_status == MISSING else "blocked")
        if phase == "quiesce" and not cluster_owned:
            action = "skip"
        phases.append({"phase": phase, "action": action, "description": PHASE_ACTIONS[phase], "targets": ts})

    blockers = list(classification["blockers"])
    for p in phases:
        if p["action"] == "blocked":
            blockers.append(f"phase {p['phase']} primary target is not OWNED")
    to_delete = [p for p in phases if p["action"] == "execute"]
    status = "BLOCKED" if blockers else ("NOTHING_TO_DELETE" if not to_delete else "READY")
    core = {
        "plan_version": 1,
        "project": PROJECT,
        "environment": manifest["environment"],
        "deployment_id": manifest["deployment_id"],
        "aws_account_id": manifest["aws_account_id"],
        "aws_region": manifest["aws_region"],
        "manifest_sha256": manifest_sha256,
        "status": status,
        "phases": phases,
        "blockers": sorted(blockers),
        "confirmation_required": confirmation_phrase(manifest["deployment_id"]),
    }
    digest = sha256_hex(canonical_json(core))
    nodes = [{"id": i["id"], "type": i["type"], "status": i["status"]} for i in items
             if i["phase"] == "cluster" and i["type"] != "AWS::ParallelCluster::Cluster"]
    nodes += [{"id": e["id"], "type": e["type"], "status": e["status"]} for e in classification.get("extras", [])
              if e.get("informational")]
    protected = [{"id": e["id"], "type": e["type"], "reasons": e["reasons"]} for e in classification.get("extras", [])
                 if e["status"] == "PROTECTED"]
    return {**core, "plan_sha256": digest, "generated_at": utc_now(),
            "informational": {"cluster_nodes_removed_by_parallelcluster": nodes, "preserved_lookalikes": protected}}


def plan_hash(plan: Dict[str, Any]) -> str:
    core = {k: v for k, v in plan.items() if k not in ("plan_sha256", "generated_at", "informational")}
    return sha256_hex(canonical_json(core))
