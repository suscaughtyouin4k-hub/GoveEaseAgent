"""My Documents backend: upload slots, verification, Textract extraction, review and save,
statuses, temporary links, duplicates and access control. Uses synthetic documents only."""
import base64
import hashlib
import json
import sys
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3
import pytest

from conftest import FIXED_NOW, REGION, call, sign_up_verified, staff_user, token_for, web_call
from fake_textract import FakeTextract, response_from_lines
from govease_core import config, documents

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from make_synthetic_documents import make_pdf, synthetic_documents  # noqa: E402

TODAY = FIXED_NOW.date()
SYNTHETIC = {d["document_type"]: d for d in synthetic_documents(TODAY)}


@pytest.fixture
def docs(cognito, monkeypatch):
    fake = FakeTextract()
    monkeypatch.setattr(documents, "_textract", lambda: fake)
    form = sign_up_verified(cognito)
    alice = token_for(cognito, form["email"])
    alice_cid = web_call("complete_registration", alice)["citizen"]["citizen_id"]
    sign_up_verified(cognito, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob Example")
    bob = token_for(cognito, "bob@example.com")
    web_call("complete_registration", bob)
    cognito.textract, cognito.alice, cognito.alice_cid, cognito.bob = fake, alice, alice_cid, bob
    cognito.s3 = boto3.client("s3", region_name=REGION)
    return cognito


def pdf_for(code, **changes):
    spec = SYNTHETIC[code]
    fields = [(label, changes.get(label, value)) for label, value in spec["fields"]]
    return make_pdf(spec["title"], fields)


def start_upload(env, token, data, name="doc.pdf", content_type="application/pdf", **overrides):
    args = dict(file_name=name, content_type=content_type, size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest())
    args.update(overrides)
    return web_call("create_document_upload", token, **args)


def upload(env, token, data, name="doc.pdf", content_type="application/pdf", body=None):
    slot = start_upload(env, token, data, name, content_type)
    assert "error" not in slot, slot
    env.s3.put_object(Bucket="workshop-govease-docs", Key=slot["document_key"], Body=body if body is not None else data,
                      ContentType=content_type)
    return slot


def upload_and_save(env, token, code, **changes):
    slot = upload(env, token, pdf_for(code, **changes))
    extracted = web_call("extract_upload", token, upload_id=slot["upload_id"])
    values = extracted["extracted"]
    saved = web_call("save_uploaded_document", token, upload_id=slot["upload_id"],
                     document_type=values["document_type"], document_number=values["document_number"],
                     issue_date=values["issue_date"], expiry_date=values["expiry_date"],
                     holder_name=values["holder_name"], issuing_authority=values["issuing_authority"])
    assert "error" not in saved, saved
    return saved


# ---- parsing ----------------------------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    ("2030-01-31", "2030-01-31"), ("31/01/2030", "2030-01-31"), ("05/03/2030", "2030-03-05"),
    ("03/25/2030", "2030-03-25"), ("31-01-2030", "2030-01-31"), ("31.01.2030", "2030-01-31"),
    ("31 Jan 2030", "2030-01-31"), ("31 January 2030", "2030-01-31"), ("January 31, 2030", "2030-01-31"),
    ("Valid until 2030/01/31", "2030-01-31"), ("31/02/2030", None), ("", None), ("soon", None),
])
def test_parse_date(text, expected):
    assert documents.parse_date(text) == expected


@pytest.mark.parametrize("text, code", [
    ("PASSPORT", "PASSPORT"), ("State of Kuwait Civil ID Card", "NATIONAL_ID"), ("Emirates ID", "NATIONAL_ID"),
    ("Driving Licence", "DRIVING_LICENSE"), ("Driver's License", "DRIVING_LICENSE"),
    ("Trade Licence", "BUSINESS_LICENSE"), ("Vehicle Registration Card", "VEHICLE_REGISTRATION"),
    ("جواز سفر", "PASSPORT"), ("Electricity bill", None),
])
def test_detect_type(text, code):
    assert documents.detect_type(text) == code


@pytest.mark.parametrize("code", sorted(SYNTHETIC))
@pytest.mark.parametrize("queries", [True, False])
def test_every_synthetic_document_is_extracted(code, queries):
    from fake_textract import pdf_lines
    response = response_from_lines(pdf_lines(pdf_for(code)), queries=queries)
    assert documents.extract_fields(response)["values"] == SYNTHETIC[code]["expected"]


def test_low_confidence_query_answers_fall_back_to_forms():
    from fake_textract import pdf_lines
    response = response_from_lines(pdf_lines(pdf_for("PASSPORT")), queries=True, confidence=10)
    parsed = documents.extract_fields(response)
    assert parsed["values"]["document_number"] == "SP1234567"
    assert parsed["confidence"]["document_number"] == 60.0


# ---- upload slot ------------------------------------------------------------------------------
def test_upload_slot_is_scoped_to_one_key_type_and_size(docs):
    data = pdf_for("PASSPORT")
    slot = start_upload(docs, docs.alice, data, name="../../etc/My Passport.pdf")
    assert slot["document_key"].startswith(f"citizens/{docs.alice_cid}/documents/UPL-")
    assert slot["document_key"].endswith(".pdf") and slot["expires_in"] == 300
    fields = slot["upload"]["fields"]
    assert fields["key"] == slot["document_key"] and fields["Content-Type"] == "application/pdf"
    policy = json.loads(base64.b64decode(fields["policy"]))
    assert ["content-length-range", len(data), len(data)] in policy["conditions"]
    assert {"key": slot["document_key"]} in policy["conditions"]
    upload_item = docs.records.get_item(Key={"pk": f"UPLOAD#{slot['upload_id']}", "sk": "META"})["Item"]
    assert upload_item["file_name"] == "My_Passport.pdf" and upload_item["status"] == "PENDING"


@pytest.mark.parametrize("overrides, name, ctype", [
    ({}, "virus.exe", "application/octet-stream"),
    ({}, "scan.png", "application/pdf"),
    ({"size_bytes": 6 * 1024 * 1024}, "big.pdf", "application/pdf"),
    ({"size_bytes": 0}, "empty.pdf", "application/pdf"),
    ({"sha256": "abc"}, "doc.pdf", "application/pdf"),
])
def test_upload_slot_rejects_bad_files(docs, overrides, name, ctype):
    assert start_upload(docs, docs.alice, b"%PDF-1.4 x", name, ctype, **overrides)["error"] == "VALIDATION_ERROR"


# ---- verify, extract, review, save ------------------------------------------------------------
def test_upload_extract_review_and_save(docs):
    slot = upload(docs, docs.alice, pdf_for("PASSPORT"))
    assert docs.textract.calls == []
    extracted = web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])
    assert extracted["extracted"] == SYNTHETIC["PASSPORT"]["expected"]
    assert extracted["name_matches_profile"] is True and extracted["warnings"] == []
    call_args = docs.textract.calls[0]
    assert call_args["FeatureTypes"] == ["FORMS", "QUERIES"]
    assert call_args["Document"]["S3Object"] == {"Bucket": "workshop-govease-docs", "Name": slot["document_key"]}

    # The citizen corrects the document number before saving.
    values = extracted["extracted"]
    saved = web_call("save_uploaded_document", docs.alice, upload_id=slot["upload_id"], document_type="PASSPORT",
                     document_number="sp7654321", issue_date=values["issue_date"], expiry_date=values["expiry_date"],
                     holder_name=values["holder_name"], issuing_authority=values["issuing_authority"])
    assert saved["document_number"] == "SP7654321" and saved["corrected_fields"] == ["document_number"]
    assert saved["display_status"] == "EXPIRING_SOON" and saved["s3_key"] == slot["document_key"]
    assert saved["issuing_authority"] == "Synthetic Passport Office"
    # Saving twice is refused.
    again = web_call("save_uploaded_document", docs.alice, upload_id=slot["upload_id"], document_type="PASSPORT",
                     document_number="SP1", issue_date="2020-01-01", expiry_date="2030-01-01")
    assert again["error"] == "INVALID_TRANSITION"
    staff_user(docs, "admin@example.com", "ADMIN")
    audit = web_call("query_audit_log", token_for(docs, "admin@example.com"), entity_type="DOCUMENT",
                     entity_id=saved["document_id"])
    assert audit["entries"][0]["changes"]["corrected_fields"] == ["document_number"]


def test_save_requires_extraction_first(docs):
    slot = upload(docs, docs.alice, pdf_for("PASSPORT"))
    out = web_call("save_uploaded_document", docs.alice, upload_id=slot["upload_id"], document_type="PASSPORT",
                   document_number="SP1", issue_date="2020-01-01", expiry_date="2030-01-01")
    assert out["error"] == "INVALID_TRANSITION"


def test_document_cards_show_every_status(docs):
    saved = {code: upload_and_save(docs, docs.alice, code) for code in SYNTHETIC}
    listed = {d["document_type"]: d["display_status"] for d in web_call("list_documents", docs.alice)["documents"]}
    assert listed == {"NATIONAL_ID": "VALID", "PASSPORT": "EXPIRING_SOON", "DRIVING_LICENSE": "EXPIRED",
                      "BUSINESS_LICENSE": "VALID", "VEHICLE_REGISTRATION": "VALID"}
    staff_user(docs, "admin@example.com", "ADMIN")
    admin = token_for(docs, "admin@example.com")
    # No passport renewal service yet: a clear message. Once an admin adds one, it is found by name.
    missing = web_call("start_renewal", docs.alice, document_id=saved["PASSPORT"]["document_id"])
    assert missing["error"] == "VALIDATION_ERROR" and "Passport" in missing["message"]
    web_call("create_service", admin, service_id="SVC-PASSPORT-RENEW", name="Passport Renewal", fee=150)
    renewal = web_call("start_renewal", docs.alice, document_id=saved["PASSPORT"]["document_id"])
    assert renewal["service_id"] == "SVC-PASSPORT-RENEW"
    web_call("update_document_status", admin, document_id=saved["VEHICLE_REGISTRATION"]["document_id"],
             status="REVOKED", reason="Synthetic test")
    listed = {d["document_type"]: d["display_status"] for d in web_call("list_documents", docs.alice)["documents"]}
    assert listed["PASSPORT"] == "UNDER_RENEWAL" and listed["VEHICLE_REGISTRATION"] == "INVALID"


def test_duplicate_uploads_are_prevented(docs):
    data = pdf_for("NATIONAL_ID")
    upload_and_save(docs, docs.alice, "NATIONAL_ID")
    # Same file again: refused before anything is uploaded.
    assert "already uploaded" in start_upload(docs, docs.alice, data)["message"]
    # A different file with the same document number: refused at save.
    slot = upload(docs, docs.alice, pdf_for("NATIONAL_ID", **{"Date of Issue": "01/01/2020"}))
    values = web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])["extracted"]
    out = web_call("save_uploaded_document", docs.alice, upload_id=slot["upload_id"], document_type="NATIONAL_ID",
                   document_number=values["document_number"], issue_date=values["issue_date"],
                   expiry_date=values["expiry_date"])
    assert out["error"] == "CONFLICT"
    # Another citizen cannot register the same document number either.
    bob_slot = upload(docs, docs.bob, pdf_for("NATIONAL_ID", **{"Full Name": "Bob Example"}))
    web_call("extract_upload", docs.bob, upload_id=bob_slot["upload_id"])
    out = web_call("save_uploaded_document", docs.bob, upload_id=bob_slot["upload_id"], document_type="NATIONAL_ID",
                   document_number="CID-20481234", issue_date="2024-12-12", expiry_date="2029-12-11")
    assert out["error"] == "CONFLICT"


def test_tampered_or_missing_files_are_rejected(docs):
    real = pdf_for("PASSPORT")
    slot = upload(docs, docs.alice, real, body=real + b"extra")
    assert web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])["error"] == "VALIDATION_ERROR"
    item = docs.records.get_item(Key={"pk": f"UPLOAD#{slot['upload_id']}", "sk": "META"})["Item"]
    assert item["status"] == "REJECTED"
    assert "Contents" not in docs.s3.list_objects_v2(Bucket="workshop-govease-docs", Prefix=slot["document_key"])

    fake_png = b"%PDF-1.4 pretending to be a png"
    slot = upload(docs, docs.alice, fake_png, name="photo.png", content_type="image/png")
    out = web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])
    assert out["error"] == "VALIDATION_ERROR" and "not a valid" in out["message"]

    slot = start_upload(docs, docs.alice, pdf_for("DRIVING_LICENSE"))
    assert web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])["error"] == "NOT_FOUND"


def test_extraction_failure_still_allows_manual_entry(docs, monkeypatch):
    monkeypatch.setattr(documents, "_textract", lambda: FakeTextract(fail_with="UnsupportedDocumentException"))
    slot = upload(docs, docs.alice, pdf_for("BUSINESS_LICENSE"))
    out = web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])
    assert out["warnings"] == ["EXTRACTION_FAILED"] and not any(out["extracted"].values())
    saved = web_call("save_uploaded_document", docs.alice, upload_id=slot["upload_id"], document_type="BUSINESS_LICENSE",
                     document_number="BL-1", issue_date="2026-01-01", expiry_date="2027-06-01")
    assert saved["display_status"] == "VALID"


def test_name_mismatch_is_flagged(docs):
    slot = upload(docs, docs.alice, pdf_for("PASSPORT", **{"Full Name": "Someone Different"}))
    out = web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])
    assert out["name_matches_profile"] is False and "NAME_MISMATCH" in out["warnings"]


def test_cancel_upload_deletes_the_file(docs):
    slot = upload(docs, docs.alice, pdf_for("PASSPORT"))
    assert web_call("cancel_upload", docs.alice, upload_id=slot["upload_id"])["status"] == "CANCELLED"
    assert "Contents" not in docs.s3.list_objects_v2(Bucket="workshop-govease-docs", Prefix=slot["document_key"])
    assert web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])["error"] == "INVALID_TRANSITION"


# ---- temporary links and access control ---------------------------------------------------------
def test_owner_gets_short_lived_view_and_download_links(docs):
    saved = upload_and_save(docs, docs.alice, "PASSPORT")
    links = web_call("get_document_url", docs.alice, document_id=saved["document_id"])
    for name, disposition in (("view_url", "inline"), ("download_url", "attachment")):
        url = urlparse(links[name])
        query = parse_qs(url.query)
        assert url.path.endswith(saved["s3_key"]) and query["X-Amz-Expires"] == ["300"]
        assert query["response-content-disposition"][0].startswith(disposition)
    staff_user(docs, "admin@example.com", "ADMIN")
    entries = web_call("query_audit_log", token_for(docs, "admin@example.com"), entity_type="DOCUMENT",
                       entity_id=saved["document_id"])["entries"]
    assert any(e["action"] == "FILE_ACCESS" and e["actor_role"] == "CITIZEN" for e in entries)


def test_other_citizens_cannot_touch_my_documents(docs):
    slot = upload(docs, docs.alice, pdf_for("PASSPORT"))
    assert web_call("extract_upload", docs.bob, upload_id=slot["upload_id"])["error"] == "FORBIDDEN"
    web_call("extract_upload", docs.alice, upload_id=slot["upload_id"])
    assert web_call("save_uploaded_document", docs.bob, upload_id=slot["upload_id"], document_type="PASSPORT",
                    document_number="X1", issue_date="2020-01-01", expiry_date="2030-01-01")["error"] == "FORBIDDEN"
    assert web_call("cancel_upload", docs.bob, upload_id=slot["upload_id"])["error"] == "FORBIDDEN"
    saved = upload_and_save(docs, docs.alice, "NATIONAL_ID")
    assert web_call("get_document_url", docs.bob, document_id=saved["document_id"])["error"] == "FORBIDDEN"
    assert web_call("extract_document", docs.bob, document_key=saved["s3_key"])["error"] == "FORBIDDEN"
    assert web_call("create_document_upload", docs.bob, file_name="x.pdf", content_type="application/pdf",
                    size_bytes=10, sha256="a" * 64, citizen_id=docs.alice_cid)["error"] == "FORBIDDEN"
    # Agent channel: a guest (unregistered actor) cannot read citizen uploads, a citizen can read their own.
    assert call("extract_document", "someone", document_key=saved["s3_key"])["error"] == "FORBIDDEN"
    alice_sub = web_call("get_my_profile", docs.alice)["actor_id"]
    assert call("extract_document", alice_sub, document_key=saved["s3_key"])["extracted"]["document_type"] == "NATIONAL_ID"
    assert call("extract_document", alice_sub, document_key="../citizens/x")["error"] == "VALIDATION_ERROR"
    # Staff may open citizen files.
    # Staff agents may open a citizen's files once a request of theirs is assigned to them.
    agent_sub = staff_user(docs, "agent@example.com", "STAFF_AGENT")
    agent = token_for(docs, "agent@example.com")
    assert web_call("get_document_url", agent, document_id=saved["document_id"])["error"] == "FORBIDDEN"
    staff_user(docs, "admin@example.com", "ADMIN")
    app = web_call("submit_application", docs.alice, service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id="x")
    web_call("assign_task", token_for(docs, "admin@example.com"), application_id=app["application_id"],
             assignee_id=agent_sub)
    assert "view_url" in web_call("get_document_url", agent, document_id=saved["document_id"])


def test_synthetic_samples_stay_readable(docs):
    docs.s3.put_object(Bucket="workshop-govease-docs", Key="samples/national-id.pdf", Body=pdf_for("NATIONAL_ID"))
    assert call("extract_document", "CIT-01", document_key="samples/national-id.pdf")["fields"]
    assert web_call("extract_document", docs.bob, document_key="samples/national-id.pdf")["extracted"]["document_number"]


# ---- configurable types -----------------------------------------------------------------------
def test_document_types_are_configurable(docs, monkeypatch):
    monkeypatch.setenv("DOCUMENT_TYPES_JSON", json.dumps([{"code": "RESIDENCE_PERMIT", "en": "Residence permit",
                                                           "ar": "تصريح الإقامة"}, {"code": "bad code"}]))
    config.reset()
    codes = [t["code"] for t in web_call("list_document_types", docs.alice)["document_types"]]
    assert codes[:5] == ["NATIONAL_ID", "PASSPORT", "DRIVING_LICENSE", "BUSINESS_LICENSE", "VEHICLE_REGISTRATION"]
    assert codes[-2:] == ["RESIDENCE_PERMIT", "OTHER"]
    saved = web_call("add_document", docs.alice, document_type="RESIDENCE_PERMIT", document_number="RP-1",
                     issue_date="2025-01-01", expiry_date="2028-01-01")
    assert saved["display_status"] == "VALID"
    monkeypatch.setenv("DOCUMENT_TYPES_JSON", "not json")
    config.reset()
    assert len(web_call("list_document_types", docs.alice)["document_types"]) == 6


def test_web_only_document_tools_are_not_published():
    spec = json.loads((Path(__file__).resolve().parents[1] / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"create_document_upload", "extract_upload", "save_uploaded_document", "cancel_upload",
                        "get_document_url"}
    assert {"extract_document", "get_my_documents", "get_document_status"} <= names


def test_expiry_status_uses_todays_date(docs):
    """A record stored as ACTIVE shows EXPIRED once its expiry date passes."""
    saved = web_call("add_document", docs.alice, document_type="OTHER", document_number="OLD-1",
                     issue_date="2020-01-01", expiry_date=date(TODAY.year, TODAY.month, TODAY.day).isoformat())
    docs.records.update_item(Key={"pk": f"DOCUMENT#{saved['document_id']}", "sk": "META"},
                             UpdateExpression="SET expiry_date = :e, #s = :s",
                             ExpressionAttributeNames={"#s": "status"},
                             ExpressionAttributeValues={":e": "2026-12-01", ":s": "ACTIVE"})
    listed = web_call("list_documents", docs.alice)["documents"]
    assert listed[0]["display_status"] == "EXPIRED"
