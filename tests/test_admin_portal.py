"""Renewal Administration Portal (admin_app.py) end to end, with moto and the in-process backend."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import stored_setting, FIXED_NOW, PASSWORD, sign_up_verified, staff_user, token_for, web_call
from govease_core import config

ROOT = Path(__file__).resolve().parents[1]
PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CIVIL, LICENSING = "Civil Registry", "Licensing"


@pytest.fixture
def portal(web):
    web.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    web.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d", ExpressionAttributeValues={":d": CIVIL})
    staff_user(web, "admin@example.com", "ADMIN", name="Ada Admin")
    web.civil_sub = staff_user(web, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    web.lic_sub = staff_user(web, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    form = sign_up_verified(web)
    alice = token_for(web, form["email"])
    cid = web_call("complete_registration", alice)["citizen"]["citizen_id"]
    doc = web_call("add_document", alice, document_type="NATIONAL_ID", document_number="CID-1234567",
                   issue_date="2021-01-01", expiry_date=(FIXED_NOW.date() + timedelta(days=20)).isoformat())
    web.app = web_call("submit_application", alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=cid,
                       document_id=doc["document_id"], confirmed=True)
    web.citizen_email = form["email"]
    return web


def sign_in(email):
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def go(at, section):
    at.sidebar.radio(key="admin_section").set_value(section).run()
    assert not at.exception, (section, at.exception)
    return at


def texts(elements):
    return [e.value for e in elements]


def test_sign_in_page_has_no_public_registration(portal):
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    assert at.title[0].value == "GovEase Renewal Administration"
    assert list(at.radio(key="auth_view").options) == ["Sign in", "Forgot password"]


def test_citizens_cannot_use_the_portal(portal):
    at = sign_in(portal.citizen_email)
    assert "This portal is only for renewal-centre staff and administrators. Use the Citizen Portal." in texts(at.error)
    assert "auth" not in at.session_state
    assert at.radio(key="auth_view").value == "signin"


def test_admin_sees_every_section_and_each_renders(portal):
    at = sign_in("admin@example.com")
    options = list(at.sidebar.radio(key="admin_section").options)
    assert options == ["Dashboard", "AI Assistant", "Citizens", "Assisted Submission", "Renewal Requests", "New Document Requests",
                       "Staff Management",
                       "Task Assignments", "Payments", "Services", "Walk-in Tickets", "Citizen Status", "Notifications", "Reports",
                       "Settings"]
    assert any("Ada Admin · Administrator" in c.value for c in at.sidebar.caption)
    for section in ("adm_dashboard", "adm_assistant", "adm_citizens", "adm_assisted", "adm_renewals", "adm_new_requests", "adm_staff",
                    "adm_tasks",
                    "adm_payments", "adm_services", "adm_walkins", "adm_lifecycle", "adm_notifications", "adm_reports",
                    "adm_settings"):
        go(at, section)
        assert not at.error, (section, texts(at.error))


def test_staff_agent_sees_only_their_sections_and_scope(portal):
    at = sign_in("civil@example.com")
    options = list(at.sidebar.radio(key="admin_section").options)
    assert "Staff Management" not in options and "Reports" not in options and "Settings" not in options
    assert "Citizen Status" not in options
    assert len(options) == 11
    assert any("Civil Registry" in c.value for c in at.caption)  # scope note on the dashboard
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Open renewal requests"] == "1"
    for section in ("adm_assistant", "adm_citizens", "adm_assisted", "adm_renewals", "adm_new_requests", "adm_tasks", "adm_payments",
                    "adm_services",
                    "adm_walkins"):
        go(at, section)
        assert not at.error, (section, texts(at.error))
    go(at, "adm_renewals")
    assert at.selectbox(key="rq_pick_RENEWAL").value == portal.app["application_id"]
    go(at, "adm_services")
    assert "Only administrators can change services." in texts(at.caption)
    # A staff agent in another department sees nothing of this request.
    other = sign_in("lic@example.com")
    go(other, "adm_renewals")
    assert "rq_pick_RENEWAL" not in [s.key for s in other.selectbox]
    assert {m.label: m.value for m in go(other, "adm_dashboard").metric}["Open renewal requests"] == "0"


def test_admin_creates_edits_and_deactivates_staff(portal):
    at = go(sign_in("admin@example.com"), "adm_staff")
    at.text_input(key="sc_name").input("Nora New")
    at.text_input(key="sc_email").input("nora@example.com")
    at.selectbox(key="sc_dept").set_value(LICENSING)
    at.number_input(key="sc_cap").set_value(4)
    at.button(key="sc_submit").click().run()
    assert any(re.search(r"Staff account STF-\d{4} created", s.value) for s in at.success)
    nora = next(u for u in portal.records.scan()["Items"] if u.get("email") == "nora@example.com" and u["pk"].startswith("USER#"))
    assert (nora["role"], nora["department"], nora["full_name"], int(nora["workload_capacity"])) == \
           ("STAFF_AGENT", LICENSING, "Nora New", 4)
    at.selectbox(key="se_user").set_value(nora["user_id"]).run()
    at.text_input(key=f"se_name_{nora['user_id']}").input("Nora N.")
    at.selectbox(key=f"se_dept_{nora['user_id']}").set_value(CIVIL)
    at.button(key="se_save").click().run()
    at.selectbox(key="se_user").set_value(nora["user_id"]).run()
    at.button(key=f"se_toggle_{nora['user_id']}").click().run()
    nora = portal.records.get_item(Key={"pk": nora["pk"], "sk": "META"})["Item"]
    assert (nora["full_name"], nora["department"], nora["status"]) == ("Nora N.", CIVIL, "DISABLED")


def test_settings_and_reports(portal):
    at = go(sign_in("admin@example.com"), "adm_settings")
    at.number_input(key="st_soon").set_value(45)
    at.text_input(key="st_reminders").input("45, 15")
    at.button(key="st_submit").click().run()
    assert "Saved." in texts(at.success)
    stored = json.loads(stored_setting(portal, "renewal-settings"))
    assert stored["expiring_soon_days"] == 45 and stored["reminder_days"] == [45, 15]
    go(at, "adm_reports")
    assert len(at.get("download_button")) >= 3


def test_portal_in_arabic(portal):
    at = sign_in("admin@example.com")
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    assert at.title[0].value == "إدارة التجديد في GovEase"
    assert list(at.sidebar.radio(key="admin_section").options)[0] == "لوحة المعلومات"
    assert any("direction: rtl" in m.value for m in at.markdown)
    go(at, "adm_staff")
    assert at.text_input(key="sc_name").label == "الاسم الكامل"


def test_every_portal_string_has_both_languages():
    from govease_web.admin_views import ADMIN_SECTIONS
    from govease_web.i18n import STRINGS
    source = (ROOT / "web-ui" / "govease_web" / "admin_views.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "admin_app.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "queue_screen.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "govease_web" / "assisted_views.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "govease_web" / "lifecycle_views.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "govease_web" / "assistant_chat.py").read_text(encoding="utf-8") + \
        (ROOT / "web-ui" / "govease_web" / "notification_views.py").read_text(encoding="utf-8")
    used = {k for k in re.findall(r'(?:\.tr|(?<![\w.])t)\("([A-Za-z_]+)"', source) if not k.endswith("_")}
    used |= set(ADMIN_SECTIONS)
    used |= {f"account_{s}" for s in ("ACTIVE", "DISABLED")} | {f"payment_{s}" for s in ("PENDING", "PAID", "FAILED", "REFUNDED")}
    used |= {f"ticket_{s}" for s in ("WAITING", "CALLED", "SERVING", "IN_SERVICE", "COMPLETED", "CANCELLED", "NO_SHOW")}
    used |= {"warn_DEPARTMENT_MISMATCH", "warn_OVER_CAPACITY"}
    used |= {f"vm_{m}" for m in ("ID_DOCUMENT_CHECKED", "AUTHORIZED_REPRESENTATIVE")} | \
        {f"channel_{c}" for c in ("ONLINE", "WALK_IN")} | {"as_documents", "as_renew", "as_new", "warn_ASSIGNEE_SUBMITTED"}
    used |= {f"lc_type_{t}" for t in ("DECEASED", "CORRECTION")} | {f"citizen_status_{s}" for s in (
        "ACTIVE", "SUSPENDED", "DECEASED")} | {f"lc_status_{s}" for s in ("PENDING_REVIEW", "APPLIED", "REJECTED",
                                                                          "CORRECTED")}
    used |= {f"action_{a}" for a in ("SUBMIT_RENEWAL", "SUBMIT_APPLICATION", "BOOK_APPOINTMENT", "UNKNOWN")} | \
        {"admin_welcome", "admin_input", "action_done", "adm_assistant"}
    used |= {f"channel_{c}" for c in ("IN_APP", "EMAIL", "SMS")} | {f"delivery_{s}" for s in (
        "DELIVERED", "SENT", "FAILED", "SKIPPED", "WAITING")} | {f"reason_{r}" for r in (
        "NOT_CONFIGURED", "OPTED_OUT", "NO_CONTACT")} | {"nc_status_READ", "nc_status_UNREAD", "nc_UNREAD", "nc_ALL",
                                                       "job_expiry_reminders", "job_dispatch_notifications",
                                                       "adm_notifications"}
    used |= {"lc_APPROVE", "lc_REJECT", "lc_GRANT", "lc_REVOKE", "hold_CITIZEN_DECEASED", "adm_lifecycle"}
    used |= {f"estimate_basis_{b}" for b in ("TODAY", "LAST_7_DAYS", "NONE")} | {"wk_queue", "wk_issue", "wk_report"}
    from govease_web.admin_views import QUEUE_ORDER
    used |= {f"queue_{q}" for q in QUEUE_ORDER}
    used |= {f"decision_{d}" for d in ("START_REVIEW", "APPROVE", "REJECT", "REQUEST_CORRECTION", "ISSUE")}
    used |= {f"method_{m}" for m in ("CARD", "BANK_TRANSFER", "WALLET", "CASH")}
    used |= {"pv_received", "pv_outstanding", "pv_expected", "pv_records"}
    from govease_web.admin_views import KPI_ROWS
    used |= {"kpi_" + k for _, keys in KPI_ROWS for k in keys} | {title for title, _ in KPI_ROWS}
    assert sorted(k for k in used if k not in STRINGS) == []
