"""Citizen renewal request submission: prepare, prefill, supporting documents, confirmation,
submit_application with the full record, duplicate prevention, My Applications and check_status."""
import hashlib
import re
from datetime import timedelta
from pathlib import Path

import boto3
import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, REGION, call, sign_up_verified, staff_user, token_for, web_call

TODAY = FIXED_NOW.date()
APP = str(Path(__file__).resolve().parents[1] / "web-ui" / "app.py")
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic passport photo " * 4


def in_days(n):
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def renewal_env(cognito):
    services = cognito.ddb.Table("workshop-govease-services")
    services.update_item(Key={"service_id": "SVC-ID-RENEW"},
                         UpdateExpression="SET required_documents = :d, requirements = :r, department = :dep",
                         ExpressionAttributeValues={":d": ["Current civil ID", "Passport photo"],
                                                    ":r": ["Applicant must be the card holder"],
                                                    ":dep": "Synthetic Civil Registry (demo)"})
    form = sign_up_verified(cognito)
    cognito.token = token_for(cognito, form["email"])
    cognito.cid = web_call("complete_registration", cognito.token)["citizen"]["citizen_id"]
    cognito.doc = web_call("add_document", cognito.token, document_type="NATIONAL_ID", document_number="CID-20481234",
                           issue_date="2021-12-01", expiry_date=in_days(20))
    return cognito


def supporting_upload(env, token, data=PNG, name="photo.png", ctype="image/png", verify=True):
    slot = web_call("create_document_upload", token, file_name=name, content_type=ctype, size_bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(), purpose="SUPPORTING", requirement="Passport photo")
    assert "error" not in slot, slot
    boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=data)
    if verify:
        assert web_call("verify_supporting_upload", token, upload_id=slot["upload_id"])["status"] == "VERIFIED"
    return slot


def submit(env, token=None, **overrides):
    args = dict(service_type="SVC-ID-RENEW", citizen_id=env.cid, document_id=env.doc["document_id"],
                application_type="RENEWAL", confirmed=True,
                form_data={"contact_phone": "+971501112233", "preferred_language": "ar", "notes": "Morning visit"})
    args.update(overrides)
    return web_call("submit_application", token or env.token, **args)


# ---- prepare ----------------------------------------------------------------------------------
def test_prepare_shows_service_fee_time_requirements_and_prefilled_form(renewal_env):
    env = renewal_env
    prep = web_call("prepare_renewal", env.token, document_id=env.doc["document_id"])
    service = prep["service"]
    assert service["service_id"] == "SVC-ID-RENEW" and service["fee"] == 100 and service["processing_days"] == 5
    assert service["department"] == "Synthetic Civil Registry (demo)"
    assert service["requirements"] == ["Applicant must be the card holder"]
    assert service["demonstration"] is True and prep["demonstration_data"] is True
    supporting = prep["supporting_documents"]
    assert supporting[0]["requirement"] == "Current civil ID"
    assert supporting[0]["satisfied_by"]["document_id"] == env.doc["document_id"]  # the document being renewed
    assert supporting[1] == {"index": 1, "requirement": "Passport photo", "document_type": None, "satisfied_by": None}
    assert prep["missing_supporting_documents"] == [1]
    prefilled = prep["form"]["prefilled"]
    assert prefilled["full_name"] == "Alice Example" and prefilled["national_id"] == "784-1990-1234567-1"
    assert prefilled["document_number"] == "CID-20481234" and prefilled["document_expiry_date"] == in_days(20)
    assert prep["form"]["editable"]["contact_phone"] == "+971501234567"
    assert prep["can_submit"] is True and prep["open_application"] is None


def test_prepare_for_ineligible_or_unknown_documents(renewal_env):
    env = renewal_env
    valid = web_call("add_document", env.token, document_type="NATIONAL_ID", document_number="CID-999",
                     issue_date="2025-01-01", expiry_date=in_days(800))
    prep = web_call("prepare_renewal", env.token, document_id=valid["document_id"])
    assert prep["can_submit"] is False and prep["eligibility"]["eligibility_reason"] == "NOT_YET_DUE"
    passport = web_call("add_document", env.token, document_type="PASSPORT", document_number="SP-1",
                        issue_date="2020-01-01", expiry_date=in_days(10))
    prep = web_call("prepare_renewal", env.token, document_id=passport["document_id"])
    assert prep["service"] is None and prep["can_submit"] is False


# ---- submit -----------------------------------------------------------------------------------
def test_submission_requires_explicit_confirmation(renewal_env):
    env = renewal_env
    out = submit(env, confirmed=False)
    assert out["error"] == "VALIDATION_ERROR" and "confirm" in out["message"]
    assert submit(env, confirmed="no")["error"] == "VALIDATION_ERROR"


def test_missing_supporting_documents_block_submission(renewal_env):
    env = renewal_env
    out = submit(env)
    assert out["error"] == "VALIDATION_ERROR" and "Passport photo" in out["message"]


def test_verified_fields_cannot_be_overridden(renewal_env):
    env = renewal_env
    slot = supporting_upload(env, env.token)
    out = submit(env, form_data={"full_name": "Someone Else", "contact_phone": "+971500000000"},
                 attachments=[{"requirement_index": 1, "upload_id": slot["upload_id"]}])
    assert out["error"] == "VALIDATION_ERROR" and "full_name" in out["message"]


def test_complete_renewal_submission_saves_the_full_record(renewal_env):
    env = renewal_env
    slot = supporting_upload(env, env.token)
    out = submit(env, attachments=[{"requirement_index": 1, "upload_id": slot["upload_id"]}])
    assert "error" not in out, out
    assert re.match(r"^APP-20261212-[0-9A-F]{10}$", out["application_id"])
    assert out["status"] == "SUBMITTED" and out["payment_status"] == "NOT_DUE"
    app = env.ddb.Table("workshop-govease-applications").get_item(Key={"application_id": out["application_id"]})["Item"]
    assert {k: app[k] for k in ("citizen_id", "document_id", "service_id", "department", "application_type",
                                 "submitted_date", "status", "payment_status")} == {
        "citizen_id": env.cid, "document_id": env.doc["document_id"], "service_id": "SVC-ID-RENEW",
        "department": "Synthetic Civil Registry (demo)", "application_type": "RENEWAL",
        "submitted_date": "2026-12-12", "status": "SUBMITTED", "payment_status": "NOT_DUE"}
    assert app["fee"] == 100 and app["fee_demonstration"] is True and app["confirmed_by_citizen"] is True
    form = app["form_data"]
    assert form["full_name"] == "Alice Example" and form["document_number"] == "CID-20481234"
    assert form["contact_phone"] == "+971501112233" and form["preferred_language"] == "ar"
    assert [a["requirement"] for a in app["attachments"]] == ["Current civil ID", "Passport photo"]
    assert app["attachments"][1]["upload_id"] == slot["upload_id"]
    assert app["status_history"][0]["status"] == "SUBMITTED"
    upload = env.records.get_item(Key={"pk": f"UPLOAD#{slot['upload_id']}", "sk": "META"})["Item"]
    assert upload["status"] == "ATTACHED" and upload["application_id"] == out["application_id"]
    doc = web_call("list_documents", env.token)["documents"][0]
    assert doc["display_status"] == "UNDER_RENEWAL"
    # The index item carries what My Applications lists.
    listed = web_call("list_applications", env.token)["applications"][0]
    assert {listed[k] for k in ("application_type", "payment_status", "submitted_date")} == {
        "RENEWAL", "NOT_DUE", "2026-12-12"}


def test_duplicate_active_renewal_is_prevented(renewal_env):
    env = renewal_env
    slot = supporting_upload(env, env.token)
    first = submit(env, attachments=[{"requirement_index": 1, "upload_id": slot["upload_id"]}])
    second_slot = supporting_upload(env, env.token, data=PNG + b"2")
    again = submit(env, attachments=[{"requirement_index": 1, "upload_id": second_slot["upload_id"]}])
    assert again["error"] == "CONFLICT" and first["application_id"] in again["message"]
    assert web_call("start_renewal", env.token, document_id=env.doc["document_id"])["error"] == "CONFLICT"
    prep = web_call("prepare_renewal", env.token, document_id=env.doc["document_id"])
    assert prep["open_application"]["application_id"] == first["application_id"] and prep["can_submit"] is False
    # Once the citizen cancels, a new request is possible.
    web_call("update_application_status", env.token, application_id=first["application_id"], new_status="CANCELLED")
    assert "application_id" in submit(env, attachments=[{"requirement_index": 1, "upload_id": second_slot["upload_id"]}])


def test_attachment_rules(renewal_env):
    env = renewal_env
    unverified = supporting_upload(env, env.token, verify=False)
    assert submit(env, attachments=[{"requirement_index": 1, "upload_id": unverified["upload_id"]}])["error"] == \
        "VALIDATION_ERROR"
    assert submit(env, attachments=[{"requirement_index": 7, "upload_id": unverified["upload_id"]}])["error"] == \
        "VALIDATION_ERROR"
    sign_up_verified(env, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob")
    bob = token_for(env, "bob@example.com")
    web_call("complete_registration", bob)
    bobs = supporting_upload(env, bob, data=PNG + b"bob")
    assert submit(env, attachments=[{"requirement_index": 1, "upload_id": bobs["upload_id"]}])["error"] == "FORBIDDEN"
    # Bob cannot request a renewal of Alice's document.
    assert submit(env, token=bob, attachments=[{"requirement_index": 1, "upload_id": bobs["upload_id"]}])["error"] == \
        "FORBIDDEN"
    # A supporting file is not a document record, and a tampered one is rejected.
    assert web_call("save_uploaded_document", env.token, upload_id=unverified["upload_id"], document_type="OTHER",
                    document_number="X1", issue_date="2020-01-01", expiry_date="2030-01-01")["error"] == "VALIDATION_ERROR"
    bad = supporting_upload(env, env.token, data=b"%PDF-1.4 not a png" + b"0" * 20, verify=False)
    assert web_call("verify_supporting_upload", env.token, upload_id=bad["upload_id"])["error"] == "VALIDATION_ERROR"


def test_ineligible_document_cannot_be_submitted(renewal_env):
    env = renewal_env
    valid = web_call("add_document", env.token, document_type="NATIONAL_ID", document_number="CID-777",
                     issue_date="2025-01-01", expiry_date=in_days(800))
    assert submit(env, document_id=valid["document_id"])["error"] == "INVALID_TRANSITION"


def test_general_submissions_keep_working_with_the_new_fields(renewal_env):
    env = renewal_env
    out = web_call("submit_application", env.token, service_type="SVC-ADDRESS-CHANGE", form_data={"street": "1"},
                   citizen_id="ignored")
    assert out["status"] == "SUBMITTED" and out["payment_status"] == "NOT_DUE"
    app = env.ddb.Table("workshop-govease-applications").get_item(Key={"application_id": out["application_id"]})["Item"]
    assert app["application_type"] == "GENERAL" and app["citizen_id"] == env.cid and app["form_data"] == {"street": "1"}
    assert web_call("submit_application", env.token, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
                    application_type="RENEWAL")["error"] == "VALIDATION_ERROR"
    # Unregistered (legacy) callers are unchanged.
    assert call("submit_application", service_type="SVC-ID-RENEW", form_data={}, citizen_id="CIT-01")["status"] == "SUBMITTED"


def test_check_status_is_owner_only_and_tracks_payment(renewal_env):
    env = renewal_env
    slot = supporting_upload(env, env.token)
    aid = submit(env, attachments=[{"requirement_index": 1, "upload_id": slot["upload_id"]}])["application_id"]
    tracked = web_call("check_status", env.token, application_id=aid)
    assert tracked["status"] == "SUBMITTED" and tracked["payment_status"] == "NOT_DUE"
    sign_up_verified(env, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob")
    bob = token_for(env, "bob@example.com")
    web_call("complete_registration", bob)
    assert web_call("check_status", bob, application_id=aid)["error"] == "FORBIDDEN"
    sub = web_call("get_my_profile", env.token)["actor_id"]
    assert call("check_status", sub, application_id=aid)["application_id"] == aid  # agent channel, same owner
    staff_user(env, "admin@example.com", "ADMIN")
    admin = token_for(env, "admin@example.com")
    for status in ("UNDER_REVIEW", "APPROVED"):
        web_call("update_application_status", admin, application_id=aid, new_status=status, note=f"{status} note")
    assert web_call("check_status", env.token, application_id=aid)["payment_status"] == "PENDING"
    pay = web_call("record_payment", env.token, application_id=aid, amount=100, method="CARD")
    web_call("update_payment_status", admin, payment_id=pay["payment_id"], status="PAID")
    tracked = web_call("check_status", env.token, application_id=aid)
    assert tracked["payment_status"] == "PAID"
    assert [h["status"] for h in tracked["status_history"]] == ["SUBMITTED", "UNDER_REVIEW", "APPROVED"]
    assert web_call("list_applications", env.token)["applications"][0]["payment_status"] == "PAID"


def test_agent_can_submit_after_confirmation(renewal_env):
    env = renewal_env
    env.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="REMOVE required_documents")
    sub = web_call("get_my_profile", env.token)["actor_id"]
    unconfirmed = call("submit_application", sub, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
                       document_id=env.doc["document_id"])
    assert unconfirmed["error"] == "VALIDATION_ERROR"
    out = call("submit_application", sub, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
               document_id=env.doc["document_id"], application_type="RENEWAL", confirmed=True)
    assert out["application_type"] == "RENEWAL" and out["status"] == "SUBMITTED"


def test_web_only_renewal_tools_are_not_published():
    import json
    spec = json.loads((Path(__file__).resolve().parents[1] / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"prepare_renewal", "verify_supporting_upload"}
    submit_spec = next(t for t in spec if t["name"] == "submit_application")["inputSchema"]
    assert submit_spec["required"] == ["service_type", "form_data", "citizen_id"]
    assert {"document_id", "application_type", "attachments", "confirmed"} <= set(submit_spec["properties"])


# ---- the pages --------------------------------------------------------------------------------
def _portal(web):
    services = web.ddb.Table("workshop-govease-services")
    services.update_item(Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET required_documents = :d",
                         ExpressionAttributeValues={":d": ["Current civil ID", "Passport photo"]})
    form = sign_up_verified(web)
    token = token_for(web, form["email"])
    web_call("complete_registration", token)
    doc = web_call("add_document", token, document_type="NATIONAL_ID", document_number="CID-20481234",
                   issue_date="2021-12-01", expiry_date=in_days(20))
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(form["email"])
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    return at, doc


def test_full_request_from_my_documents_to_my_applications(web):
    at, doc = _portal(web)
    at.sidebar.radio(key="section_citizen").set_value("tab_documents").run()
    at.button(key=f"renew_{doc['document_id']}").click().run()
    assert at.sidebar.radio(key="section_citizen").value == "tab_renewal_request"
    page = " ".join(m.value for m in at.markdown)
    assert "National ID Renewal" in page and "100 \\(currency not configured\\) — demonstration value" in page
    assert "about 5 days" in page and "❌ Passport photo — missing" in page and "✅ Current civil ID" in page
    # Verified fields are read-only and prefilled.
    assert at.text_input(key=f"rr_pre_full_name_{doc['document_id']}").value == "Alice Example"
    assert at.text_input(key=f"rr_pre_full_name_{doc['document_id']}").disabled
    assert at.text_input(key=f"rr_pre_document_number_{doc['document_id']}").value == "CID-20481234"
    assert at.text_input(key=f"rr_phone_{doc['document_id']}").value == "+971501234567"
    # Submission stays disabled until the missing document is uploaded and the citizen confirms.
    assert at.button(key="rr_submit").disabled
    at.file_uploader[0].set_value(("photo.png", PNG, "image/png")).run()
    assert r"✅ Passport photo — uploaded\: photo\.png" in " ".join(m.value for m in at.markdown)
    assert at.button(key="rr_submit").disabled
    at.checkbox(key=f"rr_confirm_{doc['document_id']}").check().run()
    assert not at.button(key="rr_submit").disabled
    at.button(key="rr_submit").click().run()
    assert not at.exception
    assert at.sidebar.radio(key="section_citizen").value == "tab_applications"
    assert any("Renewal request submitted" in s.value for s in at.success)
    detail = " ".join(m.value for m in at.markdown)
    assert "National ID Renewal" in detail and "Payment not due yet" in detail and "Submitted" in detail
    assert "••••••••1234" in detail and "Status history" in detail
    assert web.agent.calls == [] or all("token" not in str(c) for c in web.agent.calls)


def test_track_by_id_only_finds_own_applications(web):
    at, _ = _portal(web)
    other = call("submit_application", service_type="SVC-ID-RENEW", form_data={}, citizen_id="CIT-99")
    at.sidebar.radio(key="section_citizen").set_value("tab_applications").run()
    at.text_input(key="tr_id").input(other["application_id"])
    at.button(key="tr_submit").click().run()
    assert "No application with this ID was found in your account." in [e.value for e in at.error]
    at.text_input(key="tr_id").input("APP-DOES-NOT-EXIST")
    at.button(key="tr_submit").click().run()
    assert "No application with this ID was found in your account." in [e.value for e in at.error]


def test_open_request_is_shown_instead_of_a_second_form(web):
    at, doc = _portal(web)
    web.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="REMOVE required_documents")
    at.sidebar.radio(key="section_citizen").set_value("tab_renewal_request").run()
    at.checkbox(key=f"rr_confirm_{doc['document_id']}").check().run()
    at.button(key="rr_submit").click().run()
    at.sidebar.radio(key="section_citizen").set_value("tab_renewal_request").run()
    # The document is now under renewal, so it is offered only to show the open request.
    assert any("already open" in w.value for w in at.warning)
    assert "rr_submit" not in [b.key for b in at.button]


def test_renewal_request_in_arabic(web):
    at, doc = _portal(web)
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    at.sidebar.radio(key="section_citizen").set_value("tab_renewal_request").run()
    assert "طلب تجديد" in [s.value for s in at.subheader]
    assert at.checkbox(key=f"rr_confirm_{doc['document_id']}").label.startswith("أؤكد")
