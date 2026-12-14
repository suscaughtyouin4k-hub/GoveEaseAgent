"""Government service and renewal process configuration: validation, workflow stages and snapshots.

A process is a row of the existing services table (so lookup_service, the portals and the
agent keep reading one catalog). Every change is published as a new immutable version in
the records table, and each application keeps a snapshot of the version it was submitted
under, so later edits never change its requirements or fee.
"""
import re
from decimal import Decimal, InvalidOperation

from .common import ValidationError

SERVICE_TYPES = ("NEW_ISSUANCE", "RENEWAL")
# Canonical order. SUBMISSION, REVIEW, APPROVAL and ISSUANCE are always required; PAYMENT is
# required exactly when there is a fee; CORRECTION and EXTERNAL_ISSUANCE are optional.
STAGES = ("SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE", "EXTERNAL_ISSUANCE")
MANDATORY_STAGES = ("SUBMISSION", "REVIEW", "APPROVAL", "ISSUANCE")
OPTIONAL_STAGES = ("CORRECTION", "EXTERNAL_ISSUANCE")
APPROVER_ROLES = ("STAFF_AGENT", "ADMIN")
STATUSES = ("ACTIVE", "INACTIVE")
# New issuance of these document types is submitted only by renewal-centre staff (ADMIN or an
# authorized STAFF_AGENT) for a citizen whose identity they checked, never by the citizen.
STAFF_ONLY_ISSUANCE_TYPES = ("NATIONAL_ID", "PASSPORT")
_SERVICE_ID = re.compile(r"^SVC-[A-Z0-9][A-Z0-9-]{1,40}$")
_ARABIC = re.compile(r"[\u0600-\u06FF]")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
# Fields copied into every application at submission (its "original approved requirements").
SNAPSHOT_FIELDS = ("service_id", "process_version", "name", "name_ar", "service_type", "document_type", "department",
                   "fee", "currency", "timeline_days", "validity_months", "required_documents", "requirements",
                   "eligibility_rules", "approval_requirements", "workflow_stages", "demonstration")


def check_service_id(value) -> str:
    sid = str(value or "").strip().upper()
    if not _SERVICE_ID.match(sid):
        raise ValidationError("service_id must look like SVC-PASSPORT-RENEW (letters, digits and dashes)")
    return sid


def _int(value, field, low, high, errors, required=True):
    if value in (None, ""):
        if required:
            errors.append(f"{field} is required")
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        errors.append(f"{field} must be a whole number")
        return None
    if not low <= number <= high:
        errors.append(f"{field} must be between {low} and {high}")
        return None
    return number


def _text(value, field, limit, errors, required=True):
    text = " ".join(str(value or "").split())
    if not text:
        if required:
            errors.append(f"{field} is required")
        return None
    if len(text) > limit:
        errors.append(f"{field} must be at most {limit} characters")
    return text[:limit]


def _lines(value, field, errors, limit=30):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        errors.append(f"{field} must be a list")
        return []
    items = [" ".join(str(x).split())[:200] for x in value if str(x).strip()]
    if len(items) > limit:
        errors.append(f"{field} may have at most {limit} items")
    if len({i.casefold() for i in items}) != len(items):
        errors.append(f"{field} has duplicate items")
    return items


def _bool(value, default):
    if value in (None, ""):
        return default
    return str(value).strip().lower() in ("true", "1", "yes")


def normalize(config: dict, document_types: tuple, departments: list) -> dict:
    """Validate a full process configuration and return it normalized. All problems are reported together."""
    errors = []
    cfg = {}
    cfg["name"] = _text(config.get("name_en") or config.get("name"), "name_en", 120, errors)
    cfg["name_ar"] = _text(config.get("name_ar"), "name_ar", 120, errors)
    if cfg["name_ar"] and not _ARABIC.search(cfg["name_ar"]):
        errors.append("name_ar must be written in Arabic")
    service_type = str(config.get("service_type") or "").strip().upper()
    if service_type not in SERVICE_TYPES:
        errors.append("service_type must be NEW_ISSUANCE or RENEWAL")
    cfg["service_type"] = service_type
    dtype = str(config.get("document_type") or "").strip().upper()
    if dtype not in document_types:
        errors.append("document_type must be one of: " + ", ".join(document_types))
    cfg["document_type"] = dtype
    dept = _text(config.get("department"), "department", 100, errors)
    if dept and departments:
        match = next((d for d in departments if d.casefold() == dept.casefold()), None)
        if not match:
            errors.append("department must be one of: " + ", ".join(departments))
        dept = match or dept
    cfg["department"] = dept
    cfg["description"] = _text(config.get("description"), "description", 1000, errors)
    try:
        fee = Decimal(str(config.get("fee") if config.get("fee") not in (None, "") else "0"))
        if not fee.is_finite() or fee < 0 or fee.as_tuple().exponent < -2 or fee > Decimal("1000000"):
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        errors.append("fee must be zero or a positive amount with at most two decimals")
        fee = Decimal("0")
    cfg["fee"] = fee
    currency = str(config.get("currency") or "").strip().upper()
    if fee > 0 and not _CURRENCY.match(currency):
        errors.append("currency (3-letter code such as AED) is required when there is a fee")
    if currency and not _CURRENCY.match(currency):
        errors.append("currency must be a 3-letter code such as AED")
    cfg["currency"] = currency or None
    cfg["timeline_days"] = _int(config.get("processing_days", config.get("timeline_days")), "processing_days",
                                1, 365, errors)
    cfg["validity_months"] = _int(config.get("validity_months"), "validity_months", 1, 240, errors)
    cfg["required_documents"] = _lines(config.get("required_documents"), "required_documents", errors)
    cfg["requirements"] = _lines(config.get("eligibility_notes", config.get("requirements")), "eligibility_notes",
                                 errors, limit=20)

    rules_in = config.get("eligibility_rules") or {}
    if not isinstance(rules_in, dict):
        errors.append("eligibility_rules must be an object")
        rules_in = {}
    if service_type == "RENEWAL":
        window = _int(rules_in.get("renewal_window_days"), "eligibility_rules.renewal_window_days", 1, 3650, errors)
        allow_expired = _bool(rules_in.get("allow_expired"), True)
        grace = _int(rules_in.get("max_days_after_expiry"), "eligibility_rules.max_days_after_expiry", 0, 3650,
                     errors, required=False)
        if grace is not None and not allow_expired:
            errors.append("max_days_after_expiry applies only when expired documents may be renewed")
        rules = {"renewal_window_days": window, "allow_expired": allow_expired}
        if grace is not None:
            rules["max_days_after_expiry"] = grace
        if "one_valid_document_per_type" in rules_in:
            errors.append("one_valid_document_per_type applies only to NEW_ISSUANCE processes")
    else:
        if any(k in rules_in and rules_in[k] not in (None, "") for k in ("renewal_window_days", "max_days_after_expiry")):
            errors.append("renewal eligibility periods apply only to RENEWAL processes")
        rules = {"one_valid_document_per_type": _bool(rules_in.get("one_valid_document_per_type"), True)}
    cfg["eligibility_rules"] = rules
    cfg["renewal_window_days"] = rules.get("renewal_window_days")

    approval_in = config.get("approval_requirements") or {}
    if not isinstance(approval_in, dict):
        errors.append("approval_requirements must be an object")
        approval_in = {}
    role = str(approval_in.get("approver_role") or "STAFF_AGENT").strip().upper()
    if role not in APPROVER_ROLES:
        errors.append("approval_requirements.approver_role must be STAFF_AGENT or ADMIN")
    cfg["approval_requirements"] = {"approver_role": role,
                                    "approval_note_required": _bool(approval_in.get("approval_note_required"), False)}

    stages_in = config.get("workflow_stages")
    if stages_in in (None, ""):
        stages_in = default_stages(fee, service_type)
    if not isinstance(stages_in, list):
        errors.append("workflow_stages must be a list")
        stages_in = []
    stages = [str(s).strip().upper() for s in stages_in]
    unknown = [s for s in stages if s not in STAGES]
    if unknown:
        errors.append("unknown workflow stages: " + ", ".join(unknown))
    if len(set(stages)) != len(stages):
        errors.append("workflow_stages has duplicates")
    missing = [s for s in MANDATORY_STAGES if s not in stages]
    if missing:
        errors.append("workflow_stages must include " + ", ".join(missing))
    if fee > 0 and "PAYMENT" not in stages:
        errors.append("a process with a fee needs the PAYMENT stage")
    if fee == 0 and "PAYMENT" in stages:
        errors.append("the PAYMENT stage needs a fee above zero")
    if "EXTERNAL_ISSUANCE" in stages and service_type != "RENEWAL":
        errors.append("EXTERNAL_ISSUANCE is available only for RENEWAL processes")
    known = [s for s in stages if s in STAGES]
    if known != sorted(known, key=STAGES.index):
        errors.append("workflow_stages must follow the order " + " > ".join(STAGES))
    cfg["workflow_stages"] = known
    cfg["demonstration"] = _bool(config.get("demonstration"), True)
    if errors:
        raise ValidationError("Invalid process configuration: " + "; ".join(errors))
    return cfg


def default_stages(fee, service_type) -> list:
    stages = ["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL"]
    if Decimal(str(fee or 0)) > 0:
        stages.append("PAYMENT")
    stages.append("ISSUANCE")
    if service_type == "RENEWAL":
        stages.append("EXTERNAL_ISSUANCE")
    return stages


def snapshot(service: dict) -> dict:
    return {k: service[k] for k in SNAPSHOT_FIELDS if service.get(k) is not None}


def stage_enabled(record: dict, stage: str) -> bool:
    """Is a stage part of the process an application (or service) follows? Unconfigured: everything allowed."""
    stages = ((record.get("process_snapshot") or record).get("workflow_stages"))
    return True if not stages else stage in stages


def approval_requirements(record: dict) -> dict:
    return (record.get("process_snapshot") or record).get("approval_requirements") or {}


def is_active(service: dict) -> bool:
    return service.get("status", "ACTIVE") != "INACTIVE"


def staff_only(record: dict) -> bool:
    """A NEW_ISSUANCE process (or an application's snapshot of one) for a civil ID or passport."""
    snap = record.get("process_snapshot") or record
    return snap.get("service_type") == "NEW_ISSUANCE" and snap.get("document_type") in STAFF_ONLY_ISSUANCE_TYPES
