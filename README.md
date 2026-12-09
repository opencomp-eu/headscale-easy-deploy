# Headscale Easy Deploy

A private [Tailscale](https://tailscale.com/) network (a *tailnet*) for a workspace, run by [Headscale](https://headscale.net/), the open-source Tailscale control server. People install the ordinary Tailscale app on a laptop or phone, point it at this server, and sign in with their workspace (Kanidm) account. Device coordination, relaying, and the user list stay on this VPS; Tailscale Inc. is not involved.

On an [easydeploy-engine](https://github.com/opencomp-eu/easydeploy-engine) VPS, Headscale is an optional add-on on either deployment path. The engine registers it with Kanidm, so there is nothing to paste by hand.

## Quick start

With the engine (recommended), run `bash wizard.sh` in `easydeploy-engine` and answer **y** to *Enable Headscale*, or set `services.headscale.enabled: true` in `engine.yaml` and run `bash apply.sh` there.

On its own:

```bash
git clone --recurse-submodules https://github.com/opencomp-eu/headscale-easy-deploy.git
cd headscale-easy-deploy
bash wizard.sh
```

Before you start:

- Point DNS for the login server (for example `vpn.example.com`) at the server.
- Open TCP 443 and, with the embedded relay, UDP 3479 (STUN). Opening UDP 41641 lets devices reach this server directly instead of through the relay.

## Joining the tailnet

```bash
tailscale up --login-server https://vpn.example.com
```

The command opens a browser at Kanidm. Only members of the Kanidm group **`tailnet-users`** may join. The person who ran the setup wizard is added automatically. Add others to the group in the Kanidm Admin UI (`https://admin.<organisation domain>`), or list it under that person's `groups` in the Kanidm kit's `deploy.yaml`.

On phones and desktops, open Tailscale's settings, choose *Use a custom coordination server* (or *Alternate server*), and enter `https://vpn.example.com`.

Servers and other devices without a browser use a pre-auth key:

```bash
bash headscale.sh users list                                  # find the user ID
bash headscale.sh preauthkeys create --user 1 --expiration 1h
tailscale up --login-server https://vpn.example.com --authkey <key>
```

## This server on the tailnet

The VPS joins its own tailnet as `server.<dns.base_domain>` (for example `server.tailnet.example.com`). Anyone on the tailnet can then reach it, and every service it publishes, at its tailnet address: SSH, or a service you keep off the public internet. `apply.sh` prints the address under *This server*.

How it works:

- A `tailscaled` container (`headscale_node`) runs in the host's network namespace, so the host gets a `tailscale0` interface.
- `apply.sh` signs it in once, with a single-use pre-auth key that is valid for ten minutes. It signs in against Headscale on `127.0.0.1:18080`, so it needs neither Caddy nor public DNS.
- The server joins as `tag:server`, not as a person, so it never expires and does not depend on anyone's account. Its identity lives in `node.state_dir` and is part of backups, so a restore brings the server back at the same address.
- It keeps the host's own DNS settings (`--accept-dns=false`).

To serve a service's normal name inside the tailnet, map it to the server's tailnet address in `dns.extra_records`. Turn the whole thing off with `node.enabled: false`.

### MagicDNS records

`apply.sh` writes every MagicDNS record to `.headscale-easy-deploy/config/extra-records.json`. Headscale watches that file, so changed records reach devices without a restart. The file merges two sources:

- `dns.extra_records` in `deploy.yaml`;
- `.headscale-easy-deploy/integration/dns-records.yaml`, written by easydeploy-engine. Its `server_names` list holds names that answer, inside the tailnet only, with this server's tailnet IPv4 and IPv6 addresses. Its `records` list holds extra explicit records.

```yaml
# .headscale-easy-deploy/integration/dns-records.yaml
server_names:
  - cloud.example.com
records: []
```

After changing the sidecar, run `bash apply.sh --dns-records`. It rewrites the file without touching containers. The login server (`headscale.domain`) cannot be a server name, because devices have to reach it over the internet to sign in.

If you set your own `policy.file`, define the tag: `"tagOwners": {"tag:server": []}`.

```bash
docker exec headscale_node tailscale status    # the tailnet as this server sees it
```

### Guarded access

easydeploy-engine writes `.headscale-easy-deploy/integration/access.yaml`. With `mode: private` the default policy changes: people's devices (`autogroup:member`) reach this server (`tag:server`) and their own devices (`autogroup:self`), not each other's. A `policy.file` replaces it as before.

## Post-quantum connections

From Tailscale v1.106, WireGuard handshakes add an ML-KEM-768 key exchange to X25519 by default. It applies only when both ends run v1.106 or newer; otherwise they fall back to classical WireGuard. This kit runs the server's own node on v1.106 or newer, and Headscale 0.29.8 or newer is required: it sends each peer its own capability version, which v1.106 uses to choose the hybrid handshake. The connection to Headscale itself still uses a classical Noise handshake.

```bash
docker exec headscale_node tailscale status --json   # per peer: "wg-v1-ts-pqh-v1" means post-quantum
```

## Administration

`headscale.sh` runs the Headscale CLI inside the container:

```bash
bash headscale.sh nodes list
bash headscale.sh nodes expire -i 3      # sign a device out
bash headscale.sh nodes delete -i 3
bash headscale.sh users list
```

## Configuration

See [`deploy.yaml.example`](deploy.yaml.example). The main settings:

| Key | Default | What it does |
|---|---|---|
| `headscale.domain` | | Login server hostname (`server_url`) |
| `headscale.node_expiry` | `4320h` | How long a device stays signed in (180 days; `0` means never) |
| `dns.base_domain` | `tailnet.<org>` | MagicDNS suffix: devices are `<name>.tailnet.example.com`. It must not be the Headscale domain or a parent of it. |
| `dns.nameservers` | Quad9 | Resolvers handed to devices |
| `dns.extra_records` | none | A/AAAA names answered only inside the tailnet |
| `node.enabled` | `true` | This server joins the tailnet as `node.hostname` (`server`) |
| `derp.enabled` | `true` | Run the relay on this server (STUN on `derp.stun_port`, 3479) |
| `derp.include_tailscale_relays` | `false` | Also offer Tailscale's public relays |
| `policy.file` | none | Your own [policy](https://headscale.net/stable/ref/policy/) (HuJSON). Without it, every device may reach every other device. |

`apply.sh` renders Headscale's `config.yaml`, the policy, and the OIDC client secret into `.headscale-easy-deploy/config/`, which is mounted read-only at `/etc/headscale`. Edit `deploy.yaml` and re-run `bash apply.sh`; it recreates the container only when the rendered files change.

### Sign-in

The engine writes `.headscale-easy-deploy/integration/oidc-provider.yaml`. It holds:

- the Kanidm issuer (`https://<kanidm>/oauth2/openid/headscale`);
- the client ID;
- a reference to the client secret that the Kanidm kit creates when it applies.

PKCE (S256) is always on, because Kanidm requires it.

To use another OpenID Connect provider, set `auth.oidc.managed: false` and describe it under `auth.oidc` (`issuer`, `client_id`, `client_secret`). Without any provider, devices join with pre-auth keys only.

On a fresh engine deploy, this kit starts before the shared Caddy, so Kanidm is not reachable yet. Headscale starts anyway with CLI sign-in only. Once Caddy is up, the engine runs `apply.sh --reload-identity`, which restarts Headscale so it loads Kanidm.

## Backups

`bash backup.sh` stores `deploy.yaml`, `.headscale-easy-deploy/`, `headscale.data_dir` and `node.state_dir`. That covers the SQLite database, the server's Noise and DERP keys, and this server's own tailnet identity. Losing the Noise key signs every device out. Use `--cold` for a consistent database copy. Restore with `bash restore.sh --latest --yes`.

## Development

```bash
uv sync --dev
uv run pytest
```

## Licence

Copyright (C) 2026 OpenComp ApS.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. See [LICENSE](LICENSE).

SPDX-License-Identifier: AGPL-3.0-or-later

This repository contains deployment tooling only. The software it installs (container images) is licensed by its own authors under their own terms.
