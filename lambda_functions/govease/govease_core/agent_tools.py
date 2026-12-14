"""Tools for the GovEase AI agent (through the AgentCore Gateway) and the portals.

Every tool works for the caller resolved by the handler: the backend user record decides the role and
status, and the usual checks decide ownership (citizens: only their own records; staff agents: their
department or assigned work; administrators: everything). Read tools return only what the assistant
needs; document numbers are masked.

Consequential writes requested by the AI agent (submit_application, book_appointment, submit_renewal)
are never carried out directly. They become a pending action with a summary; the person confirms it in
the portal with their own sign-in (WEB channel), and only then is it carried out, still with the AI
agent's restrictions. The agent cannot confirm its own actions.
"""
import dataclasses
import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import auth, config, processes as proc, validation as v
from .auth import ADMIN, STAFF_AGENT, Actor
from .common import (DomainError, Forbidden, InvalidTransition, NotFound, ValidationError, new_id, now_iso,
                     to_jsonable, today)
from .repository import key

# Agent writes that need the person's confirmation in the portal.
CONFIRM_TOOLS = ("submit_application", "book_appointment", "submit_renewal")
ACTION_MINUTES = 30
ACTION_STATUSES = ("PENDING", "CONFIRMED", "EXECUTED", "FAILED", "CANCELLED", "EXPIRED")


def _plus_minutes(ts: str, minutes: int) -> str:
    return (datetime.fromisoformat(ts.replace("Z", "+00:00")) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days_until(day) -> int | None:
    try:
        return (date.fromisoformat(str(day)) - today()).days
    except ValueError:
        return None


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


class AgentToolsMixin:
    # ---- documents ------------------------------------------------------------------------------
    def _doc_view(self, d: dict) -> dict:
        return {"document_id": d["document_id"], "document_type": d.get("document_type"),
                "document_type_label": self._type_label(d.get("document_type")),
                "masked_number": self.mask_number(d.get("document_number")), "issue_date": d.get("issue_date"),
                "expiry_date": d.get("expiry_date"), "days_remaining": _days_until(d.get("expiry_date")),
                "status": d.get("display_status") or self.display_status(d),
                "issuing_authority": d.get("issuing_authority")}

    def get_my_documents(self, actor: Actor, citizen_id=None) -> dict:
        """The caller's documents (staff: a citizen in their scope) with status and days remaining."""
        out = self.list_documents(actor, citizen_id)
        docs = [self._doc_view(d) for d in out["documents"]]
        counts = {}
        for d in docs:
            counts[d["status"]] = counts.get(d["status"], 0) + 1
        return {"citizen_id": out["citizen_id"], "documents": docs, "counts": counts}

    def get_expiring_documents(self, actor: Actor, within_days=None, citizen_id=None) -> dict:
        """Citizens: their documents expiring within the period (or expired). Staff without citizen_id:
        documents expiring in their scope."""
        days = v.positive_int(within_days, "within_days", default=config.expiring_soon_days(), maximum=3650)
        if actor.is_staff and not citizen_id:
            items = self.list_expiring_documents(actor, within_days=min(days, 365))["documents"]
            return {"scope": "ALL" if actor.is_admin else "DEPARTMENT_AND_ASSIGNED", "within_days": min(days, 365),
                    "documents": [{**self._doc_view(d), "citizen_id": d.get("citizen_id")} for d in items]}
        plan = self.get_renewal_plan(actor, citizen_id, days)
        items = [e for e in plan["documents"] if e["days_remaining"] is not None and e["days_remaining"] <= days
                 and e["status"] in ("VALID", "EXPIRING_SOON", "EXPIRED")]
        return {"citizen_id": plan["citizen_id"], "within_days": days, "documents": [
            {k: e[k] for k in ("document_id", "document_type", "document_type_label", "masked_number", "expiry_date",
                               "days_remaining", "status", "eligible", "next_reminder_date")} for e in items]}

    def get_document_status(self, actor: Actor, document_id) -> dict:
        auth.require_active(actor)
        doc = self._require("DOCUMENT", document_id, "document")
        self._require_citizen(actor, doc["citizen_id"])
        open_app = self._open_renewal(doc)
        app = self.repo.get_application(open_app["application_id"]) if open_app and open_app.get("application_id") \
            else None
        return to_jsonable({**self._doc_view(doc), "citizen_id": doc["citizen_id"],
                            "renewal_in_progress": {"application_id": app["application_id"],
                                                    "status": app.get("status"),
                                                    "payment_status": app.get("payment_status")} if app else None,
                            "superseded_by": doc.get("superseded_by"),
                            "invalid_reason": doc.get("invalidated_reason") if doc.get("status") == "INVALID" else None,
                            "reminders_stopped": bool(doc.get("reminders_stopped"))})

    def get_renewal_history(self, actor: Actor, document_id=None, citizen_id=None) -> dict:
        """Past and open renewals, with the application outcome and the document issued."""
        auth.require_active(actor)
        doc_id = None
        if document_id:
            doc = self._require("DOCUMENT", document_id, "document")
            self._require_citizen(actor, doc["citizen_id"])
            cid, doc_id = doc["citizen_id"], doc["document_id"]
        else:
            cid = self._citizen_for(actor, citizen_id)
        rows = []
        for r in self.repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="RENEWAL#", newest_first=True, limit=100):
            if doc_id and doc_id not in (r.get("document_id"), r.get("new_document_id")):
                continue
            app = self.repo.get_application(r["application_id"]) if r.get("application_id") else None
            old = self.repo.get("DOCUMENT", r["document_id"]) if r.get("document_id") else None
            rows.append({"renewal_id": r["renewal_id"], "status": r.get("status"), "started_at": r.get("created_at"),
                         "closed_at": r.get("closed_at"), "service_id": r.get("service_id"),
                         "document": self._doc_view(old) if old else None, "new_document_id": r.get("new_document_id"),
                         "application_id": r.get("application_id"),
                         "application_status": (app or {}).get("status"),
                         "payment_status": (app or {}).get("payment_status")})
        return to_jsonable({"citizen_id": cid, "renewals": rows})

    # ---- services, plans and fees ------------------------------------------------------------------
    def get_service_requirements(self, actor: Actor, service_type=None, document_id=None) -> dict:
        """What a service needs. With document_id: the renewal of that document (eligibility, supporting
        documents on file or missing, whether it can be submitted)."""
        if document_id:
            prep = self.prepare_renewal(actor, document_id)
            return {"kind": "RENEWAL", **{k: prep[k] for k in (
                "document", "eligibility", "open_application", "service", "supporting_documents",
                "missing_supporting_documents", "can_submit", "demonstration_data", "citizen_status")}}
        if not service_type:
            raise ValidationError("Give service_type, or document_id for a document renewal")
        svc = self._require_service(service_type)
        public = ("service_id", "name", "name_ar", "service_type", "document_type", "department", "description",
                  "fee", "currency", "timeline_days", "validity_months", "required_documents", "requirements",
                  "eligibility_rules", "process_version")
        out = {k: svc.get(k) for k in public if svc.get(k) is not None}
        out.update(kind="SERVICE", currency=self._service_currency(svc), demonstration=self._is_demo(svc))
        if proc.staff_only(svc):
            out.update(staff_only_submission=True, how_to_apply=self.STAFF_ONLY_MESSAGE + ".")
        return to_jsonable(out)

    def calculate_renewal_fees(self, actor: Actor, document_ids=None, citizen_id=None, within_days=None) -> dict:
        """Renewal fees for the chosen documents (default: those due within the period), from the services
        table only. Documents without a configured fee are listed, never estimated."""
        plan = self.get_renewal_plan(actor, citizen_id, within_days)
        by_id = {e["document_id"]: e for e in plan["documents"]}
        if document_ids is not None:
            if not isinstance(document_ids, list) or len(document_ids) > 20:
                raise ValidationError("document_ids must be a list of at most 20 document ids")
            unknown = [d for d in document_ids if d not in by_id]
            if unknown:
                raise NotFound("These are not current documents of this citizen: " + ", ".join(map(str, unknown)))
            chosen = [by_id[d] for d in document_ids]
        else:
            chosen = [by_id[d] for d in plan["upcoming"]["document_ids"]]
        lines, totals, missing = [], {}, 0
        for e in chosen:
            renewal = e.get("renewal") or {}
            fee = _decimal(renewal.get("fee")) if renewal.get("fee") is not None else None
            if fee is None:
                missing += 1
            else:
                cur = renewal.get("currency") or "CURRENCY_NOT_CONFIGURED"
                totals[cur] = totals.get(cur, Decimal("0")) + fee
            lines.append({"document_id": e["document_id"], "document_type_label": e["document_type_label"],
                          "masked_number": e["masked_number"], "service_id": renewal.get("service_id"),
                          "service_name": renewal.get("service_name"), "fee": renewal.get("fee"),
                          "currency": renewal.get("currency"), "fee_configured": fee is not None,
                          "eligible": e["eligible"], "demonstration": bool(renewal.get("demonstration"))})
        demo = any(line["demonstration"] for line in lines)
        return to_jsonable({"citizen_id": plan["citizen_id"], "lines": lines,
                            "totals": [{"currency": c, "total": t} for c, t in sorted(totals.items())],
                            "fee_not_configured": missing, "demonstration_data": demo,
                            "notice": "Fees come only from the GovEase services table"
                                      + (" and are demonstration values, not official government fees." if demo
                                         else ".")})

    def submit_renewal(self, actor: Actor, document_id, contact_phone=None, preferred_language=None, notes=None,
                       attachments=None) -> dict:
        """Submit the renewal of one of the caller's documents. Through the AI agent this runs only after
        the person confirms it in the portal."""
        form = {k: val for k, val in {"contact_phone": contact_phone, "preferred_language": preferred_language,
                                      "notes": notes}.items() if val not in (None, "")}
        return self.submit_application(actor, None, form, None, document_id=document_id, application_type="RENEWAL",
                                       attachments=attachments, confirmed=True)

    # ---- applications and payments ----------------------------------------------------------------
    def get_my_applications(self, actor: Actor, status=None, application_type=None, limit=None,
                            citizen_id=None) -> dict:
        from .service import APP_STATUSES, app_type
        st = v.choice(status, "status", APP_STATUSES + ("COMPLETED",), required=False)
        out = self.list_applications(actor, citizen_id, None, limit, application_type)
        rows = [{"application_id": a["application_id"], "service_id": a.get("service_id"),
                 "service_name": a.get("service_name"), "application_type": app_type(a), "status": a.get("status"),
                 "payment_status": a.get("payment_status"), "fee": a.get("fee"), "currency": a.get("currency"),
                 "submitted_date": a.get("submitted_date"), "application_channel": a.get("application_channel"),
                 "on_hold": bool(a.get("on_hold"))}
                for a in out["applications"] if not st or a.get("status") == st]
        return {"citizen_id": out["citizen_id"], "applications": rows}

    def get_payment_status(self, actor: Actor, application_id) -> dict:
        auth.require_active(actor)
        app = self.repo.get_application(v.code(application_id, "application_id"))
        if not app:
            raise NotFound(f"Application {application_id} was not found")
        self._require_application(actor, app)
        payments = [self._public_payment(p) for p in self.repo.query(
            f"APPLICATION#{app['application_id']}", index="gsi1", sk_prefix="PAYMENT#", limit=50)]
        fee = app.get("fee")
        state = app.get("payment_status", "NOT_DUE")
        if app.get("admin_hold"):
            step = "ON_HOLD"
        elif state == "PAID":
            step = "PAID"
        elif not fee or _decimal(fee) == 0:
            step = "NO_FEE"
        elif app.get("status") == "APPROVED":
            step = "PAY_IN_MY_APPLICATIONS"
        else:
            step = "PAYMENT_DUE_AFTER_APPROVAL"
        return to_jsonable({"application_id": app["application_id"], "status": app.get("status"),
                            "payment_status": state, "fee": fee, "currency": app.get("currency"),
                            "fee_demonstration": bool(app.get("fee_demonstration")), "payments": payments,
                            "next_step": step})

    # ---- administration (statistics and work) ----------------------------------------------------
    def get_admin_statistics(self, actor: Actor, date_from=None, date_to=None, department=None) -> dict:
        """Administrators: the dashboard KPIs (all departments or one). Staff agents: their own scope."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        if actor.role == ADMIN:
            auth.require_active(actor)
            # The full analytics dashboard is portal-only; the assistant gets only its aggregate KPIs, which
            # contain no citizen data, so the portal check is satisfied explicitly for this read.
            portal_view = dataclasses.replace(actor, channel="WEB")
            data = self.dashboard_analytics(portal_view, date_from=date_from, date_to=date_to, department=department)
            return {"scope": "ALL", "filters": data.get("filters"), "kpis": data["kpis"],
                    "generated_at": data.get("generated_at")}
        data = self.admin_dashboard(actor)
        return {"scope": "DEPARTMENT_AND_ASSIGNED", "department": data.get("department"), "kpis": {
            k: data[k] for k in ("open_renewal_requests", "open_new_document_requests", "open_new_issuance_requests",
                                 "unassigned_open_requests", "open_tasks", "payments_due",
                                 "documents_expiring_30_days") if k in data}}

    def get_unassigned_requests(self, actor: Actor, application_type=None, department=None, limit=None) -> dict:
        from .service import app_type
        n = v.positive_int(limit, "limit", default=25, maximum=100)
        out = self.list_request_queue(actor, "UNASSIGNED", application_type=application_type, department=department,
                                      limit=n)
        rows = []
        for a in out["applications"]:
            age = _days_until(a.get("submitted_date"))
            rows.append({"application_id": a["application_id"], "application_type": app_type(a),
                         "service_name": a.get("service_name") or a.get("service_id"),
                         "department": a.get("department"), "status": a.get("status"),
                         "submitted_date": a.get("submitted_date"), "days_waiting": -age if age is not None else None,
                         "application_channel": a.get("application_channel"), "on_hold": bool(a.get("on_hold"))})
        return {"applications": rows, "count": len(rows)}

    def get_staff_workload(self, actor: Actor, department=None) -> dict:
        """Administrators: open work per active staff member. Staff agents: only their own."""
        auth.require_role(actor, ADMIN, STAFF_AGENT)
        if actor.role == ADMIN:
            staff = self.list_staff(actor, department=department, status="ACTIVE")["staff"]
            rows = [{k: u.get(k) for k in ("user_id", "staff_id", "full_name", "role", "department", "open_tasks",
                                           "workload_capacity", "over_capacity")} for u in staff]
            return {"scope": "ALL", "staff": rows, "total_open_tasks": sum(int(r["open_tasks"] or 0) for r in rows),
                    "over_capacity": [r["staff_id"] or r["user_id"] for r in rows if r["over_capacity"]]}
        tasks = self.list_my_tasks(actor)["tasks"]
        counts = {}
        for t in tasks:
            counts[t.get("status")] = counts.get(t.get("status"), 0) + 1
        user = self.repo.get("USER", actor.actor_id) or {}
        return {"scope": "SELF", "tasks_by_status": counts, "workload_capacity": user.get("workload_capacity")}

    def get_walk_in_queue(self, actor: Actor, branch=None) -> dict:
        """Staff: the queue with counters and estimates (no citizen details). Others: the public view."""
        if not (actor.is_registered and actor.is_staff):
            return self.public_queue(actor, branch)
        data = self.queue_dashboard(actor, branch)
        keep = ("ticket_number", "status", "service_name", "service_counter", "position", "estimated_wait_minutes",
                "recall_count")
        return {**{k: data[k] for k in ("branch", "date", "average_service_minutes", "estimate_basis",
                                        "active_counters", "today")},
                "waiting": [{k: t.get(k) for k in keep} for t in data["waiting"]],
                "at_counters": [{k: t.get(k) for k in keep} for t in data["live"]]}

    # ---- confirmation of agent writes ----------------------------------------------------------------
    def _action_summary(self, actor: Actor, tool: str, args: dict) -> dict:
        """Check what can be checked now and describe the action for the person in plain terms."""
        if tool in ("submit_application", "submit_renewal") and actor.is_staff:
            raise Forbidden("Staff submit applications for citizens in the Administration Portal, not through the "
                            "assistant")
        if tool == "submit_renewal" or (tool == "submit_application" and args.get("document_id")):
            prep = self.prepare_renewal(actor, args.get("document_id"))
            if prep["open_application"]:
                raise InvalidTransition(f"A renewal request is already open "
                                        f"(application {prep['open_application']['application_id']})")
            if not prep["can_submit"]:
                raise InvalidTransition("This document cannot be renewed now: "
                                        + prep["eligibility"]["eligibility_note"])
            if prep["missing_supporting_documents"] and not args.get("attachments"):
                missing = [s["requirement"] for s in prep["supporting_documents"] if not s["satisfied_by"]]
                raise ValidationError("Supporting documents are missing: " + ", ".join(missing)
                                      + ". Upload them on the Renewal request page and submit there")
            svc = prep["service"] or {}
            return {"action": "SUBMIT_RENEWAL", "document": f"{prep['document']['document_type_label']} "
                                                            f"{prep['document']['masked_number']}",
                    "service": svc.get("service_name"), "service_name_ar": svc.get("name_ar"), "fee": svc.get("fee"),
                    "currency": svc.get("currency"), "demonstration": bool(svc.get("demonstration"))}
        if tool == "submit_application":
            self._require_active_citizen(actor.citizen_id)
            svc = self._require_service(args.get("service_type"))
            if proc.staff_only(svc):
                raise Forbidden(self.STAFF_ONLY_MESSAGE)
            if svc.get("service_type") == "RENEWAL":
                raise ValidationError("This is a renewal process. Use submit_renewal with the document to renew")
            return {"action": "SUBMIT_APPLICATION", "service": svc.get("name"), "service_name_ar": svc.get("name_ar"),
                    "fee": svc.get("fee"), "currency": self._service_currency(svc),
                    "demonstration": self._is_demo(svc), "details": args.get("form_data") or {}}
        # book_appointment
        self._require_active_citizen(actor.citizen_id)
        svc = self._require_service(args.get("service_type"))
        day = v.iso_date(args.get("preferred_date"), "preferred_date")
        if day < today().isoformat():
            raise ValidationError("preferred_date must be today or later")
        return {"action": "BOOK_APPOINTMENT", "service": svc.get("name"), "service_name_ar": svc.get("name_ar"),
                "date": day, "time_slot": v.time_slot(args.get("time_slot")),
                "branch": (v.code(args.get("branch"), "branch", required=False) or "MAIN").upper()}

    def propose_agent_action(self, actor: Actor, tool: str, args: dict) -> dict:
        """Called by the handler for an agent write: record it for the person's confirmation instead."""
        auth.require_active(actor)
        if tool not in CONFIRM_TOOLS:
            raise ValidationError(f"{tool} does not need confirmation")
        summary = self._action_summary(actor, tool, args)
        ts, aid = now_iso(), new_id("ACTION")
        clean = json.loads(json.dumps(to_jsonable(args)), parse_float=Decimal)
        item = self._base("ACTION", aid, action_id=aid, actor_id=actor.actor_id, tool=tool, args=clean,
                          summary=json.loads(json.dumps(to_jsonable(summary)), parse_float=Decimal), status="PENDING",
                          expires_at=_plus_minutes(ts, ACTION_MINUTES))
        item.update(gsi1pk=f"USER#{actor.actor_id}", gsi1sk=f"ACTION#{ts}")
        txn = self.repo.txn().put(item)
        txn.put(self._audit(actor, "PROPOSE", "AGENT_ACTION", aid, {"tool": tool, "channel": actor.channel}))
        txn.commit("Could not prepare the action. Try again")
        return to_jsonable({"confirmation_required": True, "action_id": aid, "tool": tool, "summary": summary,
                            "expires_at": item["expires_at"],
                            "message": "Nothing has been submitted yet. The person must press Confirm under this "
                                       "conversation in GovEase. Do not say it is done."})

    def _require_own_action(self, actor: Actor, action_id) -> dict:
        auth.require_active(actor)
        item = self._require("ACTION", action_id, "action")
        if item["actor_id"] != actor.actor_id:
            raise Forbidden("This action belongs to someone else")
        return item

    def _set_action(self, item: dict, status: str, expected: str, **attrs) -> None:
        names = {"#s": "status", **{f"#a{i}": k for i, k in enumerate(attrs)}}  # "result" is a reserved word
        sets = ["#s = :s", "updated_at = :now"] + [f"#a{i} = :a{i}" for i in range(len(attrs))]
        values = {":s": status, ":now": now_iso(), ":e": expected,
                  **{f":a{i}": json.loads(json.dumps(to_jsonable(val)), parse_float=Decimal)
                     for i, val in enumerate(attrs.values())}}
        self.repo.txn().update(key("ACTION", item["action_id"]), "SET " + ", ".join(sets), values,
                               names=names, condition="#s = :e").commit(
            "This action was already handled")

    def confirm_agent_action(self, actor: Actor, action_id) -> dict:
        """The person confirms an action the assistant prepared (portal sign-in only). It is carried out
        once, with the same rules as for the assistant."""
        if actor.channel != "WEB":
            raise Forbidden("Actions are confirmed by the person in the GovEase portal, not by the assistant")
        item = self._require_own_action(actor, action_id)
        if item["status"] != "PENDING":
            raise InvalidTransition(f"This action is {item['status']}")
        if str(item["expires_at"]) <= now_iso():
            self._set_action(item, "EXPIRED", "PENDING")
            raise InvalidTransition("This action has expired. Ask the assistant again")
        self._set_action(item, "CONFIRMED", "PENDING", confirmed_at=now_iso())
        agent_actor = dataclasses.replace(actor, channel="AGENT")  # keep every rule that applies to the assistant
        try:
            result = getattr(self, item["tool"])(agent_actor, **(item.get("args") or {}))
        except DomainError as exc:
            self._set_action(item, "FAILED", "CONFIRMED", error=exc.to_dict())
            raise
        refs = {k: result.get(k) for k in ("application_id", "appointment_id", "renewal_id", "status")
                if isinstance(result, dict) and result.get(k)}
        self._set_action(item, "EXECUTED", "CONFIRMED", result=refs)
        self.repo.put_best_effort([self._audit(actor, "CONFIRM", "AGENT_ACTION", item["action_id"],
                                               {"tool": item["tool"], **refs})])
        return result

    def cancel_agent_action(self, actor: Actor, action_id) -> dict:
        item = self._require_own_action(actor, action_id)
        if item["status"] != "PENDING":
            raise InvalidTransition(f"This action is {item['status']}")
        self._set_action(item, "CANCELLED", "PENDING")
        return {"action_id": item["action_id"], "status": "CANCELLED"}

    def list_agent_actions(self, actor: Actor) -> dict:
        """The caller's actions waiting for confirmation."""
        auth.require_active(actor)
        items = [i for i in self.repo.query(f"USER#{actor.actor_id}", index="gsi1", sk_prefix="ACTION#",
                                            newest_first=True, limit=20)
                 if i.get("status") == "PENDING" and str(i.get("expires_at", "")) > now_iso()]
        return {"actions": to_jsonable([{k: i.get(k) for k in ("action_id", "tool", "summary", "expires_at",
                                                               "created_at")} for i in items])}
