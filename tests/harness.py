"""Builds engines wired to the fake AWS world."""
from fakeaws import FakePcluster, factory
from hpcterm import config
from hpcterm.awsapi import GuardedClients
from hpcterm.common import confirmation_phrase
from hpcterm.engine import Engine
from hpcterm.manifest import KmsVerifier
from hpcterm.ops import PclusterRunner


def engine(world, env, mode=GuardedClients.READ_ONLY, expected=None):
    from fakeaws import DEPS
    cfg = config.load(env)
    if expected is None and env == "production":
        expected = DEPS["production"]   # production always names the exact deployment
    clients = GuardedClients(factory(world), mode=mode)
    verifier = KmsVerifier(clients["kms"], "manifest-key")
    pc = PclusterRunner(clients, runner=FakePcluster(world))
    return Engine(env, cfg, clients, "registry-test", verifier, expected, pcluster=pc, sleep=lambda s: None, poll_seconds=1)


def confirm(dep):
    return {"source": "test", "value": confirmation_phrase(dep), "approver": "arn:aws:iam::111122223333:user/reviewer"}


def dry_run(world, env, expected=None):
    eng = engine(world, env, expected=expected)
    return eng, eng.dry_run()


def full_teardown(world, env, expected=None):
    _, result = dry_run(world, env, expected)
    plan = result["plan"]
    ex = engine(world, env, GuardedClients.EXECUTE, expected=expected or result["manifest"]["deployment_id"])
    ex.validate(plan["plan_sha256"], confirm(result["manifest"]["deployment_id"]))
    journal = ex.execute()
    return ex, plan, journal
