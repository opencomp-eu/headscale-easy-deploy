#!/usr/bin/env python3
"""Render Headscale's configuration from deploy.yaml and start the stack."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "easydeploy-lib" / "python"))
import backup_config  # noqa: E402
import edlog  # noqa: E402
import hostfs  # noqa: E402

from scripts import integration  # noqa: E402

COMPOSE_DIR = PROJECT_ROOT / "compose"
COMPOSE_PROJECT_NAME = "headscale-easy-deploy"
STATE_DIR = PROJECT_ROOT / ".headscale-easy-deploy"
SECRETS_PATH = STATE_DIR / "secrets.yaml"
COMPOSE_ENV_PATH = STATE_DIR / "compose.env"
DEPLOY_PATH = PROJECT_ROOT / "deploy.yaml"
CADDY_TEMPLATE = PROJECT_ROOT / "caddy" / "Caddyfile.template"
CADDYFILE = PROJECT_ROOT / "caddy" / "Caddyfile"
INTEGRATION_DIR = STATE_DIR / "integration"
INTEGRATION_CADDY_FRAGMENT = INTEGRATION_DIR / "caddy.caddy"
# Mounted read-only at /etc/headscale in the container.
CONFIG_DIR = STATE_DIR / "config"
# MagicDNS records. Headscale watches this file and picks up changes without a
# restart, so it is not part of the config fingerprint.
EXTRA_RECORDS_NAME = "extra-records.json"
# Written by easydeploy-engine: names to answer with this server's tailnet
# addresses, so devices reach its services over the tailnet.
DNS_SIDECAR = INTEGRATION_DIR / "dns-records.yaml"
# Written by easydeploy-engine: the workspace's access mode. In private mode
# (Guarded access) the default policy is GUARDED_POLICY.
ACCESS_SIDECAR = INTEGRATION_DIR / "access.yaml"
ACCESS_MODES = ("public", "private")
# This server's tailnet addresses from its last join, for applies that render
# records before (or without) asking tailscaled.
NODE_STATE_PATH = STATE_DIR / "node.yaml"
RUNTIME_OVERLAY_PATH = STATE_DIR / "compose" / "runtime.yml"
COMPOSE_FILES_LIST = STATE_DIR / "compose" / "files.txt"
# Set while Headscale runs without its OIDC provider (see reload_identity).
OIDC_STATE_PATH = STATE_DIR / "oidc-state.yaml"
DEFAULT_INTEGRATE_NETWORK = "easydeploy-net"
KIT_NETWORK = "headscale-net"
CONTAINER = "headscale"
CONTAINER_CONFIG_DIR = "/etc/headscale"
CONTAINER_DATA_DIR = "/var/lib/headscale"

DEFAULT_IMAGE = "docker.io/headscale/headscale"
DEFAULT_TAG = "0.29.8"
NODE_CONTAINER = "headscale_node"
DEFAULT_NODE_IMAGE = "docker.io/tailscale/tailscale"
DEFAULT_NODE_TAG = "v1.106.4"
DEFAULT_NODE_STATE_DIR = "/var/lib/headscale-node"
DEFAULT_NODE_HOSTNAME = "server"
# The server's own tailnet device is tagged rather than owned by a person, so
# it never expires and survives that person leaving.
NODE_TAG = "tag:server"
# Headscale's API on the host's loopback, for this server's own tailscaled.
# Signing in this way needs neither Caddy nor public DNS, so it works on the
# first apply of a fresh engine deploy. Noise encrypts the control protocol
# itself, so plain HTTP on loopback is fine. tailscaled remembers this URL;
# do not change it once the server has joined.
NODE_CONTROL_PORT = 18080
NODE_CONTROL_URL = f"http://127.0.0.1:{NODE_CONTROL_PORT}"
DEFAULT_NAMESERVERS = ("9.9.9.9", "149.112.112.112", "2620:fe::fe", "2620:fe::9")
TAILSCALE_DERP_MAP = "https://controlplane.tailscale.com/derpmap/default"
# Docker's default address pools: Caddy reaches Headscale from one of these.
TRUSTED_PROXIES = ("172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8")
TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
# Every device may reach every other device (Headscale policy, grants form).
# tag:server is the tag this VPS joins with; only pre-auth keys can apply it.
DEFAULT_POLICY = {
    "tagOwners": {NODE_TAG: []},
    "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}],
}
# Guarded access: the tailnet exists to reach this server, so people's devices
# may reach the server and each other's own devices, but not other people's.
GUARDED_POLICY = {
    "tagOwners": {NODE_TAG: []},
    "grants": [
        {"src": ["autogroup:member"], "dst": [NODE_TAG], "ip": ["*"]},
        {"src": ["autogroup:member"], "dst": ["autogroup:self"], "ip": ["*"]},
    ],
}
PLACEHOLDER_DOMAINS = frozenset({"vpn.example.com", "example.com", "tailnet.example.com"})
LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
DURATION_RE = re.compile(r"^(0|(\d+(\.\d+)?(ns|us|µs|ms|s|m|h))+)$")


def to_bool(value: Any) -> bool:
    return integration.to_bool(value)


def load_yaml(path: Path) -> dict:
    with path.open() as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a mapping")
    return data


def save_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        yaml.safe_dump(data, handle, default_flow_style=False, sort_keys=False)


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)


def render_template(template: str, values: dict[str, str]) -> str:
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    if "{{" in rendered:
        missing = sorted({part.split("}")[0] for part in rendered.split("{{")[1:]})
        raise ValueError(f"Unresolved template placeholders: {', '.join(missing)}")
    return rendered


def load_config(path: Path = DEPLOY_PATH) -> dict:
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path.name}. Copy deploy.yaml.example to deploy.yaml or run wizard.sh."
        )
    return load_yaml(path)


def section(config: dict, name: str) -> dict:
    value = config.get(name)
    return value if isinstance(value, dict) else {}


def proxy_mode(config: dict) -> str:
    mode = str(section(config, "proxy").get("mode") or "standalone").strip().lower()
    if mode not in {"standalone", "integrate"}:
        raise ValueError("proxy.mode must be 'standalone' or 'integrate'")
    return mode


def headscale_domain(config: dict) -> str:
    return str(section(config, "headscale").get("domain") or "").strip().lower().rstrip(".")


def base_domain(config: dict) -> str:
    return str(section(config, "dns").get("base_domain") or "").strip().lower().rstrip(".")


def magic_dns(config: dict) -> bool:
    return to_bool(section(config, "dns").get("magic_dns", True))


def data_dir(config: dict) -> Path:
    return Path(str(section(config, "headscale").get("data_dir") or "")).expanduser()


def derp_enabled(config: dict) -> bool:
    return to_bool(section(config, "derp").get("enabled", True))


def stun_port(config: dict) -> int:
    return int(section(config, "derp").get("stun_port") or 3479)


def node_expiry(config: dict) -> str:
    return str(section(config, "headscale").get("node_expiry") or "4320h").strip()


def nameservers(config: dict) -> list[str]:
    raw = section(config, "dns").get("nameservers")
    if not isinstance(raw, list) or not raw:
        return list(DEFAULT_NAMESERVERS)
    return [str(item).strip() for item in raw if str(item).strip()]


def parse_records(raw: Any, where: str) -> list[dict[str, str]]:
    raw = raw or []
    if not isinstance(raw, list):
        raise ValueError(f"{where} must be a list")
    records = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("name") or not item.get("value"):
            raise ValueError(f"each {where} entry needs name, type, and value")
        kind = str(item.get("type") or "A").strip().upper()
        if kind not in {"A", "AAAA"}:
            raise ValueError(f"{where} type must be A or AAAA")
        value = str(item["value"]).strip()
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError(f"{where} value {value!r} is not an IP address") from exc
        if (kind == "A") != (address.version == 4):
            raise ValueError(f"{where} value {value!r} does not match type {kind}")
        records.append({"name": str(item["name"]).strip().lower(), "type": kind, "value": value})
    return records


def extra_records(config: dict) -> list[dict[str, str]]:
    return parse_records(section(config, "dns").get("extra_records"), "dns.extra_records")


def load_dns_sidecar() -> dict:
    """The engine's records: {server_names: [...], records: [...]}; empty without it."""
    if not DNS_SIDECAR.is_file():
        return {}
    data = load_yaml(DNS_SIDECAR)
    names = data.get("server_names") or []
    if not isinstance(names, list):
        raise ValueError(f"{DNS_SIDECAR}: server_names must be a list")
    return {
        "server_names": [str(name).strip().lower().rstrip(".") for name in names if str(name).strip()],
        "records": parse_records(data.get("records"), f"{DNS_SIDECAR.name} records"),
    }


def load_node_addresses() -> list[str]:
    if not NODE_STATE_PATH.is_file():
        return []
    addresses = load_yaml(NODE_STATE_PATH).get("addresses") or []
    return [str(item) for item in addresses] if isinstance(addresses, list) else []


def save_node_addresses(addresses: list[str]) -> None:
    save_yaml(NODE_STATE_PATH, {"addresses": list(addresses)})


def dns_records(config: dict, server_addresses: list[str]) -> tuple[list[dict[str, str]], list[str]]:
    """Every MagicDNS record: deploy.yaml's, then the engine's. Returns (records, notes).

    Each name in the sidecar's server_names gets an A and an AAAA record for
    this server's tailnet addresses. Until the server has joined there are no
    addresses, and those names are left out.
    """
    sidecar = load_dns_sidecar()
    notes: list[str] = []
    records = extra_records(config) + list(sidecar.get("records") or [])
    names = sidecar.get("server_names") or []
    login_server = headscale_domain(config)
    for name in names:
        if not HOSTNAME_RE.match(name):
            raise ValueError(f"{DNS_SIDECAR.name}: {name!r} is not a hostname")
        if name == login_server:
            # Devices must reach the login server over the internet to sign in.
            raise ValueError(f"{DNS_SIDECAR.name}: {name} is the login server; it cannot be a tailnet-only name")
    if names and not server_addresses:
        notes.append(
            f"Note: {len(names)} tailnet name(s) wait for this server to join the tailnet "
            "before MagicDNS answers them."
        )
    for name in names:
        for value in server_addresses:
            kind = "A" if ipaddress.ip_address(value).version == 4 else "AAAA"
            records.append({"name": name, "type": kind, "value": value})
    unique = list({(r["name"], r["type"], r["value"]): r for r in records}.values())
    return unique, notes


def write_extra_records(records: list[dict[str, str]]) -> bool:
    """Replace the records file atomically. Returns whether its content changed."""
    path = CONFIG_DIR / EXTRA_RECORDS_NAME
    text = json.dumps(records, indent=2) + "\n"
    if path.is_file() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Headscale's watcher re-reads the file on create and rename events, so a
    # rename never shows it a half-written file.
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    os.replace(tmp, path)
    return True


def prefixes(config: dict) -> dict[str, str]:
    block = section(config, "prefixes")
    return {
        "v4": str(block.get("v4") or TAILSCALE_V4),
        "v6": str(block.get("v6") or TAILSCALE_V6),
    }


def image(config: dict) -> str:
    block = section(config, "headscale")
    return f"{block.get('image') or DEFAULT_IMAGE}:{block.get('tag') or DEFAULT_TAG}"


def policy_file(config: dict) -> Path | None:
    raw = str(section(config, "policy").get("file") or "").strip()
    return Path(raw).expanduser() if raw else None


def node_enabled(config: dict) -> bool:
    return to_bool(section(config, "node").get("enabled", True))


def node_hostname(config: dict) -> str:
    return str(section(config, "node").get("hostname") or DEFAULT_NODE_HOSTNAME).strip().lower()


def node_image(config: dict) -> str:
    block = section(config, "node")
    return f"{block.get('image') or DEFAULT_NODE_IMAGE}:{block.get('tag') or DEFAULT_NODE_TAG}"


def node_state_dir(config: dict) -> Path:
    return Path(str(section(config, "node").get("state_dir") or DEFAULT_NODE_STATE_DIR)).expanduser()


def backup_enabled(config: dict) -> bool:
    return to_bool(section(config, "backup").get("enabled", False))


def validate_backup_config(path: Path | None = None) -> None:
    path = path or DEPLOY_PATH
    if path.exists():
        backup_config.load_backup_settings(path)


def within(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def validate_config(config: dict) -> None:
    domain = headscale_domain(config)
    if not domain:
        raise ValueError("headscale.domain is required")
    if not HOSTNAME_RE.match(domain):
        raise ValueError(f"headscale.domain {domain!r} is not a hostname")
    if not str(section(config, "headscale").get("data_dir") or "").strip():
        raise ValueError("headscale.data_dir is required")
    if magic_dns(config):
        tailnet = base_domain(config)
        if not tailnet:
            raise ValueError("dns.base_domain is required when dns.magic_dns is true")
        if not HOSTNAME_RE.match(tailnet):
            raise ValueError(f"dns.base_domain {tailnet!r} is not a domain name")
        # Headscale refuses to start when server_url sits inside base_domain:
        # MagicDNS would answer for the login server itself.
        if within(domain, tailnet):
            raise ValueError(
                f"dns.base_domain {tailnet!r} must not be {domain!r} or a parent of it "
                f"(try tailnet.{domain.split('.', 1)[-1]})"
            )
    if not DURATION_RE.match(node_expiry(config)):
        raise ValueError("headscale.node_expiry must be a Go duration such as 4320h, or 0")
    for family, allowed in (("v4", TAILSCALE_V4), ("v6", TAILSCALE_V6)):
        raw = prefixes(config)[family]
        try:
            network = ipaddress.ip_network(raw)
        except ValueError as exc:
            raise ValueError(f"prefixes.{family} {raw!r} is not a network") from exc
        if network.version != allowed.version or not network.subnet_of(allowed):  # type: ignore[arg-type]
            raise ValueError(f"prefixes.{family} must be inside {allowed}")
    if derp_enabled(config) and not 1 <= stun_port(config) <= 65535:
        raise ValueError("derp.stun_port must be a port number")
    path = policy_file(config)
    if path is not None and not path.is_file():
        raise ValueError(f"policy.file {path} does not exist")
    extra_records(config)
    load_dns_sidecar()
    if access_mode() == "private" and path is not None:
        print(
            "Note: policy.file is used as is in private access mode; it replaces the "
            "guarded default that only lets people's devices reach this server and their own devices.",
            file=sys.stderr,
        )
    if node_enabled(config):
        if not LABEL_RE.match(node_hostname(config)):
            raise ValueError("node.hostname must be a single DNS label such as 'server'")
        if path is not None and NODE_TAG not in path.read_text():
            print(
                f"Warning: policy.file does not mention {NODE_TAG}; add \"tagOwners\": "
                f"{{\"{NODE_TAG}\": []}} so this server can join the tailnet.",
                file=sys.stderr,
            )
    proxy_mode(config)
    placeholders = sorted({domain, base_domain(config)} & PLACEHOLDER_DOMAINS)
    if "vpn.example.com" in placeholders:
        print("Warning: vpn.example.com is a placeholder; certificates will not be issued.", file=sys.stderr)


def load_or_create_secrets(config: dict) -> dict:
    data = load_yaml(SECRETS_PATH) if SECRETS_PATH.is_file() else {}
    if backup_enabled(config) and not str(data.get("BORG_PASSPHRASE") or "").strip():
        data["BORG_PASSPHRASE"] = secrets.token_hex(24)
    save_yaml(SECRETS_PATH, data)
    SECRETS_PATH.chmod(0o600)
    return data


def derp_block(config: dict) -> dict[str, Any]:
    embedded = derp_enabled(config)
    include_public = not embedded or to_bool(section(config, "derp").get("include_tailscale_relays", False))
    return {
        "server": {
            "enabled": embedded,
            "region_id": 999,
            "region_code": "headscale",
            "region_name": "Headscale (this server)",
            "verify_clients": True,
            "stun_listen_addr": f"0.0.0.0:{stun_port(config)}",
            "private_key_path": f"{CONTAINER_DATA_DIR}/derp_server_private.key",
            "automatically_add_embedded_derp_region": True,
        },
        "urls": [TAILSCALE_DERP_MAP] if include_public else [],
        "paths": [],
        "auto_update_enabled": include_public,
        "update_frequency": "3h",
    }


def oidc_block(provider: integration.OidcProvider | None) -> dict[str, Any] | None:
    if provider is None:
        return None
    return {
        # On a fresh engine deploy the shared Caddy (and so Kanidm) is not up
        # yet when this kit starts. Start anyway; reload_identity restarts
        # Headscale once the issuer answers.
        "only_start_if_oidc_is_available": False,
        "issuer": provider.issuer,
        "client_id": provider.client_id,
        "client_secret_path": f"{CONTAINER_CONFIG_DIR}/oidc_client_secret",
        "scope": list(provider.scopes),
        "pkce": {"enabled": provider.pkce, "method": "S256"},
    }


def headscale_config(config: dict, provider: integration.OidcProvider | None) -> dict[str, Any]:
    domain = headscale_domain(config)
    rendered: dict[str, Any] = {
        "server_url": f"https://{domain}",
        "listen_addr": "0.0.0.0:8080",
        "metrics_listen_addr": "127.0.0.1:9090",
        "grpc_listen_addr": "127.0.0.1:50443",
        "grpc_allow_insecure": False,
        "trusted_proxies": list(TRUSTED_PROXIES),
        "noise": {"private_key_path": f"{CONTAINER_DATA_DIR}/noise_private.key"},
        "prefixes": {**prefixes(config), "allocation": "sequential"},
        "derp": derp_block(config),
        # Updates come through this kit (Renovate pins), not Headscale's checker.
        "disable_check_updates": True,
        "node": {"expiry": node_expiry(config)},
        "database": {
            "type": "sqlite",
            "sqlite": {"path": f"{CONTAINER_DATA_DIR}/db.sqlite", "write_ahead_log": True},
        },
        "tls_cert_path": "",
        "tls_key_path": "",
        "log": {"level": str(section(config, "headscale").get("log_level") or "info"), "format": "text"},
        "policy": {"mode": "file", "path": f"{CONTAINER_CONFIG_DIR}/policy.hujson"},
        "dns": {
            "magic_dns": magic_dns(config),
            "base_domain": base_domain(config),
            "override_local_dns": True,
            "nameservers": {"global": nameservers(config), "split": {}},
            "search_domains": [],
            # Never extra_records too: Headscale refuses both.
            "extra_records_path": f"{CONTAINER_CONFIG_DIR}/{EXTRA_RECORDS_NAME}",
        },
        "unix_socket": "/var/run/headscale/headscale.sock",
        "unix_socket_permission": "0770",
        "logtail": {"enabled": False},
    }
    oidc = oidc_block(provider)
    if oidc is not None:
        rendered["oidc"] = oidc
    return rendered


def access_mode() -> str:
    """The engine's access mode: public unless its sidecar says private."""
    if not ACCESS_SIDECAR.is_file():
        return "public"
    mode = str(load_yaml(ACCESS_SIDECAR).get("mode") or "public").strip().lower()
    if mode not in ACCESS_MODES:
        raise ValueError(f"{ACCESS_SIDECAR}: mode must be one of {', '.join(ACCESS_MODES)}")
    return mode


def policy_text(config: dict) -> str:
    path = policy_file(config)
    if path is not None:
        return path.read_text()
    policy = GUARDED_POLICY if access_mode() == "private" else DEFAULT_POLICY
    return json.dumps(policy, indent=2) + "\n"


def render_headscale_config(config: dict, provider: integration.OidcProvider | None) -> str:
    """Write config.yaml, policy, and the OIDC secret. Returns a fingerprint of all three."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(headscale_config(config, provider), default_flow_style=False, sort_keys=False)
    write_private(CONFIG_DIR / "config.yaml", "# Generated by headscale-easy-deploy apply.sh — edit deploy.yaml instead.\n" + body)
    policy = policy_text(config)
    write_private(CONFIG_DIR / "policy.hujson", policy)
    # Headscale stats the records file at start; it must exist.
    records, _ = dns_records(config, load_node_addresses())
    write_extra_records(records)
    secret_path = CONFIG_DIR / "oidc_client_secret"
    secret = ""
    if provider is not None:
        secret = provider.secret()
        write_private(secret_path, secret)
    elif secret_path.exists():
        secret_path.unlink()
    digest = hashlib.sha256()
    for part in (body, policy, secret):
        digest.update(part.encode())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def ensure_data_dir(config: dict) -> None:
    hostfs.ensure_writable_directory(str(data_dir(config)))
    if node_enabled(config):
        hostfs.ensure_writable_directory(str(node_state_dir(config)))


def runtime_overlay(config: dict, provider: integration.OidcProvider | None, fingerprint: str) -> dict:
    service: dict[str, Any] = {
        # A changed config, policy, or secret recreates the container; the
        # bind-mounted files alone would not make Headscale reload.
        "labels": {"eu.opencomp.easydeploy.config": fingerprint},
    }
    hosts = [headscale_domain(config)]
    if provider is not None and provider.local_domain:
        hosts.append(provider.local_domain)
    # Reach this VPS's names through Caddy on the host, not public DNS.
    service["extra_hosts"] = [f"{host}:host-gateway" for host in dict.fromkeys(hosts)]
    ports = []
    if derp_enabled(config):
        port = stun_port(config)
        ports.append(f"{port}:{port}/udp")
    if node_enabled(config):
        ports.append(f"127.0.0.1:{NODE_CONTROL_PORT}:8080")
    if ports:
        service["ports"] = ports
    return {"services": {"headscale": service}}


def derive_compose_files(config: dict) -> list[str]:
    files = ["docker-compose.yml"]
    files.append("integrate.yml" if proxy_mode(config) == "integrate" else "caddy.yml")
    if node_enabled(config):
        files.append("node.yml")
    return files


def compose_file_paths(config: dict) -> list[Path]:
    paths = [COMPOSE_DIR / name for name in derive_compose_files(config)]
    if RUNTIME_OVERLAY_PATH.is_file():
        paths.append(RUNTIME_OVERLAY_PATH)
    return paths


def site_blocks(config: dict) -> str:
    return (
        f"{headscale_domain(config)} {{\n"
        "\treverse_proxy headscale:8080 {\n"
        "\t\theader_up X-Real-IP {remote_host}\n"
        "\t}\n"
        "}"
    )


def render_caddyfile(config: dict) -> None:
    rendered = render_template(CADDY_TEMPLATE.read_text(), {"SITE_BLOCKS": site_blocks(config)})
    CADDYFILE.parent.mkdir(parents=True, exist_ok=True)
    CADDYFILE.write_text(rendered + "\n")


def render_integration_fragment(config: dict) -> None:
    INTEGRATION_DIR.mkdir(parents=True, exist_ok=True)
    INTEGRATION_CADDY_FRAGMENT.write_text(site_blocks(config) + "\n")


def compose_env_lines(config: dict) -> list[str]:
    lines = [
        f"HEADSCALE_IMAGE={image(config)}",
        f"HEADSCALE_CONFIG_DIR={CONFIG_DIR.resolve()}",
        f"HEADSCALE_DATA_DIR={data_dir(config)}",
    ]
    if proxy_mode(config) == "standalone":
        lines.append(f"HED_CADDYFILE={CADDYFILE.resolve()}")
    if node_enabled(config):
        lines.append(f"HEADSCALE_NODE_IMAGE={node_image(config)}")
        lines.append(f"HEADSCALE_NODE_STATE_DIR={node_state_dir(config)}")
    return lines


def write_compose_env(config: dict) -> None:
    COMPOSE_ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    COMPOSE_ENV_PATH.write_text("\n".join(compose_env_lines(config)) + "\n")
    COMPOSE_ENV_PATH.chmod(0o600)


def read_provider(config: dict) -> integration.OidcProvider | None:
    provider = integration.oidc_provider(config)
    if provider is None:
        return None
    try:
        provider.secret()
    except integration.MissingSecret as exc:
        raise RuntimeError(
            f"The OIDC client secret is not available yet ({exc}). Apply the Kanidm kit "
            "first (easydeploy-engine does this in order), then re-run apply.sh here."
        ) from exc
    return provider


def render_runtime_artifacts(config: dict, provider: integration.OidcProvider | None) -> None:
    ensure_data_dir(config)
    fingerprint = render_headscale_config(config, provider)
    RUNTIME_OVERLAY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RUNTIME_OVERLAY_PATH.open("w") as handle:
        yaml.safe_dump(runtime_overlay(config, provider, fingerprint), handle, default_flow_style=False)
    if proxy_mode(config) == "integrate":
        render_integration_fragment(config)
    else:
        render_caddyfile(config)
    write_compose_env(config)
    COMPOSE_FILES_LIST.write_text("".join(f"{path.resolve()}\n" for path in compose_file_paths(config)))


def docker_compose_cmd() -> list[str]:
    if shutil.which("docker"):
        result = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
        if result.returncode == 0:
            return ["docker", "compose"]
    compose = shutil.which("docker-compose")
    if compose:
        return [compose]
    raise RuntimeError("Docker Compose v2 is required (docker compose)")


def compose_env() -> dict[str, str]:
    env = os.environ.copy()
    env["COMPOSE_PROJECT_NAME"] = COMPOSE_PROJECT_NAME
    if COMPOSE_ENV_PATH.is_file():
        for line in COMPOSE_ENV_PATH.read_text().splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def run_compose(config: dict, *args: str) -> None:
    cmd = docker_compose_cmd()
    for compose_file in compose_file_paths(config):
        cmd.extend(["-f", str(compose_file)])
    cmd.extend(args)
    try:
        subprocess.run(cmd, cwd=COMPOSE_DIR, check=True, env=compose_env())
    except subprocess.CalledProcessError:
        if subprocess.run(["docker", "inspect", CONTAINER], capture_output=True).returncode == 0:
            print("\n--- headscale container logs (last 80 lines) ---", file=sys.stderr)
            subprocess.run(["docker", "logs", CONTAINER, "--tail", "80"], check=False)
        raise


def ensure_docker_network(name: str) -> None:
    if subprocess.run(["docker", "network", "inspect", name], capture_output=True).returncode != 0:
        subprocess.run(["docker", "network", "create", name], check=True)


def stop_standalone_caddy() -> None:
    if subprocess.run(["docker", "inspect", "headscale_caddy"], capture_output=True).returncode == 0:
        print("Stopping standalone headscale_caddy (integrate mode uses easydeploy-engine Caddy)…")
        subprocess.run(["docker", "stop", "headscale_caddy"], check=False)
        subprocess.run(["docker", "rm", "headscale_caddy"], check=False)


def reconcile_runtime(config: dict, *, skip_pull: bool = False) -> None:
    ensure_docker_network(KIT_NETWORK)
    if proxy_mode(config) == "integrate":
        ensure_docker_network(DEFAULT_INTEGRATE_NETWORK)
        stop_standalone_caddy()
    if not skip_pull:
        print("Pulling Headscale stack images…")
        run_compose(config, "pull")
    print("Starting Headscale stack…")
    try:
        run_compose(config, "up", "-d", "--wait", "--remove-orphans")
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("Docker Compose failed while starting the Headscale stack.") from exc


def issuer_reachable(provider: integration.OidcProvider) -> bool:
    """Whether the issuer answers the way the container reaches it.

    A local Kanidm is pinned to the host (extra_hosts host-gateway), so ask
    Caddy on 127.0.0.1 for its discovery document under its real name.
    """
    cmd = ["curl", "-fsS", "-o", "/dev/null", "--max-time", "10"]
    if provider.local_domain:
        cmd += ["--resolve", f"{provider.local_domain}:443:127.0.0.1"]
    cmd.append(provider.discovery_url)
    try:
        return subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:
        return False


def oidc_pending() -> bool:
    return OIDC_STATE_PATH.is_file() and to_bool(load_yaml(OIDC_STATE_PATH).get("pending"))


def set_oidc_pending(pending: bool) -> None:
    save_yaml(OIDC_STATE_PATH, {"pending": pending})


def restart_headscale() -> None:
    subprocess.run(["docker", "restart", CONTAINER], check=True, capture_output=True)


def settle_oidc(provider: integration.OidcProvider | None) -> list[str]:
    """Make sure the running Headscale loaded its OIDC provider.

    Headscale reads the issuer's discovery document once, at start. When the
    issuer was unreachable then (fresh engine deploy: Caddy starts after the
    kits), it serves without OIDC; restart it once the issuer answers.
    """
    if provider is None:
        if OIDC_STATE_PATH.exists():
            OIDC_STATE_PATH.unlink()
        return []
    if not issuer_reachable(provider):
        set_oidc_pending(True)
        return [
            f"Note: {provider.issuer} is not reachable yet; Headscale will load it on the "
            "next apply (easydeploy-engine retries once its Caddy is up)."
        ]
    if oidc_pending():
        print("OIDC issuer is reachable now; restarting Headscale so it signs people in…")
        restart_headscale()
    set_oidc_pending(False)
    return []


def docker_exec(container: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "exec", container, *args], capture_output=True, text=True)


def node_status(timeout: float = 30.0) -> dict:
    """tailscaled's status, waiting for it to start answering after compose up."""
    deadline = time.monotonic() + timeout
    while True:
        result = docker_exec(NODE_CONTAINER, "tailscale", "status", "--json")
        if result.stdout.strip():
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError:
                pass
        if time.monotonic() >= deadline:
            detail = (result.stderr or result.stdout).strip()
            raise RuntimeError(f"{NODE_CONTAINER} is not answering ({detail or 'no output'}).")
        time.sleep(1)


# tailscaled reports these while it starts and reconnects with the identity it
# already has. They do not mean it needs to sign in.
TRANSIENT_NODE_STATES = frozenset({"NoState", "Starting"})


def settled_node_status(timeout: float = 30.0) -> dict:
    """tailscaled's status once it has left its start-up states.

    Right after its container is recreated, tailscaled reports NoState or
    Starting for a few seconds before Running. Signing in again then would
    replace a working identity, so wait for it to settle first.
    """
    deadline = time.monotonic() + timeout
    while True:
        status = node_status(timeout=max(1.0, deadline - time.monotonic()))
        if status.get("BackendState") not in TRANSIENT_NODE_STATES or time.monotonic() >= deadline:
            return status
        time.sleep(1)


def create_node_key() -> str:
    """A single-use key, valid for ten minutes, that tags the device tag:server."""
    # Headscale may still be starting (settle_oidc can restart it just before).
    deadline = time.monotonic() + 30
    while True:
        result = docker_exec(
            CONTAINER, "headscale", "preauthkeys", "create",
            "--tags", NODE_TAG, "--expiration", "10m", "--output", "json",
        )
        if result.returncode == 0 or time.monotonic() >= deadline:
            break
        time.sleep(1)
    if result.returncode != 0:
        raise RuntimeError(f"Could not create a pre-auth key for this server: {result.stderr.strip()}")
    return str(json.loads(result.stdout)["key"])


def node_summary(status: dict) -> dict[str, Any]:
    me = status.get("Self") or {}
    return {
        "name": str(me.get("DNSName") or "").rstrip("."),
        "addresses": list(me.get("TailscaleIPs") or []),
    }


def join_tailnet(config: dict) -> dict[str, Any] | None:
    """Sign this server's tailscaled in to Headscale, once. Returns its name and addresses."""
    if not node_enabled(config):
        return None
    hostname = node_hostname(config)
    status = settled_node_status()
    state = status.get("BackendState")
    if state == "Starting" and (status.get("Self") or {}).get("TailscaleIPs"):
        # Still connecting after the wait, but it holds an identity: signing in
        # again would not make the control server any easier to reach.
        print(f"Warning: {NODE_CONTAINER} is still connecting; not signing it in again.", file=sys.stderr)
        return node_summary(status)
    if state != "Running":
        print(f"Joining this server to the tailnet as {hostname}…")
        result = docker_exec(
            NODE_CONTAINER, "tailscale", "up",
            "--reset",
            f"--login-server={NODE_CONTROL_URL}",
            f"--authkey={create_node_key()}",
            f"--hostname={hostname}",
            # Keep the host's own resolver; MagicDNS would take over /etc/resolv.conf.
            "--accept-dns=false",
            "--timeout=60s",
        )
        if result.returncode != 0:
            raise RuntimeError(f"This server could not join the tailnet: {(result.stderr or result.stdout).strip()}")
        status = node_status()
    elif str((status.get("Self") or {}).get("HostName") or "") != hostname:
        docker_exec(NODE_CONTAINER, "tailscale", "set", f"--hostname={hostname}")
        status = node_status()
    summary = node_summary(status)
    save_node_addresses(summary["addresses"])
    return summary


def refresh_dns_records(config: dict, node: dict[str, Any] | None) -> list[str]:
    """Rewrite the MagicDNS records with this server's current addresses."""
    addresses = node["addresses"] if node is not None else []
    if node is None and node_enabled(config):
        addresses = load_node_addresses()
    records, notes = dns_records(config, addresses)
    if write_extra_records(records):
        print(f"MagicDNS: {len(records)} extra record(s) published.")
    return notes


def dns_only() -> None:
    """Engine hook after it writes the DNS sidecar: refresh records, no restart."""
    config = load_config()
    validate_config(config)
    node = None
    if node_enabled(config) and subprocess.run(["docker", "inspect", NODE_CONTAINER], capture_output=True).returncode == 0:
        try:
            node = node_summary(node_status(timeout=10))
        except RuntimeError:
            node = None
        if node is not None and node["addresses"]:
            save_node_addresses(node["addresses"])
        else:
            node = None
    for note in refresh_dns_records(config, node):
        print(note)


def reload_identity() -> None:
    """Engine hook after shared Caddy starts: load OIDC if Headscale started without it."""
    config = load_config()
    provider = integration.oidc_provider(config)
    if provider is None or not oidc_pending():
        print("Headscale OIDC: nothing to reload.")
        return
    notes = settle_oidc(provider)
    if notes:
        raise RuntimeError(notes[0])
    print("Headscale OIDC: loaded.")


def print_summary(
    config: dict,
    provider: integration.OidcProvider | None,
    notes: list[str],
    node: dict[str, Any] | None = None,
) -> None:
    domain = headscale_domain(config)
    print()
    print("=== Deployment summary ===")
    print(f"  Login server:  https://{domain}")
    print(f"  Join a device: tailscale up --login-server https://{domain}")
    if provider is not None:
        who = f"members of the Kanidm group {provider.group!r}" if provider.group else "people"
        print(f"  Sign-in:       {provider.name} ({who})")
    else:
        print("  Sign-in:       pre-auth keys only (bash headscale.sh preauthkeys create --user <id>)")
    if magic_dns(config):
        print(f"  MagicDNS:      <device>.{base_domain(config)}")
    if node is not None:
        where = ", ".join(node["addresses"]) or "no address yet"
        print(f"  This server:   {node['name'] or node_hostname(config)} ({where})")
    if derp_enabled(config):
        print(f"  Relay:         embedded DERP (open UDP {stun_port(config)} in the firewall for STUN)")
    else:
        print("  Relay:         Tailscale's public DERP servers")
    print(f"  Admin CLI:     bash headscale.sh <command>   e.g. bash headscale.sh nodes list")
    print(f"  Proxy:         {proxy_mode(config)}")
    print(f"  Data:          {data_dir(config)}")
    for note in notes:
        print(f"  {note}")


def reconcile_backup_schedule() -> None:
    try:
        result = subprocess.run(
            ["bash", str(PROJECT_ROOT / "backup.sh"), "--schedule"],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        print(f"Backup schedule: {detail.strip()}", file=sys.stderr)
        return
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    print(f"Backup schedule: {result.stdout.strip() or 'Automatic backup timer reconciled.'}")


def apply_configuration(*, skip_runtime: bool = False, skip_pull: bool = False) -> None:
    config = load_config()
    validate_config(config)
    validate_backup_config(DEPLOY_PATH)
    load_or_create_secrets(config)
    provider = read_provider(config)
    render_runtime_artifacts(config, provider)
    notes: list[str] = []
    node = None
    if not skip_runtime:
        reconcile_runtime(config, skip_pull=skip_pull)
        notes = settle_oidc(provider)
        node = join_tailnet(config)
        notes += refresh_dns_records(config, node)
        from scripts.update import record_current_lock

        record_current_lock()
    if not edlog.is_quiet():
        print_summary(config, provider, notes, node)
    reconcile_backup_schedule()


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply headscale-easy-deploy configuration")
    parser.add_argument("--skip-runtime", action="store_true",
                        help="Render configs and secrets only; do not run docker compose")
    parser.add_argument("--skip-pull", action="store_true", help="Skip docker compose pull before up")
    parser.add_argument("--reload-identity", action="store_true",
                        help="Restart Headscale if it started before its OIDC issuer was reachable")
    parser.add_argument("--dns-records", action="store_true",
                        help="Rewrite MagicDNS records from deploy.yaml and the engine sidecar (no restart)")
    args = parser.parse_args()
    try:
        if args.reload_identity:
            reload_identity()
            return
        if args.dns_records:
            dns_only()
            return
        apply_configuration(skip_runtime=args.skip_runtime, skip_pull=args.skip_pull)
    except (FileNotFoundError, ValueError, RuntimeError, PermissionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
