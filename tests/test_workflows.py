"""Renewals, the application state machine, payments, appointments, tasks, walk-ins,
notifications and audit."""
from conftest import LEGACY_APP, call, issue_document, web_as


def _doc(actor="alice-sub", **kw):
    args = dict(document_type="NATIONAL_ID", document_number="784-1990-1", issue_date="2021-12-01",
                expiry_date="2026-12-20")
    args.update(kw)
    return call("add_document", actor, **args)


def test_full_renewal_flow(people, env):
    doc = _doc()
    renewal = call("start_renewal", "alice-sub", document_id=doc["document_id"])
    assert renewal["service_id"] == "SVC-ID-RENEW" and renewal["fee"] == 100
    aid = renewal["application_id"]
    assert call("list_documents", "alice-sub")["documents"][0]["status"] == "RENEWAL_IN_PROGRESS"
    # Only one open renewal per document.
    assert call("start_renewal", "alice-sub", document_id=doc["document_id"])["error"] in ("CONFLICT", "INVALID_TRANSITION")

    # Staff must be assigned before reviewing.
    assert web_as("staff-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW")["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "assign_task", application_id=aid, assignee_id="staff-sub")["error"] == "FORBIDDEN"
    task = web_as("admin-sub", "assign_task", application_id=aid, assignee_id="staff-sub", priority="high")
    assert task["status"] == "OPEN" and task["priority"] == "HIGH"
    assert [t["task_id"] for t in call("list_my_tasks", "staff-sub")["tasks"]] == [task["task_id"]]
    assert call("update_task_status", "staff2-sub", task_id=task["task_id"], status="IN_PROGRESS")["error"] == "FORBIDDEN"
    assert call("update_task_status", "staff-sub", task_id=task["task_id"], status="IN_PROGRESS")["status"] == "IN_PROGRESS"

    assert web_as("staff-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW")["version"] == 2
    assert call("update_application_status", "alice-sub", application_id=aid, new_status="APPROVED")["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "update_application_status", application_id=aid, new_status="APPROVED")["status"] == "APPROVED"

    # Payment gate.
    blocked = web_as("staff-sub", "update_application_status", application_id=aid, new_status="ISSUED")
    assert blocked["error"] == "INVALID_TRANSITION"
    assert call("record_payment", "alice-sub", application_id=aid, amount=100, method="CARD",
                status="PAID")["error"] == "FORBIDDEN"
    assert call("record_payment", "alice-sub", application_id=aid, amount="100.001",
                method="CARD")["error"] == "VALIDATION_ERROR"
    pay = call("record_payment", "alice-sub", application_id=aid, amount="100.00", method="card")
    # The amount and currency come from the approved application (this demo service has no currency).
    assert pay["status"] == "PENDING" and pay["amount"] == 100 and pay.get("currency") is None
    assert call("update_payment_status", "alice-sub", payment_id=pay["payment_id"], status="PAID")["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "update_payment_status", payment_id=pay["payment_id"], status="PAID")["status"] == "PAID"

    # Completing needs a registered document, not a status change.
    assert web_as("staff-sub", "update_application_status", application_id=aid,
                  new_status="COMPLETED")["error"] == "INVALID_TRANSITION"
    issued, _ = issue_document(lambda tool, **a: web_as("staff-sub", tool, **a), aid, people.alice, "784-2026-1")
    assert issued["status"] == "COMPLETED", issued
    docs = {d["document_id"]: d for d in call("list_documents", "alice-sub")["documents"]}
    assert docs[doc["document_id"]]["status"] == "SUPERSEDED"
    assert docs[issued["document"]["document_id"]]["status"] == "VALID"
    # The lock was released, so the new document can be renewed later.
    assert env.records.get_item(Key={"pk": f"UNIQUE#OPEN_RENEWAL#{doc['document_id']}", "sk": "META"}).get("Item") is None

    status = call("check_status", "alice-sub", application_id=aid)
    assert [h["status"] for h in status["status_history"]] == ["SUBMITTED", "UNDER_REVIEW", "APPROVED", "COMPLETED"]
    # Terminal status.
    assert web_as("admin-sub", "update_application_status", application_id=aid,
                new_status="CANCELLED")["error"] == "INVALID_TRANSITION"


def test_cancelled_renewal_restores_document(people):
    doc = _doc(expiry_date="2026-12-01")  # already expired
    assert doc["status"] == "EXPIRED"
    renewal = call("start_renewal", "alice-sub", document_id=doc["document_id"])
    out = call("update_application_status", "alice-sub", application_id=renewal["application_id"], new_status="CANCELLED")
    assert out["renewal_status"] == "CANCELLED"
    assert call("list_documents", "alice-sub")["documents"][0]["status"] == "EXPIRED"
    assert "renewal_id" in call("start_renewal", "alice-sub", document_id=doc["document_id"])


def test_invalid_transition_leaves_application_unchanged(people):
    app = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id="x")
    out = web_as("admin-sub", "update_application_status", application_id=app["application_id"], new_status="ISSUED")
    assert out["error"] == "INVALID_TRANSITION"
    assert call("check_status", "alice-sub", application_id=app["application_id"])["status"] == "SUBMITTED"


def test_optimistic_locking(people):
    app = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id="x")
    aid = app["application_id"]
    assert web_as("admin-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW",
                expected_version=1)["version"] == 2
    stale = web_as("admin-sub", "update_application_status", application_id=aid, new_status="APPROVED", expected_version=1)
    assert stale["error"] == "CONFLICT"


def test_free_service_issues_without_payment(people):
    aid = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
               citizen_id="x")["application_id"]
    for status in ("UNDER_REVIEW", "APPROVED"):
        assert web_as("admin-sub", "update_application_status", application_id=aid, new_status=status)["status"] == status
    # A free new document request: register the issued document without any payment.
    out, _ = issue_document(lambda tool, **a: web_as("admin-sub", tool, **a), aid, people.alice, "ADDR-2026-1",
                            document_type="OTHER")
    assert out["status"] == "COMPLETED" and out["superseded_document_id"] is None


def test_legacy_application_can_be_managed(people, env):
    aid = LEGACY_APP["application_id"]
    out = web_as("admin-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW")
    assert out["version"] == 1 and out["previous_status"] == "SUBMITTED"
    index = env.records.get_item(Key={"pk": f"APPLICATION#{aid}", "sk": "META"})["Item"]
    assert index["gsi2pk"] == "APPLICATION#STATUS#UNDER_REVIEW" and index["gsi1pk"] == "CITIZEN#CIT-01"
    listed = call("list_applications", "admin-sub", status="UNDER_REVIEW")["applications"]
    assert [a["application_id"] for a in listed] == [aid]
    assert call("list_applications", "staff-sub", status="UNDER_REVIEW")["applications"] == []  # not their work


def test_list_applications_by_citizen(people):
    aid = call("submit_application", "alice-sub", service_type="SVC-ID-RENEW", form_data={},
               citizen_id="x")["application_id"]
    assert [a["application_id"] for a in call("list_applications", "alice-sub")["applications"]] == [aid]
    assert call("list_applications", "bob-sub", citizen_id=people.alice)["error"] == "FORBIDDEN"
    assert call("list_applications", "alice-sub", status="SUBMITTED")["error"] == "FORBIDDEN"


def test_appointments_unique_slot_and_cancel(people):
    first = call("book_appointment", "alice-sub", service_type="SVC-ID-RENEW", preferred_date="2026-12-15",
                 time_slot="10:30")
    assert first["confirmed"] is True and first["status"] == "BOOKED"
    taken = call("book_appointment", "bob-sub", service_type="SVC-ID-RENEW", preferred_date="2026-12-15",
                 time_slot="10:30")
    assert taken["error"] == "CONFLICT"
    assert call("book_appointment", "bob-sub", service_type="SVC-ID-RENEW", preferred_date="2026-12-01")["error"] == "VALIDATION_ERROR"
    assert call("book_appointment", "bob-sub", service_type="SVC-ID-RENEW", preferred_date="2026-12-15",
                time_slot="10:15")["error"] == "VALIDATION_ERROR"
    assert call("update_appointment_status", "bob-sub", appointment_id=first["appointment_id"],
                status="CANCELLED")["error"] == "FORBIDDEN"
    assert call("update_appointment_status", "alice-sub", appointment_id=first["appointment_id"],
                status="CHECKED_IN")["error"] == "FORBIDDEN"
    assert call("update_appointment_status", "alice-sub", appointment_id=first["appointment_id"],
                status="CANCELLED")["status"] == "CANCELLED"
    # The slot is free again.
    assert call("book_appointment", "bob-sub", service_type="SVC-ID-RENEW", preferred_date="2026-12-15",
                time_slot="10:30")["status"] == "BOOKED"
    day = call("list_appointments", "staff-sub", branch="main", date="2026-12-15")["appointments"]
    assert {a["status"] for a in day} == {"CANCELLED", "BOOKED"}


def test_walkin_tickets_are_sequential_and_ordered(people):
    # Citizens and the AI agent cannot issue tickets: staff do, at the centre.
    assert call("issue_walkin_ticket", "alice-sub", citizen_id=people.alice, service_type="SVC-ID-RENEW")["error"] == "FORBIDDEN"
    assert call("issue_walkin_ticket", "staff-sub", citizen_id=people.alice, service_type="SVC-ID-RENEW")["error"] == "FORBIDDEN"
    t1 = web_as("staff-sub", "issue_walkin_ticket", citizen_id=people.alice, service_type="SVC-ID-RENEW", branch="dubai-1")
    t2 = web_as("staff-sub", "issue_walkin_ticket", citizen_id=people.bob, service_type="SVC-ID-RENEW", branch="dubai-1")
    t3 = web_as("staff-sub", "issue_walkin_ticket", citizen_id=people.bob, service_type="SVC-ID-RENEW")
    assert (t1["ticket_number"], t2["ticket_number"], t3["ticket_number"]) == ("A-001", "A-002", "A-001")
    queue = call("list_walkin_queue", "staff-sub", branch="DUBAI-1")["tickets"]
    assert [t["ticket_number"] for t in queue] == ["A-001", "A-002"]
    assert call("list_walkin_queue", "alice-sub", branch="DUBAI-1")["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "update_walkin_ticket", ticket_id=t1["ticket_id"], status="SERVING")["error"] == "INVALID_TRANSITION"
    assert call("update_walkin_ticket", "staff-sub", ticket_id=t1["ticket_id"], status="CALLED", counter="3")["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "update_walkin_ticket", ticket_id=t1["ticket_id"], status="CALLED", counter="3")["status"] == "CALLED"
    queue = call("list_walkin_queue", "staff-sub", branch="DUBAI-1")["tickets"]
    assert [t["ticket_number"] for t in queue] == ["A-002"]


def test_notifications(people):
    aid = call("submit_application", "alice-sub", service_type="SVC-ID-RENEW", form_data={},
               citizen_id="x")["application_id"]
    web_as("admin-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW")
    notes = call("list_notifications", "alice-sub", unread_only=True)["notifications"]
    assert {n["type"] for n in notes} == {"APPLICATION_SUBMITTED", "APPLICATION_STATUS"}
    nid = notes[0]["notification_id"]
    assert call("mark_notification_read", "bob-sub", notification_id=nid)["error"] == "FORBIDDEN"
    assert call("mark_notification_read", "alice-sub", notification_id=nid)["status"] == "READ"
    assert len(call("list_notifications", "alice-sub", unread_only=True)["notifications"]) == 1
    assert call("list_notifications", "bob-sub")["notifications"] == []


def test_audit_log(people):
    aid = call("submit_application", "alice-sub", service_type="SVC-ID-RENEW", form_data={"secret": "x"},
               citizen_id="x")["application_id"]
    web_as("admin-sub", "update_application_status", application_id=aid, new_status="UNDER_REVIEW")
    entries = call("query_audit_log", "admin-sub", entity_type="application", entity_id=aid)["entries"]
    assert [e["action"] for e in entries] == ["STATUS_CHANGE", "CREATE"] or \
        sorted(e["action"] for e in entries) == ["CREATE", "STATUS_CHANGE"]
    change = next(e for e in entries if e["action"] == "STATUS_CHANGE")
    assert change["actor_id"] == "admin-sub" and change["actor_role"] == "ADMIN"
    assert change["changes"] == {"status": {"from": "SUBMITTED", "to": "UNDER_REVIEW"}, "channel": "WEB"}
    by_actor = call("query_audit_log", "admin-sub", by_actor_id="alice-sub")["entries"]
    assert by_actor and all(e["actor_id"] == "alice-sub" for e in by_actor)
    # No national id numbers or form data in the audit trail.
    assert "784199012345671" not in str(by_actor) and "secret" not in str(entries)
    assert call("query_audit_log", "staff-sub", by_actor_id="alice-sub")["error"] == "FORBIDDEN"


def test_create_service(people):
    svc = call("create_service", "admin-sub", service_id="svc-passport-renew", name="Passport Renewal", fee=250,
               required_documents=["Old passport", "Photo"])
    assert svc["service_id"] == "SVC-PASSPORT-RENEW"
    assert call("lookup_service", service_type="passport renewal")["fee"] == 250
    assert call("create_service", "admin-sub", service_id="SVC-ID-RENEW", name="Dup")["error"] == "CONFLICT"
    assert call("create_service", "staff-sub", service_id="SVC-X", name="X")["error"] == "FORBIDDEN"
