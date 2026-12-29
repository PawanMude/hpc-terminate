"""CLI used by scripts/*.sh and the destroy pipelines.

    python -m hpcterm <command> --env <staging|production> [options]

Environment variables: REGISTRY_BUCKET, MANIFEST_SIGNING_KEY_ARN (VerifyMac only),
TEARDOWN_SIGNING_KEY_ARN, EXPECTED_DEPLOYMENT_ID, PLAN_SHA256, CONFIRMATION, PIPELINE_EXECUTION_ID.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

from . import config as config_mod
from . import report
from .awsapi import GuardedClients, boto3_factory
from .common import PHASES, SafetyStop, get_logger
from .engine import Engine
from .manifest import KmsSigner, KmsVerifier

ROOT = pathlib.Path(__file__).resolve().parents[1]
log = get_logger("hpcterm.cli")


def _engine(env: str, mode: str, factory=None) -> Engine:
    cfg = config_mod.load(env)
    clients = GuardedClients(factory or boto3_factory(), mode=mode)
    verifier = KmsVerifier(clients["kms"], os.environ["MANIFEST_SIGNING_KEY_ARN"])
    return Engine(env, cfg, clients, os.environ["REGISTRY_BUCKET"], verifier,
                  expected_deployment_id=os.environ.get("EXPECTED_DEPLOYMENT_ID") or None)


def _out(env: str) -> pathlib.Path:
    d = ROOT / "reports" / env
    d.mkdir(parents=True, exist_ok=True)
    return d


def cmd_dry_run(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    result = eng.dry_run()
    out = _out(args.env)
    destructive = len(eng.c.destructive_calls())
    (out / "dry-run-report.md").write_text(report.dry_run_report(result, destructive))
    (out / "plan.json").write_text(json.dumps(result["plan"], indent=2, sort_keys=True))
    (out / "ownership.json").write_text(json.dumps(result["classification"], indent=2, sort_keys=True, default=str))
    (out / "api-calls.json").write_text(json.dumps(eng.c.calls, indent=2, default=str))
    eng._put(eng._teardown_key(result["manifest"]["deployment_id"], "dry-run/dry-run-report.md"),
             (out / "dry-run-report.md").read_bytes(), "text/markdown")
    print(result["plan"]["plan_sha256"])
    (out / "PLAN_SHA256").write_text(result["plan"]["plan_sha256"])
    (out / "DEPLOYMENT_ID").write_text(result["manifest"]["deployment_id"])
    if destructive:
        raise SafetyStop("dry run recorded destructive calls")  # cannot happen: the guard blocks them
    return 0 if result["plan"]["status"] != "BLOCKED" else 7


def cmd_load(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    loaded = eng.load()
    (_out(args.env) / "manifest.verified.json").write_text(json.dumps(loaded["manifest"], indent=2, sort_keys=True))
    print(f"verified manifest {loaded['key']} sha256={loaded['sha256']}")
    return 0


def cmd_discover(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    result = eng.assess(eng.load())
    (_out(args.env) / "inventory.json").write_text(json.dumps(result["inventory"], indent=2, sort_keys=True, default=str))
    print(f"discovered {len(result['inventory']['resources'])} manifest resources")
    return 0


def cmd_ownership(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    result = eng.assess(eng.load())
    cls = result["classification"]
    (_out(args.env) / "ownership.json").write_text(json.dumps(cls, indent=2, sort_keys=True, default=str))
    print(json.dumps({"counts": cls["counts"], "blockers": cls["blockers"]}, indent=2))
    return 0 if not cls["blockers"] else 7


def _journal_path(env: str) -> pathlib.Path:
    return _out(env) / "journal.json"


def cmd_validate(args) -> int:
    eng = _engine(args.env, GuardedClients.EXECUTE)
    confirmation = eng.resolve_confirmation(os.environ.get("CONFIRMATION"), os.environ.get("PIPELINE_EXECUTION_ID"))
    eng.validate(os.environ.get("PLAN_SHA256", ""), confirmation)
    _journal_path(args.env).write_text(json.dumps(eng.journal, indent=2, sort_keys=True))
    print(f"plan {eng.journal['approved_plan_sha256']} validated; confirmation from {confirmation['source']}")
    return 0


def cmd_execute(args) -> int:
    """Run phases of a plan validated earlier in this same workspace (06-validate-deletion-plan.sh)."""
    path = _journal_path(args.env)
    if not path.exists():
        raise SafetyStop("no validated plan in this workspace: run 06-validate-deletion-plan.sh first")
    journal = json.loads(path.read_text())
    if journal.get("approved_plan_sha256") != os.environ.get("PLAN_SHA256"):
        raise SafetyStop("PLAN_SHA256 differs from the plan validated in this workspace")
    if os.environ.get("EXPECTED_DEPLOYMENT_ID") and journal.get("deployment_id") != os.environ["EXPECTED_DEPLOYMENT_ID"]:
        raise SafetyStop("validated plan is for another deployment")
    phases = [p for p in args.phases.split(",") if p] or PHASES
    unknown = set(phases) - set(PHASES)
    if unknown:
        raise SafetyStop(f"unknown phases {sorted(unknown)}")
    for earlier in PHASES[:PHASES.index(phases[0])]:
        if journal["phases"].get(earlier, {}).get("result") not in ("completed", "skipped (nothing owned remains)"):
            raise SafetyStop(f"phase {earlier} has not completed; phases must run in order")
    eng = _engine(args.env, GuardedClients.EXECUTE)
    eng.journal = journal
    journal = eng.execute(phases)
    path.write_text(json.dumps(journal, indent=2, sort_keys=True))
    return 0


def cmd_verify(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    if _journal_path(args.env).exists():
        eng.journal = json.loads(_journal_path(args.env).read_text())
    v = eng.verify()
    (_out(args.env) / "teardown-result.json").write_text(json.dumps(v["result"], indent=2, sort_keys=True))
    print(v["result"]["verification"])
    for x in v["result"]["remaining_owned_resources"]:
        print(f"still present: {x['type']} {x['id']} ({x['status']})")
    return 0 if v["result"]["verification"] == "COMPLETE" else 8


def cmd_report(args) -> int:
    eng = _engine(args.env, GuardedClients.READ_ONLY)
    if _journal_path(args.env).exists():
        eng.journal = json.loads(_journal_path(args.env).read_text())
    v = eng.verify()
    out = _out(args.env)
    (out / "teardown-report.md").write_text(report.teardown_report(v, eng.journal))
    (out / "teardown-cost-verification.md").write_text(report.cost_verification(v))
    dep = v["result"]["deployment_id"]
    for name in ("teardown-report.md", "teardown-cost-verification.md"):
        eng._put(eng._teardown_key(dep, name), (out / name).read_bytes(), "text/markdown")
    signer = KmsSigner(eng.c["kms"], os.environ["TEARDOWN_SIGNING_KEY_ARN"])
    stored = eng.sign_and_store_result(v["result"], signer)
    print(f"signed teardown result stored at {stored['result_key']} ({v['result']['verification']})")
    return 0 if v["result"]["verification"] == "COMPLETE" else 8


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="hpcterm")
    sub = p.add_subparsers(dest="cmd", required=True)
    commands = (("load", cmd_load), ("discover", cmd_discover), ("ownership", cmd_ownership), ("dry-run", cmd_dry_run),
                ("validate", cmd_validate), ("execute", cmd_execute), ("verify", cmd_verify), ("report", cmd_report))
    for name, fn in commands:
        sp = sub.add_parser(name)
        sp.add_argument("--env", required=True, choices=["staging", "production"])
        if name == "execute":
            sp.add_argument("--phases", default="", help=f"comma-separated subset of {','.join(PHASES)}")
        sp.set_defaults(fn=fn)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except SafetyStop as exc:
        log.error("SAFETY STOP: %s", exc)
        return 9
    except KeyError as exc:
        log.error("missing required environment variable: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
