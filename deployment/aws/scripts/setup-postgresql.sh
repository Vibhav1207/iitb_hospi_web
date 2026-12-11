#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == --apply ]] || { echo "Usage: sudo bash $0 --apply (new target only)"; exit 2; }
# Deliberately refuses existing roles/databases instead of modifying them.
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -c "CREATE ROLE hospi_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;"
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -c "CREATE ROLE hospi_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;"
sudo -u postgres createdb --owner=hospi_owner hospi
printf '%s\n' 'Set password interactively: sudo -u postgres psql -c "\password hospi_app"' 'Verify listen_addresses is localhost and pg_hba uses scram-sha-256.'
