"""Final renewal and issuance: staff register the newly issued document after approval and payment,
the old document is superseded, the application completes only with a registered document, the citizen
is notified and can open it, and externally issued documents need staff verification first."""
import hashlib
import json
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from streamlit.testing.v1 import AppTest

from conftest import (FIXED_NOW, PASSWORD, REGION, call, issue_document, sign_up_verified, staff_user, token_for,
                      web_call)
from govease_core import config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from make_synthetic_documents import DEMO_RECORD, demo_issued_document  # noqa: E402

PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CITIZEN_APP = str(ROOT / "web-ui" / "app.py")
CIVIL, LICENSING = "Civil Registry", "Licensing"


def _setup(env):
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    env.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d, currency = :c, fee = :f",
        ExpressionAttributeValues={":d": CIVIL, ":c": "AED", ":f": Decimal("150")})
    staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.civil2_sub = staff_user(env, "civil2@example.com", "STAFF_AGENT", department=CIVIL, name="Cody Civil")
    env.lic_sub = staff_user(env, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    env.admin, env.civil = token_for(env, "admin@example.com"), token_for(env, "civil@example.com")
    env.civil2, env.lic = token_for(env, "civil2@example.com"), token_for(env, "lic@example.com")
    form = sign_up_verified(env)
    env.citizen_email = form["email"]
    env.alice = token_for(env, form["email"])
    env.cid = web_call("complete_registration", env.alice)["citizen"]["citizen_id"]
    env.doc = web_call("add_document", env.alice, document_type="NATIONAL_ID", document_number="CID-1234567",
                       issue_date="2021-01-01", expiry_date=(FIXED_NOW.date() + timedelta(days=20)).isoformat())
    env.aid = web_call("submit_application", env.alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
                       document_id=env.doc["document_id"], confirmed=True)["application_id"]
    web_call("assign_task", env.admin, application_id=env.aid, assignee_id=env.civil_sub)
    for decision in ("START_REVIEW", "APPROVE"):
        web_call("decide_application", env.civil, application_id=env.aid, decision=decision)
    return env


def pay(env):
    started = web_call("start_payment", env.alice, application_id=env.aid)
    return web_call("complete_simulated_payment", env.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")


def as_staff(env, token=None):
    return lambda tool, **a: web_call(tool, token or env.civil, **a)


def app_of(env):
    return env.ddb.Table("workshop-govease-applications").get_item(Key={"application_id": env.aid})["Item"]


def docs_of(env):
    return {d["document_id"]: d for d in web_call("list_documents", env.alice)["documents"]}


@pytest.fixture
def desk(cognito):
    return _setup(cognito)


# ---- staff registration -----------------------------------------------------------------------
def test_registration_requires_approval_and_payment(desk):
    out, _ = issue_document(as_staff(desk), desk.aid, desk.cid, "CID-7654321")
    assert out["error"] == "INVALID_TRANSITION" and "not been paid" in out["message"]
    assert app_of(desk)["status"] == "APPROVED"
    # A plain status change cannot complete an application either.
    assert web_call("update_application_status", desk.civil, application_id=desk.aid,
                    new_status="COMPLETED")["error"] == "INVALID_TRANSITION"


def test_full_issuance_supersedes_old_document_and_completes(desk):
    pay(desk)
    out, slot = issue_document(as_staff(desk), desk.aid, desk.cid, "CID-7654321")
    assert out["status"] == "COMPLETED" and out["superseded_document_id"] == desk.doc["document_id"]
    new = out["document"]
    assert (new["status"], new["display_status"], new["document_type"], new["issuing_authority"]) == \
           ("VALID", "VALID", "NATIONAL_ID", "Synthetic Issuing Authority (demo)")
    assert new["application_id"] == desk.aid and new["previous_document_id"] == desk.doc["document_id"]
    assert new["citizen_id"] == desk.cid and new["s3_key"] == slot["document_key"]
    assert new["s3_key"].startswith(f"citizens/{desk.cid}/issued/") and new["demonstration_record"] is True
    # The old document stays in the history, superseded.
    old = docs_of(desk)[desk.doc["document_id"]]
    assert old["status"] == "SUPERSEDED" and old["display_status"] == "SUPERSEDED"
    assert old["superseded_by"] == new["document_id"]
    app = app_of(desk)
    assert app["status"] == "COMPLETED" and app["issued_document_id"] == new["document_id"]
    assert app["completion_method"] == "ISSUED_IN_CENTRE" and app["status_history"][-1]["status"] == "COMPLETED"
    renewal = desk.records.get_item(Key={"pk": f"RENEWAL#{app['renewal_id']}", "sk": "META"})["Item"]
    assert renewal["status"] == "COMPLETED" and renewal["new_document_id"] == new["document_id"]
    assert web_call("list_request_queue", desk.admin, queue="COMPLETED")["applications"][0]["application_id"] == desk.aid
    assert web_call("list_tasks", desk.civil, status="DONE")["tasks"][0]["application_id"] == desk.aid
    # The citizen is told, and can view and download it.
    messages = [n["message"] for n in web_call("list_notifications", desk.alice)["notifications"]]
    assert any("renewed Civil ID is available in My Documents" in m for m in messages)
    links = web_call("get_document_url", desk.alice, document_id=new["document_id"])
    assert "X-Amz-Expires=300" in links["download_url"]
    # Audited.
    entries = web_call("query_audit_log", desk.admin, entity_type="APPLICATION", entity_id=desk.aid)["entries"]
    done = next(e for e in entries if e["action"] == "DECISION" and e["changes"]["status"]["to"] == "COMPLETED")
    assert done["changes"]["issued_document_id"] == new["document_id"] and done["changes"]["channel"] == "WEB"
    # The new document can itself be renewed in future (planner shows it, not the superseded one).
    plan = web_call("get_renewal_plan", desk.alice)["documents"]
    assert [e["document_id"] for e in plan] == [new["document_id"]]


def test_required_fields_and_file(desk):
    pay(desk)
    call_ = as_staff(desk)
    data = demo_issued_document("NATIONAL_ID", "CID-1", "Alice", "2026-12-12", "2031-12-11", "Demo")
    slot = call_("create_document_upload", file_name="x.pdf", content_type="application/pdf", size_bytes=len(data),
                 sha256=hashlib.sha256(data).hexdigest(), purpose="ISSUED", citizen_id=desk.cid)
    base = dict(application_id=desk.aid, document_number="CID-1", issue_date="2026-12-12", expiry_date="2031-12-11",
                issuing_authority="Demo authority")
    # File not uploaded/verified yet.
    assert call_("register_issued_document", upload_id=slot["upload_id"], **base)["error"] == "VALIDATION_ERROR"
    boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=data)
    call_("verify_supporting_upload", upload_id=slot["upload_id"])
    for missing in ("document_number", "issue_date", "expiry_date", "issuing_authority"):
        args = {**base, missing: ""}
        assert call_("register_issued_document", upload_id=slot["upload_id"], **args)["error"] == "VALIDATION_ERROR"
    assert call_("register_issued_document", upload_id=slot["upload_id"],
                 **{**base, "expiry_date": "2026-01-01"})["error"] == "VALIDATION_ERROR"
    assert app_of(desk)["status"] == "APPROVED"  # nothing was completed by the failed attempts


def test_only_authorized_human_staff_register(desk):
    pay(desk)
    # Citizens may not upload "issued" files, other staff may not register, and the AI agent channel is refused.
    data = b"%PDF-1.4 demo"
    assert web_call("create_document_upload", desk.alice, file_name="x.pdf", content_type="application/pdf",
                    size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose="ISSUED")["error"] == "FORBIDDEN"
    out, _ = issue_document(as_staff(desk, desk.civil2), desk.aid, desk.cid, "CID-7654321")
    assert out["error"] == "FORBIDDEN"  # same department, not the assignee
    # Other department: refused already when uploading a file for this citizen.
    assert web_call("create_document_upload", desk.lic, file_name="x.pdf", content_type="application/pdf",
                    size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose="ISSUED",
                    citizen_id=desk.cid)["error"] == "FORBIDDEN"
    assert call("register_issued_document", desk.civil_sub, application_id=desk.aid, upload_id="UPL-X",
                document_number="CID-9", issue_date="2026-12-12", expiry_date="2031-12-11",
                issuing_authority="Demo")["error"] == "FORBIDDEN"
    out, _ = issue_document(as_staff(desk, desk.admin), desk.aid, desk.cid, "CID-7654323")
    assert out["status"] == "COMPLETED"  # administrators may


def test_duplicate_number_is_refused_and_nothing_changes(desk):
    pay(desk)
    out, _ = issue_document(as_staff(desk), desk.aid, desk.cid, "CID-1234567")  # same number as the old document
    assert out["error"] == "CONFLICT"
    assert app_of(desk)["status"] == "APPROVED"
    assert docs_of(desk)[desk.doc["document_id"]]["status"] == "RENEWAL_IN_PROGRESS"


def test_new_document_request_issuance(desk):
    app = web_call("submit_application", desk.alice, service_type="SVC-ADDRESS-CHANGE", form_data={},
                   citizen_id=desk.cid)["application_id"]
    for decision in ("START_REVIEW", "APPROVE"):
        web_call("decide_application", desk.admin, application_id=app, decision=decision)
    out, _ = issue_document(as_staff(desk, desk.admin), app, desk.cid, "OTH-2026-1", document_type="OTHER")
    assert out["status"] == "COMPLETED" and out["document"]["document_type"] == "OTHER"
    assert out["superseded_document_id"] is None


# ---- externally issued documents ----------------------------------------------------------------
def citizen(env):
    return lambda tool, **a: web_call(tool, env.alice, **a)


def test_external_document_needs_staff_verification(desk):
    out, _ = issue_document(citizen(desk), desk.aid, None, "CID-EXT-1", purpose="EXTERNAL")
    assert out["external_issuance"]["status"] == "PENDING_VERIFICATION"
    # Nothing is replaced yet.
    assert docs_of(desk)[desk.doc["document_id"]]["status"] == "RENEWAL_IN_PROGRESS"
    assert app_of(desk)["status"] == "APPROVED"
    queue = web_call("list_request_queue", desk.civil, queue="EXTERNAL_VERIFICATION")["applications"]
    assert [a["application_id"] for a in queue] == [desk.aid]
    assert issue_document(citizen(desk), desk.aid, None, "CID-EXT-2", purpose="EXTERNAL")[0]["error"] == "CONFLICT"
    # Staff can open the file, then reject (reason required) or accept.
    pending = app_of(desk)["external_issuance"]
    assert "view_url" in web_call("get_upload_url", desk.civil, upload_id=pending["upload_id"])
    assert web_call("get_upload_url", desk.lic, upload_id=pending["upload_id"])["error"] == "FORBIDDEN"
    assert web_call("verify_external_document", desk.civil, application_id=desk.aid, approve=False)["error"] == \
        "VALIDATION_ERROR"
    assert web_call("verify_external_document", desk.civil2, application_id=desk.aid, approve=True)["error"] == "FORBIDDEN"
    assert call("verify_external_document", desk.civil_sub, application_id=desk.aid, approve=True)["error"] == "FORBIDDEN"
    done = web_call("verify_external_document", desk.civil, application_id=desk.aid, approve=True,
                    reason="Checked against the issuing authority")
    assert done["status"] == "COMPLETED" and done["document"]["source"] == "EXTERNAL_VERIFIED"
    app = app_of(desk)
    assert app["completion_method"] == "EXTERNAL" and app["external_issuance"]["status"] == "VERIFIED"
    assert docs_of(desk)[desk.doc["document_id"]]["status"] == "SUPERSEDED"


def test_rejected_external_document_can_be_resubmitted(desk):
    issue_document(citizen(desk), desk.aid, None, "CID-EXT-1", purpose="EXTERNAL")
    out = web_call("verify_external_document", desk.civil, application_id=desk.aid, approve=False,
                   reason="The file is unreadable")
    assert out["external_issuance_status"] == "REJECTED"
    assert app_of(desk)["external_issuance"]["rejection_reason"] == "The file is unreadable"
    messages = [n["message"] for n in web_call("list_notifications", desk.alice)["notifications"]]
    assert any("was not accepted. Reason: The file is unreadable" in m for m in messages)
    again, _ = issue_document(citizen(desk), desk.aid, None, "CID-EXT-3", purpose="EXTERNAL")
    assert again["external_issuance"]["status"] == "PENDING_VERIFICATION"
    # Only the citizen can submit; staff cannot pretend to.
    assert issue_document(as_staff(desk), desk.aid, desk.cid, "CID-EXT-4", purpose="EXTERNAL")[0]["error"] in (
        "FORBIDDEN", "CONFLICT")


def test_demonstration_records_are_not_imitations():
    pdf = demo_issued_document("PASSPORT", "SP-DEMO-1", "Alice", "2026-12-12", "2031-12-11", "Demo authority")
    from pypdf import PdfReader
    import io
    text = PdfReader(io.BytesIO(pdf), strict=True).pages[0].extract_text()
    assert DEMO_RECORD in text and "Demonstration issuance record" in text and "workshop testing only" in text


def test_issuance_tools_are_web_only():
    spec = json.loads((ROOT / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"register_issued_document", "submit_external_document", "verify_external_document",
                        "get_upload_url"}


# ---- UI ---------------------------------------------------------------------------------------
@pytest.fixture
def ui(web):
    return _setup(web)


def portal_as(email):
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value("adm_renewals").run()
    return at


def test_staff_registers_issued_document_in_the_portal(ui):
    pay(ui)
    at = portal_as("civil@example.com")
    at.radio(key="rq_queue_RENEWAL").set_value("PAID").run()
    aid = ui.aid
    assert any("demonstration record" in c.value for c in at.caption)
    at.text_input(key=f"is_num_{aid}").input("CID-7654321")
    at.button(key=f"is_submit_{aid}").click().run()
    assert any("Enter the document number" in e.value for e in at.error)  # file and dates missing
    data = demo_issued_document("NATIONAL_ID", "CID-7654321", "Alice Example", "2026-12-12", "2031-12-11", "Demo")
    at.text_input(key=f"is_num_{aid}").input("CID-7654321")
    at.text_input(key=f"is_iss_{aid}").input("2026-12-12")
    at.text_input(key=f"is_exp_{aid}").input("2031-12-11")
    at.text_input(key=f"is_auth_{aid}").input("Synthetic Issuing Authority (demo)")
    at.file_uploader(key=f"is_file_{aid}").set_value(("issued.pdf", data, "application/pdf"))
    at.button(key=f"is_submit_{aid}").click().run()
    assert not at.exception, at.exception
    assert any("registered. The application is complete" in s.value for s in at.success)
    assert app_of(ui)["status"] == "COMPLETED"

    # The citizen sees the renewed document and the old one in the history.
    cz = AppTest.from_file(CITIZEN_APP, default_timeout=60)
    cz.run()
    cz.text_input(key="si_identifier").input(ui.citizen_email)
    cz.text_input(key="si_password").input(PASSWORD)
    cz.button(key="si_submit").click().run()
    cz.sidebar.radio(key="section_citizen").set_value("tab_documents").run()
    page = " ".join(m.value for m in cz.markdown)
    assert "CID\\-7654321" in page and "Valid" in page
    assert any("Demonstration record" in c.value for c in cz.caption)
    assert any("Superseded by a renewed document" in c.value for c in cz.caption)
    assert any(e.label.startswith("Document history (1)") for e in cz.expander)


def test_citizen_submits_external_document_in_the_portal(ui):
    aid = ui.aid
    cz = AppTest.from_file(CITIZEN_APP, default_timeout=60)
    cz.run()
    cz.text_input(key="si_identifier").input(ui.citizen_email)
    cz.text_input(key="si_password").input(PASSWORD)
    cz.button(key="si_submit").click().run()
    cz.sidebar.radio(key="section_citizen").set_value("tab_applications").run()
    cz.button(key=f"track_{aid}").click().run()
    data = demo_issued_document("NATIONAL_ID", "CID-EXT-9", "Alice Example", "2026-12-01", "2031-11-30", "Demo")
    cz.text_input(key=f"ex_num_{aid}").input("CID-EXT-9")
    cz.text_input(key=f"ex_iss_{aid}").input("2026-12-01")
    cz.text_input(key=f"ex_exp_{aid}").input("2031-11-30")
    cz.text_input(key=f"ex_auth_{aid}").input("Embassy (demo)")
    cz.file_uploader(key=f"ex_file_{aid}").set_value(("external.pdf", data, "application/pdf"))
    cz.button(key=f"ex_submit_{aid}").click().run()
    assert not cz.exception, cz.exception
    assert "Submitted. Staff will verify the document." in [s.value for s in cz.success]
    staff = portal_as("civil@example.com")
    staff.radio(key="rq_queue_RENEWAL").set_value("EXTERNAL_VERIFICATION").run()
    staff.button(key=f"ext_accept_{aid}").click().run()
    assert any("Verified" in s.value for s in staff.success)
    assert app_of(ui)["status"] == "COMPLETED"
