"""Input validation at the tool boundary. Every validator returns a normalized value."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from .common import ValidationError

ROLES = ("CITIZEN", "ADMIN", "STAFF_AGENT")
USER_STATUSES = ("ACTIVE", "DISABLED")
DOCUMENT_TYPES = ("NATIONAL_ID", "PASSPORT", "DRIVING_LICENSE", "BUSINESS_LICENSE",
                  "VEHICLE_REGISTRATION", "OTHER")
DOCUMENT_STATUSES = ("ACTIVE", "VALID", "EXPIRING_SOON", "EXPIRED", "RENEWAL_IN_PROGRESS", "SUPERSEDED",
                     "REPLACED", "REVOKED")
PAYMENT_STATUSES = ("PENDING", "PAID", "FAILED", "REFUNDED")
PAYMENT_METHODS = ("CARD", "CASH", "BANK_TRANSFER", "WALLET")
APPOINTMENT_STATUSES = ("BOOKED", "CHECKED_IN", "COMPLETED", "CANCELLED", "NO_SHOW")
TASK_STATUSES = ("OPEN", "IN_PROGRESS", "DONE", "REASSIGNED")
TASK_PRIORITIES = ("LOW", "NORMAL", "HIGH", "URGENT")
TICKET_STATUSES = ("WAITING", "CALLED", "IN_SERVICE", "COMPLETED", "CANCELLED", "NO_SHOW")
LANGUAGES = ("en", "ar", "fr", "ur", "hi", "fa", "es", "zh")

_EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")
_PHONE = re.compile(r"^\+?[0-9]{7,15}$")
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SLOT = re.compile(r"^([01][0-9]|2[0-3]):(00|30)$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


def text(value, field, *, max_len=200, required=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValidationError(f"{field} is required")
        return None
    if not isinstance(value, (str, int)):
        raise ValidationError(f"{field} must be text")
    value = " ".join(str(value).split())
    if len(value) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters")
    return value


def code(value, field, *, required=True):
    """Identifier-like value: letters, digits, '-' and '_'."""
    value = text(value, field, max_len=64, required=required)
    if value is not None and not _CODE.match(value):
        raise ValidationError(f"{field} may contain only letters, digits, '-' and '_'")
    return value


def email(value, field="email", *, required=True):
    value = text(value, field, max_len=254, required=required)
    if value is None:
        return None
    value = value.lower()
    if not _EMAIL.match(value):
        raise ValidationError(f"{field} is not a valid email address")
    return value


def phone(value, field="phone", *, required=False):
    value = text(value, field, max_len=20, required=required)
    if value is None:
        return None
    value = re.sub(r"[\s()-]", "", value)
    if not _PHONE.match(value):
        raise ValidationError(f"{field} must be 7 to 15 digits, optionally starting with +")
    return value


def iso_date(value, field, *, required=True) -> str | None:
    value = text(value, field, max_len=10, required=required)
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValidationError(f"{field} must be a date in YYYY-MM-DD format") from None


def choice(value, field, options, *, required=True, default=None):
    if value is None or value == "":
        if default is not None:
            return default
        if required:
            raise ValidationError(f"{field} is required")
        return None
    value = str(value).strip().upper() if options is not LANGUAGES else str(value).strip().lower()
    if value not in options:
        raise ValidationError(f"{field} must be one of: {', '.join(options)}")
    return value


def language(value, *, required=False):
    return choice(value, "preferred_language", LANGUAGES, required=required, default="en")


def time_slot(value, field="time_slot", *, default="09:00"):
    value = text(value, field, max_len=5, required=False) or default
    if not _SLOT.match(value):
        raise ValidationError(f"{field} must be HH:MM on the hour or half hour, for example 09:30")
    return value


def amount(value, field="amount") -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValidationError(f"{field} must be a number") from None
    if not result.is_finite() or result <= 0:
        raise ValidationError(f"{field} must be greater than zero")
    if result.as_tuple().exponent < -2:
        raise ValidationError(f"{field} may have at most two decimal places")
    if result > Decimal("1000000"):
        raise ValidationError(f"{field} is too large")
    return result


def currency(value):
    value = (text(value, "currency", max_len=3, required=False) or "AED").upper()
    if not _CURRENCY.match(value):
        raise ValidationError("currency must be a 3-letter ISO code such as AED")
    return value


def form_data(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("form_data must be an object")
    if len(value) > 100:
        raise ValidationError("form_data may have at most 100 fields")
    return value


def positive_int(value, field, *, default, maximum):
    if value is None or value == "":
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be a whole number") from None
    if result < 1 or result > maximum:
        raise ValidationError(f"{field} must be between 1 and {maximum}")
    return result
