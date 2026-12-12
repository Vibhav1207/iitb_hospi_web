# AWS migration preparation

**Local preparation implemented; production readiness is not established.** No AWS/source database/production Sheets access, deployment, commit or push occurred. Event deadline: December 16, 2026.

Start with [REPORT.md](REPORT.md), [deployment instructions](runbooks/deployment.md), [testing](runbooks/testing.md), [database export](database/schema-export-instructions.md), [restore](database/restore-instructions.md), [cutover](runbooks/cutover.md), [rollback](runbooks/rollback.md) and [backups](runbooks/backup.md).

Architecture: one origin → Nginx TLS/static assets → loopback Gunicorn, one gthread worker → local PostgreSQL. Jinja pages remain dynamic. Sheets/outbox and bulk remain embedded in that single web process. Existing AWS SES v2 and WhatsApp each have optional standalone systemd services. No active DR service or Supabase REST dependency in the AWS application profile. No new framework/cache/container infrastructure.

All shell scripts require bash; mutating setup/backup scripts refuse execution without --apply. None start allocation writers automatically. Credentials belong outside checkout in protected /etc/hospitality and libpq files, not examples. Templates contain placeholders. PostgreSQL schema equivalence and actual 15-operator performance remain blocked on isolated staging/source export.
