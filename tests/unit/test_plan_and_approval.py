import pytest

from fakeaws import DEPS, World, build_deployment
from harness import dry_run, engine
from hpcterm import config, plan as plan_mod
from hpcterm.awsapi import GuardedClients
from hpcterm.common import PHASES, SafetyStop, confirmation_phrase


def test_plan_hash_is_stable_and_ignores_timestamps():
    w = World()
    build_deployment(w, "staging")
    _, a = dry_run(w, "staging")
    _, b = dry_run(w, "staging")
    assert a["plan"]["plan_sha256"] == b["plan"]["plan_sha256"]
    assert plan_mod.plan_hash(a["plan"]) == a["plan"]["plan_sha256"]


def test_plan_phases_follow_dependency_order():
    w = World()
    build_deployment(w, "staging")
    _, r = dry_run(w, "staging")
    assert [p["phase"] for p in r["plan"]["phases"]] == PHASES
    assert r["plan"]["confirmation_required"] == confirmation_phrase(DEPS["staging"])


def test_scaling_compute_nodes_does_not_change_the_plan_hash():
    w = World()
    m = build_deployment(w, "staging")
    _, before = dry_run(w, "staging")
    w.ec2["i-0compute000000001"] = {"type": "AWS::EC2::Instance", "vpc": m["network"]["vpc_id"], "state": "running",
                                    "tags": {"DeploymentId": m["deployment_id"], "parallelcluster:cluster-name": m["cluster"]["name"]}}
    _, after = dry_run(w, "staging")
    assert after["plan"]["plan_sha256"] == before["plan"]["plan_sha256"]
    assert after["plan"]["status"] == "READY"


def _state(execution_id, summary, status="Succeeded", name="aws-hpc-staging-destroy-pipeline"):
    return {"pipelineName": name, "stageStates": [
        {"stageName": "Approval", "latestExecution": {"pipelineExecutionId": execution_id, "status": status},
         "actionStates": [{"actionName": "ManualApproval",
                           "latestExecution": {"status": status, "summary": summary, "lastUpdatedBy": "arn:aws:iam::111122223333:user/reviewer"}}]}]}


def test_confirmation_from_variable_takes_precedence():
    w = World()
    build_deployment(w, "staging")
    eng = engine(w, "staging")
    c = eng.resolve_confirmation("DELETE aws-hpc-parallelcluster x", None)
    assert c["source"] == "pipeline variable CONFIRMATION"


def test_placeholder_variable_falls_back_to_approval_comment():
    w = World()
    build_deployment(w, "staging")
    w.pipeline_state = _state("0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d", confirmation_phrase(DEPS["staging"]))
    c = engine(w, "staging").resolve_confirmation("none", "0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d")
    assert c["source"] == "approval comment" and c["value"] == confirmation_phrase(DEPS["staging"])
    assert c["approver"].endswith("user/reviewer")


def test_approval_from_another_execution_is_rejected():
    w = World()
    build_deployment(w, "staging")
    w.pipeline_state = _state("11111111-1111-4111-8111-111111111111", confirmation_phrase(DEPS["staging"]))
    with pytest.raises(SafetyStop, match="another pipeline execution"):
        engine(w, "staging").resolve_confirmation("", "22222222-2222-4222-8222-222222222222")


def test_no_confirmation_fails_closed():
    w = World()
    build_deployment(w, "staging")
    with pytest.raises(SafetyStop):
        engine(w, "staging").resolve_confirmation("", None)
    w.pipeline_state = {"pipelineName": "aws-hpc-staging-destroy-pipeline", "stageStates": []}
    with pytest.raises(SafetyStop):
        engine(w, "staging").resolve_confirmation("", "0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d")


def test_config_enforces_environment_separation(tmp_path):
    for env in ("staging", "production"):
        cfg = config.load(env)
        assert cfg["env"]["pipeline_name"] == f"aws-hpc-{env}-destroy-pipeline"
        assert cfg["env"]["manifest_prefix"] == f"manifests/{env}/"
    assert config.load("production")["env"]["require_expected_deployment_id"] is True
