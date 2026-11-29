#!/usr/bin/env python3
"""Runs every check of the repo and prints which passed: lint, formatting, types, tests and the frontend build.
The committed JSON schemas are checked by the tests (test_committed_schemas_match_models), the TypeScript types
made from them by "frontend contracts"."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
NPM = shutil.which("npm") or "npm"
NPX = shutil.which("npx") or "npx"

CHECKS: list[tuple[str, list[str], Path]] = [
    ("ruff check", ["uv", "run", "ruff", "check", "."], ROOT),
    ("ruff format", ["uv", "run", "ruff", "format", "--check", "."], ROOT),
    ("pyright", ["uv", "run", "pyright"], ROOT),
    ("pytest", ["uv", "run", "pytest", "-q"], ROOT),
    ("frontend contracts", [NPM, "run", "contracts", "--", "--check"], FRONTEND),
    ("frontend types", [NPM, "run", "typecheck"], FRONTEND),
    ("biome (lint + format)", [NPX, "biome", "check"], FRONTEND),
    ("frontend build", [NPM, "run", "build"], FRONTEND),
]


def main() -> int:
    results: list[tuple[str, bool, float]] = []
    for name, cmd, cwd in CHECKS:
        print(f"\n=== {name} ===", flush=True)
        start = time.monotonic()
        ok = subprocess.run(cmd, cwd=cwd).returncode == 0
        results.append((name, ok, time.monotonic() - start))
    print("\n=== summary ===")
    for name, ok, took in results:
        print(f"{'pass' if ok else 'FAIL'}  {name}  ({took:.0f} s)")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
