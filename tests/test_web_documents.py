"""My Documents in the Citizen Portal: one upload button, review before save, status cards,
temporary links, and the assistant's review in the same chat. Synthetic documents only."""
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, FakeAgent, in_process_backend, sign_up_verified
from govease_web import auth as A, flows

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from make_synthetic_documents import make_pdf, synthetic_documents  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / "web-ui" / "app.py")
SYNTHETIC = {d["document_type"]: d for d in synthetic_documents(FIXED_NOW.date())}


def pdf(code, name="Alice Example"):
    spec = SYNTHETIC[code]
    return make_pdf(spec["title"], [(k, name if k == "Full Name" else val) for k, val in spec["fields"]])


def _texts(elements):
    return [e.value for e in elements]


def signed_in_portal(web):
    form = sign_up_verified(web)
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(form["email"])
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="section_citizen").set_value("tab_documents").run()
    assert not at.exception
    return at


def upload_in_ui(at, file_name, data, mime="application/pdf"):
    at.file_uploader[0].set_value((file_name, data, mime)).run()
    assert not at.exception
    return at


# ---- flow logic (no widgets) ------------------------------------------------------------------
@pytest.mark.parametrize("name, data, error", [
    ("virus.exe", b"MZ...", "file_type_unsupported"),
    ("big.pdf", b"%PDF-" + b"0" * (5 * 1024 * 1024), "file_too_large"),
    ("empty.pdf", b"", "file_too_large"),
    ("photo.png", b"%PDF-1.4 not a png", "file_content_mismatch"),
])
def test_client_side_file_checks(name, data, error):
    assert flows.check_file(name, data) == (None, error)


def test_process_upload_reads_document_and_reviews_it_in_chat(web):
    state, cognito = {}, A.CognitoAuth(web.client_id, "us-west-2")
    backend, agent = in_process_backend(), FakeAgent()
    form = sign_up_verified(web)
    assert flows.sign_in(state, cognito, backend, form["email"], PASSWORD) == "ok"
    backend.call("complete_registration", A.access_token(state))
    state["history"] = [("assistant", "Hello"), ("user", "earlier question"), ("assistant", "earlier answer")]

    assert flows.process_upload(state, backend, agent, "my passport.pdf", pdf("PASSPORT"), "en") == {"ok": True}
    pending = state["pending_upload"]
    assert pending["extracted"] == SYNTHETIC["PASSPORT"]["expected"]
    # Same conversation: the earlier messages stay, the upload and the review are appended.
    assert state["history"][:3] == [("assistant", "Hello"), ("user", "earlier question"), ("assistant", "earlier answer")]
    assert state["history"][3] == ("user", "📎 I uploaded my passport.pdf.")
    assert state["history"][4][0] == "assistant"
    sent = agent.calls[-1]
    assert sent["document_key"] == pending["document_key"] and sent["actor_id"] == state["actor_id"]
    assert A.access_token(state) not in str(sent)

    # Uploading the same file again is refused as a duplicate once it is saved.
    values = pending["extracted"]
    backend.call("save_uploaded_document", A.access_token(state), upload_id=pending["upload_id"], **{
        k: values[k] for k in ("document_type", "document_number", "issue_date", "expiry_date")})
    again = flows.process_upload(state, backend, agent, "my passport.pdf", pdf("PASSPORT"), "en")
    assert again["result"]["error"] == "CONFLICT"


def test_agent_failure_does_not_block_the_upload(web):
    class Broken:
        def invoke(self, *args, **kwargs):
            raise RuntimeError("runtime unavailable")
    state, cognito, backend = {}, A.CognitoAuth(web.client_id, "us-west-2"), in_process_backend()
    form = sign_up_verified(web)
    flows.sign_in(state, cognito, backend, form["email"], PASSWORD)
    backend.call("complete_registration", A.access_token(state))
    assert flows.process_upload(state, backend, Broken(), "id.pdf", pdf("NATIONAL_ID"), "ar") == {"ok": True}
    assert "تعذر على المساعد" in state["history"][-1][1]


# ---- the page ---------------------------------------------------------------------------------
def test_one_upload_button_review_and_save(web):
    at = signed_in_portal(web)
    assert len(at.file_uploader) == 1
    assert at.file_uploader[0].allowed_type == [".pdf", ".jpg", ".jpeg", ".png"]
    assert "You have not added any documents yet. Upload one above." in _texts(at.info)

    upload_in_ui(at, "civil-id.pdf", pdf("NATIONAL_ID"))
    uid = at.session_state["pending_upload"]["upload_id"]
    # Extracted values are shown for checking and correction before anything is saved.
    assert at.selectbox(key=f"rv_type_{uid}").value == "NATIONAL_ID"
    assert at.text_input(key=f"rv_number_{uid}").value == "CID-20481234"
    assert at.text_input(key=f"rv_holder_{uid}").value == "Alice Example"
    assert at.text_input(key=f"rv_expiry_{uid}").value == SYNTHETIC["NATIONAL_ID"]["expected"]["expiry_date"]
    assert at.text_input(key=f"rv_authority_{uid}").value == "Synthetic Civil Registry Authority"
    assert not web.records.query(IndexName="gsi1", KeyConditionExpression="gsi1pk = :p AND begins_with(gsi1sk, :d)",
                                 ExpressionAttributeValues={":p": f"CITIZEN#{at.session_state['profile']['citizen']['citizen_id']}",
                                                            ":d": "DOCUMENT#"})["Items"]
    # The assistant's review is in the same chat history.
    assert at.session_state["history"][-2] == ("user", "📎 I uploaded civil-id.pdf.")
    assert web.agent.calls[-1]["document_key"].startswith("citizens/")

    at.text_input(key=f"rv_number_{uid}").input("CID-20481235")  # citizen corrects a digit
    at.button(key="rv_save").click().run()
    assert "Document saved." in _texts(at.success)
    cards = " ".join(m.value for m in at.markdown)
    assert "Civil ID" in cards and "Valid" in cards and "CID\\-20481235" in cards


def test_cards_show_status_and_open_temporary_links(web):
    at = signed_in_portal(web)
    for code in ("PASSPORT", "DRIVING_LICENSE"):
        upload_in_ui(at, f"{code.lower()}.pdf", pdf(code))
        at.button(key="rv_save").click().run()
    cards = " ".join(m.value for m in at.markdown)
    assert ":orange[● Expiring soon]" in cards and ":red[● Expired]" in cards
    assert "doc_links" not in at.session_state  # no links are issued until the citizen asks
    link_buttons = [b for b in at.button if b.key and b.key.startswith("link_")]
    link_buttons[0].click().run()
    links = at.get("link_button")
    assert len(links) == 2
    urls = [b.proto.url for b in links]
    assert all("X-Amz-Expires=300" in u for u in urls)
    assert any("attachment" in u for u in urls) and any("inline" in u for u in urls)
    assert "These links work for 5 minutes and only for you." in _texts(at.caption)


def test_unsupported_and_duplicate_uploads_show_errors(web):
    at = signed_in_portal(web)
    upload_in_ui(at, "photo.png", b"%PDF-1.4 not really a png", "image/png")
    assert "The file content does not match its type." in _texts(at.error)
    upload_in_ui(at, "passport.pdf", pdf("PASSPORT"))
    at.button(key="rv_save").click().run()
    upload_in_ui(at, "passport-copy.pdf", pdf("PASSPORT"))
    assert any("already uploaded this file" in e for e in _texts(at.error))


def test_discard_upload(web):
    at = signed_in_portal(web)
    upload_in_ui(at, "licence.pdf", pdf("BUSINESS_LICENSE"))
    key = at.session_state["pending_upload"]["document_key"]
    at.button(key="rv_discard").click().run()
    assert "The upload was discarded." in _texts(at.info)
    assert "pending_upload" not in at.session_state
    import boto3
    assert "Contents" not in boto3.client("s3", region_name="us-west-2").list_objects_v2(
        Bucket="workshop-govease-docs", Prefix=key)


def test_name_mismatch_warning_in_review(web):
    at = signed_in_portal(web)
    upload_in_ui(at, "passport.pdf", pdf("PASSPORT", name="Someone Else"))
    assert "The name on the document does not match your profile. Check it before saving." in _texts(at.warning)


def test_my_documents_in_arabic(web):
    at = signed_in_portal(web)
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    upload_in_ui(at, "passport.pdf", pdf("PASSPORT"))
    uid = at.session_state["pending_upload"]["upload_id"]
    assert at.text_input(key=f"rv_number_{uid}").label == "رقم الوثيقة"
    at.button(key="rv_save").click().run()
    cards = " ".join(m.value for m in at.markdown)
    assert "جواز السفر" in cards and "تنتهي قريبا" in cards
