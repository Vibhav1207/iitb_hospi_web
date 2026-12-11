#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == --apply ]] || { echo "Usage: sudo bash $0 --apply (Ubuntu only)"; exit 2; }
source /etc/os-release
[[ $ID == ubuntu ]] || { echo "Ubuntu required"; exit 1; }
apt-get update
apt-get install -y nginx postgresql postgresql-client python3 python3-venv python3-dev build-essential libpq-dev rsync curl ca-certificates
# No application service is installed or started by this script.
