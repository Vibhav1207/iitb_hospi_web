#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == --apply ]] || { echo "Usage: sudo bash $0 --apply /absolute/reviewed/checkout"; exit 2; }
source_dir=$(realpath "${2:?checkout required}")
[[ -f $source_dir/app.py && -f $source_dir/wsgi.py ]] || exit 1
if ! id hospi >/dev/null 2>&1; then useradd --system --home /opt/hospitality --shell /usr/sbin/nologin hospi; fi
install -d -o root -g hospi -m 0750 /opt/hospitality /opt/hospitality/app /etc/hospitality
# No --delete. Exclude dev tests, legacy/reset scripts, local secrets, VCS and test artifacts.
rsync -a --exclude='.git' --exclude='.github' --exclude='.venv' --exclude='tests' --exclude='.env*' --exclude='*.env' --exclude='*.pgpass' --exclude='*.pg_service.conf' --exclude='*.sql.gz' --exclude='*.tar.gz' --exclude='*.pem' --exclude='*.key' --exclude='*.dump' --exclude='*.backup' --exclude='*service*account*.json' --exclude='credentials*.json' --exclude='__pycache__' --exclude='.pytest_cache' --exclude='hospitality-results.txt' --exclude='regression-results.txt' --exclude='*.log' --exclude='SQLQuery2.sql' --exclude='reset_allocations*.sql' --exclude='netlify.toml' --exclude='scripts/init_test_sheet.py' --exclude='scripts/seed_2000_mock_sheet.py' "$source_dir/" /opt/hospitality/app/
chown -R root:hospi /opt/hospitality/app
chmod -R o-rwx /opt/hospitality/app
# Nginx can traverse only to static assets, not list/read application files.
chmod o+x /opt/hospitality /opt/hospitality/app
chmod -R o+rX /opt/hospitality/app/static
python3 -m venv /opt/hospitality/venv
/opt/hospitality/venv/bin/pip install -r /opt/hospitality/app/requirements.txt
# Record exact resolved versions outside source; review before staging promotion.
/opt/hospitality/venv/bin/pip freeze > /opt/hospitality/requirements-resolved.txt
chown -R root:hospi /opt/hospitality/venv
chmod -R g+rX,o-rwx /opt/hospitality/venv
chown root:hospi /opt/hospitality/requirements-resolved.txt
chmod 0640 /opt/hospitality/requirements-resolved.txt
