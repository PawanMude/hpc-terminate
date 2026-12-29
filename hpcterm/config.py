"""Termination configuration: global settings plus one file per environment."""
from __future__ import annotations

import pathlib
from typing import Any, Dict

import yaml

from .common import PROJECT, REGION, SafetyStop, stack_prefix, validate_environment

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"


def load(env: str, config_dir: pathlib.Path = CONFIG_DIR) -> Dict[str, Any]:
    validate_environment(env)
    base = yaml.safe_load((config_dir / "termination-config.yaml").read_text())
    env_cfg = yaml.safe_load((config_dir / f"{env}-config.yaml").read_text())
    cfg = dict(base)
    cfg["env"] = env_cfg
    problems = []
    if cfg.get("project") != PROJECT:
        problems.append("project mismatch")
    if cfg.get("region") != REGION:
        problems.append(f"region must be {REGION}")
    if env_cfg.get("environment") != env:
        problems.append(f"{env}-config.yaml must declare environment: {env}")
    if env_cfg.get("stack_prefix") != stack_prefix(env):
        problems.append(f"{env} stack_prefix must be {stack_prefix(env)}")
    if env_cfg.get("pipeline_name") != f"aws-hpc-{env}-destroy-pipeline":
        problems.append("pipeline_name mismatch")
    if problems:
        raise SafetyStop("invalid termination configuration: " + "; ".join(problems))
    return cfg
