"""Read the OIDC settings Headscale signs people in with.

easydeploy-engine writes .headscale-easy-deploy/integration/oidc-provider.yaml
when Kanidm runs on the same VPS. Its client secret is a {file, key} reference
to the file the Kanidm kit writes when it applies, resolved here at this kit's
apply time. Without the sidecar, an operator can describe any OpenID Connect
provider under auth.oidc in deploy.yaml.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = PROJECT_ROOT / ".headscale-easy-deploy" / "integration"
OIDC_SIDECAR = INTEGRATION_DIR / "oidc-provider.yaml"
DEFAULT_SCOPES = ("openid", "profile", "email")


class MissingSecret(LookupError):
    """A referenced secret file or key does not exist (yet)."""


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _load(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a mapping")
    return data


def resolve_secret(ref: Any, *, base: Path = PROJECT_ROOT) -> str:
    """Resolve a {file, key} reference (dotted key path) or return a literal string."""
    if isinstance(ref, str):
        return ref
    if not isinstance(ref, dict) or not ref.get("file") or not ref.get("key"):
        raise ValueError(f"Secret reference must be {{file, key}}, got {ref!r}")
    path = Path(str(ref["file"])).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    if not path.is_file():
        raise MissingSecret(f"{path} does not exist")
    value: Any = _load(path)
    for part in str(ref["key"]).split("."):
        if not isinstance(value, dict) or part not in value:
            raise MissingSecret(f"{path} has no key {ref['key']!r}")
        value = value[part]
    text = str(value or "").strip()
    if not text:
        raise MissingSecret(f"{path} key {ref['key']!r} is empty")
    return text


@dataclass(frozen=True)
class OidcProvider:
    name: str
    issuer: str
    client_id: str
    client_secret: Any
    scopes: tuple[str, ...]
    pkce: bool
    # Host Headscale must reach through Caddy on this VPS; empty for remote IdPs.
    local_domain: str = ""
    group: str = ""

    @property
    def discovery_url(self) -> str:
        return f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"

    def secret(self) -> str:
        return resolve_secret(self.client_secret)


def _scopes(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list):
        return DEFAULT_SCOPES
    scopes = tuple(str(item).strip() for item in raw if str(item).strip())
    return scopes or DEFAULT_SCOPES


def _from_sidecar(path: Path) -> OidcProvider | None:
    data = _load(path)
    if not data or str(data.get("provider") or "kanidm").strip().lower() != "kanidm":
        return None
    for key in ("domain", "issuer", "client_id", "client_secret"):
        if not data.get(key):
            raise ValueError(f"{path}: missing {key}")
    return OidcProvider(
        name=str(data.get("name") or "Kanidm"),
        issuer=str(data["issuer"]).strip(),
        client_id=str(data["client_id"]).strip(),
        client_secret=data["client_secret"],
        scopes=_scopes(data.get("scopes")),
        # Kanidm requires PKCE (S256) for every client.
        pkce=True,
        local_domain=str(data["domain"]).strip(),
        group=str(data.get("group") or "").strip(),
    )


def _from_deploy(oidc: dict) -> OidcProvider | None:
    issuer = str(oidc.get("issuer") or "").strip()
    if not issuer:
        return None
    for key in ("client_id", "client_secret"):
        if not oidc.get(key):
            raise ValueError(f"auth.oidc.{key} is required when auth.oidc.issuer is set")
    return OidcProvider(
        name=str(oidc.get("name") or "OpenID Connect"),
        issuer=issuer,
        client_id=str(oidc["client_id"]).strip(),
        client_secret=oidc["client_secret"],
        scopes=_scopes(oidc.get("scopes")),
        pkce=to_bool(oidc.get("pkce", True)),
    )


def oidc_provider(config: dict, path: Path | None = None) -> OidcProvider | None:
    """The engine sidecar unless the operator opted out, else auth.oidc in deploy.yaml."""
    path = path or OIDC_SIDECAR
    auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
    oidc = auth.get("oidc") if isinstance(auth.get("oidc"), dict) else {}
    managed = "managed" not in oidc or to_bool(oidc.get("managed"))
    if managed:
        provider = _from_sidecar(path)
        if provider is not None:
            return provider
    return _from_deploy(oidc)
