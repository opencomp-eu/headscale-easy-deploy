#!/usr/bin/env python3
"""Dynamic backup plan for headscale-easy-deploy (shared backup contract v1).

easydeploy-lib's shared loader (python/backup_plan.py) discovers this module and
calls resolve_plan(project_root). headscale.data_dir holds the SQLite database
and the server's Noise and DERP keys; losing the Noise key signs every device
out, so it is backed up with the database. node.state_dir holds this server's
own tailnet identity, so a restore brings it back at the same address.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

STATE_DIR = ".headscale-easy-deploy"
DEFAULT_DATA_DIR = "/var/lib/headscale"
DEFAULT_NODE_STATE_DIR = "/var/lib/headscale-node"


def _enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def resolve_plan(project_root: Path) -> dict[str, Any]:
    data_dir = DEFAULT_DATA_DIR
    node_dir: str | None = DEFAULT_NODE_STATE_DIR
    deploy_path = Path(project_root) / "deploy.yaml"
    if deploy_path.is_file():
        config = yaml.safe_load(deploy_path.read_text()) or {}
        if not isinstance(config, dict):
            config = {}
        headscale = config.get("headscale") if isinstance(config.get("headscale"), dict) else {}
        configured = str(headscale.get("data_dir") or "").strip()
        if configured:
            data_dir = configured
        node = config.get("node") if isinstance(config.get("node"), dict) else {}
        if not _enabled(node.get("enabled", True)):
            node_dir = None
        elif str(node.get("state_dir") or "").strip():
            node_dir = str(node["state_dir"]).strip()

    persistent: list[Any] = [
        "deploy.yaml",
        STATE_DIR,
        {"path": data_dir, "as": "data/headscale"},
    ]
    if node_dir:
        persistent.append({"path": node_dir, "as": "data/headscale-node"})

    return {
        "service": "headscale",
        "archive_prefix": "headscale",
        "timer_name": "headscale-easy-deploy-backup",
        "state_dir": STATE_DIR,
        "secrets_file": f"{STATE_DIR}/secrets.yaml",
        "hooks": {
            "apply": "apply.sh",
            "stop": "stop.sh",
            "start": "start.sh",
        },
        "persistent_paths": persistent,
    }
