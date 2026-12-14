"""Citizen lifecycle: ACTIVE, SUSPENDED and DECEASED.

SUSPENDED is set and lifted by an administrator in the portal with a reason. A DECEASED status is
high impact: an administrator with lifecycle authority requests it with the date, an official
evidence reference, a reason and explicit confirmation, and a second authorized administrator
reviews it. Only then are the effects applied, in one transaction:
- identity documents of the configured types (Settings, "invalidate_on_death") become INVALID;
  other document types are not changed, because the rules differ between jurisdictions;
- renewal reminders stop for the citizen's current documents;
- open applications are put on hold for administrative review;
- new requests for the citizen are refused.
Nothing is deleted. A wrong registration is undone by a reviewed correction case, which restores
exactly what the original case changed. The AI agent cannot use any of this: every tool requires a
person signed in to the Administration Portal.
"""
from . import auth, config, validation as v
from .auth import ADMIN, Actor
from .common import Conflict, Forbidden, InvalidTransition, NotFound, ValidationError, new_id, now_iso, to_jsonable, today
from .repository import key, unique_key

CITIZEN_STATUSES = ("ACTIVE", "SUSPENDED", "DECEASED")
CASE_TYPES = ("DECEASED", "CORRECTION")
CASE_STATUSES = ("PENDING_REVIEW", "APPLIED", "REJECTED", "CORRECTED")
MAX_OPERATIONS = 100  # DynamoDB transaction limit


def _yes(value) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


class LifecycleMixin:
    # ---- checks used by the rest of the service ------------------------------------------------
    def _require_active_citizen(self, citizen_id) -> None:
        citizen = self.repo.get("CITIZEN", citizen_id) if citizen_id and self.repo.has_records else None
        status = (citizen or {}).get("status", "ACTIVE")
        if citizen and status != "ACTIVE":
            raise InvalidTransition(f"This citizen record is {status}. New requests cannot be submitted for it")

    @staticmethod
    def _require_not_held(app: dict) -> None:
        if app.get("admin_hold"):
            raise InvalidTransition("This request is on hold for administrative review "
                                    f"({app['admin_hold'].get('reason', 'ON_HOLD')})")

    def _lifecycle_authority(self, actor: Actor) -> dict:
        auth.require_human_staff(actor, ADMIN)
        user = self.repo.get("USER", actor.actor_id) or {}
        if not user.get("lifecycle_authority"):
            raise Forbidden("Only administrators authorized for citizen lifecycle decisions can do this")
        return user

    @staticmethod
    def _confirm(value, what: str) -> None:
        if not _yes(value):
            raise ValidationError(f"Explicit confirmation is required to {what}")

    @staticmethod
    def _long_text(value, field: str, minimum: int = 10, maximum: int = 500) -> str:
        text = v.text(value, field, max_len=maximum)
        if len(text) < minimum:
            raise ValidationError(f"{field} must be at least {minimum} characters")
        return text

    # ---- authority ----------------------------------------------------------------------------
    def set_lifecycle_authority(self, actor: Actor, user_id, granted, reason) -> dict:
        """An authorized administrator grants or removes lifecycle authority for another administrator."""
        self._lifecycle_authority(actor)
        target = self._require("USER", user_id, "user")
        if target["user_id"] == actor.actor_id:
            raise Forbidden("Administrators cannot change their own lifecycle authority")
        grant = _yes(granted)
        if grant and (target.get("role") != ADMIN or target.get("status") != "ACTIVE"):
            raise ValidationError("Lifecycle authority can be given only to active administrators")
        reason = self._long_text(reason, "reason", minimum=5, maximum=300)
        txn = self.repo.txn().update(key("USER", target["user_id"]), "SET lifecycle_authority = :g, updated_at = :now",
                                     {":g": grant, ":now": now_iso()})
        txn.put(self._audit(actor, "LIFECYCLE_AUTHORITY", "USER", target["user_id"],
                            {"granted": grant, "reason": reason}))
        txn.commit("Could not change the authority. Try again")
        return {"user_id": target["user_id"], "lifecycle_authority": grant}

    # ---- suspension -----------------------------------------------------------------------------
    def set_citizen_status(self, actor: Actor, citizen_id, status, reason, confirm=False) -> dict:
        """ADMIN in the portal: suspend a citizen record or make it active again. DECEASED is not set here."""
        auth.require_human_staff(actor, ADMIN)
        citizen = self._require("CITIZEN", citizen_id, "citizen")
        new = v.choice(status, "status", ("ACTIVE", "SUSPENDED"))
        current = citizen.get("status", "ACTIVE")
        if current == "DECEASED":
            raise InvalidTransition("A DECEASED status can be changed only through a reviewed correction")
        if current == new:
            raise InvalidTransition(f"The citizen record is already {new}")
        reason = self._long_text(reason, "reason")
        self._confirm(confirm, "change the citizen's status")
        ts = now_iso()
        entry = {"status": new, "at": ts, "by": actor.actor_id, "reason": reason}
        txn = self.repo.txn().update(
            key("CITIZEN", citizen["citizen_id"]),
            "SET #s = :s, gsi2pk = :g2, status_reason = :r, status_changed_at = :now, status_changed_by = :by, "
            "updated_at = :now, version = version + :one, "
            "status_history = list_append(if_not_exists(status_history, :empty), :entry)",
            {":s": new, ":g2": f"CITIZEN#STATUS#{new}", ":r": reason, ":now": ts, ":by": actor.actor_id, ":one": 1,
             ":empty": [], ":entry": [entry], ":v": citizen["version"]}, names={"#s": "status"}, condition="version = :v")
        txn.put(self._audit(actor, "STATUS_CHANGE", "CITIZEN", citizen["citizen_id"],
                            {"status": {"from": current, "to": new}, "reason": reason}))
        txn.put(self._notification(f"CITIZEN#{citizen['citizen_id']}", "CITIZEN_STATUS",
                                   "Your GovEase record was suspended. New requests cannot be submitted. Contact the "
                                   "Renewal Centre." if new == "SUSPENDED" else
                                   "Your GovEase record is active again.", citizen["citizen_id"]))
        txn.commit("The citizen record was changed by someone else. Reload and retry")
        return {"citizen_id": citizen["citizen_id"], "previous_status": current, "status": new}

    # ---- effects ----------------------------------------------------------------------------------
    def _deceased_effects(self, citizen_id: str) -> dict:
        from .service import OPEN_STATUSES, SUPERSEDED_STATUSES
        types = set(config.invalidate_on_death_types())
        docs = self.repo.query_all(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="DOCUMENT#", max_items=200)
        current = [d for d in docs if d.get("status") not in (*SUPERSEDED_STATUSES, "INVALID", "REVOKED")]
        invalidate = [d for d in current if d.get("document_type") in types]
        reminders = [d for d in current if not d.get("reminders_stopped")]
        apps = self.repo.query_all(f"CITIZEN#{citizen_id}", index="gsi1", sk_prefix="APPLICATION#", max_items=200)
        hold = [a for a in apps if a.get("status") in OPEN_STATUSES and not a.get("on_hold")]
        return {"invalidate": invalidate, "reminders": reminders, "hold": hold, "kept": [
            d for d in current if d.get("document_type") not in types], "rule_document_types": sorted(types)}

    def _effects_summary(self, effects: dict) -> dict:
        doc = lambda d: {"document_id": d["document_id"], "document_type": d.get("document_type"),  # noqa: E731
                         "masked_number": self.mask_number(d.get("document_number")), "status": d.get("status")}
        return {"documents_to_invalidate": [doc(d) for d in effects["invalidate"]],
                "documents_kept": [doc(d) for d in effects["kept"]],
                "reminders_stopped": [d["document_id"] for d in effects["reminders"]],
                "applications_to_hold": [{"application_id": a["application_id"], "status": a.get("status"),
                                          "application_type": a.get("application_type")} for a in effects["hold"]],
                "rule_document_types": effects["rule_document_types"]}

    def lifecycle_overview(self, actor: Actor, citizen_id) -> dict:
        """ADMIN: the citizen's status, cases, and what a DECEASED registration would change now."""
        auth.require_human_staff(actor, ADMIN)
        citizen = self._require("CITIZEN", citizen_id, "citizen")
        cases = self.repo.query(f"CITIZEN#{citizen['citizen_id']}", index="gsi1", sk_prefix="LIFECYCLE#",
                                newest_first=True, limit=50)
        user = self.repo.get("USER", actor.actor_id) or {}
        self._audit_view(actor, "CITIZEN", citizen["citizen_id"])
        return to_jsonable({
            "citizen": {k: citizen.get(k) for k in ("citizen_id", "full_name", "status", "status_reason",
                                                    "date_of_death", "date_of_birth", "status_history",
                                                    "deceased_case_id", "demonstration_record")},
            "national_id_masked": self.mask_number(citizen.get("national_id")),
            "cases": cases, "preview": self._effects_summary(self._deceased_effects(citizen["citizen_id"])),
            "you_have_lifecycle_authority": bool(user.get("lifecycle_authority"))})

    # ---- cases ----------------------------------------------------------------------------------
    def _other_authorities(self, actor: Actor) -> list:
        return [u["user_id"] for u in self.repo.query_all(f"ROLE#{ADMIN}", index="gsi2", max_items=500)
                if u.get("lifecycle_authority") and u.get("status") == "ACTIVE" and u["user_id"] != actor.actor_id]

    def _new_case(self, actor: Actor, citizen: dict, case_type: str, fields: dict) -> dict:
        cid, ts, case_id = citizen["citizen_id"], now_iso(), new_id("LIFECYCLE")
        case = self._base("LIFECYCLE", case_id, case_id=case_id, case_type=case_type, citizen_id=cid,
                          status="PENDING_REVIEW", requested_by=actor.actor_id, requested_at=ts,
                          citizen_status_at_request=citizen.get("status", "ACTIVE"), **fields)
        case.update(gsi1pk=f"CITIZEN#{cid}", gsi1sk=f"LIFECYCLE#{ts}", gsi2pk="LIFECYCLE#STATUS#PENDING_REVIEW",
                    gsi2sk=ts)
        txn = self.repo.txn().put(case).put({**unique_key("LIFECYCLE_PENDING", cid), "case_id": case_id})
        txn.put(self._audit(actor, "LIFECYCLE_REQUEST", "CITIZEN", cid, {"case_id": case_id, "case_type": case_type,
                                                                         **fields}))
        for reviewer in self._other_authorities(actor):
            txn.put(self._notification(f"USER#{reviewer}", "LIFECYCLE_REVIEW",
                                       f"A {case_type.lower()} status request for citizen {cid} needs a second "
                                       "authorized review.", case_id))
        txn.commit("A lifecycle request is already waiting for review for this citizen")
        return to_jsonable({k: val for k, val in case.items() if not k.startswith("gsi") and k not in ("pk", "sk")})

    def request_deceased_status(self, actor: Actor, citizen_id, date_of_death, evidence_reference, reason,
                                confirm=False) -> dict:
        """Authorized administrator: ask for a verified DECEASED status. Nothing changes until a second
        authorized administrator approves it."""
        self._lifecycle_authority(actor)
        citizen = self._require("CITIZEN", citizen_id, "citizen")
        if citizen.get("status") == "DECEASED":
            raise InvalidTransition("The citizen record is already DECEASED")
        dod = v.iso_date(date_of_death, "date_of_death")
        if dod > today().isoformat():
            raise ValidationError("date_of_death cannot be in the future")
        if citizen.get("date_of_birth") and dod < str(citizen["date_of_birth"]):
            raise ValidationError("date_of_death cannot be before the date of birth")
        evidence = self._long_text(evidence_reference, "evidence_reference", minimum=3, maximum=120)
        reason = self._long_text(reason, "reason")
        self._confirm(confirm, "request a DECEASED status")
        preview = self._effects_summary(self._deceased_effects(citizen["citizen_id"]))
        return self._new_case(actor, citizen, "DECEASED", {
            "date_of_death": dod, "evidence_reference": evidence, "reason": reason, "preview": preview})

    def request_status_correction(self, actor: Actor, citizen_id, evidence_reference, reason, confirm=False) -> dict:
        """Authorized administrator: ask to undo a DECEASED status registered in error (second review needed)."""
        self._lifecycle_authority(actor)
        citizen = self._require("CITIZEN", citizen_id, "citizen")
        if citizen.get("status") != "DECEASED" or not citizen.get("deceased_case_id"):
            raise InvalidTransition("Only a DECEASED status registered through a lifecycle case can be corrected "
                                    "here. Use the status change for suspensions")
        evidence = self._long_text(evidence_reference, "evidence_reference", minimum=3, maximum=120)
        reason = self._long_text(reason, "reason")
        self._confirm(confirm, "request a status correction")
        return self._new_case(actor, citizen, "CORRECTION", {
            "original_case_id": citizen["deceased_case_id"], "evidence_reference": evidence, "reason": reason})

    def list_lifecycle_cases(self, actor: Actor, status=None, citizen_id=None) -> dict:
        auth.require_human_staff(actor, ADMIN)
        if citizen_id:
            items = self.repo.query(f"CITIZEN#{v.code(citizen_id, 'citizen_id')}", index="gsi1",
                                    sk_prefix="LIFECYCLE#", newest_first=True, limit=50)
        else:
            st = v.choice(status, "status", CASE_STATUSES, default="PENDING_REVIEW")
            items = self.repo.query_all(f"LIFECYCLE#STATUS#{st}", index="gsi2", max_items=200)
        for item in items:
            item["full_name"] = (self.repo.get("CITIZEN", item["citizen_id"]) or {}).get("full_name")
        return {"cases": to_jsonable(items)}

    def review_lifecycle_case(self, actor: Actor, case_id, approve, confirm=False, note=None) -> dict:
        """A second authorized administrator approves (then the effects are applied) or rejects a case."""
        self._lifecycle_authority(actor)
        case = self._require("LIFECYCLE", case_id, "lifecycle case")
        if case["status"] != "PENDING_REVIEW":
            raise InvalidTransition(f"This case is {case['status']}")
        if case["requested_by"] == actor.actor_id:
            raise Forbidden("A different authorized administrator must review this request")
        note = v.text(note, "note", max_len=500, required=False)
        if not _yes(approve):
            if not note or len(note) < 10:
                raise ValidationError("A note of at least 10 characters is required to reject the request")
            ts = now_iso()
            txn = self.repo.txn().update(
                key("LIFECYCLE", case["case_id"]), "SET #s = :s, gsi2pk = :g2, reviewed_by = :by, reviewed_at = :now, "
                "review_note = :n, updated_at = :now", {":s": "REJECTED", ":g2": "LIFECYCLE#STATUS#REJECTED",
                                                        ":by": actor.actor_id, ":now": ts, ":n": note,
                                                        ":p": "PENDING_REVIEW"},
                names={"#s": "status"}, condition="#s = :p")
            txn.delete(unique_key("LIFECYCLE_PENDING", case["citizen_id"]))
            txn.put(self._audit(actor, "LIFECYCLE_REVIEW", "CITIZEN", case["citizen_id"],
                                {"case_id": case["case_id"], "approved": False, "note": note}))
            txn.put(self._notification(f"USER#{case['requested_by']}", "LIFECYCLE_REVIEWED",
                                       f"Your {case['case_type'].lower()} request for citizen {case['citizen_id']} "
                                       f"was rejected: {note}", case["case_id"]))
            txn.commit("The case changed. Reload and retry")
            return {"case_id": case["case_id"], "status": "REJECTED"}
        self._confirm(confirm, "apply this lifecycle decision")
        if case["case_type"] == "DECEASED":
            return self._apply_deceased(actor, case, note)
        return self._apply_correction(actor, case, note)

    def _close_case(self, txn, actor: Actor, case: dict, note, effects: dict | None = None) -> None:
        ts = now_iso()
        sets = "SET #s = :s, gsi2pk = :g2, reviewed_by = :by, reviewed_at = :now, updated_at = :now"
        values = {":s": "APPLIED", ":g2": "LIFECYCLE#STATUS#APPLIED", ":by": actor.actor_id, ":now": ts,
                  ":p": "PENDING_REVIEW"}
        if note:
            sets += ", review_note = :n"
            values[":n"] = note
        if effects is not None:
            sets += ", effects = :e"
            values[":e"] = effects
        txn.update(key("LIFECYCLE", case["case_id"]), sets, values, names={"#s": "status"}, condition="#s = :p")
        txn.delete(unique_key("LIFECYCLE_PENDING", case["citizen_id"]))

    def _apply_deceased(self, actor: Actor, case: dict, note) -> dict:
        cid, ts = case["citizen_id"], now_iso()
        citizen = self._require("CITIZEN", cid, "citizen")
        if citizen.get("status") == "DECEASED":
            raise Conflict("The citizen record is already DECEASED")
        effects = self._deceased_effects(cid)
        invalid_ids = {d["document_id"] for d in effects["invalidate"]}
        operations = 6 + 2 * len(effects["reminders"]) + 3 * len(effects["hold"])
        if operations > MAX_OPERATIONS:
            raise ValidationError("This citizen has too many open records to update at once. Contact support")
        txn = self.repo.txn()
        entry = {"status": "DECEASED", "at": ts, "by": actor.actor_id, "case_id": case["case_id"]}
        txn.update(key("CITIZEN", cid),
                   "SET #s = :s, gsi2pk = :g2, date_of_death = :d, deceased_case_id = :c, previous_status = :prev, "
                   "status_changed_at = :now, status_changed_by = :by, updated_at = :now, version = version + :one, "
                   "status_history = list_append(if_not_exists(status_history, :empty), :entry)",
                   {":s": "DECEASED", ":g2": "CITIZEN#STATUS#DECEASED", ":d": case["date_of_death"],
                    ":c": case["case_id"], ":prev": citizen.get("status", "ACTIVE"), ":now": ts, ":by": actor.actor_id,
                    ":one": 1, ":empty": [], ":entry": [entry], ":v": citizen["version"]},
                   names={"#s": "status"}, condition="version = :v")
        for d in effects["reminders"]:
            if d["document_id"] in invalid_ids:
                txn.update(key("DOCUMENT", d["document_id"]),
                           "SET #s = :s, invalidated_reason = :r, invalidated_case_id = :c, invalidated_at = :now, "
                           "status_before_invalidation = :prev, reminders_stopped = :t, reminders_stopped_case_id = :c, "
                           "updated_at = :now", {":s": "INVALID", ":r": "HOLDER_DECEASED", ":c": case["case_id"],
                                                 ":now": ts, ":prev": d["status"], ":t": True},
                           names={"#s": "status"}, condition="#s = :prev")
                txn.put(self._audit(actor, "STATUS_CHANGE", "DOCUMENT", d["document_id"], {
                    "status": {"from": d["status"], "to": "INVALID"}, "reason": "HOLDER_DECEASED",
                    "case_id": case["case_id"]}))
            else:
                txn.update(key("DOCUMENT", d["document_id"]),
                           "SET reminders_stopped = :t, reminders_stopped_case_id = :c, updated_at = :now",
                           {":t": True, ":c": case["case_id"], ":now": ts})
        hold = {"reason": "CITIZEN_DECEASED", "case_id": case["case_id"], "at": ts, "by": actor.actor_id}
        for a in effects["hold"]:
            txn.update({"application_id": a["application_id"]}, "SET admin_hold = :h, updated_at = :now",
                       {":h": hold, ":now": ts}, table=self.repo.applications_name,
                       condition="attribute_exists(application_id)")
            txn.update(key("APPLICATION", a["application_id"]), "SET on_hold = :t, hold_case_id = :c, updated_at = :now",
                       {":t": True, ":c": case["case_id"], ":now": ts})
            if a.get("assignee"):
                txn.put(self._notification(f"USER#{a['assignee']}", "APPLICATION_ON_HOLD",
                                           f"Application {a['application_id']} is on hold for administrative review.",
                                           a["application_id"]))
        summary = {"invalidated_documents": sorted(invalid_ids),
                   "reminders_stopped": [d["document_id"] for d in effects["reminders"]],
                   "held_applications": [a["application_id"] for a in effects["hold"]],
                   "rule_document_types": effects["rule_document_types"]}
        self._close_case(txn, actor, case, note, summary)
        txn.put(self._audit(actor, "DECEASED_REGISTERED", "CITIZEN", cid, {
            "case_id": case["case_id"], "requested_by": case["requested_by"], "date_of_death": case["date_of_death"],
            "evidence_reference": case["evidence_reference"], **summary}))
        txn.commit("The citizen, a document or an application changed. Reload and retry")
        return {"case_id": case["case_id"], "status": "APPLIED", "citizen_status": "DECEASED", **summary}

    def _apply_correction(self, actor: Actor, case: dict, note) -> dict:
        cid, ts = case["citizen_id"], now_iso()
        citizen = self._require("CITIZEN", cid, "citizen")
        original = self._require("LIFECYCLE", case["original_case_id"], "lifecycle case")
        if citizen.get("status") != "DECEASED" or citizen.get("deceased_case_id") != original["case_id"]:
            raise Conflict("The citizen record no longer matches the case being corrected")
        effects = original.get("effects") or {}
        restore = citizen.get("previous_status") or "ACTIVE"
        txn = self.repo.txn()
        entry = {"status": restore, "at": ts, "by": actor.actor_id, "case_id": case["case_id"], "correction": True}
        txn.update(key("CITIZEN", cid),
                   "SET #s = :s, gsi2pk = :g2, corrected_by_case_id = :c, status_changed_at = :now, "
                   "status_changed_by = :by, updated_at = :now, version = version + :one, "
                   "status_history = list_append(if_not_exists(status_history, :empty), :entry) "
                   "REMOVE date_of_death, deceased_case_id, previous_status",
                   {":s": restore, ":g2": f"CITIZEN#STATUS#{restore}", ":c": case["case_id"], ":now": ts,
                    ":by": actor.actor_id, ":one": 1, ":empty": [], ":entry": [entry], ":v": citizen["version"]},
                   names={"#s": "status"}, condition="version = :v")
        restored, reminders, released = [], [], []
        for doc_id in sorted(set(effects.get("invalidated_documents", [])) | set(effects.get("reminders_stopped", []))):
            doc = self.repo.get("DOCUMENT", doc_id) or {}
            sets, removes, values = ["updated_at = :now"], [], {":now": ts}
            if doc.get("status") == "INVALID" and doc.get("invalidated_case_id") == original["case_id"]:
                sets += ["#s = :s", "invalidation_corrected_by_case_id = :c"]
                values.update({":s": doc.get("status_before_invalidation") or "ACTIVE", ":c": case["case_id"]})
                removes += ["invalidated_reason", "invalidated_case_id", "status_before_invalidation"]
                restored.append(doc_id)
                txn.put(self._audit(actor, "STATUS_CHANGE", "DOCUMENT", doc_id, {
                    "status": {"from": "INVALID", "to": values[":s"]}, "reason": "LIFECYCLE_CORRECTION",
                    "case_id": case["case_id"]}))
            if doc.get("reminders_stopped_case_id") == original["case_id"]:
                removes += ["reminders_stopped", "reminders_stopped_case_id"]
                reminders.append(doc_id)
            if len(sets) > 1 or removes:
                txn.update(key("DOCUMENT", doc_id), "SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes)
                                                                                 if removes else ""),
                           values, names={"#s": "status"} if "#s = :s" in sets else None)
        for aid in effects.get("held_applications", []):
            app = self.repo.get_application(aid) or {}
            if (app.get("admin_hold") or {}).get("case_id") != original["case_id"]:
                continue  # already closed or held by something else
            txn.update({"application_id": aid}, "SET updated_at = :now, hold_released = :r REMOVE admin_hold",
                       {":now": ts, ":r": {"case_id": case["case_id"], "at": ts, "by": actor.actor_id}},
                       table=self.repo.applications_name, condition="attribute_exists(application_id)")
            txn.update(key("APPLICATION", aid), "SET updated_at = :now REMOVE on_hold, hold_case_id", {":now": ts})
            released.append(aid)
        txn.update(key("LIFECYCLE", original["case_id"]),
                   "SET #s = :s, gsi2pk = :g2, corrected_by_case_id = :c, updated_at = :now",
                   {":s": "CORRECTED", ":g2": "LIFECYCLE#STATUS#CORRECTED", ":c": case["case_id"], ":now": ts},
                   names={"#s": "status"})
        summary = {"restored_documents": restored, "reminders_restored": reminders, "released_applications": released}
        self._close_case(txn, actor, case, note, summary)
        txn.put(self._audit(actor, "STATUS_CORRECTED", "CITIZEN", cid, {
            "case_id": case["case_id"], "original_case_id": original["case_id"], "requested_by": case["requested_by"],
            "status": {"from": "DECEASED", "to": restore}, **summary}))
        txn.put(self._notification(f"CITIZEN#{cid}", "CITIZEN_STATUS",
                                   "Your GovEase record was corrected and is active again.", cid))
        if len(txn.ops) > MAX_OPERATIONS:
            raise ValidationError("Too many records to correct at once. Contact support")
        txn.commit("The citizen, a document or an application changed. Reload and retry")
        return {"case_id": case["case_id"], "status": "APPLIED", "citizen_status": restore, **summary}

    # ---- held requests ------------------------------------------------------------------------------
    def close_held_application(self, actor: Actor, application_id, reason, confirm=False) -> dict:
        """Authorized administrator: after review, cancel a request held because of a lifecycle case.
        The application, its history and any payment stay on record."""
        self._lifecycle_authority(actor)
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound(f"Application {application_id} was not found")
        if not app.get("admin_hold"):
            raise InvalidTransition("This request is not on hold")
        reason = self._long_text(reason, "reason")
        self._confirm(confirm, "close this request")
        ts, aid = now_iso(), app["application_id"]
        version = int(app.get("version", 0))
        entry = {"status": "CANCELLED", "at": ts, "by": actor.actor_id, "by_role": actor.role, "note": reason}
        txn = self.repo.txn()
        txn.update({"application_id": aid},
                   "SET #s = :s, updated_at = :now, version = :next, admin_hold.resolution = :res, "
                   "status_history = list_append(if_not_exists(status_history, :empty), :entry)",
                   {":s": "CANCELLED", ":now": ts, ":next": version + 1, ":res": {"action": "CLOSED", "at": ts,
                                                                                   "by": actor.actor_id, "reason": reason},
                    ":empty": [], ":entry": [entry], ":cur": app.get("status"), ":v": version},
                   names={"#s": "status"}, table=self.repo.applications_name,
                   condition="#s = :cur AND (attribute_not_exists(version) OR version = :v)")
        txn.update(key("APPLICATION", aid), "SET #s = :s, gsi2pk = :g2, gsi2sk = :now, updated_at = :now "
                   "REMOVE on_hold", {":s": "CANCELLED", ":g2": "APPLICATION#STATUS#CANCELLED", ":now": ts},
                   names={"#s": "status"})
        renewal = self.repo.get("RENEWAL", app["renewal_id"]) if app.get("renewal_id") else None
        if renewal and renewal.get("status") == "IN_PROGRESS":
            txn.update(key("RENEWAL", renewal["renewal_id"]),
                       "SET #s = :s, gsi2pk = :g2, closed_at = :now, updated_at = :now",
                       {":s": "CANCELLED", ":g2": "RENEWAL#STATUS#CANCELLED", ":now": ts}, names={"#s": "status"})
            txn.delete(unique_key("OPEN_RENEWAL", renewal["document_id"]))
            doc = self.repo.get("DOCUMENT", renewal["document_id"]) or {}
            previous = renewal.get("previous_document_status", "ACTIVE")
            if doc.get("status") == "RENEWAL_IN_PROGRESS":
                txn.update(key("DOCUMENT", doc["document_id"]), "SET #s = :s, updated_at = :now",
                           {":s": previous, ":now": ts}, names={"#s": "status"})
            elif doc.get("status") == "INVALID" and doc.get("status_before_invalidation") == "RENEWAL_IN_PROGRESS":
                txn.update(key("DOCUMENT", doc["document_id"]), "SET status_before_invalidation = :p, updated_at = :now",
                           {":p": previous, ":now": ts})
        for task in self.repo.query(f"APPLICATION#{aid}", index="gsi1", sk_prefix="TASK#", limit=100):
            if task.get("status") in ("OPEN", "IN_PROGRESS"):
                txn.update(key("TASK", task["task_id"]), "SET #s = :s, updated_at = :now, gsi2pk = :g2, gsi3sk = :g3",
                           {":s": "DONE", ":now": ts, ":g2": "TASK#STATUS#DONE",
                            ":g3": f"TASK#DONE#{task['created_at']}"}, names={"#s": "status"})
        txn.put(self._audit(actor, "DECISION", "APPLICATION", aid, {
            "status": {"from": app.get("status"), "to": "CANCELLED"}, "reason": reason,
            "hold_case_id": app["admin_hold"].get("case_id"), "channel": actor.channel}))
        txn.commit("The application changed. Reload and retry")
        return {"application_id": aid, "status": "CANCELLED"}
