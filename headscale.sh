#!/usr/bin/env bash
# headscale.sh — run the Headscale admin CLI inside the running container.
#   bash headscale.sh users list
#   bash headscale.sh nodes list
#   bash headscale.sh preauthkeys create --user <ID> --expiration 1h
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib.sh
source "${SCRIPT_DIR}/scripts/lib.sh"

if [[ $# -eq 0 || "$1" == "-h" || "$1" == "--help" ]]; then
	cat <<USAGE
Usage: bash headscale.sh <headscale command...>

Common commands:
  users list                                   People who have joined (their IDs)
  nodes list                                   Devices in the tailnet
  nodes expire -i <NODE_ID>                    Sign a device out
  nodes delete -i <NODE_ID>                    Remove a device
  preauthkeys create --user <ID> --expiration 1h
                                               One-time key for a server or a device
                                               without a browser (tailscale up --authkey)
  policy check --file /etc/headscale/policy.hujson

People normally join by signing in through Kanidm:
  tailscale up --login-server https://<headscale.domain>
USAGE
	exit 0
fi

docker inspect headscale &>/dev/null || die "The headscale container is not running — run bash apply.sh first"
tty_flag=()
[[ -t 0 && -t 1 ]] && tty_flag=(-it)
exec docker exec "${tty_flag[@]}" headscale headscale "$@"
