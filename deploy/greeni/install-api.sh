#!/usr/bin/env bash
set -euo pipefail

repo=/home/dev-workspace/odoo-envd
state=/home/dev-workspace/.local/share/odoo-envd
dynamic=/data/coolify/proxy/dynamic
route=$dynamic/odoo-envd-api.yaml
config=/etc/odoo-envd
unit=odoo-envd-api.service
hostname=envd-api.greeni.leonix.cc

if [[ $EUID -ne 0 || $(realpath "$(dirname "${BASH_SOURCE[0]}")/../..") != "$repo" ]]; then
    echo "Run as root from the Greeni checkout at $repo." >&2
    exit 1
fi

if [[ $# -eq 0 ]]; then
    echo "Usage: $0 ODOO_EGRESS_CIDR [ODOO_EGRESS_CIDR ...]" >&2
    exit 1
fi
allowlist=$(python3 - "$@" <<'PY'
import ipaddress
import sys

for value in sys.argv[1:]:
    network = ipaddress.ip_network(value)
    if network.prefixlen == 0:
        sys.exit("Use an Odoo VPS egress IP or CIDR, not the entire Internet.")
    print(f"          - '{network}'")
PY
)

gateway=$(docker network inspect coolify --format '{{range .IPAM.Config}}{{println .Gateway}}{{end}}' |
    awk '/^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ {print}')
if [[ ! $gateway =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ || ! -d $dynamic ]]; then
    echo "The Coolify network must have one IPv4 gateway and its dynamic directory must exist." >&2
    exit 1
fi
if [[ $(docker inspect -f '{{.State.Running}} {{with index .NetworkSettings.Networks "coolify"}}{{.IPAddress}}{{end}}' coolify-proxy) != 'true '*[0-9] ]]; then
    echo "The running Coolify proxy must be attached to its IPv4 network." >&2
    exit 1
fi
runuser -u dev-workspace -- docker info --format '{{.ServerVersion}}' >/dev/null

routers=$(docker ps -aq | xargs -r docker inspect --format '{{json .Config.Labels}}')
existing_routes=$(find "$dynamic" -maxdepth 1 -type f ! -name "$(basename "$route")" -exec grep -lF -- "$hostname" {} + || true)
existing_sandboxes=$(find "$state" -mindepth 2 -maxdepth 2 -name sandbox.json -exec grep -lF -- "$hostname" {} + 2>/dev/null || true)
if [[ $routers == *"$hostname"* ]] ||
   [[ -n $existing_routes || -n $existing_sandboxes ]]; then
    echo "An existing route or sandbox uses $hostname. Resolve the collision before installation." >&2
    exit 1
fi

install -d -m 0700 "$config"
if [[ ! -e $config/api-token.env ]]; then
    (umask 077; python3 -c 'import secrets; print("ENVD_API_TOKEN=" + secrets.token_urlsafe(48))' > "$config/api-token.env")
fi
chmod 0600 "$config/api-token.env"
(umask 077; printf 'ENVD_API_LISTEN=%s\n' "$gateway" > "$config/api-listener.env")
install -m 0644 "$repo/deploy/greeni/$unit" "/etc/systemd/system/$unit"
systemctl daemon-reload
systemctl enable "$unit"
systemctl restart "$unit"

for attempt in {1..20}; do
    status=$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "http://$gateway:8766/api/v1/instances" || true)
    [[ $status == 401 ]] && break
    sleep 1
done
if [[ $status != 401 ]]; then
    echo "The API did not become ready. Check journalctl -u $unit." >&2
    exit 1
fi

# Write outside the watched filename and replace it atomically.
pending=$(mktemp "$dynamic/.odoo-envd-api.XXXXXX")
trap 'rm -f -- "$pending"' EXIT
cat > "$pending" <<YAML
http:
  routers:
    odoo-envd-api:
      rule: 'Host(\`$hostname\`) && PathPrefix(\`/api/v1/\`)'
      entryPoints:
        - https
      middlewares:
        - odoo-envd-api-allowlist
      service: odoo-envd-api
      tls:
        certResolver: letsencrypt
  middlewares:
    odoo-envd-api-allowlist:
      ipAllowList:
        sourceRange:
$allowlist
  services:
    odoo-envd-api:
      loadBalancer:
        servers:
          - url: 'http://$gateway:8766'
YAML
chmod 0644 "$pending"
mv -f -- "$pending" "$route"
printf 'Management API configured at https://%s\n' "$hostname"
