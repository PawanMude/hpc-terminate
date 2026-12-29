import base64
import copy
import json

import pytest

from fakeaws import DEPS, MANIFEST_KEY, World, build_deployment
from hpcterm import manifest
from hpcterm.common import SafetyStop, canonical_json, sha256_hex


def sealed(m, key=MANIFEST_KEY):
    body = canonical_json(m)
    d = sha256_hex(body)
    msg = manifest.mac_message(m["environment"], m["deployment_id"], d)
    return body, d, {"algorithm": "HMAC_SHA_256", "message": msg.decode(), "mac_b64": base64.b64encode(key.generate_mac(msg)).decode()}


@pytest.fixture
def m():
    return build_deployment(World(), "staging")


def test_valid_manifest_verifies(m):
    body, d, sig = sealed(m)
    assert manifest.verify_body(body, d, sig, MANIFEST_KEY)["deployment_id"] == DEPS["staging"]


@pytest.mark.parametrize("mutate,match", [
    (lambda m: m.pop("fsx"), "missing"),
    (lambda m: m.__setitem__("schema_version", "2.0"), "schema"),
    (lambda m: m.__setitem__("deployment_id", "not-a-uuid"), "UUID"),
    (lambda m: m["tags"].__setitem__("DeploymentId", "x"), "tags"),
    (lambda m: m["fsx"].__setitem__("arn", "arn:aws:fsx:us-east-1:999999999999:file-system/fs-1"), "ARN"),
    (lambda m: m["resources"].append(dict(m["resources"][0])), "twice"),
    (lambda m: m["resources"][0].__setitem__("ownership", "SHARED"), "OWNED"),
    (lambda m: m["resources"][0].__setitem__("deletion_phase", "everything"), "phase"),
])
def test_contract_violations_stop(m, mutate, match):
    bad = copy.deepcopy(m)
    mutate(bad)
    with pytest.raises(SafetyStop, match=match):
        manifest.validate_contract(bad)


def test_signature_must_cover_this_manifest(m):
    body, d, sig = sealed(m)
    sig["message"] = sig["message"].replace("staging", "production")
    with pytest.raises(SafetyStop, match="does not cover"):
        manifest.verify_body(body, d, sig, MANIFEST_KEY)


def test_verify_context_checks_everything(m):
    manifest.verify_context(m, "staging", "111122223333", "us-east-1", DEPS["staging"])
    for args, match in [(("production", "111122223333", "us-east-1", None), "termination"),
                        (("staging", "999988887777", "us-east-1", None), "account"),
                        (("staging", "111122223333", "eu-west-1", None), "region"),
                        (("staging", "111122223333", "us-east-1", DEPS["production"]), "UUID")]:
        with pytest.raises(SafetyStop, match=match):
            manifest.verify_context(m, *args)


def test_contract_file_is_pinned(root):
    import hashlib
    digest = hashlib.sha256((root / "contracts/manifest-v1.md").read_bytes()).hexdigest()
    assert digest == "7d55db8126e0b837fff481dff8b9dd330f783b2b0bc05134a5d5c46b553f67ed", \
        "manifest contract changed: update the hpc repository in the same change"
