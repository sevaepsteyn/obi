"""Contract (157, isolation.md 5): only the command line can reach the lab."""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "obi"


def test_only_the_cli_imports_the_lab() -> None:
    importers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if re.search(r"obi\.core\.lab|from obi\.core import .*\blab\b", path.read_text("utf-8"))
    }
    assert {p for p in importers if not p.startswith("core/lab/")} == {"cli/lab.py"}
