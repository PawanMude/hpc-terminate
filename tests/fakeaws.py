"""A small, stateful fake of the AWS APIs hpc-terminate uses. Every destructive call is recorded
and only changes this in-memory world. No test can reach real AWS (see conftest.py)."""
from __future__ import annotations

import base64
import copy
import json
from typing import Any, Dict, List

from hpcterm.common import canonical_json, sha256_hex
from hpcterm.manifest import LocalHmac, mac_message

ACCOUNT = "111122223333"
MANIFEST_KEY = LocalHmac(b"manifest-hmac-test-key", "manifest-key")
TEARDOWN_KEY = LocalHmac(b"teardown-hmac-test-key", "teardown-key")
DEPS = {"staging": "1a2b3c4d-1111-4222-8333-444455556666", "production": "9f8e7d6c-2222-4333-9444-555566667777"}


class NotFound(Exception):
    def __init__(self, msg):
        super().__init__(msg)
        self.response = {"Error": {"Code": "NotFound", "Message": msg}}


class Paginator:
    def __init__(self, fn):
        self.fn = fn

    def paginate(self, **kw):
        yield self.fn(**kw)


def tags(d: Dict[str, str]) -> List[Dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in d.items()]


class World:
    """In-memory AWS state for one or more deployments."""

    def __init__(self):
        self.account = ACCOUNT
        self.objects: Dict[str, bytes] = {}
        self.stacks: Dict[str, Dict[str, Any]] = {}      # stack_id -> stack
        self.fsx: Dict[str, Dict[str, Any]] = {}
        self.ec2: Dict[str, Dict[str, Any]] = {}         # id -> {type, tags, vpc, state}
        self.enis: List[Dict[str, Any]] = []
        self.clusters: Dict[str, Dict[str, Any]] = {}    # name -> {stack_id, fleet}
        self.tagged_extra: List[Dict[str, Any]] = []
        self.pipeline_state: Dict[str, Any] = {}
        self.destructive: List[str] = []
        self.fail: Dict[str, str] = {}                   # op -> message, to simulate failures
        self.interrupt_after: str = ""                   # op after which to raise KeyboardInterrupt

    # --------------------------------------------------------------- helpers
    def record(self, op: str) -> None:
        self.destructive.append(op)
        if op.split(":")[0] in self.fail:
            raise RuntimeError(self.fail[op.split(":")[0]])

    def after(self, op: str) -> None:
        if self.interrupt_after and op.startswith(self.interrupt_after):
            raise KeyboardInterrupt(f"simulated interruption after {op}")


def env_tags(env: str, dep: str) -> Dict[str, str]:
    return {"Project": "aws-hpc-parallelcluster", "DeploymentId": dep, "ManagedBy": "claude-code-automation",
            "CreatedByScript": "true", "Environment": env, "CreationDate": "2026-12-29T18:00:00Z"}


def build_deployment(world: World, env: str, dep: str = None, with_cluster: bool = True,
                     key: LocalHmac = MANIFEST_KEY) -> Dict[str, Any]:
    """Create a full deployment in the fake world and store its signed manifest. Returns the manifest."""
    dep = dep or DEPS[env]
    short = {"staging": "stg", "production": "prd"}[env]
    prefix = f"hpc-{short}-{dep[:8]}"
    t = env_tags(env, dep)
    h = dep[:8]
    ids = {
        "vpc": f"vpc-0{h}00000001", "pub": f"subnet-0{h}0000001", "prv": f"subnet-0{h}0000002",
        "igw": f"igw-0{h}00000001", "nat": f"nat-0{h}00000001", "eip": f"eipalloc-0{h}0001",
        "rtb1": f"rtb-0{h}00000001", "rtb2": f"rtb-0{h}00000002", "vpce": f"vpce-0{h}0000001",
        "csg": f"sg-0{h}00000001", "fsg": f"sg-0{h}00000002", "fs": f"fs-0{h}00000001",
        "head": f"i-0{h}00000001", "vol": f"vol-0{h}00000001",
    }

    def stack(key_, resources, extra_tags=None):
        sid = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/{prefix}-{key_}/{h}-{key_}"
        world.stacks[sid] = {"StackId": sid, "StackName": f"{prefix}-{key_}", "StackStatus": "CREATE_COMPLETE",
                             "Tags": tags({**t, **(extra_tags or {})}), "EnableTerminationProtection": True,
                             "resources": [{"LogicalResourceId": l, "PhysicalResourceId": p, "ResourceType": ty,
                                            "ResourceStatus": "CREATE_COMPLETE"} for l, p, ty in resources]}
        return sid

    net_res = [("Vpc", ids["vpc"], "AWS::EC2::VPC"), ("PublicSubnet", ids["pub"], "AWS::EC2::Subnet"),
               ("PrivateSubnet", ids["prv"], "AWS::EC2::Subnet"), ("InternetGateway", ids["igw"], "AWS::EC2::InternetGateway"),
               ("NatGateway", ids["nat"], "AWS::EC2::NatGateway"), ("NatEip", ids["eip"], "AWS::EC2::EIP"),
               ("PublicRouteTable", ids["rtb1"], "AWS::EC2::RouteTable"), ("PrivateRouteTable", ids["rtb2"], "AWS::EC2::RouteTable"),
               ("S3GatewayEndpoint", ids["vpce"], "AWS::EC2::VPCEndpoint"),
               ("LustreClientSecurityGroup", ids["csg"], "AWS::EC2::SecurityGroup"),
               ("PublicDefaultRoute", f"{prefix}-route-1", "AWS::EC2::Route")]
    fsx_res = [("FileSystem", ids["fs"], "AWS::FSx::FileSystem"), ("FsxSecurityGroup", ids["fsg"], "AWS::EC2::SecurityGroup"),
               ("FsxIngressClients988", f"sgr-0{h}0001", "AWS::EC2::SecurityGroupIngress")]
    mon_res = [("FsxFreeCapacityAlarm", f"{prefix}-fsx-free-capacity-low", "AWS::CloudWatch::Alarm"),
               ("DeploymentBudget", f"{prefix}-monthly", "AWS::Budgets::Budget")]
    sids = {"network": stack("network", net_res), "fsx": stack("fsx", fsx_res), "monitoring": stack("monitoring", mon_res)}
    for logical, pid, ty in net_res + fsx_res:
        if ty.startswith("AWS::EC2::") and ty not in ("AWS::EC2::Route", "AWS::EC2::SecurityGroupIngress"):
            world.ec2[pid] = {"type": ty, "tags": {**t, "Name": f"{prefix}-{logical}"}, "vpc": ids["vpc"], "state": "available"}
    world.fsx[ids["fs"]] = {"FileSystemId": ids["fs"], "OwnerId": ACCOUNT, "Lifecycle": "AVAILABLE", "VpcId": ids["vpc"],
                            "SubnetIds": [ids["prv"]], "NetworkInterfaceIds": [f"eni-0{h}fsx0001", f"eni-0{h}fsx0002"],
                            "ResourceARN": f"arn:aws:fsx:us-east-1:{ACCOUNT}:file-system/{ids['fs']}",
                            "LustreConfiguration": {"DeploymentType": "SCRATCH_2"}, "Tags": tags(t)}
    world.enis += [{"NetworkInterfaceId": f"eni-0{h}fsx0001", "VpcId": ids["vpc"], "InterfaceType": "interface",
                    "Description": f"ENI for Lustre file system {ids['fs']}", "RequesterManaged": True, "Groups": [{"GroupId": ids["fsg"]}]},
                   {"NetworkInterfaceId": f"eni-0{h}fsx0002", "VpcId": ids["vpc"], "InterfaceType": "interface",
                    "Description": f"ENI for Lustre file system {ids['fs']}", "RequesterManaged": True, "Groups": [{"GroupId": ids["fsg"]}]},
                   {"NetworkInterfaceId": f"eni-0{h}nat0001", "VpcId": ids["vpc"], "InterfaceType": "nat_gateway",
                    "Description": f"Interface for NAT Gateway {ids['nat']}", "RequesterManaged": True, "Groups": []}]

    cluster = {}
    resources = []
    if with_cluster:
        cname = f"{prefix}-cluster"
        csid = stack("cluster", [("HeadNode", ids["head"], "AWS::EC2::Instance")],
                     {"parallelcluster:version": "3.16.4"})
        world.stacks[csid]["Tags"] = tags({"Project": t["Project"], "DeploymentId": dep, "Environment": env,
                                           "parallelcluster:version": "3.16.4"})
        world.clusters[cname] = {"stack_id": csid, "fleet": "RUNNING"}
        world.ec2[ids["head"]] = {"type": "AWS::EC2::Instance", "vpc": ids["vpc"], "state": "running",
                                  "tags": {**t, "parallelcluster:cluster-name": cname, "parallelcluster:node-type": "HeadNode"}}
        world.ec2[ids["vol"]] = {"type": "AWS::EC2::Volume", "vpc": None, "state": "in-use",
                                 "tags": {**t, "parallelcluster:cluster-name": cname}}
        world.enis.append({"NetworkInterfaceId": f"eni-0{h}head001", "VpcId": ids["vpc"], "InterfaceType": "interface",
                           "Description": "", "RequesterManaged": False, "Attachment": {"InstanceId": ids["head"]},
                           "Groups": [{"GroupId": ids["csg"]}]})
        cluster = {"name": cname, "stack_id": csid, "head_node_instance_id": ids["head"], "compute_instance_ids": []}
        resources += [
            {"type": "AWS::ParallelCluster::Cluster", "id": cname, "logical_id": "Cluster", "stack": "cluster", "stack_id": csid,
             "created_at": "x", "ownership": "OWNED", "deletion_eligible": True, "deletion_phase": "cluster"},
            {"type": "AWS::EC2::Instance", "id": ids["head"], "logical_id": "HeadNode", "stack": "cluster", "stack_id": csid,
             "created_at": "x", "ownership": "OWNED", "deletion_eligible": True, "deletion_phase": "cluster"},
            {"type": "AWS::EC2::Volume", "id": ids["vol"], "logical_id": "RootVolume", "stack": "cluster", "stack_id": csid,
             "created_at": "x", "ownership": "OWNED", "deletion_eligible": True, "deletion_phase": "cluster"},
        ]
    phase = {"network": "network-stack", "fsx": "fsx-stack", "monitoring": "monitoring-stack"}
    for key_, res in (("network", net_res), ("fsx", fsx_res), ("monitoring", mon_res)):
        for logical, pid, ty in res:
            resources.append({"type": ty, "id": pid, "logical_id": logical, "stack": key_, "stack_id": sids[key_],
                              "created_at": "x", "ownership": "OWNED", "deletion_eligible": True,
                              "deletion_phase": "fsx-filesystem" if ty == "AWS::FSx::FileSystem" else phase[key_]})
    for tagged_id in [i for i in ids.values() if i in world.ec2 or i in world.fsx]:
        world.tagged_extra.append({"ResourceARN": f"arn:aws:ec2:us-east-1:{ACCOUNT}:thing/{tagged_id}", "Tags": tags(t)})

    m = {
        "schema_version": "1.0", "project": "aws-hpc-parallelcluster", "environment": env, "deployment_id": dep,
        "aws_account_id": ACCOUNT, "aws_region": "us-east-1", "source": {"repository": "PawanMude/hpc", "commit_sha": "0" * 40},
        "created_at": "2026-12-29T18:00:00Z", "tags": t,
        "stacks": {k: {"stack_name": world.stacks[v]["StackName"], "stack_id": v, "outputs": {}} for k, v in sids.items()},
        "network": {"vpc_id": ids["vpc"], "public_subnet_id": ids["pub"], "private_subnet_id": ids["prv"],
                    "internet_gateway_id": ids["igw"], "nat_gateway_id": ids["nat"], "nat_eip_allocation_id": ids["eip"],
                    "route_table_ids": [ids["rtb1"], ids["rtb2"]], "s3_gateway_endpoint_id": ids["vpce"],
                    "lustre_client_security_group_id": ids["csg"]},
        "fsx": {"file_system_id": ids["fs"], "arn": f"arn:aws:fsx:us-east-1:{ACCOUNT}:file-system/{ids['fs']}",
                "security_group_id": ids["fsg"], "subnet_ids": [ids["prv"]], "vpc_id": ids["vpc"], "deployment_type": "SCRATCH_2",
                "storage_capacity_gib": 1200, "mount_dir": "/fsx"},
        "cluster": cluster, "resources": resources,
        "phase_dependencies": {}, "protected_resources": [], "cost_estimate": {"hourly_usd": 0.8779, "monthly_usd": 640.85},
    }
    store_manifest(world, m, key)
    return m


def store_manifest(world: World, m: Dict[str, Any], key: LocalHmac = MANIFEST_KEY) -> str:
    body = canonical_json(m)
    digest = sha256_hex(body)
    msg = mac_message(m["environment"], m["deployment_id"], digest)
    base = f"manifests/{m['environment']}/{m['deployment_id']}"
    world.objects[f"{base}/manifest.json"] = body
    world.objects[f"{base}/manifest.json.sha256"] = digest.encode()
    world.objects[f"{base}/manifest.json.sig.json"] = json.dumps(
        {"algorithm": "HMAC_SHA_256", "key_id": key.key_id, "message": msg.decode(),
         "mac_b64": base64.b64encode(key.generate_mac(msg)).decode()}).encode()
    world.objects[f"manifests/{m['environment']}/current.json"] = json.dumps(
        {"environment": m["environment"], "deployment_id": m["deployment_id"], "manifest_key": f"{base}/manifest.json",
         "sha256": digest}).encode()
    return digest


# ======================================================================= clients
class Base:
    def __init__(self, world: World):
        self.w = world

    class exceptions:  # noqa: N801 - mimic boto3
        class KMSInvalidMacException(Exception):
            pass


class STS(Base):
    def get_caller_identity(self):
        return {"Account": self.w.account}


class S3(Base):
    def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.w.objects:
            raise NotFound(f"NoSuchKey {Key}")

        class Body:
            def __init__(self, b):
                self.b = b

            def read(self):
                return self.b
        return {"Body": Body(self.w.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType=None):  # noqa: N803
        self.w.objects[Key] = Body if isinstance(Body, bytes) else Body.encode()
        return {}


class KMS(Base):
    def verify_mac(self, KeyId, Message, Mac, MacAlgorithm):  # noqa: N803
        return {"MacValid": MANIFEST_KEY.verify_mac(Message, Mac) if KeyId == "manifest-key" else TEARDOWN_KEY.verify_mac(Message, Mac)}

    def generate_mac(self, KeyId, Message, MacAlgorithm):  # noqa: N803
        if KeyId != "teardown-key":
            raise PermissionError("termination may only sign with the teardown key")
        return {"Mac": TEARDOWN_KEY.generate_mac(Message)}


class CFN(Base):
    def _get(self, name):
        for s in self.w.stacks.values():
            if s["StackId"] == name or (s["StackName"] == name and s["StackStatus"] != "DELETE_COMPLETE"):
                return s
        raise NotFound(f"Stack with id {name} does not exist")

    def describe_stacks(self, StackName):  # noqa: N803
        s = self._get(StackName)
        return {"Stacks": [{k: v for k, v in s.items() if k != "resources"}]}

    def get_paginator(self, name):
        if name == "list_stack_resources":
            return Paginator(lambda StackName: {"StackResourceSummaries": list(self._get(StackName)["resources"])})
        if name == "list_stacks":
            return Paginator(lambda **kw: {"StackSummaries": [{"StackId": s["StackId"], "StackName": s["StackName"],
                                                               "StackStatus": s["StackStatus"]} for s in self.w.stacks.values()]})
        raise AssertionError(name)

    def update_termination_protection(self, StackName, EnableTerminationProtection):  # noqa: N803
        self.w.record(f"update_termination_protection:{StackName}")
        self._get(StackName)["EnableTerminationProtection"] = EnableTerminationProtection

    def delete_stack(self, StackName):  # noqa: N803
        self.w.record(f"delete_stack:{StackName}")
        s = self._get(StackName)
        if s["EnableTerminationProtection"]:
            raise RuntimeError("termination protection is enabled")
        for r in s["resources"]:
            pid = r["PhysicalResourceId"]
            if r["ResourceType"] == "AWS::FSx::FileSystem":
                continue  # DeletionPolicy: Retain
            self.w.ec2.pop(pid, None)
            self.w.enis = [e for e in self.w.enis if not (r["ResourceType"] == "AWS::EC2::NatGateway" and pid in e.get("Description", ""))]
            self.w.tagged_extra = [t for t in self.w.tagged_extra if pid not in t["ResourceARN"]]
        s["StackStatus"] = "DELETE_COMPLETE"
        self.w.after(f"delete_stack:{StackName}")


class FSX(Base):
    def describe_file_systems(self, FileSystemIds):  # noqa: N803
        out = [copy.deepcopy(self.w.fsx[i]) for i in FileSystemIds if i in self.w.fsx]
        if not out:
            raise NotFound("FileSystemNotFound")
        return {"FileSystems": out}

    def delete_file_system(self, FileSystemId):  # noqa: N803
        self.w.record(f"delete_file_system:{FileSystemId}")
        fs = self.w.fsx.pop(FileSystemId)
        self.w.enis = [e for e in self.w.enis if e["NetworkInterfaceId"] not in fs["NetworkInterfaceIds"]]
        self.w.tagged_extra = [t for t in self.w.tagged_extra if FileSystemId not in t["ResourceARN"]]
        self.w.after(f"delete_file_system:{FileSystemId}")
        return {}


class EC2(Base):
    def _describe(self, ids, key, id_field):
        out = []
        for i in ids:
            r = self.w.ec2.get(i)
            if r:
                out.append({id_field: i, "Tags": tags(r["tags"]), "VpcId": r.get("vpc"), "State": r["state"]})
        if not out:
            raise NotFound(f"Invalid{key}ID.NotFound")
        return {key: out}

    def describe_vpcs(self, VpcIds):  # noqa: N803
        return self._describe(VpcIds, "Vpcs", "VpcId")

    def describe_subnets(self, SubnetIds):  # noqa: N803
        return self._describe(SubnetIds, "Subnets", "SubnetId")

    def describe_security_groups(self, GroupIds):  # noqa: N803
        return self._describe(GroupIds, "SecurityGroups", "GroupId")

    def describe_internet_gateways(self, InternetGatewayIds):  # noqa: N803
        return self._describe(InternetGatewayIds, "InternetGateways", "InternetGatewayId")

    def describe_nat_gateways(self, NatGatewayIds):  # noqa: N803
        return self._describe(NatGatewayIds, "NatGateways", "NatGatewayId")

    def describe_route_tables(self, RouteTableIds):  # noqa: N803
        return self._describe(RouteTableIds, "RouteTables", "RouteTableId")

    def describe_vpc_endpoints(self, VpcEndpointIds):  # noqa: N803
        return self._describe(VpcEndpointIds, "VpcEndpoints", "VpcEndpointId")

    def describe_volumes(self, VolumeIds):  # noqa: N803
        return self._describe(VolumeIds, "Volumes", "VolumeId")

    def describe_addresses(self, AllocationIds=None, PublicIps=None):  # noqa: N803
        ids = AllocationIds or PublicIps
        out = [{"AllocationId": i, "Tags": tags(self.w.ec2[i]["tags"])} for i in ids if i in self.w.ec2]
        if not out:
            raise NotFound("InvalidAllocationID.NotFound")
        return {"Addresses": out}

    def describe_instances(self, InstanceIds=None, Filters=None):  # noqa: N803
        insts = []
        for i, r in self.w.ec2.items():
            if r["type"] != "AWS::EC2::Instance" or r["state"] == "terminated":
                continue
            if InstanceIds and i not in InstanceIds:
                continue
            if Filters and r["vpc"] not in Filters[0]["Values"]:
                continue
            insts.append({"InstanceId": i, "State": {"Name": r["state"]}, "Tags": tags(r["tags"]), "VpcId": r["vpc"]})
        if InstanceIds and not insts:
            raise NotFound("InvalidInstanceID.NotFound")
        return {"Reservations": [{"Instances": insts}]}

    def get_paginator(self, name):
        if name == "describe_instances":
            return Paginator(lambda **kw: self.describe_instances(**kw))
        if name == "describe_network_interfaces":
            return Paginator(lambda Filters: {"NetworkInterfaces": [
                copy.deepcopy(e) for e in self.w.enis if e["VpcId"] in Filters[0]["Values"]]})
        raise AssertionError(name)


class Tagging(Base):
    def get_paginator(self, name):
        return Paginator(lambda TagFilters: {"ResourceTagMappingList": list(self.w.tagged_extra)})


class CodePipeline(Base):
    def get_pipeline_state(self, name):
        return copy.deepcopy(self.w.pipeline_state) or {"pipelineName": name, "stageStates": []}


def factory(world: World):
    table = {"sts": STS, "s3": S3, "kms": KMS, "cloudformation": CFN, "fsx": FSX, "ec2": EC2,
             "resourcegroupstaggingapi": Tagging, "codepipeline": CodePipeline}
    return lambda service: table[service](world)


class FakePcluster:
    """Stands in for the pcluster CLI subprocess."""

    def __init__(self, world: World):
        self.w = world

    def __call__(self, argv):
        import subprocess
        cmd, name = argv[1], argv[argv.index("-n") + 1]
        c = self.w.clusters.get(name)

        def ok(obj):
            return subprocess.CompletedProcess(argv, 0, json.dumps(obj), "")
        if cmd == "describe-cluster":
            if not c:
                return subprocess.CompletedProcess(argv, 1, "", f"Cluster {name} does not exist")
            return ok({"clusterName": name, "clusterStatus": "CREATE_COMPLETE", "cloudformationStackArn": c["stack_id"]})
        if cmd == "describe-compute-fleet":
            return ok({"status": c["fleet"]})
        if cmd == "update-compute-fleet":
            self.w.record(f"pcluster-update-compute-fleet:{name}")
            c["fleet"] = "STOPPED"
            return ok({"status": "STOP_REQUESTED"})
        if cmd == "delete-cluster":
            self.w.record(f"pcluster-delete-cluster:{name}")
            if "pcluster-delete-cluster" in self.w.fail:
                return subprocess.CompletedProcess(argv, 1, "", self.w.fail["pcluster-delete-cluster"])
            stack = next(s for s in self.w.stacks.values() if s["StackId"] == c["stack_id"])
            stack["StackStatus"] = "DELETE_COMPLETE"
            gone = [i for i, r in self.w.ec2.items() if r["tags"].get("parallelcluster:cluster-name") == name]
            for i in gone:
                del self.w.ec2[i]
            self.w.enis = [e for e in self.w.enis if (e.get("Attachment") or {}).get("InstanceId") not in gone]
            self.w.tagged_extra = [t for t in self.w.tagged_extra if not any(g in t["ResourceARN"] for g in gone)]
            del self.w.clusters[name]
            self.w.after("pcluster-delete-cluster")
            return ok({"cluster": {"clusterStatus": "DELETE_IN_PROGRESS"}})
        raise AssertionError(cmd)
