"""End-to-end termination scenarios against the fake AWS world. All destructive calls are mocked."""
import copy
import json

import pytest

from fakeaws import ACCOUNT, DEPS, World, build_deployment, store_manifest, tags
from harness import confirm, dry_run, engine, full_teardown
from hpcterm.awsapi import DestructiveCallBlocked, GuardedClients
from hpcterm.common import SafetyStop, confirmation_phrase


def world_with(*envs, **kw):
    w = World()
    ms = {e: build_deployment(w, e, **kw) for e in envs}
    return w, ms


def owned_ids(m):
    return {r["id"] for r in m["resources"]}


# ---------------------------------------------------------------- happy paths
def test_correct_staging_deletion_in_dependency_order():
    w, ms = world_with("staging")
    ex, plan, journal = full_teardown(w, "staging")
    assert plan["status"] == "READY"
    order = [op.split(":")[0] for op in w.destructive]
    assert order == ["pcluster-update-compute-fleet", "pcluster-delete-cluster", "delete_file_system",
                     "update_termination_protection", "delete_stack",      # fsx stack
                     "update_termination_protection", "delete_stack",      # monitoring stack
                     "update_termination_protection", "delete_stack"]      # network stack
    assert all(v["result"] == "completed" for v in journal["phases"].values())
    assert ex.verify()["result"]["verification"] == "COMPLETE"


def test_correct_production_deletion_leaves_staging_untouched():
    w, ms = world_with("staging", "production")
    staging_ids = owned_ids(ms["staging"])
    ex, plan, _ = full_teardown(w, "production")
    assert plan["environment"] == "production"
    touched = " ".join(w.destructive)
    assert not any(i in touched for i in staging_ids if len(i) > 12)
    assert ms["staging"]["fsx"]["file_system_id"] in w.fsx
    assert ex.verify()["result"]["verification"] == "COMPLETE"
    # staging is still fully intact and still proven OWNED by its own manifest
    _, stg = dry_run(w, "staging")
    assert stg["plan"]["status"] == "READY"


def test_fsx_deleted_only_after_cluster_is_gone():
    w, _ = world_with("staging")
    full_teardown(w, "staging")
    ops = [o.split(":")[0] for o in w.destructive]
    assert ops.index("pcluster-delete-cluster") < ops.index("delete_file_system")


def test_only_exact_manifest_ids_are_deleted():
    w, ms = world_with("staging")
    m = ms["staging"]
    full_teardown(w, "staging")
    expected = {f"delete_file_system:{m['fsx']['file_system_id']}"} | {f"delete_stack:{m['stacks'][k]['stack_id']}" for k in ("fsx", "monitoring", "network")}
    deletes = {o for o in w.destructive if o.startswith(("delete_file_system", "delete_stack"))}
    assert deletes == expected


# ---------------------------------------------------------------- identity / context failures
def test_wrong_deployment_uuid_stops_before_discovery():
    w, _ = world_with("staging")
    with pytest.raises(SafetyStop, match="expected deployment"):
        dry_run(w, "staging", expected="2b2b2b2b-1111-4222-8333-444455556666")
    assert w.destructive == []


def test_wrong_confirmation_uuid_stops():
    w, ms = world_with("staging")
    _, result = dry_run(w, "staging")
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    bad = {"source": "test", "value": confirmation_phrase("2b2b2b2b-1111-4222-8333-444455556666")}
    with pytest.raises(SafetyStop, match="confirmation"):
        ex.validate(result["plan"]["plan_sha256"], bad)
    assert w.destructive == []


@pytest.mark.parametrize("value", ["", "delete aws-hpc-parallelcluster", "DELETE aws-hpc-parallelcluster",
                                   "yes", "DELETE aws-hpc-parallelcluster  1a2b3c4d-1111-4222-8333-444455556666"])
def test_confirmation_must_match_exactly(value):
    w, _ = world_with("staging")
    _, result = dry_run(w, "staging")
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop):
        ex.validate(result["plan"]["plan_sha256"], {"source": "test", "value": value})
    assert w.destructive == []


def test_wrong_aws_account_stops():
    w, _ = world_with("staging")
    w.account = "999988887777"
    with pytest.raises(SafetyStop, match="account"):
        dry_run(w, "staging")


def test_wrong_region_refused():
    from fakeaws import factory
    w, _ = world_with("staging")
    with pytest.raises(SafetyStop, match="region"):
        GuardedClients(factory(w), region="us-west-2")
    m = json.loads(w.objects[f"manifests/staging/{DEPS['staging']}/manifest.json"])
    m["aws_region"] = "us-west-2"
    m["fsx"]["arn"] = m["fsx"]["arn"].replace("us-east-1", "us-west-2")
    store_manifest(w, m)
    with pytest.raises(SafetyStop, match="region"):
        dry_run(w, "staging")


def test_missing_fsx_manifest_entry_stops():
    w, ms = world_with("staging")
    m = copy.deepcopy(ms["staging"])
    m["resources"] = [r for r in m["resources"] if r["type"] != "AWS::FSx::FileSystem"]
    store_manifest(w, m)
    with pytest.raises(SafetyStop, match="exactly one FSx"):
        dry_run(w, "staging")


def test_tampered_manifest_rejected():
    w, ms = world_with("staging")
    key = f"manifests/staging/{DEPS['staging']}/manifest.json"
    m = json.loads(w.objects[key])
    m["fsx"]["file_system_id"] = "fs-0deadbeef0000001"
    w.objects[key] = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(SafetyStop, match="checksum"):
        dry_run(w, "staging")


def test_forged_manifest_with_recomputed_checksum_rejected():
    from hpcterm.manifest import LocalHmac
    w, ms = world_with("staging")
    m = copy.deepcopy(ms["staging"])
    store_manifest(w, m, key=LocalHmac(b"attacker-key", "manifest-key"))
    with pytest.raises(SafetyStop, match="signature is invalid"):
        dry_run(w, "staging")


def test_staging_manifest_cannot_be_used_by_production_pipeline():
    w, ms = world_with("staging")
    # copy the staging pointer into the production slot
    w.objects["manifests/production/current.json"] = w.objects["manifests/staging/current.json"]
    with pytest.raises(SafetyStop):
        dry_run(w, "production")
    assert w.destructive == []


# ---------------------------------------------------------------- ownership protection
def test_resources_with_similar_names_are_never_deleted():
    w, ms = world_with("staging")
    # another stack and an FSx with look-alike names/tags but a different deployment
    lookalike = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/hpc-stg-1a2b3c4d-network-copy/zzz"
    w.stacks[lookalike] = {"StackId": lookalike, "StackName": "hpc-stg-1a2b3c4d-network-copy", "StackStatus": "CREATE_COMPLETE",
                           "Tags": tags({"Project": "aws-hpc-parallelcluster", "DeploymentId": "3c3c3c3c-1111-4222-8333-444455556666"}),
                           "EnableTerminationProtection": False, "resources": []}
    w.tagged_extra.append({"ResourceARN": f"arn:aws:fsx:us-east-1:{ACCOUNT}:file-system/fs-0lookalike00001",
                           "Tags": tags({"Project": "aws-hpc-parallelcluster", "DeploymentId": "3c3c3c3c-1111-4222-8333-444455556666",
                                         "Name": "hpc-stg-1a2b3c4d-fsx"})})
    ex, plan, _ = full_teardown(w, "staging")
    assert lookalike in w.stacks and w.stacks[lookalike]["StackStatus"] == "CREATE_COMPLETE"
    assert not any("lookalike" in o or "network-copy" in o for o in w.destructive)
    preserved = {p["id"] for p in plan["informational"]["preserved_lookalikes"]}
    assert lookalike in preserved


def test_shared_resource_is_protected_and_blocks_plan():
    w, ms = world_with("staging")
    vpc = ms["staging"]["network"]["vpc_id"]
    w.ec2[vpc]["tags"]["Shared"] = "true"
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "BLOCKED"
    assert any("PROTECTED" in b for b in result["plan"]["blockers"])
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop, match="BLOCKED"):
        ex.validate(result["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    assert w.destructive == []


def test_unknown_instance_in_vpc_blocks_everything():
    w, ms = world_with("staging")
    w.ec2["i-0someoneelse0001"] = {"type": "AWS::EC2::Instance", "vpc": ms["staging"]["network"]["vpc_id"],
                                   "state": "running", "tags": {"Name": "colleague-test-box"}}
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "BLOCKED"
    assert any("unexpected instance" in b for b in result["plan"]["blockers"])
    assert "i-0someoneelse0001" in w.ec2


def test_unknown_network_interface_blocks():
    w, ms = world_with("staging")
    w.enis.append({"NetworkInterfaceId": "eni-0foreign000001", "VpcId": ms["staging"]["network"]["vpc_id"],
                   "InterfaceType": "interface", "Description": "manually created", "RequesterManaged": False, "Groups": []})
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "BLOCKED"


def test_fsx_ownership_mismatch_blocks():
    w, ms = world_with("staging")
    fs = ms["staging"]["fsx"]["file_system_id"]
    w.fsx[fs]["Tags"] = tags({**{t["Key"]: t["Value"] for t in w.fsx[fs]["Tags"]}, "DeploymentId": "4d4d4d4d-1111-4222-8333-444455556666"})
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "BLOCKED"
    fs_item = next(i for i in result["classification"]["items"] if i["type"] == "AWS::FSx::FileSystem")
    assert fs_item["status"] == "UNKNOWN"
    assert fs in w.fsx


def test_fsx_in_different_vpc_blocks():
    w, ms = world_with("staging")
    fs = ms["staging"]["fsx"]["file_system_id"]
    w.fsx[fs]["VpcId"] = "vpc-0other0000000001"
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "BLOCKED"


def test_stack_replaced_with_same_name_is_not_owned():
    w, ms = world_with("staging")
    sid = ms["staging"]["stacks"]["network"]["stack_id"]
    w.stacks[sid]["StackStatus"] = "DELETE_COMPLETE"
    new_id = sid.rsplit("/", 1)[0] + "/someone-else"
    w.stacks[new_id] = {**copy.deepcopy(w.stacks[sid]), "StackId": new_id, "StackStatus": "CREATE_COMPLETE"}
    _, result = dry_run(w, "staging")
    # the recorded stack ID is gone, so its resources are MISSING, and the new stack is a look-alike
    assert new_id in {p["id"] for p in result["plan"]["informational"]["preserved_lookalikes"]}
    assert not any(new_id in str(t) for p in result["plan"]["phases"] for t in p["targets"] if p["action"] == "execute")


# ---------------------------------------------------------------- approval binding and drift
def test_plan_modified_after_approval_stops():
    w, _ = world_with("staging")
    _, result = dry_run(w, "staging")
    tampered = dict(result["plan"])
    tampered["phases"] = [p for p in tampered["phases"] if p["phase"] != "network-stack"]
    from hpcterm.plan import plan_hash
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop, match="changed since it was approved"):
        ex.validate(plan_hash(tampered), confirm(DEPS["staging"]))
    assert w.destructive == []


def test_ownership_drift_between_dry_run_and_execution_stops():
    w, ms = world_with("staging")
    _, result = dry_run(w, "staging")
    sg = ms["staging"]["network"]["lustre_client_security_group_id"]
    w.ec2[sg]["tags"]["DeploymentId"] = "5e5e5e5e-1111-4222-8333-444455556666"
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop):
        ex.validate(result["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    assert w.destructive == []


def test_drift_during_execution_stops_before_next_phase():
    w, ms = world_with("staging")
    _, result = dry_run(w, "staging")
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    ex.validate(result["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    ex.execute(["quiesce", "cluster"])
    # someone launches an instance into the VPC after the cluster is gone
    w.ec2["i-0latecomer00001"] = {"type": "AWS::EC2::Instance", "vpc": ms["staging"]["network"]["vpc_id"], "state": "running", "tags": {}}
    with pytest.raises(SafetyStop, match="ownership changed"):
        ex.execute(["fsx-filesystem"])
    assert ms["staging"]["fsx"]["file_system_id"] in w.fsx


def test_staging_approval_cannot_authorize_production():
    w, ms = world_with("staging", "production")
    _, stg = dry_run(w, "staging")
    ex = engine(w, "production", GuardedClients.EXECUTE, expected=DEPS["production"])
    with pytest.raises(SafetyStop):
        ex.validate(stg["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    with pytest.raises(SafetyStop):
        ex.validate(stg["plan"]["plan_sha256"], confirm(DEPS["production"]))
    assert w.destructive == []


@pytest.mark.parametrize("placeholder", ["", "required", "any", "none"])
def test_production_requires_expected_deployment_id(placeholder):
    from fakeaws import FakePcluster, factory
    from hpcterm import config
    from hpcterm.engine import Engine
    from hpcterm.manifest import KmsVerifier
    w, _ = world_with("production")
    clients = GuardedClients(factory(w), mode=GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop, match="EXPECTED_DEPLOYMENT_ID"):
        Engine("production", config.load("production"), clients, "registry-test",
               KmsVerifier(clients["kms"], "manifest-key"), expected_deployment_id=placeholder)


# ---------------------------------------------------------------- lifecycle edge cases
def test_partial_deployment_without_cluster():
    w, ms = world_with("staging", with_cluster=False)
    ex, plan, journal = full_teardown(w, "staging")
    assert next(p for p in plan["phases"] if p["phase"] == "cluster")["action"] == "skip"
    assert not any(o.startswith("pcluster") for o in w.destructive)
    assert ex.verify()["result"]["verification"] == "COMPLETE"


def test_already_terminated_resources_are_missing_not_errors():
    w, ms = world_with("staging")
    full_teardown(w, "staging")
    w.destructive.clear()
    _, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "NOTHING_TO_DELETE"
    assert set(result["classification"]["counts"]) == {"MISSING"}


def test_repeated_termination_makes_no_destructive_calls():
    w, _ = world_with("staging")
    full_teardown(w, "staging")
    w.destructive.clear()
    ex, plan, journal = full_teardown(w, "staging")
    assert w.destructive == []
    assert all(v["result"].startswith("skipped") for v in journal["phases"].values())
    assert ex.verify()["result"]["verification"] == "COMPLETE"


def test_interrupted_termination_requires_new_dry_run_and_resumes_safely():
    w, ms = world_with("staging")
    w.interrupt_after = "delete_file_system"
    _, first = dry_run(w, "staging")
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    ex.validate(first["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    with pytest.raises(KeyboardInterrupt):
        ex.execute()
    w.interrupt_after = ""
    assert ms["staging"]["fsx"]["file_system_id"] not in w.fsx
    # the old approval no longer matches reality
    ex2 = engine(w, "staging", GuardedClients.EXECUTE)
    with pytest.raises(SafetyStop, match="changed since it was approved"):
        ex2.validate(first["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    # a fresh dry run plans only what is left, and completes it
    ex3, plan, journal = full_teardown(w, "staging")
    actions = {p["phase"]: p["action"] for p in plan["phases"]}
    assert actions["cluster"] == "skip" and actions["fsx-filesystem"] == "skip" and actions["network-stack"] == "execute"
    assert ex3.verify()["result"]["verification"] == "COMPLETE"


def test_fsx_deletion_failure_stops_before_networking():
    w, ms = world_with("staging")
    w.fail["delete_file_system"] = "InternalServerError: simulated FSx failure"
    _, result = dry_run(w, "staging")
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    ex.validate(result["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    with pytest.raises(RuntimeError, match="simulated FSx failure"):
        ex.execute()
    assert ex.journal["phases"]["fsx-filesystem"]["result"].startswith("FAILED")
    assert "network-stack" not in ex.journal["phases"]
    assert not any(o.startswith("delete_stack") for o in w.destructive)
    stored = json.loads(w.objects[f"teardown/staging/{DEPS['staging']}/journal.json"])
    assert stored["phases"]["fsx-filesystem"]["result"].startswith("FAILED")


def test_cluster_deletion_failure_keeps_fsx():
    w, ms = world_with("staging")
    w.fail["pcluster-delete-cluster"] = "simulated pcluster failure"
    with pytest.raises(Exception):
        full_teardown(w, "staging")
    assert ms["staging"]["fsx"]["file_system_id"] in w.fsx


def test_cluster_recreated_under_same_name_is_not_deleted():
    w, ms = world_with("staging")
    _, result = dry_run(w, "staging")
    name = ms["staging"]["cluster"]["name"]
    w.clusters[name]["stack_id"] = "arn:aws:cloudformation:us-east-1:111122223333:stack/other/zzz"
    ex = engine(w, "staging", GuardedClients.EXECUTE)
    ex.validate(result["plan"]["plan_sha256"], confirm(DEPS["staging"]))
    with pytest.raises(SafetyStop, match="not the manifest stack"):
        ex.execute(["quiesce", "cluster"])
    assert not any(o.startswith("pcluster-delete-cluster") for o in w.destructive)


def test_teardown_result_is_signed_with_the_teardown_key():
    import base64
    from fakeaws import TEARDOWN_KEY
    from hpcterm.manifest import KmsSigner
    w, _ = world_with("staging")
    ex, _, _ = full_teardown(w, "staging")
    v = ex.verify()
    ro = engine(w, "staging")
    stored = ro.sign_and_store_result(v["result"], KmsSigner(ro.c["kms"], "teardown-key"))
    sig = json.loads(w.objects[stored["result_key"] + ".sig.json"])
    assert TEARDOWN_KEY.verify_mac(sig["message"].encode(), base64.b64decode(sig["mac_b64"]))
    with pytest.raises(PermissionError):
        KmsSigner(ro.c["kms"], "manifest-key").generate_mac(b"forge")
