"""IAM and pipeline separation: staging cannot touch production, nothing can create infrastructure."""
import re

import pytest

from helpers import ROOT, load_cfn

ROLES = "infrastructure/iam/teardown-roles.yaml"


def statements(resource):
    r = load_cfn(ROLES)["Resources"][resource]["Properties"]
    docs = [p["PolicyDocument"] for p in r.get("Policies", [])] + ([r["PolicyDocument"]] if "PolicyDocument" in r else [])
    return [s for d in docs for s in d["Statement"]]


def as_list(v):
    return v if isinstance(v, list) else [v]


def test_stack_deletion_scoped_to_environment_prefix():
    (s,) = [s for s in statements("TeardownRole") if s.get("Sid") == "DeleteThisEnvironmentsStacksOnly"]
    assert "stack/hpc-${Short}-*/*" in str(s["Resource"])
    env_map = load_cfn(ROLES)["Mappings"]["Env"]
    assert env_map == {"staging": {"Short": "stg"}, "production": {"Short": "prd"}}


def test_fsx_and_ec2_deletes_require_environment_tag():
    for sid in ("DeleteThisEnvironmentsFsxOnly", "Ec2DeleteTaggedForThisEnvironment"):
        (s,) = [s for s in statements("TeardownRole") if s.get("Sid") == sid]
        assert s["Condition"]["StringEquals"]["aws:ResourceTag/Environment"] == {"!Ref": "Environment"}


def test_explicit_deny_for_the_other_environment():
    (s,) = [s for s in statements("TeardownRole") if s.get("Sid") == "NeverTheOtherEnvironment"]
    assert s["Effect"] == "Deny"
    assert s["Condition"]["StringEquals"]["aws:ResourceTag/Environment"] == {"!If": ["IsStaging", "production", "staging"]}


def test_dry_run_role_has_no_destructive_permissions():
    allowed = [a for s in statements("DiscoveryPolicy") + statements("ReadOnlyRole") if s["Effect"] == "Allow"
               for a in as_list(s["Action"])]
    for a in allowed:
        verb = a.split(":")[1]
        assert verb.startswith(("Describe", "List", "Get", "Query", "VerifyMac", "GenerateMac", "Decrypt", "GenerateDataKey", "Create", "Put")), a
        if verb.startswith(("Create", "Put")):
            assert a in ("logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "s3:PutObject"), a


def test_no_role_can_create_infrastructure_or_forge_manifests():
    denies = {a for s in statements("DiscoveryPolicy") if s["Effect"] == "Deny" for a in as_list(s["Action"])}
    assert {"cloudformation:CreateStack", "fsx:CreateFileSystem", "ec2:RunInstances", "ec2:CreateVpc", "kms:GenerateMac"} <= denies
    forge = [s for s in statements("DiscoveryPolicy") if s.get("Sid") == "NeverForgeManifests"][0]
    assert forge["NotResource"] == {"!Ref": "TeardownSigningKeyArn"}


def test_registry_and_control_plane_are_never_deletable():
    (s,) = [s for s in statements("DiscoveryPolicy") if s.get("Sid") == "NeverTouchControlPlaneOrRegistry"]
    assert s["Effect"] == "Deny"
    assert "s3:DeleteObject" in s["Action"] and "codepipeline:DeletePipeline" in s["Action"]


def test_manifest_reads_limited_to_own_environment():
    (s,) = [s for s in statements("DiscoveryPolicy") if s.get("Sid") == "ReadThisEnvironmentsManifestsOnly"]
    assert "manifests/${Environment}/*" in str(s["Resource"])


def test_service_linked_and_shared_roles_never_deleted():
    (s,) = [s for s in statements("TeardownRole") if s.get("Sid") == "NeverServiceLinkedOrSharedRoles"]
    assert s["Effect"] == "Deny" and "aws-service-role" in str(s["Resource"])


@pytest.mark.parametrize("env", ["staging", "production"])
def test_pipelines_are_separate_with_own_approval_and_projects(env):
    t = load_cfn(f"infrastructure/codepipeline/{env}-destroy-pipeline.yaml")["Resources"]
    p = t["DestroyPipeline"]["Properties"]
    assert p["Name"] == f"aws-hpc-{env}-destroy-pipeline"
    names = [s["Name"] for s in p["Stages"]]
    assert names == ["Source", "DryRun", "Approval", "Terminate", "Verify"]
    approval = p["Stages"][2]["Actions"][0]
    assert approval["ActionTypeId"]["Category"] == "Approval" and env.upper() in approval["Configuration"]["CustomData"]
    for key in ("DryRunProject", "ExecuteProject", "VerifyProject"):
        assert t[key]["Properties"]["Name"].startswith(f"aws-hpc-{env}-destroy-")
        env_vars = {v["Name"]: v["Value"] for v in t[key]["Properties"]["Environment"]["EnvironmentVariables"]}
        assert env_vars["ENVIRONMENT"] == env
    assert t["DryRunProject"]["Properties"]["ServiceRole"] == {"!Ref": "ReadOnlyRoleArn"}
    assert t["VerifyProject"]["Properties"]["ServiceRole"] == {"!Ref": "ReadOnlyRoleArn"}
    assert t["ExecuteProject"]["Properties"]["ServiceRole"] == {"!Ref": "TeardownRoleArn"}
    other = "production" if env == "staging" else "staging"
    text = (ROOT / f"infrastructure/codepipeline/{env}-destroy-pipeline.yaml").read_text()
    assert f"aws-hpc-{other}-destroy" not in text
    assert "DetectChanges: false" in text


def test_terminate_uses_plan_hash_from_dry_run_variables():
    p = load_cfn("infrastructure/codepipeline/staging-destroy-pipeline.yaml")["Resources"]["DestroyPipeline"]["Properties"]
    term = p["Stages"][3]["Actions"][0]["Configuration"]["EnvironmentVariables"]
    assert "#{DryRun.PLAN_SHA256}" in term and "#{DryRun.DEPLOYMENT_ID}" in term


def test_generator_in_sync():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(ROOT / "scripts/lib/gen_pipelines.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


USES = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)", re.M)


def test_github_actions_pinned_to_commit_shas():
    for wf in (ROOT / ".github/workflows").glob("*.yml"):
        for ref in USES.findall(wf.read_text()):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{wf.name}: {ref}"
