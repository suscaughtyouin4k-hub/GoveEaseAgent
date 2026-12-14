"""Notifications and reminders: event notifications in English and Arabic, expiry reminders at the
configured intervals without duplicates, email/SMS delivery with in-app fallback, delivery records,
preferences, the notification centre and the scheduled jobs."""
import json
from datetime import timedelta
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

import handler as lambda_handler
from conftest import FIXED_NOW, PASSWORD, REGION, call, issue_document, sign_up_verified, staff_user, token_for, \
    web_as, web_call
from govease_core import common
from govease_core.service import GovEase

ROOT = Path(__file__).resolve().parents[1]
SENDER = "noreply@govease.example"


def notes(actor="alice-sub", **kw):
    return web_as(actor, "list_notifications", limit=100, **kw)["notifications"]


def stored(notification_id):
    return boto3.resource("dynamodb").Table("workshop-govease-records").get_item(
        Key={"pk": f"NOTIFICATION#{notification_id}", "sk": "META"})["Item"]


def add(actor, dtype, number, days):
    return call("add_document", actor, document_type=dtype, document_number=number, issue_date="2020-01-01",
                expiry_date=(FIXED_NOW.date() + timedelta(days=days)).isoformat())


def run(job):
    return lambda_handler.handler({"source": "govease.scheduler", "job": job}, None)


@pytest.fixture
def clock(monkeypatch):
    state = {"now": FIXED_NOW}
    monkeypatch.setattr(common, "utcnow", lambda: state["now"])
    return lambda days: state.__setitem__("now", state["now"] + timedelta(days=days))


@pytest.fixture
def channels(monkeypatch):
    """SES and SNS configured (moto), with every sent text captured."""
    boto3.client("ses", region_name=REGION).verify_email_identity(EmailAddress=SENDER)
    monkeypatch.setenv("NOTIFICATION_SETTINGS_JSON", json.dumps({"email_from": SENDER, "sms_enabled": True}))
    sent = []
    original = GovEase._send

    def capture(channel, settings, profile, subject, text):
        sent.append({"channel": channel, "to": profile["email"] if channel == "EMAIL" else profile["phone"],
                     "subject": subject, "text": text})
        return original(channel, settings, profile, subject, text)
    monkeypatch.setattr(GovEase, "_send", staticmethod(capture))
    return sent


# ---- events -----------------------------------------------------------------------------------------
def test_citizens_and_staff_are_notified_of_each_step(people):
    doc = add("alice-sub", "NATIONAL_ID", "784-1990-1", 8)["document_id"]
    aid = call("submit_renewal", "alice-sub", document_id=doc)["application_id"]
    web_as("admin-sub", "assign_task", application_id=aid, assignee_id="staff-sub")
    web_as("admin-sub", "assign_task", application_id=aid, assignee_id="staff2-sub", reason="Rebalancing work")
    for decision in ("START_REVIEW", "APPROVE"):
        web_as("staff2-sub", "decide_application", application_id=aid, decision=decision)
    started = web_as("alice-sub", "start_payment", application_id=aid)
    web_as("alice-sub", "complete_simulated_payment", payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    issue_document(lambda tool, **a: web_as("staff2-sub", tool, **a), aid, people.alice, "CID-NEW-1")
    other = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
                 citizen_id=people.alice)["application_id"]
    web_as("admin-sub", "assign_task", application_id=other, assignee_id="staff-sub")
    web_as("staff-sub", "decide_application", application_id=other, decision="START_REVIEW")
    web_as("staff-sub", "decide_application", application_id=other, decision="REQUEST_CORRECTION",
           reason="Please add the tenancy contract")
    events = [n.get("event") for n in notes()]
    for event in ("SUBMITTED", "UNDER_REVIEW", "APPROVED_PAYMENT_DUE", "PAYMENT_CONFIRMED", "COMPLETED", "CORRECTION"):
        assert event in events, event
    due = next(n for n in notes() if n.get("event") == "APPROVED_PAYMENT_DUE")
    assert "Payment of 100 is now due" in due["message"] and aid in due["message_ar"] and "الرسوم" in due["message_ar"]
    correction = next(n for n in notes() if n.get("event") == "CORRECTION")
    assert "tenancy contract" in correction["message_ar"]
    assert {n.get("event") for n in notes("staff-sub")} >= {"TASK_ASSIGNED", "TASK_REASSIGNED"}
    assert "TASK_ASSIGNED" in {n.get("event") for n in notes("staff2-sub")}
    assert all(n["deliveries"]["IN_APP"]["status"] == "DELIVERED" for n in notes())
    rejected = call("submit_application", "bob-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
                    citizen_id=people.bob)["application_id"]
    web_as("admin-sub", "assign_task", application_id=rejected, assignee_id="staff-sub")
    web_as("staff-sub", "decide_application", application_id=rejected, decision="START_REVIEW")
    web_as("staff-sub", "decide_application", application_id=rejected, decision="REJECT", reason="Not eligible here")
    assert "REJECTED" in {n.get("event") for n in notes("bob-sub")}


# ---- reminders ---------------------------------------------------------------------------------------
def test_reminders_at_the_configured_intervals_once_each(people, clock):
    docs = {days: add("alice-sub", "OTHER", f"DOC-{days:03d}", days)["document_id"] for days in (90, 60, 30, 7, 1, 45, 200)}
    add("alice-sub", "PASSPORT", "SP-EXPIRED", -3)
    out = run("expiry_reminders")["result"]
    assert out["thresholds"] == [90, 60, 30, 7, 1] and out["sent"] == 6
    reminders = {n["related_id"]: n for n in notes() if n.get("event") == "EXPIRY_REMINDER"}
    assert set(reminders) == {docs[d] for d in (90, 60, 30, 7, 1, 45)}
    assert reminders[docs[45]]["params"]["interval"] == "60"  # nearest interval reached
    one = reminders[docs[1]]
    assert one["message"].startswith("Your Other ") and "DOC-001" not in one["message"] and "in 1 day(s)" in one["message"]
    assert "خلال 1 يوم" in one["message_ar"]
    # Running again (or twice the same day) sends nothing new.
    again = run("expiry_reminders")["result"]
    assert again["sent"] == 0 and again["already_sent"] == 6
    clock(15)  # 45 -> 30 days, 7 and 1 expired, 30 -> 15: nothing new except the 45-day document
    later = run("expiry_reminders")["result"]
    assert later["sent"] == 1
    assert len([n for n in notes() if n.get("event") == "EXPIRY_REMINDER"]) == 7


def test_reminders_respect_preferences_status_renewals_and_configuration(people, monkeypatch):
    renewing = add("alice-sub", "NATIONAL_ID", "784-1990-1", 30)["document_id"]
    call("submit_renewal", "alice-sub", document_id=renewing)  # already being renewed: no reminder
    add("bob-sub", "OTHER", "BOB-1", 30)
    web_as("bob-sub", "update_notification_preferences", expiry_reminders=False)
    out = run("expiry_reminders")["result"]
    assert (out["sent"], out["skipped_opted_out"], out["skipped_document"]) == (0, 1, 1)
    monkeypatch.setenv("RENEWAL_REMINDER_DAYS", "45")
    add("alice-sub", "OTHER", "ALI-2", 40)
    assert run("expiry_reminders")["result"]["thresholds"] == [45]


# ---- delivery ------------------------------------------------------------------------------------------
def test_in_app_is_the_fallback_without_external_channels(people):
    call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=people.alice)
    out = run("dispatch_notifications")["result"]
    assert out["processed"] >= 1 and out["SENT"] == 0
    note = notes()[0]
    assert note["deliveries"]["EMAIL"] == {"status": "SKIPPED", "reason": "NOT_CONFIGURED", "at": note["dispatched_at"]}
    assert note["deliveries"]["SMS"]["reason"] == "NOT_CONFIGURED" and "gsi3pk" not in stored(note["notification_id"])
    assert run("dispatch_notifications")["result"]["processed"] == 0  # nothing left to deliver


def test_email_and_sms_follow_preferences_language_and_contain_no_personal_details(people, channels):
    doc = add("alice-sub", "PASSPORT", "SP-9876543", 7)["document_id"]
    run("expiry_reminders")
    run("dispatch_notifications")
    reminder = next(n for n in notes() if n.get("event") == "EXPIRY_REMINDER")
    assert reminder["deliveries"]["EMAIL"]["status"] == "SENT" and reminder["deliveries"]["EMAIL"]["provider_message_id"]
    assert reminder["deliveries"]["SMS"] == {"status": "SKIPPED", "reason": "OPTED_OUT",
                                             "at": reminder["deliveries"]["SMS"]["at"]}
    email = next(s for s in channels if s["channel"] == "EMAIL")
    assert email["to"] == "alice@example.com" and email["text"] == \
        "One of your documents expires in 7 day(s). Sign in to GovEase to renew it."
    # Arabic, SMS on, and an application update.
    web_as("alice-sub", "update_notification_preferences", sms=True, preferred_language="ar")
    aid = call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={},
               citizen_id=people.alice)["application_id"]
    channels.clear()
    run("dispatch_notifications")
    assert {s["channel"] for s in channels} == {"EMAIL", "SMS"}
    assert all(s["text"] == "تم تقديم طلبك في GovEase." for s in channels) and channels[0]["subject"] == "إشعار من GovEase"
    sms = next(s for s in channels if s["channel"] == "SMS")
    assert sms["to"] == "+971501234567"
    for text in (s["text"] + s["subject"] for s in channels):
        for secret in ("SP-9876543", "Alice", aid, doc, people.alice, "784"):
            assert secret not in text
    submitted = next(n for n in notes() if n["related_id"] == aid)
    delivery = web_as("alice-sub", "get_notification_delivery", notification_id=submitted["notification_id"])
    assert delivery["deliveries"]["SMS"]["status"] == "SENT" and delivery["dispatched_at"]


def test_failed_deliveries_are_retried_then_recorded(people, channels, monkeypatch):
    def fail(*args):
        raise ClientError({"Error": {"Code": "Throttling", "Message": "slow down"}}, "SendEmail")
    monkeypatch.setattr(GovEase, "_send", staticmethod(fail))
    call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=people.alice)
    for attempt in (1, 2, 3):
        out = run("dispatch_notifications")["result"]
        note = notes()[0]
        assert note["deliveries"]["EMAIL"]["attempts"] == attempt and note["deliveries"]["EMAIL"]["error"] == "Throttling"
        assert out["RETRY"] == (1 if attempt < 3 else 0)
    assert note["deliveries"]["EMAIL"]["final"] is True and note["dispatched_at"]
    assert note["status"] == "UNREAD"  # still in the notification centre


# ---- notification centre and preferences ----------------------------------------------------------------
def test_notification_centre_read_and_unread(people):
    for _ in range(2):
        call("submit_application", "alice-sub", service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=people.alice)
    assert web_as("alice-sub", "unread_notification_count")["unread"] == 2
    first = notes(unread_only=True)[0]
    assert web_as("bob-sub", "mark_notification_read", notification_id=first["notification_id"])["error"] == "FORBIDDEN"
    assert web_as("bob-sub", "get_notification_delivery", notification_id=first["notification_id"])["error"] == "FORBIDDEN"
    web_as("alice-sub", "mark_notification_read", notification_id=first["notification_id"])
    assert stored(first["notification_id"])["read_at"]
    assert web_as("alice-sub", "unread_notification_count")["unread"] == 1
    assert web_as("alice-sub", "mark_all_notifications_read")["marked_read"] == 1
    assert notes(unread_only=True) == [] and len(notes()) == 2


def test_preferences_for_citizens_and_staff(people):
    prefs = web_as("alice-sub", "get_notification_preferences")
    assert prefs["preferences"] == {"email": True, "sms": False, "expiry_reminders": True}
    assert prefs["channels_available"] == {"EMAIL": False, "SMS": False} and prefs["reminder_days"] == [90, 60, 30, 7, 1]
    out = web_as("alice-sub", "update_notification_preferences", email=False, preferred_language="ar")
    assert out["preferences"]["email"] is False and out["preferred_language"] == "ar"
    assert web_as("alice-sub", "update_notification_preferences", preferred_language="fr")["error"] == "VALIDATION_ERROR"
    assert web_as("staff-sub", "update_notification_preferences", email=False)["preferences"]["email"] is False


# ---- jobs ----------------------------------------------------------------------------------------------------
def test_jobs_run_from_the_scheduler_and_by_administrators(people):
    assert run("expiry_reminders")["job"] == "expiry_reminders"
    assert lambda_handler.handler({"source": "govease.scheduler", "job": "drop_tables"}, None)["error"] == "NOT_FOUND"
    assert web_as("alice-sub", "run_notification_job", job="expiry_reminders")["error"] == "FORBIDDEN"
    assert call("run_notification_job", "admin-sub", job="expiry_reminders")["error"] == "FORBIDDEN"  # AI agent
    assert web_as("admin-sub", "run_notification_job", job="dispatch_notifications")["job"] == "dispatch_notifications"
    overview = web_as("admin-sub", "notification_overview")
    assert overview["channels"] == {"EMAIL": False, "SMS": False} and overview["jobs"]["expiry_reminders"]["last_run_at"]
    assert web_as("staff-sub", "notification_overview")["error"] == "FORBIDDEN"
    script = (ROOT / "scripts" / "configure_notifications.sh").read_text(encoding="utf-8")
    assert "cron(0 5 * * ? *)" in script and "rate(5 minutes)" in script and "ses:FromAddress" in script


# ---- portals -----------------------------------------------------------------------------------------------------
def _sign_in(script, email):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def test_notification_centre_in_both_portals(web):
    form = sign_up_verified(web)
    token = token_for(web, form["email"])
    cid = web_call("complete_registration", token)["citizen"]["citizen_id"]
    web_call("submit_application", token, service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=cid)
    at = _sign_in("app.py", form["email"])
    at.sidebar.radio(key="section_citizen").set_value("tab_notifications").run()
    assert "1 unread" in [c.value for c in at.caption]
    assert any("was submitted" in m.value for m in at.markdown)
    at.button(key="nc_all").click().run()
    assert "No notifications." in [i.value for i in at.info]
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    at.radio(key="nc_view").set_value("ALL").run()
    assert any("تم تقديم الطلب" in m.value for m in at.markdown)
    staff_user(web, "ada@example.com", "ADMIN", name="Ada Admin")
    admin = _sign_in("admin_app.py", "ada@example.com")
    admin.sidebar.radio(key="admin_section").set_value("adm_notifications").run()
    assert not admin.exception and not admin.error
    admin.button(key="nd_run_expiry_reminders").click().run()
    assert "Expiry reminders ran." in [s.value for s in admin.success]
