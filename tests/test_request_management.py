"""Request management in the Renewal Administration Portal: queues, manual, automatic and re-assignment,
human-only decisions with reasons, payment enablement, audit and citizen notifications."""
import hashlib
import json
from datetime import timedelta
from pathlib import Path

import boto3
import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, REGION, call, issue_document, sign_up_verified, staff_user, token_for, web_call
from govease_core import config

ROOT = Path(__file__).resolve().parents[1]
PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CITIZEN_APP = str(ROOT / "web-ui" / "app.py")
CIVIL, LICENSING = "Civil Registry", "Licensing"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic photo " * 4


def _setup(env):
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL, LICENSING]))
    config.reset()
    env.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d, required_documents = :r",
        ExpressionAttributeValues={":d": CIVIL, ":r": ["Passport photo"]})
    env.admin_sub = staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.civil2_sub = staff_user(env, "civil2@example.com", "STAFF_AGENT", department=CIVIL, name="Cody Civil")
    env.lic_sub = staff_user(env, "lic@example.com", "STAFF_AGENT", department=LICENSING, name="Lee Lic")
    env.admin, env.civil = token_for(env, "admin@example.com"), token_for(env, "civil@example.com")
    env.civil2, env.lic = token_for(env, "civil2@example.com"), token_for(env, "lic@example.com")
    form = sign_up_verified(env)
    env.citizen_email = form["email"]
    env.alice = token_for(env, form["email"])
    env.cid = web_call("complete_registration", env.alice)["citizen"]["citizen_id"]
    env.alice_sub = web_call("get_my_profile", env.alice)["actor_id"]
    env.doc = web_call("add_document", env.alice, document_type="NATIONAL_ID", document_number="CID-1234567",
                       issue_date="2021-01-01", expiry_date=(FIXED_NOW.date() + timedelta(days=20)).isoformat())
    slot = web_call("create_document_upload", env.alice, file_name="photo.png", content_type="image/png",
                    size_bytes=len(PNG), sha256=hashlib.sha256(PNG).hexdigest(), purpose="SUPPORTING",
                    requirement="Passport photo")
    boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=PNG)
    web_call("verify_supporting_upload", env.alice, upload_id=slot["upload_id"])
    env.app = web_call("submit_application", env.alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
                       document_id=env.doc["document_id"], confirmed=True,
                       attachments=[{"requirement_index": 0, "upload_id": slot["upload_id"]}])
    env.aid = env.app["application_id"]
    return env


@pytest.fixture
def desk(cognito):
    return _setup(cognito)


def queue(env, token, name, **args):
    return [a["application_id"] for a in web_call("list_request_queue", token, queue=name, **args)["applications"]]


def decide(env, token, decision, reason=None, **extra):
    return web_call("decide_application", token, application_id=env.aid, decision=decision, reason=reason, **extra)


def notifications(env):
    return [n["message"] for n in web_call("list_notifications", env.alice, limit=50)["notifications"]]


# ---- queues and the full lifecycle --------------------------------------------------------------
def test_request_moves_through_every_queue(desk):
    assert queue(desk, desk.admin, "UNASSIGNED", application_type="RENEWAL") == [desk.aid]
    assert queue(desk, desk.civil, "UNASSIGNED") == [desk.aid]  # their department
    assert queue(desk, desk.lic, "UNASSIGNED") == []
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    assert queue(desk, desk.admin, "ASSIGNED") == [desk.aid] and queue(desk, desk.admin, "UNASSIGNED") == []
    assert decide(desk, desk.civil, "START_REVIEW")["status"] == "UNDER_REVIEW"
    assert queue(desk, desk.admin, "UNDER_REVIEW") == [desk.aid]
    assert decide(desk, desk.civil, "REQUEST_CORRECTION", "The photo is blurred")["status"] == "ADDITIONAL_INFO_REQUIRED"
    assert queue(desk, desk.admin, "CORRECTION_REQUIRED") == [desk.aid]
    # The citizen sends the correction back for review.
    web_call("update_application_status", desk.alice, application_id=desk.aid, new_status="UNDER_REVIEW",
             note="Uploaded a clearer photo")
    approved = decide(desk, desk.civil, "APPROVE", "All documents in order")
    assert approved["status"] == "APPROVED" and approved["payment_status"] == "PENDING"
    assert queue(desk, desk.admin, "APPROVED") == [desk.aid] and queue(desk, desk.admin, "AWAITING_PAYMENT") == [desk.aid]
    # Approval enables payment: the citizen records the exact fee, staff confirm it.
    assert web_call("record_payment", desk.alice, application_id=desk.aid, amount=99, method="CARD")["error"] == \
        "VALIDATION_ERROR"
    pay = web_call("record_payment", desk.alice, application_id=desk.aid, amount=100, method="CARD")
    web_call("update_payment_status", desk.civil, payment_id=pay["payment_id"], status="PAID")
    assert queue(desk, desk.admin, "PAID") == [desk.aid] and queue(desk, desk.admin, "AWAITING_PAYMENT") == []
    issued, _ = issue_document(lambda tool, **a: web_call(tool, desk.civil, **a), desk.aid, desk.cid, "CID-7654321")
    assert issued["status"] == "COMPLETED" and queue(desk, desk.admin, "COMPLETED") == [desk.aid]
    counts = web_call("request_queue_counts", desk.admin, application_type="RENEWAL")["counts"]
    assert counts["COMPLETED"] == 1 and counts["UNASSIGNED"] == 0
    # The task followed the application, so the workload is free again.
    task = web_call("list_tasks", desk.admin, status="DONE")["tasks"]
    assert [t["application_id"] for t in task] == [desk.aid]


def test_rejection_queue_and_reason(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    decide(desk, desk.civil, "START_REVIEW")
    for decision in ("REJECT", "REQUEST_CORRECTION"):
        assert decide(desk, desk.civil, decision)["error"] == "VALIDATION_ERROR"
        assert decide(desk, desk.civil, decision, "no")["error"] == "VALIDATION_ERROR"
    out = decide(desk, desk.civil, "REJECT", "The applicant is not the card holder")
    assert out["status"] == "REJECTED" and queue(desk, desk.admin, "REJECTED") == [desk.aid]
    app = web_call("check_status", desk.alice, application_id=desk.aid)
    assert app["last_decision"]["reason"] == "The applicant is not the card holder"
    assert app["last_decision"]["by_role"] == "STAFF_AGENT"
    assert any("rejected. Reason: The applicant is not the card holder" in m for m in notifications(desk))
    # The renewal closed, so the document can be renewed again later.
    assert web_call("list_documents", desk.alice)["documents"][0]["display_status"] != "UNDER_RENEWAL"


# ---- assignment ---------------------------------------------------------------------------------
def test_manual_assignment_requires_an_eligible_staff_agent(desk):
    out = web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.lic_sub)
    assert out["error"] == "VALIDATION_ERROR" and "Civil Registry" in out["message"]
    web_call("update_user", desk.admin, user_id=desk.civil_sub, status="DISABLED")
    assert web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)["error"] == \
        "VALIDATION_ERROR"
    assert web_call("assign_task", desk.civil2, application_id=desk.aid, assignee_id=desk.civil2_sub)["error"] == \
        "FORBIDDEN"


def test_reassignment_requires_a_reason_and_is_audited(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    assert web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil2_sub)["error"] == \
        "VALIDATION_ERROR"
    assert web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub,
                    reason="Same person again")["error"] == "CONFLICT"
    out = web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil2_sub,
                   reason="Cara is on leave this week")
    assert out["assignee_id"] == desk.civil2_sub and len(out["reassigned_tasks"]) == 1
    entries = web_call("query_audit_log", desk.admin, entity_type="APPLICATION", entity_id=desk.aid)["entries"]
    reassign = next(e for e in entries if e["action"] == "REASSIGN")
    assert reassign["changes"]["reason"] == "Cara is on leave this week"
    assert reassign["changes"]["previous_assignees"] == [desk.civil_sub]
    assert any(e["action"] == "ASSIGN" for e in entries)
    old = [n["message"] for n in web_call("list_notifications", desk.civil)["notifications"]]
    assert any("reassigned. Reason: Cara is on leave this week" in m for m in old)
    # The old assignee can no longer decide; the new one can.
    assert decide(desk, desk.civil, "START_REVIEW")["error"] == "FORBIDDEN"
    assert decide(desk, desk.civil2, "START_REVIEW")["status"] == "UNDER_REVIEW"


def test_automatic_assignment_by_department_and_workload(desk):
    other = web_call("submit_application", desk.alice, service_type="SVC-ADDRESS-CHANGE", form_data={},
                     citizen_id=desk.cid)
    web_call("assign_task", desk.admin, application_id=other["application_id"], assignee_id=desk.civil_sub)
    out = web_call("auto_assign", desk.admin, application_id=desk.aid)
    assert out["assignee_id"] == desk.civil2_sub and out["assignment_method"] == "AUTO"  # fewest open tasks
    assert web_call("auto_assign", desk.admin, application_id=desk.aid)["error"] == "CONFLICT"  # already assigned
    # Nobody with spare capacity in the department: no assignment.
    for sub in (desk.civil_sub, desk.civil2_sub):
        web_call("update_user", desk.admin, user_id=sub, workload_capacity=1)
    third = web_call("submit_application", desk.alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=desk.cid)
    result = web_call("auto_assign_unassigned", desk.admin)
    assert third["application_id"] in result["skipped"]
    assert web_call("auto_assign_unassigned", desk.civil)["error"] == "FORBIDDEN"


def test_auto_assignment_on_submission_when_enabled(desk):
    web_call("update_settings", desk.admin, auto_assign_on_submit=True)
    new = web_call("submit_application", desk.alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=desk.cid)
    app = web_call("check_status", desk.admin, application_id=new["application_id"])
    assert app["assignee"] in (desk.civil_sub, desk.civil2_sub)
    entry = next(e for e in web_call("query_audit_log", desk.admin, entity_type="APPLICATION",
                                     entity_id=new["application_id"])["entries"] if e["action"] == "ASSIGN")
    assert entry["actor_id"] == "AUTO_ASSIGN" and entry["actor_role"] == "SYSTEM" and entry["changes"]["method"] == "AUTO"


# ---- human-only decisions -----------------------------------------------------------------------
def test_ai_agent_cannot_make_official_decisions(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    web_call("decide_application", desk.civil, application_id=desk.aid, decision="START_REVIEW")
    # The same people, but through the Gateway (the AI agent's channel): refused.
    for actor in (desk.civil_sub, desk.admin_sub):
        out = call("update_application_status", actor, application_id=desk.aid, new_status="APPROVED")
        assert out["error"] == "FORBIDDEN" and "AI assistant cannot approve" in out["message"]
    assert call("assign_task", desk.admin_sub, application_id=desk.aid, assignee_id=desk.civil2_sub,
                reason="Through the agent")["error"] == "FORBIDDEN"
    # The citizen cannot decide either, in either channel.
    assert decide(desk, desk.alice, "APPROVE")["error"] == "FORBIDDEN"
    assert call("update_application_status", desk.alice_sub, application_id=desk.aid,
                new_status="APPROVED")["error"] == "FORBIDDEN"
    # Payment confirmation is also human-only.
    decide(desk, desk.civil, "APPROVE")
    pay = web_call("record_payment", desk.alice, application_id=desk.aid, amount=100, method="CARD")
    assert call("update_payment_status", desk.civil_sub, payment_id=pay["payment_id"], status="PAID")["error"] == \
        "FORBIDDEN"
    # Citizens can still cancel through the assistant.
    assert call("check_status", desk.alice_sub, application_id=desk.aid)["status"] == "APPROVED"


def test_department_colleagues_see_but_cannot_decide(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    assert web_call("check_status", desk.civil2, application_id=desk.aid)["application_id"] == desk.aid
    assert decide(desk, desk.civil2, "START_REVIEW")["error"] == "FORBIDDEN"
    assert decide(desk, desk.admin, "START_REVIEW")["status"] == "UNDER_REVIEW"  # administrators may


def test_every_status_change_notifies_the_citizen_and_is_audited(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    decide(desk, desk.civil, "START_REVIEW")
    decide(desk, desk.civil, "REQUEST_CORRECTION", "Please upload a clearer photo")
    web_call("update_application_status", desk.alice, application_id=desk.aid, new_status="UNDER_REVIEW")
    decide(desk, desk.civil, "APPROVE")
    messages = notifications(desk)
    assert any("is now under review" in m for m in messages)
    assert any("needs a correction: Please upload a clearer photo" in m for m in messages)
    assert any("was approved. Payment of 100 is now due." in m for m in messages)
    entries = web_call("query_audit_log", desk.admin, entity_type="APPLICATION", entity_id=desk.aid)["entries"]
    decisions = [(e["changes"]["status"]["to"], e["changes"].get("reason"), e["changes"]["channel"])
                 for e in entries if e["action"] == "DECISION"]
    assert ("ADDITIONAL_INFO_REQUIRED", "Please upload a clearer photo", "WEB") in decisions
    assert ("APPROVED", None, "WEB") in decisions
    assert sum(1 for e in entries if e["action"] == "STATUS_CHANGE") == 2  # review start + citizen resubmission


def test_reviewers_open_supporting_documents(desk):
    web_call("assign_task", desk.admin, application_id=desk.aid, assignee_id=desk.civil_sub)
    out = web_call("get_attachment_url", desk.civil, application_id=desk.aid, index=0)
    assert out["requirement"] == "Passport photo" and "X-Amz-Expires=300" in out["view_url"]
    assert out["document_key"].startswith(f"citizens/{desk.cid}/supporting/")
    assert web_call("get_attachment_url", desk.lic, application_id=desk.aid, index=0)["error"] == "FORBIDDEN"
    own = web_call("get_attachment_url", desk.alice, application_id=desk.aid, index=0)
    assert own["document_key"] is None and own["view_url"]
    assert web_call("get_attachment_url", desk.civil, application_id=desk.aid, index=5)["error"] == "NOT_FOUND"


# ---- portal UI ----------------------------------------------------------------------------------
@pytest.fixture
def ui(web):
    return _setup(web)


def portal_as(email, section="adm_renewals"):
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value(section).run()
    assert not at.exception, at.exception
    return at


def test_portal_queues_assignment_and_decisions(ui):
    aid = ui.aid
    admin = portal_as("admin@example.com")
    options = list(admin.radio(key="rq_queue_RENEWAL").options)
    assert options[0] == "Unassigned (1)" and len(options) == 11  # including On hold
    admin.selectbox(key=f"as_user_{aid}").set_value(ui.civil_sub)
    admin.button(key=f"as_submit_{aid}").click().run()
    assert "Saved." in [s.value for s in admin.success]
    # Reassignment needs a reason.
    admin.radio(key="rq_queue_RENEWAL").set_value("ASSIGNED").run()
    admin.selectbox(key=f"as_user_{aid}").set_value(ui.civil2_sub)
    admin.button(key=f"as_submit_{aid}").click().run()
    assert "Enter a reason of at least 5 characters." in [e.value for e in admin.error]

    staff = portal_as("civil@example.com")
    staff.radio(key="rq_queue_RENEWAL").set_value("ASSIGNED").run()
    assert any("cannot approve" in c.value for c in staff.caption)
    staff.button(key=f"dc_start_{aid}").click().run()
    staff.radio(key="rq_queue_RENEWAL").set_value("UNDER_REVIEW").run()
    staff.button(key=f"dc_request_correction_{aid}").click().run()
    assert "Enter a reason of at least 5 characters." in [e.value for e in staff.error]
    staff.text_area(key=f"dc_reason_{aid}").input("The photo is blurred")
    staff.button(key=f"dc_request_correction_{aid}").click().run()
    assert any("Request correction" in s.value for s in staff.success)
    app = web_call("check_status", ui.admin, application_id=aid)
    assert app["status"] == "ADDITIONAL_INFO_REQUIRED" and app["last_decision"]["reason"] == "The photo is blurred"


def test_ai_check_is_advisory_only(ui):
    aid = ui.aid
    web_call("assign_task", ui.admin, application_id=aid, assignee_id=ui.civil_sub)
    staff = portal_as("civil@example.com")
    staff.radio(key="rq_queue_RENEWAL").set_value("ASSIGNED").run()
    staff.button(key=f"att_ai_{aid}_0").click().run()
    assert any(i.value.startswith("AI assistant (advisory only, not a decision):") for i in staff.info)
    sent = ui.agent.calls[-1]
    assert sent["document_key"].startswith(f"citizens/{ui.cid}/supporting/") and "Do not decide" in sent["prompt"]
    assert web_call("check_status", ui.admin, application_id=aid)["status"] == "SUBMITTED"  # nothing decided


def test_citizen_sees_correction_resubmits_and_pays(ui):
    aid = ui.aid
    web_call("assign_task", ui.admin, application_id=aid, assignee_id=ui.civil_sub)
    decide(ui, ui.civil, "START_REVIEW")
    decide(ui, ui.civil, "REQUEST_CORRECTION", "Please upload a clearer photo")
    at = AppTest.from_file(CITIZEN_APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(ui.citizen_email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="section_citizen").set_value("tab_applications").run()
    at.button(key=f"track_{aid}").click().run()
    assert any("Please upload a clearer photo" in w.value for w in at.warning)
    at.text_area(key=f"rs_note_{aid}").input("Uploaded a clearer photo at the centre")
    at.button(key=f"rs_submit_{aid}").click().run()
    assert "Your correction was sent for review." in [s.value for s in at.success]
    decide(ui, ui.civil, "APPROVE")
    at.button(key=f"track_{aid}").click().run()
    assert any("Amount due" in i.value for i in at.info)
    assert any("SIMULATED TEST PAYMENT" in w.value for w in at.warning)
    at.button(key=f"pay_submit_{aid}").click().run()  # default test outcome: approved
    assert any("Test payment succeeded" in s.value for s in at.success)
    payments = web_call("list_payments", ui.admin, status="PAID")["payments"]
    assert [p["application_id"] for p in payments] == [aid] and payments[0]["amount"] == 100
