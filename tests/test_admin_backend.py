"""Renewal Administration backend: staff accounts, department scope for STAFF_AGENT
(human renewal-centre employees), services, tasks, dashboard, reports, settings and audit."""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import stored_setting, FIXED_NOW, sign_up_verified, staff_user, token_for, web_call
from govease_core import config

TODAY = FIXED_NOW.date()
CIVIL = "Civil Registry"
LICENSING = "Licensing"


@pytest.fixture
def centre(cognito):
    """An admin, two staff agents in different departments, and a citizen with an open renewal request."""
    cognito.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String",
                              Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    services = cognito.ddb.Table("workshop-govease-services")
    services.update_item(Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d",
                         ExpressionAttributeValues={":d": CIVIL})
    services.update_item(Key={"service_id": "SVC-LICENSE-RENEW"}, UpdateExpression="SET department = :d",
                         ExpressionAttributeValues={":d": LICENSING})
    staff_user(cognito, "admin@example.com", "ADMIN", name="Ada Admin")
    cognito.civil_sub = staff_user(cognito, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    cognito.lic_sub = staff_user(cognito, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    cognito.admin = token_for(cognito, "admin@example.com")
    cognito.civil = token_for(cognito, "civil@example.com")
    cognito.lic = token_for(cognito, "lic@example.com")
    form = sign_up_verified(cognito)
    cognito.alice = token_for(cognito, form["email"])
    cognito.cid = web_call("complete_registration", cognito.alice)["citizen"]["citizen_id"]
    cognito.doc = web_call("add_document", cognito.alice, document_type="NATIONAL_ID", document_number="CID-1234567",
                           issue_date="2021-01-01", expiry_date=(TODAY + timedelta(days=20)).isoformat())
    cognito.app = web_call("submit_application", cognito.alice, service_type="SVC-ID-RENEW", form_data={},
                           citizen_id=cognito.cid, document_id=cognito.doc["document_id"], confirmed=True)
    assert cognito.app["department"] == CIVIL
    return cognito


# ---- staff accounts ---------------------------------------------------------------------------
def test_admin_creates_edits_activates_and_deactivates_staff(centre):
    first = web_call("create_user", centre.admin, user_id="sub-new-1", email="Nora@Example.com", role="STAFF_AGENT",
                     full_name="Nora New", department="civil registry", workload_capacity=5)
    second = web_call("create_user", centre.admin, user_id="sub-new-2", email="omar@example.com", role="STAFF_AGENT",
                      full_name="Omar", department=LICENSING)
    assert first["staff_id"] == "STF-0001" and second["staff_id"] == "STF-0002"
    assert (first["full_name"], first["department"], first["workload_capacity"], first["status"]) == \
           ("Nora New", CIVIL, 5, "ACTIVE")
    assert web_call("create_user", centre.admin, user_id="sub-x", email="x@example.com", role="STAFF_AGENT",
                    full_name="X", department="Space Agency")["error"] == "VALIDATION_ERROR"
    edited = web_call("update_user", centre.admin, user_id="sub-new-1", full_name="Nora N.", department=LICENSING,
                      workload_capacity=8)
    assert (edited["full_name"], edited["department"], edited["workload_capacity"]) == ("Nora N.", LICENSING, 8)
    assert web_call("update_user", centre.admin, user_id="sub-new-1", status="DISABLED")["status"] == "DISABLED"
    assert web_call("update_user", centre.admin, user_id="sub-new-1", status="ACTIVE")["status"] == "ACTIVE"
    audit = web_call("query_audit_log", centre.admin, entity_type="USER", entity_id="sub-new-1")["entries"]
    actions = [(e["action"], sorted(e["changes"])) for e in audit]
    assert ("CREATE", ["citizen_id", "department", "role", "staff_id"]) in actions
    assert ("UPDATE", ["department", "full_name", "workload_capacity"]) in actions
    assert all(e["actor_role"] == "ADMIN" for e in audit)


def test_only_admins_manage_staff(centre):
    for token in (centre.civil, centre.alice):
        assert web_call("create_user", token, user_id="s", email="s@example.com", role="STAFF_AGENT",
                        department=CIVIL)["error"] == "FORBIDDEN"
        assert web_call("update_user", token, user_id=centre.lic_sub, status="DISABLED")["error"] == "FORBIDDEN"
        assert web_call("list_staff", token)["error"] == "FORBIDDEN"
    admin_sub = web_call("get_my_profile", centre.admin)["actor_id"]
    assert web_call("update_user", centre.admin, user_id=admin_sub, status="DISABLED")["error"] == "FORBIDDEN"


def test_deactivated_staff_are_locked_out(centre):
    web_call("update_user", centre.admin, user_id=centre.civil_sub, status="DISABLED")
    for tool, args in (("list_applications", {"status": "SUBMITTED"}), ("admin_dashboard", {}),
                       ("get_citizen", {"citizen_id": centre.cid})):
        assert web_call(tool, centre.civil, **args)["error"] == "FORBIDDEN"


def test_staff_list_shows_workload(centre):
    web_call("update_user", centre.admin, user_id=centre.lic_sub, workload_capacity=1)
    blocked = web_call("assign_task", centre.admin, application_id=centre.app["application_id"],
                       assignee_id=centre.lic_sub)
    assert blocked["error"] == "VALIDATION_ERROR" and "Civil Registry" in blocked["message"]
    out = web_call("assign_task", centre.admin, application_id=centre.app["application_id"], assignee_id=centre.lic_sub,
                   allow_other_department=True)
    assert out["warnings"] == ["DEPARTMENT_MISMATCH"]
    staff = {u["email"]: u for u in web_call("list_staff", centre.admin)["staff"]}
    assert staff["lic@example.com"]["open_tasks"] == 1 and staff["lic@example.com"]["over_capacity"] is True
    assert staff["civil@example.com"]["open_tasks"] == 0
    other = web_call("submit_application", centre.alice, service_type="SVC-ADDRESS-CHANGE", form_data={},
                     citizen_id=centre.cid)
    assert "OVER_CAPACITY" in web_call("assign_task", centre.admin, application_id=other["application_id"],
                                       assignee_id=centre.lic_sub)["warnings"]
    civil_only = web_call("list_staff", centre.admin, department=CIVIL)["staff"]
    assert [u["email"] for u in civil_only] == ["civil@example.com"]


# ---- department scope -------------------------------------------------------------------------
def test_staff_see_their_department_and_assigned_requests_only(centre):
    aid = centre.app["application_id"]
    # Civil Registry staff: the request is in their department.
    listed = web_call("list_applications", centre.civil, status="SUBMITTED", application_type="RENEWAL")
    assert [a["application_id"] for a in listed["applications"]] == [aid]
    assert web_call("check_status", centre.civil, application_id=aid)["application_id"] == aid
    assert web_call("get_citizen", centre.civil, citizen_id=centre.cid)["citizen_id"] == centre.cid
    assert len(web_call("list_documents", centre.civil, citizen_id=centre.cid)["documents"]) == 1
    assert [c["citizen_id"] for c in web_call("list_citizens", centre.civil)["citizens"]] == [centre.cid]
    # ... but only the assignee may move it forward.
    assert web_call("update_application_status", centre.civil, application_id=aid,
                    new_status="UNDER_REVIEW")["error"] == "FORBIDDEN"
    # Licensing staff: nothing.
    assert web_call("list_applications", centre.lic, status="SUBMITTED")["applications"] == []
    assert web_call("list_citizens", centre.lic)["citizens"] == []
    for tool, args in (("check_status", {"application_id": aid}), ("get_citizen", {"citizen_id": centre.cid}),
                       ("list_documents", {"citizen_id": centre.cid}),
                       ("get_document_url", {"document_id": centre.doc["document_id"]})):
        assert web_call(tool, centre.lic, **args)["error"] == "FORBIDDEN", tool
    assert web_call("find_citizen_by_national_id", centre.lic, national_id="784-1990-1234567-1")["error"] == "NOT_FOUND"
    assert web_call("list_expiring_documents", centre.lic)["documents"] == []
    assert len(web_call("list_expiring_documents", centre.civil)["documents"]) == 1
    # After an administrator assigns it, the Licensing agent may see and process it.
    web_call("assign_task", centre.admin, application_id=aid, assignee_id=centre.lic_sub, allow_other_department=True)
    assert web_call("check_status", centre.lic, application_id=aid)["application_id"] == aid
    assert web_call("update_application_status", centre.lic, application_id=aid,
                    new_status="UNDER_REVIEW")["status"] == "UNDER_REVIEW"


def test_staff_reads_of_citizen_records_are_audited(centre):
    web_call("get_citizen", centre.civil, citizen_id=centre.cid)
    entries = web_call("query_audit_log", centre.admin, entity_type="CITIZEN", entity_id=centre.cid)["entries"]
    assert any(e["action"] == "VIEW" and e["actor_role"] == "STAFF_AGENT" for e in entries)


def test_payments_follow_the_same_scope(centre):
    aid = centre.app["application_id"]
    # Payment is enabled only after a human approval.
    assert web_call("record_payment", centre.alice, application_id=aid, amount=100, method="CARD")["error"] == \
        "INVALID_TRANSITION"
    web_call("assign_task", centre.admin, application_id=aid, assignee_id=centre.civil_sub)
    for decision in ("START_REVIEW", "APPROVE"):
        web_call("decide_application", centre.civil, application_id=aid, decision=decision)
    pay = web_call("record_payment", centre.alice, application_id=aid, amount=100, method="CARD")
    assert [p["payment_id"] for p in web_call("list_payments", centre.civil, status="PENDING")["payments"]] == \
           [pay["payment_id"]]
    assert web_call("list_payments", centre.lic, status="PENDING")["payments"] == []
    assert web_call("update_payment_status", centre.lic, payment_id=pay["payment_id"],
                    status="PAID")["error"] == "FORBIDDEN"
    assert web_call("update_payment_status", centre.civil, payment_id=pay["payment_id"], status="PAID")["status"] == "PAID"
    assert web_call("list_payments", centre.alice, status="PENDING")["error"] == "FORBIDDEN"


def test_tasks_list(centre):
    web_call("assign_task", centre.admin, application_id=centre.app["application_id"], assignee_id=centre.civil_sub)
    assert len(web_call("list_tasks", centre.admin)["tasks"]) == 1
    assert len(web_call("list_tasks", centre.civil)["tasks"]) == 1
    assert web_call("list_tasks", centre.lic)["tasks"] == []
    assert web_call("list_tasks", centre.alice)["error"] == "FORBIDDEN"


# ---- services ---------------------------------------------------------------------------------
def test_admin_edits_services_with_audit(centre):
    out = web_call("update_service", centre.admin, service_id="svc-id-renew", fee="120.50", currency="aed",
                   renewal_window_days=60, required_documents=["Current civil ID", "Photo"], demonstration=True)
    assert out["fee"] == 120.5 and out["currency"] == "AED" and out["renewal_window_days"] == 60
    entry = web_call("query_audit_log", centre.admin, entity_type="SERVICE", entity_id="SVC-ID-RENEW")["entries"][0]
    assert entry["action"] == "UPDATE" and entry["changes"]["fee"] == {"from": "100", "to": "120.50"}
    assert web_call("update_service", centre.civil, service_id="SVC-ID-RENEW", fee=1)["error"] == "FORBIDDEN"
    assert web_call("update_service", centre.admin, service_id="SVC-NOPE", fee=1)["error"] == "NOT_FOUND"
    assert web_call("update_service", centre.admin, service_id="SVC-ID-RENEW", department="Moon")["error"] == \
        "VALIDATION_ERROR"
    created = web_call("create_service", centre.admin, service_id="SVC-PASSPORT-RENEW", name="Passport Renewal",
                       fee=150, currency="AED", department=CIVIL, requirements=["Holder must apply in person"])
    assert created["department"] == CIVIL and created["requirements"] == ["Holder must apply in person"]
    services = {s["service_id"]: s for s in web_call("list_services", centre.civil)["services"]}
    assert services["SVC-PASSPORT-RENEW"]["demonstration"] is True
    assert web_call("list_services", centre.alice)["error"] == "FORBIDDEN"


# ---- dashboard, reports, settings -------------------------------------------------------------
def test_dashboard_is_scoped(centre):
    admin = web_call("admin_dashboard", centre.admin)
    assert admin["scope"] == "ALL" and admin["open_renewal_requests"] == 1 and admin["unassigned_open_requests"] == 1
    assert admin["staff"] == {"active": 3, "inactive": 0, "over_capacity": 0}
    assert web_call("admin_dashboard", centre.civil)["open_renewal_requests"] == 1
    lic = web_call("admin_dashboard", centre.lic)
    assert lic["open_renewal_requests"] == 0 and "staff" not in lic and lic["department"] == LICENSING
    assert web_call("admin_dashboard", centre.alice)["error"] == "FORBIDDEN"


def test_reports_are_admin_only(centre):
    report = web_call("admin_report", centre.admin)
    assert report["total_applications"] == 1
    assert {"department": CIVIL, "count": 1} in report["applications_by_department"]
    assert {r["email"] for r in report["staff_workload"]} == {"admin@example.com", "civil@example.com", "lic@example.com"}
    assert web_call("admin_report", centre.civil)["error"] == "FORBIDDEN"


def test_settings_update_ssm_and_take_effect(centre, monkeypatch):
    before = web_call("get_settings", centre.admin)
    assert before["expiring_soon_days"] == 90 and before["departments"] == [CIVIL, LICENSING]
    out = web_call("update_settings", centre.admin, expiring_soon_days=30, reminder_days=[30, 7],
                   departments=[CIVIL, LICENSING, "Transport"])
    assert out["expiring_soon_days"] == 30 and out["reminder_days"] == [30, 7] and "Transport" in out["departments"]
    stored = json.loads(stored_setting(centre, "renewal-settings"))
    assert stored == {"expiring_soon_days": 30, "reminder_days": [30, 7], "service_data_is_demo": True,
                      "auto_assign_on_submit": False, "staff_can_register_citizens": True,
                      "invalidate_on_death": ["NATIONAL_ID", "PASSPORT"]}
    assert web_call("get_renewal_plan", centre.alice)["expiring_soon_days"] == 30
    entries = web_call("query_audit_log", centre.admin, entity_type="SETTINGS", entity_id="renewal_settings")["entries"]
    assert entries and entries[0]["actor_role"] == "ADMIN"
    assert web_call("update_settings", centre.civil, expiring_soon_days=10)["error"] == "FORBIDDEN"
    monkeypatch.setenv("RENEWAL_SETTINGS_JSON", "{}")
    assert web_call("update_settings", centre.admin, expiring_soon_days=10)["error"] == "CONFLICT"


def test_admin_tools_are_not_published_to_the_ai_agent():
    spec = json.loads((Path(__file__).resolve().parents[1] / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"list_staff", "list_departments", "list_services", "update_service", "list_tasks",
                        "admin_dashboard", "admin_report", "get_settings", "update_settings"}
