# Off-instance backups — prepared, not activated

Use consistent custom-format pg_dump with a protected libpq service and backup role able to read ALL RLS rows. hospi_app is not the complete backup role. Prefer dedicated OS backup account and reviewed database privileges. Record role/grant/extension inventory without passwords. Full dedicated self-hosted hospi database backups differ from reviewed source migration scope.

backup.sh requires approved S3 URI, KMS key, AWS CLI and instance IAM role limited to PutObject for that prefix/KMS use. No static AWS keys. It uses 0700 local directory, flock, pg_restore inventory, SHA256, and SSE-KMS uploads. No deletion is automated. Separate restore/deletion IAM from backup-write IAM.

After separate approval and restore drill, configure protected backup account environment: PGSERVICE, PGSERVICEFILE, PGPASSFILE, BACKUP_DIR, BACKUP_S3_URI, BACKUP_KMS_KEY_ID. Example 15-minute schedule: `*/15 * * * * /bin/bash /opt/hospitality/app/deployment/aws/scripts/backup.sh --apply`. No scheduler or external service is activated here.

Proposed configurable retention: frequent backups 2 days, daily 14 days, final event archive per approved personal-data policy. Configure reviewed S3 lifecycle/versioning/deletion protection separately. Monitor failed exits, remote object existence, newest successful backup age and disk usage; reviewed local cleanup only after off-instance verification. Never keep the only backup on EC2.

pg_restore --list/checksum do not prove restorability. Download into a NEW isolated target, verify SHA256, restore pre-data/data/post-data and run validation/functional checks. Rehearse full host loss on another instance. RPO is interval plus backup/upload time; RTO unknown until measured. No automatic failover/PITR; WAL archiving requires separate scope/approval.
