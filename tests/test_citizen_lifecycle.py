"""Citizen lifecycle: suspension, a verified DECEASED status with a second authorized review, its
effects (configured document invalidation, reminders, held requests, no new requests), the reviewed
correction, preservation of records, and the AI agent being unable to do any of it."""
import sys
from datetime import timedelta
from pathlib import Path

import boto3
import pytest

from conftest import FIXED_NOW, call, web_as

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from grant_lifecycle_authority import set_authority  # noqa: E402
from seed_lifecycle_demo import CITIZEN, seed  # noqa: E402

NID = CITIZEN["national_id"]
DEATH = dict(date_of_death="2026-12-01", evidence_reference="DEMO-DEATH-CERT-0001",
             reason="Death certificate verified at the civil registry desk", confirm=True)


def records():
    return boto3.resource("dynamodb").Table("workshop-govease-records")


def get(entity, entity_id):
    return records().get_item(Key={"pk": f"{entity}#{entity_id}", "sk": "META"}).get("Item")


@pytest.fixture
def life(people, env):
    """Two administrators with lifecycle authority, one without, and the synthetic citizen Omar with a
    civil ID, a passport, a driving licence, an open renewal request and an open general request."""
    for uid in ("admin2-sub", "admin3-sub"):
        env.records.put_item(Item={"pk": f"USER#{uid}", "sk": "META", "user_id": uid, "role": "ADMIN", "status": "ACTIVE",
                                   "email": f"{uid}@example.com", "version": 1, "gsi2pk": "ROLE#ADMIN",
                                   "gsi2sk": f"{uid}@example.com"})
    for uid in ("admin-sub", "admin2-sub"):
        env.records.put_item(Item={"pk": f"UNIQUE#USER_EMAIL#{uid}@example.com", "sk": "META", "user_id": uid})
        assert set_authority(f"{uid}@example.com").endswith("granted")
    env.records.update_item(Key={"pk": "USER#admin-sub", "sk": "META"}, UpdateExpression="SET gsi2pk = :p, gsi2sk = :s",
                            ExpressionAttributeValues={":p": "ROLE#ADMIN", ":s": "admin-sub@example.com"})
    report = seed(today=FIXED_NOW.date())
    env.cid = report[0].split()[2]
    docs = {d["document_type"]: d for d in web_as("admin-sub", "list_documents", citizen_id=env.cid)["documents"]}
    env.docs = {t: d["document_id"] for t, d in docs.items()}
    web_as("staff-sub", "start_assisted_session", citizen_id=env.cid, verification_method="ID_DOCUMENT_CHECKED",
           consent=True, id_number_checked=NID)
    env.renewal = web_as("staff-sub", "submit_application", service_type="SVC-ID-RENEW", form_data={},
                         citizen_id=env.cid, document_id=env.docs["NATIONAL_ID"], application_type="RENEWAL",
                         confirmed=True)["application_id"]
    env.general = web_as("staff-sub", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={},
                         citizen_id=env.cid, confirmed=True)["application_id"]
    return env


def register_deceased(env):
    case = web_as("admin-sub", "request_deceased_status", citizen_id=env.cid, **DEATH)
    out = web_as("admin2-sub", "review_lifecycle_case", case_id=case["case_id"], approve=True, confirm=True,
                 note="Second check of the certificate reference")
    assert out["status"] == "APPLIED", out
    return case, out


def test_seed_is_synthetic_and_runs_once(life):
    assert get("CITIZEN", life.cid)["demonstration_record"] is True
    assert seed(today=FIXED_NOW.date())[0].endswith("already exists, not changed")


def test_only_specially_authorized_administrators_in_the_portal(life):
    assert web_as("admin3-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)["error"] == "FORBIDDEN"
    assert web_as("alice-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)["error"] == "FORBIDDEN"
    # The AI agent can never declare a citizen deceased or invalidate documents, even for an authorized admin.
    assert call("request_deceased_status", "admin-sub", citizen_id=life.cid, **DEATH)["error"] == "FORBIDDEN"
    assert call("update_document_status", "admin-sub", document_id=life.docs["PASSPORT"], status="REVOKED")["error"] == \
        "FORBIDDEN"
    tools = {t["name"] for t in __import__("json").loads((ROOT / "tool_specs" / "govease.json").read_text("utf-8"))}
    assert not tools & {"request_deceased_status", "review_lifecycle_case", "set_citizen_status",
                        "request_status_correction", "close_held_application", "set_lifecycle_authority"}
    # Authority is granted by a holder to another administrator, never to oneself.
    assert web_as("admin-sub", "set_lifecycle_authority", user_id="admin-sub", granted=True, reason="self grant")[
        "error"] == "FORBIDDEN"
    assert web_as("admin-sub", "set_lifecycle_authority", user_id="staff-sub", granted=True, reason="not an admin")[
        "error"] == "VALIDATION_ERROR"
    assert web_as("admin-sub", "set_lifecycle_authority", user_id="admin3-sub", granted=True,
                  reason="Registry supervisor")["lifecycle_authority"] is True


@pytest.mark.parametrize("change,message", [
    ({"date_of_death": "2026-12-20"}, "future"),
    ({"date_of_death": "1949-01-01"}, "before the date of birth"),
    ({"evidence_reference": "x"}, "evidence_reference"),
    ({"reason": "short"}, "reason"),
    ({"confirm": False}, "confirmation"),
])
def test_request_needs_date_evidence_reason_and_confirmation(life, change, message):
    out = web_as("admin-sub", "request_deceased_status", citizen_id=life.cid, **{**DEATH, **change})
    assert out["error"] == "VALIDATION_ERROR" and message in out["message"]


def test_nothing_changes_until_a_second_authorized_review(life):
    case = web_as("admin-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)
    assert case["status"] == "PENDING_REVIEW"
    assert sorted(d["document_type"] for d in case["preview"]["documents_to_invalidate"]) == ["NATIONAL_ID", "PASSPORT"]
    assert [d["document_type"] for d in case["preview"]["documents_kept"]] == ["DRIVING_LICENSE"]
    assert sorted(a["application_id"] for a in case["preview"]["applications_to_hold"]) == sorted(
        [life.renewal, life.general])
    assert get("CITIZEN", life.cid)["status"] == "ACTIVE" and get("DOCUMENT", life.docs["PASSPORT"])["status"] != "INVALID"
    assert web_as("admin2-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)["error"] == "CONFLICT"
    assert web_as("admin-sub", "review_lifecycle_case", case_id=case["case_id"], approve=True, confirm=True)[
        "error"] == "FORBIDDEN"  # not by the requester
    assert web_as("admin3-sub", "review_lifecycle_case", case_id=case["case_id"], approve=True, confirm=True)[
        "error"] == "FORBIDDEN"  # not without authority
    assert web_as("admin2-sub", "review_lifecycle_case", case_id=case["case_id"], approve=True)["error"] == \
        "VALIDATION_ERROR"  # explicit confirmation
    assert web_as("admin2-sub", "review_lifecycle_case", case_id=case["case_id"], approve=False)["error"] == \
        "VALIDATION_ERROR"  # a rejection needs a note
    rejected = web_as("admin2-sub", "review_lifecycle_case", case_id=case["case_id"], approve=False,
                      note="Certificate reference does not match the registry")
    assert rejected["status"] == "REJECTED" and get("CITIZEN", life.cid)["status"] == "ACTIVE"
    assert web_as("admin-sub", "request_deceased_status", citizen_id=life.cid, **DEATH)["status"] == "PENDING_REVIEW"


def test_applied_deceased_status_and_its_effects(life):
    case, out = register_deceased(life)
    citizen = get("CITIZEN", life.cid)
    assert (citizen["status"], citizen["date_of_death"], citizen["deceased_case_id"]) == ("DECEASED", "2026-12-01",
                                                                                         case["case_id"])
    # Configured identity documents only; the driving licence is kept.
    for t in ("NATIONAL_ID", "PASSPORT"):
        doc = get("DOCUMENT", life.docs[t])
        assert (doc["status"], doc["invalidated_reason"], doc["reminders_stopped"]) == ("INVALID", "HOLDER_DECEASED", True)
    licence = get("DOCUMENT", life.docs["DRIVING_LICENSE"])
    assert licence["status"] == "EXPIRING_SOON" and licence["reminders_stopped"] is True  # unchanged
    assert get("DOCUMENT", life.docs["NATIONAL_ID"])["status_before_invalidation"] == "RENEWAL_IN_PROGRESS"
    # Reminders stop and no renewal is offered.
    plan = web_as("admin-sub", "get_renewal_plan", citizen_id=life.cid)
    assert plan["citizen_status"] == "DECEASED"
    assert all(not e["eligible"] and e["next_reminder_date"] is None and e["reminder_threshold_days"] is None
               for e in plan["documents"])
    expiring = web_as("admin-sub", "list_expiring_documents", within_days=365)["documents"]
    assert not {d["document_id"] for d in expiring} & set(life.docs.values())
    # Pending requests are on hold for administrative review.
    assert set(out["held_applications"]) == {life.renewal, life.general}
    held = web_as("admin-sub", "list_request_queue", queue="ON_HOLD")["applications"]
    assert {a["application_id"] for a in held} == {life.renewal, life.general}
    web_as("admin-sub", "assign_task", application_id=life.general, assignee_id="staff-sub")
    assert web_as("staff-sub", "decide_application", application_id=life.general, decision="START_REVIEW")[
        "error"] == "INVALID_TRANSITION"
    # No new requests of any kind.
    assert web_as("staff2-sub", "start_assisted_session", citizen_id=life.cid, verification_method="ID_DOCUMENT_CHECKED",
                  consent=True, id_number_checked=NID)["error"] == "INVALID_TRANSITION"
    assert web_as("staff-sub", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={},
                  citizen_id=life.cid, confirmed=True)["error"] == "INVALID_TRANSITION"
    assert web_as("staff-sub", "issue_walkin_ticket", citizen_id=life.cid, service_type="SVC-ID-RENEW")["error"] == \
        "INVALID_TRANSITION"
    assert web_as("admin-sub", "book_appointment", citizen_id=life.cid, service_type="SVC-ID-RENEW",
                  preferred_date="2026-12-15")["error"] == "INVALID_TRANSITION"
    # Records are preserved, and the status cannot be changed outside a reviewed correction.
    apps = web_as("admin-sub", "list_applications", citizen_id=life.cid)["applications"]
    assert {a["application_id"] for a in apps} == {life.renewal, life.general}
    assert len(web_as("admin-sub", "list_documents", citizen_id=life.cid)["documents"]) == 3
    assert web_as("admin-sub", "set_citizen_status", citizen_id=life.cid, status="ACTIVE",
                  reason="Trying to undo directly", confirm=True)["error"] == "INVALID_TRANSITION"
    assert web_as("admin-sub", "update_document_status", document_id=life.docs["PASSPORT"], status="ACTIVE")[
        "error"] == "INVALID_TRANSITION"
    audit = web_as("admin-sub", "query_audit_log", entity_type="CITIZEN", entity_id=life.cid)["entries"]
    assert {"LIFECYCLE_REQUEST", "DECEASED_REGISTERED"} <= {a["action"] for a in audit}
    assert web_as("admin-sub", "list_citizens", status="DECEASED")["citizens"][0]["citizen_id"] == life.cid


def test_reviewed_correction_restores_exactly_what_the_case_changed(life):
    case, _ = register_deceased(life)
    assert web_as("admin-sub", "request_status_correction", citizen_id=life.cid, evidence_reference="REG-FIX-0001",
                  reason="Registered against the wrong citizen record", confirm=False)["error"] == "VALIDATION_ERROR"
    fix = web_as("admin2-sub", "request_status_correction", citizen_id=life.cid, evidence_reference="REG-FIX-0001",
                 reason="Registered against the wrong citizen record", confirm=True)
    assert fix["case_type"] == "CORRECTION" and fix["original_case_id"] == case["case_id"]
    assert web_as("admin2-sub", "review_lifecycle_case", case_id=fix["case_id"], approve=True, confirm=True)[
        "error"] == "FORBIDDEN"
    out = web_as("admin-sub", "review_lifecycle_case", case_id=fix["case_id"], approve=True, confirm=True)
    assert out["citizen_status"] == "ACTIVE"
    assert sorted(out["restored_documents"]) == sorted([life.docs["NATIONAL_ID"], life.docs["PASSPORT"]])
    citizen = get("CITIZEN", life.cid)
    assert citizen["status"] == "ACTIVE" and "date_of_death" not in citizen
    assert [h["status"] for h in citizen["status_history"]] == ["DECEASED", "ACTIVE"]
    assert get("DOCUMENT", life.docs["NATIONAL_ID"])["status"] == "RENEWAL_IN_PROGRESS"
    assert get("DOCUMENT", life.docs["PASSPORT"])["status"] == "ACTIVE"
    assert "reminders_stopped" not in get("DOCUMENT", life.docs["DRIVING_LICENSE"])
    assert get("LIFECYCLE", case["case_id"])["status"] == "CORRECTED"
    assert web_as("admin-sub", "list_request_queue", queue="ON_HOLD")["applications"] == []
    web_as("admin-sub", "assign_task", application_id=life.general, assignee_id="staff-sub")
    assert web_as("staff-sub", "decide_application", application_id=life.general, decision="START_REVIEW")[
        "status"] == "UNDER_REVIEW"


def test_closing_a_held_request_keeps_the_record(life):
    register_deceased(life)
    assert web_as("admin3-sub", "close_held_application", application_id=life.renewal, reason="Holder deceased",
                  confirm=True)["error"] == "FORBIDDEN"
    out = web_as("admin-sub", "close_held_application", application_id=life.renewal,
                 reason="Holder deceased, renewal not needed", confirm=True)
    assert out["status"] == "CANCELLED"
    app = call("check_status", "admin-sub", application_id=life.renewal)
    assert app["status"] == "CANCELLED" and app["admin_hold"]["resolution"]["action"] == "CLOSED"
    doc = get("DOCUMENT", life.docs["NATIONAL_ID"])
    assert doc["status"] == "INVALID" and doc["status_before_invalidation"] == "EXPIRING_SOON"  # before the renewal
    assert not records().get_item(Key={"pk": f"UNIQUE#OPEN_RENEWAL#{life.docs['NATIONAL_ID']}", "sk": "META"}).get("Item")


def test_configured_rule_decides_which_documents_become_invalid(life, monkeypatch):
    monkeypatch.setenv("INVALIDATE_ON_DEATH", "NATIONAL_ID")
    _, out = register_deceased(life)
    assert out["invalidated_documents"] == [life.docs["NATIONAL_ID"]]
    assert get("DOCUMENT", life.docs["PASSPORT"])["status"] == "ACTIVE"


def test_suspension(life):
    args = dict(citizen_id=life.cid, status="SUSPENDED", reason="Identity under investigation")
    assert web_as("admin-sub", "set_citizen_status", **args)["error"] == "VALIDATION_ERROR"  # confirmation
    assert web_as("staff-sub", "set_citizen_status", confirm=True, **args)["error"] == "FORBIDDEN"
    assert call("set_citizen_status", "admin-sub", confirm=True, **args)["error"] == "FORBIDDEN"  # AI agent
    assert web_as("admin3-sub", "set_citizen_status", confirm=True, **args)["status"] == "SUSPENDED"
    assert web_as("staff-sub", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={},
                  citizen_id=life.cid, confirmed=True)["error"] == "INVALID_TRANSITION"
    assert get("DOCUMENT", life.docs["PASSPORT"])["status"] == "ACTIVE"  # documents are not changed
    assert web_as("admin3-sub", "set_citizen_status", citizen_id=life.cid, status="ACTIVE",
                  reason="Investigation closed, identity confirmed", confirm=True)["status"] == "ACTIVE"


# ---- Administration Portal and Citizen Portal ------------------------------------------------------
@pytest.fixture
def portal(web):
    from conftest import sign_up_verified, staff_user, token_for, web_call
    for email, name in (("ada@example.com", "Ada Admin"), ("bea@example.com", "Bea Admin")):
        sub = staff_user(web, email, "ADMIN", name=name)
        web.records.update_item(Key={"pk": f"USER#{sub}", "sk": "META"}, UpdateExpression="SET lifecycle_authority = :t",
                                ExpressionAttributeValues={":t": True})
    form = sign_up_verified(web)
    web.citizen_email = form["email"]
    token = token_for(web, form["email"])
    web.cid = web_call("complete_registration", token)["citizen"]["citizen_id"]
    web_call("add_document", token, document_type="PASSPORT", document_number="SP-DEMO-9", issue_date="2020-01-01",
             expiry_date="2030-01-01")
    return web


def _sign_in(script, email):
    from conftest import PASSWORD
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def test_two_administrators_register_a_death_in_the_portal(portal):
    at = _sign_in("admin_app.py", "ada@example.com")
    at.sidebar.radio(key="admin_section").set_value("adm_lifecycle").run()
    at.text_input(key="lc_cid").input(portal.cid).run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    at.date_input(key="lc_dod").set_value(FIXED_NOW.date() - timedelta(days=5))  # not tied to the real clock
    at.text_input(key="lc_evidence").input("DEMO-DEATH-CERT-0002")
    at.text_area(key="lc_reason").input("Certificate checked at the civil registry desk")
    at.button(key="lc_deceased_submit").click().run()
    assert any("confirmation" in e.value for e in at.error)  # explicit confirmation required
    at.checkbox(key="lc_confirm").check()
    at.button(key="lc_deceased_submit").click().run()
    assert "Request recorded. Another authorized administrator must review it." in [s.value for s in at.success]
    assert "You made this request, so another authorized administrator must review it." in [i.value for i in at.info]
    second = _sign_in("admin_app.py", "bea@example.com")
    second.sidebar.radio(key="admin_section").set_value("adm_lifecycle").run()
    second.checkbox(key="lc_review_confirm").check()
    second.button(key="lc_review_submit").click().run()
    assert "Review recorded: APPLIED." in [s.value for s in second.success], [e.value for e in second.error]
    citizen = _sign_in("app.py", portal.citizen_email)
    assert "This record is not active. New requests cannot be submitted. Contact the Renewal Centre." in \
        [w.value for w in citizen.warning]
    citizen.sidebar.radio(key="section_citizen").set_value("tab_documents").run()
    assert not citizen.exception
