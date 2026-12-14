"""Business operations for citizens, users, documents, services, applications,
payments, appointments, renewals, tasks, walk-in tickets, notifications and audit.

Every state change writes an append-only audit entry in the same transaction.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError

from . import auth, config, documents as files, payments_sim as sim, processes as proc, validation as v
from .auth import ADMIN, CITIZEN, STAFF_AGENT, Actor
from .common import (Conflict, DomainError, Forbidden, InvalidTransition, NotFound, Unauthenticated, ValidationError,
                     new_id, now_iso, to_jsonable, today)
from .agent_tools import AgentToolsMixin
from .lifecycle import LifecycleMixin
from .notifications import NotificationsMixin
from .repository import META, Repository, key, unique_key

log = logging.getLogger(__name__)

# ---- application state machine ----------------------------------------------------------------
APP_TRANSITIONS = {
    "DRAFT": {"SUBMITTED", "CANCELLED"},
    "SUBMITTED": {"UNDER_REVIEW", "CANCELLED"},
    "UNDER_REVIEW": {"ADDITIONAL_INFO_REQUIRED", "APPROVED", "REJECTED"},
    "ADDITIONAL_INFO_REQUIRED": {"UNDER_REVIEW", "CANCELLED"},
    # COMPLETED is reached only by registering the issued document (register_issued_document /
    # verify_external_document), never by a plain status change. ISSUED is the older final status.
    "APPROVED": {"COMPLETED"},
    "COMPLETED": set(), "ISSUED": set(), "REJECTED": set(), "CANCELLED": set(),
}
APP_STATUSES = tuple(APP_TRANSITIONS)
# Statuses that are official decisions, and those that need a written reason.
# GENERAL: services without a process type (older catalog rows). NEW_ISSUANCE and RENEWAL follow
# the process type, so new issuance requests are told apart from renewals everywhere.
APP_TYPES = ("GENERAL", "RENEWAL", "NEW_ISSUANCE")


def app_type(app: dict) -> str:
    """The application type, also for NEW_ISSUANCE requests stored as GENERAL before types were split."""
    t = app.get("application_type") or "GENERAL"
    return "NEW_ISSUANCE" if t == "GENERAL" and app.get("process_type") == "NEW_ISSUANCE" else t


DECISION_STATUSES = ("APPROVED", "REJECTED", "ADDITIONAL_INFO_REQUIRED", "COMPLETED", "ISSUED")
REASON_REQUIRED = ("REJECTED", "ADDITIONAL_INFO_REQUIRED")
OPEN_STATUSES = ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED")
DECISIONS = {"START_REVIEW": "UNDER_REVIEW", "APPROVE": "APPROVED", "REJECT": "REJECTED",
             "REQUEST_CORRECTION": "ADDITIONAL_INFO_REQUIRED"}
# Request queues in the Administration Portal: statuses plus an optional extra filter.
QUEUES = {
    "UNASSIGNED": (OPEN_STATUSES, lambda a: not a.get("assignee")),
    "ASSIGNED": (("SUBMITTED",), lambda a: bool(a.get("assignee"))),
    "UNDER_REVIEW": (("UNDER_REVIEW",), None),
    "CORRECTION_REQUIRED": (("ADDITIONAL_INFO_REQUIRED",), None),
    "APPROVED": (("APPROVED",), None),
    "AWAITING_PAYMENT": (("APPROVED",), lambda a: a.get("payment_status") in ("PENDING", "FAILED", "DUE")),
    "PAID": (("APPROVED",), lambda a: a.get("payment_status") == "PAID"),
    "REJECTED": (("REJECTED",), None),
    "COMPLETED": (("COMPLETED", "ISSUED"), None),
    "EXTERNAL_VERIFICATION": (OPEN_STATUSES, lambda a: a.get("external_issuance_status") == "PENDING_VERIFICATION"),
    "ON_HOLD": (OPEN_STATUSES, lambda a: bool(a.get("on_hold"))),
}
# Edges a citizen (and any staff agent) may move without being assigned.
CITIZEN_EDGES = {("DRAFT", "SUBMITTED"), ("ADDITIONAL_INFO_REQUIRED", "UNDER_REVIEW"),
                 ("DRAFT", "CANCELLED"), ("SUBMITTED", "CANCELLED"), ("ADDITIONAL_INFO_REQUIRED", "CANCELLED")}
PAYMENT_TRANSITIONS = {"PENDING": {"PAID", "FAILED"}, "PAID": {"REFUNDED"}, "FAILED": set(), "REFUNDED": set()}
APPOINTMENT_TRANSITIONS = {"BOOKED": {"CHECKED_IN", "CANCELLED", "NO_SHOW"},
                           "CHECKED_IN": {"COMPLETED", "CANCELLED"},
                           "COMPLETED": set(), "CANCELLED": set(), "NO_SHOW": set()}
TASK_TRANSITIONS = {"OPEN": {"IN_PROGRESS", "DONE"}, "IN_PROGRESS": {"DONE", "OPEN"},
                    "DONE": set(), "REASSIGNED": set()}
RENEWABLE_DOC_STATUSES = ("ACTIVE", "VALID", "EXPIRING_SOON", "EXPIRED")
SUPERSEDED_STATUSES = ("SUPERSEDED", "REPLACED")  # REPLACED: older records
DEFAULT_RENEWAL_SERVICE = {"NATIONAL_ID": "SVC-ID-RENEW", "BUSINESS_LICENSE": "SVC-LICENSE-RENEW",
                           "VEHICLE_REGISTRATION": "SVC-VEHICLE-REG"}


def _check_transition(table: dict, current: str, new: str, entity: str) -> None:
    if new not in table.get(current, set()):
        allowed = ", ".join(sorted(table.get(current, set()))) or "none (final status)"
        raise InvalidTransition(f"{entity} cannot move from {current} to {new}. Allowed: {allowed}")


def service_fee(service: dict) -> Decimal:
    """Read the fee from a service item; tolerant of numeric or text values such as 'AED 500'."""
    for name in ("fee", "fee_aed", "fees", "price"):
        raw = service.get(name)
        if raw is None:
            continue
        if isinstance(raw, (int, float, Decimal)):
            return Decimal(str(raw))
        match = re.search(r"\d+(?:\.\d+)?", str(raw))
        if match:
            return Decimal(match.group())
    return Decimal("0")


class GovEase(LifecycleMixin, AgentToolsMixin, NotificationsMixin):
    def __init__(self, repo: Repository):
        self.repo = repo

    # ---- shared builders ------------------------------------------------------------------
    @staticmethod
    def _base(entity: str, entity_id: str, **attrs) -> dict:
        ts = now_iso()
        item = {**key(entity, entity_id), "entity_type": entity, "created_at": ts, "updated_at": ts, "version": 1}
        item.update({k: val for k, val in attrs.items() if val is not None})
        return item

    @staticmethod
    def _audit(actor: Actor, action: str, entity: str, entity_id: str, changes: dict | None = None) -> dict:
        ts = now_iso()
        audit_id = new_id("AUDIT")
        return {"pk": f"AUDIT#{entity}#{entity_id}", "sk": f"{ts}#{audit_id}", "entity_type": "AUDIT",
                "audit_id": audit_id, "timestamp": ts, "actor_id": actor.actor_id, "actor_role": actor.role,
                "action": action, "target_type": entity, "target_id": entity_id,
                "changes": changes or {}, "gsi3pk": f"ACTOR#{actor.actor_id}", "gsi3sk": ts}

    def _notification(self, recipient: str, ntype: str, message: str, related_id: str, event=None,
                      params=None) -> dict:
        """A stored (in-app) notification; the dispatcher may also send it by email or SMS later."""
        nid = new_id("NOTIFICATION")
        item = self._base("NOTIFICATION", nid, notification_id=nid, recipient=recipient, channel="IN_APP",
                          type=ntype, message=message, related_id=related_id, status="UNREAD",
                          **self._notification_fields(ntype, message, event, params))
        item.update(gsi1pk=recipient, gsi1sk=f"NOTIFICATION#{item['created_at']}",
                    gsi2pk=f"{recipient}#UNREAD", gsi2sk=item["created_at"])
        return item

    def _require(self, entity: str, entity_id: str, label: str) -> dict:
        item = self.repo.get(entity, v.code(entity_id, f"{label}_id"))
        if not item:
            raise NotFound(f"{label.capitalize()} {entity_id} was not found")
        return item

    def _citizen_for(self, actor: Actor, citizen_id) -> str:
        """Default to the actor's own citizen id and enforce access."""
        auth.require_active(actor)
        cid = v.code(citizen_id, "citizen_id", required=False) or actor.citizen_id
        if not cid:
            raise ValidationError("citizen_id is required")
        self._require_citizen(actor, cid)
        return cid

    # ---- staff scope: role and department ----------------------------------------------------
    @staticmethod
    def _same_department(actor: Actor, department) -> bool:
        return bool(actor.department and department and
                    str(actor.department).casefold() == str(department).casefold())

    def _staff_can_see_application(self, actor: Actor, app: dict) -> bool:
        """A staff agent sees applications assigned to them or belonging to their department."""
        return app.get("assignee") == actor.actor_id or self._same_department(actor, app.get("department"))

    def _staff_can_access_citizen(self, actor: Actor, citizen_id: str) -> bool:
        if self._active_assistance(actor, citizen_id):  # consent and identity recorded by this employee
            return True
        apps = self.repo.query(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="APPLICATION#", limit=100)
        if any(self._staff_can_see_application(actor, a) for a in apps):
            return True
        citizen = self.repo.get("CITIZEN", citizen_id) or {}
        if citizen.get("registered_by") == actor.actor_id:  # walk-in citizens they registered
            return True
        tickets = self.repo.query(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="TICKET#", newest_first=True, limit=10)
        return any(t.get("date") == today().isoformat() and t.get("status") in ("CALLED", "IN_SERVICE", "SERVING")
                   and actor.actor_id in (t.get("called_by"), t.get("served_by")) for t in tickets)

    def _require_citizen(self, actor: Actor, citizen_id) -> None:
        """Citizens: only themselves. Staff agents: citizens with work in their department or assigned
        to them. Administrators: everyone."""
        auth.require_active(actor)
        if actor.role == STAFF_AGENT:
            if not citizen_id or not self._staff_can_access_citizen(actor, citizen_id):
                raise Forbidden("This citizen has no request in your department or assigned to you")
            return
        auth.require_citizen_access(actor, citizen_id)

    def _scoped_applications(self, actor: Actor, status: str, limit: int = 1000) -> list:
        items = self.repo.query_all(f"APPLICATION#STATUS#{status}", index="gsi2", max_items=limit)
        if actor.role == STAFF_AGENT:
            items = [a for a in items if self._staff_can_see_application(actor, a)]
        return items

    def _audit_view(self, actor: Actor, entity: str, entity_id: str) -> None:
        """Record staff and administrator reads of citizen records (best effort)."""
        if actor.is_staff:
            self.repo.put_best_effort([self._audit(actor, "VIEW", entity, entity_id)])

    # ---- citizens and users ---------------------------------------------------------------
    def register_citizen(self, actor: Actor, full_name, national_id, email, date_of_birth=None,
                         phone=None, preferred_language=None, address=None) -> dict:
        """Self-registration always creates a CITIZEN user; no caller can choose a role here."""
        return self._create_citizen(actor, full_name, national_id, email, date_of_birth, phone, preferred_language,
                                    address)

    def _create_citizen(self, actor: Actor, full_name, national_id, email, date_of_birth=None, phone=None,
                        preferred_language=None, address=None, extra: dict | None = None) -> dict:
        if actor.is_registered:
            auth.require_active(actor)
            if not actor.is_staff:
                raise Conflict("You already have a profile. Use get_my_profile to see it")
        dob = v.iso_date(date_of_birth, "date_of_birth", required=False)
        if dob and not (today() - timedelta(days=130 * 366) < date.fromisoformat(dob) < today()):
            raise ValidationError("date_of_birth must be in the past and within 130 years")
        nid = v.code(national_id, "national_id").upper()
        citizen_id = new_id("CITIZEN")
        mail = v.email(email)
        citizen = self._base("CITIZEN", citizen_id, citizen_id=citizen_id,
                             full_name=v.text(full_name, "full_name", max_len=120), national_id=nid,
                             date_of_birth=dob, email=mail, phone=v.phone(phone),
                             preferred_language=v.language(preferred_language),
                             address=v.text(address, "address", max_len=300, required=False),
                             status="ACTIVE", registered_by=actor.actor_id, **(extra or {}))
        citizen.update(gsi2pk="CITIZEN#STATUS#ACTIVE", gsi2sk=citizen["created_at"])
        txn = self.repo.txn().put(citizen)
        txn.put({**unique_key("NATIONAL_ID", nid), "citizen_id": citizen_id})
        txn.put(self._audit(actor, "CREATE", "CITIZEN", citizen_id,
                            {"fields": sorted(k for k in citizen if not k.startswith("gsi") and k not in ("pk", "sk"))}))
        user = None
        if not actor.is_registered:  # self-registration creates the actor's CITIZEN user
            user = self._user_item(actor.actor_id, mail, CITIZEN, citizen_id)
            txn.put(user).put({**unique_key("USER_EMAIL", mail), "user_id": actor.actor_id})
            txn.put(self._audit(actor, "CREATE", "USER", actor.actor_id, {"role": CITIZEN}))
        txn.commit("A citizen with this national id, or a user with this email, already exists")
        return {"citizen": to_jsonable(citizen), "user": to_jsonable(user) if user else None}

    def _user_item(self, user_id: str, mail: str, role: str, citizen_id: str | None) -> dict:
        user = self._base("USER", user_id, user_id=user_id, email=mail, role=role, status="ACTIVE",
                          citizen_id=citizen_id)
        user.update(gsi2pk=f"ROLE#{role}", gsi2sk=mail)
        if citizen_id:
            user.update(gsi1pk=f"CITIZEN#{citizen_id}", gsi1sk=f"USER#{user_id}")
        return user

    def get_my_profile(self, actor: Actor) -> dict:
        result = {"actor_id": actor.actor_id, "role": actor.role, "status": actor.status}
        if actor.is_registered:
            result["user"] = to_jsonable(self.repo.get("USER", actor.actor_id))
        if actor.citizen_id:
            result["citizen"] = to_jsonable(self.repo.get("CITIZEN", actor.citizen_id))
        if not actor.is_registered:
            result["message"] = "No profile yet. Use register_citizen to create one."
        return result

    def _department(self, value, required=False):
        """A department name; must be a configured or service department when any are defined."""
        dept = v.text(value, "department", max_len=100, required=required)
        if dept:
            known = self._known_departments()
            match = next((d for d in known if d.casefold() == dept.casefold()), None)
            if known and not match:
                raise ValidationError("department must be one of: " + ", ".join(known))
            dept = match or dept
        return dept

    def _known_departments(self) -> list:
        from_services = {str(s["department"]) for s in self.repo.scan_services() if s.get("department")}
        return sorted(set(config.departments()) | from_services)

    def list_departments(self, actor: Actor) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        return {"departments": self._known_departments(), "configured": config.departments()}

    def create_user(self, actor: Actor, user_id, email, role, citizen_id=None, full_name=None, department=None,
                    workload_capacity=None) -> dict:
        """ADMIN only. Staff and administrator accounts get a staff ID (STF-0001), name and department."""
        auth.require_role(actor, ADMIN)
        uid = v.code(user_id, "user_id")
        role = v.choice(role, "role", v.ROLES)
        cid = v.code(citizen_id, "citizen_id", required=False)
        mail = v.email(email)
        staff = role in (ADMIN, STAFF_AGENT)
        txn = self.repo.txn()
        if cid:
            txn.check(key("CITIZEN", cid), "attribute_exists(pk)")
        user = self._user_item(uid, mail, role, cid)
        if staff:
            user.update({k: val for k, val in {
                "full_name": v.text(full_name, "full_name", max_len=120, required=False),
                "department": self._department(department, required=role == STAFF_AGENT),
                "workload_capacity": v.positive_int(workload_capacity, "workload_capacity", default=10, maximum=500),
                "staff_id": f"STF-{self.repo.next_counter('COUNTER#STAFF'):04d}", "created_by": actor.actor_id,
            }.items() if val is not None})
            txn.put({**unique_key("STAFF_ID", user["staff_id"]), "user_id": uid})
        txn.put(user).put({**unique_key("USER_EMAIL", mail), "user_id": uid})
        txn.put(self._audit(actor, "CREATE", "USER", uid, {
            "role": role, "citizen_id": cid, **({"staff_id": user["staff_id"], "department": user.get("department")}
                                                 if staff else {})}))
        txn.commit("The user or email already exists, or the citizen was not found")
        return to_jsonable(user)

    def _open_task_count(self, user_id: str) -> int:
        return sum(len(self.repo.query_all(f"USER#{user_id}", index="gsi3", sk_prefix=f"TASK#{s}#", max_items=500))
                   for s in ("OPEN", "IN_PROGRESS"))

    def list_staff(self, actor: Actor, department=None, status=None) -> dict:
        """ADMIN only. Staff agents and administrators with their current open workload."""
        auth.require_role(actor, ADMIN)
        dept = v.text(department, "department", max_len=100, required=False)
        st = v.choice(status, "status", v.USER_STATUSES, required=False)
        staff = []
        for role in (STAFF_AGENT, ADMIN):
            for user in self.repo.query_all(f"ROLE#{role}", index="gsi2", max_items=500):
                if dept and str(user.get("department") or "").casefold() != dept.casefold():
                    continue
                if st and user.get("status") != st:
                    continue
                open_tasks = self._open_task_count(user["user_id"])
                staff.append({**user, "open_tasks": open_tasks,
                              "over_capacity": user.get("workload_capacity") is not None
                              and open_tasks >= int(user["workload_capacity"])})
        staff.sort(key=lambda u: (u.get("staff_id") or "~", u.get("email", "")))
        return {"staff": to_jsonable(staff)}

    def update_user(self, actor: Actor, user_id, role=None, status=None, citizen_id=None, full_name=None,
                    department=None, workload_capacity=None) -> dict:
        auth.require_role(actor, ADMIN)
        user = self._require("USER", user_id, "user")
        role = v.choice(role, "role", v.ROLES, required=False)
        status = v.choice(status, "status", v.USER_STATUSES, required=False)
        cid = v.code(citizen_id, "citizen_id", required=False)
        profile = {k: val for k, val in {
            "full_name": v.text(full_name, "full_name", max_len=120, required=False),
            "department": self._department(department),
            "workload_capacity": v.positive_int(workload_capacity, "workload_capacity", default=None, maximum=500),
        }.items() if val is not None}
        if not (role or status or cid or profile):
            raise ValidationError("Provide something to change")
        if role == STAFF_AGENT and role != user.get("role") and not (profile.get("department") or user.get("department")):
            raise ValidationError("Staff agents need a department")
        if user["user_id"] == actor.actor_id and (status == "DISABLED" or (role and role != ADMIN)):
            raise Forbidden("Administrators cannot disable or demote their own account")
        sets, values, changes = ["updated_at = :now", "version = version + :one"], {":now": now_iso(), ":one": 1, ":v": user["version"]}, {}
        names = {}
        if role:
            sets += ["#role = :role", "gsi2pk = :g2"]
            values.update({":role": role, ":g2": f"ROLE#{role}"})
            names["#role"] = "role"
            changes["role"] = {"from": user.get("role"), "to": role}
        if status:
            sets.append("#status = :status")
            values[":status"] = status
            names["#status"] = "status"
            changes["status"] = {"from": user.get("status"), "to": status}
        for i, (field, val) in enumerate(profile.items()):
            sets.append(f"#p{i} = :p{i}")
            names[f"#p{i}"], values[f":p{i}"] = field, val
            changes[field] = {"from": user.get(field), "to": val}
        txn = self.repo.txn()
        if (role or user.get("role")) in (ADMIN, STAFF_AGENT) and not user.get("staff_id"):
            staff_id = f"STF-{self.repo.next_counter('COUNTER#STAFF'):04d}"
            sets.append("staff_id = :sid")
            values[":sid"] = staff_id
            txn.put({**unique_key("STAFF_ID", staff_id), "user_id": user["user_id"]})
            changes["staff_id"] = {"from": None, "to": staff_id}
        if cid:
            txn.check(key("CITIZEN", cid), "attribute_exists(pk)")
            sets += ["citizen_id = :cid", "gsi1pk = :g1", "gsi1sk = :g1s"]
            values.update({":cid": cid, ":g1": f"CITIZEN#{cid}", ":g1s": f"USER#{user['user_id']}"})
            changes["citizen_id"] = {"from": user.get("citizen_id"), "to": cid}
        txn.update(key("USER", user["user_id"]), "SET " + ", ".join(sets), values,
                   names=names or None, condition="version = :v")
        txn.put(self._audit(actor, "UPDATE", "USER", user["user_id"], changes))
        txn.commit("The user was changed by someone else, or the citizen was not found. Try again")
        return to_jsonable(self.repo.get("USER", user["user_id"]))

    # ---- web sign-in support (not published to the Gateway) ----------------------------------
    def resolve_login(self, identifier) -> dict:
        """Map an email or citizen id to the Cognito username (the email).

        Only the web server calls this, with its own AWS credentials; the result is
        used to sign in and is never shown, so it does not reveal who is registered.
        """
        ident = v.text(identifier, "identifier", max_len=254)
        if "@" in ident:
            return {"username": ident.lower()}
        try:
            nid = v.code(ident, "identifier").upper()
        except ValidationError:
            return {"username": None}
        if not self.repo.has_records:
            return {"username": None}
        lock = self.repo.get_key(unique_key("NATIONAL_ID", nid))
        if not lock:
            return {"username": None}
        users = self.repo.query(f"CITIZEN#{lock['citizen_id']}", index="gsi1", sk_prefix="USER#", limit=10)
        active = [u for u in users if u.get("status") == "ACTIVE" and u.get("email")]
        return {"username": active[0]["email"] if active else None}

    def complete_registration(self, actor: Actor, identity, full_name=None, national_id=None, phone=None,
                              preferred_language=None, date_of_birth=None, address=None) -> dict:
        """Create the signed-in user's CITIZEN profile from their verified Cognito account.

        The email always comes from the verified token, never from the request.
        """
        if identity is None:
            raise Unauthenticated("Sign in to complete your registration")
        if actor.is_registered:
            raise Conflict("You already have a profile")
        if not identity.email_verified:
            raise Forbidden("Verify your email address before completing registration")
        a = identity.attributes
        language = str(preferred_language or a.get("locale") or "en")[:2]  # Cognito locale may be "ar-AE"
        claimed = self._claim_verified_record(actor, identity, national_id or a.get("preferred_username")) or \
            self._claim_legacy_record(actor, identity)
        if claimed:
            return claimed
        return self.register_citizen(actor, full_name or a.get("name"), national_id or a.get("preferred_username"),
                                     identity.email, date_of_birth or a.get("birthdate"),
                                     phone or a.get("phone_number"), language, address)

    def _claim_verified_record(self, actor: Actor, identity, national_id):
        """A citizen registered and identity-checked by staff at the centre can open an online account
        later: same national ID, same (Cognito-verified) email, and no online account yet."""
        try:
            nid = v.code(national_id, "national_id").upper()
        except ValidationError:
            return None
        lock = self.repo.get_key(unique_key("NATIONAL_ID", nid))
        citizen = self.repo.get("CITIZEN", lock["citizen_id"]) if lock else None
        if not citizen or not citizen.get("identity_verified") or \
                str(citizen.get("email") or "").casefold() != str(identity.email or "").casefold():
            return None
        if self.repo.query(f"CITIZEN#{citizen['citizen_id']}", index="gsi1", sk_prefix="USER#", limit=1):
            return None
        mail = v.email(identity.email)
        user = self._user_item(actor.actor_id, mail, CITIZEN, citizen["citizen_id"])
        txn = self.repo.txn().put(user).put({**unique_key("USER_EMAIL", mail), "user_id": actor.actor_id})
        txn.put(self._audit(actor, "LINK", "CITIZEN", citizen["citizen_id"], {"user_id": actor.actor_id,
                                                                             "source": "STAFF_VERIFIED_RECORD"}))
        txn.commit("A user with this email already exists")
        return {"citizen": to_jsonable(citizen), "user": to_jsonable(user), "linked_existing_record": True}

    def _link_user(self, actor: Actor, citizen: dict, user_id: str, email: str, source: str) -> dict:
        """Create the CITIZEN user for an existing citizen record (one account per record and email)."""
        mail = v.email(email)
        user = self._user_item(user_id, mail, CITIZEN, citizen["citizen_id"])
        txn = self.repo.txn().put(user).put({**unique_key("USER_EMAIL", mail), "user_id": user_id})
        txn.put(self._audit(actor, "LINK", "CITIZEN", citizen["citizen_id"], {"user_id": user_id, "source": source}))
        txn.commit("This account or email is already linked")
        return {"citizen": to_jsonable(citizen), "user": to_jsonable(user), "linked_existing_record": True}

    def _claim_legacy_record(self, actor: Actor, identity):
        """A citizen imported from the original workshop citizens table signs up with the email on that
        record: Cognito has verified the email, so the account is linked to the existing record."""
        mail = str(identity.email or "").casefold()
        if not mail:
            return None
        matches = [c for c in self.repo.query_all("CITIZEN#STATUS#ACTIVE", index="gsi2", max_items=2000)
                   if c.get("legacy_source") and str(c.get("email") or "").casefold() == mail]
        if len(matches) != 1:
            return None  # none, or ambiguous: staff link it after checking the person's identity
        citizen = matches[0]
        if self.repo.query(f"CITIZEN#{citizen['citizen_id']}", index="gsi1", sk_prefix="USER#", limit=1):
            return None
        return self._link_user(actor, citizen, actor.actor_id, identity.email, "LEGACY_EMAIL_VERIFIED")

    def list_users(self, actor: Actor, role=None) -> dict:
        auth.require_role(actor, ADMIN)
        r = v.choice(role, "role", v.ROLES, default=STAFF_AGENT)
        return {"role": r, "users": to_jsonable(self.repo.query(f"ROLE#{r}", index="gsi2", limit=100))}

    def list_citizens(self, actor: Actor, limit=None, status=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        n = v.positive_int(limit, "limit", default=50, maximum=100)
        if actor.role == ADMIN:
            st = v.choice(status, "status", ("ACTIVE", "SUSPENDED", "DECEASED"), default="ACTIVE")
            items = self.repo.query(f"CITIZEN#STATUS#{st}", index="gsi2", newest_first=True, limit=n)
            return {"citizens": to_jsonable(items)}
        # Staff agents: only citizens with a request in their department or assigned to them.
        ids = sorted(self._authorized_citizen_ids(actor))[:n]
        return {"citizens": to_jsonable([c for c in (self.repo.get("CITIZEN", i) for i in ids) if c])}

    def _authorized_citizen_ids(self, actor: Actor) -> set:
        ids = set()
        for status in APP_STATUSES:
            ids |= {a["citizen_id"] for a in self._scoped_applications(actor, status) if a.get("citizen_id")}
        return ids

    def get_citizen(self, actor: Actor, citizen_id=None) -> dict:
        cid = self._citizen_for(actor, citizen_id)
        citizen = self._require("CITIZEN", cid, "citizen")
        self._audit_view(actor, "CITIZEN", cid)
        return to_jsonable(citizen)

    def find_citizen_by_national_id(self, actor: Actor, national_id) -> dict:
        auth.require_active(actor)
        lock = self.repo.get_key(unique_key("NATIONAL_ID", v.code(national_id, "national_id").upper()))
        if not lock:
            raise NotFound("No citizen has this national id")
        try:
            self._require_citizen(actor, lock["citizen_id"])
        except Forbidden:
            if actor.role == STAFF_AGENT:  # do not reveal citizens outside the staff agent's scope
                raise NotFound("No citizen with this national id is in your department or assigned to you") from None
            raise
        self._audit_view(actor, "CITIZEN", lock["citizen_id"])
        return to_jsonable(self._require("CITIZEN", lock["citizen_id"], "citizen"))

    # ---- staff-assisted submission (Administration Portal) ------------------------------------
    # A staff member may act for a citizen only after recording the citizen's consent and checking
    # their identity document, or an authorized representative's authority. The assisted session is
    # bound to that employee and citizen and expires; every step is audited.
    ASSIST_MINUTES = 120
    ASSIST_METHODS = ("ID_DOCUMENT_CHECKED", "AUTHORIZED_REPRESENTATIVE")
    LIVE_TICKET = ("CALLED", "IN_SERVICE", "SERVING")

    @staticmethod
    def _yes(value) -> bool:
        return value is True or str(value).strip().lower() in ("true", "1", "yes")

    @staticmethod
    def _mask_email(mail) -> str:
        name, _, domain = str(mail or "").partition("@")
        return f"{name[:1]}***@{domain}" if domain else ""

    def search_citizens(self, actor: Actor, query) -> dict:
        """Find a citizen to assist: national ID or citizen ID (exact), email (exact) or part of the name.
        Results show only what is needed to pick the right person; the search is audited."""
        auth.require_human_staff(actor)
        q = v.text(query, "query", max_len=120)
        if len(q) < 3:
            raise ValidationError("Enter at least 3 characters")
        found = {}
        ident = re.sub(r"\s", "", q).upper()
        if re.fullmatch(r"[A-Z0-9-]{3,64}", ident):
            lock = self.repo.get_key(unique_key("NATIONAL_ID", ident))
            if lock:
                found[lock["citizen_id"]] = "NATIONAL_ID"
        direct = self.repo.get("CITIZEN", q.strip()) if re.fullmatch(r"[A-Za-z0-9_-]{3,64}", q.strip()) else None
        if direct:
            found.setdefault(direct["citizen_id"], "CITIZEN_ID")
        if not found:
            needle = q.casefold()
            by_email = "@" in q
            for c in self.repo.query_all("CITIZEN#STATUS#ACTIVE", index="gsi2", max_items=2000):
                if (by_email and str(c.get("email") or "").casefold() == needle) or \
                        (not by_email and needle in str(c.get("full_name") or "").casefold()):
                    found[c["citizen_id"]] = "EMAIL" if by_email else "NAME"
                if len(found) >= 20:
                    break
        results = []
        for cid, matched in list(found.items())[:20]:
            c = self.repo.get("CITIZEN", cid)
            if not c:
                continue
            results.append({"citizen_id": cid, "full_name": c.get("full_name"), "matched_by": matched,
                            "national_id_masked": self.mask_number(c.get("national_id")),
                            "date_of_birth": c.get("date_of_birth"), "email_masked": self._mask_email(c.get("email")),
                            "status": c.get("status", "ACTIVE"), "identity_verified": bool(c.get("identity_verified")),
                            "assisted_session_active": bool(self._active_assistance(actor, cid))})
        self.repo.put_best_effort([self._audit(actor, "SEARCH", "CITIZEN", "SEARCH", {
            "matched_by": sorted(set(found.values())), "results": len(results)})])
        return {"citizens": to_jsonable(results)}

    def register_verified_citizen(self, actor: Actor, full_name, national_id, email, id_number_checked, consent,
                                  date_of_birth=None, phone=None, preferred_language=None, address=None,
                                  ticket_id=None) -> dict:
        """Staff at the centre create a citizen record after checking the citizen's identity document,
        then start an assisted session for them. Staff agents need the setting to allow it."""
        auth.require_human_staff(actor)
        if actor.role == STAFF_AGENT and not config.staff_can_register_citizens():
            raise Forbidden("Only administrators can register citizens at the centre")
        if not self._yes(consent):
            raise ValidationError("Record the citizen's consent before registering them")
        nid = v.code(national_id, "national_id").upper()
        if v.code(id_number_checked, "id_number_checked").upper() != nid:
            raise ValidationError("The number read from the identity document does not match the national ID entered")
        ts = now_iso()
        out = self._create_citizen(actor, full_name, nid, email, date_of_birth, phone, preferred_language, address,
                                   extra={"identity_verified": True, "identity_verification_method": "ID_DOCUMENT_CHECKED",
                                          "identity_verified_by": actor.actor_id, "identity_verified_at": ts,
                                          "registration_channel": "WALK_IN"})
        cid = out["citizen"]["citizen_id"]
        session = self.start_assisted_session(actor, cid, "ID_DOCUMENT_CHECKED", True, id_number_checked=nid,
                                              ticket_id=ticket_id)
        return {"citizen": out["citizen"], "assistance": session}

    def _visit_ticket(self, actor: Actor, citizen_id: str, ticket_id=None):
        """The citizen's ticket being served today (by this employee first), or the named ticket."""
        if ticket_id:
            ticket = self._require("TICKET", ticket_id, "ticket")
            if ticket.get("citizen_id") != citizen_id:
                raise ValidationError("The ticket belongs to a different citizen")
            if ticket.get("date") != today().isoformat() or ticket.get("status") not in self.LIVE_TICKET:
                raise InvalidTransition(f"Ticket {ticket['ticket_number']} is not being served now")
            return ticket
        live = [t for t in self.repo.query(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="TICKET#",
                                           newest_first=True, limit=10)
                if t.get("date") == today().isoformat() and t.get("status") in self.LIVE_TICKET]
        mine = [t for t in live if actor.actor_id in (t.get("called_by"), t.get("served_by"))]
        return (mine or live or [None])[0]

    def _active_assistance(self, actor: Actor, citizen_id) -> dict | None:
        if not actor.is_staff or not citizen_id:
            return None
        for item in self.repo.query(f"USER#{actor.actor_id}", index="gsi3", sk_prefix=f"ASSIST#{citizen_id}#",
                                    newest_first=True, limit=5):
            if item.get("status") == "ACTIVE" and str(item.get("expires_at", "")) > now_iso():
                return item
        return None

    def start_assisted_session(self, actor: Actor, citizen_id, verification_method, consent, id_number_checked=None,
                               representative_name=None, representative_id=None, authority_reference=None,
                               ticket_id=None) -> dict:
        """Record consent and verified identity (or authority) so this employee may act for the citizen."""
        auth.require_human_staff(actor)
        citizen = self._require("CITIZEN", citizen_id, "citizen")
        cid = citizen["citizen_id"]
        if citizen.get("status", "ACTIVE") != "ACTIVE":
            raise InvalidTransition("This citizen record is not active")
        if actor.citizen_id and actor.citizen_id == cid:
            raise Forbidden("Staff cannot act for themselves. Use the Citizen Portal for your own applications")
        method = v.choice(verification_method, "verification_method", self.ASSIST_METHODS)
        if not self._yes(consent):
            raise ValidationError("Record the citizen's consent (or the representative's authority) first")
        details = {}
        if method == "ID_DOCUMENT_CHECKED":
            checked = v.code(id_number_checked, "id_number_checked").upper()
            if checked != str(citizen.get("national_id") or "").upper():
                self.repo.put_best_effort([self._audit(actor, "ASSIST_DENIED", "CITIZEN", cid,
                                                       {"reason": "ID_NUMBER_MISMATCH"})])
                raise Forbidden("The identity document checked does not match this citizen's record")
        else:
            rep_id = v.code(representative_id, "representative_id").upper()
            if rep_id == str(citizen.get("national_id") or "").upper():
                raise ValidationError("A representative must be a different person from the citizen")
            details = {"representative_name": v.text(representative_name, "representative_name", max_len=120),
                       "representative_id": rep_id,
                       "authority_reference": v.text(authority_reference, "authority_reference", max_len=120)}
        ticket = self._visit_ticket(actor, cid, ticket_id)
        staff = self.repo.get("USER", actor.actor_id) or {}
        ts = now_iso()
        expires = (datetime.fromisoformat(ts.replace("Z", "+00:00")) + timedelta(minutes=self.ASSIST_MINUTES)
                   ).strftime("%Y-%m-%dT%H:%M:%SZ")
        aid = new_id("ASSIST")
        item = self._base("ASSIST", aid, assistance_id=aid, citizen_id=cid, staff_user_id=actor.actor_id,
                          staff_id=staff.get("staff_id"), staff_role=actor.role, verification_method=method,
                          citizen_consent=True, consent_recorded_at=ts, expires_at=expires, status="ACTIVE",
                          ticket_id=(ticket or {}).get("ticket_id"), **details)
        item.update(gsi1pk=f"CITIZEN#{cid}", gsi1sk=f"ASSIST#{ts}",
                    gsi3pk=f"USER#{actor.actor_id}", gsi3sk=f"ASSIST#{cid}#{ts}")
        txn = self.repo.txn().put(item)
        txn.put(self._audit(actor, "ASSIST_START", "CITIZEN", cid, {
            "assistance_id": aid, "verification_method": method, "consent": True,
            **({"ticket_id": ticket["ticket_id"]} if ticket else {}),
            **({"representative_id": details["representative_id"],
                "authority_reference": details["authority_reference"]} if details else {})}))
        txn.put(self._notification(f"CITIZEN#{cid}", "ASSISTED_SESSION",
                                   f"Renewal-centre staff member {staff.get('staff_id') or ''} is helping you with "
                                   "your applications today. If you did not ask for help, contact the Renewal Centre.",
                                   aid))
        txn.commit("Could not record the assisted session. Try again")
        return to_jsonable({k: val for k, val in item.items() if not k.startswith("gsi") and k not in ("pk", "sk")})

    def end_assisted_session(self, actor: Actor, assistance_id) -> dict:
        auth.require_human_staff(actor)
        item = self._require("ASSIST", assistance_id, "assistance")
        if item["staff_user_id"] != actor.actor_id and actor.role != ADMIN:
            raise Forbidden("This assisted session belongs to another employee")
        if item.get("status") != "ACTIVE":
            return {"assistance_id": item["assistance_id"], "status": item.get("status")}
        txn = self.repo.txn().update(key("ASSIST", item["assistance_id"]), "SET #s = :s, ended_at = :now, updated_at = :now",
                                     {":s": "ENDED", ":now": now_iso()}, names={"#s": "status"})
        txn.put(self._audit(actor, "ASSIST_END", "CITIZEN", item["citizen_id"], {"assistance_id": item["assistance_id"]}))
        txn.commit("Could not end the assisted session")
        return {"assistance_id": item["assistance_id"], "status": "ENDED"}

    def list_assisted_sessions(self, actor: Actor) -> dict:
        """This employee's active assisted sessions."""
        auth.require_human_staff(actor)
        items = [i for i in self.repo.query(f"USER#{actor.actor_id}", index="gsi3", sk_prefix="ASSIST#",
                                            newest_first=True, limit=50)
                 if i.get("status") == "ACTIVE" and str(i.get("expires_at", "")) > now_iso()]
        for i in items:
            i["full_name"] = (self.repo.get("CITIZEN", i["citizen_id"]) or {}).get("full_name")
        return {"sessions": to_jsonable([{k: val for k, val in i.items() if not k.startswith("gsi")
                                          and k not in ("pk", "sk")} for i in items])}

    def _submission_context(self, actor: Actor, citizen_id: str, confirmed) -> dict:
        """How an application is being submitted: ONLINE by the citizen, or by staff for the citizen
        (WALK_IN when linked to the citizen's ticket). Staff need an active assisted session."""
        if not actor.is_staff:
            return {"application_channel": "ONLINE", "submitted_by_role": actor.role}
        auth.require_human_staff(actor)
        if actor.citizen_id and actor.citizen_id == citizen_id:
            raise Forbidden("Staff cannot act for themselves. Use the Citizen Portal for your own applications")
        session = self._active_assistance(actor, citizen_id)
        if not session:
            raise Forbidden("Verify the citizen's identity or authority and record their consent "
                            "(start an assisted session) before submitting on their behalf")
        if not self._yes(confirmed):
            raise ValidationError("The citizen must review and confirm the application before it is submitted")
        ticket = self._visit_ticket(actor, citizen_id, session.get("ticket_id")) if session.get("ticket_id") and \
            (self.repo.get("TICKET", session["ticket_id"]) or {}).get("status") in self.LIVE_TICKET \
            else self._visit_ticket(actor, citizen_id)
        staff = self.repo.get("USER", actor.actor_id) or {}
        return {k: val for k, val in {
            "application_channel": "WALK_IN" if ticket else "ONLINE", "assisted": True,
            "assistance_id": session["assistance_id"], "submitted_by_role": actor.role,
            "submitted_by_staff_id": staff.get("staff_id"), "verification_method": session["verification_method"],
            "citizen_confirmation": "REPRESENTATIVE" if session["verification_method"] == "AUTHORIZED_REPRESENTATIVE"
            else "IN_PERSON", "ticket_id": (ticket or {}).get("ticket_id"),
            "ticket_number": (ticket or {}).get("ticket_number")}.items() if val is not None}

    STAFF_ONLY_MESSAGE = ("New civil ID and passport applications are submitted by renewal-centre staff after "
                          "checking your identity in person. Book an appointment at the Renewal Centre to apply")

    def _authorize_issuance(self, actor: Actor, svc: dict, channel: dict) -> None:
        """Only ADMIN, or a STAFF_AGENT of the process's department, acting in an assisted session."""
        if not actor.is_staff or not channel.get("assisted"):
            raise Forbidden(self.STAFF_ONLY_MESSAGE)
        if actor.role == STAFF_AGENT and svc.get("department") and not self._same_department(actor, svc["department"]):
            raise Forbidden(f"Only {svc['department']} staff and administrators can submit "
                            f"{svc.get('name') or svc['service_id']} applications")

    def _issuance_form(self, citizen: dict, form_data) -> dict:
        """Identity fields come from the verified citizen record; staff may add contact details and notes."""
        data = form_data or {}
        if not isinstance(data, dict):
            raise ValidationError("form_data must be an object")
        unknown = sorted(set(data) - set(self.EDITABLE_RENEWAL_FIELDS))
        if unknown:
            raise ValidationError("These fields come from the verified citizen record and cannot be changed here: "
                                  + ", ".join(unknown))
        editable = {"contact_phone": v.phone(data.get("contact_phone"), "contact_phone"),
                    "preferred_language": v.language(data.get("preferred_language")),
                    "notes": v.text(data.get("notes"), "notes", max_len=500, required=False)}
        verified = {"full_name": citizen.get("full_name"), "citizen_id": citizen["citizen_id"],
                    "national_id": citizen.get("national_id"), "date_of_birth": citizen.get("date_of_birth"),
                    "email": citizen.get("email")}
        return {**{k: val for k, val in editable.items() if val not in (None, "")},
                **{k: val for k, val in verified.items() if val}}

    def prepare_issuance(self, actor: Actor, citizen_id, service_type) -> dict:
        """Staff issuance form: verified citizen details, requirements, supporting documents and fee."""
        auth.require_human_staff(actor)
        cid = self._citizen_for(actor, citizen_id)
        svc = self._require_service(service_type)
        if svc.get("service_type") != "NEW_ISSUANCE":
            raise ValidationError("This is not a new issuance process")
        citizen = self._require("CITIZEN", cid, "citizen")
        session = self._active_assistance(actor, cid)
        try:
            self._authorize_issuance(actor, svc, {"assisted": bool(session)})
            authorized, note = True, None
        except Forbidden as exc:
            authorized, note = False, exc.message
        held = [d for d in self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="DOCUMENT#", limit=100)
                if d.get("document_type") == svc.get("document_type")
                and self.display_status(d) in ("VALID", "EXPIRING_SOON", "UNDER_RENEWAL")]
        one_only = (svc.get("eligibility_rules") or {}).get("one_valid_document_per_type")
        eligible = not (one_only and held)
        supporting = self._supporting_requirements(None, svc, cid)
        requirements = svc.get("requirements") or []
        self._audit_view(actor, "CITIZEN", cid)
        return to_jsonable({
            "service": {**self._renewal_info(svc), "name_ar": svc.get("name_ar"), "description": svc.get("description"),
                        "document_type": svc.get("document_type"), "department": svc.get("department"),
                        "validity_months": svc.get("validity_months"), "process_version": svc.get("process_version"),
                        "requirements": list(requirements) if isinstance(requirements, (list, tuple, set))
                        else [str(requirements)], "staff_only_submission": proc.staff_only(svc)},
            "citizen": {"citizen_id": cid, "full_name": citizen.get("full_name"),
                        "national_id": citizen.get("national_id"), "date_of_birth": citizen.get("date_of_birth"),
                        "email": citizen.get("email"), "identity_verified": bool(citizen.get("identity_verified")),
                        "verification_method": (session or {}).get("verification_method")},
            "supporting_documents": supporting,
            "missing_supporting_documents": [x["index"] for x in supporting if not x["satisfied_by"]],
            "eligibility": {"eligible": eligible, "reason": None if eligible else "HOLDS_VALID_DOCUMENT"},
            "authorized": authorized, "authorization_note": note,
            "citizen_status": citizen.get("status", "ACTIVE"),
            "can_submit": authorized and eligible and citizen.get("status", "ACTIVE") == "ACTIVE",
            "demonstration_data": self._is_demo(svc)})

    @staticmethod
    def _submitted_text(app_id: str, service: str, channel: dict) -> str:
        if not channel.get("assisted"):
            return f"Application {app_id} was submitted."
        place = "at the Renewal Centre" if channel["application_channel"] == "WALK_IN" else "by the Renewal Centre"
        return (f"Application {app_id} ({service}) was submitted on your behalf {place} by staff member "
                f"{channel.get('submitted_by_staff_id') or ''}. If you did not ask for this, contact the Renewal Centre.")

    # ---- documents ------------------------------------------------------------------------
    @staticmethod
    def _document_status(expiry: str) -> str:
        days = (date.fromisoformat(expiry) - today()).days
        if days < 0:
            return "EXPIRED"
        return "EXPIRING_SOON" if days <= config.expiry_warning_days() else "ACTIVE"

    def _document_item(self, citizen_id: str, document_type, document_number, issue_date, expiry_date,
                       s3_key=None, actor_id=None) -> dict:
        dtype = v.choice(document_type, "document_type", config.document_type_codes())
        issued = v.iso_date(issue_date, "issue_date")
        expiry = v.iso_date(expiry_date, "expiry_date")
        if expiry <= issued:
            raise ValidationError("expiry_date must be later than issue_date")
        s3 = v.text(s3_key, "s3_key", max_len=1024, required=False)
        if s3 and (s3.startswith("/") or ".." in s3):
            raise ValidationError("s3_key must be a relative key without '..'")
        doc_id = new_id("DOCUMENT")
        doc = self._base("DOCUMENT", doc_id, document_id=doc_id, citizen_id=citizen_id, document_type=dtype,
                         document_number=v.code(document_number, "document_number").upper(), issue_date=issued,
                         expiry_date=expiry, s3_key=s3, status=self._document_status(expiry), added_by=actor_id)
        doc.update(gsi1pk=f"CITIZEN#{citizen_id}", gsi1sk=f"DOCUMENT#{doc['created_at']}",
                   gsi2pk="DOCUMENT_EXPIRY", gsi2sk=f"{expiry}#{doc_id}")
        return doc

    def add_document(self, actor: Actor, document_type, document_number, issue_date, expiry_date,
                     citizen_id=None, s3_key=None) -> dict:
        cid = self._citizen_for(actor, citizen_id)
        doc = self._document_item(cid, document_type, document_number, issue_date, expiry_date, s3_key, actor.actor_id)
        self._check_number_free(doc)
        txn = self.repo.txn().check(key("CITIZEN", cid), "attribute_exists(pk)").put(doc)
        txn.put(self._number_lock(doc))
        txn.put(self._audit(actor, "CREATE", "DOCUMENT", doc["document_id"],
                            {"document_type": doc["document_type"], "status": doc["status"]}))
        txn.commit("The citizen was not found, or this document is already registered")
        return self._with_display(to_jsonable(doc))

    @staticmethod
    def _number_lock(doc: dict) -> dict:
        """One record per document type and number across all citizens."""
        return {**unique_key("DOCUMENT_NUMBER", f"{doc['document_type']}#{doc['document_number']}"),
                "document_id": doc["document_id"], "citizen_id": doc["citizen_id"]}

    def _check_number_free(self, doc: dict) -> None:
        if self.repo.get_key(unique_key("DOCUMENT_NUMBER", f"{doc['document_type']}#{doc['document_number']}")):
            raise Conflict("A document with this type and number is already registered")

    @staticmethod
    def display_status(doc: dict) -> str:
        """Citizen-facing status: VALID, EXPIRING_SOON, EXPIRED, UNDER_RENEWAL or INVALID.

        Computed from today's date, so a stored ACTIVE record that has since expired shows EXPIRED.
        """
        stored = doc.get("status")
        if stored in SUPERSEDED_STATUSES:
            return "SUPERSEDED"
        if stored in ("REVOKED", "INVALID"):
            return "INVALID"
        if stored == "RENEWAL_IN_PROGRESS":
            return "UNDER_RENEWAL"
        try:
            days = (date.fromisoformat(str(doc.get("expiry_date"))) - today()).days
        except ValueError:
            return "INVALID"
        if days < 0:
            return "EXPIRED"
        return "EXPIRING_SOON" if days <= config.expiry_warning_days() else "VALID"

    def _with_display(self, doc: dict) -> dict:
        doc["display_status"] = self.display_status(doc)
        return doc

    def list_documents(self, actor: Actor, citizen_id=None) -> dict:
        cid = self._citizen_for(actor, citizen_id)
        items = self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="DOCUMENT#", newest_first=True)
        return {"citizen_id": cid, "documents": [self._with_display(d) for d in to_jsonable(items)]}

    def list_document_types(self, actor: Actor) -> dict:
        return {"document_types": config.document_types()}

    # ---- renewal planner ------------------------------------------------------------------------
    @staticmethod
    def _type_label(code: str) -> str:
        return next((t["en"] for t in config.document_types() if t["code"] == code), str(code))

    @staticmethod
    def mask_number(number) -> str:
        """Show only the last characters: SP1234567 -> •••••4567."""
        s = str(number or "")
        keep = 4 if len(s) > 6 else 2 if len(s) > 3 else 0
        return "•" * (len(s) - keep) + s[len(s) - keep:] if s else ""

    @staticmethod
    def _service_currency(svc: dict):
        """Currency only from the service record: a currency attribute, a fee_aed attribute, or text like 'AED 500'."""
        if svc.get("currency"):
            return str(svc["currency"]).upper()
        if svc.get("fee_aed") is not None:
            return "AED"
        for name in ("fee", "fees", "price"):
            match = re.search(r"\b([A-Z]{3})\b", str(svc.get(name) or ""))
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _is_demo(svc: dict) -> bool:
        if "demonstration" in svc:
            return bool(svc["demonstration"])
        if str(svc.get("data_source", "")).upper() == "OFFICIAL":
            return False
        return config.service_data_is_demo()

    def _renewal_info(self, svc: dict | None):
        if not svc:
            return None
        has_fee = any(svc.get(k) is not None for k in ("fee", "fee_aed", "fees", "price"))
        requirements = svc.get("required_documents") or []
        return {"service_id": svc["service_id"], "service_name": svc.get("name"),
                "fee": service_fee(svc) if has_fee else None, "currency": self._service_currency(svc) if has_fee else None,
                "processing_days": svc.get("timeline_days"),
                "required_documents": list(requirements) if isinstance(requirements, (list, tuple, set)) else [requirements],
                "renewal_window_days": svc.get("renewal_window_days"),
                "source": "services_table", "demonstration": self._is_demo(svc)}

    def _plan_entry(self, doc: dict, svc: dict | None) -> dict:
        status = self.display_status(doc)
        try:
            days = (date.fromisoformat(str(doc.get("expiry_date"))) - today()).days
        except ValueError:
            days = None
        reminders = () if doc.get("reminders_stopped") else config.reminder_days()
        reached = [t for t in reminders if days is not None and 0 <= days <= t]
        upcoming = [t for t in reminders if days is not None and days > t]
        renewal = self._renewal_info(svc)
        # Eligibility: only the service's own configured window counts as a rule. Without one,
        # the planner default (expiring soon or expired) applies and is labelled as such.
        if status == "INVALID":
            eligible, reason, basis = False, "DOCUMENT_INVALID", None
        elif status == "UNDER_RENEWAL":
            eligible, reason, basis = False, "RENEWAL_IN_PROGRESS", None
        elif renewal is None:
            eligible, reason, basis = False, "NO_RENEWAL_SERVICE", None
        elif renewal["renewal_window_days"] is not None:
            window = int(renewal["renewal_window_days"])
            rules = (svc or {}).get("eligibility_rules") or {}
            grace = rules.get("max_days_after_expiry")
            if days is not None and days < 0 and rules.get("allow_expired") is False:
                eligible, reason = False, "EXPIRED_NOT_RENEWABLE"
            elif days is not None and grace is not None and days < -int(grace):
                eligible, reason = False, "EXPIRED_TOO_LONG"
            else:
                eligible = days is not None and days <= window
                reason = "WITHIN_SERVICE_WINDOW" if eligible else "OUTSIDE_SERVICE_WINDOW"
            basis = "SERVICE_RULE"
        else:
            eligible = status in ("EXPIRING_SOON", "EXPIRED")
            reason, basis = ("EXPIRING_OR_EXPIRED" if eligible else "NOT_YET_DUE"), "PLANNER_DEFAULT"
        notes = {
            "DOCUMENT_INVALID": "The document has been officially invalidated.",
            "RENEWAL_IN_PROGRESS": "A renewal request is already open.",
            "NO_RENEWAL_SERVICE": "No renewal service is configured for this document type.",
            "WITHIN_SERVICE_WINDOW": "Within the renewal window configured for the service.",
            "OUTSIDE_SERVICE_WINDOW": "Outside the renewal window configured for the service.",
            "EXPIRED_NOT_RENEWABLE": "This process does not renew expired documents. Apply for a new issuance.",
            "EXPIRED_TOO_LONG": "Expired longer than this process allows. Apply for a new issuance.",
            "EXPIRING_OR_EXPIRED": (f"Expiring within {config.expiring_soon_days()} days or expired "
                                    "(GovEase planner default, not an official eligibility rule)."),
            "NOT_YET_DUE": (f"More than {config.expiring_soon_days()} days remaining "
                            "(GovEase planner default, not an official eligibility rule)."),
        }
        return {"document_id": doc["document_id"], "document_type": doc.get("document_type"),
                "document_type_label": self._type_label(doc.get("document_type")),
                "masked_number": self.mask_number(doc.get("document_number")), "expiry_date": doc.get("expiry_date"),
                "days_remaining": days, "status": status,
                "reminder_threshold_days": min(reached) if reached else None,
                "next_reminder_date": (date.fromisoformat(doc["expiry_date"]) - timedelta(days=max(upcoming))).isoformat()
                if upcoming else None,
                "renewal": renewal, "eligible": eligible, "eligibility_reason": reason, "eligibility_basis": basis,
                "eligibility_note": notes[reason]}

    def get_renewal_plan(self, actor: Actor, citizen_id=None, within_days=None) -> dict:
        """Days remaining, status, fee, eligibility and processing time for every current document."""
        cid = self._citizen_for(actor, citizen_id)
        horizon = v.positive_int(within_days, "within_days", default=config.expiring_soon_days(), maximum=3650)
        docs = [d for d in self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="DOCUMENT#", limit=100)
                if d.get("status") not in SUPERSEDED_STATUSES]  # superseded documents have a newer record
        rows = self.repo.scan_services()
        entries = sorted((self._plan_entry(d, self._renewal_service(d.get("document_type"), rows)) for d in docs),
                         key=lambda e: (e["days_remaining"] is None, e["days_remaining"] or 0))
        citizen_status = (self.repo.get("CITIZEN", cid) or {}).get("status", "ACTIVE")
        if citizen_status != "ACTIVE":
            for e in entries:
                e.update(eligible=False, eligibility_reason=f"CITIZEN_{citizen_status}", eligibility_basis=None,
                         eligibility_note=f"The citizen record is {citizen_status}. New renewal requests are not "
                                          "accepted.", reminder_threshold_days=None, next_reminder_date=None)
        counts = {s: sum(1 for e in entries if e["status"] == s)
                  for s in ("VALID", "EXPIRING_SOON", "EXPIRED", "UNDER_RENEWAL", "INVALID")}
        upcoming = [e for e in entries if e["status"] in ("EXPIRING_SOON", "EXPIRED", "VALID")
                    and e["days_remaining"] is not None and e["days_remaining"] <= horizon]
        totals, unknown = {}, 0
        for e in upcoming:
            fee = (e["renewal"] or {}).get("fee")
            if fee is None:
                unknown += 1
                continue
            cur = e["renewal"]["currency"] or "CURRENCY_NOT_CONFIGURED"
            totals[cur] = totals.get(cur, Decimal("0")) + fee
        demo = any((e["renewal"] or {}).get("demonstration") for e in entries)
        return to_jsonable({
            "citizen_id": cid, "citizen_status": citizen_status, "as_of": today().isoformat(),
            "expiring_soon_days": config.expiring_soon_days(),
            "reminder_days": list(config.reminder_days()), "documents": entries, "counts": counts,
            "upcoming": {"within_days": horizon, "document_ids": [e["document_id"] for e in upcoming],
                         "costs": [{"currency": c, "total": t} for c, t in sorted(totals.items())],
                         "fee_not_configured": unknown},
            "demonstration_data": demo,
            "notice": ("Fees, requirements and processing times come from the GovEase services table. "
                       + ("In this workshop they are demonstration values, not official government fees or rules. "
                          if demo else "")
                       + "Eligibility uses a service's configured renewal window when one exists; otherwise the "
                         "GovEase planner default applies, which is not an official rule."),
        })

    # ---- document files: upload, verify, extract, save, view ------------------------------------
    def _check_key_access(self, actor: Actor, key_: str) -> None:
        """samples/ holds synthetic workshop documents; citizens/<id>/ belongs to that citizen."""
        if key_.startswith("samples/"):
            return
        if actor.is_registered:
            auth.require_active(actor)
            if actor.is_admin or (actor.citizen_id and key_.startswith(f"citizens/{actor.citizen_id}/")):
                return
            if actor.role == STAFF_AGENT and key_.startswith("citizens/"):
                self._require_citizen(actor, key_.split("/")[1])  # department or assignment
                return
            raise Forbidden("You can only read your own documents")
        if key_.startswith("citizens/") or not config.legacy_open_access():
            raise Forbidden("Sign in to read uploaded documents")

    def extract_document(self, actor: Actor, document_key) -> dict:
        """Legacy tool, now with an ownership check. Output keeps 'fields' and adds 'extracted'."""
        key_ = files.check_key(document_key)
        self._check_key_access(actor, key_)
        response = files.analyze(key_)
        parsed = files.extract_fields(response)
        return {"document_key": key_, "fields": files.form_fields(response), "extracted": parsed["values"],
                "confidence": parsed["confidence"], "warnings": parsed["warnings"]}

    def create_document_upload(self, actor: Actor, file_name, content_type, size_bytes, sha256,
                               citizen_id=None, purpose=None, requirement=None) -> dict:
        """purpose DOCUMENT (My Documents, default) or SUPPORTING (attached to an application)."""
        cid = self._citizen_for(actor, citizen_id)
        purpose = v.choice(purpose, "purpose", ("DOCUMENT", "SUPPORTING", "ISSUED", "EXTERNAL"), default="DOCUMENT")
        if purpose == "ISSUED":
            auth.require_human_staff(actor)  # newly issued documents are uploaded by staff in the portal
        name = files.safe_file_name(file_name)
        ctype = files.check_content_type(name, content_type)
        try:
            size = int(size_bytes)
        except (TypeError, ValueError):
            raise ValidationError("size_bytes must be a whole number") from None
        if not 0 < size <= files.max_upload_bytes():
            raise ValidationError(f"Files must be between 1 byte and {files.max_upload_bytes() // (1024 * 1024)} MB")
        sha = files.check_sha256(sha256)
        if purpose == "DOCUMENT":
            existing = self.repo.get_key(unique_key("DOC_FILE", f"{cid}#{sha}"))
            if existing:
                raise Conflict(f"You already uploaded this file as document {existing['document_id']}")
        uid = new_id("UPLOAD")
        folder = {"DOCUMENT": "documents", "SUPPORTING": "supporting", "ISSUED": "issued",
                  "EXTERNAL": "external"}[purpose]
        doc_key = f"citizens/{cid}/{folder}/{uid}{files.CONTENT_TYPES[ctype]}"
        upload = self._base("UPLOAD", uid, upload_id=uid, citizen_id=cid, uploaded_by=actor.actor_id,
                            document_key=doc_key, file_name=name, content_type=ctype, size_bytes=size, sha256=sha,
                            status="PENDING", purpose=purpose,
                            requirement=v.text(requirement, "requirement", max_len=200, required=False))
        upload.update(gsi1pk=f"CITIZEN#{cid}", gsi1sk=f"UPLOAD#{upload['created_at']}")
        txn = self.repo.txn().put(upload)
        txn.put(self._audit(actor, "CREATE", "UPLOAD", uid, {"content_type": ctype, "size_bytes": size}))
        txn.commit("Could not start the upload. Try again")
        return {"upload_id": uid, "document_key": doc_key, "bucket": files.bucket(), "content_type": ctype,
                "upload": files.presigned_upload(doc_key, ctype, size), "expires_in": files.URL_TTL}

    def _require_upload(self, actor: Actor, upload_id) -> dict:
        auth.require_active(actor)
        upload = self._require("UPLOAD", upload_id, "upload")
        self._require_citizen(actor, upload["citizen_id"])
        return upload

    def _set_upload(self, upload: dict, status: str, expected: tuple, **attrs) -> None:
        sets = ["#s = :s", "updated_at = :now"] + [f"{k} = :{k}" for k in attrs]
        values = {":s": status, ":now": now_iso(), **{f":{k}": val for k, val in attrs.items()}}
        values.update({f":e{i}": e for i, e in enumerate(expected)})
        cond = "#s IN (" + ", ".join(f":e{i}" for i in range(len(expected))) + ")"
        self.repo.txn().update(key("UPLOAD", upload["upload_id"]), "SET " + ", ".join(sets), values,
                               names={"#s": "status"}, condition=cond).commit("The upload changed. Start again")

    def _verify_file(self, upload: dict) -> None:
        """The stored object must be exactly the declared file; otherwise reject it and delete it."""
        data = files.read_object(upload["document_key"])
        problem = None
        if len(data) != int(upload["size_bytes"]):
            problem = "The uploaded file size does not match"
        elif files.sha256_hex(data) != upload["sha256"]:
            problem = "The uploaded file does not match its checksum"
        elif not files.signature_matches(upload["content_type"], data[:16]):
            problem = "The file content is not a valid PDF, JPG or PNG"
        if problem:
            self._set_upload(upload, "REJECTED", ("PENDING",), rejection_reason=problem)
            files.delete_object(upload["document_key"])
            raise ValidationError(problem)

    def verify_supporting_upload(self, actor: Actor, upload_id) -> dict:
        """Check a supporting document file (no Textract) so it can be attached to an application."""
        upload = self._require_upload(actor, upload_id)
        if upload.get("purpose") not in ("SUPPORTING", "ISSUED", "EXTERNAL"):
            raise ValidationError("This upload is not a supporting or issued document file")
        if upload["status"] == "PENDING":
            self._verify_file(upload)
            self._set_upload(upload, "VERIFIED", ("PENDING",))
        elif upload["status"] != "VERIFIED":
            raise InvalidTransition(f"This upload is {upload['status']}")
        return {"upload_id": upload["upload_id"], "file_name": upload["file_name"],
                "requirement": upload.get("requirement"), "status": "VERIFIED"}

    def extract_upload(self, actor: Actor, upload_id) -> dict:
        """Verify the uploaded file, then read it with Textract for the citizen to review."""
        upload = self._require_upload(actor, upload_id)
        if upload["status"] not in ("PENDING", "VERIFIED"):
            raise InvalidTransition(f"This upload is {upload['status']}")
        if upload["status"] == "PENDING":
            self._verify_file(upload)
        warnings, values, confidence = [], {}, {}
        try:
            parsed = files.extract_fields(files.analyze(upload["document_key"]))
            values, confidence, warnings = parsed["values"], parsed["confidence"], parsed["warnings"]
        except (ClientError, BotoCoreError) as exc:
            # Multi-page PDFs, unreadable scans, or no AWS credentials in LOCAL mode: enter the details by hand.
            reason = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
            log.warning("textract failed for %s: %s", upload["upload_id"], reason)
            warnings = ["EXTRACTION_FAILED"]
        profile = self.repo.get("CITIZEN", upload["citizen_id"]) or {}
        name_match = files.names_match(values.get("holder_name"), profile.get("full_name"))
        if name_match is False:
            warnings.append("NAME_MISMATCH")
        stored = {k: val for k, val in values.items() if val}
        self._set_upload(upload, "VERIFIED", ("PENDING", "VERIFIED"), extracted=stored,
                         extraction_confidence={k: Decimal(str(c)) for k, c in confidence.items()},
                         extraction_warnings=warnings)
        return {"upload_id": upload["upload_id"], "document_key": upload["document_key"],
                "file_name": upload["file_name"], "extracted": values, "confidence": confidence,
                "warnings": warnings, "name_matches_profile": name_match}

    def save_uploaded_document(self, actor: Actor, upload_id, document_type, document_number, issue_date,
                               expiry_date, holder_name=None, issuing_authority=None) -> dict:
        """Store the citizen-confirmed (and possibly corrected) details with the verified file."""
        upload = self._require_upload(actor, upload_id)
        if upload.get("purpose") not in (None, "DOCUMENT"):
            raise ValidationError("This file belongs to an application and is not saved from My Documents")
        if upload["status"] != "VERIFIED":
            raise InvalidTransition("Read the document first, then confirm its details")
        doc = self._document_item(upload["citizen_id"], document_type, document_number, issue_date, expiry_date,
                                  upload["document_key"], actor.actor_id)
        doc.update({k: val for k, val in {
            "holder_name": v.text(holder_name, "holder_name", max_len=120, required=False),
            "issuing_authority": v.text(issuing_authority, "issuing_authority", max_len=120, required=False),
        }.items() if val})
        extracted = upload.get("extracted") or {}
        corrected = sorted(f for f in ("document_type", "document_number", "issue_date", "expiry_date",
                                       "holder_name", "issuing_authority")
                           if extracted.get(f) and str(extracted[f]) != str(doc.get(f, "")))
        doc.update(file_name=upload["file_name"], content_type=upload["content_type"], size_bytes=upload["size_bytes"],
                   sha256=upload["sha256"], upload_id=upload["upload_id"], source="UPLOAD",
                   confirmed_by_citizen=not actor.is_staff, corrected_fields=corrected)
        if self.repo.get_key(unique_key("DOC_FILE", f"{upload['citizen_id']}#{upload['sha256']}")):
            raise Conflict("This file is already saved as a document")
        self._check_number_free(doc)
        txn = self.repo.txn().put(doc).put(self._number_lock(doc))
        txn.put({**unique_key("DOC_FILE", f"{upload['citizen_id']}#{upload['sha256']}"),
                 "document_id": doc["document_id"]})
        txn.update(key("UPLOAD", upload["upload_id"]), "SET #s = :s, document_id = :d, updated_at = :now",
                   {":s": "SAVED", ":d": doc["document_id"], ":now": now_iso(), ":v": "VERIFIED"},
                   names={"#s": "status"}, condition="#s = :v")
        txn.put(self._audit(actor, "CREATE", "DOCUMENT", doc["document_id"],
                            {"source": "UPLOAD", "document_type": doc["document_type"],
                             "corrected_fields": corrected}))
        txn.commit("This file or a document with this number is already registered")
        return self._with_display(to_jsonable(doc))

    def cancel_upload(self, actor: Actor, upload_id) -> dict:
        upload = self._require_upload(actor, upload_id)
        if upload["status"] not in ("PENDING", "VERIFIED"):
            raise InvalidTransition(f"This upload is {upload['status']}")
        self._set_upload(upload, "CANCELLED", ("PENDING", "VERIFIED"))
        files.delete_object(upload["document_key"])
        return {"upload_id": upload["upload_id"], "status": "CANCELLED"}

    def get_document_url(self, actor: Actor, document_id) -> dict:
        """Short-lived view and download links for the owner (or staff). Every issue is audited."""
        auth.require_active(actor)
        doc = self._require("DOCUMENT", document_id, "document")
        self._require_citizen(actor, doc["citizen_id"])
        if not doc.get("s3_key"):
            raise NotFound("This document has no file")
        key_ = files.check_key(doc["s3_key"])
        name = doc.get("file_name") or f"{doc['document_type'].lower()}{files.CONTENT_TYPES.get(doc.get('content_type'), '')}"
        result = {"document_id": doc["document_id"], "expires_in": files.URL_TTL,
                  "view_url": files.presigned_download(key_, name, doc.get("content_type"), attachment=False),
                  "download_url": files.presigned_download(key_, name, doc.get("content_type"), attachment=True)}
        self.repo.txn().put(self._audit(actor, "FILE_ACCESS", "DOCUMENT", doc["document_id"],
                                        {"expires_in": files.URL_TTL})).commit("Could not record access")
        return result

    def update_document_status(self, actor: Actor, document_id, status, reason=None) -> dict:
        """ADMIN in the portal only. Correct or revoke a government record. Renewal statuses are managed by
        renewals, and invalidations from a lifecycle case by that case."""
        auth.require_human_staff(actor, ADMIN)
        doc = self._require("DOCUMENT", document_id, "document")
        if doc.get("invalidated_case_id"):
            raise InvalidTransition("This document was invalidated by a citizen lifecycle case. Use a status correction")
        new = v.choice(status, "status", ("ACTIVE", "EXPIRING_SOON", "EXPIRED", "REVOKED"))
        if doc["status"] in ("RENEWAL_IN_PROGRESS", *SUPERSEDED_STATUSES):
            raise InvalidTransition(f"A document with status {doc['status']} is managed by its renewal")
        reason = v.text(reason, "reason", max_len=300, required=False)
        txn = self.repo.txn().update(
            key("DOCUMENT", doc["document_id"]), "SET #s = :s, updated_at = :now, version = version + :one",
            {":s": new, ":now": now_iso(), ":one": 1, ":v": doc["version"]},
            names={"#s": "status"}, condition="version = :v")
        txn.put(self._audit(actor, "STATUS_CHANGE", "DOCUMENT", doc["document_id"],
                            {"status": {"from": doc["status"], "to": new}, **({"reason": reason} if reason else {})}))
        txn.commit("The document was changed by someone else. Reload and retry")
        return {"document_id": doc["document_id"], "previous_status": doc["status"], "status": new}

    def list_expiring_documents(self, actor: Actor, within_days=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        days = v.positive_int(within_days, "within_days", default=config.expiry_warning_days(), maximum=365)
        start, end = today().isoformat(), (today() + timedelta(days=days)).isoformat()
        items = self.repo.query_all("DOCUMENT_EXPIRY", index="gsi2", sk_between=(start, end + "#~"))
        items = [i for i in items if i.get("status") not in ("REVOKED", "INVALID", *SUPERSEDED_STATUSES)
                 and not i.get("reminders_stopped")]
        if actor.role == STAFF_AGENT:
            allowed = self._authorized_citizen_ids(actor)
            items = [i for i in items if i.get("citizen_id") in allowed]
        items.sort(key=lambda i: i.get("expiry_date", ""))
        return {"from": start, "to": end, "documents": to_jsonable(items[:100])}

    # ---- services -------------------------------------------------------------------------
    @staticmethod
    def _match_service(service_type, rows):
        q = str(service_type or "").strip().lower()
        for r in rows:
            if not proc.is_active(r):
                continue
            if q == str(r["service_id"]).lower():
                return r
            for name in (str(r.get("name", "")).lower(), str(r.get("name_ar", "")).lower()):
                if q and name and (q in name or name in q):
                    return r
        return None

    def lookup_service(self, service_type) -> dict:
        """Legacy tool. Returns the active process (all its configured fields), or the available ones."""
        rows = [r for r in self.repo.scan_services() if proc.is_active(r)]
        found = self._match_service(service_type, rows)
        if found:
            return found
        return {"error": "not found",
                "available_services": [{"service_id": r["service_id"], "name": r.get("name")} for r in rows]}

    def _renewal_service(self, document_type: str, rows: list):
        """The catalog service that renews a document type, or None. Never invented."""
        rows = [r for r in rows if proc.is_active(r)]
        configured = sorted((r for r in rows if r.get("service_type") == "RENEWAL"
                             and r.get("document_type") == document_type), key=lambda r: str(r["service_id"]))
        if configured:  # an administrator configured a renewal process for this document type
            return configured[0]
        by_id = {str(r["service_id"]): r for r in rows}
        if document_type in DEFAULT_RENEWAL_SERVICE and DEFAULT_RENEWAL_SERVICE[document_type] in by_id:
            return by_id[DEFAULT_RENEWAL_SERVICE[document_type]]
        label = next((t["en"] for t in config.document_types() if t["code"] == document_type), "")
        return self._match_service(f"{label} renewal", rows) if label and document_type != "OTHER" else None

    def _require_service(self, service_type) -> dict:
        svc = self.lookup_service(service_type)
        if "error" in svc:
            raise NotFound(f"Service '{service_type}' was not found. Available: "
                           + ", ".join(s["service_id"] for s in svc["available_services"]))
        return svc

    @staticmethod
    def _text_list(value, field):
        if value is None:
            return None
        if not isinstance(value, list) or len(value) > 30:
            raise ValidationError(f"{field} must be a list of at most 30 items")
        return [v.text(d, f"{field} item", max_len=200) for d in value if str(d).strip()]

    def _service_fields(self, fee=None, currency=None, timeline_days=None, required_documents=None,
                        requirements=None, description=None, department=None, renewal_window_days=None,
                        demonstration=None, name=None) -> dict:
        fields = {
            "name": v.text(name, "name", max_len=120, required=False),
            "fee": None if fee is None else (Decimal("0") if fee in (0, "0", "0.00") else v.amount(fee, "fee")),
            "currency": v.currency(currency) if currency else None,
            "timeline_days": v.positive_int(timeline_days, "timeline_days", default=None, maximum=365),
            "required_documents": self._text_list(required_documents, "required_documents"),
            "requirements": self._text_list(requirements, "requirements"),
            "description": v.text(description, "description", max_len=1000, required=False),
            "department": self._department(department),
            "renewal_window_days": v.positive_int(renewal_window_days, "renewal_window_days", default=None,
                                                  maximum=3650),
            "demonstration": None if demonstration is None else str(demonstration).lower() in ("true", "1", "yes"),
        }
        return {k: val for k, val in fields.items() if val is not None}

    # ---- process configuration (versioned) -------------------------------------------------------
    PROCESS_INPUTS = ("name_en", "name_ar", "service_type", "document_type", "department", "description", "fee",
                      "currency", "processing_days", "validity_months", "required_documents", "eligibility_rules",
                      "eligibility_notes", "approval_requirements", "workflow_stages", "demonstration")

    def _process_versions(self, service_id: str) -> list:
        return self.repo.query_all(f"PROCESS#{service_id}", sk_prefix="VERSION#", max_items=500)

    def _publish(self, actor: Actor, service_id: str, cfg: dict, existing: dict | None, status: str, reason: str,
                 action: str) -> dict:
        """Write version n+1 (immutable) and make it the current catalog row, in one transaction."""
        ts = now_iso()
        current = int((existing or {}).get("process_version") or 0)
        version = current + 1
        item = {**cfg, "service_id": service_id, "status": status, "process_version": version, "configured": True,
                "created_at": (existing or {}).get("created_at", ts), "created_by": (existing or {}).get("created_by",
                                                                                                         actor.actor_id),
                "updated_at": ts, "updated_by": actor.actor_id}
        item = {k: val for k, val in item.items() if val is not None}
        changed = sorted(k for k in set(item) | set(existing or {})
                         if k not in ("updated_at", "updated_by", "process_version", "created_at", "created_by",
                                      "configured")
                         and to_jsonable((existing or {}).get(k)) != to_jsonable(item.get(k)))
        txn = self.repo.txn()
        txn.put({"pk": f"PROCESS#{service_id}", "sk": f"VERSION#{version:06d}", "entity_type": "PROCESS_VERSION",
                 "service_id": service_id, "version": version, "config": item, "created_at": ts,
                 "created_by": actor.actor_id, "reason": reason, "changed_fields": changed, "action": action})
        if existing is None:
            txn.put(item, table=self.repo.services_name, condition="attribute_not_exists(service_id)")
        elif current:
            txn.put(item, table=self.repo.services_name, condition="process_version = :v", values={":v": current})
        else:  # older catalog rows without a version yet
            txn.put(item, table=self.repo.services_name,
                    condition="attribute_exists(service_id) AND attribute_not_exists(process_version)")
        txn.put(self._audit(actor, action, "SERVICE", service_id, {
            "version": version, "changed_fields": changed, "reason": reason,
            **({"fee": {"from": str(existing.get("fee")), "to": str(item.get("fee"))}}
               if existing and "fee" in changed else {})}))
        txn.commit("The process was changed by someone else (or already exists). Reload and retry")
        return to_jsonable(item)

    def _process_config(self, values: dict) -> dict:
        return proc.normalize(values, config.document_type_codes(), self._known_departments())

    def create_process(self, actor: Actor, service_id, reason, name_en=None, name_ar=None, service_type=None,
                       document_type=None, department=None, description=None, fee=None, currency=None,
                       processing_days=None, validity_months=None, required_documents=None, eligibility_rules=None,
                       eligibility_notes=None, approval_requirements=None, workflow_stages=None, demonstration=None,
                       active=True) -> dict:
        """ADMIN only, in the portal. Version 1 of a new NEW_ISSUANCE or RENEWAL process."""
        auth.require_human_staff(actor, ADMIN)
        sid = proc.check_service_id(service_id)
        if self.repo.get_service(sid):
            raise Conflict(f"Service {sid} already exists. Edit it instead")
        reason = v.text(reason, "reason", max_len=300)
        values = {k: val for k, val in locals().items() if k in self.PROCESS_INPUTS}
        cfg = self._process_config(values)
        status = "ACTIVE" if str(active).lower() in ("true", "1", "yes") else "INACTIVE"
        return self._publish(actor, sid, cfg, None, status, reason, "CREATE")

    def update_process(self, actor: Actor, service_id, expected_version, reason, name_en=None, name_ar=None,
                       service_type=None, document_type=None, department=None, description=None, fee=None,
                       currency=None, processing_days=None, validity_months=None, required_documents=None,
                       eligibility_rules=None, eligibility_notes=None, approval_requirements=None,
                       workflow_stages=None, demonstration=None) -> dict:
        """ADMIN only. Publishes a new version; applications already submitted keep their own snapshot."""
        auth.require_human_staff(actor, ADMIN)
        sid = proc.check_service_id(service_id)
        existing = self.repo.get_service(sid)
        if not existing:
            raise NotFound(f"Service {sid} was not found")
        current = int(existing.get("process_version") or 0)
        if int(expected_version if expected_version not in (None, "") else -1) != current:
            raise Conflict(f"The process is at version {current}. Reload it before saving")
        reason = v.text(reason, "reason", max_len=300)
        given = {k: val for k, val in locals().items() if k in self.PROCESS_INPUTS and val is not None}
        merged = {**existing, "name_en": existing.get("name"), "processing_days": existing.get("timeline_days"),
                  "eligibility_notes": existing.get("requirements"), **given}
        if "workflow_stages" not in given and "fee" in given and existing.get("workflow_stages"):
            merged["workflow_stages"] = None  # recompute the default stages for the new fee
        cfg = self._process_config(merged)
        return self._publish(actor, sid, cfg, existing, existing.get("status", "ACTIVE"), reason, "UPDATE")

    def set_process_status(self, actor: Actor, service_id, active, reason) -> dict:
        """ADMIN only. Inactive processes are not offered to citizens or the agent; open applications continue."""
        auth.require_human_staff(actor, ADMIN)
        sid = proc.check_service_id(service_id)
        existing = self.repo.get_service(sid)
        if not existing:
            raise NotFound(f"Service {sid} was not found")
        reason = v.text(reason, "reason", max_len=300)
        status = "ACTIVE" if str(active).lower() in ("true", "1", "yes") else "INACTIVE"
        if existing.get("status", "ACTIVE") == status:
            raise Conflict(f"The process is already {status}")
        if status == "ACTIVE" and existing.get("configured"):
            self._process_config({**existing, "name_en": existing.get("name"),
                                  "processing_days": existing.get("timeline_days"),
                                  "eligibility_notes": existing.get("requirements")})  # still valid?
        cfg = {k: val for k, val in existing.items() if k not in ("service_id", "status", "process_version",
                                                                 "created_at", "created_by", "updated_at",
                                                                 "updated_by", "configured")}
        return self._publish(actor, sid, cfg, existing, status, reason, "ACTIVATE" if status == "ACTIVE" else "DEACTIVATE")

    def list_processes(self, actor: Actor, service_type=None, include_inactive=True) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        st = v.choice(service_type, "service_type", proc.SERVICE_TYPES, required=False)
        rows = [r for r in self.repo.scan_services()
                if (not st or r.get("service_type") == st)
                and (str(include_inactive).lower() not in ("false", "0") or proc.is_active(r))]
        rows.sort(key=lambda r: str(r["service_id"]))
        return {"processes": to_jsonable([{**r, "status": r.get("status", "ACTIVE"),
                                           "demonstration": self._is_demo(r)} for r in rows])}

    def get_process(self, actor: Actor, service_id) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        sid = proc.check_service_id(service_id)
        current = self.repo.get_service(sid)
        if not current:
            raise NotFound(f"Service {sid} was not found")
        versions = sorted(self._process_versions(sid), key=lambda x: x["version"], reverse=True)
        return to_jsonable({"process": current, "versions": [
            {k: x.get(k) for k in ("version", "created_at", "created_by", "reason", "changed_fields", "action", "config")}
            for x in versions]})

    def list_service_catalog(self, actor: Actor, service_type=None) -> dict:
        """Active processes with what citizens need to know, in English and Arabic (portal and AI agent)."""
        st = v.choice(service_type, "service_type", proc.SERVICE_TYPES, required=False)
        rows = [r for r in self.repo.scan_services() if proc.is_active(r) and (not st or r.get("service_type") == st)]
        public = ("service_id", "name", "name_ar", "service_type", "document_type", "department", "description",
                  "fee", "currency", "timeline_days", "validity_months", "required_documents", "requirements",
                  "eligibility_rules", "process_version")
        items = [{**{k: r.get(k) for k in public if r.get(k) is not None}, "demonstration": self._is_demo(r),
                  **({"staff_only_submission": True, "how_to_apply": self.STAFF_ONLY_MESSAGE + "."}
                     if proc.staff_only(r) else {})}
                 for r in sorted(rows, key=lambda r: str(r["service_id"]))]
        return to_jsonable({"services": items, "demonstration_data": any(i["demonstration"] for i in items),
                            "notice": "Fees and rules come from the GovEase services table"
                                      + (" and are demonstration values in this workshop." if any(
                                          i["demonstration"] for i in items) else ".")})

    def _record_version(self, actor: Actor, item: dict, action: str, reason: str) -> None:
        """Version history for changes made through the older create_service / update_service tools."""
        self.repo.put_best_effort([{
            "pk": f"PROCESS#{item['service_id']}", "sk": f"VERSION#{int(item['process_version']):06d}",
            "entity_type": "PROCESS_VERSION", "service_id": item["service_id"], "version": int(item["process_version"]),
            "config": item, "created_at": now_iso(), "created_by": actor.actor_id, "reason": reason, "action": action,
            "changed_fields": []}])

    def list_services(self, actor: Actor) -> dict:
        """Staff and administrators: the whole catalog, including administrative fields."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        rows = sorted(self.repo.scan_services(), key=lambda s: str(s["service_id"]))
        return {"services": to_jsonable([{**s, "demonstration": self._is_demo(s)} for s in rows])}

    def create_service(self, actor: Actor, service_id, name, fee=0, timeline_days=None,
                       required_documents=None, description=None, currency=None, requirements=None,
                       department=None, renewal_window_days=None, demonstration=None) -> dict:
        auth.require_role(actor, ADMIN)
        item = {"service_id": v.code(service_id, "service_id").upper(), "name": v.text(name, "name", max_len=120),
                "fee": Decimal("0"), "timeline_days": 7, "required_documents": [],
                **self._service_fields(fee, currency, timeline_days, required_documents, requirements, description,
                                       department, renewal_window_days, demonstration),
                "created_at": now_iso(), "created_by": actor.actor_id, "process_version": 1}
        self.repo.put_service(item)
        self._record_version(actor, item, "CREATE", "Created with create_service")
        self.repo.put_best_effort([self._audit(actor, "CREATE", "SERVICE", item["service_id"],
                                               {"fee": str(item["fee"]), "department": item.get("department")})])
        return to_jsonable(item)

    def update_service(self, actor: Actor, service_id, name=None, fee=None, currency=None, timeline_days=None,
                       required_documents=None, requirements=None, description=None, department=None,
                       renewal_window_days=None, demonstration=None) -> dict:
        """ADMIN only. Changes only the given fields; every change is audited with old and new values."""
        auth.require_role(actor, ADMIN)
        sid = v.code(service_id, "service_id").upper()
        old = self.repo.get_service(sid)
        if not old:
            raise NotFound(f"Service {sid} was not found")
        changes = self._service_fields(fee, currency, timeline_days, required_documents, requirements, description,
                                       department, renewal_window_days, demonstration, name)
        if not changes:
            raise ValidationError("Provide at least one field to change")
        version = int(old.get("process_version") or 0) + 1
        updated = self.repo.update_service(sid, {**changes, "updated_at": now_iso(), "updated_by": actor.actor_id,
                                                 "process_version": version})
        self._record_version(actor, updated, "UPDATE", "Updated with update_service")
        self.repo.put_best_effort([self._audit(actor, "UPDATE", "SERVICE", sid, {
            k: {"from": str(old.get(k)) if old.get(k) is not None else None, "to": str(val)}
            for k, val in changes.items()})])
        return to_jsonable(updated)

    # ---- applications ---------------------------------------------------------------------
    # Copied onto the index item so My Applications can list without reading every application.
    _INDEX_FIELDS = ("application_type", "service_name", "department", "submitted_date", "payment_status",
                     "document_id", "fee", "currency", "application_channel", "submitted_by", "assisted",
                     "ticket_number", "process_type", "document_type")

    def _application_items(self, actor: Actor, citizen_id: str, service: dict, form: dict,
                           status: str, renewal_id: str | None = None, extra: dict | None = None):
        """A new application (unique id) for the applications table, plus its index item.

        Department, fee and currency come only from the service record; missing values stay unset.
        """
        aid = new_id("APPLICATION")
        ts = now_iso()
        app = {"application_id": aid, "citizen_id": citizen_id, "service_id": service["service_id"],
               "status": status, "form_data": form, "created_at": ts, "updated_at": ts, "version": 1,
               "fee": service_fee(service), "submitted_by": actor.actor_id,
               "status_history": [{"status": status, "at": ts, "by": actor.actor_id}]}
        details = {"application_type": "NEW_ISSUANCE" if service.get("service_type") == "NEW_ISSUANCE" else "GENERAL",
                   "document_type": service.get("document_type") if service.get("service_type") == "NEW_ISSUANCE"
                   else None, "service_name": service.get("name"),
                   "department": service.get("department"), "submitted_date": today().isoformat(),
                   "submitted_at": ts, "payment_status": "NOT_DUE", "currency": self._service_currency(service),
                   "fee_demonstration": self._is_demo(service), "renewal_id": renewal_id,
                   "process_version": service.get("process_version"), "process_type": service.get("service_type"),
                   "process_snapshot": proc.snapshot(service) or None, **(extra or {})}
        app.update({k: val for k, val in details.items() if val is not None})
        index = {**key("APPLICATION", aid), "entity_type": "APPLICATION_INDEX", "application_id": aid,
                 "citizen_id": citizen_id, "service_id": service["service_id"], "status": status,
                 "created_at": ts, "updated_at": ts, "renewal_id": renewal_id,
                 "gsi1pk": f"CITIZEN#{citizen_id}", "gsi1sk": f"APPLICATION#{ts}",
                 "gsi2pk": f"APPLICATION#STATUS#{status}", "gsi2sk": ts,
                 **{f: app.get(f) for f in self._INDEX_FIELDS}}
        index = {k: val for k, val in index.items() if val is not None}
        return app, index

    def submit_application(self, actor: Actor, service_type, form_data, citizen_id, document_id=None,
                           application_type=None, attachments=None, confirmed=False) -> dict:
        """Submit an application. Original inputs are unchanged; new ids prevent overwrites.

        With document_id this is a renewal request: the citizen must confirm, the document must be
        eligible with no open renewal, identity fields come from verified records, and every
        required supporting document must be on file or attached.
        """
        wanted = v.choice(application_type, "application_type", APP_TYPES,
                            default="RENEWAL" if document_id else "GENERAL")
        if document_id or wanted == "RENEWAL":
            if not document_id:
                raise ValidationError("document_id is required for a renewal application")
            if not actor.is_registered:
                raise Forbidden("Sign in with a registered account to request a renewal")
            if confirmed is not True and str(confirmed).strip().lower() != "true":
                raise ValidationError("The citizen must review and confirm the application before it is submitted")
            doc, svc, entry = self._renewal_context(actor, document_id)
            if service_type and svc and self._require_service(service_type)["service_id"] != svc["service_id"]:
                raise ValidationError(f"This document is renewed through {svc['service_id']}")
            form = self._renewal_form(doc, form_data, strict=True)
            return self._submit_renewal(actor, doc, svc, entry, form, attachments)
        form = v.form_data(form_data)
        if actor.is_registered:
            auth.require_active(actor)
            if not actor.is_staff:
                if not actor.citizen_id:
                    raise Forbidden("Your account is not linked to a citizen profile")
                citizen_id = actor.citizen_id
        elif not config.legacy_open_access():
            raise Forbidden("Sign in with a registered account to submit applications")
        cid = v.code(citizen_id, "citizen_id")
        self._require_active_citizen(cid)
        channel = self._submission_context(actor, cid, confirmed) if actor.is_registered \
            else {"application_channel": "ONLINE"}
        if channel.get("assisted") and not self.repo.get("CITIZEN", cid):
            raise NotFound(f"Citizen {cid} was not found")
        svc = self.lookup_service(service_type)
        if "error" in svc and channel.get("assisted"):
            raise NotFound(f"Service '{service_type}' is not an active process staff can apply for")
        extra = dict(channel)
        if "error" not in svc and proc.staff_only(svc):
            # Civil ID and passport issuance: staff only, from verified records, with every supporting document.
            self._authorize_issuance(actor, svc, channel)
            citizen = self._require("CITIZEN", cid, "citizen")
            form = self._issuance_form(citizen, form_data)
            _, attached = self._attachments(actor, self._supporting_requirements(None, svc, cid), attachments, cid)
            extra.update(attachments=attached, issuance_form="STAFF",
                         identity_verified=bool(citizen.get("identity_verified")) or
                         channel.get("verification_method") == "ID_DOCUMENT_CHECKED")
        if "error" in svc:  # legacy behavior: keep the raw service type
            stored = self.repo.get_service(str(service_type or "").strip().upper())
            if stored and not proc.is_active(stored):
                raise InvalidTransition(f"{stored.get('name') or stored['service_id']} is not available at the moment")
            svc = {"service_id": v.text(service_type, "service_type", max_len=64)}
        elif svc.get("service_type") == "RENEWAL":
            raise ValidationError("This is a renewal process. Request it from the document you want to renew")
        elif svc.get("service_type") == "NEW_ISSUANCE" and \
                (svc.get("eligibility_rules") or {}).get("one_valid_document_per_type") and actor.is_registered:
            held = [d for d in self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="DOCUMENT#", limit=100)
                    if d.get("document_type") == svc.get("document_type")
                    and self.display_status(d) in ("VALID", "EXPIRING_SOON", "UNDER_RENEWAL")]
            if held:
                raise InvalidTransition("You already hold a valid document of this type. Renew it instead")
        app, index = self._application_items(actor, cid, svc, form, "SUBMITTED", extra=extra)
        audit = self._audit(actor, "CREATE", "APPLICATION", app["application_id"],
                            {"status": "SUBMITTED", "submitted_by": actor.actor_id, **channel})
        if actor.is_registered:
            txn = self.repo.txn().put(app, table=self.repo.applications_name, key_attr="application_id")
            txn.put(index).put(audit)
            txn.put(self._notification(f"CITIZEN#{cid}", "APPLICATION_SUBMITTED",
                                       self._submitted_text(app["application_id"], svc.get("name") or svc["service_id"],
                                                            channel), app["application_id"],
                                       params={"application_id": app["application_id"],
                                               "service": svc.get("name_ar") or svc.get("name") or svc["service_id"]}))
            txn.commit("Could not save the application. Try again")
            self._auto_assign_on_submit(app["application_id"])
            self._link_visit(actor, cid, app["application_id"], channel.get("ticket_id"))
        else:
            self.repo.put_application(app)
            self.repo.put_best_effort([index, audit])
        return {"application_id": app["application_id"], "service_id": svc["service_id"],
                "timeline_days": to_jsonable(svc.get("timeline_days")), "status": "SUBMITTED",
                "payment_status": "NOT_DUE", "application_type": app["application_type"], **channel}

    def check_status(self, actor: Actor, application_id) -> dict:
        app = self.repo.get_application(str(application_id or "").strip())
        if not app:
            return {"error": "not found"}
        if actor.is_registered:
            self._require_application(actor, app)
        elif not config.legacy_open_access():
            raise Forbidden("Sign in with a registered account to check applications")
        return to_jsonable(app)

    def _require_application(self, actor: Actor, app: dict) -> None:
        """Owner citizen, administrator, or a staff agent with the application assigned or in their department."""
        auth.require_active(actor)
        if actor.role == STAFF_AGENT:
            if not self._staff_can_see_application(actor, app):
                raise Forbidden("This application is not in your department or assigned to you")
            return
        self._require_citizen(actor, app.get("citizen_id"))

    def list_applications(self, actor: Actor, citizen_id=None, status=None, limit=None, application_type=None,
                          department=None) -> dict:
        auth.require_active(actor)
        n = v.positive_int(limit, "limit", default=50, maximum=100)
        wanted = v.choice(application_type, "application_type", APP_TYPES, required=False)
        dept = v.text(department, "department", max_len=100, required=False)

        def keep(a):
            return ((not wanted or app_type(a) == wanted) and
                    (not dept or str(a.get("department") or "").casefold() == dept.casefold()))
        if status:
            auth.require_role(actor, ADMIN, STAFF_AGENT)
            st = v.choice(status, "status", APP_STATUSES)
            items = [a for a in self._scoped_applications(actor, st) if keep(a)]
            return {"status": st, "applications": to_jsonable(items[:n])}
        cid = self._citizen_for(actor, citizen_id)
        items = self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="APPLICATION#", newest_first=True, limit=n)
        if actor.role == STAFF_AGENT:
            items = [a for a in items if self._staff_can_see_application(actor, a)]
        return {"citizen_id": cid, "applications": to_jsonable([a for a in items if keep(a)])}

    def _has_paid_payment(self, application_id: str) -> bool:
        payments = self.repo.query(f"APPLICATION#{application_id}", index="gsi1", sk_prefix="PAYMENT#", limit=100)
        return any(p.get("status") == "PAID" for p in payments)

    def update_application_status(self, actor: Actor, application_id, new_status, note=None,
                                  expected_version=None, issued_document=None) -> dict:
        auth.require_active(actor)
        aid = v.code(application_id, "application_id")
        new = v.choice(new_status, "new_status", APP_STATUSES)
        app = self.repo.get_application(aid)
        if not app:
            raise NotFound(f"Application {aid} was not found")
        current, version = app.get("status", "SUBMITTED"), int(app.get("version", 0))
        if expected_version is not None and int(expected_version) != version:
            raise Conflict(f"The application is at version {version}, not {expected_version}. Reload and retry")
        self._require_not_held(app)
        if new in ("COMPLETED", "ISSUED"):
            raise InvalidTransition("An application is completed by registering the issued document "
                                    "(register_issued_document), not by a status change")
        _check_transition(APP_TRANSITIONS, current, new, "The application")
        # Role rules (design §5, §17).
        if actor.role == CITIZEN:
            self._require_application(actor, app)
            if (current, new) not in CITIZEN_EDGES:
                raise Forbidden(f"Citizens cannot move an application to {new}")
        else:
            self._require_application(actor, app)
            if (current, new) not in CITIZEN_EDGES:
                # Official decisions (review, approve, reject, correction, issue): people in the portal only.
                auth.require_human_staff(actor)
                if actor.role == STAFF_AGENT and app.get("assignee") != actor.actor_id:
                    raise Forbidden("This application is not assigned to you")
        fee = service_fee(app) if "fee" in app else service_fee(self.repo.get_service(app.get("service_id", "")) or {})
        if new == "ISSUED" and fee > 0 and not self._has_paid_payment(aid):
            raise InvalidTransition(f"A PAID payment of {fee} is required before issuing")
        note = v.text(note, "note", max_len=500, required=False)
        if new == "ADDITIONAL_INFO_REQUIRED" and not proc.stage_enabled(app, "CORRECTION"):
            raise InvalidTransition("Correction requests are not part of this process. Approve or reject it")
        approval = proc.approval_requirements(app)
        if new == "APPROVED" and approval.get("approver_role") == ADMIN and actor.role != ADMIN:
            raise Forbidden("This process must be approved by an administrator")
        if new == "APPROVED" and approval.get("approval_note_required") and not note:
            raise ValidationError("This process requires an approval note")
        if new in REASON_REQUIRED and actor.role != CITIZEN and (not note or len(note) < 5):
            raise ValidationError("A reason of at least 5 characters is required to reject or request a correction")
        ts = now_iso()
        entry = {"status": new, "at": ts, "by": actor.actor_id, "by_role": actor.role,
                 **({"note": note} if note else {})}
        decision = {"status": new, "reason": note, "by": actor.actor_id, "by_role": actor.role, "at": ts} \
            if new in DECISION_STATUSES else None
        # Payment becomes DUE when an application with a fee is approved (NOT_DUE until then).
        payment_status = "PENDING" if new == "APPROVED" and fee > 0 and app.get("payment_status") != "PAID" else None
        pay_set = ", payment_status = :ps" if payment_status else ""
        pay_val = {":ps": payment_status} if payment_status else {}
        txn = self.repo.txn()
        if decision:  # the latest official decision, shown to the citizen and in the portal
            pay_set += ", last_decision = :dec"
            pay_val[":dec"] = {k: val for k, val in decision.items() if val is not None}
        txn.update({"application_id": aid},
                   "SET #s = :new, updated_at = :now, version = :next, "
                   "status_history = list_append(if_not_exists(status_history, :empty), :entry)" + pay_set,
                   {":new": new, ":now": ts, ":next": version + 1, ":empty": [], ":entry": [entry],
                    ":cur": current, ":v": version, **pay_val},
                   names={"#s": "status"}, table=self.repo.applications_name,
                   condition="#s = :cur AND (attribute_not_exists(version) OR version = :v)")
        txn.update(key("APPLICATION", aid),
                   "SET #s = :new, updated_at = :now, gsi2pk = :g2, gsi2sk = :now, application_id = :aid, "
                   "citizen_id = :cid, service_id = :sid, entity_type = if_not_exists(entity_type, :et), "
                   "created_at = if_not_exists(created_at, :now), gsi1pk = :g1, "
                   "gsi1sk = if_not_exists(gsi1sk, :g1s)" + pay_set,
                   {":new": new, ":now": ts, ":g2": f"APPLICATION#STATUS#{new}", ":aid": aid,
                    ":cid": app.get("citizen_id", "UNKNOWN"), ":sid": app.get("service_id", "UNKNOWN"),
                    ":et": "APPLICATION_INDEX", ":g1": f"CITIZEN#{app.get('citizen_id', 'UNKNOWN')}",
                    ":g1s": f"APPLICATION#{app.get('created_at', ts)}", **pay_val},
                   names={"#s": "status"})
        result = {"application_id": aid, "previous_status": current, "status": new, "version": version + 1}
        if payment_status:
            result["payment_status"] = payment_status
        if app.get("renewal_id"):
            result.update(self._close_renewal(txn, actor, app, new, issued_document))
        # Keep the assignee's task in step with the application.
        task_status = {"UNDER_REVIEW": "IN_PROGRESS", "ISSUED": "DONE", "REJECTED": "DONE", "CANCELLED": "DONE"}.get(new)
        if task_status:
            for task in self.repo.query(f"APPLICATION#{aid}", index="gsi1", sk_prefix="TASK#", limit=100):
                if task.get("status") in ("OPEN", "IN_PROGRESS") and task["status"] != task_status:
                    txn.update(key("TASK", task["task_id"]),
                               "SET #s = :s, updated_at = :now, gsi2pk = :g2, gsi3sk = :g3",
                               {":s": task_status, ":now": ts, ":g2": f"TASK#STATUS#{task_status}",
                                ":g3": f"TASK#{task_status}#{task['created_at']}"}, names={"#s": "status"})
        self_submitted = bool(app.get("assisted")) and app.get("submitted_by") == actor.actor_id
        txn.put(self._audit(actor, "DECISION" if decision else "STATUS_CHANGE", "APPLICATION", aid,
                            {"status": {"from": current, "to": new}, **({"reason": note} if note else {}),
                             **({"decided_by_submitter": True} if self_submitted and decision else {}),
                             **({"payment_status": payment_status} if payment_status else {}),
                             "channel": actor.channel}))
        if app.get("citizen_id"):
            event = {"UNDER_REVIEW": "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED": "CORRECTION",
                     "APPROVED": "APPROVED_PAYMENT_DUE" if payment_status == "PENDING" else "APPROVED",
                     "REJECTED": "REJECTED", "CANCELLED": "CANCELLED"}.get(new)
            currency = app.get("currency") or ""
            txn.put(self._notification(f"CITIZEN#{app['citizen_id']}", "APPLICATION_STATUS",
                                       self._status_message(aid, app, new, note, payment_status, fee), aid,
                                       event=event, params={"application_id": aid, "note": note,
                                                            "service": app.get("service_name") or app.get("service_id"),
                                                            "fee": f"{currency} {fee}".strip()}))
        txn.commit("The application was changed by someone else. Reload and retry")
        return result

    @staticmethod
    def _status_message(aid, app, new, note, payment_status, fee) -> str:
        service = app.get("service_name") or app.get("service_id") or "your request"
        text = {
            "UNDER_REVIEW": f"Application {aid} ({service}) is now under review.",
            "ADDITIONAL_INFO_REQUIRED": f"Application {aid} ({service}) needs a correction: {note}",
            "APPROVED": f"Application {aid} ({service}) was approved.",
            "REJECTED": f"Application {aid} ({service}) was rejected. Reason: {note}",
            "COMPLETED": f"Application {aid} ({service}) is complete. Your renewed document is available in My Documents.",
            "CANCELLED": f"Application {aid} ({service}) was cancelled.",
        }.get(new, f"Application {aid} ({service}) is now {new}.")
        if payment_status == "PENDING":
            currency = app.get("currency") or ""
            text += f" Payment of {currency + ' ' if currency else ''}{fee} is now due."
        return text

    # ---- renewals -------------------------------------------------------------------------
    EDITABLE_RENEWAL_FIELDS = ("contact_phone", "preferred_language", "notes")
    _NOT_A_DOCUMENT = re.compile(r"photo|picture|image|form|letter|certificate|proof|receipt|bill|contract|صورة",
                                 re.IGNORECASE)

    def _renewal_context(self, actor: Actor, document_id, service_type=None):
        """The document (owner-checked), its renewal service from the catalog (or None) and its plan entry."""
        auth.require_active(actor)
        doc = self._require("DOCUMENT", document_id, "document")
        self._require_citizen(actor, doc["citizen_id"])
        if service_type:
            svc = self._require_service(service_type)
        else:
            svc = self._renewal_service(doc["document_type"], self.repo.scan_services())
        return doc, svc, self._plan_entry(doc, svc)

    def _open_renewal(self, doc: dict):
        lock = self.repo.get_key(unique_key("OPEN_RENEWAL", doc["document_id"]))
        if not lock:
            return None
        renewal = self.repo.get("RENEWAL", lock["renewal_id"]) or {}
        return {"renewal_id": lock["renewal_id"], "application_id": renewal.get("application_id")}

    def _requirement_type(self, requirement: str):
        """Document type a requirement refers to, e.g. 'Current civil ID' -> NATIONAL_ID; photos and forms -> None."""
        if self._NOT_A_DOCUMENT.search(requirement):
            return None
        return files.detect_type(requirement)

    def _supporting_requirements(self, doc: dict | None, svc: dict | None, citizen_id: str | None = None) -> list:
        """The service's required documents, each marked as already on file or still missing.
        doc is the document being renewed (None for a new issuance)."""
        cid = doc["citizen_id"] if doc else citizen_id
        required = (svc or {}).get("required_documents") or []
        required = list(required) if isinstance(required, (list, tuple, set)) else [required]
        on_file = [d for d in self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="DOCUMENT#", limit=100)
                   if self.display_status(d) != "INVALID"]
        result = []
        for i, requirement in enumerate(str(r) for r in required):
            rtype = self._requirement_type(requirement)
            match = doc if doc and rtype == doc["document_type"] else next(
                (d for d in on_file if rtype and d.get("document_type") == rtype), None)
            result.append({"index": i, "requirement": requirement, "document_type": rtype, "satisfied_by": {
                "source": "DOCUMENT", "document_id": match["document_id"],
                "label": f"{self._type_label(match['document_type'])} {self.mask_number(match['document_number'])}",
            } if match else None})
        return result

    def _prefilled(self, doc: dict) -> dict:
        """Application fields taken from the verified citizen profile and the document record."""
        citizen = self.repo.get("CITIZEN", doc["citizen_id"]) or {}
        values = {"full_name": citizen.get("full_name"), "citizen_id": doc["citizen_id"],
                  "national_id": citizen.get("national_id"), "date_of_birth": citizen.get("date_of_birth"),
                  "email": citizen.get("email"), "document_id": doc["document_id"],
                  "document_type": doc.get("document_type"), "document_number": doc.get("document_number"),
                  "document_expiry_date": doc.get("expiry_date"), "issuing_authority": doc.get("issuing_authority")}
        return {k: val for k, val in values.items() if val}

    def _renewal_form(self, doc: dict, form_data, strict: bool) -> dict:
        data = form_data or {}
        if not isinstance(data, dict):
            raise ValidationError("form_data must be an object")
        if strict:
            unknown = sorted(set(data) - set(self.EDITABLE_RENEWAL_FIELDS))
            if unknown:
                raise ValidationError(f"These fields come from your verified records and cannot be changed here: "
                                      f"{', '.join(unknown)}")
            editable = {"contact_phone": v.phone(data.get("contact_phone"), "contact_phone"),
                        "preferred_language": v.language(data.get("preferred_language")),
                        "notes": v.text(data.get("notes"), "notes", max_len=500, required=False)}
        else:
            editable = v.form_data(data)
        # Verified values always win over anything sent with the request.
        return {**{k: val for k, val in editable.items() if val not in (None, "")}, **self._prefilled(doc)}

    def prepare_renewal(self, actor: Actor, document_id) -> dict:
        """Everything the citizen reviews before submitting: service, fee, time, requirements, prefilled form."""
        doc, svc, entry = self._renewal_context(actor, document_id)
        citizen = self.repo.get("CITIZEN", doc["citizen_id"]) or {}
        open_app = self._open_renewal(doc)
        service = None
        if svc:
            requirements = svc.get("requirements") or []
            service = {**self._renewal_info(svc), "department": svc.get("department"),
                       "name_ar": svc.get("name_ar"), "description": svc.get("description"),
                       "validity_months": svc.get("validity_months"), "process_version": svc.get("process_version"),
                       "service_type": svc.get("service_type"),
                       "requirements": list(requirements) if isinstance(requirements, (list, tuple, set))
                       else [str(requirements)]}
        supporting = self._supporting_requirements(doc, svc)
        return to_jsonable({
            "document": {"document_id": doc["document_id"], "document_type": doc.get("document_type"),
                         "document_type_label": entry["document_type_label"],
                         "document_number": doc.get("document_number"), "masked_number": entry["masked_number"],
                         "expiry_date": doc.get("expiry_date"), "days_remaining": entry["days_remaining"],
                         "status": entry["status"], "issuing_authority": doc.get("issuing_authority")},
            "eligibility": {k: entry[k] for k in ("eligible", "eligibility_reason", "eligibility_basis",
                                                  "eligibility_note")},
            "open_application": open_app, "service": service, "supporting_documents": supporting,
            "missing_supporting_documents": [s["index"] for s in supporting if not s["satisfied_by"]],
            "form": {"prefilled": self._prefilled(doc),
                     "editable": {"contact_phone": citizen.get("phone", ""),
                                  "preferred_language": citizen.get("preferred_language", "en"), "notes": ""}},
            "citizen_status": citizen.get("status", "ACTIVE"),
            "can_submit": bool(svc) and entry["eligible"] and not open_app and citizen.get("status", "ACTIVE") == "ACTIVE",
            "demonstration_data": bool(service and service["demonstration"]),
        })

    def _attachments(self, actor: Actor, requirements: list, attachments, citizen_id: str) -> tuple:
        """Verified supporting uploads for the requirements not on file. Every requirement must be met."""
        if attachments is not None and (not isinstance(attachments, list) or len(attachments) > 20):
            raise ValidationError("attachments must be a list of at most 20 items")
        uploads = {}
        for item in attachments or []:
            if not isinstance(item, dict):
                raise ValidationError("Each attachment needs requirement_index and upload_id")
            try:
                index = int(item.get("requirement_index"))
            except (TypeError, ValueError):
                raise ValidationError("requirement_index must be a whole number") from None
            if not 0 <= index < len(requirements):
                raise ValidationError(f"requirement_index {index} is not a requirement of this service")
            upload = self._require_upload(actor, item.get("upload_id"))
            if upload.get("purpose") != "SUPPORTING" or upload["status"] != "VERIFIED":
                raise ValidationError(f"Upload {upload['upload_id']} is not a verified supporting document")
            if upload["citizen_id"] != citizen_id:
                raise Forbidden("Supporting documents must belong to the same citizen")
            uploads[index] = upload
        missing = [r["requirement"] for r in requirements if not r["satisfied_by"] and r["index"] not in uploads]
        if missing:
            raise ValidationError("Upload the missing supporting documents: " + ", ".join(missing))
        attached = []
        for r in requirements:
            if r["index"] in uploads:
                u = uploads[r["index"]]
                attached.append({"requirement": r["requirement"], "source": "UPLOAD", "upload_id": u["upload_id"],
                                 "file_name": u["file_name"], "s3_key": u["document_key"]})
            else:
                attached.append({"requirement": r["requirement"], **r["satisfied_by"]})
        return uploads, attached

    def _submit_renewal(self, actor: Actor, doc: dict, svc: dict | None, entry: dict, form: dict, attachments) -> dict:
        self._require_active_citizen(doc["citizen_id"])
        channel = self._submission_context(actor, doc["citizen_id"], True)  # confirmation checked by the caller
        open_app = self._open_renewal(doc)
        if open_app:
            raise Conflict(f"A renewal request is already open for this document "
                           f"(application {open_app['application_id']})")
        if doc["status"] not in RENEWABLE_DOC_STATUSES:
            raise InvalidTransition(f"A document with status {doc['status']} cannot be renewed")
        if not svc:
            raise ValidationError(f"There is no renewal service for {entry['document_type_label']} yet. "
                                  "Ask an administrator to add one")
        # The same eligibility the planner shows (service rule if configured, otherwise the planner default).
        if not entry["eligible"]:
            raise InvalidTransition(f"This document is not eligible for renewal yet: {entry['eligibility_note']}")
        requirements = self._supporting_requirements(doc, svc)
        uploads, attached = self._attachments(actor, requirements, attachments, doc["citizen_id"])
        rid = new_id("RENEWAL")
        app, index = self._application_items(actor, doc["citizen_id"], svc, form, "SUBMITTED", renewal_id=rid, extra={
            "application_type": "RENEWAL", "document_id": doc["document_id"], "attachments": attached,
            "confirmed_by_citizen": not actor.is_staff, "confirmed_at": now_iso(), **channel})
        renewal = self._base("RENEWAL", rid, renewal_id=rid, citizen_id=doc["citizen_id"],
                             document_id=doc["document_id"], service_id=svc["service_id"],
                             application_id=app["application_id"], status="IN_PROGRESS",
                             previous_document_status=doc["status"])
        renewal.update(gsi1pk=f"CITIZEN#{doc['citizen_id']}", gsi1sk=f"RENEWAL#{renewal['created_at']}",
                       gsi2pk="RENEWAL#STATUS#IN_PROGRESS", gsi2sk=renewal["created_at"])
        txn = self.repo.txn()
        txn.put({**unique_key("OPEN_RENEWAL", doc["document_id"]), "renewal_id": rid})
        txn.put(renewal).put(index)
        txn.put(app, table=self.repo.applications_name, key_attr="application_id")
        txn.update(key("DOCUMENT", doc["document_id"]),
                   "SET #s = :s, previous_status = :prev, updated_at = :now, version = version + :one",
                   {":s": "RENEWAL_IN_PROGRESS", ":prev": doc["status"], ":now": now_iso(), ":one": 1,
                    ":v": doc["version"]}, names={"#s": "status"}, condition="version = :v")
        txn.put(self._audit(actor, "CREATE", "RENEWAL", rid, {"document_id": doc["document_id"],
                                                              "application_id": app["application_id"]}))
        txn.put(self._audit(actor, "CREATE", "APPLICATION", app["application_id"],
                            {"status": "SUBMITTED", "application_type": "RENEWAL", "submitted_by": actor.actor_id,
                             **channel}))
        message = f"Renewal of {doc['document_type']} started. Application {app['application_id']}."
        if channel.get("assisted"):
            message = self._submitted_text(app["application_id"], svc.get("name") or svc["service_id"], channel)
        txn.put(self._notification(f"CITIZEN#{doc['citizen_id']}", "RENEWAL_STARTED", message, app["application_id"],
                                   params={"application_id": app["application_id"],
                                           "service": svc.get("name_ar") or svc.get("name") or svc["service_id"]}))
        for upload in uploads.values():
            txn.update(key("UPLOAD", upload["upload_id"]), "SET #s = :s, application_id = :a, updated_at = :now",
                       {":s": "ATTACHED", ":a": app["application_id"], ":now": now_iso(), ":v": "VERIFIED"},
                       names={"#s": "status"}, condition="#s = :v")
        txn.commit("A renewal is already open for this document, or the document changed. Reload and retry")
        self._auto_assign_on_submit(app["application_id"])
        self._link_visit(actor, doc["citizen_id"], app["application_id"], channel.get("ticket_id"))
        return to_jsonable({
            "renewal_id": rid, "application_id": app["application_id"], "service_id": svc["service_id"],
            "service_name": svc.get("name"), "department": svc.get("department"), "document_id": doc["document_id"],
            "application_type": "RENEWAL", "fee": app["fee"], "currency": app.get("currency"),
            "fee_demonstration": app.get("fee_demonstration"), "timeline_days": svc.get("timeline_days"),
            "submitted_date": app["submitted_date"], "status": "SUBMITTED", "payment_status": "NOT_DUE",
            "attachments": [{k: a[k] for k in a if k != "s3_key"} for a in attached], **channel})

    def start_renewal(self, actor: Actor, document_id, service_type=None, form_data=None) -> dict:
        """Earlier one-step tool (used by the agent after the citizen confirms). Same checks as the portal."""
        doc, svc, entry = self._renewal_context(actor, document_id, service_type)
        return self._submit_renewal(actor, doc, svc, entry, self._renewal_form(doc, form_data, strict=False), None)

    def _close_renewal(self, txn, actor: Actor, app: dict, new_status: str, issued_document) -> dict:
        """A rejected or cancelled renewal: close it and give the document back its previous status."""
        if new_status not in ("REJECTED", "CANCELLED"):
            return {}
        renewal = self.repo.get("RENEWAL", app["renewal_id"])
        if not renewal or renewal["status"] != "IN_PROGRESS":
            return {}
        ts = now_iso()
        doc_key = key("DOCUMENT", renewal["document_id"])
        outcome = {"renewal_id": renewal["renewal_id"]}
        txn.update(doc_key, "SET #s = :s, updated_at = :now",
                   {":s": renewal.get("previous_document_status", "ACTIVE"), ":now": ts}, names={"#s": "status"})
        final = new_status
        txn.update(key("RENEWAL", renewal["renewal_id"]),
                   "SET #s = :s, updated_at = :now, gsi2pk = :g2, closed_at = :now"
                   + (", new_document_id = :nd" if "new_document_id" in outcome else ""),
                   {":s": final, ":now": ts, ":g2": f"RENEWAL#STATUS#{final}", ":open": "IN_PROGRESS",
                    **({":nd": outcome["new_document_id"]} if "new_document_id" in outcome else {})},
                   names={"#s": "status"}, condition="#s = :open")
        txn.delete(unique_key("OPEN_RENEWAL", renewal["document_id"]))
        txn.put(self._audit(actor, "STATUS_CHANGE", "RENEWAL", renewal["renewal_id"],
                            {"status": {"from": "IN_PROGRESS", "to": final}}))
        outcome["renewal_status"] = final
        return outcome

    # ---- issuance: register the newly issued document ---------------------------------------------
    def _issuable(self, actor: Actor, application_id) -> dict:
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound(f"Application {application_id} was not found")
        self._require_application(actor, app)
        return app

    def _issue_fields(self, app: dict, document_type, document_number, issue_date, expiry_date, issuing_authority):
        """Validated fields for the new document. The type of a renewal is the type of the document renewed."""
        old = self._renewed_document(app)
        expected = None if old or app_type(app) != "NEW_ISSUANCE" else (app.get("process_snapshot") or {}).get(
            "document_type") or app.get("document_type")
        dtype = old["document_type"] if old else v.choice(document_type or expected, "document_type",
                                                          config.document_type_codes())
        if expected and dtype != expected:
            raise ValidationError(f"This application issues a {self._type_label(expected)}, not {self._type_label(dtype)}")
        expiry = v.iso_date(expiry_date, "expiry_date")
        if expiry <= today().isoformat():
            raise ValidationError("expiry_date must be in the future for a newly issued document")
        return old, {"document_type": dtype, "document_number": v.code(document_number, "document_number"),
                     "issue_date": v.iso_date(issue_date, "issue_date"), "expiry_date": expiry,
                     "issuing_authority": v.text(issuing_authority, "issuing_authority", max_len=120)}

    def _renewed_document(self, app: dict):
        renewal = self.repo.get("RENEWAL", app["renewal_id"]) if app.get("renewal_id") else None
        doc_id = (renewal or {}).get("document_id") or app.get("document_id")
        return self.repo.get("DOCUMENT", doc_id) if doc_id else None

    def _verified_upload(self, actor: Actor, upload_id, purpose: str, citizen_id: str) -> dict:
        upload = self._require_upload(actor, upload_id)
        if upload.get("purpose") != purpose or upload["status"] != "VERIFIED":
            raise ValidationError(f"Upload {upload['upload_id']} is not a verified {purpose.lower()} document file")
        if upload["citizen_id"] != citizen_id:
            raise Forbidden("The document file must belong to the application's citizen")
        return upload

    def register_issued_document(self, actor: Actor, application_id, upload_id, document_number, issue_date,
                                 expiry_date, issuing_authority, document_type=None) -> dict:
        """Staff in the portal: after approval (and payment, when there is a fee) register the newly issued
        document. The document, its file, the superseded old document, the renewal and the COMPLETED
        application status are written in one transaction, so the application is completed only if the
        document was registered."""
        auth.require_human_staff(actor)
        app = self._issuable(actor, application_id)
        if actor.role == STAFF_AGENT and app.get("assignee") != actor.actor_id:
            raise Forbidden("This application is not assigned to you")
        if app.get("status") != "APPROVED":
            raise InvalidTransition("The document can be registered only for an APPROVED application")
        fee = service_fee(app) if "fee" in app else Decimal("0")
        if fee > 0 and app.get("payment_status") != "PAID":
            raise InvalidTransition("The fee has not been paid yet")
        old, fields = self._issue_fields(app, document_type, document_number, issue_date, expiry_date,
                                         issuing_authority)
        upload = self._verified_upload(actor, upload_id, "ISSUED", app["citizen_id"])
        return self._register(actor, app, old, upload, fields, source="ISSUED_BY_STAFF", method="ISSUED_IN_CENTRE")

    def submit_external_document(self, actor: Actor, application_id, upload_id, document_number, issue_date,
                                 expiry_date, issuing_authority) -> dict:
        """Citizen: the renewed document was issued elsewhere. It is held for staff verification and does
        not replace the existing document until a staff member verifies it."""
        auth.require_active(actor)
        app = self._issuable(actor, application_id)
        if actor.role != CITIZEN:
            raise Forbidden("Only the citizen can submit an externally issued document")
        if app.get("application_type") != "RENEWAL" or app.get("status") not in OPEN_STATUSES:
            raise InvalidTransition("An externally issued document can be submitted only for an open renewal request")
        if not proc.stage_enabled(app, "EXTERNAL_ISSUANCE"):
            raise InvalidTransition("This process does not accept documents issued elsewhere")
        if (app.get("external_issuance") or {}).get("status") == "PENDING_VERIFICATION":
            raise Conflict("A document is already waiting for staff verification")
        _, fields = self._issue_fields(app, None, document_number, issue_date, expiry_date, issuing_authority)
        upload = self._verified_upload(actor, upload_id, "EXTERNAL", app["citizen_id"])
        ts = now_iso()
        claim = {**fields, "upload_id": upload["upload_id"], "file_name": upload["file_name"],
                 "status": "PENDING_VERIFICATION", "submitted_at": ts, "submitted_by": actor.actor_id}
        txn = self.repo.txn()
        txn.update({"application_id": app["application_id"]}, "SET external_issuance = :c, updated_at = :now",
                   {":c": claim, ":now": ts}, table=self.repo.applications_name,
                   condition="attribute_exists(application_id)")
        txn.update(key("APPLICATION", app["application_id"]), "SET external_issuance_status = :s, updated_at = :now",
                   {":s": "PENDING_VERIFICATION", ":now": ts})
        txn.put(self._audit(actor, "SUBMIT_EXTERNAL", "APPLICATION", app["application_id"],
                            {"upload_id": upload["upload_id"], "document_type": fields["document_type"]}))
        for recipient in ([f"USER#{app['assignee']}"] if app.get("assignee") else []):
            txn.put(self._notification(recipient, "EXTERNAL_DOCUMENT", f"Application {app['application_id']}: "
                                       "the citizen submitted an externally issued document for verification.",
                                       app["application_id"]))
        txn.commit("The application changed. Reload and retry")
        return {"application_id": app["application_id"], "external_issuance": to_jsonable(claim)}

    def verify_external_document(self, actor: Actor, application_id, approve, reason=None) -> dict:
        """Staff in the portal: accept the citizen's externally issued document (it then replaces the old
        one and completes the request) or reject it with a reason."""
        auth.require_human_staff(actor)
        app = self._issuable(actor, application_id)
        if actor.role == STAFF_AGENT and app.get("assignee") != actor.actor_id:
            raise Forbidden("This application is not assigned to you")
        claim = app.get("external_issuance") or {}
        if claim.get("status") != "PENDING_VERIFICATION":
            raise InvalidTransition("No externally issued document is waiting for verification")
        if app.get("status") not in OPEN_STATUSES:
            raise InvalidTransition(f"A {app.get('status')} application cannot be completed")
        reason = v.text(reason, "reason", max_len=500, required=False)
        accepted = str(approve).lower() in ("true", "1", "yes")
        if not accepted:
            if not reason or len(reason) < 5:
                raise ValidationError("A reason of at least 5 characters is required to reject the document")
            ts = now_iso()
            txn = self.repo.txn()
            txn.update({"application_id": app["application_id"]},
                       "SET external_issuance.#s = :s, external_issuance.rejection_reason = :r, "
                       "external_issuance.verified_by = :by, updated_at = :now",
                       {":s": "REJECTED", ":r": reason, ":by": actor.actor_id, ":now": ts}, names={"#s": "status"},
                       table=self.repo.applications_name)
            txn.update(key("APPLICATION", app["application_id"]), "SET external_issuance_status = :s",
                       {":s": "REJECTED"})
            txn.put(self._audit(actor, "VERIFY_EXTERNAL", "APPLICATION", app["application_id"],
                                {"accepted": False, "reason": reason}))
            txn.put(self._notification(f"CITIZEN#{app['citizen_id']}", "EXTERNAL_DOCUMENT_REJECTED",
                                       f"The document you submitted for application {app['application_id']} was not "
                                       f"accepted. Reason: {reason}", app["application_id"]))
            txn.commit("The application changed. Reload and retry")
            return {"application_id": app["application_id"], "external_issuance_status": "REJECTED"}
        upload = self._verified_upload(actor, claim["upload_id"], "EXTERNAL", app["citizen_id"])
        old = self._renewed_document(app)
        fields = {k: claim[k] for k in ("document_type", "document_number", "issue_date", "expiry_date",
                                        "issuing_authority")}
        return self._register(actor, app, old, upload, fields, source="EXTERNAL_VERIFIED", method="EXTERNAL",
                              note=reason)

    def _register(self, actor: Actor, app: dict, old: dict | None, upload: dict, fields: dict, source: str,
                  method: str, note=None) -> dict:
        aid, cid, ts = app["application_id"], app["citizen_id"], now_iso()
        months = (app.get("process_snapshot") or {}).get("validity_months")
        if months:
            issued = date.fromisoformat(fields["issue_date"])
            limit = issued + timedelta(days=int(months) * 31)
            if date.fromisoformat(fields["expiry_date"]) > limit:
                raise ValidationError(f"The expiry date is beyond this process's validity period of {months} months")
        doc = self._document_item(cid, fields["document_type"], fields["document_number"], fields["issue_date"],
                                  fields["expiry_date"], upload["document_key"], actor.actor_id)
        doc.update(status="VALID", issuing_authority=fields["issuing_authority"], file_name=upload["file_name"],
                   content_type=upload["content_type"], size_bytes=upload["size_bytes"], sha256=upload["sha256"],
                   upload_id=upload["upload_id"], source=source, application_id=aid,
                   renewal_id=app.get("renewal_id"), previous_document_id=(old or {}).get("document_id"),
                   registered_by=actor.actor_id, registered_at=ts,
                   demonstration_record=config.service_data_is_demo())
        doc = {k: val for k, val in doc.items() if val is not None}
        self._check_number_free(doc)
        if self.repo.get_key(unique_key("DOC_FILE", f"{cid}#{upload['sha256']}")):
            raise Conflict("This file is already registered as a document")
        version = int(app.get("version", 0))
        entry = {"status": "COMPLETED", "at": ts, "by": actor.actor_id, "by_role": actor.role,
                 "note": note or f"Document {doc['document_id']} registered"}
        txn = self.repo.txn()
        txn.put(doc).put(self._number_lock(doc))
        txn.put({**unique_key("DOC_FILE", f"{cid}#{upload['sha256']}"), "document_id": doc["document_id"]})
        txn.update(key("UPLOAD", upload["upload_id"]), "SET #s = :s, document_id = :d, application_id = :a, "
                   "updated_at = :now", {":s": "REGISTERED", ":d": doc["document_id"], ":a": aid, ":now": ts,
                                         ":v": "VERIFIED"}, names={"#s": "status"}, condition="#s = :v")
        if old and old.get("status") not in SUPERSEDED_STATUSES:
            txn.update(key("DOCUMENT", old["document_id"]),
                       "SET #s = :s, superseded_by = :nd, superseded_at = :now, updated_at = :now",
                       {":s": "SUPERSEDED", ":nd": doc["document_id"], ":now": ts}, names={"#s": "status"})
        renewal = self.repo.get("RENEWAL", app["renewal_id"]) if app.get("renewal_id") else None
        if renewal and renewal.get("status") == "IN_PROGRESS":
            txn.update(key("RENEWAL", renewal["renewal_id"]),
                       "SET #s = :s, new_document_id = :nd, closed_at = :now, updated_at = :now, gsi2pk = :g2",
                       {":s": "COMPLETED", ":nd": doc["document_id"], ":now": ts, ":g2": "RENEWAL#STATUS#COMPLETED",
                        ":open": "IN_PROGRESS"}, names={"#s": "status"}, condition="#s = :open")
            txn.delete(unique_key("OPEN_RENEWAL", renewal["document_id"]))
        decision = {"status": "COMPLETED", "by": actor.actor_id, "by_role": actor.role, "at": ts}
        extra = ", external_issuance.#s = :xs, external_issuance.verified_by = :by" if method == "EXTERNAL" else ""
        txn.update({"application_id": aid},
                   "SET #s = :new, updated_at = :now, version = :next, completed_at = :now, issued_document_id = :d, "
                   "completion_method = :m, last_decision = :dec, "
                   "status_history = list_append(if_not_exists(status_history, :empty), :entry)" + extra,
                   {":new": "COMPLETED", ":now": ts, ":next": version + 1, ":d": doc["document_id"], ":m": method,
                    ":dec": decision, ":empty": [], ":entry": [entry], ":cur": app.get("status"), ":v": version,
                    **({":xs": "VERIFIED", ":by": actor.actor_id} if method == "EXTERNAL" else {})},
                   names={"#s": "status"}, table=self.repo.applications_name,
                   condition="#s = :cur AND (attribute_not_exists(version) OR version = :v)")
        txn.update(key("APPLICATION", aid),
                   "SET #s = :new, updated_at = :now, gsi2pk = :g2, gsi2sk = :now, issued_document_id = :d"
                   + (", external_issuance_status = :xs" if method == "EXTERNAL" else ""),
                   {":new": "COMPLETED", ":now": ts, ":g2": "APPLICATION#STATUS#COMPLETED", ":d": doc["document_id"],
                    **({":xs": "VERIFIED"} if method == "EXTERNAL" else {})}, names={"#s": "status"})
        for task in self.repo.query(f"APPLICATION#{aid}", index="gsi1", sk_prefix="TASK#", limit=100):
            if task.get("status") in ("OPEN", "IN_PROGRESS"):
                txn.update(key("TASK", task["task_id"]), "SET #s = :s, updated_at = :now, gsi2pk = :g2, gsi3sk = :g3",
                           {":s": "DONE", ":now": ts, ":g2": "TASK#STATUS#DONE",
                            ":g3": f"TASK#DONE#{task['created_at']}"}, names={"#s": "status"})
        txn.put(self._audit(actor, "CREATE", "DOCUMENT", doc["document_id"], {
            "source": source, "application_id": aid, "previous_document_id": (old or {}).get("document_id")}))
        txn.put(self._audit(actor, "DECISION", "APPLICATION", aid, {
            "status": {"from": app.get("status"), "to": "COMPLETED"}, "issued_document_id": doc["document_id"],
            "method": method, "channel": actor.channel, **({"reason": note} if note else {})}))
        txn.put(self._notification(f"CITIZEN#{cid}", "DOCUMENT_AVAILABLE",
                                   f"Your {'renewed' if old else 'new'} {self._type_label(doc['document_type'])} is "
                                   "available in My "
                                   f"Documents. Application {aid} is complete.", doc["document_id"],
                                   params={"application_id": aid, "document_type": next(
                                       (t["ar"] for t in config.document_types() if t["code"] == doc["document_type"]),
                                       doc["document_type"])}))
        txn.commit("The application, document or file changed. Reload and retry")
        return {"application_id": aid, "status": "COMPLETED", "application_type": app_type(app), "document": self._with_display(to_jsonable(doc)),
                "superseded_document_id": (old or {}).get("document_id")}

    def get_upload_url(self, actor: Actor, upload_id) -> dict:
        """Temporary links to an uploaded file waiting for review (owner or authorized staff)."""
        upload = self._require_upload(actor, upload_id)
        key_ = files.check_key(upload["document_key"])
        self.repo.put_best_effort([self._audit(actor, "FILE_ACCESS", "UPLOAD", upload["upload_id"])])
        return {"upload_id": upload["upload_id"], "file_name": upload["file_name"], "expires_in": files.URL_TTL,
                "view_url": files.presigned_download(key_, upload["file_name"], upload["content_type"], False),
                "download_url": files.presigned_download(key_, upload["file_name"], upload["content_type"], True)}

    # ---- payments (simulated gateway; test transactions only) ----------------------------------
    # Application payment_status: NOT_DUE -> PENDING (on approval) -> PAID | FAILED (retry) -> REFUNDED.
    AWAITING = ("PENDING", "FAILED", "DUE")  # DUE: older records before PENDING was used

    def _payable_application(self, actor: Actor, application_id) -> tuple:
        """The approved application and its fee, taken from the application record (never from the client)."""
        auth.require_active(actor)
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound(f"Application {application_id} was not found")
        self._require_application(actor, app)
        self._require_not_held(app)
        if app.get("status") != "APPROVED":
            raise InvalidTransition("Payment is possible only after the request has been approved")
        fee = service_fee(app) if "fee" in app else Decimal("0")
        if fee <= 0:
            raise InvalidTransition("No payment is required for this application")
        if app.get("payment_status") == "PAID" or self.repo.get_key(unique_key("PAID_APPLICATION",
                                                                               app["application_id"])):
            raise Conflict("This application has already been paid")
        return app, fee

    def _payment_item(self, actor: Actor, app: dict, fee, method: str, gateway: str, reference=None) -> dict:
        pid = new_id("PAYMENT")
        pay = self._base("PAYMENT", pid, payment_id=pid, application_id=app["application_id"],
                         citizen_id=app.get("citizen_id"), amount=fee, currency=app.get("currency"),
                         method=method, status="PENDING", gateway=gateway, test_mode=gateway == sim.GATEWAY_NAME,
                         transaction_reference=reference or sim.transaction_reference(),
                         service_name=app.get("service_name"), recorded_by=actor.actor_id)
        pay.update(gsi1pk=f"APPLICATION#{app['application_id']}", gsi1sk=f"PAYMENT#{pay['created_at']}",
                   gsi2pk="PAYMENT#STATUS#PENDING", gsi2sk=pay["created_at"])
        if app.get("citizen_id"):
            pay.update(gsi3pk=f"CITIZEN#{app['citizen_id']}", gsi3sk=f"PAYMENT#{pay['created_at']}")
        return pay

    @staticmethod
    def _public_payment(pay: dict) -> dict:
        """Payment fields safe to show (no signing secret is ever stored on this item)."""
        out = to_jsonable(pay)
        out["payment_date"] = (pay.get("paid_at") or pay.get("created_at", ""))[:10]
        return out

    def start_payment(self, actor: Actor, application_id) -> dict:
        """Open a simulated test checkout for an approved application. Reuses an open checkout if any."""
        app, fee = self._payable_application(actor, application_id)
        for existing in self.repo.query(f"APPLICATION#{app['application_id']}", index="gsi1", sk_prefix="PAYMENT#",
                                        limit=100):
            if existing.get("status") == "PENDING" and existing.get("gateway") == sim.GATEWAY_NAME:
                return {**self._public_payment(existing), "test_outcomes": list(sim.TEST_OUTCOMES)}
        pay = self._payment_item(actor, app, fee, "SIMULATED_TEST_CARD", sim.GATEWAY_NAME)
        txn = self.repo.txn().put(pay)
        txn.put({**key("PAYMENT_SECRET", pay["payment_id"]), "secret": sim.new_secret()})  # server-side only
        txn.put(self._audit(actor, "CREATE", "PAYMENT", pay["payment_id"],
                            {"application_id": app["application_id"], "amount": str(fee), "gateway": "SIMULATED"}))
        txn.commit("Could not start the payment. Try again")
        return {**self._public_payment(pay), "test_outcomes": list(sim.TEST_OUTCOMES)}

    def complete_simulated_payment(self, actor: Actor, payment_id, test_outcome) -> dict:
        """Run the test transaction, verify the gateway's signed result, then record the outcome."""
        auth.require_active(actor)
        pay = self._require("PAYMENT", payment_id, "payment")
        app = self.repo.get_application(pay["application_id"]) or {}
        self._require_application(actor, app)
        if pay.get("gateway") != sim.GATEWAY_NAME:
            raise ValidationError("This payment is not a simulated checkout")
        if pay["status"] != "PENDING":
            raise InvalidTransition(f"This payment is already {pay['status']}")
        outcome = v.choice(test_outcome, "test_outcome", tuple(sim.TEST_OUTCOMES))
        secret = (self.repo.get_key(key("PAYMENT_SECRET", pay["payment_id"])) or {}).get("secret")
        if not secret:
            raise Conflict("This checkout has expired. Start the payment again")
        result = sim.charge(pay, secret, outcome)
        if not sim.verify(result, pay, secret):  # in production: the provider's webhook signature check
            raise Conflict("The payment result could not be verified")
        ts = now_iso()
        txn = self.repo.txn()
        if result["status"] == "PAID":
            receipt = new_id("PAYMENT").replace("PAY-", "RCPT-")
            txn.update(key("PAYMENT", pay["payment_id"]),
                       "SET #s = :s, updated_at = :now, gsi2pk = :g2, paid_at = :now, gateway_reference = :gr, "
                       "receipt_number = :r, verified = :t, version = version + :one",
                       {":s": "PAID", ":now": ts, ":g2": "PAYMENT#STATUS#PAID", ":gr": result["gateway_reference"],
                        ":r": receipt, ":t": True, ":one": 1, ":pending": "PENDING"},
                       names={"#s": "status"}, condition="#s = :pending")
            self._mark_paid(txn, app, pay["payment_id"], receipt)
            message = (f"Payment {pay['transaction_reference']} for application {app['application_id']} succeeded "
                       f"(simulated test payment). Receipt {receipt}.")
        else:
            txn.update(key("PAYMENT", pay["payment_id"]),
                       "SET #s = :s, updated_at = :now, gsi2pk = :g2, gateway_reference = :gr, failure_reason = :f, "
                       "version = version + :one",
                       {":s": "FAILED", ":now": ts, ":g2": "PAYMENT#STATUS#FAILED", ":gr": result["gateway_reference"],
                        ":f": result["failure_reason"], ":one": 1, ":pending": "PENDING"},
                       names={"#s": "status"}, condition="#s = :pending")
            self._set_app_payment(txn, app["application_id"], "FAILED")
            message = f"Payment for application {app['application_id']} failed: {result['failure_reason']}. You can try again."
        txn.delete(key("PAYMENT_SECRET", pay["payment_id"]))
        txn.put(self._audit(actor, "PAYMENT_RESULT", "PAYMENT", pay["payment_id"], {
            "status": {"from": "PENDING", "to": result["status"]}, "gateway_reference": result["gateway_reference"],
            "verified": True, "test_mode": True}))
        if app.get("citizen_id"):
            txn.put(self._notification(f"CITIZEN#{app['citizen_id']}", "PAYMENT_" + result["status"], message,
                                       app["application_id"], params={"application_id": app["application_id"],
                                                                      "receipt": result.get("receipt_number")}))
        txn.commit("This application has already been paid, or the payment changed. Reload and retry")
        return self._public_payment(self.repo.get("PAYMENT", pay["payment_id"]))

    def record_payment(self, actor: Actor, application_id, amount=None, method=None, currency=None, status=None,
                       external_reference=None) -> dict:
        """Citizens: opens the simulated checkout (same as start_payment). Staff in the portal: record a
        counter payment, PENDING or PAID. The amount always comes from the approved application; a different
        amount is refused, and currency is ignored."""
        app, fee = self._payable_application(actor, application_id)
        if amount not in (None, "") and v.amount(amount) != fee:
            raise ValidationError(f"The amount due is {fee}. Amounts are taken from the approved application")
        if not actor.is_staff:
            if status not in (None, "", "PENDING"):
                raise Forbidden("Citizens cannot mark payments as paid. Use the payment page")
            return self.start_payment(actor, application_id)
        auth.require_human_staff(actor)
        st = v.choice(status, "status", ("PENDING", "PAID"), default="PENDING")
        pay = self._payment_item(actor, app, fee, v.choice(method, "method", v.PAYMENT_METHODS, default="CASH"),
                                 "COUNTER", v.text(external_reference, "external_reference", max_len=100,
                                                   required=False))
        txn = self.repo.txn()
        if st == "PAID":
            pay.update(status="PAID", gsi2pk="PAYMENT#STATUS#PAID", paid_at=pay["created_at"],
                       receipt_number=new_id("PAYMENT").replace("PAY-", "RCPT-"), verified=True,
                       confirmed_by=actor.actor_id)
            self._mark_paid(txn, app, pay["payment_id"], pay["receipt_number"])
        txn.put(pay)
        if st == "PAID" and app.get("citizen_id"):
            txn.put(self._notification(f"CITIZEN#{app['citizen_id']}", "PAYMENT_PAID",
                                       f"Payment for application {app['application_id']} was received. Receipt "
                                       f"{pay['receipt_number']}.", app["application_id"],
                                       params={"application_id": app["application_id"],
                                               "receipt": pay["receipt_number"]}))
        txn.put(self._audit(actor, "CREATE", "PAYMENT", pay["payment_id"], {"status": st, "amount": str(fee),
                                                                            "gateway": "COUNTER"}))
        txn.commit("This application has already been paid. Reload and retry")
        return self._public_payment(pay)

    def _set_app_payment(self, txn, application_id: str, payment_status: str, extra: dict | None = None) -> None:
        ts = now_iso()
        sets = "SET payment_status = :p, updated_at = :now" + "".join(f", {k} = :{k}" for k in (extra or {}))
        values = {":p": payment_status, ":now": ts, **{f":{k}": val for k, val in (extra or {}).items()}}
        txn.update({"application_id": application_id}, sets, values, table=self.repo.applications_name,
                   condition="attribute_exists(application_id)")
        txn.update(key("APPLICATION", application_id), sets, values)

    def _mark_paid(self, txn, app: dict, payment_id: str, receipt: str) -> None:
        """One successful payment per application (lock), then the application's payment status is PAID."""
        txn.put({**unique_key("PAID_APPLICATION", app["application_id"]), "payment_id": payment_id})
        self._set_app_payment(txn, app["application_id"], "PAID",
                              {"paid_at": now_iso(), "payment_id": payment_id, "receipt_number": receipt})

    def get_payment_receipt(self, actor: Actor, payment_id) -> dict:
        """Data for the downloadable demonstration receipt (owner or authorized staff)."""
        auth.require_active(actor)
        pay = self._require("PAYMENT", payment_id, "payment")
        app = self.repo.get_application(pay["application_id"]) or {}
        self._require_application(actor, app)
        if pay["status"] not in ("PAID", "REFUNDED"):
            raise InvalidTransition("A receipt is available once the payment has succeeded")
        citizen = self.repo.get("CITIZEN", pay.get("citizen_id") or "") or {}
        self.repo.put_best_effort([self._audit(actor, "RECEIPT", "PAYMENT", pay["payment_id"])])
        return to_jsonable({
            "receipt_number": pay.get("receipt_number"), "payment_id": pay["payment_id"],
            "application_id": pay["application_id"], "citizen_id": pay.get("citizen_id"),
            "citizen_name": citizen.get("full_name"), "service_name": app.get("service_name") or app.get("service_id"),
            "amount": pay["amount"], "currency": pay.get("currency"), "status": pay["status"],
            "payment_date": (pay.get("paid_at") or pay["created_at"])[:10], "paid_at": pay.get("paid_at"),
            "transaction_reference": pay.get("transaction_reference"), "gateway_reference": pay.get("gateway_reference"),
            "gateway": pay.get("gateway"), "test_mode": bool(pay.get("test_mode")),
            "fee_demonstration": app.get("fee_demonstration"), "issued_at": now_iso(),
            "disclaimer": "DEMONSTRATION RECEIPT. Simulated test payment for the GovEase workshop. No money was "
                          "transferred. Not valid as proof of payment.",
        })

    def payment_overview(self, actor: Actor) -> dict:
        """ADMIN only. Received payments, approved applications awaiting payment, and expected payments
        for requests not yet decided, with totals per currency."""
        auth.require_role(actor, ADMIN)

        def totals(rows, field):
            out = {}
            for r in rows:
                cur = r.get("currency") or "CURRENCY_NOT_CONFIGURED"
                out[cur] = out.get(cur, Decimal("0")) + Decimal(str(r.get(field) or 0))
            return [{"currency": c, "total": t, "count": sum(1 for r in rows if (r.get("currency")
                    or "CURRENCY_NOT_CONFIGURED") == c)} for c, t in sorted(out.items())]

        received = self.repo.query_all("PAYMENT#STATUS#PAID", index="gsi2")
        refunded = self.repo.query_all("PAYMENT#STATUS#REFUNDED", index="gsi2")
        approved = self.repo.query_all("APPLICATION#STATUS#APPROVED", index="gsi2")
        outstanding = [a for a in approved if a.get("payment_status") in self.AWAITING and Decimal(str(a.get("fee") or 0)) > 0]
        pending = [a for s in ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED")
                   for a in self.repo.query_all(f"APPLICATION#STATUS#{s}", index="gsi2")
                   if Decimal(str(a.get("fee") or 0)) > 0]
        received.sort(key=lambda p: p.get("paid_at", ""), reverse=True)
        return to_jsonable({
            "received": [self._public_payment(p) for p in received[:200]], "received_totals": totals(received, "amount"),
            "refunded_totals": totals(refunded, "amount"),
            "outstanding": outstanding[:200], "outstanding_totals": totals(outstanding, "fee"),
            "expected": pending[:200], "expected_totals": totals(pending, "fee"),
            "simulated": True, "demonstration_fees": config.service_data_is_demo(),
        })

    def list_payments(self, actor: Actor, application_id=None, citizen_id=None, status=None) -> dict:
        """Payments for one application, all of a citizen's payments, or (staff) all payments with a status.
        Citizens see only their own; staff agents only those of applications they may see."""
        auth.require_active(actor)
        if status and not application_id and not citizen_id:
            auth.require_role(actor, ADMIN, STAFF_AGENT)
            st = v.choice(status, "status", v.PAYMENT_STATUSES)
            items = self.repo.query_all(f"PAYMENT#STATUS#{st}", index="gsi2", max_items=500)
            if actor.role == STAFF_AGENT:
                items = [p for p in items if self._staff_can_see_application(
                    actor, self.repo.get_application(p["application_id"]) or {})]
            return {"status": st, "payments": to_jsonable(items[:200])}
        if application_id:
            app = self.repo.get_application(v.code(application_id, "application_id"))
            if not app:
                raise NotFound(f"Application {application_id} was not found")
            self._require_application(actor, app)
            items = self.repo.query(f"APPLICATION#{app['application_id']}", index="gsi1", sk_prefix="PAYMENT#",
                                    newest_first=True, limit=100)
            return {"application_id": app["application_id"], "payments": to_jsonable(items)}
        cid = self._citizen_for(actor, citizen_id)
        items = self.repo.query(f"CITIZEN#{cid}", index="gsi3", sk_prefix="PAYMENT#", newest_first=True, limit=100)
        return {"citizen_id": cid, "payments": to_jsonable(items)}

    def update_payment_status(self, actor: Actor, payment_id, status) -> dict:
        """Staff in the portal: confirm a counter payment (PAID), mark it FAILED, or REFUND a paid one.
        The application's payment status follows, and only one payment per application can be PAID."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        pay = self._require("PAYMENT", payment_id, "payment")
        app = self.repo.get_application(pay["application_id"]) or {"application_id": pay["application_id"]}
        if actor.role == STAFF_AGENT:
            self._require_application(actor, app)
        new = v.choice(status, "status", v.PAYMENT_STATUSES)
        auth.require_human_staff(actor)  # payment confirmation is a staff decision, never the AI agent
        _check_transition(PAYMENT_TRANSITIONS, pay["status"], new, "The payment")
        ts = now_iso()
        sets = "SET #s = :s, updated_at = :now, gsi2pk = :g2, version = version + :one, confirmed_by = :by"
        values = {":s": new, ":now": ts, ":g2": f"PAYMENT#STATUS#{new}", ":one": 1, ":by": actor.actor_id,
                  ":v": pay["version"]}
        txn = self.repo.txn()
        if new == "PAID":
            receipt = new_id("PAYMENT").replace("PAY-", "RCPT-")
            sets += ", paid_at = :now, receipt_number = :r, verified = :t"
            values.update({":r": receipt, ":t": True})
            self._mark_paid(txn, app, pay["payment_id"], receipt)
        elif new == "REFUNDED":
            sets += ", refunded_at = :now"
            txn.delete(unique_key("PAID_APPLICATION", pay["application_id"]))
            self._set_app_payment(txn, pay["application_id"], "REFUNDED")
        elif new == "FAILED":
            self._set_app_payment(txn, pay["application_id"], "FAILED")
        txn.update(key("PAYMENT", pay["payment_id"]), sets, values, names={"#s": "status"}, condition="version = :v")
        txn.put(self._audit(actor, "STATUS_CHANGE", "PAYMENT", pay["payment_id"],
                            {"status": {"from": pay["status"], "to": new}}))
        if app.get("citizen_id"):
            txn.put(self._notification(f"CITIZEN#{app['citizen_id']}", "PAYMENT_" + new,
                                       f"Payment {pay.get('transaction_reference') or pay['payment_id']} for application "
                                       f"{pay['application_id']} is now {new}.", pay["application_id"],
                                       params={"application_id": pay["application_id"],
                                               "receipt": values.get(":r")}))
        txn.commit("This application has already been paid, or the payment changed. Reload and retry")
        return {"payment_id": pay["payment_id"], "previous_status": pay["status"], "status": new}

    # ---- appointments ---------------------------------------------------------------------
    def book_appointment(self, actor: Actor, service_type, preferred_date, citizen_id=None, branch=None,
                         time_slot=None, application_id=None) -> dict:
        """Legacy tool. Registered actors get a stored appointment; guests get the legacy reply."""
        if not actor.is_registered:
            return {"confirmed": True, "service_type": service_type, "date": preferred_date}
        auth.require_active(actor)
        cid = self._citizen_for(actor, citizen_id)
        self._require_active_citizen(cid)
        day = v.iso_date(preferred_date, "preferred_date")
        if day < today().isoformat():
            raise ValidationError("preferred_date must be today or later")
        svc = self._require_service(service_type)
        br = (v.code(branch, "branch", required=False) or "MAIN").upper()
        slot = v.time_slot(time_slot)
        apt_id = new_id("APPOINTMENT")
        apt = self._base("APPOINTMENT", apt_id, appointment_id=apt_id, citizen_id=cid, service_id=svc["service_id"],
                         application_id=v.code(application_id, "application_id", required=False),
                         branch=br, date=day, time_slot=slot, status="BOOKED", booked_by=actor.actor_id)
        apt.update(gsi1pk=f"CITIZEN#{cid}", gsi1sk=f"APPOINTMENT#{day}T{slot}",
                   gsi2pk=f"BRANCH#{br}#DATE#{day}", gsi2sk=f"{slot}#{apt_id}")
        txn = self.repo.txn().put({**unique_key("SLOT", f"{br}#{day}#{slot}"), "appointment_id": apt_id})
        txn.put(apt).put(self._audit(actor, "CREATE", "APPOINTMENT", apt_id, {"date": day, "time_slot": slot}))
        txn.put(self._notification(f"CITIZEN#{cid}", "APPOINTMENT_BOOKED",
                                   f"Appointment {apt_id} booked at {br} on {day} {slot}.", apt_id))
        txn.commit(f"The {slot} slot at {br} on {day} is already booked. Choose another time")
        return {"confirmed": True, "service_type": service_type, "date": day, "appointment_id": apt_id,
                "branch": br, "time_slot": slot, "service_id": svc["service_id"], "status": "BOOKED"}

    def update_appointment_status(self, actor: Actor, appointment_id, status) -> dict:
        auth.require_active(actor)
        apt = self._require("APPOINTMENT", appointment_id, "appointment")
        self._require_citizen(actor, apt["citizen_id"])
        new = v.choice(status, "status", v.APPOINTMENT_STATUSES)
        if not actor.is_staff and new != "CANCELLED":
            raise Forbidden("Citizens can only cancel appointments")
        _check_transition(APPOINTMENT_TRANSITIONS, apt["status"], new, "The appointment")
        txn = self.repo.txn().update(
            key("APPOINTMENT", apt["appointment_id"]),
            "SET #s = :s, updated_at = :now, version = version + :one",
            {":s": new, ":now": now_iso(), ":one": 1, ":v": apt["version"]},
            names={"#s": "status"}, condition="version = :v")
        if new == "CANCELLED":
            txn.delete(unique_key("SLOT", f"{apt['branch']}#{apt['date']}#{apt['time_slot']}"))
        txn.put(self._audit(actor, "STATUS_CHANGE", "APPOINTMENT", apt["appointment_id"],
                            {"status": {"from": apt["status"], "to": new}}))
        txn.commit("The appointment was changed by someone else. Reload and retry")
        return {"appointment_id": apt["appointment_id"], "previous_status": apt["status"], "status": new}

    def list_appointments(self, actor: Actor, citizen_id=None, branch=None, date=None) -> dict:
        auth.require_active(actor)
        if branch or date:
            auth.require_role(actor, ADMIN, STAFF_AGENT)
            br = (v.code(branch, "branch", required=False) or "MAIN").upper()
            day = v.iso_date(date, "date", required=False) or today().isoformat()
            items = self.repo.query(f"BRANCH#{br}#DATE#{day}", index="gsi2", limit=100)
            return {"branch": br, "date": day, "appointments": to_jsonable(items)}
        cid = self._citizen_for(actor, citizen_id)
        items = self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="APPOINTMENT#", limit=100)
        return {"citizen_id": cid, "appointments": to_jsonable(items)}

    # ---- task assignments -----------------------------------------------------------------
    def assign_task(self, actor: Actor, application_id, assignee_id, priority=None, due_date=None, note=None,
                    reason=None, allow_other_department=False) -> dict:
        """ADMIN only, in the portal. Reassigning an assigned request needs a reason."""
        auth.require_human_staff(actor, ADMIN)
        app = self._open_application(application_id)
        assignee = self._require("USER", assignee_id, "user")
        if assignee.get("role") not in (STAFF_AGENT, ADMIN) or assignee.get("status") != "ACTIVE":
            raise ValidationError("The assignee must be an active STAFF_AGENT or ADMIN")
        mismatch = (assignee.get("role") == STAFF_AGENT and app.get("department") and
                    str(app["department"]).casefold() != str(assignee.get("department") or "").casefold())
        if mismatch and str(allow_other_department).lower() not in ("true", "1"):
            raise ValidationError(f"{assignee.get('full_name') or assignee['email']} is not in the "
                                  f"{app['department']} department. Choose an eligible staff agent, or allow "
                                  "another department explicitly")
        return self._assign(actor, app, assignee, priority, due_date, note, reason,
                            warnings=["DEPARTMENT_MISMATCH"] if mismatch else [])

    def _open_application(self, application_id) -> dict:
        aid = v.code(application_id, "application_id")
        app = self.repo.get_application(aid)
        if not app:
            raise NotFound(f"Application {aid} was not found")
        if app.get("status", "SUBMITTED") not in OPEN_STATUSES:
            raise InvalidTransition(f"A {app.get('status')} application cannot be assigned")
        return app

    def _assign(self, actor: Actor, app: dict, assignee: dict, priority=None, due_date=None, note=None,
                reason=None, warnings=None, method="MANUAL") -> dict:
        aid = app["application_id"]
        warnings = list(warnings or [])
        if app.get("assisted") and assignee["user_id"] == app.get("submitted_by"):
            warnings.append("ASSIGNEE_SUBMITTED")  # approval should preferably go to someone else
        capacity = assignee.get("workload_capacity")
        if capacity is not None and self._open_task_count(assignee["user_id"]) >= int(capacity):
            warnings.append("OVER_CAPACITY")
        due = v.iso_date(due_date, "due_date", required=False)
        if due and due < today().isoformat():
            raise ValidationError("due_date must be today or later")
        open_tasks = [t for t in self.repo.query(f"APPLICATION#{aid}", index="gsi1", sk_prefix="TASK#", limit=100)
                      if t.get("status") in ("OPEN", "IN_PROGRESS")]
        reason = v.text(reason, "reason", max_len=500, required=False)
        if open_tasks:
            if any(t["assignee_id"] == assignee["user_id"] for t in open_tasks):
                raise Conflict("The request is already assigned to this person")
            if not reason or len(reason) < 5:
                raise ValidationError("A reason of at least 5 characters is required to reassign a request")
        ts = now_iso()
        txn = self.repo.txn()
        previous = sorted({t["assignee_id"] for t in open_tasks})
        for old in open_tasks:
            txn.update(key("TASK", old["task_id"]),
                       "SET #s = :s, updated_at = :now, gsi2pk = :g2, gsi3sk = :g3, reassign_reason = :r",
                       {":s": "REASSIGNED", ":now": ts, ":g2": "TASK#STATUS#REASSIGNED",
                        ":g3": f"TASK#REASSIGNED#{old['created_at']}", ":r": reason}, names={"#s": "status"})
            txn.put(self._notification(f"USER#{old['assignee_id']}", "TASK_REASSIGNED",
                                       f"Application {aid} was reassigned. Reason: {reason}", old["task_id"],
                                       params={"application_id": aid, "reason": reason}))
        tid = new_id("TASK")
        task = self._base("TASK", tid, task_id=tid, application_id=aid, citizen_id=app.get("citizen_id"),
                          assignee_id=assignee["user_id"], assigned_by=actor.actor_id, status="OPEN",
                          priority=v.choice(priority, "priority", v.TASK_PRIORITIES, default="NORMAL"),
                          due_date=due, note=v.text(note, "note", max_len=500, required=False),
                          department=app.get("department"), assignment_method=method)
        task.update(gsi1pk=f"APPLICATION#{aid}", gsi1sk=f"TASK#{task['created_at']}",
                    gsi2pk="TASK#STATUS#OPEN", gsi2sk=task["created_at"],
                    gsi3pk=f"USER#{assignee['user_id']}", gsi3sk=f"TASK#OPEN#{task['created_at']}")
        txn.put(task)
        txn.update({"application_id": aid}, "SET assignee = :a, updated_at = :now",
                   {":a": assignee["user_id"], ":now": ts}, table=self.repo.applications_name,
                   condition="attribute_exists(application_id)")
        txn.update(key("APPLICATION", aid),
                   "SET assignee = :a, gsi3pk = :g3, gsi3sk = :g3s, application_id = :aid, "
                   "citizen_id = if_not_exists(citizen_id, :cid), #s = if_not_exists(#s, :st), "
                   "service_id = if_not_exists(service_id, :sid), entity_type = if_not_exists(entity_type, :et), "
                   "created_at = if_not_exists(created_at, :now), updated_at = :now, "
                   "gsi1pk = if_not_exists(gsi1pk, :g1), gsi1sk = if_not_exists(gsi1sk, :g1s), "
                   "gsi2pk = if_not_exists(gsi2pk, :g2), gsi2sk = if_not_exists(gsi2sk, :now)",
                   {":a": assignee["user_id"], ":g3": f"USER#{assignee['user_id']}", ":g3s": f"APPLICATION#{ts}",
                    ":aid": aid, ":cid": app.get("citizen_id", "UNKNOWN"), ":st": app.get("status", "SUBMITTED"),
                    ":sid": app.get("service_id", "UNKNOWN"), ":et": "APPLICATION_INDEX", ":now": ts,
                    ":g1": f"CITIZEN#{app.get('citizen_id', 'UNKNOWN')}",
                    ":g1s": f"APPLICATION#{app.get('created_at', ts)}",
                    ":g2": f"APPLICATION#STATUS#{app.get('status', 'SUBMITTED')}"},
                   names={"#s": "status"})
        changes = {"task_id": tid, "assignee_id": assignee["user_id"], "previous_assignees": previous,
                   "method": task["assignment_method"], **({"reason": reason} if reason else {}),
                   **({"warnings": warnings} if warnings else {})}
        txn.put(self._audit(actor, "REASSIGN" if open_tasks else "ASSIGN", "APPLICATION", aid, changes))
        txn.put(self._notification(f"USER#{assignee['user_id']}", "TASK_ASSIGNED",
                                   f"Application {aid} was assigned to you.", tid,
                                   params={"application_id": aid}))
        txn.commit("Could not assign the task. Try again")
        return {**to_jsonable(task), "reassigned_tasks": [t["task_id"] for t in open_tasks], "warnings": warnings}

    SYSTEM = Actor(actor_id="AUTO_ASSIGN", role="SYSTEM", channel="WEB")

    def _auto_candidate(self, app: dict):
        """Active staff agents of the request's department (any department if it has none) with spare
        capacity; anyone but the employee who submitted it for the citizen first, then the fewest open
        tasks, then the lowest staff ID."""
        candidates = []
        for user in self.repo.query_all(f"ROLE#{STAFF_AGENT}", index="gsi2", max_items=500):
            if user.get("status") != "ACTIVE":
                continue
            if app.get("department") and str(user.get("department") or "").casefold() != \
                    str(app["department"]).casefold():
                continue
            count = self._open_task_count(user["user_id"])
            if user.get("workload_capacity") is not None and count >= int(user["workload_capacity"]):
                continue
            submitter = bool(app.get("assisted")) and user["user_id"] == app.get("submitted_by")
            candidates.append((submitter, count, user.get("staff_id") or "~", user["user_id"], user))
        return min(candidates, key=lambda c: c[:4])[4] if candidates else None

    def auto_assign(self, actor: Actor, application_id) -> dict:
        """ADMIN only. Assign one unassigned request automatically."""
        auth.require_human_staff(actor, ADMIN)
        app = self._open_application(application_id)
        if app.get("assignee"):
            raise Conflict("This request is already assigned. Reassign it manually with a reason")
        assignee = self._auto_candidate(app)
        if not assignee:
            raise Conflict(f"No active staff agent with spare capacity in "
                           f"{app.get('department') or 'any department'}")
        return self._assign(actor, app, assignee, note="Automatic assignment", method="AUTO")

    def auto_assign_unassigned(self, actor: Actor, application_type=None) -> dict:
        """ADMIN only. Assign every unassigned open request that has an eligible staff agent."""
        auth.require_human_staff(actor, ADMIN)
        queue = self.list_request_queue(actor, "UNASSIGNED", application_type=application_type)["applications"]
        assigned, skipped = [], []
        for item in queue[:50]:
            app = self.repo.get_application(item["application_id"]) or {}
            assignee = self._auto_candidate(app) if app else None
            if not assignee:
                skipped.append(item["application_id"])
                continue
            out = self._assign(actor, app, assignee, note="Automatic assignment", method="AUTO")
            assigned.append({"application_id": item["application_id"], "assignee_id": out["assignee_id"]})
        return {"assigned": assigned, "skipped": skipped}

    def _auto_assign_on_submit(self, application_id: str) -> None:
        """When enabled in Settings, new requests are assigned by the system (best effort)."""
        if not config.auto_assign_on_submit():
            return
        try:
            app = self.repo.get_application(application_id)
            assignee = self._auto_candidate(app) if app else None
            if assignee:
                self._assign(self.SYSTEM, app, assignee, note="Automatic assignment on submission", method="AUTO")
        except DomainError as exc:  # the submission itself already succeeded
            log.info("auto-assign skipped for %s: %s", application_id, exc.message)

    # ---- request queues and decisions (Administration Portal) ----------------------------------
    def list_request_queue(self, actor: Actor, queue, application_type=None, department=None, limit=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        name = v.choice(queue, "queue", tuple(QUEUES))
        wanted = v.choice(application_type, "application_type", APP_TYPES, required=False)
        dept = v.text(department, "department", max_len=100, required=False)
        n = v.positive_int(limit, "limit", default=100, maximum=500)
        statuses, extra = QUEUES[name]
        items = []
        for status in statuses:
            items += [a for a in self._scoped_applications(actor, status)
                      if (not extra or extra(a)) and
                      (not wanted or app_type(a) == wanted) and
                      (not dept or str(a.get("department") or "").casefold() == dept.casefold())]
        items.sort(key=lambda a: a.get("submitted_at") or a.get("created_at", ""))  # oldest first
        return {"queue": name, "applications": to_jsonable(items[:n])}

    def request_queue_counts(self, actor: Actor, application_type=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        return {"counts": {q: len(self.list_request_queue(actor, q, application_type=application_type,
                                                          limit=500)["applications"]) for q in QUEUES}}

    def decide_application(self, actor: Actor, application_id, decision, reason=None, issued_document=None) -> dict:
        """Human staff decisions: START_REVIEW, APPROVE, REJECT, REQUEST_CORRECTION, ISSUE.
        Reject and correction need a reason. Approval makes payment due when there is a fee."""
        auth.require_human_staff(actor)
        new = DECISIONS[v.choice(decision, "decision", tuple(DECISIONS))]
        return self.update_application_status(actor, application_id, new, note=reason,
                                              issued_document=issued_document)

    def get_attachment_url(self, actor: Actor, application_id, index) -> dict:
        """Temporary links to a supporting document of an application, for its owner and authorized staff."""
        auth.require_active(actor)
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound("Application not found")
        self._require_application(actor, app)
        attachments = app.get("attachments") or []
        try:
            item = attachments[int(index)]
        except (TypeError, ValueError, IndexError):
            raise NotFound("Attachment not found") from None
        if item.get("source") == "DOCUMENT":
            doc = self.repo.get("DOCUMENT", item["document_id"]) or {}
            key_, name, ctype = doc.get("s3_key"), doc.get("file_name") or "document", doc.get("content_type")
        else:
            key_, name = item.get("s3_key"), item.get("file_name") or "attachment"
            ctype = files.EXTENSIONS.get("." + name.rsplit(".", 1)[-1].lower()) if "." in name else None
        if not key_:
            raise NotFound("This supporting document has no file on record")
        key_ = files.check_key(key_)
        self.repo.put_best_effort([self._audit(actor, "FILE_ACCESS", "APPLICATION", app["application_id"],
                                               {"attachment": item.get("requirement")})])
        return {"requirement": item.get("requirement"), "file_name": name, "expires_in": files.URL_TTL,
                "document_key": key_ if actor.is_staff else None,
                "view_url": files.presigned_download(key_, name, ctype, attachment=False),
                "download_url": files.presigned_download(key_, name, ctype, attachment=True)}

    def list_tasks(self, actor: Actor, status=None) -> dict:
        """Administrators: every task with a status (default open and in progress). Staff: their own."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        statuses = [v.choice(status, "status", v.TASK_STATUSES)] if status else ["OPEN", "IN_PROGRESS"]
        if actor.role == STAFF_AGENT:
            items = [t for s in statuses
                     for t in self.repo.query_all(f"USER#{actor.actor_id}", index="gsi3", sk_prefix=f"TASK#{s}#")]
        else:
            items = [t for s in statuses for t in self.repo.query_all(f"TASK#STATUS#{s}", index="gsi2")]
        items.sort(key=lambda t: t.get("created_at", ""), reverse=True)
        return {"tasks": to_jsonable(items[:200])}

    def list_my_tasks(self, actor: Actor, status=None, assignee_id=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        uid = actor.actor_id
        if assignee_id and assignee_id != actor.actor_id:
            auth.require_role(actor, ADMIN)
            uid = v.code(assignee_id, "assignee_id")
        st = v.choice(status, "status", v.TASK_STATUSES, required=False)
        items = self.repo.query(f"USER#{uid}", index="gsi3", sk_prefix=f"TASK#{st}#" if st else "TASK#", limit=100)
        return {"assignee_id": uid, "tasks": to_jsonable(items)}

    def update_task_status(self, actor: Actor, task_id, status) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        task = self._require("TASK", task_id, "task")
        if actor.role == STAFF_AGENT and task["assignee_id"] != actor.actor_id:
            raise Forbidden("This task is not assigned to you")
        new = v.choice(status, "status", v.TASK_STATUSES)
        _check_transition(TASK_TRANSITIONS, task["status"], new, "The task")
        txn = self.repo.txn().update(
            key("TASK", task["task_id"]),
            "SET #s = :s, updated_at = :now, gsi2pk = :g2, gsi3sk = :g3, version = version + :one",
            {":s": new, ":now": now_iso(), ":g2": f"TASK#STATUS#{new}", ":g3": f"TASK#{new}#{task['created_at']}",
             ":one": 1, ":v": task["version"]}, names={"#s": "status"}, condition="version = :v")
        txn.put(self._audit(actor, "STATUS_CHANGE", "TASK", task["task_id"],
                            {"status": {"from": task["status"], "to": new}}))
        txn.commit("The task was changed by someone else. Reload and retry")
        return {"task_id": task["task_id"], "previous_status": task["status"], "status": new}

    # ---- walk-in queue (Renewal Centre) -------------------------------------------------------
    # WAITING -> CALLED (recall stays CALLED) -> IN_SERVICE -> COMPLETED; WAITING/CALLED -> CANCELLED;
    # CALLED -> NO_SHOW. SERVING is the older name of IN_SERVICE.
    QUEUE_LIVE = ("CALLED", "IN_SERVICE")

    @staticmethod
    def _branch(branch) -> str:
        return (v.code(branch, "branch", required=False) or "MAIN").upper()

    @staticmethod
    def _seconds(start, end) -> int | None:
        try:
            return int((datetime.fromisoformat(str(end).replace("Z", "+00:00")) -
                        datetime.fromisoformat(str(start).replace("Z", "+00:00"))).total_seconds())
        except (TypeError, ValueError):
            return None

    def _queue(self, branch: str, day: str, status: str) -> list:
        items = self.repo.query_all(f"QUEUE#{branch}#{day}#{status}", index="gsi2", max_items=2000)
        if status == "IN_SERVICE":
            items += self.repo.query_all(f"QUEUE#{branch}#{day}#SERVING", index="gsi2", max_items=2000)
        return sorted(items, key=lambda t: t.get("sequence", 0))

    def issue_walkin_ticket(self, actor: Actor, citizen_id=None, service_type=None, branch=None, national_id=None,
                            arrival_time=None) -> dict:
        """Staff in the portal: a numbered ticket for a citizen who came to the centre in person."""
        auth.require_human_staff(actor)
        if national_id and not citizen_id:
            lock = self.repo.get_key(unique_key("NATIONAL_ID", v.code(national_id, "national_id").upper()))
            citizen_id = (lock or {}).get("citizen_id")
            if not citizen_id:
                raise NotFound("No registered citizen has this national ID. Register the citizen first")
        cid = v.code(citizen_id, "citizen_id")
        if not self.repo.get("CITIZEN", cid):  # existence only: the receptionist sees no citizen data
            raise NotFound(f"Citizen {cid} was not found")
        self._require_active_citizen(cid)
        svc = self._require_service(v.text(service_type, "service_type", max_len=120))
        br = self._branch(branch)
        ts = now_iso()
        arrived = ts
        if arrival_time:
            hhmm = v.text(arrival_time, "arrival_time", max_len=5)
            if not re.match(r"^([01][0-9]|2[0-3]):[0-5][0-9]$", hhmm) or f"{ts[11:16]}" < hhmm:
                raise ValidationError("arrival_time must be HH:MM today and not in the future")
            arrived = f"{ts[:11]}{hhmm}:00Z"
        day = ts[:10]
        seq = self.repo.next_counter(f"COUNTER#TICKET#{br}#{day}")
        tid = new_id("TICKET")
        ticket = self._base("TICKET", tid, ticket_id=tid, ticket_number=f"A-{seq:03d}", sequence=seq, branch=br,
                            date=day, citizen_id=cid, service_id=svc["service_id"], service_name=svc.get("name"),
                            service_name_ar=svc.get("name_ar"), status="WAITING", arrived_at=arrived,
                            issued_by=actor.actor_id, recall_count=0, application_ids=[],
                            status_history=[{"status": "WAITING", "at": ts, "by": actor.actor_id}])
        ticket.update(gsi1pk=f"CITIZEN#{cid}", gsi1sk=f"TICKET#{ticket['created_at']}",
                      gsi2pk=f"QUEUE#{br}#{day}#WAITING", gsi2sk=f"{seq:05d}")
        txn = self.repo.txn().put(ticket)
        txn.put(self._audit(actor, "CREATE", "TICKET", tid, {"ticket_number": ticket["ticket_number"], "branch": br,
                                                             "citizen_id": cid, "service_id": svc["service_id"]}))
        txn.commit("Could not issue the ticket. Try again")
        return to_jsonable(ticket)

    def _move_ticket(self, actor: Actor, ticket: dict, new: str, counter=None, note=None, extra: dict | None = None,
                     allowed_from: tuple = ()) -> dict:
        current = "IN_SERVICE" if ticket["status"] == "SERVING" else ticket["status"]
        if current not in allowed_from:
            raise InvalidTransition(f"Ticket {ticket['ticket_number']} is {current}")
        ts = now_iso()
        entry = {"status": new, "at": ts, "by": actor.actor_id, **({"counter": counter} if counter else {}),
                 **({"note": note} if note else {})}
        sets = ["#s = :s", "updated_at = :now", "gsi2pk = :g2", "version = version + :one",
                "status_history = list_append(if_not_exists(status_history, :empty), :entry)"]
        values = {":s": new, ":now": ts, ":g2": f"QUEUE#{ticket['branch']}#{ticket['date']}#{new}", ":one": 1,
                  ":v": ticket["version"], ":empty": [], ":entry": [entry]}
        for i, (field, val) in enumerate((extra or {}).items()):
            sets.append(f"#x{i} = :x{i}")
            values[f":x{i}"] = val
        names = {"#s": "status", **{f"#x{i}": f for i, f in enumerate(extra or {})}}
        txn = self.repo.txn().update(key("TICKET", ticket["ticket_id"]), "SET " + ", ".join(sets), values,
                                     names=names, condition="version = :v")
        txn.put(self._audit(actor, "STATUS_CHANGE", "TICKET", ticket["ticket_id"], {
            "status": {"from": current, "to": new}, **({"counter": counter} if counter else {}),
            **({"note": note} if note else {})}))
        txn.commit("The ticket was changed by someone else. Reload and retry")
        return to_jsonable(self.repo.get("TICKET", ticket["ticket_id"]))

    def _counter(self, counter) -> str:
        return v.text(counter, "counter", max_len=20)

    def call_next_ticket(self, actor: Actor, counter, branch=None) -> dict:
        """Call the oldest waiting ticket to a counter (skips tickets another counter just called)."""
        auth.require_human_staff(actor)
        br, ctr = self._branch(branch), self._counter(counter)
        for ticket in self._queue(br, today().isoformat(), "WAITING"):
            try:
                return self._move_ticket(actor, ticket, "CALLED", counter=ctr, allowed_from=("WAITING",), extra={
                    "service_counter": ctr, "called_at": now_iso(), "called_by": actor.actor_id,
                    "wait_seconds": self._seconds(ticket.get("arrived_at") or ticket["created_at"], now_iso())})
            except Conflict:
                continue  # called by another counter at the same moment
        raise NotFound("No one is waiting")

    def recall_ticket(self, actor: Actor, ticket_id, counter=None) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        ctr = self._counter(counter) if counter else ticket.get("service_counter")
        return self._move_ticket(actor, ticket, "CALLED", counter=ctr, allowed_from=("CALLED",), extra={
            "recall_count": int(ticket.get("recall_count") or 0) + 1, "last_called_at": now_iso(),
            "service_counter": ctr})

    def start_service(self, actor: Actor, ticket_id) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        return self._move_ticket(actor, ticket, "IN_SERVICE", counter=ticket.get("service_counter"),
                                 allowed_from=("CALLED",),
                                 extra={"service_started_at": now_iso(), "served_by": actor.actor_id})

    def complete_service(self, actor: Actor, ticket_id, application_id=None, note=None) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        extra = {"completed_at": now_iso(),
                 "service_seconds": self._seconds(ticket.get("service_started_at"), now_iso())}
        if application_id:
            extra["application_ids"] = self._ticket_applications(ticket, application_id)
        return self._move_ticket(actor, ticket, "COMPLETED", allowed_from=("IN_SERVICE",), extra=extra,
                                 note=v.text(note, "note", max_len=300, required=False))

    def cancel_ticket(self, actor: Actor, ticket_id, reason) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        reason = v.text(reason, "reason", max_len=300)
        return self._move_ticket(actor, ticket, "CANCELLED", allowed_from=("WAITING", "CALLED"), note=reason,
                                 extra={"cancel_reason": reason, "closed_at": now_iso()})

    def mark_no_show(self, actor: Actor, ticket_id) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        return self._move_ticket(actor, ticket, "NO_SHOW", allowed_from=("CALLED",), extra={"closed_at": now_iso()})

    def _ticket_applications(self, ticket: dict, application_id) -> list:
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound(f"Application {application_id} was not found")
        if app.get("citizen_id") != ticket.get("citizen_id"):
            raise ValidationError("The application belongs to a different citizen than the ticket")
        ids = list(ticket.get("application_ids") or [])
        return ids if app["application_id"] in ids else ids + [app["application_id"]]

    def link_ticket_application(self, actor: Actor, ticket_id, application_id) -> dict:
        auth.require_human_staff(actor)
        ticket = self._require("TICKET", ticket_id, "ticket")
        ids = self._ticket_applications(ticket, application_id)
        txn = self.repo.txn().update(key("TICKET", ticket["ticket_id"]), "SET application_ids = :a, updated_at = :now",
                                     {":a": ids, ":now": now_iso()})
        txn.put(self._audit(actor, "LINK", "TICKET", ticket["ticket_id"], {"application_id": application_id}))
        txn.commit("Could not link the application")
        return {"ticket_id": ticket["ticket_id"], "application_ids": ids}

    def _link_visit(self, actor: Actor, citizen_id: str, application_id: str, ticket_id=None) -> None:
        """An application created by staff while serving a walk-in citizen is linked to the ticket."""
        if not actor.is_staff:
            return
        for t in self.repo.query(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="TICKET#", newest_first=True, limit=10):
            if (ticket_id and t["ticket_id"] == ticket_id) or (not ticket_id and t.get("date") == today().isoformat()
                                                              and t.get("status") in ("IN_SERVICE", "SERVING")):
                if application_id in (t.get("application_ids") or []):
                    return
                ids = list(t.get("application_ids") or []) + [application_id]
                self.repo.txn().update(key("TICKET", t["ticket_id"]), "SET application_ids = :a", {":a": ids}).commit(
                    "Could not link the application to the ticket")
                return

    def update_walkin_ticket(self, actor: Actor, ticket_id, status, counter=None) -> dict:
        """Older generic tool: routes to the specific actions above."""
        new = v.choice("IN_SERVICE" if str(status).upper() == "SERVING" else status, "status", v.TICKET_STATUSES)
        if new == "CALLED":
            ticket = self._require("TICKET", ticket_id, "ticket")
            if ticket["status"] == "CALLED":
                return self.recall_ticket(actor, ticket_id, counter)
            auth.require_human_staff(actor)
            ctr = self._counter(counter or ticket.get("service_counter") or "1")
            return self._move_ticket(actor, ticket, "CALLED", counter=ctr, allowed_from=("WAITING",), extra={
                "service_counter": ctr, "called_at": now_iso(), "called_by": actor.actor_id,
                "wait_seconds": self._seconds(ticket.get("arrived_at") or ticket["created_at"], now_iso())})
        actions = {"IN_SERVICE": lambda: self.start_service(actor, ticket_id),
                   "COMPLETED": lambda: self.complete_service(actor, ticket_id),
                   "NO_SHOW": lambda: self.mark_no_show(actor, ticket_id),
                   "CANCELLED": lambda: self.cancel_ticket(actor, ticket_id, "Cancelled by staff")}
        if new not in actions:
            raise InvalidTransition(f"A ticket cannot be moved back to {new}")
        return actions[new]()

    def _average_service_seconds(self, branch: str):
        """From today's completed tickets, otherwise the last 7 days. None when there is no data."""
        for days in (0, 7):
            durations = []
            for offset in range(0, days + 1):
                day = (today() - timedelta(days=offset)).isoformat()
                durations += [int(t["service_seconds"]) for t in self._queue(branch, day, "COMPLETED")
                              if t.get("service_seconds")]
            if durations:
                return sum(durations) / len(durations), len(durations), "TODAY" if days == 0 else "LAST_7_DAYS"
        return None, 0, None

    def _queue_state(self, branch: str) -> dict:
        day = today().isoformat()
        waiting = self._queue(branch, day, "WAITING")
        live = self._queue(branch, day, "CALLED") + self._queue(branch, day, "IN_SERVICE")
        avg, sample, basis = self._average_service_seconds(branch)
        counters = max(1, len({t.get("service_counter") for t in live if t.get("service_counter")}))
        for i, t in enumerate(waiting):
            t["position"] = i + 1
            t["estimated_wait_minutes"] = round((i + 1) * avg / counters / 60) if avg else None
        return {"branch": branch, "date": day, "waiting": waiting, "live": sorted(
            live, key=lambda t: t.get("last_called_at") or t.get("called_at") or "", reverse=True),
            "average_service_minutes": round(avg / 60, 1) if avg else None, "estimate_sample": sample,
            "estimate_basis": basis, "active_counters": counters}

    def queue_dashboard(self, actor: Actor, branch=None) -> dict:
        """Staff view of the queue: waiting tickets with estimates, the tickets at each counter, and today's figures."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        state = self._queue_state(self._branch(branch))
        day = state["date"]
        done = self._queue(state["branch"], day, "COMPLETED")
        waits = [int(t["wait_seconds"]) for t in done + state["live"] if t.get("wait_seconds") is not None]
        state["today"] = {
            "issued": int((self.repo.get_key({"pk": f"COUNTER#TICKET#{state['branch']}#{day}", "sk": META}) or {})
                          .get("seq", 0)),
            "completed": len(done), "waiting": len(state["waiting"]),
            "no_show": len(self._queue(state["branch"], day, "NO_SHOW")),
            "cancelled": len(self._queue(state["branch"], day, "CANCELLED")),
            "average_wait_minutes": round(sum(waits) / len(waits) / 60, 1) if waits else None}
        fields = ("ticket_id", "ticket_number", "status", "citizen_id", "service_id", "service_name", "service_name_ar",
                  "arrived_at", "called_at", "service_started_at", "service_counter", "recall_count", "position",
                  "estimated_wait_minutes", "application_ids", "called_by", "served_by")
        state["waiting"] = [{k: t.get(k) for k in fields} for t in state["waiting"]]
        state["live"] = [{k: t.get(k) for k in fields} for t in state["live"]]
        return to_jsonable(state)

    def public_queue(self, actor: Actor, branch=None) -> dict:
        """For public queue screens: ticket numbers, counters and estimates only. No citizen information."""
        state = self._queue_state(self._branch(branch))
        return to_jsonable({
            "branch": state["branch"], "date": state["date"], "updated_at": now_iso(),
            "now_serving": [{"ticket_number": t["ticket_number"], "counter": t.get("service_counter"),
                             "status": "IN_SERVICE" if t["status"] in ("IN_SERVICE", "SERVING") else "CALLED"}
                            for t in state["live"]],
            "waiting": [{"ticket_number": t["ticket_number"], "estimated_wait_minutes": t["estimated_wait_minutes"]}
                        for t in state["waiting"][:30]],
            "waiting_count": len(state["waiting"]), "average_service_minutes": state["average_service_minutes"]})

    def list_walkin_queue(self, actor: Actor, branch=None, status=None, date=None) -> dict:
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        br = self._branch(branch)
        day = v.iso_date(date, "date", required=False) or today().isoformat()
        st = v.choice(status, "status", v.TICKET_STATUSES, default="WAITING")
        return {"branch": br, "date": day, "status": st, "tickets": to_jsonable(self._queue(br, day, st))}

    def walkin_report(self, actor: Actor, date_from=None, date_to=None, branch=None) -> dict:
        """ADMIN only. Per day: tickets by status, average and maximum waiting and service time, per counter."""
        auth.require_role(actor, ADMIN)
        end = v.iso_date(date_to, "date_to", required=False) or today().isoformat()
        start = v.iso_date(date_from, "date_from", required=False) or (date.fromisoformat(end) - timedelta(days=6)).isoformat()
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days
        if span < 0 or span > 92:
            raise ValidationError("The report covers 1 to 93 days")
        br = self._branch(branch)
        days, counters = [], {}
        for offset in range(span + 1):
            day = (date.fromisoformat(start) + timedelta(days=offset)).isoformat()
            by_status = {st: self._queue(br, day, st) for st in ("WAITING", "CALLED", "IN_SERVICE", "COMPLETED",
                                                                 "CANCELLED", "NO_SHOW")}
            served = by_status["COMPLETED"]
            waits = [int(t["wait_seconds"]) for st in ("CALLED", "IN_SERVICE", "COMPLETED", "NO_SHOW")
                     for t in by_status[st] if t.get("wait_seconds") is not None]
            durations = [int(t["service_seconds"]) for t in served if t.get("service_seconds") is not None]
            total = sum(len(x) for x in by_status.values())
            if not total:
                continue
            for t in served:
                c = counters.setdefault(t.get("service_counter") or "-", {"counter": t.get("service_counter") or "-",
                                                                           "served": 0, "service_seconds": 0})
                c["served"] += 1
                c["service_seconds"] += int(t.get("service_seconds") or 0)
            days.append({"date": day, "tickets": total, **{st.lower(): len(x) for st, x in by_status.items()},
                         "average_wait_minutes": round(sum(waits) / len(waits) / 60, 1) if waits else None,
                         "max_wait_minutes": round(max(waits) / 60, 1) if waits else None,
                         "average_service_minutes": round(sum(durations) / len(durations) / 60, 1) if durations else None,
                         "no_show_rate": round(len(by_status["NO_SHOW"]) / total, 3)})
        return to_jsonable({"branch": br, "date_from": start, "date_to": end, "days": days, "counters": [
            {**c, "average_service_minutes": round(c["service_seconds"] / c["served"] / 60, 1) if c["served"] else None}
            for c in sorted(counters.values(), key=lambda c: c["counter"])]})

    # ---- notifications --------------------------------------------------------------------
    def list_notifications(self, actor: Actor, unread_only=False, limit=None) -> dict:
        auth.require_active(actor)
        n = v.positive_int(limit, "limit", default=20, maximum=100)
        items = []
        for recipient in actor.recipient_keys:
            if unread_only:
                items += self.repo.query(f"{recipient}#UNREAD", index="gsi2", newest_first=True, limit=n)
            else:
                items += self.repo.query(recipient, index="gsi1", sk_prefix="NOTIFICATION#", newest_first=True, limit=n)
        items.sort(key=lambda i: i["created_at"], reverse=True)
        return {"notifications": to_jsonable(items[:n])}

    def mark_notification_read(self, actor: Actor, notification_id) -> dict:
        auth.require_active(actor)
        note = self._require("NOTIFICATION", notification_id, "notification")
        if note["recipient"] not in actor.recipient_keys:
            raise Forbidden("This notification is not yours")
        if note["status"] == "READ":
            return {"notification_id": note["notification_id"], "status": "READ"}
        txn = self.repo.txn().update(
            key("NOTIFICATION", note["notification_id"]),
            "SET #s = :s, updated_at = :now, read_at = :now, gsi2pk = :g2",
            {":s": "READ", ":now": now_iso(), ":g2": f"{note['recipient']}#READ"}, names={"#s": "status"})
        txn.commit("Could not update the notification")
        return {"notification_id": note["notification_id"], "status": "READ"}

    # ---- administration portal: dashboard, reports, settings -----------------------------------
    def admin_dashboard(self, actor: Actor, branch=None) -> dict:
        """Counts for the portal home page. Staff agents see only their own scope."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        br = (v.code(branch, "branch", required=False) or "MAIN").upper()
        by_status = {s: {t: 0 for t in APP_TYPES} for s in APP_STATUSES}
        payment_due = 0
        for s in APP_STATUSES:
            for a in self._scoped_applications(actor, s):
                by_status[s][app_type(a)] = by_status[s].get(app_type(a), 0) + 1
                payment_due += a.get("status") == "APPROVED" and a.get("payment_status") in ("PENDING", "FAILED", "DUE")
        open_states = ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED")
        tasks = self.list_tasks(actor)["tasks"]
        result = {
            "scope": "ALL" if actor.is_admin else "DEPARTMENT_AND_ASSIGNED", "department": actor.department,
            "applications_by_status": by_status,
            "open_renewal_requests": sum(by_status[s]["RENEWAL"] for s in open_states),
            "open_new_document_requests": sum(by_status[s]["GENERAL"] + by_status[s]["NEW_ISSUANCE"]
                                              for s in open_states),
            "open_new_issuance_requests": sum(by_status[s]["NEW_ISSUANCE"] for s in open_states),
            "payments_due": payment_due, "open_tasks": len(tasks),
            "unassigned_open_requests": sum(1 for s in open_states for a in self._scoped_applications(actor, s)
                                            if not a.get("assignee")),
            "walkins_waiting": len(self.repo.query_all(f"QUEUE#{br}#{today().isoformat()}#WAITING", index="gsi2")),
            "branch": br,
            "documents_expiring_30_days": len(self.list_expiring_documents(actor, within_days=30)["documents"]),
        }
        if actor.is_admin:
            staff = self.list_staff(actor)["staff"]
            result["staff"] = {"active": sum(1 for u in staff if u.get("status") == "ACTIVE"),
                               "inactive": sum(1 for u in staff if u.get("status") != "ACTIVE"),
                               "over_capacity": sum(1 for u in staff if u.get("over_capacity"))}
            result["payments_pending_confirmation"] = len(self.repo.query_all("PAYMENT#STATUS#PENDING", index="gsi2"))
        return to_jsonable(result)

    def dashboard_analytics(self, actor: Actor, date_from=None, date_to=None, department=None, document_type=None,
                            application_type=None, status=None) -> dict:
        """ADMIN only. KPIs, chart series and recent applications, computed from the stored records.

        Filters: the date range applies to application submission dates, payment dates and citizen
        registrations; department, document type and application type apply to applications, tasks
        and payments (through their application); status applies to applications. Received payments
        (money actually paid) are reported separately from outstanding and expected amounts.
        """
        auth.require_human_staff(actor, ADMIN)
        start = v.iso_date(date_from, "date_from", required=False)
        end = v.iso_date(date_to, "date_to", required=False)
        if start and end and start > end:
            raise ValidationError("date_from must be on or before date_to")
        dept = v.text(department, "department", max_len=100, required=False)
        dtype = v.choice(document_type, "document_type", config.document_type_codes(), required=False)
        atype = v.choice(application_type, "application_type", APP_TYPES, required=False)
        st = v.choice(status, "status", APP_STATUSES, required=False)

        def in_range(day):
            day = str(day or "")[:10]
            return bool(day) and (not start or day >= start) and (not end or day <= end)

        def dept_ok(value):
            return not dept or str(value or "").casefold() == dept.casefold()

        # ---- load records -----------------------------------------------------------------------
        all_docs = self.repo.query_all("DOCUMENT_EXPIRY", index="gsi2", max_items=10000)
        doc_types = {d["document_id"]: d.get("document_type") for d in all_docs}
        apps_all = [a for s in APP_STATUSES for a in self.repo.query_all(f"APPLICATION#STATUS#{s}", index="gsi2",
                                                                          max_items=10000)]
        for a in apps_all:
            a["_date"] = str(a.get("submitted_date") or a.get("created_at", ""))[:10]
            a["_doc_type"] = doc_types.get(a.get("document_id")) or doc_types.get(a.get("issued_document_id"))
        by_id = {a["application_id"]: a for a in apps_all}

        def app_ok(a, check_status=True, check_date=True):
            return ((not check_date or in_range(a["_date"]) or not (start or end)) and dept_ok(a.get("department"))
                    and (not atype or app_type(a) == atype)
                    and (not dtype or a["_doc_type"] == dtype)
                    and (not check_status or not st or a.get("status") == st))

        apps = [a for a in apps_all if app_ok(a)]
        current_docs = [d for d in all_docs if d.get("status") not in SUPERSEDED_STATUSES
                        and (not dtype or d.get("document_type") == dtype)]
        citizens = self.repo.query_all("CITIZEN#STATUS#ACTIVE", index="gsi2", max_items=10000)
        staff = [u for u in self.repo.query_all(f"ROLE#{STAFF_AGENT}", index="gsi2", max_items=1000)
                 if dept_ok(u.get("department"))]
        open_tasks = [t for s in ("OPEN", "IN_PROGRESS") for t in self.repo.query_all(f"TASK#STATUS#{s}", index="gsi2",
                                                                                      max_items=10000)]
        open_tasks = [t for t in open_tasks if t.get("application_id") in by_id
                      and app_ok(by_id[t["application_id"]], check_status=False, check_date=False)]

        def pay_ok(p, day_field):
            app = by_id.get(p.get("application_id"))
            return (app is not None and app_ok(app, check_status=False, check_date=False)
                    and (not (start or end) or in_range(p.get(day_field) or p.get("created_at"))))
        received = [p for p in self.repo.query_all("PAYMENT#STATUS#PAID", index="gsi2", max_items=10000)
                    if pay_ok(p, "paid_at")]
        refunded = [p for p in self.repo.query_all("PAYMENT#STATUS#REFUNDED", index="gsi2", max_items=10000)
                    if pay_ok(p, "refunded_at")]

        def fee(a):
            return Decimal(str(a.get("fee") or 0))
        open_apps = [a for a in apps_all if app_ok(a, check_status=False)]
        outstanding = [a for a in open_apps if a.get("status") == "APPROVED"
                       and a.get("payment_status") in self.AWAITING and fee(a) > 0]
        expected = [a for a in open_apps if a.get("status") in ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED")
                    and fee(a) > 0]

        def totals(rows, amount):
            out = {}
            for r in rows:
                cur = r.get("currency") or "CURRENCY_NOT_CONFIGURED"
                count, total = out.get(cur, (0, Decimal("0")))
                out[cur] = (count + 1, total + amount(r))
            return [{"currency": c, "count": n, "total": t} for c, (n, t) in sorted(out.items())]

        # ---- KPIs ---------------------------------------------------------------------------------
        # Expired / expiring by date, also while a renewal is open (superseded and revoked are excluded).
        current_docs = [d for d in current_docs if d.get("status") not in ("REVOKED", "INVALID")]

        def by_date(d):
            try:
                days = (date.fromisoformat(str(d.get("expiry_date"))) - today()).days
            except ValueError:
                return "UNKNOWN"
            return "EXPIRED" if days < 0 else "EXPIRING_SOON" if days <= config.expiring_soon_days() else "VALID"
        display = [by_date(d) for d in current_docs]
        unassigned = [a for a in open_apps if a.get("status") in OPEN_STATUSES and not a.get("assignee")]
        kpis = {
            "citizens_total": len(citizens),
            "citizens_registered_in_range": sum(1 for c in citizens if in_range(c.get("created_at"))),
            "active_staff_agents": sum(1 for u in staff if u.get("status") == "ACTIVE"),
            "documents_total": len(current_docs),
            "documents_expired": display.count("EXPIRED"),
            "documents_expiring_soon": display.count("EXPIRING_SOON"),
            "new_renewal_requests": sum(1 for a in apps if a.get("status") == "SUBMITTED"
                                        and a.get("application_type") == "RENEWAL"),
            "new_issuance_requests": sum(1 for a in apps if a.get("status") == "SUBMITTED"
                                         and app_type(a) == "NEW_ISSUANCE"),
            "new_other_requests": sum(1 for a in apps if a.get("status") == "SUBMITTED" and app_type(a) == "GENERAL"),
            "unassigned_tasks": len(unassigned),
            "assigned_tasks": len(open_tasks),
            "approved_applications": sum(1 for a in apps if a.get("status") == "APPROVED"),
            "rejected_applications": sum(1 for a in apps if a.get("status") == "REJECTED"),
            "completed_applications": sum(1 for a in apps if a.get("status") in ("COMPLETED", "ISSUED")),
        }
        revenue = {
            "received": totals(received, lambda p: Decimal(str(p.get("amount") or 0))),
            "refunded": totals(refunded, lambda p: Decimal(str(p.get("amount") or 0))),
            "outstanding_approved": totals(outstanding, fee),
            "expected_pending": totals(expected, fee),
            "note": "Received is money actually paid (simulated test gateway in the workshop). Outstanding and "
                    "expected are amounts not yet received and are not revenue.",
        }

        # ---- charts -------------------------------------------------------------------------------
        monthly_apps = {}
        for a in apps:
            month = a["_date"][:7] or "UNKNOWN"
            row = monthly_apps.setdefault(month, {"month": month, **{t: 0 for t in APP_TYPES}})
            row[app_type(a)] = row.get(app_type(a), 0) + 1
        monthly_pay = {}
        for p in received:
            month = str(p.get("paid_at") or p.get("created_at", ""))[:7]
            cur = p.get("currency") or "CURRENCY_NOT_CONFIGURED"
            row = monthly_pay.setdefault(month, {"month": month})
            row[cur] = row.get(cur, Decimal("0")) + Decimal(str(p.get("amount") or 0))
        status_dist = {}
        for a in apps:
            status_dist[a.get("status")] = status_dist.get(a.get("status"), 0) + 1
        type_dist = {}
        for d, shown in zip(current_docs, display):
            row = type_dist.setdefault(d.get("document_type"), {"document_type": d.get("document_type"), "total": 0,
                                                                "EXPIRED": 0, "EXPIRING_SOON": 0})
            row["total"] += 1
            if shown in ("EXPIRED", "EXPIRING_SOON"):
                row[shown] += 1
        workload = []
        for u in staff:
            mine = [t for t in open_tasks if t.get("assignee_id") == u["user_id"]]
            workload.append({"staff_id": u.get("staff_id"), "name": u.get("full_name") or u.get("email"),
                             "department": u.get("department"), "status": u.get("status"),
                             "open_tasks": sum(1 for t in mine if t.get("status") == "OPEN"),
                             "in_progress_tasks": sum(1 for t in mine if t.get("status") == "IN_PROGRESS"),
                             "workload_capacity": u.get("workload_capacity")})
        recent = sorted(apps, key=lambda a: a.get("submitted_at") or a.get("created_at", ""), reverse=True)[:25]
        self.repo.put_best_effort([self._audit(actor, "REPORT_VIEW", "DASHBOARD", "analytics", {
            "filters": {k: val for k, val in {"date_from": start, "date_to": end, "department": dept,
                                              "document_type": dtype, "application_type": atype,
                                              "status": st}.items() if val}})])
        return to_jsonable({
            "generated_at": now_iso(),
            "filters": {"date_from": start, "date_to": end, "department": dept, "document_type": dtype,
                        "application_type": atype, "status": st},
            "kpis": kpis, "revenue": revenue,
            "charts": {
                "monthly_applications": [monthly_apps[m] for m in sorted(monthly_apps)],
                "monthly_payments_received": [monthly_pay[m] for m in sorted(monthly_pay)],
                "status_distribution": [{"status": s, "count": c} for s, c in sorted(status_dist.items())],
                "document_types": sorted(type_dist.values(), key=lambda r: r["document_type"] or ""),
                "staff_workload": workload,
            },
            "recent_applications": [{k: a.get(k) for k in (
                "application_id", "citizen_id", "service_name", "service_id", "application_type", "department",
                "status", "payment_status", "assignee", "submitted_date", "fee", "currency")}
                | {"document_type": a["_doc_type"]} for a in recent],
            "demonstration_data": config.service_data_is_demo(),
        })

    def admin_report(self, actor: Actor) -> dict:
        """ADMIN only. Aggregates for the Reports page (applications, payments, documents, workload)."""
        auth.require_role(actor, ADMIN)
        apps = [a for s in APP_STATUSES for a in self.repo.query_all(f"APPLICATION#STATUS#{s}", index="gsi2")]
        by_status_type, by_department, by_service = {}, {}, {}
        for a in apps:
            key_ = (a.get("status"), app_type(a))
            by_status_type[key_] = by_status_type.get(key_, 0) + 1
            dept = a.get("department") or "NOT_CONFIGURED"
            by_department[dept] = by_department.get(dept, 0) + 1
            sid = a.get("service_id") or "UNKNOWN"
            by_service[sid] = by_service.get(sid, 0) + 1
        payments = {}
        for st in v.PAYMENT_STATUSES:
            for p in self.repo.query_all(f"PAYMENT#STATUS#{st}", index="gsi2"):
                k = (st, p.get("currency") or "CURRENCY_NOT_CONFIGURED")
                count, total = payments.get(k, (0, Decimal("0")))
                payments[k] = (count + 1, total + Decimal(str(p.get("amount", 0))))
        expiring = {d: len(self.list_expiring_documents(actor, within_days=d)["documents"]) for d in (30, 60, 90)}
        staff = self.list_staff(actor)["staff"]
        return to_jsonable({
            "generated_at": now_iso(), "total_applications": len(apps),
            "applications_by_status_and_type": [{"status": s, "application_type": t, "count": c}
                                                for (s, t), c in sorted(by_status_type.items())],
            "applications_by_department": [{"department": d, "count": c} for d, c in sorted(by_department.items())],
            "applications_by_service": [{"service_id": s, "count": c} for s, c in sorted(by_service.items())],
            "payments": [{"status": s, "currency": cur, "count": c, "total": t}
                         for (s, cur), (c, t) in sorted(payments.items())],
            "documents_expiring": [{"within_days": d, "count": c} for d, c in expiring.items()],
            "staff_workload": [{"staff_id": u.get("staff_id"), "name": u.get("full_name"), "email": u.get("email"),
                                "department": u.get("department"), "status": u.get("status"),
                                "open_tasks": u["open_tasks"], "workload_capacity": u.get("workload_capacity")}
                               for u in staff],
            "demonstration_data": config.service_data_is_demo(),
        })

    def get_settings(self, actor: Actor) -> dict:
        auth.require_role(actor, ADMIN)
        return {"expiring_soon_days": config.expiring_soon_days(), "reminder_days": list(config.reminder_days()),
                "service_data_is_demo": config.service_data_is_demo(), "departments": config.departments(),
                "auto_assign_on_submit": config.auto_assign_on_submit(),
                "staff_can_register_citizens": config.staff_can_register_citizens(),
                "invalidate_on_death": list(config.invalidate_on_death_types()),
                "document_types": config.document_types(),
                "sources": {"renewal_settings": config.source("renewal_settings"),
                            "departments": config.source("departments"),
                            "document_types": config.source("document_types")},
                "legacy_open_access": config.legacy_open_access()}

    def update_settings(self, actor: Actor, expiring_soon_days=None, reminder_days=None, service_data_is_demo=None,
                        departments=None, auto_assign_on_submit=None, staff_can_register_citizens=None,
                        invalidate_on_death=None) -> dict:
        """ADMIN only. Writes the two portal-editable SSM parameters; every change is audited."""
        auth.require_human_staff(actor, ADMIN)
        before = self.get_settings(actor)
        changes = {}
        if any(x is not None for x in (expiring_soon_days, reminder_days, service_data_is_demo, auto_assign_on_submit,
                                       staff_can_register_citizens, invalidate_on_death)):
            if config.source("renewal_settings") == "environment":
                raise Conflict("Renewal settings are set by Lambda environment variables and cannot be changed here")
            soon = v.positive_int(expiring_soon_days, "expiring_soon_days", default=before["expiring_soon_days"],
                                  maximum=3650)
            if reminder_days is not None and (not isinstance(reminder_days, list) or len(reminder_days) > 10):
                raise ValidationError("reminder_days must be a list of at most 10 numbers")
            reminders = sorted({v.positive_int(d, "reminder_days item", default=None, maximum=3650)
                                for d in (reminder_days or before["reminder_days"])}, reverse=True)
            demo = before["service_data_is_demo"] if service_data_is_demo is None else \
                str(service_data_is_demo).lower() in ("true", "1", "yes")
            auto = before["auto_assign_on_submit"] if auto_assign_on_submit is None else \
                str(auto_assign_on_submit).lower() in ("true", "1", "yes")
            register = before["staff_can_register_citizens"] if staff_can_register_citizens is None else \
                str(staff_can_register_citizens).lower() in ("true", "1", "yes")
            if invalidate_on_death is not None and not isinstance(invalidate_on_death, list):
                raise ValidationError("invalidate_on_death must be a list of document types")
            invalidate = before["invalidate_on_death"] if invalidate_on_death is None else sorted(
                {v.choice(t, "invalidate_on_death item", config.document_type_codes()) for t in invalidate_on_death})
            value = {"expiring_soon_days": soon, "reminder_days": reminders, "service_data_is_demo": demo,
                     "auto_assign_on_submit": auto, "staff_can_register_citizens": register,
                     "invalidate_on_death": invalidate}
            changes["renewal_settings"] = value
        if departments is not None:
            if not isinstance(departments, list) or len(departments) > 50:
                raise ValidationError("departments must be a list of at most 50 names")
            changes["departments"] = sorted({v.text(d, "department", max_len=100) for d in departments if str(d).strip()})
        if not changes:
            raise ValidationError("Provide at least one setting to change")
        try:
            for name, value in changes.items():
                config.put(name, json.dumps(value, ensure_ascii=False))
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("AccessDeniedException", "AccessDenied"):
                raise Forbidden("The backend role may not change SSM parameters. Set them with the AWS CLI: "
                                + "; ".join(f"/app/workshop/govease/{n.replace('_', '-')}" for n in changes)) from None
            raise
        self.repo.put_best_effort([self._audit(actor, "UPDATE", "SETTINGS", name, {"to": json.dumps(val)})
                                   for name, val in changes.items()])
        return self.get_settings(actor)

    # ---- audit ----------------------------------------------------------------------------
    def query_audit_log(self, actor: Actor, entity_type=None, entity_id=None, by_actor_id=None, limit=None) -> dict:
        auth.require_role(actor, ADMIN)
        n = v.positive_int(limit, "limit", default=50, maximum=100)
        if entity_type and entity_id:
            et = v.code(entity_type, "entity_type").upper()
            items = self.repo.query(f"AUDIT#{et}#{v.code(entity_id, 'entity_id')}", newest_first=True, limit=n)
        elif by_actor_id:
            items = self.repo.query(f"ACTOR#{v.code(by_actor_id, 'by_actor_id')}", index="gsi3", newest_first=True, limit=n)
        else:
            raise ValidationError("Provide entity_type and entity_id, or by_actor_id")
        return {"entries": to_jsonable(items)}
