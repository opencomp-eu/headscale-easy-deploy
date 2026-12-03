from __future__ import annotations

from pathlib import Path

import yaml

from scripts.backup_plan import resolve_plan


def test_plan_follows_data_dir(tmp_path: Path):
    (tmp_path / "deploy.yaml").write_text(yaml.safe_dump({"headscale": {"data_dir": "/srv/hs"}}))
    plan = resolve_plan(tmp_path)
    assert {"path": "/srv/hs", "as": "data/headscale"} in plan["persistent_paths"]
    assert plan["hooks"]["stop"] == "stop.sh"


def test_plan_default_data_dir(tmp_path: Path):
    assert {"path": "/var/lib/headscale", "as": "data/headscale"} in resolve_plan(tmp_path)["persistent_paths"]
