"""Load and verify a deployment manifest from the protected registry (read-only).

Contract: contracts/manifest-v1.md (byte-identical in the hpc repository).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any, Dict, Optional

from .common import (ACCOUNT_RE, MAC_ALGORITHM, PHASES, PROJECT, REGION, SCHEMA_VERSION, SafetyStop,
                     sha256_hex, validate_deployment_id, validate_environment)

REQUIRED_TOP = ["schema_version", "project", "environment", "deployment_id", "aws_account_id", "aws_region",
                "source", "created_at", "tags", "stacks", "network", "fsx", "resources", "phase_dependencies",
                "cost_estimate"]


class Verifier:
    key_id = "unset"

    def verify_mac(self, message: bytes, mac: bytes) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def generate_mac(self, message: bytes) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError


class KmsVerifier(Verifier):
    """Uses KMS VerifyMac only. Termination roles have no GenerateMac on the manifest key."""

    def __init__(self, kms, key_arn: str):
        self.kms, self.key_id = kms, key_arn

    def verify_mac(self, message: bytes, mac: bytes) -> bool:
        try:
            return bool(self.kms.verify_mac(KeyId=self.key_id, Message=message, Mac=mac,
                                            MacAlgorithm=MAC_ALGORITHM).get("MacValid"))
        except Exception as exc:  # noqa: BLE001 - KMSInvalidMacException and friends => invalid
            if "InvalidMac" in type(exc).__name__ or "KMSInvalidMac" in str(exc):
                return False
            raise


class KmsSigner(KmsVerifier):
    """Signs teardown reports with the separate teardown HMAC key."""

    def generate_mac(self, message: bytes) -> bytes:
        return self.kms.generate_mac(KeyId=self.key_id, Message=message, MacAlgorithm=MAC_ALGORITHM)["Mac"]


class LocalHmac(Verifier):
    """Tests only."""

    def __init__(self, key: bytes, key_id: str = "local-test-key"):
        self._key, self.key_id = key, key_id

    def generate_mac(self, message: bytes) -> bytes:
        return hmac.new(self._key, message, hashlib.sha256).digest()

    def verify_mac(self, message: bytes, mac: bytes) -> bool:
        return hmac.compare_digest(self.generate_mac(message), mac)


def mac_message(env: str, deployment_id: str, digest: str) -> bytes:
    return f"{PROJECT}|{env}|{deployment_id}|{digest}".encode("ascii")


def validate_contract(m: Dict[str, Any]) -> None:
    missing = [k for k in REQUIRED_TOP if k not in m]
    if missing:
        raise SafetyStop(f"manifest is missing required fields: {missing}")
    if m["schema_version"] != SCHEMA_VERSION or m["project"] != PROJECT:
        raise SafetyStop("manifest schema version or project does not match the contract")
    validate_environment(m["environment"])
    validate_deployment_id(m["deployment_id"])
    if not ACCOUNT_RE.match(str(m["aws_account_id"])):
        raise SafetyStop("manifest account id is malformed")
    if m["tags"].get("DeploymentId") != m["deployment_id"] or m["tags"].get("Environment") != m["environment"]:
        raise SafetyStop("manifest ownership tags do not match its deployment id / environment")
    fs = [r for r in m["resources"] if r.get("type") == "AWS::FSx::FileSystem"]
    if len(fs) != 1:
        raise SafetyStop(f"manifest must contain exactly one FSx file system entry (found {len(fs)})")
    if fs[0]["id"] != m["fsx"].get("file_system_id") or fs[0].get("deletion_phase") != "fsx-filesystem":
        raise SafetyStop("manifest FSx entry does not match the fsx section")
    expected_arn = f"arn:aws:fsx:{m['aws_region']}:{m['aws_account_id']}:file-system/{m['fsx']['file_system_id']}"
    if m["fsx"].get("arn") != expected_arn:
        raise SafetyStop("manifest FSx ARN does not match its account, region and file-system id")
    ids = [r["id"] for r in m["resources"]]
    if len(ids) != len(set(ids)):
        raise SafetyStop("manifest lists a resource id twice")
    for r in m["resources"]:
        if r.get("deletion_phase") not in PHASES:
            raise SafetyStop(f"unknown deletion phase in manifest: {r.get('deletion_phase')}")
        if r.get("ownership") != "OWNED":
            raise SafetyStop(f"manifest entry {r['id']} is not recorded as OWNED")
    for key in ("network", "fsx"):
        if key not in m["stacks"]:
            raise SafetyStop(f"manifest has no {key} stack")


def verify_body(body: bytes, sha256: str, signature: Dict[str, Any], verifier: Verifier) -> Dict[str, Any]:
    digest = sha256_hex(body)
    if digest != sha256.strip():
        raise SafetyStop("manifest checksum mismatch: the manifest was modified after it was written")
    try:
        m = json.loads(body)
    except ValueError as exc:
        raise SafetyStop("manifest is not valid JSON") from exc
    message = mac_message(m.get("environment", "?"), m.get("deployment_id", "?"), digest)
    if signature.get("algorithm") != MAC_ALGORITHM or signature.get("message") != message.decode("ascii"):
        raise SafetyStop("manifest signature does not cover this manifest")
    try:
        mac = base64.b64decode(signature["mac_b64"], validate=True)
    except Exception as exc:  # noqa: BLE001
        raise SafetyStop("manifest signature is malformed") from exc
    if not verifier.verify_mac(message, mac):
        raise SafetyStop("manifest signature is invalid (forged or signed with another key)")
    validate_contract(m)
    return m


def load_from_registry(s3, bucket: str, env: str, verifier: Verifier,
                       expected_deployment_id: Optional[str] = None) -> Dict[str, Any]:
    """Read pointer -> manifest -> checksum -> signature for ONE environment and verify all of it."""
    validate_environment(env)
    try:
        pointer = json.loads(s3.get_object(Bucket=bucket, Key=f"manifests/{env}/current.json")["Body"].read())
    except Exception as exc:  # noqa: BLE001
        raise SafetyStop(f"no deployment manifest pointer for {env}: {exc}") from exc
    dep = validate_deployment_id(pointer.get("deployment_id", ""))
    if pointer.get("environment") != env:
        raise SafetyStop("manifest pointer belongs to another environment")
    if expected_deployment_id and expected_deployment_id != dep:
        raise SafetyStop(f"expected deployment {expected_deployment_id} but the {env} registry points at {dep}")
    base = f"manifests/{env}/{dep}"
    if pointer.get("manifest_key") != f"{base}/manifest.json":
        raise SafetyStop("manifest pointer references an unexpected key")
    body = s3.get_object(Bucket=bucket, Key=f"{base}/manifest.json")["Body"].read()
    digest = s3.get_object(Bucket=bucket, Key=f"{base}/manifest.json.sha256")["Body"].read().decode()
    signature = json.loads(s3.get_object(Bucket=bucket, Key=f"{base}/manifest.json.sig.json")["Body"].read())
    if pointer.get("sha256") != digest.strip():
        raise SafetyStop("manifest pointer checksum differs from the stored checksum")
    m = verify_body(body, digest, signature, verifier)
    if m["environment"] != env or m["deployment_id"] != dep:
        raise SafetyStop("manifest content does not match the selected environment/deployment")
    return {"manifest": m, "sha256": digest.strip(), "key": f"{base}/manifest.json"}


def verify_context(m: Dict[str, Any], env: str, caller_account: str, region: str,
                   expected_deployment_id: Optional[str] = None) -> None:
    """Account, region, environment and UUID must all match before anything else happens."""
    if m["environment"] != env:
        raise SafetyStop(f"manifest is for {m['environment']}, but this is the {env} termination")
    if str(m["aws_account_id"]) != str(caller_account):
        raise SafetyStop(f"manifest account {m['aws_account_id']} differs from the current account {caller_account}")
    if m["aws_region"] != region or region != REGION:
        raise SafetyStop(f"manifest region {m['aws_region']} / current region {region}: only {REGION} is allowed")
    if expected_deployment_id and m["deployment_id"] != expected_deployment_id:
        raise SafetyStop(f"wrong deployment UUID: expected {expected_deployment_id}, manifest has {m['deployment_id']}")
