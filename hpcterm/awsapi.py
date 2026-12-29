"""Guarded AWS clients.

Every boto3 call made by hpc-terminate goes through `GuardedClients`. In READ_ONLY mode
(dry run, discovery, verification) any operation that is not on the read-only allowlist raises
`DestructiveCallBlocked` before it reaches AWS. In EXECUTE mode only the destructive operations
named in DESTRUCTIVE_ALLOWLIST may run, and only while a phase has been explicitly armed.
Every call is recorded so tests can prove that a dry run made zero destructive calls.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from .common import REGION, SafetyStop

READ_PREFIXES = ("describe_", "list_", "get_", "head_", "verify_mac", "lookup_", "search_")
READ_ONLY_WRITES = {
    # Writes that only touch the protected registry's teardown/ prefix (reports, journals) or
    # sign reports. They never modify HPC infrastructure.
    ("s3", "put_object"),
    ("kms", "generate_mac"),
}

# (service, operation) -> phases in which it may run
DESTRUCTIVE_ALLOWLIST: Dict[Tuple[str, str], set] = {
    ("fsx", "delete_file_system"): {"fsx-filesystem"},
    ("cloudformation", "update_termination_protection"): {"fsx-stack", "monitoring-stack", "network-stack"},
    ("cloudformation", "delete_stack"): {"fsx-stack", "monitoring-stack", "network-stack"},
    ("ssm", "send_command"): {"quiesce"},
}


class DestructiveCallBlocked(SafetyStop):
    pass


class _GuardedClient:
    def __init__(self, owner: "GuardedClients", service: str, client: Any):
        self._owner, self._service, self._client = owner, service, client

    @property
    def exceptions(self):
        return self._client.exceptions

    def get_paginator(self, name: str):
        self._owner.check(self._service, name)
        return self._client.get_paginator(name)

    def get_waiter(self, name: str):
        return self._client.get_waiter(name)

    def __getattr__(self, name: str) -> Callable:
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            self._owner.check(self._service, name, kwargs)
            return attr(*args, **kwargs)
        return call


class GuardedClients:
    READ_ONLY = "READ_ONLY"
    EXECUTE = "EXECUTE"

    def __init__(self, factory: Callable[[str], Any], mode: str = READ_ONLY, region: str = REGION):
        if region != REGION:
            raise SafetyStop(f"refusing region {region}; only {REGION} is allowed")
        self._factory = factory
        self._clients: Dict[str, _GuardedClient] = {}
        self.mode = mode
        self.armed_phase: Optional[str] = None
        self.calls: List[Dict[str, Any]] = []
        self.region = region

    def client(self, service: str) -> _GuardedClient:
        if service not in self._clients:
            self._clients[service] = _GuardedClient(self, service, self._factory(service))
        return self._clients[service]

    __getitem__ = client

    def check(self, service: str, op: str, kwargs: Optional[Dict[str, Any]] = None) -> None:
        is_read = op.startswith(READ_PREFIXES) or (service, op) in READ_ONLY_WRITES
        entry = {"service": service, "operation": op, "read_only": is_read, "phase": self.armed_phase,
                 "params": {k: v for k, v in (kwargs or {}).items() if k in ("StackName", "FileSystemId", "Key",
                                                                             "InstanceIds", "Bucket")}}
        if (service, op) == ("s3", "put_object") and kwargs is not None:
            key = str(kwargs.get("Key", ""))
            if not key.startswith("teardown/"):
                raise DestructiveCallBlocked(f"s3 put_object outside teardown/ is not allowed: {key}")
        if is_read:
            self.calls.append(entry)
            return
        if self.mode != self.EXECUTE:
            entry["blocked"] = True
            self.calls.append(entry)
            raise DestructiveCallBlocked(f"{service}.{op} blocked: client is read-only (dry run)")
        allowed = DESTRUCTIVE_ALLOWLIST.get((service, op))
        if not allowed or self.armed_phase not in allowed:
            entry["blocked"] = True
            self.calls.append(entry)
            raise DestructiveCallBlocked(f"{service}.{op} is not allowed in phase {self.armed_phase!r}")
        self.calls.append(entry)

    def destructive_calls(self) -> List[Dict[str, Any]]:
        return [c for c in self.calls if not c["read_only"]]


def boto3_factory(region: str = REGION) -> Callable[[str], Any]:
    import boto3  # pylint: disable=import-outside-toplevel
    from botocore.config import Config  # pylint: disable=import-outside-toplevel
    session = boto3.session.Session(region_name=region)
    cfg = Config(retries={"max_attempts": 10, "mode": "adaptive"}, connect_timeout=10, read_timeout=60)
    return lambda service: session.client(service, config=cfg)
