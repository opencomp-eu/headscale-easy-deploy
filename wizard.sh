#!/usr/bin/env bash
# wizard.sh — interactive setup for headscale-easy-deploy
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib.sh
source "${SCRIPT_DIR}/scripts/lib.sh"

EASYDEPLOY_INVOKE_ARGS=("$@")
clear_parent_python_env

DEPLOY_YAML="${SCRIPT_DIR}/deploy.yaml"
NO_APPLY=0
PROXY_MODE=""

usage() {
	echo "Usage: bash wizard.sh [--from-engine] [--no-apply] [--proxy-mode standalone|integrate]"
}

while [[ $# -gt 0 ]]; do
	case "$1" in
		--help|-h)
			usage
			exit 0
			;;
		--from-engine)
			NO_APPLY=1
			PROXY_MODE="integrate"
			shift
			;;
		--no-apply)
			NO_APPLY=1
			shift
			;;
		--proxy-mode)
			PROXY_MODE="${2:-}"
			shift 2
			;;
		--proxy-mode=*)
			PROXY_MODE="${1#*=}"
			shift
			;;
		*)
			die "Unknown option: $1"
			;;
	esac
done

print_banner() {
	echo
	echo -e "${BOLD}  Headscale Easy Deploy — Setup Wizard${RESET}"
	echo -e "  ─────────────────────────────────────────────────────"
	echo
}

suggested_base_domain() {
	(cd "${SCRIPT_DIR}" && uv run python -c 'from scripts.config_edit import suggested_base_domain; print(suggested_base_domain())' 2>/dev/null) || true
}

gather_config() {
	local base_domain domain data_dir tailnet_domain derp_on node_on proxy_mode proceed

	print_banner
	echo -e "  Press Enter to accept a ${CYAN}[default]${RESET}.\n"
	echo "  Headscale runs a private Tailscale network (a tailnet). People install the"
	echo "  Tailscale app and point it at this server; nothing goes through Tailscale Inc."
	echo
	print_data_dir_hint

	base_domain="$(suggested_base_domain)"
	[[ -n "${base_domain}" ]] || base_domain="example.com"

	ask domain "VPN domain (where devices sign in)" "vpn.${base_domain}"
	base_domain="$(base_domain_from_host "${domain}")"
	ask data_dir "Headscale data directory (database, keys)" "$(default_data_dir headscale)"

	echo
	echo -e "${BOLD}  MagicDNS${RESET}"
	echo "  Devices get names like laptop.<tailnet domain>. Use a name you do not"
	echo "  serve on the internet; it must not contain the Headscale domain."
	ask tailnet_domain "Tailnet DNS domain" "tailnet.${base_domain}"
	if [[ "${tailnet_domain,,}" == "${domain,,}" || ".${domain,,}" == *".${tailnet_domain,,}" ]]; then
		die "The tailnet domain must not be the Headscale domain or a parent of it."
	fi

	echo
	echo -e "${BOLD}  Relay (DERP)${RESET}"
	echo "  When two devices cannot reach each other directly, traffic is relayed"
	echo "  (still end-to-end encrypted). Running the relay here keeps it on this"
	echo "  server; it needs UDP 3479 open for STUN."
	ask_yn derp_on "Run the relay on this server?" "y"

	echo
	echo -e "${BOLD}  This server on the tailnet${RESET}"
	echo "  The server joins the tailnet itself (as server.${tailnet_domain}), so people"
	echo "  on the tailnet can reach it and its services over the private network."
	ask_yn node_on "Join this server to the tailnet?" "y"

	echo
	echo -e "${BOLD}  Reverse proxy${RESET}"
	if [[ -n "${PROXY_MODE}" ]]; then
		proxy_mode="${PROXY_MODE,,}"
		info "Proxy mode: ${proxy_mode} (set by easydeploy-engine)"
	else
		echo "  standalone — this kit runs Caddy on :443 (single-service VPS)"
		echo "  integrate  — shared Caddy via easydeploy-engine (multi-service VPS)"
		ask proxy_mode "Proxy mode: standalone or integrate" "standalone"
		proxy_mode="${proxy_mode,,}"
	fi
	if [[ "${proxy_mode}" != "standalone" && "${proxy_mode}" != "integrate" ]]; then
		die "proxy mode must be 'standalone' or 'integrate'"
	fi

	echo
	echo -e "${BOLD}  Summary${RESET}"
	echo "  Headscale:   https://${domain}"
	echo "  MagicDNS:    *.${tailnet_domain}"
	if [[ "${derp_on}" == "y" ]]; then
		echo "  Relay:       on this server (STUN on UDP 3479)"
	else
		echo "  Relay:       Tailscale's public relays"
	fi
	if [[ "${node_on}" == "y" ]]; then
		echo "  This server: server.${tailnet_domain}"
	fi
	echo "  Data:        ${data_dir}"
	echo "  Proxy mode:  ${proxy_mode}"
	echo
	echo "  Ensure DNS A/AAAA for ${domain} points to this server before continuing."
	echo

	if [[ "${NO_APPLY}" == "1" ]]; then
		ask_yn proceed "Write deploy.yaml?" "y"
	else
		ask_yn proceed "Write deploy.yaml and deploy now?" "y"
	fi
	[[ "${proceed}" == "y" ]] || {
		info "Cancelled."
		exit 0
	}

	cd "${SCRIPT_DIR}"
	uv run python - <<PY
from scripts.config_edit import update_from_wizard
from pathlib import Path

update_from_wizard(
    domain=${domain@Q},
    data_dir=${data_dir@Q},
    base_domain=${tailnet_domain@Q},
    derp_enabled=${derp_on@Q} == "y",
    node_enabled=${node_on@Q} == "y",
    proxy_mode=${proxy_mode@Q},
    path=Path(${DEPLOY_YAML@Q}),
)
PY

	success "Wrote ${DEPLOY_YAML}"
}

main() {
	bash "${SCRIPT_DIR}/ensure-dependencies.sh"
	ensure_docker_group_session "${EASYDEPLOY_INVOKE_ARGS[@]}"
	cd "${SCRIPT_DIR}"
	gather_config
	if [[ "${NO_APPLY}" == "1" ]]; then
		info "Skipping apply (--no-apply / --from-engine). easydeploy-engine will apply."
		return 0
	fi
	bash "${SCRIPT_DIR}/apply.sh"
}

main "$@"
