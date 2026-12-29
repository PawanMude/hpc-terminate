"""Shared test helpers: CloudFormation YAML loading with intrinsic tags."""
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]


class _Loader(yaml.SafeLoader):
    pass


def _construct(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {f"!{suffix}": value}


_Loader.add_multi_constructor("!", _construct)


def load_cfn(rel: str) -> dict:
    return yaml.load((ROOT / rel).read_text(), Loader=_Loader)  # noqa: S506 - SafeLoader subclass


ENV_TEMPLATES = ["infrastructure/network/network.yaml", "infrastructure/fsx-lustre/fsx-lustre.yaml",
                 "infrastructure/monitoring/monitoring.yaml"]
ALL_TEMPLATES = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "infrastructure").glob("*/*.yaml"))
REQUIRED_TAGS = {"Project", "DeploymentId", "ManagedBy", "CreatedByScript", "Environment", "CreationDate"}
