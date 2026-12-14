"""Renewal payment module: payment only after approval, fee from the approved application, simulated
test gateway with verified results, no card data, one successful payment per application, receipts,
administrator views and dashboard integration."""
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, PASSWORD, call, sign_up_verified, staff_user, token_for, web_call
from govease_core import config, payments_sim

ROOT = Path(__file__).resolve().parents[1]
CITIZEN_APP = str(ROOT / "web-ui" / "app.py")
PORTAL = str(ROOT / "web-ui" / "admin_app.py")
CIVIL = "Civil Registry"


def _setup(env):
    env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String", Value=json.dumps([CIVIL]))
    config.reset()
    env.ddb.Table("workshop-govease-services").update_item(
        Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d, currency = :c, fee = :f",
        ExpressionAttributeValues={":d": CIVIL, ":c": "AED", ":f": Decimal("150")})
    staff_user(env, "admin@example.com", "ADMIN", name="Ada Admin")
    env.civil_sub = staff_user(env, "civil@example.com", "STAFF_AGENT", department=CIVIL, name="Cara Civil")
    env.admin, env.civil = token_for(env, "admin@example.com"), token_for(env, "civil@example.com")
    form = sign_up_verified(env)
    env.citizen_email = form["email"]
    env.alice = token_for(env, form["email"])
    env.cid = web_call("complete_registration", env.alice)["citizen"]["citizen_id"]
    env.doc = web_call("add_document", env.alice, document_type="NATIONAL_ID", document_number="CID-1234567",
                       issue_date="2021-01-01", expiry_date=(FIXED_NOW.date() + timedelta(days=20)).isoformat())
    env.aid = web_call("submit_application", env.alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=env.cid,
                       document_id=env.doc["document_id"], confirmed=True)["application_id"]
    return env


def approve(env, aid):
    web_call("assign_task", env.admin, application_id=aid, assignee_id=env.civil_sub)
    for decision in ("START_REVIEW", "APPROVE"):
        assert "error" not in web_call("decide_application", env.civil, application_id=aid, decision=decision)


def pay(env, outcome="TEST_APPROVED", aid=None, token=None):
    started = web_call("start_payment", token or env.alice, application_id=aid or env.aid)
    assert "error" not in started, started
    return started, web_call("complete_simulated_payment", token or env.alice, payment_id=started["payment_id"],
                             test_outcome=outcome)


def app_of(env, aid=None):
    return env.ddb.Table("workshop-govease-applications").get_item(Key={"application_id": aid or env.aid})["Item"]


@pytest.fixture
def money(cognito):
    return _setup(cognito)


# ---- rules ------------------------------------------------------------------------------------
def test_payment_only_after_approval(money):
    assert web_call("start_payment", money.alice, application_id=money.aid)["error"] == "INVALID_TRANSITION"
    assert web_call("record_payment", money.alice, application_id=money.aid)["error"] == "INVALID_TRANSITION"
    assert app_of(money)["payment_status"] == "NOT_DUE"
    approve(money, money.aid)
    assert app_of(money)["payment_status"] == "PENDING"
    assert "payment_id" in web_call("start_payment", money.alice, application_id=money.aid)


def test_fee_comes_from_the_approved_application(money):
    approve(money, money.aid)
    # The service fee changes after approval; the application keeps the approved fee.
    web_call("update_service", money.admin, service_id="SVC-ID-RENEW", fee=999)
    started = web_call("start_payment", money.alice, application_id=money.aid)
    assert started["amount"] == 150 and started["currency"] == "AED"
    out = web_call("record_payment", money.alice, application_id=money.aid, amount=1, method="CARD")
    assert out["error"] == "VALIDATION_ERROR" and "taken from the approved application" in out["message"]
    # Citizens cannot mark a payment as paid themselves.
    assert web_call("record_payment", money.alice, application_id=money.aid, status="PAID")["error"] == "FORBIDDEN"


def test_payment_record_fields_and_no_card_data(money):
    approve(money, money.aid)
    started, result = pay(money)
    assert set(payments_sim.TEST_OUTCOMES) == set(started["test_outcomes"])
    stored = money.records.get_item(Key={"pk": f"PAYMENT#{started['payment_id']}", "sk": "META"})["Item"]
    for field in ("payment_id", "application_id", "citizen_id", "amount", "currency", "transaction_reference",
                  "status", "paid_at"):
        assert stored.get(field), field
    assert result["payment_date"] == "2026-12-12" and result["transaction_reference"].startswith("SIM-TXN-")
    assert stored["gateway"] == payments_sim.GATEWAY_NAME and stored["test_mode"] is True
    text = json.dumps({k: str(v) for k, v in stored.items()}).lower()
    for word in ("card_number", "cvv", "pan", "expiry_month", "cardholder", "secret"):
        assert word not in text
    # The signing secret lived only in its own server-side item and is removed after use.
    assert "Item" not in money.records.get_item(Key={"pk": f"PAYMENT_SECRET#{started['payment_id']}", "sk": "META"})


def test_successful_verified_payment_marks_the_application_paid(money):
    approve(money, money.aid)
    _, result = pay(money)
    assert result["status"] == "PAID" and result["verified"] is True and result["receipt_number"].startswith("RCPT-")
    app = app_of(money)
    assert app["payment_status"] == "PAID" and app["payment_id"] == result["payment_id"] and app["status"] == "APPROVED"
    queue = web_call("list_request_queue", money.admin, queue="PAID")["applications"]
    assert [a["application_id"] for a in queue] == [money.aid]
    messages = [n["message"] for n in web_call("list_notifications", money.alice)["notifications"]]
    assert any("succeeded (simulated test payment)" in m for m in messages)
    audit = web_call("query_audit_log", money.admin, entity_type="PAYMENT", entity_id=result["payment_id"])["entries"]
    assert any(e["action"] == "PAYMENT_RESULT" and e["changes"]["verified"] is True for e in audit)


def test_failed_payment_can_be_retried(money):
    approve(money, money.aid)
    _, failed = pay(money, "TEST_DECLINED")
    assert failed["status"] == "FAILED" and "Declined" in failed["failure_reason"]
    assert app_of(money)["payment_status"] == "FAILED"
    assert money.aid in [a["application_id"] for a in
                         web_call("list_request_queue", money.admin, queue="AWAITING_PAYMENT")["applications"]]
    _, ok = pay(money)
    assert ok["status"] == "PAID" and ok["payment_id"] != failed["payment_id"]


def test_duplicate_successful_payments_are_prevented(money):
    approve(money, money.aid)
    counter = web_call("record_payment", money.admin, application_id=money.aid, method="CASH")  # counter, PENDING
    pay(money)
    assert web_call("start_payment", money.alice, application_id=money.aid)["error"] == "CONFLICT"
    assert web_call("record_payment", money.admin, application_id=money.aid, method="CASH",
                    status="PAID")["error"] == "CONFLICT"
    assert web_call("update_payment_status", money.admin, payment_id=counter["payment_id"],
                    status="PAID")["error"] == "CONFLICT"
    assert len(web_call("list_payments", money.admin, status="PAID")["payments"]) == 1


def test_unverified_results_are_not_accepted(money, monkeypatch):
    approve(money, money.aid)
    monkeypatch.setattr(payments_sim, "verify", lambda *a, **k: False)
    started = web_call("start_payment", money.alice, application_id=money.aid)
    out = web_call("complete_simulated_payment", money.alice, payment_id=started["payment_id"],
                   test_outcome="TEST_APPROVED")
    assert out["error"] == "CONFLICT" and app_of(money)["payment_status"] == "PENDING"
    assert web_call("complete_simulated_payment", money.alice, payment_id=started["payment_id"],
                    test_outcome="4111111111111111")["error"] == "VALIDATION_ERROR"


def test_signature_check(money):
    payment = {"payment_id": "PAY-1", "amount": Decimal("150"), "currency": "AED"}
    secret = payments_sim.new_secret()
    result = payments_sim.charge(payment, secret, "TEST_APPROVED")
    assert payments_sim.verify(result, payment, secret)
    assert not payments_sim.verify({**result, "status": "FAILED"}, payment, secret)
    assert not payments_sim.verify(result, {**payment, "amount": Decimal("1")}, secret)
    assert not payments_sim.verify(result, payment, payments_sim.new_secret())


def test_refund_reopens_payment(money):
    approve(money, money.aid)
    _, paid = pay(money)
    assert web_call("update_payment_status", money.civil, payment_id=paid["payment_id"], status="REFUNDED")["status"] == \
        "REFUNDED"
    assert app_of(money)["payment_status"] == "REFUNDED"
    assert web_call("get_payment_receipt", money.alice, payment_id=paid["payment_id"])["status"] == "REFUNDED"


def test_zero_fee_needs_no_payment(money):
    app = web_call("submit_application", money.alice, service_type="SVC-ADDRESS-CHANGE", form_data={},
                   citizen_id=money.cid)["application_id"]
    staff_user(money, "approver@example.com", "ADMIN")
    approver = token_for(money, "approver@example.com")
    for decision in ("START_REVIEW", "APPROVE"):
        web_call("decide_application", approver, application_id=app, decision=decision)
    assert web_call("start_payment", money.alice, application_id=app)["error"] == "INVALID_TRANSITION"
    assert app_of(money, app)["payment_status"] == "NOT_DUE"


# ---- receipts ---------------------------------------------------------------------------------
def test_receipt_is_a_labelled_demonstration(money):
    approve(money, money.aid)
    started = web_call("start_payment", money.alice, application_id=money.aid)
    assert web_call("get_payment_receipt", money.alice, payment_id=started["payment_id"])["error"] == "INVALID_TRANSITION"
    web_call("complete_simulated_payment", money.alice, payment_id=started["payment_id"], test_outcome="TEST_APPROVED")
    receipt = web_call("get_payment_receipt", money.alice, payment_id=started["payment_id"])
    assert receipt["amount"] == 150 and receipt["currency"] == "AED" and receipt["citizen_name"] == "Alice Example"
    assert receipt["test_mode"] is True and "DEMONSTRATION RECEIPT" in receipt["disclaimer"]
    sign_up_verified(money, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob")
    bob = token_for(money, "bob@example.com")
    web_call("complete_registration", bob)
    assert web_call("get_payment_receipt", bob, payment_id=started["payment_id"])["error"] == "FORBIDDEN"
    from govease_web.receipts import receipt_pdf
    pdf = receipt_pdf(receipt)
    assert pdf.startswith(b"%PDF-") and b"DEMONSTRATION RECEIPT - SIMULATED TEST PAYMENT" in pdf
    from pypdf import PdfReader
    import io
    text = PdfReader(io.BytesIO(pdf), strict=True).pages[0].extract_text()
    assert receipt["receipt_number"] in text and "NOT VALID AS PROOF OF PAYMENT" in text


# ---- administrator views ----------------------------------------------------------------------
def test_payment_overview(money):
    approve(money, money.aid)
    pay(money)
    second = web_call("submit_application", money.alice, service_type="SVC-ID-RENEW", form_data={},
                      citizen_id=money.cid)["application_id"]
    approve(money, second)  # approved, not paid
    third = web_call("submit_application", money.alice, service_type="SVC-ID-RENEW", form_data={},
                     citizen_id=money.cid)["application_id"]  # pending decision
    data = web_call("payment_overview", money.admin)
    assert data["received_totals"] == [{"currency": "AED", "total": 150, "count": 1}]
    assert [a["application_id"] for a in data["outstanding"]] == [second]
    assert data["outstanding_totals"] == [{"currency": "AED", "total": 150, "count": 1}]
    assert [a["application_id"] for a in data["expected"]] == [third]
    assert data["simulated"] is True
    assert web_call("payment_overview", money.civil)["error"] == "FORBIDDEN"
    assert web_call("admin_dashboard", money.admin)["payments_due"] == 1


def test_payment_tools_are_web_only_and_human_confirmed(money):
    spec = json.loads((ROOT / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"start_payment", "complete_simulated_payment", "get_payment_receipt", "payment_overview"}
    approve(money, money.aid)
    sub = web_call("get_my_profile", money.alice)["actor_id"]
    checkout = call("record_payment", sub, application_id=money.aid)  # the assistant can only open a checkout
    assert checkout["status"] == "PENDING"
    assert call("record_payment", sub, application_id=money.aid, status="PAID")["error"] == "FORBIDDEN"


# ---- UI ---------------------------------------------------------------------------------------
@pytest.fixture
def ui(web):
    return _setup(web)


def citizen_portal(env):
    at = AppTest.from_file(CITIZEN_APP, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(env.citizen_email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception
    return at


def test_citizen_dashboard_checkout_and_receipt(ui):
    approve(ui, ui.aid)
    at = citizen_portal(ui)
    assert "Payments due" in [s.value for s in at.subheader]
    at.button(key=f"pay_now_{ui.aid}").click().run()
    assert at.sidebar.radio(key="section_citizen").value == "tab_applications"
    assert any("SIMULATED TEST PAYMENT" in w.value for w in at.warning)
    assert not [t for t in at.text_input if "card" in (t.label or "").lower()]  # no card fields at all
    at.radio(key=f"pay_outcome_{ui.aid}").set_value("TEST_DECLINED")
    at.button(key=f"pay_submit_{ui.aid}").click().run()
    assert any("Test payment failed" in e.value for e in at.error)
    at.radio(key=f"pay_outcome_{ui.aid}").set_value("TEST_APPROVED")
    at.button(key=f"pay_submit_{ui.aid}").click().run()
    assert any("Test payment succeeded" in s.value for s in at.success)
    assert at.get("download_button")
    at.sidebar.radio(key="section_citizen").set_value("tab_payments").run()
    assert len(at.get("download_button")) == 1  # receipt for the successful payment only
    at.sidebar.radio(key="section_citizen").set_value("tab_overview").run()
    assert "Payments due" not in [s.value for s in at.subheader]


def test_admin_payment_views(ui):
    approve(ui, ui.aid)
    pay(ui)
    at = AppTest.from_file(PORTAL, default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input("admin@example.com")
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Total payments received"] == "AED 150"
    at.sidebar.radio(key="admin_section").set_value("adm_payments").run()
    assert not at.exception
    for view in ("pv_received", "pv_outstanding", "pv_expected", "pv_records"):
        at.radio(key="pm_view").set_value(view).run()
        assert not at.exception and not at.error, view
    at.radio(key="pm_view").set_value("pv_received").run()
    assert at.get("download_button")
