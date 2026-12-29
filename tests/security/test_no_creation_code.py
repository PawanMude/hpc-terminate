"""This repository must never provision HPC infrastructure."""
import re

from helpers import ROOT

CREATE = re.compile(r"create-stack|create_stack|create-cluster|create_file_system|create-file-system|run_instances|"
                    r"run-instances|create_vpc|create-vpc|allocate_address|create_nat_gateway|cloudformation deploy")


def test_no_infrastructure_creation_calls():
    offenders = []
    for p in list((ROOT / "hpcterm").rglob("*.py")) + list((ROOT / "scripts").glob("0[1-9]*.sh")) + list((ROOT / "scripts").glob("1*.sh")):
        if CREATE.search(p.read_text()):
            offenders.append(str(p.relative_to(ROOT)))
    assert not offenders, offenders


def test_destructive_operations_are_allowlisted_per_phase():
    from hpcterm.awsapi import DESTRUCTIVE_ALLOWLIST
    assert DESTRUCTIVE_ALLOWLIST[("fsx", "delete_file_system")] == {"fsx-filesystem"}
    assert "cluster" not in DESTRUCTIVE_ALLOWLIST[("cloudformation", "delete_stack")]
    assert all(op.startswith(("delete_", "update_termination_protection", "send_command")) for _, op in DESTRUCTIVE_ALLOWLIST)


def test_repository_has_no_secrets():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(ROOT / "tests/security/scan_secrets.py"), str(ROOT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
