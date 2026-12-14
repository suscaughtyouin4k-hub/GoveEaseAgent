"""Web authentication module: validation, Cognito flows and session lifecycle."""
import pytest

from conftest import PASSWORD, REGION, lambda_handler, registration_form, sign_up_verified
from govease_web import auth as A, flows
from govease_web.backend import Backend


def _backend():
    from conftest import ctx
    return Backend("workshop-govease-tools", REGION,
                   invoker=lambda tool, payload: lambda_handler.handler(dict(payload), ctx(tool)))


@pytest.mark.parametrize("overrides, expected", [
    ({"confirm_password": "Other@1234"}, "err_password_match"),
    ({"password": "short", "confirm_password": "short"}, "pw_length"),
    ({"password": "alllower@123", "confirm_password": "alllower@123"}, "pw_upper"),
    ({"password": "NoSymbol123", "confirm_password": "NoSymbol123"}, "pw_symbol"),
    ({"email": "not-an-email"}, "err_email"),
    ({"phone": "0501234567"}, "err_phone"),
    ({"citizen_id": "12"}, "err_citizen_id"),
    ({"preferred_language": "fr"}, "err_language"),
    ({"full_name": ""}, "err_required"),
])
def test_registration_validation(overrides, expected):
    assert expected in A.validate_registration(registration_form(**overrides))


def test_valid_registration_has_no_errors():
    assert A.validate_registration(registration_form()) == []


def test_sign_up_verify_sign_in_refresh_sign_out(cognito):
    cog = A.CognitoAuth(cognito.client_id, REGION)
    form = registration_form()
    result = cog.sign_up(form)
    assert result.ok and not result.data["confirmed"] and result.data["delivery"]
    # Unverified users cannot sign in.
    assert cog.sign_in(form["email"], PASSWORD).code == "not_confirmed"
    assert cog.confirm_sign_up(form["email"], "123456").ok
    signed = cog.sign_in(form["email"], PASSWORD)
    assert signed.ok and signed.data["AccessToken"]
    assert cog.refresh(signed.data["RefreshToken"]).ok
    cog.sign_out(signed.data["AccessToken"])
    assert cog.user_id(signed.data["AccessToken"]) is None


def test_sign_up_rejects_existing_email_and_weak_password(cognito):
    cog = A.CognitoAuth(cognito.client_id, REGION)
    assert cog.sign_up(registration_form()).ok
    assert cog.sign_up(registration_form()).code == "account_exists"
    weak = registration_form(email="weak@example.com", password="weakpass", confirm_password="weakpass")
    assert cog.sign_up(weak).code == "weak_password"


def test_wrong_password_and_unknown_user_look_the_same(cognito):
    sign_up_verified(cognito)
    cog = A.CognitoAuth(cognito.client_id, REGION)
    assert cog.sign_in("alice@example.com", "Wrong@1234").code == "invalid_credentials"
    assert cog.sign_in("nobody@example.com", PASSWORD).code == "invalid_credentials"
    # Password reset gives the same answer whether or not the account exists.
    assert cog.forgot_password("nobody@example.com").ok
    assert cog.forgot_password("alice@example.com").ok


def test_password_reset(cognito):
    sign_up_verified(cognito)
    cog = A.CognitoAuth(cognito.client_id, REGION)
    assert cog.forgot_password("alice@example.com").ok
    assert cog.confirm_forgot_password("alice@example.com", "123456", "Changed@5678").ok
    assert cog.sign_in("alice@example.com", "Changed@5678").ok


def test_sign_in_with_citizen_id_and_lockout(cognito):
    form = sign_up_verified(cognito)
    backend, cog, state = _backend(), A.CognitoAuth(cognito.client_id, REGION), {}
    assert flows.sign_in(state, cog, backend, "alice@example.com", PASSWORD) == "ok"
    assert state["profile"]["role"] == "GUEST"  # profile is created on first visit
    backend.call("complete_registration", A.access_token(state))
    flows.sign_out(state, cog)
    assert "auth" not in state

    # Citizen ID sign-in, case-insensitive.
    assert flows.sign_in(state, cog, backend, form["citizen_id"].lower(), PASSWORD) == "ok"
    assert flows.load_profile(state, backend, force=True)["role"] == "CITIZEN"
    flows.sign_out(state, cog)

    for _ in range(A.MAX_FAILED_LOGINS):
        assert flows.sign_in(state, cog, backend, form["citizen_id"], "Wrong@0000") == "invalid_credentials"
    assert flows.sign_in(state, cog, backend, "alice@example.com", PASSWORD) == "locked"


def test_new_password_challenge(cognito):
    cognito.idp.admin_create_user(UserPoolId=cognito.pool_id, Username="staff@example.com",
                                  TemporaryPassword="Temp@1234", MessageAction="SUPPRESS",
                                  UserAttributes=[{"Name": "email", "Value": "staff@example.com"}])
    backend, cog, state = _backend(), A.CognitoAuth(cognito.client_id, REGION), {}
    assert flows.sign_in(state, cog, backend, "staff@example.com", "Temp@1234") == "new_password_required"
    assert "auth" not in state
    assert flows.complete_new_password(state, cog, backend, "Fresh@1234") == "ok"
    assert state["auth"]["access_token"]


def test_session_timeouts_and_refresh(cognito):
    sign_up_verified(cognito)
    cog = A.CognitoAuth(cognito.client_id, REGION)
    tokens = cog.sign_in("alice@example.com", PASSWORD).data
    state = {}
    A.start_session(state, tokens, "sub", "sid", now=1000)
    assert flows.ensure_session(state, cog, now=1000 + 60) == "ok"
    # Keep the user active, then get close to expiry: refreshed transparently.
    for minute in range(10, 60, 10):
        A.touch(state, now=1000 + minute * 60)
    near_expiry = 1000 + 3600 - 200
    assert flows.ensure_session(state, cog, now=near_expiry) == "ok"
    assert state["auth"]["expires_at"] == near_expiry + 3600
    token = state["auth"]["access_token"]
    # Idle for more than 15 minutes: signed out and tokens revoked in Cognito.
    assert flows.ensure_session(state, cog, now=near_expiry + A.IDLE_TIMEOUT + 1) == "idle"
    assert "auth" not in state
    assert cog.user_id(token) is None


def test_absolute_session_limit():
    state = {}
    A.start_session(state, {"AccessToken": "a", "RefreshToken": "r", "ExpiresIn": 3600}, "sub", "sid", now=0)
    state["auth"]["last_activity"] = A.MAX_SESSION
    assert A.check_session(state, now=A.MAX_SESSION + 1) == "expired"


def test_sign_out_keeps_language_and_clears_everything_else():
    state = {"lang": "ar", "history": [("user", "hi")]}
    A.start_session(state, {"AccessToken": "a", "RefreshToken": "r"}, "sub", "sid")
    state["profile"] = {"role": "CITIZEN"}
    A.end_session(state)
    assert state == {"lang": "ar"}


def test_dashboard_routing():
    assert flows.dashboard_for("CITIZEN") == "citizen"
    # Staff agents and administrators are sent to the separate Administration Portal.
    assert flows.dashboard_for("STAFF_AGENT") == "staff_portal"
    assert flows.dashboard_for("ADMIN") == "staff_portal"
    assert flows.dashboard_for("GUEST") == "onboarding"
    assert flows.dashboard_for(None) == "onboarding"
