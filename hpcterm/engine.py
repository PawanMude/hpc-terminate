"""Dry run, plan validation, phased execution and verification.

    dry_run()        read-only: verify manifest -> context -> discover -> classify -> plan
    validate()       approved plan hash + exact typed confirmation + fresh re-plan must match
    execute(phases)  for each phase: fresh ownership re-check, arm phase, act on exact IDs, journal
    verify()         read-only: nothing owned remains, residual-cost check
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

from . import manifest as manifest_mod
from . import ownership, plan as plan_mod
from .awsapi import GuardedClients
from .common import MISSING, OWNED, PHASES, SafetyStop, canonical_json, confirmation_phrase, get_logger, utc_now
from .discovery import Discovery
from .ops import Ops, PclusterRunner

log = get_logger("hpcterm.engine")


class Engine:
    def __init__(self, env: str, cfg: Dict[str, Any], clients: GuardedClients, registry_bucket: str,
                 manifest_verifier, expected_deployment_id: Optional[str] = None,
                 pcluster: Optional[PclusterRunner] = None, sleep: Callable[[float], None] = None, poll_seconds: int = 30):
        self.env, self.cfg, self.c, self.bucket = env, cfg, clients, registry_bucket
        self.verifier = manifest_verifier
        # Pipeline-variable placeholders ("any", "none", "required") mean "not supplied".
        self.expected = expected_deployment_id if expected_deployment_id not in (None, "", "any", "none", "required") else None
        if cfg["env"].get("require_expected_deployment_id") and not self.expected:
            raise SafetyStop(f"{env} termination requires EXPECTED_DEPLOYMENT_ID (the exact production deployment UUID)")
        self.pc = pcluster or PclusterRunner(clients)
        kwargs = {"poll_seconds": poll_seconds}
        if sleep:
            kwargs["sleep"] = sleep
        self.ops = Ops(clients, self.pc, cfg["timeouts_seconds"], **kwargs)
        self.journal: Dict[str, Any] = {"phases": {}}

    # ------------------------------------------------------------------ shared steps
    def load(self) -> Dict[str, Any]:
        loaded = manifest_mod.load_from_registry(self.c["s3"], self.bucket, self.env, self.verifier, self.expected)
        account = self.c["sts"].get_caller_identity()["Account"]
        manifest_mod.verify_context(loaded["manifest"], self.env, account, self.c.region, self.expected)
        return loaded

    def assess(self, loaded: Dict[str, Any]) -> Dict[str, Any]:
        m = loaded["manifest"]
        inventory = Discovery(self.c, m, self.cfg).run()
        classification = ownership.Classifier(m, inventory, self.cfg).run()
        plan = plan_mod.build(m, loaded["sha256"], classification)
        return {"manifest": m, "inventory": inventory, "classification": classification, "plan": plan}

    def _put(self, key: str, body: bytes, content_type: str = "application/json") -> None:
        self.c["s3"].put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def _teardown_key(self, deployment_id: str, name: str) -> str:
        return f"{self.cfg['env']['teardown_prefix']}{deployment_id}/{name}"

    # ------------------------------------------------------------------ dry run
    def dry_run(self) -> Dict[str, Any]:
        if self.c.mode != GuardedClients.READ_ONLY:
            raise SafetyStop("dry run must use read-only clients")
        loaded = self.load()
        result = self.assess(loaded)
        dep = result["manifest"]["deployment_id"]
        plan = result["plan"]
        self._put(self._teardown_key(dep, "dry-run/plan.json"), json.dumps(plan, indent=2, sort_keys=True).encode())
        self._put(self._teardown_key(dep, "dry-run/plan.json.sha256"), plan["plan_sha256"].encode(), "text/plain")
        log.info("dry run complete: status=%s plan_sha256=%s destructive_calls=%d", plan["status"], plan["plan_sha256"],
                 len(self.c.destructive_calls()))
        return result

    # ------------------------------------------------------------------ approval
    def resolve_confirmation(self, variable_value: Optional[str], pipeline_execution_id: Optional[str]) -> Dict[str, str]:
        """Typed confirmation from the CONFIRMATION pipeline variable, or from the approval comment of
        THIS pipeline execution's ManualApproval action. Fails closed when neither is present."""
        if variable_value and variable_value.strip() and variable_value.strip().lower() != "none":
            return {"source": "pipeline variable CONFIRMATION", "value": variable_value.strip(), "approver": "n/a"}
        if not pipeline_execution_id:
            raise SafetyStop("no typed confirmation supplied")
        state = self.c["codepipeline"].get_pipeline_state(name=self.cfg["env"]["pipeline_name"])
        if state.get("pipelineName") != self.cfg["env"]["pipeline_name"]:
            raise SafetyStop("approval read from an unexpected pipeline")
        for stage in state.get("stageStates", []):
            if stage.get("stageName") != "Approval":
                continue
            if (stage.get("latestExecution") or {}).get("pipelineExecutionId") != pipeline_execution_id:
                raise SafetyStop("the approval on record belongs to another pipeline execution")
            for action in stage.get("actionStates", []):
                ex = action.get("latestExecution") or {}
                if action.get("actionName") == "ManualApproval" and ex.get("status") == "Succeeded":
                    return {"source": "approval comment", "value": (ex.get("summary") or "").strip(),
                            "approver": ex.get("lastUpdatedBy", "unknown")}
        raise SafetyStop("no approved ManualApproval found for this execution")

    def validate(self, approved_plan_sha256: str, confirmation: Dict[str, str]) -> Dict[str, Any]:
        loaded = self.load()
        result = self.assess(loaded)
        plan = result["plan"]
        dep = result["manifest"]["deployment_id"]
        expected_phrase = confirmation_phrase(dep)
        if confirmation.get("value") != expected_phrase:
            raise SafetyStop(f"typed confirmation does not match. Required exactly: {expected_phrase}")
        if not approved_plan_sha256 or plan["plan_sha256"] != approved_plan_sha256:
            raise SafetyStop("deletion plan changed since it was approved (modified plan or ownership drift); "
                             "run a new dry run and approval")
        if plan["status"] == "BLOCKED":
            raise SafetyStop("plan is BLOCKED: " + "; ".join(plan["blockers"]))
        self.journal = {"deployment_id": dep, "environment": self.env, "approved_plan_sha256": approved_plan_sha256,
                        "confirmation_source": confirmation.get("source"), "approver": confirmation.get("approver"),
                        "validated_at": utc_now(), "phases": {}}
        self._save_journal(dep)
        return result

    # ------------------------------------------------------------------ execution
    def _save_journal(self, dep: str) -> None:
        self._put(self._teardown_key(dep, "journal.json"), json.dumps(self.journal, indent=2, sort_keys=True).encode())

    def _fresh(self) -> Dict[str, Any]:
        return self.assess(self.load())

    def execute(self, phases: Optional[List[str]] = None) -> Dict[str, Any]:
        if self.c.mode != GuardedClients.EXECUTE:
            raise SafetyStop("execution requires EXECUTE-mode clients")
        if not self.journal.get("approved_plan_sha256"):
            raise SafetyStop("execute() called without a validated, approved plan")
        phases = phases or PHASES
        dep = self.journal["deployment_id"]
        for phase in PHASES:
            if phase not in phases:
                continue
            fresh = self._fresh()   # re-verify manifest, account, region and ownership before EVERY phase
            m, cls = fresh["manifest"], fresh["classification"]
            if m["deployment_id"] != dep:
                raise SafetyStop("manifest deployment changed during execution")
            if cls["blockers"]:
                raise SafetyStop(f"ownership changed before phase {phase}: " + "; ".join(cls["blockers"]))
            step = next(p for p in fresh["plan"]["phases"] if p["phase"] == phase)
            if step["action"] == "skip":
                self.journal["phases"][phase] = {"result": "skipped (nothing owned remains)", "at": utc_now()}
                self._save_journal(dep)
                continue
            if step["action"] != "execute":
                raise SafetyStop(f"phase {phase} is {step['action']}")
            self.journal["phases"][phase] = {"result": "started", "at": utc_now()}
            self._save_journal(dep)
            self.c.armed_phase = phase
            try:
                self._run_phase(phase, m, cls, fresh["inventory"])
            except Exception as exc:
                self.journal["phases"][phase] = {"result": f"FAILED: {exc}", "at": utc_now()}
                self._save_journal(dep)
                raise
            finally:
                self.c.armed_phase = None
            self.journal["phases"][phase] = {"result": "completed", "at": utc_now()}
            self._save_journal(dep)
        return self.journal

    def _run_phase(self, phase: str, m: Dict[str, Any], cls: Dict[str, Any], inv: Dict[str, Any]) -> None:
        stacks = cls["stacks"]
        if phase == "quiesce":
            self.ops.stop_compute_fleet(m["cluster"]["name"])
        elif phase == "cluster":
            if stacks["cluster"]["status"] != OWNED:
                raise SafetyStop("cluster is no longer proven OWNED")
            self.ops.delete_cluster(m["cluster"]["name"], m["cluster"]["stack_id"])
        elif phase == "fsx-filesystem":
            if inv["stacks"].get("cluster", {}).get("exists"):
                raise SafetyStop("cluster stack still exists; FSx may still be mounted")
            if inv.get("vpc_instances"):
                raise SafetyStop(f"instances still running in the VPC: {[i['id'] for i in inv['vpc_instances']]}")
            fs_item = next(i for i in cls["items"] if i["type"] == "AWS::FSx::FileSystem")
            if fs_item["status"] != OWNED or fs_item["id"] != m["fsx"]["file_system_id"]:
                raise SafetyStop("FSx ownership could not be re-proven immediately before deletion")
            self.ops.delete_filesystem(m["fsx"]["file_system_id"])
        else:
            key = phase.replace("-stack", "")
            st = stacks.get(key)
            if not st or st["status"] != OWNED or st["stack_id"] != m["stacks"][key]["stack_id"]:
                raise SafetyStop(f"{key} stack is no longer proven OWNED")
            if key == "fsx" and inv["fsx"].get("exists"):
                raise SafetyStop("FSx file system still exists; refusing to delete its security group stack")
            if key == "network" and (inv.get("vpc_instances") or any(
                    e["type"] != "nat_gateway" for e in inv.get("vpc_enis", []))):
                raise SafetyStop("network interfaces or instances other than the NAT Gateway remain in the VPC")
            self.ops.delete_stack(m["stacks"][key]["stack_id"])

    # ------------------------------------------------------------------ verification
    def verify(self) -> Dict[str, Any]:
        loaded = self.load()
        fresh = self.assess(loaded)
        m, cls, inv = fresh["manifest"], fresh["classification"], fresh["inventory"]
        remaining = [{"id": i["id"], "type": i["type"], "status": i["status"]} for i in cls["items"] if i["status"] != MISSING]
        remaining += [{"id": s["stack_id"], "type": "AWS::CloudFormation::Stack", "status": s["status"]}
                      for s in cls["stacks"].values() if s["status"] != MISSING]
        residual_tagged = [t["arn"] for t in inv.get("tagged", []) if t["tags"].get("DeploymentId") == m["deployment_id"]]
        result = {
            "project": m["project"], "environment": m["environment"], "deployment_id": m["deployment_id"],
            "aws_account_id": m["aws_account_id"], "aws_region": m["aws_region"], "manifest_sha256": loaded["sha256"],
            "verified_at": utc_now(), "verification": "COMPLETE" if not remaining and not residual_tagged else "INCOMPLETE",
            "remaining_owned_resources": remaining, "residual_tagged_resources": residual_tagged,
            "journal": self.journal.get("phases", {}),
            "estimated_cost_avoided_hourly_usd": m.get("cost_estimate", {}).get("hourly_usd"),
        }
        return {"result": result, "manifest": m, "classification": cls, "inventory": inv}

    def sign_and_store_result(self, result: Dict[str, Any], signer) -> Dict[str, str]:
        body = canonical_json(result)
        from .common import sha256_hex  # pylint: disable=import-outside-toplevel
        digest = sha256_hex(body)
        message = f"{result['project']}|teardown|{result['environment']}|{result['deployment_id']}|{digest}".encode()
        import base64  # pylint: disable=import-outside-toplevel
        sig = {"algorithm": "HMAC_SHA_256", "key_id": signer.key_id, "message": message.decode(),
               "mac_b64": base64.b64encode(signer.generate_mac(message)).decode(), "signed_at": utc_now()}
        key = self._teardown_key(result["deployment_id"], "teardown-result.json")
        self._put(key, body)
        self._put(key + ".sig.json", json.dumps(sig, indent=2).encode())
        return {"result_key": key, "sha256": digest}
