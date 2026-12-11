#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ ${1:-} == --apply ]] || { echo "Usage: bash $0 --apply (requires PostgreSQL service and off-instance S3 configuration)"; exit 2; }
: "${PGSERVICE:?Use a protected libpq service file with backup credentials}"
: "${BACKUP_S3_URI:?Set s3://approved-bucket/prefix; off-instance destination mandatory}"
: "${BACKUP_KMS_KEY_ID:?Set approved KMS key ID}"
[[ $BACKUP_S3_URI == s3://* ]] || exit 2
command -v aws >/dev/null
backup_dir=${BACKUP_DIR:-/var/backups/hospitality}
install -d -m 0700 "$backup_dir"
exec 9>"$backup_dir/.backup.lock"
flock -n 9 || { echo 'Backup already running'; exit 1; }
stamp=$(date -u +%Y%m%dT%H%M%SZ)
file="$backup_dir/hospi-$stamp.dump"
pg_dump -Fc --no-owner --no-acl --file="$file"
pg_restore --list "$file" > "$file.list"
sha256sum "$file" > "$file.sha256"
for item in "$file" "$file.list" "$file.sha256"; do
    aws s3 cp "$item" "${BACKUP_S3_URI%/}/$(basename "$item")" --sse aws:kms --sse-kms-key-id "$BACKUP_KMS_KEY_ID" --only-show-errors
done
# No automatic deletion. Configure reviewed S3 lifecycle retention separately.
echo 'Archive inventory checked and uploaded. Full restore drill still required.'
