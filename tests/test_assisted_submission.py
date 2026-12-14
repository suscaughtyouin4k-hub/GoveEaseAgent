"""Staff-assisted application submission: citizen search, verified registration, consent and identity
checks (assisted sessions), submission on behalf of citizens, channel and ticket links, approval by a
different employee, audit and notifications."""
from datetime import timedelta

import boto3
import pytest

import handler as lambda_handler
from conftest import FIXED_NOW, call, ctx, web_as
from govease_core import common, identity

ALICE_NID = "784199012345671"
GENERAL = dict(service_type="SVC-ADDRESS-CHANGE", form_data={"new_address": "Villa 1"}, confirmed=True)


def records():
    return boto3.resource("dynamodb").Table("workshop-govease-records").scan()["Items"]


def audits(target_id, action=None):
    return [i for i in records() if i.get("entity_type") == "AUDIT" and i.get("target_id") == target_id
            and (action is None or i["action"] == action)]


def assist(cid, staff="staff-sub", nid=ALICE_NID, **kw):
    return web_as(staff, "start_assisted_session", citizen_id=cid, verification_method="ID_DOCUMENT_CHECKED",
                  consent=True, id_number_checked=nid, **kw)


@pytest.fixture
def clock(monkeypatch):
    state = {"now": FIXED_NOW}
    monkeypatch.setattr(common, "utcnow", lambda: state["now"])
    return lambda minutes: state.__setitem__("now", state["now"] + timedelta(minutes=minutes))


# ---- search -----------------------------------------------------------------------------------
def test_staff_search_citizens_with_minimal_details(people):
    for query, matched in ((ALICE_NID, "NATIONAL_ID"), (people.alice, "CITIZEN_ID"),
                           ("alice@example.com", "EMAIL"), ("alice ex", "NAME")):
        found = web_as("staff-sub", "search_citizens", query=query)["citizens"]
        assert [(c["citizen_id"], c["matched_by"]) for c in found] == [(people.alice, matched)], query
    hit = found[0]
    assert hit["national_id_masked"].endswith("5671") and ALICE_NID not in str(hit)
    assert hit["email_masked"] == "a***@example.com" and "phone" not in hit
    assert web_as("staff-sub", "search_citizens", query="nobody here")["citizens"] == []
    assert web_as("staff-sub", "search_citizens", query="al")["error"] == "VALIDATION_ERROR"
    assert web_as("alice-sub", "search_citizens", query="bob example")["error"] == "FORBIDDEN"
    assert call("search_citizens", "staff-sub", query="bob example")["error"] == "FORBIDDEN"  # not the AI agent
    assert len(audits("SEARCH", "SEARCH")) == 5


# ---- consent, identity and impersonation --------------------------------------------------------
def test_staff_cannot_act_for_a_citizen_without_consent_and_identity_check(people):
    assert web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "get_citizen", citizen_id=people.alice)["error"] == "FORBIDDEN"
    bad = dict(citizen_id=people.alice, verification_method="ID_DOCUMENT_CHECKED", id_number_checked=ALICE_NID)
    assert web_as("staff-sub", "start_assisted_session", consent=False, **bad)["error"] == "VALIDATION_ERROR"
    wrong = web_as("staff-sub", "start_assisted_session", consent=True,
                   **{**bad, "id_number_checked": "784198512345672"})
    assert wrong["error"] == "FORBIDDEN"
    assert audits(people.alice, "ASSIST_DENIED")[0]["changes"]["reason"] == "ID_NUMBER_MISMATCH"
    assert call("start_assisted_session", "staff-sub", consent=True, **bad)["error"] == "FORBIDDEN"  # AI agent
    assert web_as("alice-sub", "start_assisted_session", consent=True, **bad)["error"] == "FORBIDDEN"
    session = assist(people.alice)
    assert (session["status"], session["staff_user_id"], session["citizen_consent"]) == ("ACTIVE", "staff-sub", True)
    assert web_as("staff-sub", "get_citizen", citizen_id=people.alice)["citizen_id"] == people.alice
    # The session belongs to this employee and this citizen only.
    assert web_as("staff2-sub", "submit_application", citizen_id=people.alice, **GENERAL)["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "submit_application", citizen_id=people.bob, **GENERAL)["error"] == "FORBIDDEN"
    assert web_as("staff2-sub", "end_assisted_session", assistance_id=session["assistance_id"])["error"] == "FORBIDDEN"
    assert call("submit_application", "staff-sub", citizen_id=people.alice, **GENERAL)["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "list_assisted_sessions")["sessions"][0]["full_name"] == "Alice Example"
    assert web_as("staff-sub", "end_assisted_session", assistance_id=session["assistance_id"])["status"] == "ENDED"
    assert web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)["error"] == "FORBIDDEN"
    # The citizen is told that staff are helping them.
    notes = call("list_notifications", "alice-sub")["notifications"]
    assert any(n["type"] == "ASSISTED_SESSION" for n in notes)


def test_sessions_expire(people, clock):
    assist(people.alice)
    clock(121)
    assert web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)["error"] == "FORBIDDEN"
    assert web_as("staff-sub", "list_assisted_sessions")["sessions"] == []


def test_staff_cannot_assist_themselves(people, env):
    web_as("admin-sub", "update_user", user_id="staff-sub", citizen_id=people.alice)
    assert assist(people.alice)["error"] == "FORBIDDEN"


def test_authorized_representative(people):
    base = dict(citizen_id=people.alice, verification_method="AUTHORIZED_REPRESENTATIVE", consent=True)
    assert web_as("staff-sub", "start_assisted_session", **base)["error"] == "VALIDATION_ERROR"
    assert web_as("staff-sub", "start_assisted_session", representative_name="Alice", representative_id=ALICE_NID,
                  authority_reference="POA-1", **base)["error"] == "VALIDATION_ERROR"
    session = web_as("staff-sub", "start_assisted_session", representative_name="Rami Rep",
                     representative_id="784197012345673", authority_reference="POA-2026-001", **base)
    assert session["verification_method"] == "AUTHORIZED_REPRESENTATIVE"
    app = web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)
    assert app["citizen_confirmation"] == "REPRESENTATIVE"
    start = audits(people.alice, "ASSIST_START")[0]["changes"]
    assert start["authority_reference"] == "POA-2026-001"


# ---- submission ---------------------------------------------------------------------------------
def test_assisted_new_application_records_channel_submitter_audit_and_notifies(people):
    assist(people.alice)
    assert web_as("staff-sub", "submit_application", citizen_id=people.alice,
                  **{**GENERAL, "confirmed": False})["error"] == "VALIDATION_ERROR"
    assert web_as("staff-sub", "submit_application", citizen_id=people.alice,
                  **{**GENERAL, "service_type": "Made-up service"})["error"] == "NOT_FOUND"
    out = web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)
    assert (out["application_channel"], out["assisted"], out["submitted_by_role"]) == ("ONLINE", True, "STAFF_AGENT")
    app = call("check_status", "alice-sub", application_id=out["application_id"])
    assert (app["citizen_id"], app["submitted_by"], app["application_channel"]) == (people.alice, "staff-sub", "ONLINE")
    created = audits(out["application_id"], "CREATE")[0]
    assert created["actor_id"] == "staff-sub" and created["changes"]["assistance_id"] == app["assistance_id"]
    note = next(n for n in call("list_notifications", "alice-sub")["notifications"]
                if n["related_id"] == out["application_id"])
    assert "on your behalf" in note["message"]
    # Citizens' own submissions are ONLINE.
    own = call("submit_application", "bob-sub", citizen_id=people.bob, service_type="SVC-ADDRESS-CHANGE", form_data={})
    assert (own["application_channel"], call("check_status", "bob-sub", application_id=own["application_id"])
            ["submitted_by"]) == ("ONLINE", "bob-sub")


def test_assisted_walkin_renewal_is_linked_to_the_ticket(people):
    doc = call("add_document", "alice-sub", document_type="NATIONAL_ID", document_number="784-1990-1",
               issue_date="2021-12-01", expiry_date="2026-12-20")
    ticket = web_as("staff-sub", "issue_walkin_ticket", citizen_id=people.alice, service_type="SVC-ID-RENEW")
    web_as("staff-sub", "call_next_ticket", counter="2")
    assert assist(people.alice)["ticket_id"] == ticket["ticket_id"]
    prep = web_as("staff-sub", "prepare_renewal", document_id=doc["document_id"])
    assert prep["can_submit"] is True
    out = web_as("staff-sub", "submit_application", service_type="SVC-ID-RENEW", form_data={}, citizen_id=people.alice,
                 document_id=doc["document_id"], application_type="RENEWAL", confirmed=True)
    app = call("check_status", "alice-sub", application_id=out["application_id"])
    assert (app["application_channel"], app["ticket_id"], app["ticket_number"], app["submitted_by"]) == \
           ("WALK_IN", ticket["ticket_id"], "A-001", "staff-sub")
    assert app["confirmed_by_citizen"] is False and app["citizen_confirmation"] == "IN_PERSON"
    queue = web_as("staff-sub", "queue_dashboard")["live"][0]
    assert queue["application_ids"] == [out["application_id"]]
    note = next(n for n in call("list_notifications", "alice-sub")["notifications"]
                if n["related_id"] == out["application_id"])
    assert "at the Renewal Centre" in note["message"]


def test_staff_upload_and_extraction_for_the_citizen(people, env):
    """The document upload and extraction tools accept the citizen while the session is active."""
    slot = dict(citizen_id=people.alice, file_name="id.png", content_type="image/png", size_bytes=10, sha256="a" * 64)
    assert web_as("staff-sub", "create_document_upload", **slot)["error"] == "FORBIDDEN"
    assist(people.alice)
    upload = web_as("staff-sub", "create_document_upload", **slot)
    assert upload["document_key"].startswith(f"citizens/{people.alice}/documents/")


# ---- verified registration ------------------------------------------------------------------------
NEW = dict(full_name="Noor Walkin", national_id="784200012345679", email="noor@example.com", consent=True)


def test_staff_register_a_verified_citizen_and_start_a_session(people, monkeypatch):
    assert web_as("staff-sub", "register_verified_citizen", id_number_checked="784200012345670",
                  **NEW)["error"] == "VALIDATION_ERROR"
    assert web_as("staff-sub", "register_verified_citizen", id_number_checked=NEW["national_id"],
                  **{**NEW, "consent": False})["error"] == "VALIDATION_ERROR"
    assert call("register_verified_citizen", "staff-sub", id_number_checked=NEW["national_id"], **NEW)["error"] == "FORBIDDEN"
    out = web_as("staff-sub", "register_verified_citizen", id_number_checked=NEW["national_id"], **NEW)
    citizen = out["citizen"]
    assert (citizen["identity_verified"], citizen["identity_verified_by"], citizen["registered_by"]) == \
           (True, "staff-sub", "staff-sub")
    assert out["assistance"]["status"] == "ACTIVE"
    assert web_as("staff-sub", "submit_application", citizen_id=citizen["citizen_id"], **GENERAL)["assisted"] is True
    assert web_as("staff-sub", "register_verified_citizen", id_number_checked=NEW["national_id"],
                  **NEW)["error"] == "CONFLICT"
    monkeypatch.setenv("STAFF_CAN_REGISTER_CITIZENS", "false")
    other = {**NEW, "national_id": "784200112345678", "email": "z@example.com"}
    assert web_as("staff-sub", "register_verified_citizen", id_number_checked=other["national_id"],
                  **other)["error"] == "FORBIDDEN"
    assert "citizen" in web_as("admin-sub", "register_verified_citizen", id_number_checked=other["national_id"], **other)


def _complete_registration(sub, email, national_id):
    original = identity.verify
    identity.verify = lambda token: identity.Identity(sub=sub, username=email, attributes={
        "sub": sub, "email": email, "email_verified": "true", "name": "Noor Walkin"})
    try:
        return lambda_handler.handler({"access_token": "t", "national_id": national_id}, ctx("complete_registration"))
    finally:
        identity.verify = original


def test_verified_walkin_citizen_can_open_an_online_account_later(people):
    cid = web_as("staff-sub", "register_verified_citizen", id_number_checked=NEW["national_id"], **NEW)["citizen"]["citizen_id"]
    assert _complete_registration("intruder-sub", "other@example.com", NEW["national_id"])["error"] == "CONFLICT"
    out = _complete_registration("noor-sub", "noor@example.com", NEW["national_id"])
    assert out["linked_existing_record"] is True and out["citizen"]["citizen_id"] == cid
    assert call("get_my_profile", "noor-sub")["citizen"]["citizen_id"] == cid
    assert _complete_registration("noor2-sub", "noor@example.com", NEW["national_id"])["error"] == "CONFLICT"


# ---- approval by a different employee --------------------------------------------------------------
def _index_staff(env):
    for uid in ("staff-sub", "staff2-sub"):
        env.records.update_item(Key={"pk": f"USER#{uid}", "sk": "META"}, UpdateExpression="SET gsi2pk = :p, gsi2sk = :s",
                                ExpressionAttributeValues={":p": "ROLE#STAFF_AGENT", ":s": f"{uid}@example.com"})


def test_approval_prefers_a_different_employee(people, env, monkeypatch):
    _index_staff(env)
    monkeypatch.setenv("AUTO_ASSIGN_ON_SUBMIT", "true")
    assist(people.alice)
    out = web_as("staff-sub", "submit_application", citizen_id=people.alice, **GENERAL)
    app = call("check_status", "alice-sub", application_id=out["application_id"])
    assert app["assignee"] == "staff2-sub"  # staff-sub would win the tie, but submitted it
    # Assigning it back to the submitter is possible but flagged.
    task = web_as("admin-sub", "assign_task", application_id=out["application_id"], assignee_id="staff-sub",
                  reason="Only Arabic speaker on shift")
    assert "ASSIGNEE_SUBMITTED" in task["warnings"]
    web_as("staff-sub", "decide_application", application_id=out["application_id"], decision="START_REVIEW")
    web_as("staff-sub", "decide_application", application_id=out["application_id"], decision="APPROVE")
    decision = next(a for a in audits(out["application_id"], "DECISION"))
    assert decision["changes"]["decided_by_submitter"] is True


def test_citizen_submissions_still_auto_assign_normally(people, env, monkeypatch):
    _index_staff(env)
    monkeypatch.setenv("AUTO_ASSIGN_ON_SUBMIT", "true")
    out = call("submit_application", "alice-sub", citizen_id=people.alice, service_type="SVC-ADDRESS-CHANGE",
               form_data={})
    assert call("check_status", "alice-sub", application_id=out["application_id"])["assignee"] == "staff-sub"


# ---- Administration Portal -------------------------------------------------------------------------
@pytest.fixture
def desk(web):
    from conftest import sign_up_verified, staff_user, token_for, web_call
    web.staff_sub = staff_user(web, "desk@example.com", "STAFF_AGENT", department="Civil Registry", name="Dana Desk")
    form = sign_up_verified(web)
    token = token_for(web, form["email"])
    web.citizen = web_call("complete_registration", token)["citizen"]
    web.citizen_token = token
    return web


def _portal():
    from pathlib import Path
    from streamlit.testing.v1 import AppTest
    from conftest import PASSWORD
    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "web-ui" / "admin_app.py"), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input("desk@example.com")
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value("adm_assisted").run()
    assert not at.exception, at.exception
    return at


def test_portal_assisted_submission_end_to_end(desk):
    from conftest import web_call
    at = _portal()
    at.text_input(key="as_query").input("alice@example.com")
    at.button(key="as_search").click().run()
    assert at.selectbox(key="as_found").value == desk.citizen["citizen_id"]
    at.text_input(key="as_idnum").input("WRONG-NUMBER")
    at.checkbox(key="as_consent").check()
    at.button(key="as_start").click().run()
    assert "The identity document checked does not match this citizen's record" in [e.value for e in at.error]
    at.text_input(key="as_idnum").input(desk.citizen["national_id"])
    at.button(key="as_start").click().run()
    assert "Assisted session started. The citizen has been notified." in [s.value for s in at.success]
    assert at.selectbox(key="as_pick").value == desk.citizen["citizen_id"]
    at.radio(key="as_view").set_value("as_new").run()
    sid = at.selectbox(key=f"as_nw_service_{desk.citizen['citizen_id']}").value
    at.button(key=f"as_nw_submit_{sid}").click().run()
    assert at.error  # the citizen's confirmation is required
    at.checkbox(key=f"as_nw_confirm_{sid}").check()
    at.button(key=f"as_nw_submit_{sid}").click().run()
    done = [s.value for s in at.success if "submitted for the citizen (Online)" in s.value]
    assert done, [s.value for s in at.success] + [e.value for e in at.error]
    apps = web_call("list_applications", desk.citizen_token)["applications"]
    assert apps[0]["application_channel"] == "ONLINE" and apps[0]["submitted_by"] == desk.staff_sub
    at.radio(key="as_view").set_value("as_documents").run()
    at.radio(key="as_view").set_value("as_renew").run()
    assert not at.exception and not at.error
    at.button(key="as_end").click().run()
    assert "Assisted session ended." in [i.value for i in at.info]


def test_portal_registers_a_verified_citizen(desk):
    at = _portal()
    at.text_input(key="as_rg_name").input("Noor Walkin")
    at.text_input(key="as_rg_nid").input("784200012345679")
    at.text_input(key="as_rg_check").input("784200012345679")
    at.text_input(key="as_rg_email").input("noor@example.com")
    at.checkbox(key="as_rg_consent").check()
    at.button(key="as_rg_submit").click().run()
    assert any(s.value.endswith("registered and verified.") for s in at.success), [e.value for e in at.error]
    assert at.radio(key="as_view").value == "as_documents"
