"""Ownership rules in isolation: tags and names alone never prove ownership."""
import copy

from fakeaws import DEPS, World, build_deployment
from harness import dry_run
from hpcterm import config, ownership
from hpcterm.common import MISSING, OWNED, PROTECTED, UNKNOWN


def classify(w):
    _, r = dry_run(w, "staging")
    return r["classification"]


def test_full_deployment_is_owned():
    w = World()
    build_deployment(w, "staging")
    cls = classify(w)
    assert cls["blockers"] == []
    assert set(cls["counts"]) == {OWNED}


def test_matching_tags_without_stack_membership_is_not_owned():
    w = World()
    m = build_deployment(w, "staging")
    sg = m["network"]["lustre_client_security_group_id"]
    net = next(s for s in w.stacks.values() if s["StackId"] == m["stacks"]["network"]["stack_id"])
    net["resources"] = [r for r in net["resources"] if r["PhysicalResourceId"] != sg]
    item = next(i for i in classify(w)["items"] if i["id"] == sg)
    assert item["status"] == UNKNOWN and "not a live resource of the recorded stack" in item["reasons"][0]


def test_stack_membership_without_matching_tags_is_not_owned():
    w = World()
    m = build_deployment(w, "staging")
    subnet = m["network"]["private_subnet_id"]
    w.ec2[subnet]["tags"].pop("DeploymentId")
    item = next(i for i in classify(w)["items"] if i["id"] == subnet)
    assert item["status"] == UNKNOWN


def test_protective_tag_wins():
    w = World()
    m = build_deployment(w, "staging")
    fs = m["fsx"]["file_system_id"]
    w.fsx[fs]["Tags"].append({"Key": "Protected", "Value": "true"})
    item = next(i for i in classify(w)["items"] if i["id"] == fs)
    assert item["status"] == PROTECTED


def test_configured_protected_ids_are_respected():
    w = World()
    m = build_deployment(w, "staging")
    _, r = dry_run(w, "staging")
    cfg = copy.deepcopy(config.load("staging"))
    cfg["protected"]["resource_ids"] = [m["network"]["vpc_id"]]
    cls = ownership.Classifier(r["manifest"], r["inventory"], cfg).run()
    vpc = next(i for i in cls["items"] if i["id"] == m["network"]["vpc_id"])
    assert vpc["status"] == PROTECTED and cls["blockers"]


def test_other_deployments_resources_are_protected_never_targets():
    w = World()
    build_deployment(w, "staging")
    build_deployment(w, "staging", dep="7a7a7a7a-1111-4222-8333-444455556666")   # second staging, newer pointer
    # the registry now points at the second deployment; the first one's resources are other-deployment
    _, r = dry_run(w, "staging")
    assert r["manifest"]["deployment_id"] == "7a7a7a7a-1111-4222-8333-444455556666"
    first_fs = f"fs-01a2b3c4d00000001"
    assert all(first_fs not in str(t) for p in r["plan"]["phases"] for t in p["targets"])
    protected = [e for e in r["classification"]["extras"] if e["status"] == PROTECTED]
    assert any(DEPS["staging"] in " ".join(e["reasons"]) for e in protected)


def test_missing_resources_are_reported_not_errors():
    w = World()
    m = build_deployment(w, "staging")
    w.ec2.pop(m["network"]["nat_gateway_id"])
    item = next(i for i in classify(w)["items"] if i["id"] == m["network"]["nat_gateway_id"])
    assert item["status"] == MISSING
