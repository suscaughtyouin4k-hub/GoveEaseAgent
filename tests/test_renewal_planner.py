"""Document Renewal Planner: days remaining, classification, configurable thresholds,
fees and eligibility from the services table (labelled as demonstration data), Renew Now,
the calendar and list views, and the assistant integration."""
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, call, sign_up_verified, staff_user, token_for, web_call
from govease_core import config

TODAY = FIXED_NOW.date()
APP = str(Path(__file__).resolve().parents[1] / "web-ui" / "app.py")


def in_days(n):
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def citizen(cognito):
    form = sign_up_verified(cognito)
    token = token_for(cognito, form["email"])
    cognito.token = token
    cognito.cid = web_call("complete_registration", token)["citizen"]["citizen_id"]
    return cognito


def add(env, doc_type, number, expiry_days, issue="2020-01-01"):
    out = web_call("add_document", env.token, document_type=doc_type, document_number=number,
                   issue_date=issue, expiry_date=in_days(expiry_days))
    assert "error" not in out, out
    return out


def plan(env, **args):
    out = web_call("get_renewal_plan", env.token, **args)
    assert "error" not in out, out
    return out


def entries(result):
    return {e["masked_number"][-2:]: e for e in result["documents"]}


# ---- classification ---------------------------------------------------------------------------
def test_days_remaining_and_classification_boundaries(citizen):
    add(citizen, "OTHER", "DOC-91", 91)
    add(citizen, "OTHER", "DOC-90", 90)
    add(citizen, "OTHER", "DOC-00", 0)
    add(citizen, "OTHER", "DOC-M1", -1)
    by = entries(plan(citizen))
    assert (by["91"]["days_remaining"], by["91"]["status"]) == (91, "VALID")
    assert (by["90"]["days_remaining"], by["90"]["status"]) == (90, "EXPIRING_SOON")
    assert (by["00"]["days_remaining"], by["00"]["status"]) == (0, "EXPIRING_SOON")
    assert (by["M1"]["days_remaining"], by["M1"]["status"]) == (-1, "EXPIRED")
    assert plan(citizen)["counts"] == {"VALID": 1, "EXPIRING_SOON": 2, "EXPIRED": 1, "UNDER_RENEWAL": 0, "INVALID": 0}
    # The same classification is used on My Documents.
    statuses = {d["document_number"]: d["display_status"] for d in web_call("list_documents", citizen.token)["documents"]}
    assert statuses == {"DOC-91": "VALID", "DOC-90": "EXPIRING_SOON", "DOC-00": "EXPIRING_SOON", "DOC-M1": "EXPIRED"}


def test_under_renewal_and_invalid(citizen):
    renewing = add(citizen, "NATIONAL_ID", "CID-111111", 20)
    revoked = add(citizen, "OTHER", "OTH-222222", 400)
    web_call("start_renewal", citizen.token, document_id=renewing["document_id"])
    staff_user(citizen, "admin@example.com", "ADMIN")
    web_call("update_document_status", token_for(citizen, "admin@example.com"), document_id=revoked["document_id"],
             status="REVOKED", reason="Synthetic test")
    by = {e["document_id"]: e for e in plan(citizen)["documents"]}
    assert by[renewing["document_id"]]["status"] == "UNDER_RENEWAL"
    assert by[renewing["document_id"]]["eligibility_reason"] == "RENEWAL_IN_PROGRESS"
    assert by[revoked["document_id"]]["status"] == "INVALID"
    assert by[revoked["document_id"]]["eligible"] is False


def test_thresholds_are_configurable(citizen, monkeypatch):
    add(citizen, "OTHER", "DOC-31", 31)
    add(citizen, "OTHER", "DOC-50", 50)
    monkeypatch.setenv("EXPIRING_SOON_DAYS", "30")
    result = plan(citizen)
    assert result["expiring_soon_days"] == 30 and entries(result)["31"]["status"] == "VALID"
    monkeypatch.delenv("EXPIRING_SOON_DAYS")
    citizen.ssm.put_parameter(Name="/app/workshop/govease/renewal-settings", Type="String",
                              Value=json.dumps({"expiring_soon_days": 60, "reminder_days": [45, 15]}))
    config.reset()
    result = plan(citizen)
    assert result["expiring_soon_days"] == 60 and result["reminder_days"] == [45, 15]
    assert entries(result)["50"]["status"] == "EXPIRING_SOON"
    assert entries(result)["50"]["reminder_threshold_days"] is None
    assert entries(result)["50"]["next_reminder_date"] == in_days(5)  # 45 days before expiry
    assert entries(result)["31"]["reminder_threshold_days"] == 45


def test_default_reminders(citizen):
    add(citizen, "OTHER", "DOC-50", 50)
    entry = entries(plan(citizen))["50"]
    assert plan(citizen)["reminder_days"] == [90, 60, 30, 7, 1]
    assert entry["reminder_threshold_days"] == 60 and entry["next_reminder_date"] == in_days(20)


# ---- fees, requirements, processing time and eligibility from the services table ----------------
def test_fees_and_processing_time_come_from_the_services_table(citizen):
    citizen.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET required_documents = :r",
        ExpressionAttributeValues={":r": ["Current civil ID", "Passport photo"]})
    add(citizen, "NATIONAL_ID", "CID-123456", 30)
    add(citizen, "BUSINESS_LICENSE", "BL-654321", 10)
    add(citizen, "PASSPORT", "SP-777777", 15)
    by = entries(plan(citizen))
    civil = by["56"]["renewal"]
    assert civil == {"service_id": "SVC-ID-RENEW", "service_name": "National ID Renewal", "fee": 100,
                     "currency": None, "processing_days": 5,
                     "required_documents": ["Current civil ID", "Passport photo"], "renewal_window_days": None,
                     "source": "services_table", "demonstration": True}
    assert by["21"]["renewal"]["fee"] == 500 and by["21"]["renewal"]["currency"] == "AED"
    # No passport renewal service: nothing is made up.
    assert by["77"]["renewal"] is None and by["77"]["eligible"] is False
    assert by["77"]["eligibility_reason"] == "NO_RENEWAL_SERVICE"
    result = plan(citizen)
    assert result["upcoming"]["costs"] == [{"currency": "AED", "total": 500},
                                           {"currency": "CURRENCY_NOT_CONFIGURED", "total": 100}]
    assert result["upcoming"]["fee_not_configured"] == 1
    assert result["demonstration_data"] is True and "demonstration values" in result["notice"]


def test_demonstration_label_can_be_turned_off(citizen, monkeypatch):
    add(citizen, "NATIONAL_ID", "CID-123456", 30)
    monkeypatch.setenv("SERVICE_DATA_IS_DEMO", "false")
    result = plan(citizen)
    assert result["demonstration_data"] is False and "demonstration" not in result["notice"]
    monkeypatch.delenv("SERVICE_DATA_IS_DEMO")
    citizen.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET data_source = :s",
        ExpressionAttributeValues={":s": "OFFICIAL"})
    assert plan(citizen)["documents"][0]["renewal"]["demonstration"] is False


def test_planner_default_eligibility_is_labelled_and_enforced(citizen):
    valid = add(citizen, "NATIONAL_ID", "CID-999999", 400)
    entry = plan(citizen)["documents"][0]
    assert entry["eligible"] is False and entry["eligibility_basis"] == "PLANNER_DEFAULT"
    assert "not an official eligibility rule" in entry["eligibility_note"]
    out = web_call("start_renewal", citizen.token, document_id=valid["document_id"])
    assert out["error"] == "INVALID_TRANSITION" and "not eligible" in out["message"]


def test_service_renewal_window_is_the_rule_when_configured(citizen):
    services = citizen.ddb.Table("workshop-govease-services")
    services.update_item(Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET renewal_window_days = :w",
                         ExpressionAttributeValues={":w": Decimal(180)})
    early = add(citizen, "NATIONAL_ID", "CID-150150", 150)
    entry = plan(citizen)["documents"][0]
    assert entry["status"] == "VALID" and entry["eligible"] is True and entry["eligibility_basis"] == "SERVICE_RULE"
    assert "renewal_id" in web_call("start_renewal", citizen.token, document_id=early["document_id"])
    services.update_item(Key={"service_id": "SVC-LICENSE-RENEW"}, UpdateExpression="SET renewal_window_days = :w",
                         ExpressionAttributeValues={":w": Decimal(30)})
    late = add(citizen, "BUSINESS_LICENSE", "BL-606060", 60)
    entry = next(e for e in plan(citizen)["documents"] if e["document_id"] == late["document_id"])
    assert entry["status"] == "EXPIRING_SOON" and entry["eligible"] is False
    assert entry["eligibility_reason"] == "OUTSIDE_SERVICE_WINDOW"
    assert web_call("start_renewal", citizen.token, document_id=late["document_id"])["error"] == "INVALID_TRANSITION"


def test_document_numbers_are_masked(citizen):
    add(citizen, "NATIONAL_ID", "CID-20481234", 30)
    result = plan(citizen)
    assert result["documents"][0]["masked_number"] == "••••••••1234"
    assert "CID-20481234" not in json.dumps(result)


def test_replaced_documents_are_left_out(citizen):
    doc = add(citizen, "NATIONAL_ID", "CID-424242", 10)
    citizen.records.update_item(Key={"pk": f"DOCUMENT#{doc['document_id']}", "sk": "META"},
                                UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
                                ExpressionAttributeValues={":s": "REPLACED"})
    assert plan(citizen)["documents"] == []


def test_plan_access_control_and_agent_channel(citizen):
    add(citizen, "NATIONAL_ID", "CID-123456", 30)
    sign_up_verified(citizen, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob")
    bob = token_for(citizen, "bob@example.com")
    web_call("complete_registration", bob)
    assert web_call("get_renewal_plan", bob, citizen_id=citizen.cid)["error"] == "FORBIDDEN"
    assert web_call("get_renewal_plan", bob)["documents"] == []
    # The agent gets the same plan through the Gateway path.
    sub = web_call("get_my_profile", citizen.token)["actor_id"]
    agent_view = call("get_renewal_plan", sub, within_days=60)
    assert agent_view["upcoming"]["within_days"] == 60 and len(agent_view["documents"]) == 1
    assert call("get_renewal_plan", "unregistered")["error"] == "FORBIDDEN"


def test_planner_tool_is_published_to_the_agent():
    spec = json.loads((Path(__file__).resolve().parents[1] / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    tool = next(t for t in spec if t["name"] == "get_renewal_plan")
    assert tool["inputSchema"]["required"] == [] and "within_days" in tool["inputSchema"]["properties"]
    from prompts import system_prompt
    prompt = system_prompt("citizen", "en", "today")
    assert "get_renewal_plan" in prompt and "Never estimate" in prompt


# ---- the planner page ---------------------------------------------------------------------------
def _planner(web):
    form = sign_up_verified(web)
    token = token_for(web, form["email"])
    web_call("complete_registration", token)
    for doc_type, number, days in (("NATIONAL_ID", "CID-30303030", 30), ("BUSINESS_LICENSE", "BL-20202020", -20),
                                   ("PASSPORT", "SP-40040040", 400)):
        web_call("add_document", token, document_type=doc_type, document_number=number, issue_date="2020-01-01",
                 expiry_date=in_days(days))
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(form["email"])
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    at.sidebar.radio(key="section_citizen").set_value("tab_planner").run()
    assert not at.exception
    return at


def _text(at):
    return " ".join(m.value for m in at.markdown)


def test_planner_list_view(web):
    at = _planner(web)
    assert any("demonstration values" in w.value for w in at.warning)
    page = _text(at)
    assert "••••••••3030" in page and "CID-30303030" not in page
    assert "Expiring soon" in page and "Expired 20 days ago" in page and "400 days left" in page
    assert "AED 500 — demonstration value" in page and "about 10 days" in page
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Expiring soon"] == "1" and metrics["Expired"] == "1"
    assert metrics["Renewals due in 90 days"] == "AED 500 + 100 (currency not configured)"
    renew = [b.key for b in at.button if b.key and b.key.startswith("renew_now_")]
    assert len(renew) == 2  # the valid passport (and its missing service) has no button
    assert any("not an official eligibility rule" in c.value for c in at.caption)


def test_renew_now_opens_the_renewal_request(web):
    at = _planner(web)
    first = next(b for b in at.button if b.key and b.key.startswith("renew_now_"))
    document_id = first.key.removeprefix("renew_now_")
    first.click().run()
    assert at.sidebar.radio(key="section_citizen").value == "tab_renewal_request"
    assert at.selectbox(key="rr_document").value == document_id
    assert "Renewal request" in [s.value for s in at.subheader]


def test_planner_calendar_view(web):
    at = _planner(web)
    at.radio(key="planner_view").set_value("calendar").run()
    page = _text(at)
    expiry = TODAY + timedelta(days=30)
    assert "| Sun | Mon | Tue | Wed | Thu | Fri | Sat |" in page
    assert f"**{expiry.day}** 🟠" in page
    assert f"#### {expiry.strftime('%B %Y')}" in page  # month heading, e.g. January 2027
    assert "Expired 20 days ago" in page  # the list under each month


def test_assistant_answers_planner_questions_in_the_same_chat(web):
    at = _planner(web)
    at.button(key="ask_costs").click().run()
    assert web.agent.calls[-1]["prompt"] == "How much will my upcoming document renewals cost, and how long will they take?"
    history = at.session_state["history"]
    assert history[-2] == ("user", web.agent.calls[-1]["prompt"])
    assert history[-1][1].startswith("echo:")
    assert "This answer is also in your Assistant conversation." in [c.value for c in at.caption]


def test_planner_in_arabic(web):
    at = _planner(web)
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    assert "مخطط التجديد" in [s.value for s in at.subheader]
    page = _text(at)
    assert "قيمة توضيحية" in page and "تنتهي قريبا" in page
    at.radio(key="planner_view").set_value("calendar").run()
    assert "الأحد" in _text(at)
