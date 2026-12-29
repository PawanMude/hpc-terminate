"""Human-readable reports: dry run, teardown, teardown cost verification."""
from __future__ import annotations

from typing import Any, Dict

from .common import utc_now

HOURS_PER_MONTH = 730.0


def _table(rows, headers):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return out


def dry_run_report(result: Dict[str, Any], destructive_calls: int) -> str:
    m, cls, plan = result["manifest"], result["classification"], result["plan"]
    lines = [f"# Dry run: {m['environment']} termination", "",
             "**Read-only.** Nothing was stopped, terminated, detached, modified, released or deleted.",
             f"Destructive API calls made during this dry run: **{destructive_calls}**.", "",
             f"- Deployment ID: `{m['deployment_id']}`",
             f"- Account / Region: {m['aws_account_id']} / {m['aws_region']}",
             f"- Manifest SHA-256: `{plan['manifest_sha256']}` (checksum and KMS signature verified)",
             f"- Source: {m['source']['repository']} @ `{m['source']['commit_sha']}`",
             f"- Plan status: **{plan['status']}**",
             f"- Plan SHA-256: `{plan['plan_sha256']}`",
             f"- Generated: {plan['generated_at']}", "",
             "## Required confirmation", "",
             "To approve, an independent reviewer must supply exactly:", "",
             f"    {plan['confirmation_required']}", ""]
    if plan["blockers"]:
        lines += ["## Blockers (execution will refuse to run)", ""] + [f"- {b}" for b in plan["blockers"]] + [""]
    lines += ["## Deletion plan (dependency order)", ""]
    rows = []
    for i, p in enumerate(plan["phases"], 1):
        rows.append([i, p["phase"], p["action"].upper(), p["description"],
                     "<br>".join(f"`{t['id']}` ({t['status']})" for t in p["targets"][:6]) + (" ..." if len(p["targets"]) > 6 else "")])
    lines += _table(rows, ["#", "Phase", "Action", "What happens", "Targets"]) + [""]
    lines += ["## Ownership classification", "", f"Counts: {cls['counts']}", ""]
    rows = [[i["status"], i["type"], f"`{i['id']}`", "; ".join(i["reasons"])[:160]] for i in cls["items"]]
    lines += _table(rows, ["Status", "Type", "ID", "Evidence / reason"]) + [""]
    preserved = [e for e in cls["extras"] if e["status"] in ("PROTECTED", "UNKNOWN")]
    if preserved:
        lines += ["## Preserved (never deleted)", ""]
        lines += _table([[e["status"], e["type"], f"`{e['id']}`", "; ".join(e["reasons"])] for e in preserved],
                        ["Status", "Type", "ID", "Reason"]) + [""]
    lines += ["## Never deleted by design", "",
              "Shared IAM roles, AWS service-linked roles, shared networking, existing S3 buckets, the manifest registry, "
              "evidence and audit records, CodePipeline/CodeBuild resources, GitHub repositories and resources of any other "
              "deployment."]
    return "\n".join(lines) + "\n"


def teardown_report(verify: Dict[str, Any], journal: Dict[str, Any]) -> str:
    r = verify["result"]
    lines = [f"# Teardown report: {r['environment']}", "",
             f"- Deployment ID: `{r['deployment_id']}`",
             f"- Account / Region: {r['aws_account_id']} / {r['aws_region']}",
             f"- Approved plan SHA-256: `{journal.get('approved_plan_sha256', 'n/a')}`",
             f"- Confirmation source: {journal.get('confirmation_source', 'n/a')}; approver: {journal.get('approver', 'n/a')}",
             f"- Verification: **{r['verification']}** at {r['verified_at']}", "", "## Phases", ""]
    lines += _table([[p, v.get("result"), v.get("at")] for p, v in journal.get("phases", {}).items()],
                    ["Phase", "Result", "At (UTC)"]) + [""]
    if r["remaining_owned_resources"]:
        lines += ["## Still present", ""] + [f"- {x['type']} `{x['id']}` ({x['status']})" for x in r["remaining_owned_resources"]]
    else:
        lines.append("All resources recorded in the manifest are gone.")
    if r["residual_tagged_resources"]:
        lines += ["", "## Resources still tagged with this DeploymentId", ""] + [f"- `{a}`" for a in r["residual_tagged_resources"]]
    lines += ["", "The manifest registry, evidence, reports and CI/CD control plane were not touched."]
    return "\n".join(lines) + "\n"


def cost_verification(verify: Dict[str, Any]) -> str:
    r, m = verify["result"], verify["manifest"]
    est = m.get("cost_estimate", {})
    hourly = float(est.get("hourly_usd") or 0)
    fsx_rate_note = ""
    residual_hourly = 0.0
    fs_left = any(x["type"] == "AWS::FSx::FileSystem" for x in r["remaining_owned_resources"])
    if fs_left:
        gib = m["fsx"]["storage_capacity_gib"]
        residual_hourly += gib * 0.14 / HOURS_PER_MONTH
        fsx_rate_note = (f"FSx `{m['fsx']['file_system_id']}` still exists and keeps billing for {gib} GiB "
                         f"(about ${gib * 0.14:.2f} per month at the 2026-12-29 us-east-1 scratch rate).")
    nat_left = any(x["type"] in ("AWS::EC2::NatGateway", "AWS::EC2::EIP") for x in r["remaining_owned_resources"])
    if nat_left:
        residual_hourly += 0.045 + 0.005
    lines = [f"# Teardown cost verification: {r['environment']}", "",
             f"- Deployment ID: `{r['deployment_id']}`", f"- Checked: {utc_now()}",
             f"- Verification: **{r['verification']}**", "",
             "| | Hourly | Monthly (730 h) |", "|---|---:|---:|",
             f"| Estimated cost while running (from manifest) | ${hourly:.4f} | ${hourly * HOURS_PER_MONTH:.2f} |",
             f"| Estimated residual cost now | ${residual_hourly:.4f} | ${residual_hourly * HOURS_PER_MONTH:.2f} |",
             f"| Estimated saving | ${hourly - residual_hourly:.4f} | ${(hourly - residual_hourly) * HOURS_PER_MONTH:.2f} |", ""]
    if fsx_rate_note:
        lines += [fsx_rate_note, ""]
    lines += ["Checked for residual billable resources: FSx file system, NAT Gateway, Elastic IP, EC2 instances, "
              "EBS volumes and anything still tagged with this DeploymentId.",
              "", "Still billed by design: the control plane (manifest registry, KMS keys, pipelines), about $4.75 per month.",
              "Actual charges appear in Cost Explorer with a delay of up to 24 hours; filter by the DeploymentId cost "
              "allocation tag to confirm they stop."]
    return "\n".join(lines) + "\n"
