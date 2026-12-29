#!/usr/bin/env python3
"""Markdown/Mermaid lint without network access.

Checks: fenced blocks are balanced; every Mermaid block starts with a known diagram type;
subgraph/end are balanced; brackets and quotes are balanced per line; README blocks match
the standalone architecture/*.mmd sources; relative links point at files that exist.
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
KINDS = ("flowchart", "graph", "sequenceDiagram", "stateDiagram-v2", "classDiagram", "erDiagram", "gantt", "journey")
FENCE = re.compile(r"^```(\w*)\s*$")


def mermaid_problems(src: str, where: str):
    problems = []
    lines = [l for l in src.strip().splitlines() if l.strip() and not l.strip().startswith("%%")]
    if not lines or not lines[0].strip().startswith(KINDS):
        problems.append(f"{where}: Mermaid block must start with one of {KINDS}")
    depth = 0
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if s.startswith("subgraph "):
            depth += 1
        elif s == "end":
            depth -= 1
        for o, c in ("[]", "()", "{}"):
            if s.count(o) != s.count(c):
                problems.append(f"{where}:{i}: unbalanced {o}{c}: {s}")
        if s.count('"') % 2:
            problems.append(f"{where}:{i}: unbalanced quotes: {s}")
    if depth != 0:
        problems.append(f"{where}: subgraph/end not balanced ({depth})")
    return problems


def blocks(text: str):
    out, cur, lang = [], None, None
    for line in text.splitlines():
        m = FENCE.match(line)
        if m and cur is None:
            cur, lang = [], m.group(1)
        elif line.strip() == "```" and cur is not None:
            out.append((lang, "\n".join(cur)))
            cur = None
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        raise SystemExit("unterminated code fence")
    return out


def main() -> int:
    problems = []
    for mmd in sorted((ROOT / "architecture").glob("*.mmd")):
        problems += mermaid_problems(mmd.read_text(), str(mmd.relative_to(ROOT)))
    readme = (ROOT / "README.md").read_text()
    mer = [b for lang, b in blocks(readme) if lang == "mermaid"]
    for i, b in enumerate(mer):
        problems += mermaid_problems(b, f"README.md mermaid #{i + 1}")
    sources = {m.read_text().strip() for m in (ROOT / "architecture").glob("*.mmd")}
    for i, b in enumerate(mer):
        if b.strip() not in sources:
            problems.append(f"README.md mermaid #{i + 1} differs from every architecture/*.mmd source")
    for md in [ROOT / "README.md", *sorted((ROOT / "architecture").glob("*.md"))]:
        for target in re.findall(r"\]\((?!https?://|#|mailto:)([^)\s]+)\)", md.read_text()):
            if not (md.parent / target.split("#")[0]).exists():
                problems.append(f"{md.relative_to(ROOT)}: broken relative link {target}")
    for p in problems:
        print(p)
    print(f"docs lint: {len(mer)} README Mermaid diagrams, {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
