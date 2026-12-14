"""End-to-end integration tests of the GovEase Document Renewal and Issuance System.

Every scenario runs through the real backend handler with Cognito access tokens (moto), mocked
DynamoDB and S3, the fake Textract and the fake agent runtime, and the Streamlit apps where the
interface matters. Scenarios build on one connected world: a citizen registers, uploads a document,
renews it, staff review and approve it, the citizen pays, staff register the new document; a walk-in
citizen gets a new civil ID through staff; a synthetic citizen's death is registered and corrected.
All people and documents are synthetic.
"""
import base64
import hashlib
import json
import re
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from streamlit.testing.v1 import AppTest

from conftest import (FIXED_NOW, PASSWORD, REGION, agent_call, in_process_backend, issue_document, sign_up_verified,
                      staff_user, token_for, web_call)
from govease_core import config
from govease_web import auth as A, flows

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from make_synthetic_documents import demo_supporting_document, make_pdf  # noqa: E402
import seed_issuance_demo  # noqa: E402
import seed_lifecycle_demo  # noqa: E402

CIVIL, LICENSING = "Civil Registry", "Licensing"
TODAY = FIXED_NOW.date()
WALKIN = dict(full_name="Walk In Synthetic", national_id="784200012345679", email="walkin@example.com")


def days(n):
    return TODAY + timedelta(days=n)


def civil_id_pdf(name="Alice Example", number="CID-20481234", expiry_in=20):
    return make_pdf("CIVIL ID CARD", [("Document Type", "Civil Id Card"), ("Card Number", number), ("Full Name", name),
                                      ("Date of Issue", days(-1800).strftime("%d/%m/%Y")),
                                      ("Date of Expiry", days(expiry_in).strftime("%d/%m/%Y")),
                                      ("Issuing Authority", "Synthetic Civil Registry Authority")])


def records(world):
    return world.records.scan()["Items"]


def audits(world, action=None, target=None):
    return [i for i in records(world) if i.get("entity_type") == "AUDIT"
            and (action is None or i["action"] == action) and (target is None or i.get("target_id") == target)]


class World:
    """The connected scenario. Each step runs once, in order, when a later step needs it."""

    def __init__(self, env):
        self.env, self.records, self.done = env, env.records, set()
        env.ssm.put_parameter(Name="/app/workshop/govease/departments", Type="String",
                              Value=json.dumps([CIVIL, LICENSING]))
        config.reset()
        env.ddb.Table("workshop-govease-services").update_item(
            Key={"service_id": "SVC-ID-RENEW"}, UpdateExpression="SET department = :d",
            ExpressionAttributeValues={":d": CIVIL})
        self.sub = {}
        for email, role, dept, name in (("ada@example.com", "ADMIN", None, "Ada Admin"),
                                        ("bea@example.com", "ADMIN", None, "Bea Admin"),
                                        ("cara@example.com", "STAFF_AGENT", CIVIL, "Cara Civil"),
                                        ("dina@example.com", "STAFF_AGENT", CIVIL, "Dina Civil"),
                                        ("lee@example.com", "STAFF_AGENT", LICENSING, "Lee Licensing")):
            self.sub[email.split("@")[0]] = staff_user(env, email, role, department=dept, name=name)
        for who in ("ada", "bea"):
            self.records.update_item(Key={"pk": f"USER#{self.sub[who]}", "sk": "META"},
                                     UpdateExpression="SET lifecycle_authority = :t", ExpressionAttributeValues={":t": True})
        self.tok = {who: token_for(env, f"{who}@example.com") for who in ("ada", "bea", "cara", "dina", "lee")}
        seed_issuance_demo.seed(CIVIL)

    def call(self, who, tool, **args):
        return web_call(tool, self.tok[who], **args)

    def step(self, name):
        if name not in self.done:
            getattr(self, "_" + name)()
            self.done.add(name)
        return self

    # 1. registration and login
    def _registered(self):
        self.alice_form = sign_up_verified(self.env)
        self.bob_form = sign_up_verified(self.env, full_name="Bob Example", citizen_id="784-1985-7654321-2",
                                         email="bob@example.com", phone="+971 50 765 4321")
        self.tok["alice"] = token_for(self.env, self.alice_form["email"])
        self.tok["bob"] = token_for(self.env, self.bob_form["email"])
        self.alice = self.call("alice", "complete_registration")["citizen"]
        self.bob = self.call("bob", "complete_registration")["citizen"]

    # 2. upload and extraction (the portal's upload flow, with the agent's review in the chat)
    def _uploaded(self):
        self.step("registered")
        self.state = {}
        cognito = A.CognitoAuth(self.env.client_id, REGION)
        assert flows.sign_in(self.state, cognito, in_process_backend(), self.alice_form["email"], PASSWORD) == "ok"
        self.state["history"] = [("assistant", "Hello")]
        out = flows.process_upload(self.state, in_process_backend(), self.env.agent, "civil id.pdf", civil_id_pdf(), "en")
        assert out == {"ok": True}, out
        self.pending = self.state["pending_upload"]
        values = self.pending["extracted"]
        self.doc = self.call("alice", "save_uploaded_document", upload_id=self.pending["upload_id"],
                             **{k: values[k] for k in ("document_type", "document_number", "issue_date", "expiry_date",
                                                       "holder_name", "issuing_authority")})

    # 4. renewal
    def _renewal(self):
        self.step("uploaded")
        self.renewal = self.call("alice", "submit_application", service_type="SVC-ID-RENEW", citizen_id=self.alice["citizen_id"],
                                 document_id=self.doc["document_id"], application_type="RENEWAL", confirmed=True,
                                 form_data={"contact_phone": "+971 50 123 4567", "notes": "Synthetic test"})
        self.aid = self.renewal["application_id"]

    # 5. assignment
    def _assigned(self):
        self.step("renewal")
        self.task = self.call("ada", "assign_task", application_id=self.aid, assignee_id=self.sub["cara"])

    # 6. approval (and a second request that is rejected)
    def _approved(self):
        self.step("assigned")
        for decision in ("START_REVIEW", "APPROVE"):
            self.approval = self.call("cara", "decide_application", application_id=self.aid, decision=decision)
        self.other = self.call("bob", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={},
                               citizen_id=self.bob["citizen_id"])["application_id"]
        self.call("ada", "assign_task", application_id=self.other, assignee_id=self.sub["cara"],
                  allow_other_department=True)
        self.call("cara", "decide_application", application_id=self.other, decision="START_REVIEW")
        self.rejection = self.call("cara", "decide_application", application_id=self.other, decision="REJECT",
                                   reason="The address evidence is missing")

    # 7. payment
    def _paid(self):
        self.step("approved")
        first = self.call("alice", "start_payment", application_id=self.aid)
        self.declined = self.call("alice", "complete_simulated_payment", payment_id=first["payment_id"],
                                  test_outcome="TEST_DECLINED")
        second = self.call("alice", "start_payment", application_id=self.aid)
        self.payment = self.call("alice", "complete_simulated_payment", payment_id=second["payment_id"],
                                 test_outcome="TEST_APPROVED")

    # 8. issued document and completion
    def _completed(self):
        self.step("paid")
        self.completion, self.issued_slot = issue_document(lambda tool, **a: self.call("cara", tool, **a), self.aid,
                                                           self.alice["citizen_id"], "CID-30000001")

    # 9 and 10. walk-in citizen, ticket, assisted new civil ID issuance
    def _walkin(self):
        self.step("registered")
        out = self.call("cara", "register_verified_citizen", id_number_checked=WALKIN["national_id"], consent=True,
                        **WALKIN)
        self.walkin = out["citizen"]
        self.ticket = self.call("cara", "issue_walkin_ticket", citizen_id=self.walkin["citizen_id"],
                                service_type="SVC-CIVILID-NEW")
        self.call("cara", "call_next_ticket", counter="3")
        self.call("cara", "start_service", ticket_id=self.ticket["ticket_id"])
        attachments = []
        for index, (kind, requirement) in enumerate((("birth-certificate", "Birth certificate"),
                                                     ("personal-photo", "Personal photo"))):
            data = demo_supporting_document(kind, WALKIN["full_name"])
            slot = self.call("cara", "create_document_upload", file_name=f"{kind}.pdf", content_type="application/pdf",
                             size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose="SUPPORTING",
                             requirement=requirement, citizen_id=self.walkin["citizen_id"])
            boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=data)
            assert self.call("cara", "verify_supporting_upload", upload_id=slot["upload_id"])["status"] == "VERIFIED"
            attachments.append({"requirement_index": index, "upload_id": slot["upload_id"]})
        self.issuance = self.call("cara", "submit_application", service_type="SVC-CIVILID-NEW",
                                  citizen_id=self.walkin["citizen_id"], confirmed=True, attachments=attachments,
                                  form_data={"notes": "Synthetic walk-in"})
        self.call("cara", "complete_service", ticket_id=self.ticket["ticket_id"])

    def _issued(self):
        self.step("walkin")
        iid = self.issuance["application_id"]
        self.issue_task = self.call("ada", "assign_task", application_id=iid, assignee_id=self.sub["dina"])
        for decision in ("START_REVIEW", "APPROVE"):
            self.call("dina", "decide_application", application_id=iid, decision=decision)
        self.counter_payment = self.call("dina", "record_payment", application_id=iid, method="CASH", status="PAID")
        self.new_id_doc, _ = issue_document(lambda tool, **a: self.call("dina", tool, **a), iid,
                                            self.walkin["citizen_id"], "CID-NEW-0001", document_type="NATIONAL_ID")

    # 11. verified death and correction (synthetic Omar)
    def _deceased(self):
        self.omar = seed_lifecycle_demo.seed(today=TODAY)[0].split()[2]
        self.death_case = self.call("ada", "request_deceased_status", citizen_id=self.omar, date_of_death="2026-12-01",
                                    evidence_reference="DEMO-DEATH-CERT-0001",
                                    reason="Certificate checked at the registry desk", confirm=True)
        self.death = self.call("bea", "review_lifecycle_case", case_id=self.death_case["case_id"], approve=True,
                               confirm=True, note="Second check of the certificate")


@pytest.fixture
def world(web):
    return World(web)


def _sign_in(script, email):
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(PASSWORD)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


# ---- 1. registration and login -----------------------------------------------------------------------
def test_1_citizen_registration_and_login(world):
    w = world.step("registered")
    assert w.alice["status"] == "ACTIVE" and w.alice["email"] == "alice@example.com"
    profile = w.call("alice", "get_my_profile")
    assert profile["role"] == "CITIZEN" and profile["citizen"]["citizen_id"] == w.alice["citizen_id"]
    cognito, backend = A.CognitoAuth(w.env.client_id, REGION), in_process_backend()
    for identifier in ("alice@example.com", w.alice["national_id"]):  # email or national ID
        assert flows.sign_in({}, cognito, backend, identifier, PASSWORD) == "ok", identifier
    assert flows.sign_in({}, cognito, backend, "alice@example.com", "Wrong@1234") != "ok"
    # A second registration with the same national ID is refused.
    dup = sign_up_verified(w.env, email="alice2@example.com", citizen_id=w.alice_form["citizen_id"])
    assert web_call("complete_registration", token_for(w.env, dup["email"]))["error"] == "CONFLICT"
    # In the portal: sign in and land on the citizen dashboard.
    at = _sign_in("app.py", "alice@example.com")
    assert "tab_overview" in at.sidebar.radio(key="section_citizen").options or \
        at.sidebar.radio(key="section_citizen").value == "tab_overview"
    # After sign-out the token is no longer accepted by the backend.
    state = {}
    flows.sign_in(state, cognito, backend, "alice@example.com", PASSWORD)
    token = A.access_token(state)
    flows.sign_out(state, cognito)
    assert web_call("get_my_profile", token)["error"] == "UNAUTHENTICATED"


# ---- 2. upload and AI extraction ---------------------------------------------------------------------------
def test_2_document_upload_and_extraction(world):
    w = world.step("uploaded")
    assert w.pending["extracted"] == {"document_type": "NATIONAL_ID", "document_number": "CID-20481234",
                                      "holder_name": "Alice Example", "issue_date": days(-1800).isoformat(),
                                      "expiry_date": days(20).isoformat(),
                                      "issuing_authority": "Synthetic Civil Registry Authority"}
    assert w.pending["document_key"].startswith(f"citizens/{w.alice['citizen_id']}/documents/")
    assert w.state["history"][1] == ("user", "📎 I uploaded civil id.pdf.")  # same conversation
    assert w.env.agent.calls[-1]["document_key"] == w.pending["document_key"]
    assert w.doc["display_status"] == "EXPIRING_SOON" and w.doc["source"] == "UPLOAD"
    # The same file, or the same document number, cannot be registered twice.
    again = flows.process_upload(w.state, in_process_backend(), None, "copy.pdf", civil_id_pdf(), "en")
    assert again["result"]["error"] == "CONFLICT"
    other = w.call("bob", "add_document", document_type="NATIONAL_ID", document_number="CID-20481234",
                   issue_date="2021-01-01", expiry_date="2030-01-01")
    assert other["error"] == "CONFLICT"


# ---- 3. expiry detection ------------------------------------------------------------------------------------
def test_3_document_expiry_detection_and_reminder(world):
    w = world.step("uploaded")
    plan = w.call("alice", "get_renewal_plan")
    entry = plan["documents"][0]
    assert (entry["status"], entry["days_remaining"], entry["eligible"]) == ("EXPIRING_SOON", 20, True)
    assert entry["renewal"]["service_id"] == "SVC-ID-RENEW" and entry["renewal"]["fee"] == 100
    out = web_call("run_notification_job", w.tok["ada"], job="expiry_reminders")["result"]
    assert out["sent"] == 1
    reminder = next(n for n in w.call("alice", "list_notifications")["notifications"] if n.get("event") == "EXPIRY_REMINDER")
    assert "in 20 day(s)" in reminder["message"] and "CID-20481234" not in reminder["message"]
    assert web_call("run_notification_job", w.tok["ada"], job="expiry_reminders")["result"]["sent"] == 0  # no duplicate


# ---- 4. renewal submission --------------------------------------------------------------------------------------
def test_4_renewal_application_submission(world):
    w = world.step("renewal")
    assert (w.renewal["status"], w.renewal["fee"], w.renewal["application_channel"]) == ("SUBMITTED", 100, "ONLINE")
    app = w.call("alice", "check_status", application_id=w.aid)
    assert app["form_data"]["full_name"] == "Alice Example" and app["form_data"]["document_number"] == "CID-20481234"
    assert w.call("alice", "get_document_status", document_id=w.doc["document_id"])["status"] == "UNDER_RENEWAL"
    dup = w.call("alice", "submit_application", service_type="SVC-ID-RENEW", citizen_id=w.alice["citizen_id"],
                 document_id=w.doc["document_id"], application_type="RENEWAL", confirmed=True, form_data={})
    assert dup["error"] == "CONFLICT" and w.aid in dup["message"]  # duplicate application prevented
    unconfirmed = w.call("alice", "submit_application", service_type="SVC-ID-RENEW", citizen_id=w.alice["citizen_id"],
                         document_id=w.doc["document_id"], application_type="RENEWAL", form_data={})
    assert unconfirmed["error"] == "VALIDATION_ERROR"
    forged = w.call("alice", "submit_application", service_type="SVC-ID-RENEW", citizen_id=w.alice["citizen_id"],
                    document_id=w.doc["document_id"], application_type="RENEWAL", confirmed=True,
                    form_data={"full_name": "Someone Else"})
    assert forged["error"] == "VALIDATION_ERROR"  # identity fields come from verified records


# ---- 5. assignment -------------------------------------------------------------------------------------------------
def test_5_admin_assigns_to_staff(world):
    w = world.step("assigned")
    assert w.task["assignee_id"] == w.sub["cara"] and w.task["status"] == "OPEN"
    assert w.call("cara", "list_my_tasks")["tasks"][0]["application_id"] == w.aid
    assert "TASK_ASSIGNED" in {n.get("event") for n in w.call("cara", "list_notifications")["notifications"]}
    assert w.call("cara", "assign_task", application_id=w.aid, assignee_id=w.sub["dina"])["error"] == "FORBIDDEN"
    wrong_dept = w.call("ada", "assign_task", application_id=w.aid, assignee_id=w.sub["lee"], reason="Try licensing")
    assert wrong_dept["error"] == "VALIDATION_ERROR"
    assert w.call("lee", "check_status", application_id=w.aid)["error"] == "FORBIDDEN"
    assert w.call("dina", "decide_application", application_id=w.aid, decision="START_REVIEW")["error"] == "FORBIDDEN"


# ---- 6. approval and rejection ---------------------------------------------------------------------------------------
def test_6_staff_approval_and_rejection(world):
    w = world.step("approved")
    assert (w.approval["status"], w.approval["payment_status"]) == ("APPROVED", "PENDING")
    assert w.rejection["status"] == "REJECTED"
    assert w.call("bob", "check_status", application_id=w.other)["last_decision"]["reason"] == \
        "The address evidence is missing"
    assert w.call("alice", "decide_application", application_id=w.aid, decision="APPROVE")["error"] == "FORBIDDEN"
    assert agent_call("decide_application", w.sub["cara"], application_id=w.other, decision="APPROVE")["error"] == \
        "FORBIDDEN"
    short = w.call("ada", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={},
                   citizen_id=w.alice["citizen_id"])
    assert short["error"] == "FORBIDDEN"  # staff need an assisted session to submit for a citizen
    events = {n.get("event") for n in w.call("alice", "list_notifications", limit=50)["notifications"]}
    assert {"SUBMITTED", "UNDER_REVIEW", "APPROVED_PAYMENT_DUE"} <= events
    assert "REJECTED" in {n.get("event") for n in w.call("bob", "list_notifications")["notifications"]}


# ---- 7. payment ---------------------------------------------------------------------------------------------------------
def test_7_simulated_payment_after_approval(world):
    w = world.step("paid")
    assert w.declined["status"] == "FAILED"
    assert w.payment["status"] == "PAID" and w.payment["receipt_number"].startswith("RCPT-")
    assert w.call("alice", "check_status", application_id=w.aid)["payment_status"] == "PAID"
    assert w.call("alice", "start_payment", application_id=w.aid)["error"] == "CONFLICT"  # paid once only
    assert w.call("bob", "get_payment_receipt", payment_id=w.payment["payment_id"])["error"] == "FORBIDDEN"
    receipt = w.call("alice", "get_payment_receipt", payment_id=w.payment["payment_id"])
    assert receipt["receipt_number"] == w.payment["receipt_number"]
    assert w.call("alice", "record_payment", application_id=w.aid, status="PAID")["error"] in ("FORBIDDEN", "CONFLICT")
    stored = [p for p in records(w) if p.get("entity_type") == "PAYMENT" and p.get("application_id") == w.aid]
    assert sorted(p["status"] for p in stored) == ["FAILED", "PAID"]
    card_fields = ("card_number", "pan", "cvv", "cvc", "expiry_month", "cardholder")
    assert not any(f in p for p in stored for f in card_fields)  # no card data is stored
    assert not any(i["pk"].startswith("PAYMENT_SECRET#") for i in records(w))  # one-time secrets deleted


# ---- 8. issued document and completion -------------------------------------------------------------------------------------
def test_8_renewed_document_upload_and_completion(world):
    w = world.step("completed")
    assert w.completion["status"] == "COMPLETED" and w.completion["superseded_document_id"] == w.doc["document_id"]
    docs = {d["document_id"]: d for d in w.call("alice", "list_documents")["documents"]}
    assert docs[w.doc["document_id"]]["display_status"] == "SUPERSEDED"
    new = docs[w.completion["document"]["document_id"]]
    assert (new["display_status"], new["document_number"], new["application_id"]) == ("VALID", "CID-30000001", w.aid)
    history = w.call("alice", "get_renewal_history", document_id=w.doc["document_id"])["renewals"]
    assert [(h["status"], h["application_status"]) for h in history] == [("COMPLETED", "COMPLETED")]
    url = w.call("alice", "get_document_url", document_id=new["document_id"])
    assert parse_qs(urlparse(url["view_url"]).query)["X-Amz-Expires"] == ["300"]
    assert w.call("bob", "get_document_url", document_id=new["document_id"])["error"] == "FORBIDDEN"
    assert any(n["message"].startswith("Your renewed ") for n in w.call("alice", "list_notifications", limit=50)["notifications"])


# ---- 9. walk-in and staff-assisted application ---------------------------------------------------------------------------------
def test_9_walk_in_ticket_and_staff_assisted_application(world):
    w = world.step("walkin")
    assert w.walkin["identity_verified"] is True and w.ticket["ticket_number"] == "A-001"
    app = w.call("cara", "check_status", application_id=w.issuance["application_id"])
    assert (app["application_channel"], app["ticket_id"], app["submitted_by"], app["assisted"]) == \
           ("WALK_IN", w.ticket["ticket_id"], w.sub["cara"], True)
    done = [t for t in w.call("cara", "list_walkin_queue", status="COMPLETED")["tickets"]]
    assert done[0]["application_ids"] == [app["application_id"]] and done[0]["service_seconds"] is not None
    public = web_call("public_queue")
    assert WALKIN["full_name"] not in json.dumps(public) and w.walkin["citizen_id"] not in json.dumps(public)
    assert w.call("lee", "submit_application", service_type="SVC-ADDRESS-CHANGE", form_data={}, confirmed=True,
                  citizen_id=w.walkin["citizen_id"])["error"] == "FORBIDDEN"  # no assisted session of their own


# ---- 10. new civil ID and passport issuance -----------------------------------------------------------------------------------
def test_10_new_issuance_is_restricted_to_authorized_staff(world):
    w = world.step("issued")
    alice = w.alice["citizen_id"]
    for sid in ("SVC-CIVILID-NEW", "SVC-PASSPORT-NEW"):
        args = dict(service_type=sid, citizen_id=alice, form_data={}, confirmed=True)
        assert w.call("alice", "submit_application", **args)["error"] == "FORBIDDEN"
        assert agent_call("submit_application", w.call("alice", "get_my_profile")["actor_id"], **args)["error"] == "FORBIDDEN"
        assert w.call("lee", "submit_application", **args)["error"] == "FORBIDDEN"
    assert w.issuance["application_type"] == "NEW_ISSUANCE"
    assert "ASSIGNEE_SUBMITTED" not in w.issue_task["warnings"]  # approved by a different employee
    assert w.counter_payment["status"] == "PAID"
    assert w.new_id_doc["status"] == "COMPLETED" and w.new_id_doc["application_type"] == "NEW_ISSUANCE"
    docs = w.call("ada", "list_documents", citizen_id=w.walkin["citizen_id"])["documents"]
    assert [(d["document_type"], d["display_status"]) for d in docs] == [("NATIONAL_ID", "VALID")]
    catalog = {s["service_id"]: s for s in w.call("alice", "list_service_catalog")["services"]}
    assert catalog["SVC-PASSPORT-NEW"]["staff_only_submission"] is True


# ---- 11. verified deceased workflow ---------------------------------------------------------------------------------------------
def test_11_verified_deceased_citizen_workflow(world):
    w = world.step("deceased")
    assert w.death_case["status"] == "PENDING_REVIEW" and w.death["citizen_status"] == "DECEASED"
    docs = {d["document_type"]: d for d in w.call("ada", "list_documents", citizen_id=w.omar)["documents"]}
    assert docs["NATIONAL_ID"]["display_status"] == "INVALID" and docs["PASSPORT"]["display_status"] == "INVALID"
    assert docs["DRIVING_LICENSE"]["display_status"] != "INVALID"
    assert agent_call("request_deceased_status", w.sub["ada"], citizen_id=w.omar, date_of_death="2026-12-01",
                      evidence_reference="X-1", reason="reason long enough", confirm=True)["error"] == "FORBIDDEN"
    assert w.call("cara", "request_deceased_status", citizen_id=w.omar, date_of_death="2026-12-01",
                  evidence_reference="X-1", reason="reason long enough", confirm=True)["error"] == "FORBIDDEN"
    fix = w.call("bea", "request_status_correction", citizen_id=w.omar, evidence_reference="REG-FIX-1",
                 reason="Registered against the wrong record", confirm=True)
    out = w.call("ada", "review_lifecycle_case", case_id=fix["case_id"], approve=True, confirm=True)
    assert out["citizen_status"] == "ACTIVE"
    assert {d["display_status"] for d in w.call("ada", "list_documents", citizen_id=w.omar)["documents"]} != {"INVALID"}


# ---- 12. dashboards ------------------------------------------------------------------------------------------------------------
def test_12_citizen_and_admin_dashboards(world):
    w = world.step("completed").step("issued")
    k = w.call("ada", "dashboard_analytics")["kpis"]
    assert k["completed_applications"] == 2 and k["rejected_applications"] == 1 and k["active_staff_agents"] == 3
    staff = w.call("cara", "admin_dashboard")
    assert staff["scope"] == "DEPARTMENT_AND_ASSIGNED"
    assert w.call("alice", "dashboard_analytics")["error"] == "FORBIDDEN"
    citizen = _sign_in("app.py", "alice@example.com")
    assert not citizen.exception and not citizen.error
    admin = _sign_in("admin_app.py", "ada@example.com")
    assert not admin.exception and not admin.error and admin.metric  # analytics KPIs shown
    staff_ui = _sign_in("admin_app.py", "cara@example.com")
    assert "Staff Management" not in staff_ui.sidebar.radio(key="admin_section").options


# ---- 13. Arabic and English ------------------------------------------------------------------------------------------------------
def test_13_arabic_and_english_interfaces(world):
    w = world.step("approved")
    for script, email, title_en in (("app.py", "alice@example.com", "GovEase"), ("admin_app.py", "ada@example.com", "GovEase")):
        at = _sign_in(script, email)
        assert title_en in at.title[0].value
        at.sidebar.selectbox(key="lang").set_value("ar").run()
        assert not at.exception and any("direction: rtl" in m.value for m in at.markdown)
        assert re.search("[\u0600-\u06FF]", at.title[0].value)
    notes = w.call("alice", "list_notifications", limit=50)["notifications"]
    assert all(re.search("[\u0600-\u06FF]", n["message_ar"]) for n in notes if n.get("event"))


# ---- 14. AI chatbot tools ---------------------------------------------------------------------------------------------------------
def test_14_ai_chatbot_tool_integration(world):
    w = world.step("completed")
    sub = w.call("alice", "get_my_profile")["actor_id"]
    docs = agent_call("get_my_documents", sub)["documents"]
    assert {d["status"] for d in docs} == {"SUPERSEDED", "VALID"} and "CID-30000001" not in json.dumps(docs)
    assert agent_call("get_payment_status", sub, application_id=w.aid)["next_step"] == "PAID"
    assert agent_call("get_renewal_history", sub)["renewals"][0]["status"] == "COMPLETED"
    assert agent_call("get_admin_statistics", sub)["error"] == "FORBIDDEN"
    assert agent_call("get_admin_statistics", w.sub["ada"])["scope"] == "ALL"
    proposal = agent_call("book_appointment", sub, service_type="SVC-PASSPORT-NEW", preferred_date="2026-12-20",
                          time_slot="10:30")
    assert proposal["confirmation_required"] is True
    assert agent_call("confirm_agent_action", sub, action_id=proposal["action_id"])["error"] == "FORBIDDEN"
    booked = w.call("alice", "confirm_agent_action", action_id=proposal["action_id"])
    assert booked["status"] == "BOOKED"
    at = _sign_in("app.py", "alice@example.com")
    at.sidebar.radio(key="section_citizen").set_value("tab_assistant").run()
    at.chat_input[0].set_value("Which documents do I have?").run()
    sent = w.env.agent.calls[-1]
    assert (sent["mode"], sent["actor_id"]) == ("citizen", sub) and "access_token" not in json.dumps(sent)


# ---- 15. unauthorized and cross-citizen access ---------------------------------------------------------------------------------------
def test_15_unauthorized_and_cross_citizen_access(world):
    w = world.step("completed")
    alice_doc = w.completion["document"]["document_id"]
    assert web_call("list_documents", "not-a-token")["error"] == "UNAUTHENTICATED"
    assert web_call("get_my_documents")["error"] in ("UNAUTHENTICATED", "FORBIDDEN")  # no identity at all
    for tool, args in (("list_documents", {"citizen_id": w.alice["citizen_id"]}),
                       ("get_document_url", {"document_id": alice_doc}), ("check_status", {"application_id": w.aid}),
                       ("get_payment_status", {"application_id": w.aid}),
                       ("get_upload_url", {"upload_id": w.pending["upload_id"]}),
                       ("get_renewal_plan", {"citizen_id": w.alice["citizen_id"]}),
                       ("list_applications", {"citizen_id": w.alice["citizen_id"]}),
                       ("get_document_status", {"document_id": alice_doc})):
        assert w.call("bob", tool, **args)["error"] == "FORBIDDEN", tool
    # A forged actor_id next to a valid token is ignored: Bob still gets only his own records.
    forged = web_call("list_documents", w.tok["bob"], actor_id=w.call("alice", "get_my_profile")["actor_id"])
    assert forged["citizen_id"] == w.bob["citizen_id"]
    for tool in ("list_staff", "dashboard_analytics", "query_audit_log", "get_settings", "list_lifecycle_cases"):
        assert w.call("bob", tool)["error"] == "FORBIDDEN", tool
    assert w.call("lee", "get_citizen", citizen_id=w.alice["citizen_id"])["error"] == "FORBIDDEN"
    assert w.call("cara", "query_audit_log")["error"] == "FORBIDDEN"


# ---- cross-cutting checks -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tool,args", [
    ("add_document", dict(document_type="NATIONAL_ID", document_number="X-1", issue_date="2030-01-01",
                          expiry_date="2020-01-01")),
    ("add_document", dict(document_type="SPACESHIP", document_number="X-1", issue_date="2020-01-01",
                          expiry_date="2030-01-01")),
    ("add_document", dict(document_type="NATIONAL_ID", document_number="X-1", issue_date="12/01/2020",
                          expiry_date="2030-01-01")),
    ("create_document_upload", dict(file_name="x.exe", content_type="application/octet-stream", size_bytes=10,
                                    sha256="a" * 64)),
    ("create_document_upload", dict(file_name="x.pdf", content_type="application/pdf", size_bytes=99_000_000,
                                    sha256="a" * 64)),
    ("create_document_upload", dict(file_name="x.pdf", content_type="application/pdf", size_bytes=10, sha256="nope")),
    ("submit_application", dict(service_type="SVC-ADDRESS-CHANGE", form_data="not an object")),
    ("book_appointment", dict(service_type="SVC-ID-RENEW", preferred_date="2026-01-01")),
    ("book_appointment", dict(service_type="SVC-ID-RENEW", preferred_date="2026-12-20", time_slot="10:17")),
    ("get_renewal_plan", dict(within_days=-5)),
    ("update_notification_preferences", dict(preferred_language="xx")),
    ("submit_application", dict(service_type="SVC-ADDRESS-CHANGE", form_data={}, unexpected_field=1)),
])
def test_api_validation(world, tool, args):
    w = world.step("registered")
    out = w.call("alice", tool, **({"citizen_id": w.alice["citizen_id"]} if tool == "submit_application" else {}), **args)
    assert out.get("error") == "VALIDATION_ERROR", out


def test_dynamodb_consistency_after_all_scenarios(world):
    w = world.step("completed").step("issued").step("deceased")
    items = records(w)
    by_pk = {(i["pk"], i["sk"]): i for i in items}
    apps = w.env.ddb.Table("workshop-govease-applications").scan()["Items"]
    from conftest import LEGACY_APP
    apps = [a for a in apps if a["application_id"] != LEGACY_APP["application_id"]]  # pre-index legacy record
    for app in apps:
        index = by_pk.get((f"APPLICATION#{app['application_id']}", "META"))
        assert index, app["application_id"]
        for field in ("status", "citizen_id", "payment_status"):
            assert index.get(field) == app.get(field), (app["application_id"], field)
    for doc in (i for i in items if i.get("entity_type") == "DOCUMENT"):
        lock = by_pk.get((f"UNIQUE#DOCUMENT_NUMBER#{doc['document_type']}#{doc['document_number']}", "META"))
        assert lock and lock["document_id"] == doc["document_id"], doc["document_id"]
    open_locks = {i["pk"].split("#", 2)[2] for i in items if i["pk"].startswith("UNIQUE#OPEN_RENEWAL#")}
    in_progress = {i["document_id"] for i in items if i.get("entity_type") == "RENEWAL" and i["status"] == "IN_PROGRESS"}
    assert open_locks == in_progress
    paid_locks = {i["pk"].split("#", 2)[2] for i in items if i["pk"].startswith("UNIQUE#PAID_APPLICATION#")}
    assert paid_locks == {a["application_id"] for a in apps if a.get("payment_status") == "PAID"}
    for app in apps:
        if app.get("payment_status") == "PAID":
            assert any(p.get("status") == "PAID" for p in items
                       if p.get("entity_type") == "PAYMENT" and p.get("application_id") == app["application_id"])
    citizens = {i["citizen_id"] for i in items if i.get("entity_type") == "CITIZEN"}
    nid_locks = {i["citizen_id"] for i in items if i["pk"].startswith("UNIQUE#NATIONAL_ID#")}
    assert citizens == nid_locks
    assert not any(i["pk"].startswith("UNIQUE#LIFECYCLE_PENDING#") for i in items)


def test_audit_logging_covers_the_workflow(world):
    w = world.step("completed").step("issued").step("deceased")
    for action, target in (("CREATE", w.alice["citizen_id"]), ("CREATE", w.doc["document_id"]),
                           ("ASSIGN", w.aid), ("DECISION", w.aid), ("CREATE", w.issuance["application_id"]),
                           ("ASSIST_START", w.walkin["citizen_id"]), ("DECEASED_REGISTERED", w.omar),
                           ("LIFECYCLE_REQUEST", w.omar)):
        assert audits(w, action, target), (action, target)
    approvals = [a for a in audits(w, "DECISION", w.aid) if (a["changes"].get("status") or {}).get("to") == "APPROVED"]
    assert approvals[0]["actor_id"] == w.sub["cara"] and approvals[0]["changes"]["channel"] == "WEB"
    assert audits(w, "PAYMENT_RESULT")
    text = json.dumps([a for a in audits(w)], default=str)
    for secret in (PASSWORD, w.tok["alice"], w.tok["ada"]):
        assert secret not in text
    log = w.call("ada", "query_audit_log", entity_type="APPLICATION", entity_id=w.aid)["entries"]
    assert {e["action"] for e in log} >= {"CREATE", "ASSIGN", "DECISION"}


def test_private_s3_storage(world):
    w = world.step("completed")
    s3 = boto3.client("s3", region_name=REGION)
    bucket = w.issued_slot["bucket"]
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=bucket).get("Contents", [])]
    assert keys and all(k.startswith("citizens/") for k in keys)
    for k in keys:
        grants = s3.get_object_acl(Bucket=bucket, Key=k)["Grants"]
        assert all(g["Grantee"].get("Type") == "CanonicalUser" for g in grants), k  # no public or group grants
    slot = w.call("alice", "create_document_upload", file_name="p.pdf", content_type="application/pdf", size_bytes=1234,
                  sha256="b" * 64)
    policy = json.loads(base64.b64decode(slot["upload"]["fields"]["policy"]))
    conditions = json.dumps(policy["conditions"])
    assert slot["document_key"] in conditions and '"content-length-range", 1234, 1234' in conditions
    assert '"Content-Type": "application/pdf"' in conditions
    assert slot["expires_in"] == 300
    assert w.call("bob", "create_document_upload", file_name="p.pdf", content_type="application/pdf", size_bytes=10,
                  sha256="c" * 64, citizen_id=w.alice["citizen_id"])["error"] == "FORBIDDEN"
    assert w.call("alice", "extract_document", document_key=f"citizens/{w.bob['citizen_id']}/documents/x.pdf")[
        "error"] == "FORBIDDEN"
    assert w.call("alice", "extract_document", document_key="../secrets.pdf")["error"] == "VALIDATION_ERROR"


def test_iam_policy_is_least_privilege_and_covers_the_code():
    policy = json.loads((ROOT / "iam" / "govease-tools-lambda-policy.json").read_text(encoding="utf-8"))
    actions = {a for s in policy["Statement"] for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])}
    assert not any(a == "*" or a.endswith(":*") for a in actions)
    for s in policy["Statement"]:
        resources = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
        if resources == ["*"]:  # only services without resource-level permissions
            assert set(s["Action"]) <= {"textract:AnalyzeDocument", "translate:TranslateText"}, s["Sid"]
    code = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "lambda_functions" / "govease").rglob("*.py"))
    needed = {"get_item": "dynamodb:GetItem", "put_item": "dynamodb:PutItem", "update_item": "dynamodb:UpdateItem",
              "query(": "dynamodb:Query", "scan(": "dynamodb:Scan", "get_object(": "s3:GetObject",
              "put_object(": "s3:PutObject", "delete_object(": "s3:DeleteObject",
              "analyze_document(": "textract:AnalyzeDocument", "translate_text(": "translate:TranslateText",
              "get_parameter(": "ssm:GetParameter", "put_parameter(": "ssm:PutParameter"}
    for call_name, action in needed.items():
        if call_name in code:
            assert action in actions, action
    assert "ConditionCheckItem" in json.dumps(policy) and "DeleteItem" in json.dumps(policy)  # transactions
    script = (ROOT / "scripts" / "configure_notifications.sh").read_text(encoding="utf-8")
    assert '"Action\\":\\"lambda:InvokeFunction\\"' in script and "ses:FromAddress" in script
