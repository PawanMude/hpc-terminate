"""Destructive operations. Each one acts on one exact ID and only while its phase is armed.

The ParallelCluster CLI is run as a subprocess (`pcluster delete-cluster` is the supported way to
delete a cluster). The runner refuses anything but read commands unless the guarded clients are in
EXECUTE mode with the quiesce or cluster phase armed.
"""
from __future__ import annotations

import json
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

from .awsapi import DestructiveCallBlocked
from .common import REGION, SafetyStop, get_logger
from .discovery import _not_found

log = get_logger("hpcterm.ops")
PCLUSTER_READ = {"describe-cluster", "describe-compute-fleet", "describe-cluster-instances", "version"}
PCLUSTER_WRITE_PHASE = {"update-compute-fleet": "quiesce", "delete-cluster": "cluster"}


class PclusterRunner:
    def __init__(self, clients, runner: Callable[[List[str]], subprocess.CompletedProcess] = None):
        self.clients = clients
        self.runner = runner or (lambda args: subprocess.run(args, capture_output=True, text=True, timeout=600))
        self.calls: List[List[str]] = []

    def run(self, command: str, *args: str) -> Optional[Dict[str, Any]]:
        if command not in PCLUSTER_READ:
            phase = PCLUSTER_WRITE_PHASE.get(command)
            if self.clients.mode != "EXECUTE" or self.clients.armed_phase != phase:
                self.clients.calls.append({"service": "pcluster", "operation": command, "read_only": False,
                                           "phase": self.clients.armed_phase, "blocked": True, "params": {}})
                raise DestructiveCallBlocked(f"pcluster {command} blocked outside an armed {phase} phase")
        argv = ["pcluster", command, *args, "-r", REGION]
        self.calls.append(argv)
        self.clients.calls.append({"service": "pcluster", "operation": command, "read_only": command in PCLUSTER_READ,
                                   "phase": self.clients.armed_phase, "params": {"args": list(args)}})
        proc = self.runner(argv)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            text = f"{out} {proc.stderr or ''}"
            if command.startswith("describe") and ("does not exist" in text or "NotFound" in text or "not found" in text):
                return None
            raise SafetyStop(f"pcluster {command} failed: {text.strip()[:500]}")
        return json.loads(out) if out.startswith("{") else {"raw": out}


class Ops:
    def __init__(self, clients, pcluster: PclusterRunner, timeouts: Dict[str, int],
                 sleep: Callable[[float], None] = time.sleep, poll_seconds: int = 30):
        self.c, self.pc, self.t, self.sleep, self.poll = clients, pcluster, timeouts, sleep, poll_seconds

    def _wait(self, what: str, timeout: int, check: Callable[[], bool]) -> None:
        waited = 0
        while not check():
            if waited >= timeout:
                raise SafetyStop(f"timed out after {timeout}s waiting for {what}")
            self.sleep(self.poll)
            waited += self.poll

    # ------------------------------------------------------------------ cluster
    def describe_cluster(self, name: str) -> Optional[Dict[str, Any]]:
        return self.pc.run("describe-cluster", "-n", name)

    def stop_compute_fleet(self, name: str) -> None:
        self.pc.run("update-compute-fleet", "-n", name, "--status", "STOP_REQUESTED")

        def stopped() -> bool:
            fleet = self.pc.run("describe-compute-fleet", "-n", name) or {}
            log.info("compute fleet %s: %s", name, fleet.get("status"))
            return fleet.get("status") in ("STOPPED", "DISABLED")
        self._wait(f"compute fleet of {name} to stop", self.t["compute_fleet_stop"], stopped)

    def delete_cluster(self, name: str, expected_stack_id: str) -> None:
        desc = self.describe_cluster(name)
        if desc is None:
            log.info("cluster %s already gone", name)
            return
        if desc.get("cloudformationStackArn") != expected_stack_id:
            raise SafetyStop(f"cluster {name} is backed by {desc.get('cloudformationStackArn')}, not the manifest stack")
        self.pc.run("delete-cluster", "-n", name)

        def gone() -> bool:
            d = self.describe_cluster(name)
            status = (d or {}).get("clusterStatus")
            log.info("cluster %s status: %s", name, status or "deleted")
            if status == "DELETE_FAILED":
                raise SafetyStop(f"cluster {name} deletion failed (DELETE_FAILED)")
            return d is None
        self._wait(f"cluster {name} deletion", self.t["cluster_delete"], gone)

    # ------------------------------------------------------------------ FSx
    def delete_filesystem(self, fs_id: str) -> None:
        fsx = self.c["fsx"]
        fsx.delete_file_system(FileSystemId=fs_id)

        def gone() -> bool:
            try:
                fss = fsx.describe_file_systems(FileSystemIds=[fs_id]).get("FileSystems", [])
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return True
                raise
            if not fss:
                return True
            if fss[0].get("Lifecycle") == "FAILED":
                raise SafetyStop(f"FSx {fs_id} deletion failed (lifecycle FAILED)")
            log.info("FSx %s lifecycle: %s", fs_id, fss[0].get("Lifecycle"))
            return False
        self._wait(f"FSx {fs_id} deletion", self.t["fsx_delete"], gone)

    # ------------------------------------------------------------------ stacks
    def delete_stack(self, stack_id: str) -> None:
        cfn = self.c["cloudformation"]
        cfn.update_termination_protection(StackName=stack_id, EnableTerminationProtection=False)
        cfn.delete_stack(StackName=stack_id)

        def gone() -> bool:
            try:
                s = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return True
                raise
            if s["StackStatus"] == "DELETE_FAILED":
                raise SafetyStop(f"stack {stack_id} deletion failed: {s.get('StackStatusReason', '')}")
            return s["StackStatus"] == "DELETE_COMPLETE"
        self._wait(f"stack {stack_id} deletion", self.t["stack_delete"], gone)
