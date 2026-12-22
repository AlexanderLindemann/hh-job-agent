#!/usr/bin/env python3
"""Check size budgets for AGENTS.md and docs/ARCHITECTURE.md.

Prevents the architecture index and system-prompt rules from silently bloating
and burning LLM context tokens (both local and cloud).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS_MD = ROOT / "AGENTS.md"
ARCH_MD = ROOT / "docs" / "ARCHITECTURE.md"

LIMITS = {
    "agents_total_bytes": 15_000,
    "arch_total_bytes": 30_000,
    "arch_system_section_bytes": 3_000,
    "arch_global_gotchas_bytes": 5_000,
    "arch_max_line_bytes": 700,
}


def check_budget() -> int:
    errors: list[str] = []

    if not AGENTS_MD.exists():
        errors.append(f"Missing {AGENTS_MD.relative_to(ROOT)}")
    else:
        agents_bytes = AGENTS_MD.stat().st_size
        print(f"AGENTS.md: {agents_bytes:,} B (limit {LIMITS['agents_total_bytes']:,} B)")
        if agents_bytes > LIMITS["agents_total_bytes"]:
            errors.append(
                f"AGENTS.md is {agents_bytes:,} B > {LIMITS['agents_total_bytes']:,} B limit"
            )

    if not ARCH_MD.exists():
        errors.append(f"Missing {ARCH_MD.relative_to(ROOT)}")
        return 1

    text = ARCH_MD.read_text(encoding="utf-8")
    arch_bytes = len(text.encode("utf-8"))
    print(f"docs/ARCHITECTURE.md: {arch_bytes:,} B (limit {LIMITS['arch_total_bytes']:,} B)")
    if arch_bytes > LIMITS["arch_total_bytes"]:
        errors.append(
            f"docs/ARCHITECTURE.md is {arch_bytes:,} B > {LIMITS['arch_total_bytes']:,} B limit. "
            "Move subsystem details into docs/architecture/<system>.md."
        )

    lines = text.splitlines()
    # Check per-line width (catches single-line walls of text)
    for idx, line in enumerate(lines, 1):
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > LIMITS["arch_max_line_bytes"]:
            errors.append(
                f"docs/ARCHITECTURE.md:{idx} is {line_bytes:,} B > {LIMITS['arch_max_line_bytes']} B "
                "(wall-of-text line; split or move detail to docs/architecture/*.md)"
            )

    # Check section budgets
    sections: dict[str, int] = {}
    current = "header"
    for line in lines:
        if line.startswith("## ") or line.startswith("### "):
            current = line.strip()
        sections[current] = sections.get(current, 0) + len(line.encode("utf-8")) + 1

    for heading, size in sections.items():
        if heading.startswith("### 3."):
            if size > LIMITS["arch_system_section_bytes"]:
                errors.append(
                    f"Section '{heading}' is {size:,} B > {LIMITS['arch_system_section_bytes']:,} B limit"
                )
        elif heading.startswith("## 5."):
            print(f"  {heading}: {size:,} B (limit {LIMITS['arch_global_gotchas_bytes']:,} B)")
            if size > LIMITS["arch_global_gotchas_bytes"]:
                errors.append(
                    f"Global gotchas '{heading}' is {size:,} B > {LIMITS['arch_global_gotchas_bytes']:,} B limit. "
                    "Move subsystem-specific gotchas into docs/architecture/<system>.md."
                )

    # Check that all relative links to architecture/*.md resolve
    for match in re.finditer(r"\((architecture/[^)]+\.md)\)", text):
        rel = match.group(1)
        target = ARCH_MD.parent / rel
        if not target.exists():
            errors.append(f"Broken link in docs/ARCHITECTURE.md: {rel}")

    if errors:
        print("\n[FAIL] Documentation budget exceeded:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("\n[OK] All documentation budgets and links are within limits.")
    return 0


if __name__ == "__main__":
    sys.exit(check_budget())
