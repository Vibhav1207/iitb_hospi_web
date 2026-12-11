"""Production entrypoint; AWS checks apply only to the opt-in AWS profile."""
import os

if os.environ.get("HOSPITALITY_DEPLOYMENT") == "aws":
    from deployment.aws.runtime import validate_environment
    validate_environment()

from app import app as application

if os.environ.get("HOSPITALITY_DEPLOYMENT") == "aws":
    from werkzeug.middleware.proxy_fix import ProxyFix
    # Gunicorn is loopback-only; Nginx overwrites these three headers.
    application.wsgi_app = ProxyFix(application.wsgi_app, x_for=1, x_proto=1, x_host=1)
    application.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                              SESSION_COOKIE_SAMESITE="Lax")
    # Durable outbox rows must resume even if no operator has visited yet.
    import sheets_sync
    from app import get_conn
    sheets_sync.wake_outbox_worker(get_conn)
