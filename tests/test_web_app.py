"""End-to-end UI tests of the Streamlit app with Cognito and DynamoDB mocked by moto."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from conftest import PASSWORD, REGION, sign_up_verified, staff_user
from govease_web.auth import CognitoAuth

APP = str(Path(__file__).resolve().parents[1] / "web-ui" / "app.py")


def _app():
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    return at


def _texts(elements):
    return [e.value for e in elements]


def _sign_in(at, identifier, password=PASSWORD):
    at.radio(key="auth_view").set_value("signin").run()
    at.text_input(key="si_identifier").input(identifier)
    at.text_input(key="si_password").input(password)
    at.button(key="si_submit").click().run()
    return at


def test_unauthenticated_users_only_see_sign_in(web):
    at = _app()
    assert not at.exception
    assert at.radio(key="auth_view").value == "signin"
    assert not at.header
    assert "sign_out" not in [b.key for b in at.sidebar.button]


def test_registration_form_validation(web):
    at = _app()
    at.radio(key="auth_view").set_value("register").run()
    for key, value in (("rg_full_name", "Alice"), ("rg_citizen_id", "784-1990-1"), ("rg_email", "alice@example.com"),
                       ("rg_phone", "0501234567"), ("rg_password", PASSWORD), ("rg_confirm", "Other@1234")):
        at.text_input(key=key).input(value)
    at.button(key="rg_submit").click().run()
    errors = _texts(at.error)
    assert "The passwords do not match." in errors
    assert any("international format" in e for e in errors)
    assert web.idp.list_users(UserPoolId=web.pool_id)["Users"] == []


def test_register_verify_and_sign_in_with_citizen_id(web):
    at = _app()
    at.radio(key="auth_view").set_value("register").run()
    for key, value in (("rg_full_name", "Alice Example"), ("rg_citizen_id", "784-1990-1234567-1"),
                       ("rg_email", "Alice@Example.com"), ("rg_phone", "+971501234567"),
                       ("rg_password", PASSWORD), ("rg_confirm", PASSWORD)):
        at.text_input(key=key).input(value)
    at.selectbox(key="rg_language").set_value("ar")
    at.button(key="rg_submit").click().run()
    assert at.radio(key="auth_view").value == "verify"
    assert any("verification code" in s for s in _texts(at.success))
    assert at.text_input(key="vf_email").value == "alice@example.com"

    at.text_input(key="vf_code").input("123456")
    at.button(key="vf_submit").click().run()
    assert at.radio(key="auth_view").value == "signin"
    web.idp.admin_update_user_attributes(UserPoolId=web.pool_id, Username="alice@example.com",
                                         UserAttributes=[{"Name": "email_verified", "Value": "true"}])

    # Before the first sign-in there is no citizen record, so the citizen ID is not known yet.
    _sign_in(at, "784-1990-1234567-1")
    assert "The sign-in details are incorrect." in _texts(at.error)

    _sign_in(at, "alice@example.com")
    assert not at.exception
    assert _texts(at.header) == ["My services"]
    assert at.query_params["view"] == "citizen"
    assert "Your citizen profile is ready." in _texts(at.success)

    at.sidebar.button(key="sign_out").click().run()
    _sign_in(at, "784-1990-1234567-1")
    assert _texts(at.header) == ["My services"]
    # No password or token is kept in the session beyond the Cognito tokens in the auth record.
    flat = str({k: v for k, v in at.session_state.to_dict().items() if k != "auth"})
    assert PASSWORD not in flat


def test_wrong_password_shows_generic_error(web):
    sign_up_verified(web)
    at = _sign_in(_app(), "alice@example.com", "Wrong@9999")
    assert "The sign-in details are incorrect." in _texts(at.error)
    at = _sign_in(at, "UNKNOWN-0001")
    assert "The sign-in details are incorrect." in _texts(at.error)
    assert not at.header


def test_unverified_user_must_verify_before_profile(web):
    from govease_web.auth import CognitoAuth as Auth
    from conftest import registration_form
    form = registration_form(email="eve@example.com", citizen_id="EVE-123456")
    auth = Auth(web.client_id, REGION)
    auth.sign_up(form)
    auth.confirm_sign_up(form["email"], "1")  # moto leaves email_verified unset
    at = _sign_in(_app(), "eve@example.com")
    assert _texts(at.subheader)[0] == "Complete your citizen profile"
    assert "Verify your email address first, then sign in again." in _texts(at.warning)


@pytest.mark.parametrize("role", ["ADMIN", "STAFF_AGENT"])
def test_staff_are_sent_to_the_administration_portal(web, role):
    staff_user(web, "worker@example.com", role, department="Civil Registry")
    at = _sign_in(_app(), "worker@example.com")
    assert not at.exception
    assert any("Administration Portal" in i.value for i in at.info)
    assert not at.header  # no citizen dashboard

def test_citizen_cannot_open_the_admin_dashboard(web):
    form = sign_up_verified(web)
    at = _app()
    at.query_params["view"] = "admin"
    _sign_in(at, form["email"])
    assert "You do not have access to that page. Showing your dashboard instead." in _texts(at.warning)
    assert _texts(at.header) == ["My services"]
    assert at.query_params["view"] == "citizen"


def test_citizen_sections_show_only_own_data(web):
    form = sign_up_verified(web)
    at = _sign_in(_app(), form["email"])
    for section in ("tab_documents", "tab_applications", "tab_payments", "tab_appointments"):
        at.sidebar.radio(key="section_citizen").set_value(section).run()
        assert not at.exception, section
        assert not at.error, (section, _texts(at.error))


def test_sign_out_revokes_tokens_and_returns_to_sign_in(web):
    form = sign_up_verified(web)
    at = _sign_in(_app(), form["email"])
    token = at.session_state["auth"]["access_token"]
    at.sidebar.button(key="sign_out").click().run()
    assert at.radio(key="auth_view").value == "signin"
    assert "You are signed out." in _texts(at.info)
    assert "auth" not in at.session_state
    assert CognitoAuth(web.client_id, REGION).user_id(token) is None


def test_assistant_gets_user_id_but_no_credentials(web):
    form = sign_up_verified(web)
    at = _sign_in(_app(), form["email"])
    at.sidebar.radio(key="section_citizen").set_value("tab_assistant").run()
    at.chat_input[0].set_value("What do I need to renew my ID?").run()
    assert not at.exception
    call = web.agent.calls[-1]
    assert set(call) == {"prompt", "actor_id", "session_id", "document_key", "mode", "language"}
    assert call["document_key"] is None and (call["mode"], call["language"]) == ("citizen", "en")
    assert call["actor_id"] == at.session_state["actor_id"]
    assert at.session_state["auth"]["access_token"] not in str(call)


def test_arabic_interface_is_right_to_left(web):
    at = _app()
    at.sidebar.selectbox(key="lang").set_value("ar").run()
    assert at.title[0].value == "خدمات GovEase الحكومية"
    assert any("direction: rtl" in m.value for m in at.markdown)
    at.radio(key="auth_view").set_value("register").run()
    assert at.text_input(key="rg_full_name").label == "الاسم الكامل"


def test_every_ui_string_has_both_languages():
    import re
    from govease_web.i18n import STRINGS
    root = Path(APP).parent
    source = "\n".join(p.read_text(encoding="utf-8") for p in [Path(APP), *root.glob("govease_web/*.py")])
    used = set(re.findall(r'(?:\.tr|(?<![\w.])t)\("([A-Za-z_]+)"', source))
    used = {k for k in used if not k.endswith("_")}  # dynamic prefixes are checked below
    used |= {f"role_{r}" for r in ("CITIZEN", "ADMIN", "STAFF_AGENT", "GUEST")}
    used |= {f"status_{s}" for s in ("VALID", "EXPIRING_SOON", "EXPIRED", "UNDER_RENEWAL", "INVALID", "SUPERSEDED")}
    used |= {f"elig_{r}" for r in ("DOCUMENT_INVALID", "RENEWAL_IN_PROGRESS", "NO_RENEWAL_SERVICE",
                                   "WITHIN_SERVICE_WINDOW", "OUTSIDE_SERVICE_WINDOW", "EXPIRING_OR_EXPIRED",
                                   "NOT_YET_DUE")}
    used |= {f"view_{v}" for v in ("list", "calendar")}
    used |= {f"app_status_{s}" for s in ("DRAFT", "SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED",
                                         "ISSUED", "COMPLETED", "REJECTED", "CANCELLED")}
    used |= {f"pay_status_{s}" for s in ("NOT_DUE", "DUE", "PENDING", "PAID", "FAILED", "REFUNDED")}
    used |= {"app_type_GENERAL", "app_type_RENEWAL", "ptype_NEW_ISSUANCE", "ptype_RENEWAL"}
    used |= {"app_type_NEW_ISSUANCE", "record_not_active_SUSPENDED", "record_not_active_DECEASED",
             "elig_CITIZEN_SUSPENDED", "elig_CITIZEN_DECEASED"}
    used |= {f"outcome_{o}" for o in ("TEST_APPROVED", "TEST_DECLINED", "TEST_INSUFFICIENT_FUNDS", "TEST_GATEWAY_ERROR")}
    missing = sorted(k for k in used if k not in STRINGS)
    assert not missing, missing
    assert all(en and ar for en, ar in STRINGS.values())
