# Blank Ubuntu EC2 deployment — prepared, not executed

Event deadline: December 16, 2026, India time. No AWS connection has been made.

## Connect and inspect

Windows CMD, with PEM restricted to your account and outside the checkout:

```cmd
ssh -i C:\private\ec2.pem ubuntu@EC2_HOST
```

```bash
cat /etc/os-release
uname -m
nproc
free -h
df -h
```

Security group: SSH 22 only from administrator IPs; 443 public after approval; 80 only for ACME/HTTPS redirect. No public 5432, 8000 or staging 8080, including IPv6. PostgreSQL listen_addresses must be localhost; local/loopback pg_hba uses SCRAM. Verify `sudo ss -lntp`.

Transfer an approved secret-free source archive from Windows. Do not assume a Git clone includes uncommitted changes. Review diff/file inventory and exclude .git, .venv, environment files, keys, credentials and dumps. No commit is required for this preparation.

```cmd
scp -i C:\private\ec2.pem C:\private\reviewed-source.tar.gz ubuntu@EC2_HOST:/home/ubuntu/
```

Extract to a NEW reviewed directory; never overwrite a running release. Cloning is an alternative only after a separately approved commit contains the intended changes.

## Install without starting writers

```bash
cd /home/ubuntu/reviewed-source
sudo bash deployment/aws/scripts/install-dependencies.sh --apply
sudo bash deployment/aws/scripts/setup-application.sh --apply /home/ubuntu/reviewed-source
sudo bash deployment/aws/scripts/setup-postgresql.sh --apply
sudo -u postgres psql -c '\password hospi_app'
```

Source version inspection must precede selecting PostgreSQL packages. Ubuntu defaults are not proof of compatibility. Original requirements remain unpinned; setup records requirements-resolved.txt. Verify resolved dependencies on staging and reuse that set at cutover; no untested upgrades.

Copy env/hospitality.env.example privately to /etc/hospitality/hospitality.env. Use sudoedit; never put passwords into command history. Owner root:hospi, mode 0640; service-account JSON same permissions. Parent directory 0750. EnvironmentFile uses systemd syntax, not shell sourcing. Quote spaces, percent-encode URI password characters privately. Never log file contents. Transfer credentials using encrypted channels or approved secret management.

Preserve the previous effective SECRET_KEY. Transfer explicit old key securely. If absent, compute SHA256 of the EXACT old normalized DATABASE_URL in a private utility and store that digest as new explicit SECRET_KEY; never print/log either value. If unavailable, schedule reauthentication. Signing salts/cookie names are unchanged. Preserve public hostname for cookies and pending localStorage operations.

Restore with the database runbooks. Staging must use synthetic data and an isolated workbook/service account: EMAIL_ENABLED=false, WHATSAPP_ENABLED=false, LOAD_TEST_MODE=true. Never start restored data with production Sheets credentials during staging.

```bash
sudo bash /opt/hospitality/app/deployment/aws/scripts/deploy.sh --apply
```

Installs units only; no enabling/starting. No active DR/Sheets/bulk units: Sheets and bulk stay embedded in one web process. Never start a second app.py, Gunicorn master or manual dispatcher.

## Loopback HTTP staging

```bash
sudo install -m 0644 /opt/hospitality/app/deployment/aws/nginx/hospitality-staging.conf /etc/nginx/sites-available/hospitality-staging
sudo ln -s /etc/nginx/sites-available/hospitality-staging /etc/nginx/sites-enabled/hospitality-staging
sudo nginx -t
sudo systemctl reload nginx
sudo systemctl start hospitality-web
```

Windows CMD tunnel:

```cmd
ssh -i C:\private\ec2.pem -L 8080:127.0.0.1:8080 ubuntu@EC2_HOST
```

Public-page smoke checks only over HTTP. Secure cookies intentionally remain HTTPS-only. Use local TLS staging or approved final HTTPS domain for login/camera/full acceptance; do not weaken cookies. Localhost behavior does not validate mobile HTTPS.

## Domain and TLS

Confirm domain ownership/DNS and obtain certificate with approved ACME procedure. No DNS/certificate provisioning is automated. Replace DOMAIN and certificate paths in hospitality.conf, install reviewed copy to sites-available, enable, run nginx -t, reload. Disable default site if conflicting. Review unknown Host handling. Nginx exposes only static/ assets; all other paths proxy to Flask, no repository filesystem root.

CSS/JS/images are independent of Gunicorn; Jinja HTML stays in Flask. All API and legacy paths survive. Cookies, bearer/HMAC headers, request IDs, ETags and 304 pass through. No proxy cache/retries. 10 MiB upload cap covers 5 MiB CSV plus multipart; measure large webhooks. 130s proxy idle timeout exceeds configured 120s Gunicorn heartbeat/grace period; neither cancels a database commit. Browser allocation timeout remains 45s. Restrict logs: application errors can include participant IDs.

## Start and inspect

After full validation and cutover approval:

```bash
sudo systemctl enable --now hospitality-web
sudo systemctl status hospitality-web --no-pager
sudo journalctl -u hospitality-web -n 100 --no-pager
bash /opt/hospitality/app/deployment/aws/scripts/health-check.sh https://DOMAIN
```

For EACH of hospitality-web, hospitality-email, hospitality-whatsapp substitute SERVICE:

```bash
sudo systemctl enable SERVICE
sudo systemctl start SERVICE
sudo systemctl stop SERVICE
sudo systemctl restart SERVICE
sudo systemctl disable SERVICE
sudo systemctl status SERVICE --no-pager
sudo journalctl -u SERVICE -f
```

Enable notifications only after credentials and pending/sending queue review. Standalone notification units never import app.py. Readiness precheck validates local DB/config/tables and NORMAL authority; systemd retries failed startup. TimeoutStopSec=135 allows 120s Gunicorn graceful shutdown; daemon jobs can still be interrupted. Drain allocation/bulk/outbox activity before deliberate stop/start. No rolling or HUP reload overlap of embedded dispatchers.

Confirm outbound Google/Meta/AWS SES HTTPS connectivity and IAM role or SDK credentials if EMAIL_ENABLED=true. Use `EMAIL_TEST_MODE=true` with `EMAIL_TEST_INBOX` before enabling real participant delivery.
