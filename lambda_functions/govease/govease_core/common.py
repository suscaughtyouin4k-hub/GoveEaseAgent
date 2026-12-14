"""Identifiers, clock, domain errors and JSON conversion."""
import secrets
from datetime import date, datetime, timezone
from decimal import Decimal

ID_PREFIXES = {
    "CITIZEN": "CIT", "DOCUMENT": "DOC", "APPLICATION": "APP", "PAYMENT": "PAY",
    "APPOINTMENT": "APT", "RENEWAL": "RNW", "TASK": "TSK", "TICKET": "TKT", "ASSIST": "AST", "LIFECYCLE": "LFC", "ACTION": "ACT",
    "NOTIFICATION": "NTF", "AUDIT": "AUD", "UPLOAD": "UPL",
}


def utcnow() -> datetime:
    """Current UTC time. Tests replace this function to control the clock."""
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> date:
    return utcnow().date()


def new_id(entity: str) -> str:
    """Prefixed id such as APP-20261212-3F9A0C21BE (40 random bits)."""
    return f"{ID_PREFIXES[entity]}-{utcnow():%Y%m%d}-{secrets.token_hex(5).upper()}"


class DomainError(Exception):
    code = "ERROR"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class ValidationError(DomainError):
    code = "VALIDATION_ERROR"


class Forbidden(DomainError):
    code = "FORBIDDEN"


class NotFound(DomainError):
    code = "NOT_FOUND"


class Conflict(DomainError):
    code = "CONFLICT"


class InvalidTransition(DomainError):
    code = "INVALID_TRANSITION"


class NotConfigured(DomainError):
    code = "NOT_CONFIGURED"


class Unauthenticated(DomainError):
    code = "UNAUTHENTICATED"


_INTERNAL_KEYS = ("pk", "sk", "gsi1pk", "gsi1sk", "gsi2pk", "gsi2sk", "gsi3pk", "gsi3sk")


def to_jsonable(value):
    """Convert DynamoDB values (Decimal, set) to JSON types and drop index attributes."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items() if k not in _INTERNAL_KEYS}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    return value
