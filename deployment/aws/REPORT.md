# AWS Migration Preparation Report

**Status:** Local preparation complete on branch `aws`. Production readiness is **not** established yet. No AWS connection, Render/Supabase/Sheets modification, commit, or push has been performed.

## Component Classification

| Component | Status | Notes |
|---|---|---|
| WSGI entrypoint & AWS runtime guard (`wsgi.py`, `deployment/aws/runtime.py`) | Implemented and verified | Unit-tested in `tests/test_aws_preparation.py` |
| DR disabled gating (`DISASTER_RECOVERY_ENABLED=0`, UI, endpoints, worker) | Implemented and verified | Unit-tested; DB-level `NORMAL` trigger behavior verified by inspection only |
| Allocation request recovery preservation | Implemented and verified | `/api/allocation-requests/*` and `hospi.pendingAllocations.v2:` preserved |
| Sheets HTTP transport serialization (`sheets_sync.py`) | Implemented and verified | `_http_transport_lock` verified with 15-thread test |
| Standalone notification workers (`allocation_emails.py`, `allocation_whatsapp.py`) | Implemented and verified (mocked) | Existing suites pass with mocked transports; external JSON email API is **Deferred** |
| Gunicorn config (`deployment/aws/gunicorn/gunicorn.conf.py`) | Implemented but not verified | Bounds unit-tested; Gunicorn cannot run on Windows (`fcntl` unavailable) |
| Nginx configs (`hospitality.conf`, `hospitality-staging.conf`) | Prepared for deployment | Not syntax-checked locally (`nginx` unavailable on Windows) |
| systemd units (`hospitality-web`, `hospitality-email`, `hospitality-whatsapp`) | Prepared for deployment | Not verified locally (`systemd-analyze` unavailable on Windows) |
| PostgreSQL DDL, grants, export/restore & validation scripts | Prepared for deployment | Blocked on Ubuntu PostgreSQL + approved source catalog export |
| Ubuntu setup/deploy/backup/health-check scripts | Prepared for deployment | Non-destructive `--apply` gated; Ubuntu bash execution pending |
| 15-operator concurrency & latency benchmark (`concurrency-test.py`) | Blocked | Requires Ubuntu + loopback PostgreSQL `hospi_aws_test` + Gunicorn |
| Static HTML frontend extraction | Deferred | Jinja templates retained in Flask to preserve auth/cookies/recovery |
| External JSON HTTP email API | Deferred | Not implemented in repo; SMTP outbox preserved |

## Summary of Changes

- **Created:** `wsgi.py`, `.gitattributes`, `tests/test_aws_preparation.py`, `deployment/aws/` (README, REPORT, `runtime.py`, `gunicorn/gunicorn.conf.py`, `nginx/hospitality.conf`, `nginx/hospitality-staging.conf`, `systemd/hospitality-*.service`, `env/hospitality.env.example`, `database/*`, `scripts/*`, `runbooks/*`).
- **Modified (existing local changes preserved):**
  - `.gitignore`: excludes `*.pem`, `*.key`, `*.dump`, `*.backup`, `*.pgpass`, `*.pg_service.conf`, `*.sql.gz`, `*.tar.gz`, `deployment/aws/env/*.env`, `deployment/aws/backups/`.
  - `sheets_sync.py`: added `_http_transport_lock` (`SHEETS_SERIALIZE_HTTP=1`) and reused pre-lock DB connection in `validate_rooms_from_sheet`.
  - `bulk_allot.py`: preserves single-worker loop and item retry semantics.
  - `tests/test_allocation_emails.py`: preserves Windows `SystemRoot`/`WINDIR` in `clear=True` env tests.

## Key Architecture & Safety Findings

1. **Target Architecture:** Single EC2 Ubuntu host, single public origin -> Nginx (TLS termination, `/static/` direct serving, reverse proxy to `127.0.0.1:8000`) -> Gunicorn (`workers=1`, `worker_class="gthread"`, `threads=4`, `preload_app=False`, `timeout=120`) -> local PostgreSQL (`hospi_app` least-privilege role).
2. **Thread Safety & Workers:** Multi-worker Gunicorn is unsafe due to process-local `_revoked_tokens`, `_rl_buckets`, Sheets caches, and embedded `sheets_sync`/`bulk_allot` dispatchers. `gunicorn.conf.py` enforces `GUNICORN_WORKERS=1` and `1 <= GUNICORN_THREADS <= 8`. `allocation_emails` and `allocation_whatsapp` run as standalone systemd units (`ALLOCATION_EMAIL_WORKER=standalone`, `WHATSAPP_WORKER=standalone`).
3. **SECRET_KEY Continuity:** `app.py` falls back to `sha256(DATABASE_URL)` when `SECRET_KEY` is unset. Changing `DATABASE_URL` without copying the previous effective `SECRET_KEY` will invalidate existing session cookies and Bearer tokens.
4. **Database & Supabase Dependencies:** `migrate_bulk_allot.sql` references `anon`/`authenticated` (replaced in `deployment/aws/database/bulk-portable.sql` with `PUBLIC`), and `migrate_disaster_recovery.sql` grants `dr_prepare_manual` to `anon` if present (`grants.sql` revokes it from `PUBLIC, hospi_app`). Production `sheet_sync_queue` definition is not in checked-in migrations and must be inspected from source via `deployment/aws/database/inspect.sql` before export.
5. **Android & Google Sheets Compatibility:** `/api/*` paths, Bearer tokens, `X-Request-ID`, `X-Response-Time-Ms`, `ETag`, and `https://localhost`/`http://localhost` WebView CORS are preserved. If the Android APK hardcodes an `onrender.com` URL, changing the base URL requires rebuilding the APK. Apps Script `scripts/apps_script_onEdit.gs` reads `WEBHOOK_URL` and `SHEETS_WEBHOOK_SECRET` from Script Properties; update `WEBHOOK_URL` only at cutover and never run Render and AWS as concurrent writers to the same workbook.
6. **Email Integration:** Direct SMTP (`allocation_emails.py`) is implemented and preserved; the planned external JSON HTTP email API is not implemented and remains deferred.

## Runbooks & Procedures

- Deployment: [runbooks/deployment.md](runbooks/deployment.md)
- Testing & 15-operator benchmark: [runbooks/testing.md](runbooks/testing.md)
- Schema export: [database/schema-export-instructions.md](database/schema-export-instructions.md)
- Restore & validation: [database/restore-instructions.md](database/restore-instructions.md)
- Cutover: [runbooks/cutover.md](runbooks/cutover.md)
- Rollback: [runbooks/rollback.md](runbooks/rollback.md)
- Backups: [runbooks/backup.md](runbooks/backup.md)
