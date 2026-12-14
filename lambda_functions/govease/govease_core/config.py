"""Resource configuration: environment variables first, then SSM Parameter Store.

Nothing is read at import time, so a missing parameter only affects the tools
that need it.
"""
import json
import logging
import os
import re
import time
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError

SSM_PREFIX = "/app/workshop/govease/"

# setting -> (env var, SSM parameter name, required)
_SETTINGS = {
    "services_table": ("SERVICES_TABLE", "services-table", True),
    "applications_table": ("APPLICATIONS_TABLE", "applications-table", True),
    "documents_bucket": ("DOCUMENTS_BUCKET", "documents-bucket", True),
    "records_table": ("RECORDS_TABLE", "records-table", False),
    # The original workshop citizens table (read by scripts/link_existing_citizens.py only).
    "citizens_table": ("CITIZENS_TABLE", "citizens-table", False),
    # Cognito user pool and web app client(s) whose access tokens the backend accepts.
    "cognito_user_pool_id": ("COGNITO_USER_POOL_ID", "cognito-user-pool-id", False),
    "web_client_id": ("COGNITO_WEB_CLIENT_ID", "web-client-id", False),
    # Optional JSON list of extra or relabelled document types: [{"code": "...", "en": "...", "ar": "..."}]
    "document_types": ("DOCUMENT_TYPES_JSON", "document-types", False),
    # Optional JSON with renewal planner thresholds (see _renewal_settings).
    "renewal_settings": ("RENEWAL_SETTINGS_JSON", "renewal-settings", False),
    # Optional JSON list of department names used for staff accounts and services.
    "departments": ("DEPARTMENTS_JSON", "departments", False),
    # Optional JSON for email (SES) and SMS (SNS) delivery, see notification_settings().
    "notification_settings": ("NOTIFICATION_SETTINGS_JSON", "notification-settings", False),
}

DEFAULT_DOCUMENT_TYPES = (
    {"code": "NATIONAL_ID", "en": "Civil ID", "ar": "البطاقة المدنية"},
    {"code": "PASSPORT", "en": "Passport", "ar": "جواز السفر"},
    {"code": "DRIVING_LICENSE", "en": "Driving licence", "ar": "رخصة القيادة"},
    {"code": "BUSINESS_LICENSE", "en": "Business licence", "ar": "الرخصة التجارية"},
    {"code": "VEHICLE_REGISTRATION", "en": "Vehicle registration", "ar": "تسجيل المركبة"},
    {"code": "OTHER", "en": "Other", "ar": "أخرى"},
)
_TYPE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,39}$")
log = logging.getLogger(__name__)


def document_types() -> list:
    """Built-in types plus configured ones. Built-in codes cannot be removed, so stored records stay valid."""
    types = {t["code"]: dict(t) for t in DEFAULT_DOCUMENT_TYPES}
    raw = get("document_types")
    if raw:
        try:
            extra = json.loads(raw)
            for t in extra if isinstance(extra, list) else []:
                code = str(t.get("code", "")).strip().upper()
                if not _TYPE_CODE.match(code):
                    continue
                types[code] = {"code": code, "en": str(t.get("en") or code)[:60], "ar": str(t.get("ar") or t.get("en") or code)[:60]}
        except (ValueError, AttributeError):
            log.warning("document-types configuration is not valid JSON; using the built-in types")
    other = types.pop("OTHER")
    return [*types.values(), other]


def document_type_codes() -> tuple:
    return tuple(t["code"] for t in document_types())


# ---- runtime modes (explicit; never switched automatically) -----------------------------------
STORAGE_MODES = ("aws", "local")
AUTH_MODES = ("cognito", "local")
FILE_STORES = ("s3", "local")
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _mode(env: str, allowed: tuple, default: str) -> str:
    from .common import NotConfigured
    value = (os.environ.get(env) or default).strip().lower()
    if value not in allowed:
        raise NotConfigured(f"{env} must be one of {', '.join(allowed)} (got {value!r})")
    return value


def storage_mode() -> str:
    """GOVEASE_STORAGE_MODE: aws (DynamoDB, default) or local (SQLite file)."""
    return _mode("GOVEASE_STORAGE_MODE", STORAGE_MODES, "aws")


def auth_mode() -> str:
    """GOVEASE_AUTH_MODE: cognito (default) or local (passwords hashed in the local database)."""
    mode = _mode("GOVEASE_AUTH_MODE", AUTH_MODES, "cognito")
    if mode == "local" and storage_mode() != "local":
        from .common import NotConfigured
        raise NotConfigured("GOVEASE_AUTH_MODE=local needs GOVEASE_STORAGE_MODE=local")
    return mode


def file_store() -> str:
    """GOVEASE_FILE_STORE: s3 (default in aws mode) or local (default in local mode)."""
    return _mode("GOVEASE_FILE_STORE", FILE_STORES, "local" if storage_mode() == "local" else "s3")


def local_dir() -> str:
    return os.environ.get("GOVEASE_LOCAL_DIR") or os.path.join(PROJECT_ROOT, ".govease-local")


def local_db_path() -> str:
    return os.environ.get("GOVEASE_LOCAL_DB") or os.path.join(local_dir(), "govease.db")


def local_ssm_reads() -> bool:
    """GOVEASE_LOCAL_SSM=read lets LOCAL mode also read SSM parameters (default off: no AWS calls for settings)."""
    return (os.environ.get("GOVEASE_LOCAL_SSM") or "off").strip().lower() == "read"


def mode_summary() -> dict:
    return {"storage": storage_mode(), "auth": auth_mode(), "files": file_store(),
            "database": local_db_path() if storage_mode() == "local" else None}


def region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2"


@lru_cache(maxsize=None)
def _ssm():
    return boto3.client("ssm", region_name=region())


_CACHE: dict = {}
CACHE_SECONDS = 60  # SSM values are re-read after this, so admin setting changes reach every container


def get(setting: str):
    """Return a configured value, or None for an optional setting that is unset."""
    env_name, param, required = _SETTINGS[setting]
    value = os.environ.get(env_name)
    if value:
        return value
    if storage_mode() == "local":
        from . import repository
        local = repository.local_store().get_setting(param) if repository.local_store().initialized() else None
        if local is not None or not local_ssm_reads():
            return local
    cached = _CACHE.get(setting)
    if cached and time.monotonic() - cached[1] < CACHE_SECONDS:
        return cached[0]
    try:
        value = _ssm().get_parameter(Name=SSM_PREFIX + param)["Parameter"]["Value"]
    except ClientError as exc:
        if not required and exc.response["Error"]["Code"] == "ParameterNotFound":
            value = None
        else:
            raise
    _CACHE[setting] = (value, time.monotonic())
    return value


def source(setting: str) -> str:
    """Where a setting comes from: environment, ssm or default."""
    env_name, _, _ = _SETTINGS[setting]
    if os.environ.get(env_name):
        return "environment"
    if storage_mode() == "local":
        from . import repository
        if repository.local_store().get_setting(_SETTINGS[setting][1]) is not None:
            return "local database"
    return "ssm" if get(setting) else "default"


# Settings an administrator may change from the portal, and nothing else.
WRITABLE_SETTINGS = ("renewal_settings", "departments")


def put(setting: str, value: str) -> None:
    if setting not in WRITABLE_SETTINGS:
        raise ValueError(f"{setting} cannot be changed from the portal")
    _, param, _ = _SETTINGS[setting]
    if storage_mode() == "local":
        from . import repository
        repository.local_store().put_setting(param, value)
        return
    _ssm().put_parameter(Name=SSM_PREFIX + param, Value=value, Type="String", Overwrite=True)
    _CACHE.pop(setting, None)


def departments() -> list:
    """Configured department names (SSM /app/workshop/govease/departments, JSON list of strings)."""
    raw = get("departments")
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except ValueError:
        log.warning("departments is not valid JSON; ignoring it")
        return []
    return sorted({" ".join(str(d).split())[:100] for d in values if str(d).strip()}) if isinstance(values, list) else []


def notification_settings() -> dict:
    """Optional JSON in SSM /app/workshop/govease/notification-settings, for example
    {"email_from": "noreply@example.com", "sms_enabled": false, "max_attempts": 3}.
    email_from must be an SES-verified identity. Without it (and with sms_enabled false) notifications are
    delivered in the app only."""
    raw = get("notification_settings")
    data = {}
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            log.warning("notification-settings is not valid JSON; email and SMS are off")
    data = data if isinstance(data, dict) else {}
    try:
        attempts = min(10, max(1, int(data.get("max_attempts", 3))))
    except (TypeError, ValueError):
        attempts = 3
    sender = str(data.get("email_from") or "").strip()
    return {"email_from": sender if "@" in sender else None, "sms_enabled": data.get("sms_enabled") is True,
            "max_attempts": attempts}


def legacy_open_access() -> bool:
    return os.environ.get("LEGACY_OPEN_ACCESS", "true").strip().lower() in ("1", "true", "yes")


DEFAULT_EXPIRING_SOON_DAYS = 90
DEFAULT_REMINDER_DAYS = (90, 60, 30, 7, 1)


def _renewal_settings() -> dict:
    """Optional JSON in SSM /app/workshop/govease/renewal-settings, e.g.
    {"expiring_soon_days": 90, "reminder_days": [90, 60, 30, 7], "service_data_is_demo": true}"""
    raw = get("renewal_settings")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        log.warning("renewal-settings is not valid JSON; using defaults")
        return {}


def _days(value, default: int) -> int:
    try:
        return min(3650, max(1, int(value)))
    except (TypeError, ValueError):
        return default


def expiring_soon_days() -> int:
    """Documents with this many days or fewer left are EXPIRING_SOON (default 90)."""
    env = os.environ.get("EXPIRING_SOON_DAYS") or os.environ.get("EXPIRY_WARNING_DAYS")
    raw = env if env else _renewal_settings().get("expiring_soon_days", DEFAULT_EXPIRING_SOON_DAYS)
    return _days(raw, DEFAULT_EXPIRING_SOON_DAYS)


def expiry_warning_days() -> int:  # name used by earlier code
    return expiring_soon_days()


def reminder_days() -> tuple:
    """Reminder points in days before expiry, largest first (default 90, 60, 30, 7)."""
    env = os.environ.get("RENEWAL_REMINDER_DAYS")
    raw = env.split(",") if env else _renewal_settings().get("reminder_days", DEFAULT_REMINDER_DAYS)
    values = sorted({_days(x, 0) for x in (raw if isinstance(raw, (list, tuple)) else [])} - {0}, reverse=True)
    return tuple(values) or DEFAULT_REMINDER_DAYS


def auto_assign_on_submit() -> bool:
    """Assign new requests automatically by department and workload (off unless enabled)."""
    env = os.environ.get("AUTO_ASSIGN_ON_SUBMIT")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes")
    return bool(_renewal_settings().get("auto_assign_on_submit", False))


DEFAULT_INVALIDATE_ON_DEATH = ("NATIONAL_ID", "PASSPORT")


def invalidate_on_death_types() -> tuple:
    """Document types that become INVALID when a verified DECEASED status is applied (Settings).
    Workshop default: civil ID and passport. Review this for your jurisdiction; other types are kept."""
    env = os.environ.get("INVALIDATE_ON_DEATH")
    raw = env.split(",") if env is not None else _renewal_settings().get("invalidate_on_death",
                                                                          list(DEFAULT_INVALIDATE_ON_DEATH))
    return tuple(sorted({str(x).strip().upper() for x in raw if str(x).strip()}))


def staff_can_register_citizens() -> bool:
    """Staff agents may create verified citizen records at the centre (administrators always may)."""
    env = os.environ.get("STAFF_CAN_REGISTER_CITIZENS")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes")
    return bool(_renewal_settings().get("staff_can_register_citizens", True))


def service_data_is_demo() -> bool:
    """True while the services table holds workshop demonstration data (the default)."""
    env = os.environ.get("SERVICE_DATA_IS_DEMO")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "no")
    return bool(_renewal_settings().get("service_data_is_demo", True))


def reset():
    """Clear cached values (used by tests)."""
    _CACHE.clear()
    _ssm.cache_clear()
