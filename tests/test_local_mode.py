"""LOCAL development mode end to end: SQLite storage, local sign-in and local files, through both portals.

Runs inside moto's mock so that no real AWS call can happen; LOCAL mode should not need any.
"""
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from moto import mock_aws
from streamlit.testing.v1 import AppTest

from conftest import FIXED_NOW, ROOT
from govease_core import common, config, documents, identity, local_auth, repository

sys.path.insert(0, str(ROOT / "scripts"))
from make_synthetic_documents import demo_issued_document, make_pdf  # noqa: E402

PASSWORD = "Local@Pass1234"


@pytest.fixture
def local(tmp_path, monkeypatch):
    from fake_textract import FakeTextract
    for k in ("RECORDS_TABLE", "SERVICES_TABLE", "APPLICATIONS_TABLE", "COGNITO_USER_POOL_ID", "COGNITO_WEB_CLIENT_ID",
              "GOVEASE_LOCAL_SSM", "GOVEASE_LOCAL_DB", "WEB_CONFIG", "AGENT_RUNTIME_ARN", "RENEWAL_SETTINGS_JSON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GOVEASE_STORAGE_MODE", "local")
    monkeypatch.setenv("GOVEASE_AUTH_MODE", "local")
    monkeypatch.setenv("GOVEASE_FILE_STORE", "local")
    monkeypatch.setenv("GOVEASE_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setenv("WEB_CONFIG", str(tmp_path / "no-web-config.json"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(common, "utcnow", lambda: FIXED_NOW)
    with mock_aws():
        for mod in (config, repository, identity, documents):
            mod.reset()
        textract = FakeTextract()
        monkeypatch.setattr(documents, "_textract", lambda: textract)
        import init_local_db
        import init_local_demo_accounts
        assert init_local_db.main(import_from_aws=False) == 0
        accounts = init_local_demo_accounts.run(today=FIXED_NOW.date())
        lines = init_local_demo_accounts.password_file().read_text(encoding="utf-8").splitlines()
        temporary = {line.split("\t")[2]: line.split("\t")[3] for line in lines}
        from govease_web import factory
        cfg = factory.load_config()
        yield type("Local", (), {"tmp": tmp_path, "temporary": temporary, "accounts": accounts, "factory": factory,
                                 "config": cfg, "backend": factory.make_backend(cfg),
                                 "auth": factory.make_cognito(cfg)})
        repository.reset()


def _first_sign_in(local, email, new_password=PASSWORD):
    first = local.auth.sign_in(email, local.temporary[email])
    assert first.code == "new_password_required"
    done = local.auth.respond_new_password(email, first.data["session"], new_password)
    assert done.ok, done.code
    return done.data["AccessToken"]


def _sign_in(script, email, password=PASSWORD):
    at = AppTest.from_file(str(ROOT / "web-ui" / script), default_timeout=60)
    at.run()
    at.text_input(key="si_identifier").input(email)
    at.text_input(key="si_password").input(password)
    at.button(key="si_submit").click().run()
    assert not at.exception, at.exception
    return at


def _outbox_code(local, email):
    lines = [json.loads(line) for line in local_auth.outbox_path().read_text(encoding="utf-8").splitlines()]
    body = [m["body"] for m in lines if m["to"] == email][-1]
    return body.split("code is ")[1][:6]


# ---- modes --------------------------------------------------------------------------------------------
def test_modes_are_explicit_and_never_switched_silently(local, monkeypatch):
    assert local.config["modes"] == {"storage": "local", "auth": "local", "files": "local",
                                     "database": str(local.tmp / "local" / "govease.db"),
                                     "assistant": "local interactive assistant"}
    monkeypatch.setenv("GOVEASE_STORAGE_MODE", "sqlite")
    with pytest.raises(ValueError):
        local.factory.modes()
    from conftest import ctx
    import handler
    assert handler.handler({}, ctx("get_my_profile"))["error"] == "NOT_CONFIGURED"
    # AWS mode with no records table fails clearly; it does not fall back to the local database.
    monkeypatch.setenv("GOVEASE_STORAGE_MODE", "aws")
    monkeypatch.setenv("GOVEASE_AUTH_MODE", "cognito")
    config.reset()
    out = handler.handler({"actor_id": "someone"}, ctx("get_renewal_plan"))
    assert out["error"] in ("NOT_CONFIGURED", "INTERNAL_ERROR")
    monkeypatch.setenv("GOVEASE_AUTH_MODE", "local")
    with pytest.raises(ValueError):
        local.factory.modes()  # local sign-in cannot be combined with the AWS backend


def test_local_database_must_be_initialized(tmp_path, monkeypatch):
    monkeypatch.setenv("GOVEASE_STORAGE_MODE", "local")
    monkeypatch.setenv("GOVEASE_LOCAL_DIR", str(tmp_path / "empty"))
    repository.reset()
    from conftest import ctx
    import handler
    out = handler.handler({"actor_id": "x"}, ctx("get_my_profile"))
    assert out["error"] == "NOT_CONFIGURED" and "init_local_db.py" in out["message"]
    repository.reset()


# ---- local authentication -----------------------------------------------------------------------------------
def test_local_authentication_is_secure(local):
    email = "demo.staff1@example.com"
    db = (local.tmp / "local" / "govease.db").read_bytes()
    assert local.temporary[email].encode() not in db  # only hashes are stored
    assert local.auth.sign_in(email, "Wrong@Pass1").code == "invalid_credentials"
    assert local.auth.sign_in("nobody@example.com", "Wrong@Pass1").code == "invalid_credentials"  # same answer
    first = local.auth.sign_in(email, local.temporary[email])
    assert first.code == "new_password_required"
    assert local.auth.respond_new_password(email, first.data["session"], "weak").code == "weak_password"
    assert local.auth.respond_new_password(email, first.data["session"],
                                           local.temporary[email]).code == "weak_password"  # must change
    token = local.auth.respond_new_password(email, first.data["session"], PASSWORD).data["AccessToken"]
    profile = local.backend.call("get_my_profile", token)
    assert (profile["role"], profile["user"]["department"]) == ("STAFF_AGENT", "Civil Registry")
    assert token.encode() not in (local.tmp / "local" / "govease.db").read_bytes()  # only token hashes
    assert local.backend.call("list_staff", token)["error"] == "FORBIDDEN"  # server-side role check
    local.auth.sign_out(token)
    assert local.backend.call("get_my_profile", token)["error"] == "UNAUTHENTICATED"
    for _ in range(5):
        local.auth.sign_in(email, "Wrong@Pass1")
    assert local.auth.sign_in(email, PASSWORD).code == "too_many_requests"  # locked for 15 minutes
    stored = local_auth._db().execute("SELECT password_hash FROM auth_users WHERE username=?", (email,)).fetchone()[0]
    assert stored.startswith("scrypt$16384$8$1$")


def test_disabled_accounts_cannot_sign_in_and_lose_their_sessions(local):
    email = "demo.staff2@example.com"
    token = _first_sign_in(local, email)
    local_auth.set_enabled(email, False)
    assert local.backend.call("get_my_profile", token)["error"] == "UNAUTHENTICATED"
    assert local.auth.sign_in(email, PASSWORD).code == "invalid_credentials"


def test_demo_accounts_listing_and_no_secrets(local, capsys):
    import list_users
    assert list_users.main(as_json=True) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    roles = sorted(r["role"] for r in rows)
    assert roles == ["ADMIN"] + ["CITIZEN"] * 4 + ["STAFF_AGENT"] * 3
    assert {r["sign_in_status"] for r in rows} == {"FORCE_CHANGE_PASSWORD"}
    text = json.dumps(rows)
    assert not any(p in text for p in local.temporary.values()) and "scrypt" not in text
    import init_local_demo_accounts
    again = init_local_demo_accounts.run(today=FIXED_NOW.date())
    assert all("exists" in line for line in again)  # nothing created twice
    assert len(local_auth.list_users()) == 8


# ---- the workflow in both portals --------------------------------------------------------------------------
def test_full_workflow_in_local_mode(local):
    from govease_web import auth as A, flows
    backend, auth = local.backend, local.auth
    # Admin: first sign-in in the Administration Portal forces a new password.
    at = _sign_in("admin_app.py", "demo.admin@example.com", local.temporary["demo.admin@example.com"])
    at.text_input(key="np_password").input(PASSWORD)
    at.text_input(key="np_confirm").input(PASSWORD)
    at.button(key="np_submit").click().run()
    assert not at.exception and "Dashboard" in list(at.sidebar.radio(key="admin_section").options)
    assert any("LOCAL development mode" in w.value for w in at.sidebar.warning)
    admin = auth.sign_in("demo.admin@example.com", PASSWORD).data["AccessToken"]
    staff = _first_sign_in(local, "demo.staff1@example.com")

    # Citizen: public registration with the code from the local outbox, then sign-in.
    cp = AppTest.from_file(str(ROOT / "web-ui" / "app.py"), default_timeout=60)
    cp.run()
    cp.radio(key="auth_view").set_value("register").run()
    for key_, value in (("rg_full_name", "Nadia Local"), ("rg_citizen_id", "784-1992-5555555-5"),
                        ("rg_email", "nadia@example.com"), ("rg_phone", "+971505555555"), ("rg_password", PASSWORD),
                        ("rg_confirm", PASSWORD)):
        cp.text_input(key=key_).input(value)
    cp.button(key="rg_submit").click().run()
    assert cp.radio(key="auth_view").value == "verify"
    cp.text_input(key="vf_code").input(_outbox_code(local, "nadia@example.com"))
    cp.button(key="vf_submit").click().run()
    cp.text_input(key="si_identifier").input("nadia@example.com")
    cp.text_input(key="si_password").input(PASSWORD)
    cp.button(key="si_submit").click().run()
    assert not cp.exception and "Your citizen profile is ready." in [s.value for s in cp.success]
    citizen = auth.sign_in("nadia@example.com", PASSWORD).data["AccessToken"]
    me = backend.call("get_my_profile", citizen)
    assert me["role"] == "CITIZEN"
    assert backend.call("list_staff", citizen)["error"] == "FORBIDDEN"
    cid = me["citizen"]["citizen_id"]

    # Document upload (local file store) and extraction.
    state = {}
    assert flows.sign_in(state, auth, backend, "nadia@example.com", PASSWORD) == "ok"
    day = lambda n: (FIXED_NOW.date() + timedelta(days=n)).strftime("%d/%m/%Y")  # noqa: E731
    pdf = make_pdf("CIVIL ID CARD", [("Document Type", "Civil Id Card"), ("Card Number", "CID-777001"),
                                     ("Full Name", "Nadia Local"), ("Date of Issue", day(-1800)),
                                     ("Date of Expiry", day(20)), ("Issuing Authority", "Synthetic Civil Registry")])
    assert flows.process_upload(state, backend, None, "civil.pdf", pdf, "en") == {"ok": True}
    pending = state["pending_upload"]
    key_path = local.tmp / "local" / "files" / pending["document_key"]
    assert key_path.exists() and pending["extracted"]["document_number"] == "CID-777001"
    v = pending["extracted"]
    doc = backend.call("save_uploaded_document", citizen, upload_id=pending["upload_id"],
                       **{k: v[k] for k in ("document_type", "document_number", "issue_date", "expiry_date")})
    assert doc["display_status"] == "EXPIRING_SOON"
    link = backend.call("get_document_url", citizen, document_id=doc["document_id"])["view_url"]
    assert link.startswith("govease-local-file:") and local.factory.fetch_local_file(link)["data"] == pdf
    other = _first_sign_in(local, "demo.citizen1@example.com")
    assert backend.call("get_document_url", other, document_id=doc["document_id"])["error"] == "FORBIDDEN"

    # Renewal, assignment, approval, payment and issuance.
    app = backend.call("submit_application", citizen, service_type="SVC-ID-RENEW", citizen_id=cid, form_data={},
                       document_id=doc["document_id"], application_type="RENEWAL", confirmed=True)
    assert app["status"] == "SUBMITTED" and app["fee"] == 100
    staff_id = backend.call("get_my_profile", staff)["actor_id"]
    assert backend.call("assign_task", admin, application_id=app["application_id"], assignee_id=staff_id)["status"] == "OPEN"
    for decision in ("START_REVIEW", "APPROVE"):
        out = backend.call("decide_application", staff, application_id=app["application_id"], decision=decision)
    assert out["payment_status"] == "PENDING"
    started = backend.call("start_payment", citizen, application_id=app["application_id"])
    paid = backend.call("complete_simulated_payment", citizen, payment_id=started["payment_id"],
                        test_outcome="TEST_APPROVED")
    assert paid["status"] == "PAID"
    issued = demo_issued_document("NATIONAL_ID", "CID-777002", "Nadia Local", "2026-12-12", "2031-12-11",
                                  "Synthetic Civil Registry")
    import hashlib
    slot = backend.call("create_document_upload", staff, file_name="issued.pdf", content_type="application/pdf",
                        size_bytes=len(issued), sha256=hashlib.sha256(issued).hexdigest(), purpose="ISSUED",
                        citizen_id=cid)
    assert backend.upload_file(slot, issued) is None
    assert backend.call("verify_supporting_upload", staff, upload_id=slot["upload_id"])["status"] == "VERIFIED"
    done = backend.call("register_issued_document", staff, application_id=app["application_id"],
                        upload_id=slot["upload_id"], document_number="CID-777002", issue_date="2026-12-12",
                        expiry_date="2031-12-11", issuing_authority="Synthetic Civil Registry")
    assert done["status"] == "COMPLETED" and done["superseded_document_id"] == doc["document_id"]

    # Notifications and dashboards.
    events = {n.get("event") for n in backend.call("list_notifications", citizen, limit=50)["notifications"]}
    assert {"SUBMITTED", "APPROVED_PAYMENT_DUE", "PAYMENT_CONFIRMED", "COMPLETED"} <= events
    assert "TASK_ASSIGNED" in {n.get("event") for n in backend.call("list_notifications", staff)["notifications"]}
    kpis = backend.call("dashboard_analytics", admin)["kpis"]
    assert kpis["completed_applications"] == 1 and kpis["citizens_total"] == 5
    portal = _sign_in("app.py", "nadia@example.com")
    assert not portal.exception and not portal.error
    portal.sidebar.radio(key="section_citizen").set_value("tab_assistant").run()
    assert any("not available in LOCAL storage mode" in i.value for i in portal.info)
    admin_ui = _sign_in("admin_app.py", "demo.admin@example.com")
    assert not admin_ui.exception and admin_ui.metric
    for section in ("adm_renewals", "adm_staff", "adm_notifications", "adm_settings"):
        admin_ui.sidebar.radio(key="admin_section").set_value(section).run()
        assert not admin_ui.exception and not admin_ui.error, section
    # Settings are saved in the local database, not in SSM.
    admin_ui.sidebar.radio(key="admin_section").set_value("adm_settings").run()
    admin_ui.number_input(key="st_soon").set_value(45)
    admin_ui.button(key="st_submit").click().run()
    assert json.loads(repository.local_store().get_setting("renewal-settings"))["expiring_soon_days"] == 45
    # The data survives a restart (a new store object on the same file).
    repository.reset()
    assert backend.call("check_status", citizen, application_id=app["application_id"])["status"] == "COMPLETED"


def test_admin_creates_a_staff_account_in_local_mode(local):
    at = _sign_in("admin_app.py", "demo.admin@example.com", local.temporary["demo.admin@example.com"])
    at.text_input(key="np_password").input(PASSWORD)
    at.text_input(key="np_confirm").input(PASSWORD)
    at.button(key="np_submit").click().run()
    at.sidebar.radio(key="admin_section").set_value("adm_staff").run()
    at.text_input(key="sc_name").input("Nora New")
    at.text_input(key="sc_email").input("nora.new@example.com")
    at.selectbox(key="sc_dept").set_value("Licensing")
    at.button(key="sc_submit").click().run()
    assert not at.exception and any("STF-" in s.value for s in at.success), [e.value for e in at.error]
    user = local_auth.find_user("nora.new@example.com")
    assert user["status"] == "FORCE_CHANGE_PASSWORD"
    message = [json.loads(m) for m in local_auth.outbox_path().read_text(encoding="utf-8").splitlines()][-1]
    assert message["to"] == "nora.new@example.com" and "temporary password" in message["body"]
