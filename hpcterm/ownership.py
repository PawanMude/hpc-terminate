"""Ownership classification: OWNED, PROTECTED, UNKNOWN or MISSING.

A resource is OWNED only when ALL of these hold:
  1. its exact ID or ARN is in the verified manifest;
  2. its DeploymentId tag (where the resource type supports tags) equals the manifest UUID;
  3. the AWS account matches the manifest and the current caller;
  4. the Region is us-east-1 and matches the manifest;
  5. creation evidence: it is a live resource of the exact CloudFormation stack ID recorded in the
     manifest (or, for cluster nodes, carries the recorded ParallelCluster cluster name);
  6. ownership metadata (Project, Environment, ManagedBy, CreatedByScript) matches where supported;
  7. nothing marks it as shared, protected or externally managed.
Names and tags alone never prove ownership. Anything unproven is preserved and reported.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from .common import MISSING, OWNED, PROJECT, PROTECTED, REGION, UNKNOWN

TAGGABLE = {"AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::SecurityGroup", "AWS::EC2::InternetGateway",
            "AWS::EC2::NatGateway", "AWS::EC2::RouteTable", "AWS::EC2::VPCEndpoint", "AWS::EC2::EIP",
            "AWS::FSx::FileSystem", "AWS::EC2::Instance", "AWS::EC2::Volume"}
OWNERSHIP_TAGS = ("Project", "DeploymentId", "Environment", "ManagedBy", "CreatedByScript")


def _arn_parts(arn: str) -> Dict[str, str]:
    p = (arn or "").split(":")
    return {"region": p[3] if len(p) > 3 else "", "account": p[4] if len(p) > 4 else ""}


class Classifier:
    def __init__(self, manifest: Dict[str, Any], inventory: Dict[str, Any], cfg: Dict[str, Any]):
        self.m, self.inv, self.cfg = manifest, inventory, cfg
        self.dep, self.env = manifest["deployment_id"], manifest["environment"]
        prot = cfg.get("protected", {})
        self.protective_tags: Dict[str, str] = prot.get("protective_tags", {})
        self.protected_ids: Set[str] = set(prot.get("resource_ids", []))
        self.protected_stack_prefixes = tuple(prot.get("stack_name_prefixes", []))
        self.expected_tags = {"Project": PROJECT, "DeploymentId": self.dep, "Environment": self.env,
                              "ManagedBy": "claude-code-automation", "CreatedByScript": "true"}

    # ------------------------------------------------------------------ building blocks
    def _protective(self, rid: str, tags: Dict[str, str]) -> Optional[str]:
        if rid in self.protected_ids:
            return "listed in protected resource_ids"
        for k, v in self.protective_tags.items():
            if tags.get(k, "").lower() == v.lower():
                return f"tagged {k}={tags.get(k)} (shared or protected)"
        return None

    def _tag_problems(self, tags: Dict[str, str]) -> List[str]:
        problems = []
        for k in OWNERSHIP_TAGS:
            if tags.get(k) != self.expected_tags[k]:
                problems.append(f"tag {k}={tags.get(k)!r}, expected {self.expected_tags[k]!r}")
        return problems

    def _context_problems(self) -> List[str]:
        p = []
        if str(self.inv.get("caller_account")) != str(self.m["aws_account_id"]):
            p.append("account mismatch")
        if self.inv.get("region") != REGION or self.m["aws_region"] != REGION:
            p.append("region mismatch")
        return p

    def stack_status(self, key: str) -> Dict[str, Any]:
        """Ownership of a whole stack recorded in the manifest."""
        rec = self.m["stacks"].get(key) if key != "cluster" else {"stack_id": (self.m.get("cluster") or {}).get("stack_id"),
                                                                     "stack_name": (self.m.get("cluster") or {}).get("name")}
        live = self.inv["stacks"].get(key, {"exists": False})
        out = {"key": key, "stack_id": rec.get("stack_id") if rec else None, "reasons": []}
        if not rec or not rec.get("stack_id"):
            out.update(status=MISSING, reasons=["not recorded in manifest"])
            return out
        if not live.get("exists"):
            out.update(status=MISSING, reasons=["stack no longer exists"])
            return out
        reasons = list(self._context_problems())
        if live["stack_id"] != rec["stack_id"]:
            reasons.append("live stack ID differs from the manifest (same name, different stack)")
        arn = _arn_parts(live["stack_id"])
        if arn["account"] != str(self.m["aws_account_id"]) or arn["region"] != REGION:
            reasons.append("stack ARN account/region mismatch")
        if not live.get("name", "").startswith(self.cfg["env"]["stack_prefix"]):
            reasons.append(f"stack name does not start with {self.cfg['env']['stack_prefix']}")
        if self.protected_stack_prefixes and live.get("name", "").startswith(self.protected_stack_prefixes):
            out.update(status=PROTECTED, reasons=["protected control-plane stack"])
            return out
        prot = self._protective(live["stack_id"], live.get("tags", {}))
        if prot:
            out.update(status=PROTECTED, reasons=[prot])
            return out
        tag_keys = ("Project", "DeploymentId", "Environment") if key == "cluster" else OWNERSHIP_TAGS
        for k in tag_keys:
            if live.get("tags", {}).get(k) != self.expected_tags[k]:
                reasons.append(f"stack tag {k}={live.get('tags', {}).get(k)!r}")
        out.update(status=UNKNOWN if reasons else OWNED, reasons=reasons or ["exact stack ID, tags, account and region match"])
        return out

    # ------------------------------------------------------------------ manifest resources
    def classify_resource(self, r: Dict[str, Any], stacks: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        rid, rtype = r["id"], r["type"]
        item = {"id": rid, "type": rtype, "phase": r["deletion_phase"], "stack": r["stack"], "reasons": [], "evidence": {}}
        if rtype == "AWS::FSx::FileSystem":
            return self._classify_fsx(item)
        if rtype == "AWS::ParallelCluster::Cluster":
            st = stacks.get("cluster", {"status": MISSING, "reasons": ["no cluster stack"]})
            live = self.inv["stacks"].get("cluster", {})
            if st["status"] == OWNED and live.get("name") != rid:
                st = {**st, "status": UNKNOWN, "reasons": ["cluster stack name differs from cluster name"]}
            item.update(status=st["status"], reasons=st["reasons"])
            return item
        if rtype in ("AWS::EC2::Instance", "AWS::EC2::Volume") and r["stack"] == "cluster":
            found = self.inv["resources"].get(rid)
            if not found:
                item.update(status=MISSING, reasons=["not found (terminated)"])
                return item
            problems = [p for p in self._tag_problems(found["tags"]) if not p.startswith(("tag ManagedBy", "tag CreatedByScript"))]
            if rtype == "AWS::EC2::Instance" and found["tags"].get("parallelcluster:cluster-name") != self.m["cluster"].get("name"):
                problems.append("instance is not tagged with the recorded cluster name")
            prot = self._protective(rid, found["tags"])
            if prot:
                item.update(status=PROTECTED, reasons=[prot])
            else:
                item.update(status=UNKNOWN if problems else OWNED,
                            reasons=problems or ["cluster node: tags and cluster name match (deleted by ParallelCluster)"])
            return item

        st = stacks.get(r["stack"], {"status": MISSING})
        live_stack = self.inv["stacks"].get(r["stack"], {})
        if st["status"] == MISSING:
            item.update(status=MISSING, reasons=["owning stack no longer exists"])
            return item
        if st["status"] != OWNED:
            item.update(status=st["status"], reasons=[f"owning stack is {st['status']}"] + st["reasons"])
            return item
        member = live_stack.get("resources", {}).get(rid)
        if not member:
            item.update(status=MISSING if self.inv["resources"].get(rid) is None else UNKNOWN,
                        reasons=["not a live resource of the recorded stack"])
            return item
        reasons = []
        if member["logical_id"] != r["logical_id"]:
            reasons.append(f"logical ID {member['logical_id']} differs from manifest {r['logical_id']}")
        item["evidence"]["stack_member"] = f"{live_stack['stack_id']}#{member['logical_id']}"
        if rtype in TAGGABLE:
            found = self.inv["resources"].get(rid)
            if found is None:
                item.update(status=MISSING, reasons=["stack member no longer exists"])
                return item
            prot = self._protective(rid, found["tags"])
            if prot:
                item.update(status=PROTECTED, reasons=[prot])
                return item
            reasons += self._tag_problems(found["tags"])
        item.update(status=UNKNOWN if reasons else OWNED,
                    reasons=reasons or ["exact ID, stack membership, tags, account and region match"])
        return item

    def _classify_fsx(self, item: Dict[str, Any]) -> Dict[str, Any]:
        fs, mf = self.inv["fsx"], self.m["fsx"]
        if not fs.get("exists"):
            item.update(status=MISSING, reasons=[f"file system not found (lifecycle {fs.get('lifecycle')})"])
            return item
        reasons = list(self._context_problems())
        if fs["id"] != mf["file_system_id"]:
            reasons.append("file-system ID differs")
        if fs.get("arn") and fs["arn"] != mf["arn"]:
            reasons.append(f"ARN {fs['arn']} differs from manifest {mf['arn']}")
        if fs.get("owner_id") and str(fs["owner_id"]) != str(self.m["aws_account_id"]):
            reasons.append("file system owned by another account")
        if fs.get("vpc_id") != mf["vpc_id"]:
            reasons.append("file system is in a different VPC")
        if sorted(fs.get("subnet_ids", [])) != sorted(mf["subnet_ids"]):
            reasons.append("file system subnets differ from the manifest")
        prot = self._protective(fs["id"], fs.get("tags", {}))
        if prot:
            item.update(status=PROTECTED, reasons=[prot])
            return item
        reasons += self._tag_problems(fs.get("tags", {}))
        fsx_stack = self.inv["stacks"].get("fsx", {})
        if fsx_stack.get("exists"):
            member = fsx_stack.get("resources", {}).get(fs["id"])
            if not member or member["type"] != "AWS::FSx::FileSystem":
                reasons.append("file system is not a resource of the recorded fsx stack")
            else:
                item["evidence"]["stack_member"] = f"{fsx_stack['stack_id']}#{member['logical_id']}"
        else:
            reasons.append("recorded fsx stack (creation evidence) no longer exists")
        item.update(status=UNKNOWN if reasons else OWNED,
                    reasons=reasons or ["exact ID/ARN, account, region, VPC, subnet, tags and creating stack match"])
        return item

    # ------------------------------------------------------------------ extras
    def classify_extras(self, owned_ids: Set[str]) -> List[Dict[str, Any]]:
        out = []
        cluster_name = (self.m.get("cluster") or {}).get("name")
        cluster_instances = set()
        for inst in self.inv.get("vpc_instances", []):
            if inst["id"] in owned_ids:
                cluster_instances.add(inst["id"])
                continue
            t = inst["tags"]
            if cluster_name and t.get("DeploymentId") == self.dep and t.get("parallelcluster:cluster-name") == cluster_name \
                    and self.inv["stacks"].get("cluster", {}).get("exists"):
                cluster_instances.add(inst["id"])
                out.append({"id": inst["id"], "type": "AWS::EC2::Instance", "status": OWNED, "phase": "cluster",
                            "informational": True, "reasons": ["compute node of the owned cluster; removed by ParallelCluster"]})
            else:
                out.append({"id": inst["id"], "type": "AWS::EC2::Instance", "status": UNKNOWN, "phase": "network-stack",
                            "blocker": True, "reasons": ["unexpected instance inside the deployment VPC"]})
        fsx_enis = set(self.inv["fsx"].get("network_interface_ids", []) if self.inv["fsx"].get("exists") else [])
        nat_ids = {r["id"] for r in self.m["resources"] if r["type"] == "AWS::EC2::NatGateway"}
        for eni in self.inv.get("vpc_enis", []):
            attributable = (eni["instance_id"] in cluster_instances or eni["id"] in fsx_enis
                            or (eni["type"] == "nat_gateway" and any(n in eni["description"] for n in nat_ids))
                            or (eni["requester_managed"] and self.m["fsx"]["file_system_id"] in eni["description"]))
            if not attributable:
                out.append({"id": eni["id"], "type": "AWS::EC2::NetworkInterface", "status": UNKNOWN, "phase": "network-stack",
                            "blocker": True, "reasons": [f"unexpected network interface in the deployment VPC ({eni['description'][:60]})"]})
        stack_pids: Set[str] = set()
        for s in self.inv["stacks"].values():
            stack_pids |= set(s.get("resources", {}).keys())
        stack_pids |= owned_ids
        for item in self.inv.get("tagged", []):
            arn, tags = item["arn"], item["tags"]
            if tags.get("DeploymentId") != self.dep:
                out.append({"id": arn, "type": "tagged-resource", "status": PROTECTED, "phase": None,
                            "reasons": [f"belongs to another deployment ({tags.get('DeploymentId')}); never deleted"]})
                continue
            if any(pid and pid in arn for pid in stack_pids) or (cluster_name and cluster_name in arn):
                continue
            out.append({"id": arn, "type": "tagged-resource", "status": UNKNOWN, "phase": None, "blocker": True,
                        "reasons": ["carries this DeploymentId but is not in the manifest or an owned stack"]})
        for s in self.inv.get("lookalike_stacks", []):
            out.append({"id": s["stack_id"], "type": "AWS::CloudFormation::Stack", "status": PROTECTED, "phase": None,
                        "reasons": [f"similar name {s['name']} but not in the manifest; never deleted"]})
        return out

    def run(self) -> Dict[str, Any]:
        stacks = {k: self.stack_status(k) for k in list(self.m["stacks"]) + (["cluster"] if self.m.get("cluster") else [])}
        items = [self.classify_resource(r, stacks) for r in self.m["resources"]]
        owned_ids = {i["id"] for i in items if i["status"] == OWNED}
        extras = self.classify_extras(owned_ids)
        blockers = []
        for s in stacks.values():
            if s["status"] in (UNKNOWN, PROTECTED):
                blockers.append(f"stack {s['key']} ({s['stack_id']}) is {s['status']}: {'; '.join(s['reasons'])}")
        for i in items:
            if i["status"] in (UNKNOWN, PROTECTED):
                blockers.append(f"{i['type']} {i['id']} is {i['status']}: {'; '.join(i['reasons'])}")
        for e in extras:
            if e.get("blocker"):
                blockers.append(f"{e['type']} {e['id']} is {e['status']}: {'; '.join(e['reasons'])}")
        counts: Dict[str, int] = {}
        for i in items:
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        return {"deployment_id": self.dep, "environment": self.env, "stacks": stacks, "items": items,
                "extras": extras, "blockers": blockers, "counts": counts}
