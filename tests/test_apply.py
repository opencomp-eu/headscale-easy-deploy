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

    def __init__(self, state: str, hostname: str = "server", starting: list[str] | None = None):
        self.state = state
        self.hostname = hostname
        self.calls: list[tuple[str, ...]] = []
        # States reported before self.state, as tailscaled does after a restart.
        self.starting = list(starting or [])

    def status(self) -> str:
        state = self.starting.pop(0) if self.starting else self.state
        me = {"HostName": self.hostname, "DNSName": f"{self.hostname}.tailnet.acme.test."}
        if state in ("Running", "Starting"):
            me["TailscaleIPs"] = ["100.64.0.1", "fd7a:115c:a1e0::1"]
        return json.dumps({"BackendState": state, "Self": me})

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


def test_join_tailnet_signs_in_once_with_a_tagged_key(tmp_path: Path, state: Path, monkeypatch):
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
    assert apply.load_node_addresses() == ["100.64.0.1", "fd7a:115c:a1e0::1"]

    fake.calls.clear()
    apply.join_tailnet(base_config(tmp_path))
    assert [c[1:3] for c in fake.calls] == [("tailscale", "status")]


def test_join_tailnet_renames_without_signing_in_again(tmp_path: Path, state: Path, monkeypatch):
    fake = FakeDocker("Running", hostname="old")
    monkeypatch.setattr(apply, "docker_exec", fake)
    node = apply.join_tailnet(base_config(tmp_path))
    assert ("headscale_node", "tailscale", "set", "--hostname=server") in fake.calls
    assert not any(c[1:3] == ("tailscale", "up") for c in fake.calls)
    assert node is not None and node["name"] == "server.tailnet.acme.test"


def test_join_tailnet_off(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(apply, "docker_exec", lambda *a: pytest.fail("docker exec called"))
    assert apply.join_tailnet(base_config(tmp_path, node={"enabled": False})) is None


def write_dns_sidecar(state: Path, **data) -> None:
    path = state / "integration" / "dns-records.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


def read_records(state: Path) -> list[dict]:
    return json.loads((state / "config" / apply.EXTRA_RECORDS_NAME).read_text())


def test_records_live_in_a_watched_file(tmp_path: Path, state: Path, provider):
    record = {"name": "grafana.acme.test", "type": "A", "value": "100.64.0.9"}
    apply.render_runtime_artifacts(base_config(tmp_path, dns={"base_domain": "tailnet.acme.test", "extra_records": [record]}), provider)
    dns = yaml.safe_load((state / "config" / "config.yaml").read_text())["dns"]
    # Headscale refuses extra_records and extra_records_path together.
    assert "extra_records" not in dns
    assert dns["extra_records_path"] == f"/etc/headscale/{apply.EXTRA_RECORDS_NAME}"
    assert read_records(state) == [record]


def test_records_file_exists_even_when_empty(tmp_path: Path, state: Path, provider):
    apply.render_runtime_artifacts(base_config(tmp_path), provider)
    assert read_records(state) == []


def test_engine_server_names_get_this_servers_addresses(tmp_path: Path, state: Path):
    write_dns_sidecar(state, server_names=["cloud.acme.test", "Admin.acme.test."])
    records, notes = apply.dns_records(base_config(tmp_path), ["100.64.0.1", "fd7a:115c:a1e0::1"])
    assert notes == []
    assert records == [
        {"name": "cloud.acme.test", "type": "A", "value": "100.64.0.1"},
        {"name": "cloud.acme.test", "type": "AAAA", "value": "fd7a:115c:a1e0::1"},
        {"name": "admin.acme.test", "type": "A", "value": "100.64.0.1"},
        {"name": "admin.acme.test", "type": "AAAA", "value": "fd7a:115c:a1e0::1"},
    ]


def test_server_names_wait_for_the_server_to_join(tmp_path: Path, state: Path):
    write_dns_sidecar(state, server_names=["cloud.acme.test"])
    records, notes = apply.dns_records(base_config(tmp_path), [])
    assert records == [] and "wait" in notes[0]


def test_login_server_cannot_be_tailnet_only(tmp_path: Path, state: Path):
    write_dns_sidecar(state, server_names=["vpn.acme.test"])
    with pytest.raises(ValueError, match="login server"):
        apply.dns_records(base_config(tmp_path), ["100.64.0.1"])


def test_record_type_must_match_address(tmp_path: Path):
    bad = {"name": "x.acme.test", "type": "A", "value": "fd7a:115c:a1e0::1"}
    with pytest.raises(ValueError, match="does not match"):
        apply.validate_config(base_config(tmp_path, dns={"base_domain": "tailnet.acme.test", "extra_records": [bad]}))


def test_records_change_without_recreating_headscale(tmp_path: Path, state: Path, provider):
    config = base_config(tmp_path)
    first = apply.render_headscale_config(config, provider)
    write_dns_sidecar(state, server_names=["cloud.acme.test"])
    apply.save_node_addresses(["100.64.0.1"])
    assert apply.render_headscale_config(config, provider) == first
    assert read_records(state) == [{"name": "cloud.acme.test", "type": "A", "value": "100.64.0.1"}]


def test_refresh_reports_only_real_changes(tmp_path: Path, state: Path, capsys):
    config = base_config(tmp_path)
    write_dns_sidecar(state, server_names=["cloud.acme.test"])
    node = {"name": "server.tailnet.acme.test", "addresses": ["100.64.0.1"]}
    apply.refresh_dns_records(config, node)
    assert "published" in capsys.readouterr().out
    apply.refresh_dns_records(config, node)
    assert "published" not in capsys.readouterr().out


def test_join_tailnet_waits_for_a_restarted_node(tmp_path: Path, state: Path, monkeypatch):
    # After its container is recreated, tailscaled says NoState, then Starting,
    # then Running with the identity it already had.
    fake = FakeDocker("Running", starting=["NoState", "Starting"])
    monkeypatch.setattr(apply, "docker_exec", fake)
    monkeypatch.setattr(apply.time, "sleep", lambda _: None)
    node = apply.join_tailnet(base_config(tmp_path))
    assert not any(c[1:3] == ("tailscale", "up") for c in fake.calls)
    assert not any(c[1:3] == ("headscale", "preauthkeys") for c in fake.calls)
    assert node is not None and node["addresses"] == ["100.64.0.1", "fd7a:115c:a1e0::1"]


def test_join_tailnet_does_not_sign_in_a_node_that_stays_connecting(tmp_path: Path, state: Path, monkeypatch):
    fake = FakeDocker("Starting")
    monkeypatch.setattr(apply, "docker_exec", fake)
    monkeypatch.setattr(apply, "settled_node_status", lambda timeout=30.0: json.loads(fake.status()))
    node = apply.join_tailnet(base_config(tmp_path))
    assert not any(c[1:3] == ("tailscale", "up") for c in fake.calls)
    assert node is not None and node["addresses"]


def test_private_access_uses_the_guarded_policy(tmp_path: Path, state: Path):
    config = base_config(tmp_path)
    assert json.loads(apply.policy_text(config)) == apply.DEFAULT_POLICY
    (state / "integration").mkdir(parents=True)
    (state / "integration" / "access.yaml").write_text("mode: private\n")
    policy = json.loads(apply.policy_text(config))
    assert policy == apply.GUARDED_POLICY
    assert policy["tagOwners"] == {apply.NODE_TAG: []}
    assert {"src": ["*"], "dst": ["*"], "ip": ["*"]} not in policy["grants"]


def test_operator_policy_wins_over_private_access(tmp_path: Path, state: Path):
    policy = tmp_path / "policy.hujson"
    policy.write_text('{"grants": []}\n')
    (state / "integration").mkdir(parents=True)
    (state / "integration" / "access.yaml").write_text("mode: private\n")
    config = base_config(tmp_path, policy={"file": str(policy)})
    assert apply.policy_text(config) == '{"grants": []}\n'


def test_unknown_access_mode_is_refused(tmp_path: Path, state: Path):
    (state / "integration").mkdir(parents=True)
    (state / "integration" / "access.yaml").write_text("mode: hidden\n")
    with pytest.raises(ValueError, match="mode must be"):
        apply.access_mode()
