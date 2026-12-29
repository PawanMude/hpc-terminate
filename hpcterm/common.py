"""Constants and helpers for the termination repository. No AWS calls here."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List

PROJECT = "aws-hpc-parallelcluster"
REGION = "us-east-1"
ENVIRONMENTS = ("staging", "production")
ENV_SHORT = {"staging": "stg", "production": "prd"}
SCHEMA_VERSION = "1.0"
MAC_ALGORITHM = "HMAC_SHA_256"
PHASES = ["quiesce", "cluster", "fsx-filesystem", "fsx-stack", "monitoring-stack", "network-stack"]

UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
ACCOUNT_RE = re.compile(r"^\d{12}$")

OWNED, PROTECTED, UNKNOWN, MISSING = "OWNED", "PROTECTED", "UNKNOWN", "MISSING"


class SafetyStop(RuntimeError):
    """Raised whenever a safety rule fails. Termination stops; nothing further is deleted."""


def get_logger(name: str = "hpcterm") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        fmt = logging.Formatter('ts=%(asctime)s level=%(levelname)s component=%(name)s msg="%(message)s"',
                                "%Y-%m-%dT%H:%M:%SZ")
        fmt.converter = __import__("time").gmtime
        handler.setFormatter(fmt)
        logger.addHandler(handler)
        logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
    return logger


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_environment(env: str) -> str:
    if env not in ENVIRONMENTS:
        raise SafetyStop(f"environment must be staging or production, got {env!r}")
    return env


def validate_deployment_id(dep: str) -> str:
    if not isinstance(dep, str) or not UUID4_RE.match(dep):
        raise SafetyStop(f"deployment id is not a lowercase UUIDv4: {dep!r}")
    return dep


def confirmation_phrase(deployment_id: str) -> str:
    """The exact text a human must supply to authorise deletion of one deployment."""
    return f"DELETE {PROJECT} {validate_deployment_id(deployment_id)}"


def stack_prefix(env: str) -> str:
    return f"hpc-{ENV_SHORT[validate_environment(env)]}-"


def tags_dict(tag_list: List[Dict[str, str]] | None) -> Dict[str, str]:
    return {t["Key"]: t["Value"] for t in (tag_list or [])}
