#!/usr/bin/env python3
"""Lightweight secret scanner (no network). Exits 1 if anything looks like a credential.

CI additionally runs gitleaks; this scanner keeps the CodeBuild security stage self-contained.
"""
import pathlib
import re
import sys

PATTERNS = {
    "AWS access key id": re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),
    "AWS secret access key": re.compile(r"(?i)aws_secret_access_key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}"),
    "private key": re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "generic secret assignment": re.compile(r"(?i)\b(password|secret|token)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"),
}
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"}
SKIP_FILES = {"scan_secrets.py"}


def main(root: str) -> int:
    findings = []
    for path in pathlib.Path(root).rglob("*"):
        if not path.is_file() or any(p in SKIP_DIRS for p in path.parts) or path.name in SKIP_FILES:
            continue
        if path.suffix in {".png", ".jpg", ".zip", ".gz", ".pdf"}:
            continue
        text = path.read_text(errors="ignore")
        for name, pat in PATTERNS.items():
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                findings.append(f"{path}:{line}: possible {name}")
    for f in findings:
        print(f)
    print(f"secret scan: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
