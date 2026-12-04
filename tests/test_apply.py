from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import apply, integration
from tests.conftest import base_config


def kanidm_sidecar(tmp_path: Path, *, secret: bool = True) -> Path:
    secret_file = tmp_path / "kanidm" / "headscale.yaml"
    if secret:
        secret_file.parent.mkdir(parents=True)
        secret_file.write_text(yaml.safe_dump({"client_secret": "s3cret"}))
    sidecar = tmp_path / "oidc-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "name": "Kanidm",
                "domain": "idm.acme.test",
                "issuer": "https://idm.acme.test/oauth2/openid/headscale",
                "client_id": "headscale",
                "client_secret": {"file": str(secret_file), "key": "client_secret"},
                "scopes": ["openid", "profile", "email"],
                "group": "tailnet-users",
            }
        )
    )
    return sidecar


@pytest.fixture
def provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> integration.OidcProvider:
    monkeypatch.setattr(integration, "OIDC_SIDECAR", kanidm_sidecar(tmp_path))
    found = integration.oidc_provider({})
    assert found is not None
    return found


def test_base_domain_must_not_contain_server(tmp_path: Path):
    apply.validate_config(base_config(tmp_path))
    for bad in ("acme.test", "vpn.acme.test"):
        with pytest.raises(ValueError, match="must not be"):
            apply.validate_config(base_config(tmp_path, dns={"base_domain": bad}))


def test_prefixes_must_be_inside_tailscale_ranges(tmp_path: Path):
    with pytest.raises(ValueError, match="prefixes.v4"):
        apply.validate_config(base_config(tmp_path, prefixes={"v4": "10.0.0.0/8"}))
    apply.validate_config(base_config(tmp_path, prefixes={"v4": "100.100.0.0/16"}))


def test_node_expiry_is_a_go_duration(tmp_path: Path):
    config = base_config(tmp_path)
    config["headscale"]["node_expiry"] = "180d"
    with pytest.raises(ValueError, match="node_expiry"):
        apply.validate_config(config)


def test_kanidm_sidecar_gives_pkce_and_secret(provider):
    assert provider.pkce is True
    assert provider.secret() == "s3cret"
    assert provider.local_domain == "idm.acme.test"
    assert provider.discovery_url.endswith("/oauth2/openid/headscale/.well-known/openid-configuration")


def test_opt_out_ignores_sidecar(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(integration, "OIDC_SIDECAR", kanidm_sidecar(tmp_path))
    assert integration.oidc_provider({"auth": {"oidc": {"managed": False}}}) is None
    manual = integration.oidc_provider(
        {"auth": {"oidc": {"managed": False, "issuer": "https://sso.example/", "client_id": "hs", "client_secret": "x"}}}
    )
    assert manual is not None and manual.issuer == "https://sso.example/" and manual.local_domain == ""


def test_missing_kanidm_secret_explains_order(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(integration, "OIDC_SIDECAR", kanidm_sidecar(tmp_path, secret=False))
    with pytest.raises(RuntimeError, match="Apply the Kanidm kit first"):
        apply.read_provider({})


def test_rendered_config(tmp_path: Path, state: Path, provider):
    config = base_config(tmp_path)
    apply.render_runtime_artifacts(config, provider)

    rendered = yaml.safe_load((state / "config" / "config.yaml").read_text())
    assert rendered["server_url"] == "https://vpn.acme.test"
    assert rendered["dns"]["base_domain"] == "tailnet.acme.test"
    assert rendered["derp"]["server"]["enabled"] is True
    assert rendered["derp"]["server"]["stun_listen_addr"] == "0.0.0.0:3479"
    assert rendered["derp"]["urls"] == []
    oidc = rendered["oidc"]
    assert oidc["issuer"] == "https://idm.acme.test/oauth2/openid/headscale"
    assert oidc["pkce"] == {"enabled": True, "method": "S256"}
    assert oidc["only_start_if_oidc_is_available"] is False
    assert "client_secret" not in oidc
    assert (state / "config" / "oidc_client_secret").read_text() == "s3cret"
    assert oct((state / "config" / "oidc_client_secret").stat().st_mode)[-3:] == "600"
    assert json.loads((state / "config" / "policy.hujson").read_text()) == apply.DEFAULT_POLICY

    overlay = yaml.safe_load((state / "compose" / "runtime.yml").read_text())["services"]["headscale"]
    assert overlay["ports"] == ["3479:3479/udp", f"127.0.0.1:{apply.NODE_CONTROL_PORT}:8080"]
    assert overlay["extra_hosts"] == ["vpn.acme.test:host-gateway", "idm.acme.test:host-gateway"]
    assert (state / "integration" / "caddy.caddy").read_text().startswith("vpn.acme.test {")
    files = (state / "compose" / "files.txt").read_text()
    assert "integrate.yml" in files and "caddy.yml" not in files
    assert "node.yml" in files
    env = (state / "compose.env").read_text()
    assert "HEADSCALE_NODE_IMAGE=docker.io/tailscale/tailscale:" in env
    assert f"HEADSCALE_NODE_STATE_DIR={tmp_path / 'node'}" in env


def test_config_change_changes_container_label(tmp_path: Path, state: Path, provider):
    config = base_config(tmp_path)
    label = "eu.opencomp.easydeploy.config"
    first = apply.render_headscale_config(config, provider)
    assert apply.render_headscale_config(config, provider) == first
    config["dns"]["base_domain"] = "ts.acme.test"
    assert apply.render_headscale_config(config, provider) != first
    assert label in apply.runtime_overlay(config, provider, first)["services"]["headscale"]["labels"]


def test_without_derp_uses_tailscale_relays_and_no_stun(tmp_path: Path, state: Path):
    config = base_config(
        tmp_path, derp={"enabled": False}, node={"enabled": False}, proxy={"mode": "standalone"}
    )
    apply.render_runtime_artifacts(config, None)
    rendered = yaml.safe_load((state / "config" / "config.yaml").read_text())
    assert rendered["derp"]["urls"] == [apply.TAILSCALE_DERP_MAP]
    assert "oidc" not in rendered
    overlay = yaml.safe_load((state / "compose" / "runtime.yml").read_text())["services"]["headscale"]
    assert "ports" not in overlay
    files = (state / "compose" / "files.txt").read_text()
    assert "caddy.yml" in files and "node.yml" not in files
    assert "HEADSCALE_NODE_IMAGE" not in (state / "compose.env").read_text()


def test_operator_policy_file_is_used(tmp_path: Path, state: Path):
    policy = tmp_path / "policy.hujson"
    policy.write_text('{"grants": []}\n')
    config = base_config(tmp_path, policy={"file": str(policy)})
    apply.validate_config(config)
    apply.render_runtime_artifacts(config, None)
    assert (state / "config" / "policy.hujson").read_text() == '{"grants": []}\n'


def test_settle_oidc_restarts_once_issuer_answers(state: Path, provider, monkeypatch):
    restarts: list[bool] = []
    monkeypatch.setattr(apply, "restart_headscale", lambda: restarts.append(True))
    monkeypatch.setattr(apply, "issuer_reachable", lambda _p: False)
    notes = apply.settle_oidc(provider)
    assert apply.oidc_pending() and "not reachable yet" in notes[0]
    assert restarts == []

    monkeypatch.setattr(apply, "issuer_reachable", lambda _p: True)
    assert apply.settle_oidc(provider) == []
    assert restarts == [True] and not apply.oidc_pending()
    apply.settle_oidc(provider)
    assert restarts == [True]


def test_issuer_probe_pins_local_kanidm_to_loopback(provider, monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(
        apply.subprocess, "run", lambda cmd, **_k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0)
    )
    assert apply.issuer_reachable(provider)
    assert "--resolve" in seen[0] and "idm.acme.test:443:127.0.0.1" in seen[0]


def test_default_policy_lets_the_server_tag_itself():
    assert apply.DEFAULT_POLICY["tagOwners"] == {apply.NODE_TAG: []}


def test_node_hostname_is_one_label(tmp_path: Path):
    with pytest.raises(ValueError, match="node.hostname"):
        apply.validate_config(base_config(tmp_path, node={"hostname": "srv.acme"}))
    apply.validate_config(base_config(tmp_path, node={"enabled": False, "hostname": "srv.acme"}))


def test_operator_policy_without_server_tag_warns(tmp_path: Path, capsys):
    policy = tmp_path / "policy.hujson"
    policy.write_text('{"grants": []}\n')
    apply.validate_config(base_config(tmp_path, policy={"file": str(policy)}))
    assert "tag:server" in capsys.readouterr().err


class FakeDocker:
    """Stands in for docker exec against headscale and headscale_node."""

    def __init__(self, state: str, hostname: str = "server"):
        self.state = state
        self.hostname = hostname
        self.calls: list[tuple[str, ...]] = []

    def status(self) -> str:
        me = {"HostName": self.hostname, "DNSName": f"{self.hostname}.tailnet.acme.test."}
        if self.state == "Running":
            me["TailscaleIPs"] = ["100.64.0.1", "fd7a:115c:a1e0::1"]
        return json.dumps({"BackendState": self.state, "Self": me})

    def __call__(self, container: str, *args: str) -> subprocess.CompletedProcess:
        self.calls.append((container, *args))
        out = ""
        if args[:2] == ("tailscale", "status"):
            out = self.status()
        elif args[:2] == ("headscale", "preauthkeys"):
            out = json.dumps({"key": "hskey-auth-test"})
        elif args[:2] == ("tailscale", "up"):
            self.state = "Running"
        elif args[:2] == ("tailscale", "set"):
            self.hostname = args[2].split("=", 1)[1]
        return subprocess.CompletedProcess(args, 0, out, "")


def test_join_tailnet_signs_in_once_with_a_tagged_key(tmp_path: Path, monkeypatch):
    fake = FakeDocker("NeedsLogin")
    monkeypatch.setattr(apply, "docker_exec", fake)
    node = apply.join_tailnet(base_config(tmp_path))
    assert node == {"name": "server.tailnet.acme.test", "addresses": ["100.64.0.1", "fd7a:115c:a1e0::1"]}
    key = next(c for c in fake.calls if c[1:3] == ("headscale", "preauthkeys"))
    assert key[0] == "headscale" and "tag:server" in key and "10m" in key
    up = next(c for c in fake.calls if c[1:3] == ("tailscale", "up"))
    assert up[0] == "headscale_node"
    assert f"--login-server={apply.NODE_CONTROL_URL}" in up
    assert "--authkey=hskey-auth-test" in up and "--accept-dns=false" in up

    fake.calls.clear()
    apply.join_tailnet(base_config(tmp_path))
    assert [c[1:3] for c in fake.calls] == [("tailscale", "status")]


def test_join_tailnet_renames_without_signing_in_again(tmp_path: Path, monkeypatch):
    fake = FakeDocker("Running", hostname="old")
    monkeypatch.setattr(apply, "docker_exec", fake)
    node = apply.join_tailnet(base_config(tmp_path))
    assert ("headscale_node", "tailscale", "set", "--hostname=server") in fake.calls
    assert not any(c[1:3] == ("tailscale", "up") for c in fake.calls)
    assert node is not None and node["name"] == "server.tailnet.acme.test"


def test_join_tailnet_off(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(apply, "docker_exec", lambda *a: pytest.fail("docker exec called"))
    assert apply.join_tailnet(base_config(tmp_path, node={"enabled": False})) is None
