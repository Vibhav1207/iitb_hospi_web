"""Fail closed on unsafe AWS startup; never print configuration values."""
import os
from urllib.parse import urlsplit


def validate_environment():
    errors = []
    if os.environ.get("HOSPITALITY_DEPLOYMENT") != "aws":
        errors.append("HOSPITALITY_DEPLOYMENT must be aws")
    if os.environ.get("DISASTER_RECOVERY_ENABLED") != "0":
        errors.append("DISASTER_RECOVERY_ENABLED must be 0")
    for name in ("SECRET_KEY", "DESK_PASSWORD", "ADMIN_PASSWORD_HASH",
                 "OPERATOR_1_PASSWORD_HASH", "OPERATOR_2_PASSWORD_HASH", "OPERATOR_3_PASSWORD_HASH"):
        value = os.environ.get(name, "")
        if not value or "CHANGE_ME" in value or "<" in value:
            errors.append(name + " must be configured")
    if len(os.environ.get("SECRET_KEY", "")) < 32:
        errors.append("SECRET_KEY must have at least 32 characters")
    for name in ("DATABASE_URL", "RECOVERY_DATABASE_URL"):
        value = os.environ.get(name, "")
        if name == "RECOVERY_DATABASE_URL" and not value:
            continue
        try:
            parsed = urlsplit(value)
            if (parsed.scheme not in ("postgres", "postgresql") or
                    parsed.hostname not in ("localhost", "127.0.0.1", "::1") or
                    parsed.username in (None, "postgres") or not parsed.path.strip("/")):
                raise ValueError()
        except ValueError:
            errors.append(name + " must use a local PostgreSQL URI and non-superuser role")
    if os.environ.get("RECOVERY_DATABASE_URL") and os.environ["RECOVERY_DATABASE_URL"] != os.environ.get("DATABASE_URL"):
        errors.append("AWS RECOVERY_DATABASE_URL must be empty or identical to DATABASE_URL")
    for name in ("ALLOCATION_EMAIL_WORKER", "WHATSAPP_WORKER"):
        if os.environ.get(name) != "standalone":
            errors.append(name + " must be standalone")
    if os.environ.get("SHEETS_SERIALIZE_HTTP") != "1":
        errors.append("SHEETS_SERIALIZE_HTTP must be 1")
    if errors:
        raise RuntimeError("Unsafe AWS configuration: " + "; ".join(errors))
