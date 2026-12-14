"""The AI agent's tools through the Gateway: schema and handler agree, every tool checks identity, role
and ownership, agent writes wait for the person's confirmation, and the agent cannot make official
decisions. Also the runtime prompts and the shared chat in both portals."""
import inspect
import json
from datetime import timedelta
from pathlib import Path

import pytest

import handler
from conftest import FIXED_NOW, PASSWORD, agent_call, call, sign_up_verified, staff_user, token_for, web_as, web_call
from govease_core import common
from govease_core.service import GovEase

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
ORIGINAL = {"extract_document", "lookup_service", "submit_application", "check_status", "book_appointment",
            "translate_text"}
NEW = {"get_my_documents", "get_expiring_documents", "get_renewal_plan", "get_service_requirements",
       "calculate_renewal_fees", "submit_renewal", "get_my_applications", "get_payment_status", "get_document_status",
       "get_renewal_history", "get_admin_statistics", "get_unassigned_requests", "get_staff_workload",
       "get_walk_in_queue"}


def _doc(actor="alice-sub", expiry="2026-12-20", number="784-1990-1", dtype="NATIONAL_ID"):
    return call("add_document", actor, document_type=dtype, document_number=number, issue_date="2021-12-01",
                expiry_date=expiry)


# ---- schema, handler and Gateway target -----------------------------------------------------------
def test_schema_lists_exactly_the_agent_tools_and_matches_the_backend():
    names = [t["name"] for t in SPEC]
    assert len(names) == len(set(names)) and set(names) == set(handler.TOOLS)
    assert ORIGINAL | NEW <= set(names)
    for t in SPEC:
        props = set(t["inputSchema"]["properties"]) - {"actor_id"}
        assert t["inputSchema"]["properties"]["actor_id"]["description"] == "Set by the system. Leave empty."
        fn = handler.PLAIN_TOOLS.get(t["name"]) or getattr(GovEase, t["name"])
        params = set(inspect.signature(fn).parameters) - {"self", "actor"}
        assert props <= params, (t["name"], props - params)
        assert set(t["inputSchema"]["required"]) <= props, t["name"]
        assert t["name"] in handler.SERVICE_TOOLS or t["name"] in handler.PLAIN_TOOLS
    for name in handler.CONFIRM_TOOLS:
        assert "presses Confirm" in next(t for t in SPEC if t["name"] == name)["description"]
    official = {"decide_application", "update_application_status", "register_issued_document", "record_payment",
                "update_payment_status", "assign_task", "request_deceased_status", "review_lifecycle_case",
                "set_citizen_status", "update_document_status", "confirm_agent_action", "create_user", "update_user",
                "verify_external_document", "complete_simulated_payment", "start_payment"}
    assert not official & set(names)
    target = json.loads((ROOT / "agentcore" / "agentcore.json").read_text(encoding="utf-8"))["agentCoreGateways"][0][
        "targets"][0]
    assert target["lambdaFunctionArn"]["toolSchemaFile"] == "tool_specs/govease.json"
    assert target["lambdaFunctionArn"]["lambdaArn"].endswith(":function:workshop-govease-tools")


# ---- confirmation of agent writes ----------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    state = {"now": FIXED_NOW}
    monkeypatch.setattr(common, "utcnow", lambda: state["now"])
    return lambda minutes: state.__setitem__("now", state["now"] + timedelta(minutes=minutes))


def test_agent_writes_wait_for_the_persons_confirmation(people):
    doc = _doc()
    out = agent_call("submit_renewal", "alice-sub", document_id=doc["document_id"])
    assert out["confirmation_required"] is True and "Do not say it is done" in out["message"]
    assert (out["summary"]["action"], out["summary"]["fee"]) == ("SUBMIT_RENEWAL", 100)
    assert call("get_my_applications", "alice-sub")["applications"] == []  # nothing happened yet
    action_id = out["action_id"]
    assert agent_call("confirm_agent_action", "alice-sub", action_id=action_id)["error"] == "FORBIDDEN"  # not the AI
    assert web_as("bob-sub", "confirm_agent_action", action_id=action_id)["error"] == "FORBIDDEN"
    assert [a["action_id"] for a in web_as("alice-sub", "list_agent_actions")["actions"]] == [action_id]
    done = web_as("alice-sub", "confirm_agent_action", action_id=action_id)
    assert done["status"] == "SUBMITTED" and done["application_id"]
    assert web_as("alice-sub", "confirm_agent_action", action_id=action_id)["error"] == "INVALID_TRANSITION"
    assert [a["application_type"] for a in call("get_my_applications", "alice-sub")["applications"]] == ["RENEWAL"]
    assert web_as("alice-sub", "list_agent_actions")["actions"] == []


def test_actions_can_be_cancelled_and_expire(people, clock):
    args = dict(service_type="SVC-ID-RENEW", preferred_date="2026-12-15", time_slot="10:00")
    first = agent_call("book_appointment", "alice-sub", **args)
    assert first["summary"] == {"action": "BOOK_APPOINTMENT", "service": "National ID Renewal", "service_name_ar": None,
                                "date": "2026-12-15", "time_slot": "10:00", "branch": "MAIN"}
    assert web_as("alice-sub", "cancel_agent_action", action_id=first["action_id"])["status"] == "CANCELLED"
    assert web_as("alice-sub", "confirm_agent_action", action_id=first["action_id"])["error"] == "INVALID_TRANSITION"
    second = agent_call("book_appointment", "alice-sub", **args)
    clock(31)
    assert web_as("alice-sub", "confirm_agent_action", action_id=second["action_id"])["error"] == "INVALID_TRANSITION"
    assert call("list_appointments", "alice-sub")["appointments"] == []


def test_proposals_are_checked_before_anything_is_prepared(people):
    far = _doc(expiry="2030-01-01", number="784-1990-2")
    assert agent_call("submit_renewal", "alice-sub", document_id=far["document_id"])["error"] == "INVALID_TRANSITION"
    bob_doc = _doc("bob-sub", number="784-1985-9")
    assert agent_call("submit_renewal", "alice-sub", document_id=bob_doc["document_id"])["error"] == "FORBIDDEN"
    assert agent_call("submit_application", "staff-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
                      citizen_id=people.alice)["error"] == "FORBIDDEN"
    assert agent_call("book_appointment", "alice-sub", service_type="SVC-ID-RENEW",
                      preferred_date="2026-12-01")["error"] == "VALIDATION_ERROR"
    assert web_as("alice-sub", "list_agent_actions")["actions"] == []


# ---- identity, role and ownership ------------------------------------------------------------------
def test_citizen_tools_only_show_the_callers_own_records(people):
    bob_doc = _doc("bob-sub", number="784-1985-9")["document_id"]
    bob_app = call("submit_application", "bob-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
                   citizen_id=people.bob)["application_id"]
    for tool, args in (("get_my_documents", {"citizen_id": people.bob}), ("get_document_status", {"document_id": bob_doc}),
                       ("get_renewal_history", {"citizen_id": people.bob}),
                       ("get_renewal_history", {"document_id": bob_doc}),
                       ("get_expiring_documents", {"citizen_id": people.bob}),
                       ("calculate_renewal_fees", {"citizen_id": people.bob}),
                       ("get_my_applications", {"citizen_id": people.bob}),
                       ("get_service_requirements", {"document_id": bob_doc}),
                       ("get_payment_status", {"application_id": bob_app}), ("check_status", {"application_id": bob_app})):
        assert call(tool, "alice-sub", **args)["error"] == "FORBIDDEN", tool
        assert call(tool, "staff-sub", **args)["error"] == "FORBIDDEN", tool  # not in the staff member's scope
    assert "error" in call("get_my_documents", "stranger-sub")
    assert call("get_my_documents", "admin-sub", citizen_id=people.bob)["documents"][0]["document_id"] == bob_doc
    # The model cannot choose the identity: an actor_id in the arguments is replaced by the runtime, and the
    # backend ignores a citizen_id of someone else for citizens.
    assert call("get_my_documents", "bob-sub")["documents"][0]["masked_number"].endswith("85-9")


def test_citizen_read_tools(people):
    doc = _doc()["document_id"]
    docs = call("get_my_documents", "alice-sub")["documents"]
    assert docs[0]["masked_number"].endswith("90-1") and "784-1990-1" not in str(docs) and "document_number" not in docs[0]
    expiring = call("get_expiring_documents", "alice-sub", within_days=30)["documents"]
    assert [(d["document_id"], d["days_remaining"], d["status"]) for d in expiring] == [(doc, 8, "EXPIRING_SOON")]
    renewal = call("get_service_requirements", "alice-sub", document_id=doc)
    assert renewal["kind"] == "RENEWAL" and renewal["can_submit"] is True
    service = call("get_service_requirements", "alice-sub", service_type="SVC-ID-RENEW")
    assert (service["service_id"], service["fee"]) == ("SVC-ID-RENEW", 100)
    assert call("get_service_requirements", "alice-sub")["error"] == "VALIDATION_ERROR"
    fees = call("calculate_renewal_fees", "alice-sub", document_ids=[doc])
    assert fees["lines"][0]["fee"] == 100 and fees["totals"] == [{"currency": "CURRENCY_NOT_CONFIGURED", "total": 100}]
    assert call("calculate_renewal_fees", "alice-sub", document_ids=["DOC-NOPE"])["error"] == "NOT_FOUND"
    assert call("get_document_status", "alice-sub", document_id=doc)["renewal_in_progress"] is None
    app = call("submit_renewal", "alice-sub", document_id=doc, contact_phone="+971 50 123 4567")["application_id"]
    mine = call("get_my_applications", "alice-sub")["applications"]
    assert [(a["application_id"], a["application_type"], a["status"]) for a in mine] == [(app, "RENEWAL", "SUBMITTED")]
    assert call("get_my_applications", "alice-sub", status="APPROVED")["applications"] == []
    pay = call("get_payment_status", "alice-sub", application_id=app)
    assert (pay["fee"], pay["next_step"], pay["payments"]) == (100, "PAYMENT_DUE_AFTER_APPROVAL", [])
    history = call("get_renewal_history", "alice-sub", document_id=doc)["renewals"]
    assert [(h["status"], h["application_status"]) for h in history] == [("IN_PROGRESS", "SUBMITTED")]
    status = call("get_document_status", "alice-sub", document_id=doc)
    assert status["status"] == "UNDER_RENEWAL" and status["renewal_in_progress"]["application_id"] == app


def test_admin_tools_follow_role_and_scope(people, env):
    for tool in ("get_admin_statistics", "get_unassigned_requests", "get_staff_workload"):
        assert call(tool, "alice-sub")["error"] == "FORBIDDEN", tool
    app = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
               citizen_id=people.alice)["application_id"]
    stats = call("get_admin_statistics", "admin-sub")
    assert stats["scope"] == "ALL" and stats["kpis"]["new_other_requests"] == 1
    assert call("get_admin_statistics", "staff-sub")["scope"] == "DEPARTMENT_AND_ASSIGNED"
    unassigned = call("get_unassigned_requests", "admin-sub")["applications"]
    assert [(a["application_id"], a["days_waiting"]) for a in unassigned] == [(app, 0)]
    assert call("get_unassigned_requests", "staff-sub")["applications"] == []  # outside their department
    assert call("get_staff_workload", "admin-sub")["scope"] == "ALL"
    assert call("get_staff_workload", "staff-sub")["scope"] == "SELF"
    ticket = web_as("staff-sub", "issue_walkin_ticket", citizen_id=people.alice, service_type="SVC-ID-RENEW")
    public = call("get_walk_in_queue", "alice-sub")
    assert public["waiting"][0]["ticket_number"] == ticket["ticket_number"] and people.alice not in str(public)
    staff = call("get_walk_in_queue", "staff-sub")
    assert staff["waiting"][0]["ticket_number"] == "A-001" and people.alice not in str(staff)


def test_agent_cannot_make_official_decisions(people):
    app = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
               citizen_id=people.alice)["application_id"]
    web_as("admin-sub", "assign_task", application_id=app, assignee_id="staff-sub")
    assert agent_call("decide_application", "staff-sub", application_id=app, decision="APPROVE")["error"] == "FORBIDDEN"
    assert agent_call("update_application_status", "staff-sub", application_id=app,
                      new_status="UNDER_REVIEW")["error"] == "FORBIDDEN"
    assert agent_call("create_document_upload", "staff-sub", file_name="x.pdf", content_type="application/pdf",
                      size_bytes=10, sha256="a" * 64, purpose="ISSUED", citizen_id=people.alice)["error"] == "FORBIDDEN"
    assert agent_call("request_deceased_status", "admin-sub", citizen_id=people.alice, date_of_death="2026-12-01",
                      evidence_reference="X-1", reason="reason long enough", confirm=True)["error"] == "FORBIDDEN"
    assert agent_call("assign_task", "admin-sub", application_id=app, assignee_id="staff2-sub")["error"] == "FORBIDDEN"


# ---- runtime ---------------------------------------------------------------------------------------
def test_prompts_language_and_payload():
    from actor_context import apply_actor
    from prompts import build_content, system_prompt
    citizen, admin = system_prompt("citizen", "en", "Saturday"), system_prompt("admin", "ar", "Saturday")
    assert "single upload button" in citizen and "press Confirm" in citizen and "English or Arabic" in citizen
    assert "Answer in Arabic" in admin and "get_staff_workload" in admin
    for text in (citizen, admin):
        assert "You cannot approve" in text and "declare anyone deceased" in text and "record or confirm payments" in text
    mentioned = citizen + admin
    assert all(name in mentioned for name in NEW), [n for n in NEW if n not in mentioned]
    assert build_content({"prompt": "Hi", "document_key": "citizens/C/1.pdf"}) == [
        {"text": "Hi\n(Uploaded document key: citizens/C/1.pdf)"}]
    use = apply_actor({"input": {"actor_id": "someone-else", "access_token": "t", "document_id": "D"}}, "alice-sub")
    assert use["input"] == {"document_id": "D", "actor_id": "alice-sub"}


# ---- chat in the portals -----------------------------------------------------------------------------
def _sign_in(script, email):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def test_citizen_chat_shows_messages_and_confirmations_in_one_conversation(web):
    form = sign_up_verified(web)
    token = token_for(web, form["email"])
    web_call("complete_registration", token)
    sub = web_call("get_my_profile", token)["actor_id"]
    at = _sign_in("app.py", form["email"])
    at.sidebar.radio(key="section_citizen").set_value("tab_assistant").run()
    assert len(at.chat_input) == 1  # the single input, with the upload button attached
    at.chat_input[0].set_value("Which documents expire soon?").run()
    assert web.agent.calls[-1]["mode"] == "citizen" and web.agent.calls[-1]["prompt"] == "Which documents expire soon?"
    # The assistant prepared a booking (as it would through the Gateway); the citizen confirms it here.
    action = agent_call("book_appointment", sub, service_type="SVC-ID-RENEW", preferred_date="2026-12-15",
                        time_slot="11:00")
    at.run()
    assert any("Book appointment" in m.value for m in at.markdown)
    at.button(key=f"ac_ok_{action['action_id']}").click().run()
    assert not at.exception
    messages = [m for m in at.session_state["history"]]
    assert messages[1] == ("user", "Which documents expire soon?") and messages[-1][1].startswith("Done. Reference: APT-")
    assert web_call("list_appointments", token)["appointments"][0]["time_slot"] == "11:00"


def test_chat_input_with_a_file_is_handled_as_an_upload():
    from types import SimpleNamespace
    from govease_web.assistant_chat import _parse
    upload = SimpleNamespace(name="id.pdf")
    assert _parse(SimpleNamespace(text="Please check", files=[upload])) == ("Please check", [upload])
    assert _parse({"text": "", "files": [upload]}) == ("", [upload])
    assert _parse("hello") == ("hello", []) and _parse(None) == ("", [])


def test_admin_assistant_in_the_administration_portal(web):
    staff_user(web, "ada@example.com", "ADMIN", name="Ada Admin")
    at = _sign_in("admin_app.py", "ada@example.com")
    at.sidebar.radio(key="admin_section").set_value("adm_assistant").run()
    at.chat_input[0].set_value("How many requests are unassigned?").run()
    sent = web.agent.calls[-1]
    assert (sent["mode"], sent["language"]) == ("admin", "en") and "token" not in str(sent)
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    at.chat_input[0].set_value("ما عبء العمل؟").run()
    assert web.agent.calls[-1]["language"] == "ar"
