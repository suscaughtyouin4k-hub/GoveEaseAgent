"""Renewal Process Management: versioned, validated service and renewal process configuration,
enforced in applications, and shared with lookup_service, the Citizen Portal and the AI agent."""
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import (FIXED_NOW, PASSWORD, call, issue_document, sign_up_verified, staff_user, token_for, web_call)
from govease_core import config

ROOT = Path(__file__).resolve().parents[1]
PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CITIZEN_APP = str(ROOT / "web-ui" / "app.py")
CIVIL = "Civil Registry"
TODAY = FIXED_NOW.date()

PASSPORT_RENEWAL = dict(
    name_en="Passport Renewal (demo)", name_ar="تجديد جواز السفر (تجريبي)", service_type="RENEWAL",
    document_type="PASSPORT", department=CIVIL, description="Renew a passport that is expiring or expired.",
    fee="300", currency="AED", processing_days=10, validity_months=60, required_documents=["Current passport"],
    eligibility_rules={"renewal_window_days": 180, "allow_expired": True, "max_days_after_expiry": 365},
    eligibility_notes=["The applicant must be the passport holder"],
    approval_requirements={"approver_role": "STAFF_AGENT", "approval_note_required": False},
    workflow_stages=["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE", "EXTERNAL_ISSUANCE"],
    demonstration=True)


def _setup(env):
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL]))
    config.reset()
    staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.admin, env.civil = token_for(env, "admin@example.com"), token_for(env, "civil@example.com")
    form = sign_up_verified(env)
    env.citizen_email = form["email"]
    env.alice = token_for(env, form["email"])
    env.cid = web_call("complete_registration", env.alice)["citizen"]["citizen_id"]
    return env


@pytest.fixture
def pm(cognito):
    return _setup(cognito)


def create(env, service_id="SVC-PASSPORT-RENEW", **overrides):
    return web_call("create_process", env.admin, service_id=service_id, reason="Initial configuration",
                    **{**PASSPORT_RENEWAL, **overrides})


def passport(env, days):
    return web_call("add_document", env.alice, document_type="PASSPORT", document_number=f"SP-{abs(days):07d}",
                    issue_date="2016-01-01", expiry_date=(TODAY + timedelta(days=days)).isoformat())


def approve(env, aid):
    web_call("assign_task", env.admin, application_id=aid, assignee_id=env.civil_sub)
    for decision in ("START_REVIEW", "APPROVE"):
        out = web_call("decide_application", env.civil, application_id=aid, decision=decision)
        assert "error" not in out, out


# ---- configuration and validation -------------------------------------------------------------
def test_create_process_with_every_field(pm):
    env = pm
    out = create(env)
    assert out["process_version"] == 1 and out["status"] == "ACTIVE"
    assert (out["name"], out["name_ar"], out["service_type"], out["document_type"], out["department"]) == \
           ("Passport Renewal (demo)", "تجديد جواز السفر (تجريبي)", "RENEWAL", "PASSPORT", CIVIL)
    assert (out["fee"], out["currency"], out["timeline_days"], out["validity_months"]) == (300, "AED", 10, 60)
    assert out["eligibility_rules"] == {"renewal_window_days": 180, "allow_expired": True, "max_days_after_expiry": 365}
    assert out["approval_requirements"]["approver_role"] == "STAFF_AGENT"
    assert out["requirements"] == ["The applicant must be the passport holder"]
    history = web_call("get_process", env.admin, service_id="SVC-PASSPORT-RENEW")["versions"]
    assert [h["version"] for h in history] == [1] and history[0]["reason"] == "Initial configuration"
    assert create(env)["error"] == "CONFLICT"


@pytest.mark.parametrize("override, problem", [
    ({"name_ar": "Passport renewal"}, "name_ar must be written in Arabic"),
    ({"service_type": "SOMETHING"}, "service_type must be NEW_ISSUANCE or RENEWAL"),
    ({"document_type": "SPACESHIP"}, "document_type must be one of"),
    ({"department": "Moon Office"}, "department must be one of"),
    ({"currency": None}, "currency (3-letter code such as AED) is required"),
    ({"fee": "-5"}, "fee must be zero or a positive amount"),
    ({"processing_days": 0}, "processing_days must be between 1 and 365"),
    ({"validity_months": None}, "validity_months is required"),
    ({"eligibility_rules": {}}, "renewal_window_days is required"),
    ({"eligibility_rules": {"renewal_window_days": 90, "allow_expired": False, "max_days_after_expiry": 30}},
     "max_days_after_expiry applies only"),
    ({"workflow_stages": ["SUBMISSION", "APPROVAL", "PAYMENT", "ISSUANCE"]}, "must include REVIEW"),
    ({"workflow_stages": ["SUBMISSION", "REVIEW", "APPROVAL", "ISSUANCE"]}, "fee needs the PAYMENT stage"),
    ({"fee": "0", "currency": None}, "PAYMENT stage needs a fee"),
    ({"workflow_stages": ["SUBMISSION", "APPROVAL", "REVIEW", "PAYMENT", "ISSUANCE"]}, "must follow the order"),
    ({"workflow_stages": ["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE", "SKIP_CHECKS"]},
     "unknown workflow stages"),
    ({"approval_requirements": {"approver_role": "AI_AGENT"}}, "approver_role must be STAFF_AGENT or ADMIN"),
])
def test_invalid_configurations_are_refused(pm, override, problem):
    env = pm
    out = create(env, **override)
    assert out["error"] == "VALIDATION_ERROR" and problem in out["message"], out
    assert web_call("get_process", env.admin, service_id="SVC-PASSPORT-RENEW")["error"] == "NOT_FOUND"


def test_new_issuance_rules(pm):
    env = pm
    bad = create(env, "SVC-PASSPORT-NEW", service_type="NEW_ISSUANCE")
    assert bad["error"] == "VALIDATION_ERROR"
    assert "renewal eligibility periods apply only to RENEWAL" in bad["message"]
    assert "EXTERNAL_ISSUANCE is available only for RENEWAL" in bad["message"]
    ok = create(env, "SVC-PASSPORT-NEW", service_type="NEW_ISSUANCE", name_en="New Passport (demo)",
                name_ar="إصدار جواز سفر جديد (تجريبي)", eligibility_rules={"one_valid_document_per_type": True},
                workflow_stages=["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE"])
    assert ok["service_type"] == "NEW_ISSUANCE" and ok["eligibility_rules"] == {"one_valid_document_per_type": True}


def test_only_admins_in_the_portal_change_configuration(pm):
    env = pm
    assert create(env)["process_version"] == 1
    for token in (env.civil, env.alice):
        assert web_call("update_process", token, service_id="SVC-PASSPORT-RENEW", expected_version=1, reason="nope!",
                        fee="1")["error"] == "FORBIDDEN"
        assert web_call("set_process_status", token, service_id="SVC-PASSPORT-RENEW", active=False,
                        reason="nope!")["error"] == "FORBIDDEN"
    admin_sub = next(u["user_id"] for u in web_call("list_staff", env.admin)["staff"] if u["email"] == "admin@example.com")
    assert call("update_process", admin_sub, service_id="SVC-PASSPORT-RENEW", expected_version=1, reason="via agent",
                fee="1")["error"] == "FORBIDDEN"  # AI agent channel
    assert web_call("list_processes", env.civil)["processes"]  # staff may read
    spec = {t["name"] for t in json.loads((ROOT / "tool_specs" / "govease.json").read_text(encoding="utf-8"))}
    assert not spec & {"create_process", "update_process", "set_process_status", "list_processes", "get_process"}
    assert "list_service_catalog" in spec


# ---- versioning -------------------------------------------------------------------------------
def test_versions_and_existing_applications_keep_their_terms(pm):
    env = pm
    create(env)
    doc = passport(env, 30)
    first = web_call("submit_application", env.alice, service_type="", form_data={}, citizen_id=env.cid,
                     document_id=doc["document_id"], confirmed=True)
    assert first["service_id"] == "SVC-PASSPORT-RENEW" and first["fee"] == 300
    # Stale edits are refused; a correct edit publishes version 2.
    assert web_call("update_process", env.admin, service_id="SVC-PASSPORT-RENEW", expected_version=0,
                    reason="Raise fee", fee="450")["error"] == "CONFLICT"
    v2 = web_call("update_process", env.admin, service_id="SVC-PASSPORT-RENEW", expected_version=1,
                  reason="New fee schedule", fee="450", required_documents=["Current passport", "Proof of address"])
    assert v2["process_version"] == 2 and v2["fee"] == 450
    history = web_call("get_process", env.admin, service_id="SVC-PASSPORT-RENEW")["versions"]
    assert [h["version"] for h in history] == [2, 1]
    assert set(history[0]["changed_fields"]) == {"fee", "required_documents"} and history[1]["config"]["fee"] == 300
    # The open application keeps version 1: fee, requirements and the amount actually charged.
    tracked = web_call("check_status", env.alice, application_id=first["application_id"])
    assert tracked["process_version"] == 1 and tracked["process_snapshot"]["fee"] == 300
    assert tracked["process_snapshot"]["required_documents"] == ["Current passport"]
    approve(env, first["application_id"])
    assert web_call("start_payment", env.alice, application_id=first["application_id"])["amount"] == 300
    # A new request uses version 2.
    assert web_call("lookup_service", env.alice, service_type="SVC-PASSPORT-RENEW")["fee"] == 450
    audit = web_call("query_audit_log", env.admin, entity_type="SERVICE", entity_id="SVC-PASSPORT-RENEW")["entries"]
    assert {e["action"] for e in audit} == {"CREATE", "UPDATE"}
    assert next(e for e in audit if e["action"] == "UPDATE")["changes"]["fee"] == {"from": "300", "to": "450"}


def test_legacy_service_edits_are_versioned_too(pm):
    env = pm
    out = web_call("update_service", env.admin, service_id="SVC-ID-RENEW", fee=120)
    assert out["process_version"] == 1
    history = web_call("get_process", env.admin, service_id="SVC-ID-RENEW")["versions"]
    assert [h["version"] for h in history] == [1]


# ---- activation and catalog -------------------------------------------------------------------
def test_deactivated_processes_are_not_offered(pm):
    env = pm
    create(env)
    doc = passport(env, 30)
    assert web_call("set_process_status", env.admin, service_id="SVC-PASSPORT-RENEW", active=False,
                    reason="Suspended for review")["status"] == "INACTIVE"
    assert "SVC-PASSPORT-RENEW" not in [s["service_id"] for s in web_call("list_service_catalog", env.alice)["services"]]
    assert web_call("lookup_service", env.alice, service_type="SVC-PASSPORT-RENEW")["error"] == "not found"
    prep = web_call("prepare_renewal", env.alice, document_id=doc["document_id"])
    assert prep["service"] is None and prep["can_submit"] is False
    assert web_call("submit_application", env.alice, service_type="", form_data={}, citizen_id=env.cid,
                    document_id=doc["document_id"], confirmed=True)["error"] == "VALIDATION_ERROR"
    assert web_call("set_process_status", env.admin, service_id="SVC-PASSPORT-RENEW", active=True,
                    reason="Back in service")["status"] == "ACTIVE"
    assert [h["action"] for h in web_call("get_process", env.admin, service_id="SVC-PASSPORT-RENEW")["versions"]] == \
           ["ACTIVATE", "DEACTIVATE", "CREATE"]


def test_catalog_for_citizens_and_the_agent(pm):
    env = pm
    create(env)
    catalog = web_call("list_service_catalog", env.alice, service_type="RENEWAL")["services"]
    passport_svc = next(s for s in catalog if s["service_id"] == "SVC-PASSPORT-RENEW")
    assert passport_svc["name_ar"] == "تجديد جواز السفر (تجريبي)" and passport_svc["validity_months"] == 60
    assert call("list_service_catalog", "anyone")["services"]  # the agent channel can read it
    assert call("lookup_service", service_type="تجديد جواز السفر")["service_id"] == "SVC-PASSPORT-RENEW"


# ---- enforcement in applications -------------------------------------------------------------
def test_eligibility_periods_are_enforced(pm):
    env = pm
    create(env, eligibility_rules={"renewal_window_days": 60, "allow_expired": True, "max_days_after_expiry": 30})
    early, due, late, too_late = passport(env, 200), passport(env, 50), passport(env, -10), passport(env, -40)
    plan = {e["document_id"]: e for e in web_call("get_renewal_plan", env.alice)["documents"]}
    assert plan[early["document_id"]]["eligibility_reason"] == "OUTSIDE_SERVICE_WINDOW"
    assert plan[due["document_id"]]["eligible"] is True and plan[late["document_id"]]["eligible"] is True
    assert plan[too_late["document_id"]]["eligibility_reason"] == "EXPIRED_TOO_LONG"
    assert web_call("start_renewal", env.alice, document_id=too_late["document_id"])["error"] == "INVALID_TRANSITION"
    web_call("update_process", env.admin, service_id="SVC-PASSPORT-RENEW", expected_version=1, reason="No expired",
             eligibility_rules={"renewal_window_days": 60, "allow_expired": False})
    plan = {e["document_id"]: e for e in web_call("get_renewal_plan", env.alice)["documents"]}
    assert plan[late["document_id"]]["eligibility_reason"] == "EXPIRED_NOT_RENEWABLE"


def test_workflow_stages_and_approval_requirements_are_enforced(pm):
    env = pm
    create(env, workflow_stages=["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE"],
           approval_requirements={"approver_role": "ADMIN", "approval_note_required": True})
    doc = passport(env, 30)
    aid = web_call("submit_application", env.alice, service_type="", form_data={}, citizen_id=env.cid,
                   document_id=doc["document_id"], confirmed=True)["application_id"]
    web_call("assign_task", env.admin, application_id=aid, assignee_id=env.civil_sub)
    web_call("decide_application", env.civil, application_id=aid, decision="START_REVIEW")
    assert web_call("decide_application", env.civil, application_id=aid, decision="REQUEST_CORRECTION",
                    reason="Blurred photo")["error"] == "INVALID_TRANSITION"  # no CORRECTION stage
    assert web_call("decide_application", env.civil, application_id=aid, decision="APPROVE",
                    reason="Looks fine")["error"] == "FORBIDDEN"  # administrators approve this process
    assert web_call("decide_application", env.admin, application_id=aid, decision="APPROVE")["error"] == \
        "VALIDATION_ERROR"  # approval note required
    assert web_call("decide_application", env.admin, application_id=aid, decision="APPROVE",
                    reason="Verified in person")["status"] == "APPROVED"
    out, _ = issue_document(lambda tool, **a: web_call(tool, env.alice, **a), aid, None, "SP-EXT-1",
                            purpose="EXTERNAL", document_type="PASSPORT")
    assert out["error"] == "INVALID_TRANSITION"  # no EXTERNAL_ISSUANCE stage


def test_validity_period_limits_the_issued_expiry(pm):
    env = pm
    create(env, validity_months=12)
    doc = passport(env, 30)
    aid = web_call("submit_application", env.alice, service_type="", form_data={}, citizen_id=env.cid,
                   document_id=doc["document_id"], confirmed=True)["application_id"]
    approve(env, aid)
    started = web_call("start_payment", env.alice, application_id=aid)
    web_call("complete_simulated_payment", env.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    caller = lambda tool, **a: web_call(tool, env.civil, **a)  # noqa: E731
    too_long, _ = issue_document(caller, aid, env.cid, "SP-NEW-1", issue="2026-12-12", expiry="2031-12-11",
                                 document_type="PASSPORT")
    assert too_long["error"] == "VALIDATION_ERROR" and "12 months" in too_long["message"]
    ok, _ = issue_document(caller, aid, env.cid, "SP-NEW-2", issue="2026-12-12", expiry="2027-12-11",
                           document_type="PASSPORT")
    assert ok["status"] == "COMPLETED"


def test_new_issuance_one_valid_document_per_type(pm):
    env = pm
    create(env, "SVC-PASSPORT-NEW", service_type="NEW_ISSUANCE", name_en="New Passport (demo)",
           name_ar="إصدار جواز سفر جديد (تجريبي)", eligibility_rules={"one_valid_document_per_type": True},
           required_documents=[], workflow_stages=["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE"])
    # New passports are submitted by staff for the citizen, never by the citizen.
    assert web_call("submit_application", env.alice, service_type="SVC-PASSPORT-NEW", form_data={},
                    citizen_id=env.cid)["error"] == "FORBIDDEN"
    nid = web_call("get_my_profile", env.alice)["citizen"]["national_id"]
    web_call("start_assisted_session", env.civil, citizen_id=env.cid, verification_method="ID_DOCUMENT_CHECKED",
             consent=True, id_number_checked=nid)
    args = dict(service_type="SVC-PASSPORT-NEW", form_data={}, citizen_id=env.cid, confirmed=True)
    out = web_call("submit_application", env.civil, **args)
    assert out["status"] == "SUBMITTED" and out["application_type"] == "NEW_ISSUANCE"
    app = web_call("check_status", env.alice, application_id=out["application_id"])
    assert app["process_type"] == "NEW_ISSUANCE" and app["process_version"] == 1
    passport(env, 900)
    blocked = web_call("submit_application", env.civil, **args)
    assert blocked["error"] == "INVALID_TRANSITION" and "Renew it instead" in blocked["message"]
    # A renewal process cannot be requested as a general application.
    create(env)
    assert web_call("submit_application", env.alice, service_type="SVC-PASSPORT-RENEW", form_data={},
                    citizen_id=env.cid)["error"] == "VALIDATION_ERROR"


# ---- UI ---------------------------------------------------------------------------------------
@pytest.fixture
def ui(web):
    return _setup(web)


def portal():
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input("admin@example.com")
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value("adm_services").run()
    assert not at.exception, at.exception
    return at


def test_admin_creates_edits_and_deactivates_a_process(ui):
    at = portal()
    at.text_input(key="pr_id___new__").input("SVC-PASSPORT-RENEW")
    at.text_input(key="pr_name___new__").input("Passport Renewal (demo)")
    at.text_input(key="pr_name_ar___new__").input("تجديد جواز السفر (تجريبي)")
    at.selectbox(key="pr_doc___new__").set_value("PASSPORT")
    at.text_area(key="pr_desc___new__").input("Renew a passport.")
    at.text_input(key="pr_fee___new__").input("300")
    at.text_input(key="pr_cur___new__").input("AED")
    at.button(key="pr_submit___new__").click().run()
    assert "Enter a reason of at least 5 characters." in [e.value for e in at.error]
    at.text_input(key="pr_reason___new__").input("Initial configuration")
    at.button(key="pr_submit___new__").click().run()
    assert any("Published version 1" in s.value for s in at.success), [e.value for e in at.error]
    svc = ui.ddb.Table("workshop-govease-services").get_item(Key={"service_id": "SVC-PASSPORT-RENEW"})["Item"]
    assert svc["workflow_stages"] == ["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE",
                                      "EXTERNAL_ISSUANCE"]
    # Edit: an invalid change is reported, a valid one publishes version 2.
    at.selectbox(key="pr_pick").set_value("SVC-PASSPORT-RENEW").run()
    at.text_input(key="pr_name_ar_SVC-PASSPORT-RENEW").input("Passport")
    at.text_input(key="pr_reason_SVC-PASSPORT-RENEW").input("Rename")
    at.button(key="pr_submit_SVC-PASSPORT-RENEW").click().run()
    assert any("name_ar must be written in Arabic" in e.value for e in at.error)
    at.text_input(key="pr_name_ar_SVC-PASSPORT-RENEW").input("تجديد جواز السفر")
    at.text_input(key="pr_fee_SVC-PASSPORT-RENEW").input("350")
    at.button(key="pr_submit_SVC-PASSPORT-RENEW").click().run()
    assert any("Published version 2" in s.value for s in at.success)
    at.selectbox(key="pr_pick").set_value("SVC-PASSPORT-RENEW").run()
    at.text_input(key="pr_status_reason_SVC-PASSPORT-RENEW").input("Temporarily suspended")
    at.button(key="pr_toggle_SVC-PASSPORT-RENEW").click().run()
    svc = ui.ddb.Table("workshop-govease-services").get_item(Key={"service_id": "SVC-PASSPORT-RENEW"})["Item"]
    assert (svc["status"], svc["process_version"], svc["fee"]) == ("INACTIVE", 3, Decimal("350"))


def test_citizen_catalog_and_new_issuance(ui):
    web_call("create_process", ui.admin, service_id="SVC-PASSPORT-NEW", reason="Initial configuration",
             **{**PASSPORT_RENEWAL, "service_type": "NEW_ISSUANCE", "name_en": "New Passport (demo)",
                "name_ar": "إصدار جواز سفر جديد (تجريبي)", "eligibility_rules": {"one_valid_document_per_type": True},
                "workflow_stages": ["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE"]})
    web_call("create_process", ui.admin, service_id="SVC-LICENCE-NEW", reason="Initial configuration",
             **{**PASSPORT_RENEWAL, "service_type": "NEW_ISSUANCE", "document_type": "DRIVING_LICENSE",
                "name_en": "New Driving Licence (demo)", "name_ar": "رخصة قيادة جديدة (تجريبي)",
                "required_documents": [], "eligibility_rules": {"one_valid_document_per_type": True},
                "workflow_stages": ["SUBMISSION", "REVIEW", "APPROVAL", "PAYMENT", "ISSUANCE"]})
    at = AppTest.from_file(CITIZEN_APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(ui.citizen_email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    at.sidebar.radio(key="section_citizen").set_value("tab_services").run()
    assert not at.exception
    page = " ".join(m.value for m in at.markdown)
    assert "إصدار جواز سفر جديد \\(تجريبي\\)" in page and "60 شهرا" in page
    # A new passport is applied for in person; other new issuance processes can be applied for online.
    assert "ap_submit_SVC-PASSPORT-NEW" not in [b.key for b in at.button]
    assert "bk_submit_SVC-PASSPORT-NEW" in [b.key for b in at.button]
    at.button(key="ap_submit_SVC-LICENCE-NEW").click().run()
    assert "ضع علامة التأكيد أولا." in [e.value for e in at.error]
    at.checkbox(key="ap_confirm_SVC-LICENCE-NEW").check()
    at.button(key="ap_submit_SVC-LICENCE-NEW").click().run()
    assert at.sidebar.radio(key="section_citizen").value == "tab_applications"
    apps = web_call("list_applications", ui.alice)["applications"]
    assert apps[0]["service_id"] == "SVC-LICENCE-NEW" and apps[0]["application_type"] == "NEW_ISSUANCE"
