#!/usr/bin/env bash
set -euo pipefail
url=${1:-https://localhost}
# Public page only: no credentials, Sheets calls or allocation writes.
curl --fail --silent --show-error --max-time 15 -o /dev/null "$url/"
echo 'Public HTTP page reachable; run authenticated acceptance checks separately.'
