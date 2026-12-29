"""The CLI refuses to execute phases without a plan validated in the same workspace, and in order."""
import json

import pytest

from hpcterm import cli


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setenv("REGISTRY_BUCKET", "registry-test")
    monkeypatch.setenv("MANIFEST_SIGNING_KEY_ARN", "manifest-key")
    monkeypatch.setenv("PLAN_SHA256", "a" * 64)
    return tmp_path


def test_execute_without_validation_is_a_safety_stop(env):
    assert cli.main(["execute", "--env", "staging", "--phases", "cluster"]) == 9


def test_execute_with_different_plan_hash_stops(env):
    d = env / "reports/staging"
    d.mkdir(parents=True)
    (d / "journal.json").write_text(json.dumps({"approved_plan_sha256": "b" * 64, "deployment_id": "x", "phases": {}}))
    assert cli.main(["execute", "--env", "staging", "--phases", "cluster"]) == 9


def test_phases_must_run_in_order(env):
    d = env / "reports/staging"
    d.mkdir(parents=True)
    (d / "journal.json").write_text(json.dumps({"approved_plan_sha256": "a" * 64, "deployment_id": "x", "phases": {}}))
    assert cli.main(["execute", "--env", "staging", "--phases", "fsx-filesystem"]) == 9


def test_missing_environment_variables_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.delenv("REGISTRY_BUCKET", raising=False)
    assert cli.main(["dry-run", "--env", "staging"]) == 2
