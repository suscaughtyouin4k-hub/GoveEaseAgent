"""New civil ID and passport issuance: staff-only submission, the staff issuance form, the full
workflow to a registered document, citizen visibility, and NEW_ISSUANCE in queues and reports."""
import hashlib
import json
import sys
from pathlib import Path

import boto3
import pytest
from streamlit.testing.v1 import AppTest

from conftest import PASSWORD, REGION, call, issue_document, sign_up_verified, staff_user, token_for, web_call
from govease_core import config
from govease_core.service import app_type

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from make_synthetic_documents import demo_supporting_document  # noqa: E402
from seed_issuance_demo import seed  # noqa: E402

CIVIL, LICENSING = "Civil Registry", "Licensing"


def _setup(env):
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.lic_sub = staff_user(env, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    env.admin, env.civil, env.lic = (token_for(env, f"{u}@example.com") for u in ("admin", "civil", "lic"))
    form = sign_up_verified(env)
    env.citizen_email = form["email"]
    env.alice = token_for(env, form["email"])
    env.citizen = web_call("complete_registration", env.alice)["citizen"]
    env.cid = env.citizen["citizen_id"]
    env.seeded = seed(CIVIL)
    return env


@pytest.fixture
def iss(cognito):
    return _setup(cognito)


def session(env, token):
    return web_call("start_assisted_session", token, citizen_id=env.cid, verification_method="ID_DOCUMENT_CHECKED",
                    consent=True, id_number_checked=env.citizen["national_id"])


def supporting(env, token, kind, requirement):
    data = demo_supporting_document(kind, "Alice Example")
    slot = web_call("create_document_upload", token, file_name=f"{kind}.pdf", content_type="application/pdf",
                    size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose="SUPPORTING",
                    requirement=requirement, citizen_id=env.cid)
    boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=data)
    assert web_call("verify_supporting_upload", token, upload_id=slot["upload_id"])["status"] == "VERIFIED"
    return slot["upload_id"]


def submit_civil_id(env, token):
    attachments = [{"requirement_index": 0, "upload_id": supporting(env, token, "birth-certificate", "Birth certificate")},
                   {"requirement_index": 1, "upload_id": supporting(env, token, "personal-photo", "Personal photo")}]
    return web_call("submit_application", token, service_type="SVC-CIVILID-NEW", citizen_id=env.cid, confirmed=True,
                    form_data={"contact_phone": "+971 50 123 4567"}, attachments=attachments)


def test_seed_creates_labelled_demo_processes_once(iss):
    assert iss.seeded == ["SVC-CIVILID-NEW: created version 1", "SVC-PASSPORT-NEW: created version 1"]
    assert seed(CIVIL) == ["SVC-CIVILID-NEW: already exists, not changed", "SVC-PASSPORT-NEW: already exists, not changed"]
    catalog = {s["service_id"]: s for s in web_call("list_service_catalog", iss.alice)["services"]}
    for sid in ("SVC-CIVILID-NEW", "SVC-PASSPORT-NEW"):
        assert catalog[sid]["staff_only_submission"] is True and catalog[sid]["demonstration"] is True
        assert "Book an appointment" in catalog[sid]["how_to_apply"]
    assert "(demo)" in catalog["SVC-PASSPORT-NEW"]["name"]


def test_seed_can_add_a_synthetic_citizen(iss):
    from govease_core.repository import Repository
    from govease_core.service import GovEase
    out = seed(CIVIL, synthetic_citizen=True, service=GovEase(Repository()))
    assert out[-1].startswith("synthetic citizen CIT-")


def test_citizens_cannot_submit_civil_id_or_passport_issuance(iss):
    for sid in ("SVC-CIVILID-NEW", "SVC-PASSPORT-NEW"):
        args = dict(service_type=sid, citizen_id=iss.cid, form_data={}, confirmed=True)
        direct = web_call("submit_application", iss.alice, **args)  # Citizen Portal or a direct API request
        assert direct["error"] == "FORBIDDEN" and "Book an appointment" in direct["message"]
        assert web_call("submit_application", iss.alice, application_type="NEW_ISSUANCE", **args)["error"] == "FORBIDDEN"
        sub = web_call("get_my_profile", iss.alice)["actor_id"]
        assert call("submit_application", sub, **args)["error"] == "FORBIDDEN"  # through the AI agent
    assert web_call("list_applications", iss.alice)["applications"] == []


def test_only_authorized_staff_with_an_assisted_session_submit(iss):
    args = dict(service_type="SVC-CIVILID-NEW", citizen_id=iss.cid, form_data={}, confirmed=True)
    assert web_call("submit_application", iss.civil, **args)["error"] == "FORBIDDEN"  # no session
    assert call("submit_application", iss.civil_sub, **args)["error"] == "FORBIDDEN"  # AI agent channel
    session(iss, iss.lic)
    prep = web_call("prepare_issuance", iss.lic, citizen_id=iss.cid, service_type="SVC-CIVILID-NEW")
    assert prep["authorized"] is False and "Civil Registry staff and administrators" in prep["authorization_note"]
    assert web_call("submit_application", iss.lic, **args)["error"] == "FORBIDDEN"  # other department
    session(iss, iss.civil)
    assert web_call("submit_application", iss.civil, **args)["error"] == "VALIDATION_ERROR"  # documents missing
    assert web_call("submit_application", iss.civil, **{**args, "form_data": {"full_name": "Someone Else"}})[
        "error"] == "VALIDATION_ERROR"  # identity fields come from the verified record
    out = submit_civil_id(iss, iss.civil)
    assert (out["status"], out["application_type"], out["assisted"]) == ("SUBMITTED", "NEW_ISSUANCE", True)
    session(iss, iss.admin)
    passport = web_call("prepare_issuance", iss.admin, citizen_id=iss.cid, service_type="SVC-PASSPORT-NEW")
    assert passport["authorized"] is True


def test_staff_issuance_form(iss):
    assert web_call("prepare_issuance", iss.civil, citizen_id=iss.cid, service_type="SVC-CIVILID-NEW")["error"] == \
        "FORBIDDEN"  # no consent or identity check yet
    session(iss, iss.civil)
    prep = web_call("prepare_issuance", iss.civil, citizen_id=iss.cid, service_type="SVC-CIVILID-NEW")
    assert prep["citizen"]["full_name"] == "Alice Example" and prep["citizen"]["national_id"] == iss.citizen["national_id"]
    assert prep["citizen"]["verification_method"] == "ID_DOCUMENT_CHECKED"
    assert (prep["service"]["fee"], prep["service"]["currency"], prep["service"]["demonstration"]) == (100, "AED", True)
    assert [s["requirement"] for s in prep["supporting_documents"]] == ["Birth certificate", "Personal photo"]
    assert prep["missing_supporting_documents"] == [0, 1] and prep["can_submit"] is True
    assert "Only for citizens who do not hold a valid civil ID" in prep["service"]["requirements"]
    assert web_call("prepare_issuance", iss.civil, citizen_id=iss.cid, service_type="SVC-ID-RENEW")["error"] == \
        "VALIDATION_ERROR"
    # A citizen with a valid civil ID cannot get a second one.
    web_call("add_document", iss.alice, document_type="NATIONAL_ID", document_number="CID-111", issue_date="2024-01-01",
             expiry_date="2030-01-01")
    prep = web_call("prepare_issuance", iss.civil, citizen_id=iss.cid, service_type="SVC-CIVILID-NEW")
    assert prep["eligibility"] == {"eligible": False, "reason": "HOLDS_VALID_DOCUMENT"} and not prep["can_submit"]
    # The civil ID on file now satisfies the passport's "Current civil ID" requirement.
    passport = web_call("prepare_issuance", iss.civil, citizen_id=iss.cid, service_type="SVC-PASSPORT-NEW")
    assert passport["supporting_documents"][0]["satisfied_by"]["document_id"]


def test_full_issuance_workflow_and_citizen_tracking(iss):
    session(iss, iss.civil)
    aid = submit_civil_id(iss, iss.civil)["application_id"]
    # The citizen tracks it and sees it was submitted for them; they cannot decide it.
    mine = web_call("list_applications", iss.alice)["applications"]
    assert [(a["application_id"], a["application_type"], a["submitted_by"]) for a in mine] == [(aid, "NEW_ISSUANCE", iss.civil_sub)]
    app = web_call("check_status", iss.alice, application_id=aid)
    assert app["form_data"]["full_name"] == "Alice Example" and len(app["attachments"]) == 2
    assert any("on your behalf" in n["message"] for n in web_call("list_notifications", iss.alice)["notifications"])
    assert web_call("decide_application", iss.alice, application_id=aid, decision="APPROVE")["error"] == "FORBIDDEN"
    # Review and approval: assigned staff in the portal, never the AI agent.
    web_call("assign_task", iss.admin, application_id=aid, assignee_id=iss.civil_sub)
    assert call("decide_application", iss.civil_sub, application_id=aid, decision="START_REVIEW")["error"] == "FORBIDDEN"
    web_call("decide_application", iss.civil, application_id=aid, decision="START_REVIEW")
    approved = web_call("decide_application", iss.civil, application_id=aid, decision="APPROVE")
    assert approved["payment_status"] == "PENDING"
    caller = lambda tool, **a: web_call(tool, iss.civil, **a)  # noqa: E731
    assert issue_document(caller, aid, iss.cid, "CID-NEW-1")[0]["error"] == "INVALID_TRANSITION"  # not paid
    started = web_call("start_payment", iss.alice, application_id=aid)
    web_call("complete_simulated_payment", iss.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    wrong, _ = issue_document(caller, aid, iss.cid, "SP-NEW-1", document_type="PASSPORT")
    assert wrong["error"] == "VALIDATION_ERROR" and "This application issues a" in wrong["message"]
    agent = lambda tool, **a: call(tool, iss.civil_sub, **a)  # noqa: E731
    with pytest.raises(AssertionError):  # the AI agent cannot even start an issued-document upload
        issue_document(agent, aid, iss.cid, "CID-NEW-2")
    done, _ = issue_document(caller, aid, iss.cid, "CID-NEW-3", expiry="2031-12-01")
    assert (done["status"], done["application_type"], done["superseded_document_id"]) == ("COMPLETED", "NEW_ISSUANCE", None)
    docs = web_call("list_documents", iss.alice)["documents"]
    assert [(d["document_type"], d["display_status"], d["application_id"]) for d in docs] == [("NATIONAL_ID", "VALID", aid)]
    assert any(n["message"].startswith("Your new ") for n in web_call("list_notifications", iss.alice)["notifications"])


def test_citizens_book_an_appointment_for_issuance(iss):
    out = web_call("book_appointment", iss.alice, service_type="SVC-PASSPORT-NEW", preferred_date="2026-12-15",
                   time_slot="10:00")
    assert (out["status"], out["service_id"]) == ("BOOKED", "SVC-PASSPORT-NEW")
    assert web_call("list_appointments", iss.alice)["appointments"][0]["service_id"] == "SVC-PASSPORT-NEW"


def test_new_issuance_is_distinguished_in_queues_and_reports(iss):
    session(iss, iss.civil)
    new = submit_civil_id(iss, iss.civil)["application_id"]
    web_call("add_document", iss.alice, document_type="DRIVING_LICENSE", document_number="DL-1", issue_date="2021-01-01",
             expiry_date="2026-12-20")
    queues = {t: [a["application_id"] for a in web_call("list_request_queue", iss.admin, queue="UNASSIGNED",
                                                       application_type=t)["applications"]]
              for t in ("NEW_ISSUANCE", "RENEWAL", "GENERAL")}
    assert queues == {"NEW_ISSUANCE": [new], "RENEWAL": [], "GENERAL": []}
    dash = web_call("admin_dashboard", iss.admin)
    assert dash["open_new_issuance_requests"] == 1 and dash["applications_by_status"]["SUBMITTED"]["NEW_ISSUANCE"] == 1
    analytics = web_call("dashboard_analytics", iss.admin)
    assert analytics["kpis"]["new_issuance_requests"] == 1 and analytics["kpis"]["new_renewal_requests"] == 0
    only = web_call("dashboard_analytics", iss.admin, application_type="NEW_ISSUANCE")
    assert [a["application_id"] for a in only["recent_applications"]] == [new]
    report = web_call("admin_report", iss.admin)["applications_by_status_and_type"]
    assert {"status": "SUBMITTED", "application_type": "NEW_ISSUANCE", "count": 1} in report


def test_older_new_issuance_records_count_as_new_issuance():
    assert app_type({"application_type": "GENERAL", "process_type": "NEW_ISSUANCE"}) == "NEW_ISSUANCE"
    assert app_type({"application_type": "RENEWAL"}) == "RENEWAL" and app_type({}) == "GENERAL"


# ---- UI ------------------------------------------------------------------------------------------
@pytest.fixture
def ui(web):
    return _setup(web)


def _sign_in(script, email):
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def test_citizen_sees_requirements_and_books_instead_of_applying(ui):
    at = _sign_in("app.py", ui.citizen_email)
    at.sidebar.radio(key="section_citizen").set_value("tab_services").run()
    assert "ap_submit_SVC-CIVILID-NEW" not in [b.key for b in at.button]
    assert any("Book an appointment" in i.value for i in at.info)
    page = " ".join(m.value for m in at.markdown)
    assert "Birth certificate" in page and "Personal photo" in page
    at.date_input(key="bk_date_SVC-CIVILID-NEW").set_value("2026-12-16")
    at.selectbox(key="bk_slot_SVC-CIVILID-NEW").set_value("11:30")
    at.button(key="bk_submit_SVC-CIVILID-NEW").click().run()
    assert any("booked" in s.value for s in at.success), [e.value for e in at.error]
    assert web_call("list_appointments", ui.alice)["appointments"][0]["time_slot"] == "11:30"


def test_staff_issuance_form_in_the_portal(ui):
    session(ui, ui.civil)
    at = _sign_in("admin_app.py", "civil@example.com")
    at.sidebar.radio(key="admin_section").set_value("adm_assisted").run()
    at.selectbox(key="as_pick").set_value(ui.cid).run()
    at.radio(key="as_view").set_value("as_new").run()
    at.selectbox(key=f"as_nw_service_{ui.cid}").set_value("SVC-CIVILID-NEW").run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    text = " ".join(m.value for m in at.markdown)
    assert "Alice Example" in text and "Birth certificate" in text
    assert at.text_input(key=f"as_is_name_{ui.cid}").disabled
    assert at.button(key="as_is_submit").disabled  # supporting documents still missing
