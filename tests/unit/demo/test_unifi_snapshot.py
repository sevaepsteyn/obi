"""Feature 167: the wifi detail of the UNIFI board never reaches the public demo."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from obi.core.demo.sources import SourceContext
from obi.core.demo.sources.jsonfiles import run_snapshots


def test_the_wifi_detail_is_dropped(tmp_path: Path) -> None:
    source = tmp_path / "ar" / "snapshots" / "unifi.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({"data": {"devices": [], "wifi": [{"name": "Real AP"}]}}))
    rewriter = SimpleNamespace(json=lambda data: data)
    out = tmp_path / "out"
    context: Any = SimpleNamespace(state_dir=tmp_path, out_state=out, rewriter=rewriter)
    run_snapshots(cast(SourceContext, context))
    shipped = json.loads((out / "ar" / "snapshots" / "unifi.json").read_text())
    assert shipped == {"data": {"devices": []}}
