#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == --apply ]] || { echo "Usage: sudo bash $0 --apply (install units only; no start)"; exit 2; }
cd /opt/hospitality/app
install -m 0644 deployment/aws/systemd/hospitality-*.service /etc/systemd/system/
systemctl daemon-reload
printf '%s\n' 'Units installed only. Validate database, environment and Nginx, then explicitly enable/start web.'
