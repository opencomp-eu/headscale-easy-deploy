#!/usr/bin/env python3
"""Dynamic backup plan for headscale-easy-deploy (shared backup contract v1).

easydeploy-lib's shared loader (python/backup_plan.py) discovers this module and
calls resolve_plan(project_root). headscale.data_dir holds the SQLite database
and the server's Noise and DERP keys; losing the Noise key signs every device
out, so it is backed up with the database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

STATE_DIR = ".headscale-easy-deploy"
DEFAULT_DATA_DIR = "/var/lib/headscale"


def resolve_plan(project_root: Path) -> dict[str, Any]:
    data_dir = DEFAULT_DATA_DIR
    deploy_path = Path(project_root) / "deploy.yaml"
    if deploy_path.is_file():
        config = yaml.safe_load(deploy_path.read_text()) or {}
        headscale = config.get("headscale") if isinstance(config, dict) else None
        configured = str((headscale or {}).get("data_dir") or "").strip()
        if configured:
            data_dir = configured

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
        "persistent_paths": [
            "deploy.yaml",
            STATE_DIR,
            {"path": data_dir, "as": "data/headscale"},
        ],
    }
