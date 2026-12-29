"""The dry run must be strictly read-only: zero destructive API calls, by construction and by observation."""
import pytest

from fakeaws import World, build_deployment
from harness import dry_run, engine
from hpcterm.awsapi import DestructiveCallBlocked, GuardedClients
from hpcterm.common import SafetyStop


def test_dry_run_makes_zero_destructive_calls():
    w = World()
    build_deployment(w, "staging")
    eng, result = dry_run(w, "staging")
    assert result["plan"]["status"] == "READY"
    assert w.destructive == []
    assert eng.c.destructive_calls() == []
    ops = {(c["service"], c["operation"]) for c in eng.c.calls}
    writes = {o for o in ops if not o[1].startswith(("describe_", "list_", "get_", "verify_mac"))}
    assert writes == {("s3", "put_object")}       # only the dry-run report under teardown/
    assert all(c["params"].get("Key", "teardown/").startswith("teardown/") for c in eng.c.calls if c["operation"] == "put_object")


def test_read_only_clients_block_every_destructive_operation():
    w = World()
    build_deployment(w, "staging")
    eng = engine(w, "staging")
    for service, op, kw in [("fsx", "delete_file_system", {"FileSystemId": "fs-x"}),
                            ("cloudformation", "delete_stack", {"StackName": "x"}),
                            ("cloudformation", "update_termination_protection", {"StackName": "x", "EnableTerminationProtection": False}),
                            ("s3", "put_object", {"Bucket": "b", "Key": "manifests/staging/current.json", "Body": b""})]:
        with pytest.raises(DestructiveCallBlocked):
            getattr(eng.c[service], op)(**kw)
    with pytest.raises(DestructiveCallBlocked):
        eng.pc.run("delete-cluster", "-n", "x")
    assert w.destructive == []


def test_execute_mode_still_requires_an_armed_matching_phase():
    w = World()
    m = build_deployment(w, "staging")
    eng = engine(w, "staging", GuardedClients.EXECUTE, expected=m["deployment_id"])
    with pytest.raises(DestructiveCallBlocked):
        eng.c["fsx"].delete_file_system(FileSystemId=m["fsx"]["file_system_id"])
    eng.c.armed_phase = "network-stack"
    with pytest.raises(DestructiveCallBlocked):
        eng.c["fsx"].delete_file_system(FileSystemId=m["fsx"]["file_system_id"])
    assert w.destructive == []


def test_dry_run_refuses_execute_mode_clients():
    w = World()
    m = build_deployment(w, "staging")
    eng = engine(w, "staging", GuardedClients.EXECUTE, expected=m["deployment_id"])
    with pytest.raises(SafetyStop):
        eng.dry_run()


def test_execute_without_validation_is_refused():
    w = World()
    m = build_deployment(w, "staging")
    eng = engine(w, "staging", GuardedClients.EXECUTE, expected=m["deployment_id"])
    with pytest.raises(SafetyStop, match="without a validated"):
        eng.execute()
    assert w.destructive == []


def test_dry_run_report_lists_confirmation_and_zero_calls():
    from hpcterm import report
    w = World()
    build_deployment(w, "staging")
    eng, result = dry_run(w, "staging")
    text = report.dry_run_report(result, len(eng.c.destructive_calls()))
    assert "Destructive API calls made during this dry run: **0**" in text
    assert "DELETE aws-hpc-parallelcluster 1a2b3c4d-1111-4222-8333-444455556666" in text
