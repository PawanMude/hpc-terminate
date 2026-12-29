"""Run the real boto3 code path (discovery, KMS VerifyMac, S3 registry) against moto.

This proves the API calls and parameter names hpc-terminate uses are accepted by boto3/moto and
that a dry run over real-shaped responses makes zero destructive calls. Nothing reaches AWS.
"""
import base64
import json

import boto3
import pytest
from moto import mock_aws

from hpcterm import config
from hpcterm.awsapi import GuardedClients
from hpcterm.common import canonical_json, sha256_hex
from hpcterm.engine import Engine
from hpcterm.manifest import KmsVerifier, mac_message

DEP = "1a2b3c4d-1111-4222-8333-444455556666"
TAGS = {"Project": "aws-hpc-parallelcluster", "DeploymentId": DEP, "ManagedBy": "claude-code-automation",
        "CreatedByScript": "true", "Environment": "staging", "CreationDate": "2026-12-29T18:00:00Z"}
TEMPLATE = {
    "Resources": {
        "Vpc": {"Type": "AWS::EC2::VPC", "Properties": {"CidrBlock": "10.20.0.0/16",
                "Tags": [{"Key": k, "Value": v} for k, v in TAGS.items()]}},
        "PrivateSubnet": {"Type": "AWS::EC2::Subnet", "Properties": {"VpcId": {"Ref": "Vpc"}, "CidrBlock": "10.20.16.0/20",
                          "AvailabilityZone": "us-east-1a", "Tags": [{"Key": k, "Value": v} for k, v in TAGS.items()]}},
        "LustreClientSecurityGroup": {"Type": "AWS::EC2::SecurityGroup", "Properties": {
            "GroupDescription": "lustre clients", "VpcId": {"Ref": "Vpc"},
            "Tags": [{"Key": k, "Value": v} for k, v in TAGS.items()]}},
    },
    "Outputs": {"VpcId": {"Value": {"Ref": "Vpc"}}, "PrivateSubnetId": {"Value": {"Ref": "PrivateSubnet"}},
                "LustreClientSecurityGroupId": {"Value": {"Ref": "LustreClientSecurityGroup"}}},
}


@pytest.fixture
def aws():
    with mock_aws():
        yield


def _hmac_key(kms):
    try:
        return kms.create_key(KeySpec="HMAC_256", KeyUsage="GENERATE_VERIFY_MAC")["KeyMetadata"]["Arn"]
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"moto lacks HMAC keys: {exc}")


def test_dry_run_over_boto3_is_read_only(aws):
    r = "us-east-1"
    s3, kms, cfn, sts = (boto3.client(s, region_name=r) for s in ("s3", "kms", "cloudformation", "sts"))
    account = sts.get_caller_identity()["Account"]
    s3.create_bucket(Bucket="registry-test")
    key = _hmac_key(kms)
    sid = cfn.create_stack(StackName="hpc-stg-1a2b3c4d-network", TemplateBody=json.dumps(TEMPLATE),
                           Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])["StackId"]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in cfn.describe_stacks(StackName=sid)["Stacks"][0]["Outputs"]}
    res = {x["LogicalResourceId"]: x for x in cfn.list_stack_resources(StackName=sid)["StackResourceSummaries"]}
    fs_id = "fs-0aaaaaaaaaaaaaaa1"
    m = {
        "schema_version": "1.0", "project": "aws-hpc-parallelcluster", "environment": "staging", "deployment_id": DEP,
        "aws_account_id": account, "aws_region": r, "source": {"repository": "PawanMude/hpc", "commit_sha": "0" * 40},
        "created_at": TAGS["CreationDate"], "tags": TAGS,
        "stacks": {"network": {"stack_name": "hpc-stg-1a2b3c4d-network", "stack_id": sid, "outputs": outputs},
                   "fsx": {"stack_name": "hpc-stg-1a2b3c4d-fsx", "stack_id": f"arn:aws:cloudformation:{r}:{account}:stack/hpc-stg-1a2b3c4d-fsx/x"}},
        "network": {"vpc_id": outputs["VpcId"]},
        "fsx": {"file_system_id": fs_id, "arn": f"arn:aws:fsx:{r}:{account}:file-system/{fs_id}", "security_group_id": "sg-x",
                "subnet_ids": [outputs["PrivateSubnetId"]], "vpc_id": outputs["VpcId"], "deployment_type": "SCRATCH_2",
                "storage_capacity_gib": 1200},
        "cluster": {},
        "resources": [{"type": x["ResourceType"], "id": x["PhysicalResourceId"], "logical_id": lid, "stack": "network",
                       "stack_id": sid, "created_at": "x", "ownership": "OWNED", "deletion_eligible": True,
                       "deletion_phase": "network-stack"} for lid, x in res.items()]
                     + [{"type": "AWS::FSx::FileSystem", "id": fs_id, "logical_id": "FileSystem", "stack": "fsx",
                         "stack_id": "x", "created_at": "x", "ownership": "OWNED", "deletion_eligible": True,
                         "deletion_phase": "fsx-filesystem"}],
        "phase_dependencies": {}, "protected_resources": [], "cost_estimate": {"hourly_usd": 0.88},
    }
    body = canonical_json(m)
    digest = sha256_hex(body)
    msg = mac_message("staging", DEP, digest)
    mac = kms.generate_mac(KeyId=key, Message=msg, MacAlgorithm="HMAC_SHA_256")["Mac"]
    base = f"manifests/staging/{DEP}"
    s3.put_object(Bucket="registry-test", Key=f"{base}/manifest.json", Body=body)
    s3.put_object(Bucket="registry-test", Key=f"{base}/manifest.json.sha256", Body=digest.encode())
    s3.put_object(Bucket="registry-test", Key=f"{base}/manifest.json.sig.json", Body=json.dumps(
        {"algorithm": "HMAC_SHA_256", "message": msg.decode(), "mac_b64": base64.b64encode(mac).decode()}).encode())
    s3.put_object(Bucket="registry-test", Key="manifests/staging/current.json", Body=json.dumps(
        {"environment": "staging", "deployment_id": DEP, "manifest_key": f"{base}/manifest.json", "sha256": digest}).encode())

    clients = GuardedClients(lambda svc: boto3.client(svc, region_name=r), mode=GuardedClients.READ_ONLY)
    eng = Engine("staging", config.load("staging"), clients, "registry-test", KmsVerifier(clients["kms"], key))
    result = eng.dry_run()
    assert clients.destructive_calls() == []
    items = {i["id"]: i for i in result["classification"]["items"]}
    assert items[outputs["VpcId"]]["status"] == "OWNED"
    assert items[outputs["LustreClientSecurityGroupId"]]["status"] == "OWNED"
    assert items[fs_id]["status"] == "MISSING"            # never created in this test world
    assert result["plan"]["phases"][-1]["action"] == "execute"
    # the plan was written only under teardown/
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket="registry-test")["Contents"]]
    assert f"teardown/staging/{DEP}/dry-run/plan.json" in keys
