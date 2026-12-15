#!/usr/bin/env bash
# Installs VictoriaMetrics and node_exporter on the server as systemd services.
#
#   sudo ./observability/install.sh            # install or upgrade (idempotent)
#   sudo ./observability/install.sh --status   # what is running and what it scrapes
#
# Binaries are pinned and checked against the SHA-256 published with each release.
# VictoriaMetrics listens on the Tailscale IP (port 8428) so Grafana on another machine of
# the tailnet can query it; node_exporter only on 127.0.0.1. Nothing is opened to the LAN.
set -euo pipefail

VM_VERSION="1.102.1"
VM_SHA256="902317d2bf0e3e57db8971ac86f4f0f33b86c1176148968f7455d6170a9f6ae8"
NE_VERSION="1.8.2"
NE_SHA256="6809dd0b3ec45fd6e992c19071d6b5253aed3ead7bf0686885a51d85c6643c66"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="/etc/default/observability"
CONF_DIR="/etc/victoria-metrics"

listen_addr() {
    if [ -r "$ENV_FILE" ]; then
        sed -n 's/^LISTEN_ADDR=//p' "$ENV_FILE"
    fi
}

status() {
    local addr; addr="$(listen_addr)"
    systemctl --no-pager --lines=0 status victoria-metrics node-exporter || true
    [ -n "$addr" ] || { echo "Not installed yet"; return 1; }
    echo "--- targets (up = 1):"
    curl -fsS "http://${addr}/api/v1/query?query=up" | python3 -c '
import json, sys
for r in json.load(sys.stdin)["data"]["result"]:
    print("  %-18s %s" % (r["metric"].get("job"), r["value"][1]))
' || echo "  could not read the targets"
}

download() {  # download URL SHA256 DEST
    curl -fsSL "$1" -o "$3"
    echo "$2  $3" | sha256sum -c --quiet - || { echo "Checksum mismatch: $1" >&2; exit 1; }
}

install_all() {
    [ "$(id -u)" -eq 0 ] || { echo "Run with sudo" >&2; exit 1; }
    command -v tailscale >/dev/null || { echo "tailscale not found" >&2; exit 1; }
    local ip; ip="$(tailscale ip -4 | head -n1)"
    [ -n "$ip" ] || { echo "No Tailscale IPv4 address" >&2; exit 1; }
    local addr="${ip}:8428"

    local tmp; tmp="$(mktemp -d)"
    trap "rm -rf '$tmp'" EXIT   # expanded now: $tmp is local to this function

    download "https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/v${VM_VERSION}/victoria-metrics-linux-amd64-v${VM_VERSION}.tar.gz" \
        "$VM_SHA256" "$tmp/vm.tar.gz"
    tar -xzf "$tmp/vm.tar.gz" -C "$tmp" victoria-metrics-prod
    download "https://github.com/prometheus/node_exporter/releases/download/v${NE_VERSION}/node_exporter-${NE_VERSION}.linux-amd64.tar.gz" \
        "$NE_SHA256" "$tmp/ne.tar.gz"
    tar -xzf "$tmp/ne.tar.gz" -C "$tmp" --strip-components=1 "node_exporter-${NE_VERSION}.linux-amd64/node_exporter"

    install -m 0755 "$tmp/victoria-metrics-prod" /usr/local/bin/victoria-metrics-prod
    install -m 0755 "$tmp/node_exporter" /usr/local/bin/node_exporter

    install -d -m 0755 "$CONF_DIR"
    sed "s|__LISTEN_ADDR__|${addr}|" "$HERE/scrape.yml" > "$CONF_DIR/scrape.yml"
    echo "LISTEN_ADDR=${addr}" > "$ENV_FILE"
    install -m 0644 "$HERE/victoria-metrics.service" /etc/systemd/system/victoria-metrics.service
    install -m 0644 "$HERE/node-exporter.service" /etc/systemd/system/node-exporter.service

    systemctl daemon-reload
    systemctl enable victoria-metrics node-exporter >/dev/null
    systemctl restart node-exporter victoria-metrics
    sleep 5
    echo "Installed: VictoriaMetrics ${VM_VERSION} on http://${addr}, node_exporter ${NE_VERSION} on 127.0.0.1:9100"
    status
}

case "${1:-}" in
    --status) status ;;
    "") install_all ;;
    *) echo "Usage: $0 [--status]" >&2; exit 2 ;;
esac
