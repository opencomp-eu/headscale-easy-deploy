from __future__ import annotations

from pathlib import Path

import pytest

from scripts import apply


def base_config(tmp_path: Path, **overrides) -> dict:
    config = {
        "headscale": {"domain": "vpn.acme.test", "data_dir": str(tmp_path / "data")},
        "dns": {"base_domain": "tailnet.acme.test"},
        "derp": {"enabled": True, "stun_port": 3479},
        "node": {"enabled": True, "state_dir": str(tmp_path / "node")},
        "proxy": {"mode": "integrate"},
    }
    config.update(overrides)
    return config


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every path apply.py writes at a temporary state directory."""
    root = tmp_path / ".headscale-easy-deploy"
    paths = {
        "STATE_DIR": root,
        "SECRETS_PATH": root / "secrets.yaml",
        "COMPOSE_ENV_PATH": root / "compose.env",
        "INTEGRATION_DIR": root / "integration",
        "INTEGRATION_CADDY_FRAGMENT": root / "integration" / "caddy.caddy",
        "CONFIG_DIR": root / "config",
        "RUNTIME_OVERLAY_PATH": root / "compose" / "runtime.yml",
        "COMPOSE_FILES_LIST": root / "compose" / "files.txt",
        "OIDC_STATE_PATH": root / "oidc-state.yaml",
        "DNS_SIDECAR": root / "integration" / "dns-records.yaml",
        "ACCESS_SIDECAR": root / "integration" / "access.yaml",
        "NODE_STATE_PATH": root / "node.yaml",
        "CADDYFILE": tmp_path / "Caddyfile",
    }
    for name, value in paths.items():
        monkeypatch.setattr(apply, name, value)
    monkeypatch.setattr(apply.hostfs, "ensure_writable_directory", lambda path: Path(path).mkdir(parents=True, exist_ok=True))
    return root
