"""Read-only discovery of what actually exists for one deployment, plus anything that only
looks similar. Uses GuardedClients, so it cannot modify anything even by mistake.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .common import PROJECT, get_logger, tags_dict

log = get_logger("hpcterm.discovery")

# CloudFormation type -> (ec2 describe operation, id parameter, result key, id field, tags field, state check)
EC2_DESCRIBE = {
    "AWS::EC2::VPC": ("describe_vpcs", "VpcIds", "Vpcs", "VpcId"),
    "AWS::EC2::Subnet": ("describe_subnets", "SubnetIds", "Subnets", "SubnetId"),
    "AWS::EC2::SecurityGroup": ("describe_security_groups", "GroupIds", "SecurityGroups", "GroupId"),
    "AWS::EC2::InternetGateway": ("describe_internet_gateways", "InternetGatewayIds", "InternetGateways", "InternetGatewayId"),
    "AWS::EC2::NatGateway": ("describe_nat_gateways", "NatGatewayIds", "NatGateways", "NatGatewayId"),
    "AWS::EC2::RouteTable": ("describe_route_tables", "RouteTableIds", "RouteTables", "RouteTableId"),
    "AWS::EC2::VPCEndpoint": ("describe_vpc_endpoints", "VpcEndpointIds", "VpcEndpoints", "VpcEndpointId"),
    "AWS::EC2::Instance": ("describe_instances", "InstanceIds", "Reservations", "InstanceId"),
    "AWS::EC2::Volume": ("describe_volumes", "VolumeIds", "Volumes", "VolumeId"),
}
GONE_STATES = {"deleted", "deleting", "terminated", "shutting-down", "failed"}


def _not_found(exc: Exception) -> bool:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
    text = f"{code} {exc}"
    return any(s in text for s in ("NotFound", "does not exist", "not found", "FileSystemNotFound", "ClusterNotFound"))


class Discovery:
    def __init__(self, clients, manifest: Dict[str, Any], cfg: Dict[str, Any]):
        self.c = clients
        self.m = manifest
        self.cfg = cfg

    # ------------------------------------------------------------------ helpers
    def _stack(self, stack_id: str) -> Dict[str, Any]:
        cfn = self.c["cloudformation"]
        try:
            s = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
        except Exception as exc:  # noqa: BLE001
            if _not_found(exc):
                return {"exists": False, "stack_id": stack_id}
            raise
        if s["StackStatus"] == "DELETE_COMPLETE":
            return {"exists": False, "stack_id": s["StackId"], "status": "DELETE_COMPLETE"}
        resources = {}
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=s["StackId"]):
            for r in page["StackResourceSummaries"]:
                if r.get("PhysicalResourceId"):
                    resources[r["PhysicalResourceId"]] = {"logical_id": r["LogicalResourceId"], "type": r["ResourceType"],
                                                          "status": r["ResourceStatus"]}
        return {"exists": True, "stack_id": s["StackId"], "name": s["StackName"], "status": s["StackStatus"],
                "tags": tags_dict(s.get("Tags")), "termination_protection": bool(s.get("EnableTerminationProtection")),
                "resources": resources}

    def _ec2_resource(self, rtype: str, rid: str) -> Optional[Dict[str, Any]]:
        op, param, key, id_field = EC2_DESCRIBE[rtype]
        try:
            resp = getattr(self.c["ec2"], op)(**{param: [rid]})
        except Exception as exc:  # noqa: BLE001
            if _not_found(exc):
                return None
            raise
        items = resp.get(key, [])
        if key == "Reservations":
            items = [i for r in items for i in r.get("Instances", [])]
        for item in items:
            if item.get(id_field) == rid:
                state = item.get("State")
                state = state.get("Name") if isinstance(state, dict) else state
                if str(state).lower() in GONE_STATES:
                    return None
                return {"id": rid, "tags": tags_dict(item.get("Tags")), "state": state,
                        "vpc_id": item.get("VpcId")}
        return None

    def _eip(self, alloc: str) -> Optional[Dict[str, Any]]:
        # CloudFormation records an EIP's physical ID as its public IP; the manifest may hold either.
        key = "AllocationIds" if alloc.startswith("eipalloc-") else "PublicIps"
        try:
            addrs = self.c["ec2"].describe_addresses(**{key: [alloc]}).get("Addresses", [])
        except Exception as exc:  # noqa: BLE001
            if _not_found(exc):
                return None
            raise
        return {"id": alloc, "tags": tags_dict(addrs[0].get("Tags")),
                "association_id": addrs[0].get("AssociationId")} if addrs else None

    # ------------------------------------------------------------------ main
    def run(self) -> Dict[str, Any]:
        m = self.m
        inv: Dict[str, Any] = {"deployment_id": m["deployment_id"], "environment": m["environment"]}
        inv["caller_account"] = self.c["sts"].get_caller_identity()["Account"]
        inv["region"] = self.c.region

        inv["stacks"] = {k: self._stack(v["stack_id"]) for k, v in m["stacks"].items()}
        cluster = m.get("cluster") or {}
        if cluster.get("stack_id"):
            inv["stacks"]["cluster"] = self._stack(cluster["stack_id"])

        # FSx file system: exact ID only.
        fs_id = m["fsx"]["file_system_id"]
        try:
            fss = self.c["fsx"].describe_file_systems(FileSystemIds=[fs_id]).get("FileSystems", [])
        except Exception as exc:  # noqa: BLE001
            if not _not_found(exc):
                raise
            fss = []
        if fss and fss[0].get("Lifecycle") != "DELETING":
            fs = fss[0]
            inv["fsx"] = {"exists": True, "id": fs["FileSystemId"], "arn": fs.get("ResourceARN"),
                          "owner_id": fs.get("OwnerId"), "lifecycle": fs.get("Lifecycle"), "vpc_id": fs.get("VpcId"),
                          "subnet_ids": fs.get("SubnetIds", []), "network_interface_ids": fs.get("NetworkInterfaceIds", []),
                          "deployment_type": fs.get("LustreConfiguration", {}).get("DeploymentType"),
                          "tags": tags_dict(fs.get("Tags"))}
        else:
            inv["fsx"] = {"exists": False, "id": fs_id,
                          "lifecycle": fss[0].get("Lifecycle") if fss else None}

        # Every manifest EC2 resource, by exact ID.
        inv["resources"] = {}
        for r in m["resources"]:
            if r["type"] in EC2_DESCRIBE:
                found = self._ec2_resource(r["type"], r["id"])
            elif r["type"] == "AWS::EC2::EIP":
                found = self._eip(r["id"])
            else:
                found = None  # existence decided by stack membership (rules, routes, alarms, ...)
            inv["resources"][r["id"]] = found

        # Everything living in the deployment's VPC (to find unexpected dependencies).
        vpc_id = m["network"]["vpc_id"]
        inv["vpc_instances"], inv["vpc_enis"] = [], []
        if inv["resources"].get(vpc_id):
            ec2 = self.c["ec2"]
            for page in ec2.get_paginator("describe_instances").paginate(
                    Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
                for res in page.get("Reservations", []):
                    for i in res.get("Instances", []):
                        if i.get("State", {}).get("Name") not in ("terminated",):
                            inv["vpc_instances"].append({"id": i["InstanceId"], "state": i["State"]["Name"],
                                                         "tags": tags_dict(i.get("Tags"))})
            for page in ec2.get_paginator("describe_network_interfaces").paginate(
                    Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
                for eni in page.get("NetworkInterfaces", []):
                    inv["vpc_enis"].append({
                        "id": eni["NetworkInterfaceId"], "type": eni.get("InterfaceType", "interface"),
                        "description": eni.get("Description", ""), "requester_id": eni.get("RequesterId", ""),
                        "requester_managed": bool(eni.get("RequesterManaged")),
                        "instance_id": (eni.get("Attachment") or {}).get("InstanceId"),
                        "groups": [g["GroupId"] for g in eni.get("Groups", [])], "tags": tags_dict(eni.get("TagSet"))})

        # Look-alikes: anything carrying the Project tag, and stacks with this environment's prefix.
        inv["tagged"] = []
        for page in self.c["resourcegroupstaggingapi"].get_paginator("get_resources").paginate(
                TagFilters=[{"Key": "Project", "Values": [PROJECT]}]):
            for item in page.get("ResourceTagMappingList", []):
                inv["tagged"].append({"arn": item["ResourceARN"], "tags": tags_dict(item.get("Tags"))})
        inv["lookalike_stacks"] = []
        prefix = self.cfg["env"]["stack_prefix"]
        manifest_stack_ids = {s["stack_id"] for s in inv["stacks"].values()}
        for page in self.c["cloudformation"].get_paginator("list_stacks").paginate():
            for s in page.get("StackSummaries", []):
                if s["StackStatus"] == "DELETE_COMPLETE" or s["StackId"] in manifest_stack_ids:
                    continue
                if s["StackName"].startswith(prefix) or s["StackName"].startswith("hpc-"):
                    inv["lookalike_stacks"].append({"name": s["StackName"], "stack_id": s["StackId"],
                                                    "status": s["StackStatus"]})
        log.info("discovered %d manifest resources, %d instances and %d ENIs in VPC, %d project-tagged, %d look-alike stacks",
                 len(inv["resources"]), len(inv["vpc_instances"]), len(inv["vpc_enis"]), len(inv["tagged"]),
                 len(inv["lookalike_stacks"]))
        return inv
