"""Renewal Administration Dashboard: KPIs, charts and recent applications computed from stored records,
filters, the received-versus-expected distinction, CSV exports and quick access to review."""
import csv
import io
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, issue_document, sign_up_verified, staff_user, token_for, web_call
from govease_core import config

ROOT = Path(__file__).resolve().parents[1]
PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CIVIL, LICENSING = "Civil Registry", "Licensing"
TODAY = FIXED_NOW.date()


def _setup(env):
    """A small but complete data set, built only through the backend tools."""
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    services = env.ddb.Table("workshop-govease-services")
    services.update_item(Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d, currency = :c, fee = :f",
                         ExpressionAttributeValues={":d": CIVIL, ":c": "AED", ":f": Decimal("150")})
    services.update_item(Key={"service_id": "SVC-LICENSE-RENEW"}, UpdateExpression="SET department = :d, currency = :c, fee = :f",
                         ExpressionAttributeValues={":d": LICENSING, ":c": "AED", ":f": Decimal("500")})
    staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.lic_sub = staff_user(env, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    staff_user(env, "gone@example.com", "STAFF_AGENT", department=CIVIL, name="Gone")
    env.admin, env.civil, env.lic = (token_for(env, e) for e in ("admin@example.com", "civil@example.com",
                                                                 "lic@example.com"))
    web_call("update_user", env.admin, user_id=next(u["user_id"] for u in web_call("list_staff", env.admin)["staff"]
                                                    if u["email"] == "gone@example.com"), status="DISABLED")
    form = sign_up_verified(env)
    env.alice = token_for(env, form["email"])
    env.cid = web_call("complete_registration", env.alice)["citizen"]["citizen_id"]
    sign_up_verified(env, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob Example")
    env.bob = token_for(env, "bob@example.com")
    env.bob_cid = web_call("complete_registration", env.bob)["citizen"]["citizen_id"]

    def doc(token, dtype, number, days):
        return web_call("add_document", token, document_type=dtype, document_number=number, issue_date="2020-01-01",
                        expiry_date=(TODAY + timedelta(days=days)).isoformat())["document_id"]
    civil_doc = doc(env.alice, "NATIONAL_ID", "CID-1111111", 20)        # expiring soon -> renewed + paid + completed
    lic_doc = doc(env.alice, "BUSINESS_LICENSE", "BL-2222222", -10)     # expired -> approved, unpaid
    bob_doc = doc(env.bob, "NATIONAL_ID", "CID-3333333", 40)            # expiring soon -> submitted, unassigned
    doc(env.bob, "PASSPORT", "SP-4444444", 900)                          # valid

    def renew(token, cid, document_id):
        return web_call("submit_application", token, service_type="", form_data={}, citizen_id=cid,
                        document_id=document_id, confirmed=True)["application_id"]

    def decide(token, aid, *decisions, reason=None):
        for d in decisions:
            out = web_call("decide_application", token, application_id=aid, decision=d, reason=reason)
            assert "error" not in out, out

    env.done = renew(env.alice, env.cid, civil_doc)
    web_call("assign_task", env.admin, application_id=env.done, assignee_id=env.civil_sub)
    decide(env.civil, env.done, "START_REVIEW", "APPROVE")
    started = web_call("start_payment", env.alice, application_id=env.done)
    web_call("complete_simulated_payment", env.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    issue_document(lambda tool, **a: web_call(tool, env.civil, **a), env.done, env.cid, "CID-9999999")

    env.approved = renew(env.alice, env.cid, lic_doc)
    web_call("assign_task", env.admin, application_id=env.approved, assignee_id=env.lic_sub)
    decide(env.lic, env.approved, "START_REVIEW", "APPROVE")

    env.new_renewal = renew(env.bob, env.bob_cid, bob_doc)  # SUBMITTED, unassigned, expected 150 AED

    env.rejected = web_call("submit_application", env.bob, service_type="SVC-ADDRESS-CHANGE", form_data={},
                            citizen_id=env.bob_cid)["application_id"]
    decide(env.admin, env.rejected, "START_REVIEW", "REJECT", reason="Missing proof of address")
    env.new_issuance = web_call("submit_application", env.alice, service_type="SVC-ADDRESS-CHANGE", form_data={},
                                citizen_id=env.cid)["application_id"]
    web_call("assign_task", env.admin, application_id=env.new_issuance, assignee_id=env.civil_sub)
    return env


@pytest.fixture
def data(cognito):
    return _setup(cognito)


def analytics(env, **filters):
    out = web_call("dashboard_analytics", env.admin, **filters)
    assert "error" not in out, out
    return out


def test_kpis_come_from_the_records(data):
    k = analytics(data)["kpis"]
    assert k["citizens_total"] == 2 and k["active_staff_agents"] == 2  # the deactivated one is not counted
    # Current documents: the renewed civil ID replaced the old one (superseded is history).
    assert k["documents_total"] == 4
    assert k["documents_expired"] == 1 and k["documents_expiring_soon"] == 1
    assert k["new_renewal_requests"] == 1 and k["new_issuance_requests"] == 0 and k["new_other_requests"] == 1
    assert k["unassigned_tasks"] == 1      # Bob's new renewal
    assert k["assigned_tasks"] == 2        # approved licence (Lee) and the new issuance request (Cara)
    assert (k["approved_applications"], k["rejected_applications"], k["completed_applications"]) == (1, 1, 1)


def test_received_is_separate_from_outstanding_and_expected(data):
    revenue = analytics(data)["revenue"]
    assert revenue["received"] == [{"currency": "AED", "count": 1, "total": 150}]
    assert revenue["outstanding_approved"] == [{"currency": "AED", "count": 1, "total": 500}]
    assert revenue["expected_pending"] == [{"currency": "AED", "count": 1, "total": 150}]
    assert "not revenue" in revenue["note"]
    # Paying the outstanding application moves it from outstanding to received, nothing else.
    started = web_call("start_payment", data.alice, application_id=data.approved)
    web_call("complete_simulated_payment", data.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    revenue = analytics(data)["revenue"]
    assert revenue["received"] == [{"currency": "AED", "count": 2, "total": 650}]
    assert revenue["outstanding_approved"] == []


def test_charts(data):
    charts = analytics(data)["charts"]
    assert charts["monthly_applications"] == [{"month": "2026-12", "GENERAL": 2, "RENEWAL": 3, "NEW_ISSUANCE": 0}]
    assert charts["monthly_payments_received"] == [{"month": "2026-12", "AED": 150}]
    assert {r["status"]: r["count"] for r in charts["status_distribution"]} == {
        "APPROVED": 1, "COMPLETED": 1, "REJECTED": 1, "SUBMITTED": 2}
    types = {r["document_type"]: r for r in charts["document_types"]}
    assert types["NATIONAL_ID"]["total"] == 2 and types["BUSINESS_LICENSE"]["EXPIRED"] == 1
    workload = {r["name"]: r for r in charts["staff_workload"]}
    assert workload["Cara Civil"]["open_tasks"] == 1 and workload["Lee Lic"]["in_progress_tasks"] == 1


def test_filters(data):
    civil = analytics(data, department=CIVIL)
    assert civil["kpis"]["approved_applications"] == 0 and civil["kpis"]["completed_applications"] == 1
    assert civil["revenue"]["outstanding_approved"] == [] and {w["name"] for w in civil["charts"]["staff_workload"]} == \
        {"Cara Civil", "Gone"}
    lic = analytics(data, document_type="BUSINESS_LICENSE")
    assert lic["kpis"]["approved_applications"] == 1 and lic["kpis"]["documents_total"] == 1
    assert [a["application_id"] for a in lic["recent_applications"]] == [data.approved]
    general = analytics(data, application_type="GENERAL")
    assert {a["application_id"] for a in general["recent_applications"]} == {data.rejected, data.new_issuance}
    submitted = analytics(data, status="SUBMITTED")
    assert {a["application_id"] for a in submitted["recent_applications"]} == {data.new_renewal, data.new_issuance}
    future = analytics(data, date_from="2027-01-01", date_to="2027-12-31")
    assert future["kpis"]["new_renewal_requests"] == 0 and future["revenue"]["received"] == []
    assert future["kpis"]["citizens_total"] == 2  # a total, not limited by the date range
    assert web_call("dashboard_analytics", data.admin, date_from="2027-01-02", date_to="2027-01-01")["error"] == \
        "VALIDATION_ERROR"
    assert web_call("dashboard_analytics", data.admin, document_type="SPACESHIP")["error"] == "VALIDATION_ERROR"


def test_recent_applications_and_access(data):
    recent = analytics(data)["recent_applications"]
    assert len(recent) == 5 and {"application_id", "status", "assignee", "document_type"} <= set(recent[0])
    assert web_call("dashboard_analytics", data.civil)["error"] == "FORBIDDEN"
    assert web_call("dashboard_analytics", data.alice)["error"] == "FORBIDDEN"
    entries = web_call("query_audit_log", data.admin, entity_type="DASHBOARD", entity_id="analytics")["entries"]
    assert entries and entries[0]["action"] == "REPORT_VIEW"


def test_kpis_follow_the_data(data):
    """Nothing is fixed: the numbers move when records change."""
    before = analytics(data)["kpis"]
    sign_up_verified(data, email="carol@example.com", citizen_id="CAR-0000001", full_name="Carol Example")
    web_call("complete_registration", token_for(data, "carol@example.com"))
    web_call("assign_task", data.admin, application_id=data.new_renewal, assignee_id=data.civil_sub)
    after = analytics(data)["kpis"]
    assert after["citizens_total"] == before["citizens_total"] + 1
    assert after["unassigned_tasks"] == before["unassigned_tasks"] - 1
    assert after["assigned_tasks"] == before["assigned_tasks"] + 1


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
    assert not at.exception, at.exception
    return at


def test_dashboard_page(ui):
    at = portal()
    at.checkbox(key="an_all_dates").check().run()
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Registered citizens"] == "2" and metrics["Active staff agents"] == "2"
    assert metrics["Unassigned tasks"] == "1" and metrics["Completed"] == "1"
    assert metrics["Total payments received"] == "AED 150"
    assert metrics["Approved, payment outstanding"] == "AED 500"
    assert metrics["Expected from pending requests"] == "AED 150"
    assert any("not revenue" in c.value for c in at.caption)
    assert len(at.get("arrow_vega_lite_chart")) >= 5 or len(at.get("vega_lite_chart")) >= 5
    downloads = at.get("download_button")
    assert len(downloads) >= 6
    # Filter by department.
    at.selectbox(key="an_dept").set_value(LICENSING).run()
    assert {m.label: m.value for m in at.metric}["Approved"] == "1"


def test_csv_export_matches_the_data(ui):
    from govease_web.admin_views import _csv
    data = web_call("dashboard_analytics", ui.admin)
    rows = list(csv.DictReader(io.StringIO(_csv(data["recent_applications"]).decode("utf-8-sig"))))
    assert {r["application_id"] for r in rows} == {a["application_id"] for a in data["recent_applications"]}


def test_recent_application_opens_the_request(ui):
    at = portal()
    at.checkbox(key="an_all_dates").check().run()
    at.selectbox(key="an_recent_pick").set_value(ui.new_renewal).run()
    at.button(key="an_open").click().run()
    assert not at.exception, at.exception
    assert at.sidebar.radio(key="admin_section").value == "adm_renewals"
    assert at.radio(key="rq_queue_RENEWAL").value == "UNASSIGNED"
    assert at.selectbox(key="rq_pick_RENEWAL").value == ui.new_renewal
    assert f"as_user_{ui.new_renewal}" in [s.key for s in at.selectbox]  # assignment is right there


def test_staff_keep_their_scoped_dashboard(ui):
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input("civil@example.com")
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception and "an_dates" not in [d.key for d in at.date_input]
    assert any("Civil Registry" in c.value for c in at.caption)
