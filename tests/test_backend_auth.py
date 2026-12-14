"""Backend authentication and authorization for web requests (token-verified)."""
import base64
import json

import boto3
from conftest import REGION, call, sign_up_verified, staff_user, token_for, web_call


def _register(env, **overrides):
    form = sign_up_verified(env, **overrides)
    token = token_for(env, form["email"])
    result = web_call("complete_registration", token)
    assert "error" not in result, result
    return form, token, result["citizen"]["citizen_id"]


def test_registration_creates_citizen_from_verified_account(cognito):
    form, token, citizen_id = _register(cognito, preferred_language="ar")
    profile = web_call("get_my_profile", token)
    assert profile["role"] == "CITIZEN"
    assert profile["citizen"]["national_id"] == "784-1990-1234567-1"
    assert profile["citizen"]["preferred_language"] == "ar"
    assert profile["citizen"]["email"] == form["email"]
    # A second completion is refused.
    assert web_call("complete_registration", token)["error"] == "CONFLICT"


def test_registration_requires_verified_email(cognito):
    from govease_web.auth import CognitoAuth
    form = {"full_name": "Eve", "citizen_id": "EVE-12345", "email": "eve@example.com", "phone": "+971500000000",
            "preferred_language": "en", "password": "Demo@1234", "confirm_password": "Demo@1234"}
    auth = CognitoAuth(cognito.client_id, REGION)
    assert auth.sign_up(form).ok and auth.confirm_sign_up(form["email"], "1").ok  # email_verified not set
    token = token_for(cognito, form["email"])
    assert web_call("complete_registration", token)["error"] == "FORBIDDEN"
    # The web channel cannot bypass verification through register_citizen either.
    assert web_call("register_citizen", token, full_name="Eve", national_id="EVE-12345",
                    email="eve@example.com")["error"] == "FORBIDDEN"
    assert web_call("get_my_profile", token)["role"] == "GUEST"


def test_duplicate_citizen_id_is_rejected(cognito):
    _register(cognito)
    sign_up_verified(cognito, email="mallory@example.com")  # same citizen ID as Alice
    token = token_for(cognito, "mallory@example.com")
    assert web_call("complete_registration", token)["error"] == "CONFLICT"
    assert web_call("get_my_profile", token)["role"] == "GUEST"


def test_public_registration_cannot_choose_a_role(cognito):
    form = sign_up_verified(cognito)
    token = token_for(cognito, form["email"])
    result = web_call("complete_registration", token, role="ADMIN")
    assert result["error"] == "VALIDATION_ERROR"  # unknown argument, rejected
    assert web_call("complete_registration", token)["user"]["role"] == "CITIZEN"
    assert web_call("create_user", token, user_id="x", email="x@example.com", role="ADMIN")["error"] == "FORBIDDEN"
    assert web_call("update_user", token, user_id=web_call("get_my_profile", token)["actor_id"],
                    role="ADMIN")["error"] == "FORBIDDEN"


def test_token_identity_overrides_forged_actor_id(cognito):
    _, alice_token, _ = _register(cognito)
    admin_sub = staff_user(cognito, "admin@example.com", "ADMIN")
    # Alice claims to be the admin; the token wins.
    assert web_call("list_users", alice_token, actor_id=admin_sub)["error"] == "FORBIDDEN"
    assert web_call("get_my_profile", alice_token, actor_id=admin_sub)["role"] == "CITIZEN"


def test_invalid_tokens_are_rejected(cognito):
    _, token, _ = _register(cognito)
    assert web_call("get_my_profile", "not-a-jwt")["error"] == "UNAUTHENTICATED"
    header, payload, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    for change in ({"client_id": "other-client"}, {"iss": "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_evil"},
                   {"token_use": "id"}):
        forged = base64.urlsafe_b64encode(json.dumps({**claims, **change}).encode()).decode().rstrip("=")
        assert web_call("get_my_profile", f"{header}.{forged}.{sig}")["error"] == "UNAUTHENTICATED"
    # After global sign-out the token no longer works.
    boto3.client("cognito-idp", region_name=REGION).global_sign_out(AccessToken=token)
    assert web_call("list_documents", token)["error"] == "UNAUTHENTICATED"


def test_token_from_another_client_is_rejected(cognito):
    other = cognito.idp.create_user_pool_client(UserPoolId=cognito.pool_id, ClientName="other",
                                                ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]
    form = sign_up_verified(cognito)
    token = cognito.idp.initiate_auth(ClientId=other["ClientId"], AuthFlow="USER_PASSWORD_AUTH",
                                      AuthParameters={"USERNAME": form["email"], "PASSWORD": form["password"]}
                                      )["AuthenticationResult"]["AccessToken"]
    assert web_call("get_my_profile", token)["error"] == "UNAUTHENTICATED"


def test_web_auth_not_configured_fails_closed(env):
    assert web_call("get_my_profile", "a.b.c")["error"] == "NOT_CONFIGURED"


def test_citizens_only_see_their_own_records(cognito):
    _, alice, alice_cid = _register(cognito)
    _, bob, bob_cid = _register(cognito, email="bob@example.com", citizen_id="BOB-0000001", full_name="Bob")
    doc = web_call("add_document", alice, document_type="PASSPORT", document_number="P123", issue_date="2020-01-01",
                   expiry_date="2030-01-01")
    app = web_call("submit_application", alice, service_type="SVC-ID-RENEW", form_data={}, citizen_id=bob_cid)
    assert app["status"] == "SUBMITTED"
    staff_user(cognito, "approver@example.com", "ADMIN")
    approver = token_for(cognito, "approver@example.com")
    for decision in ("START_REVIEW", "APPROVE"):
        assert "error" not in web_call("decide_application", approver, application_id=app["application_id"],
                                       decision=decision)
    pay = web_call("record_payment", alice, application_id=app["application_id"], amount=100, method="CARD")
    # Alice sees her own records (the application was bound to her, not Bob).
    assert [d["document_id"] for d in web_call("list_documents", alice)["documents"]] == [doc["document_id"]]
    assert [p["payment_id"] for p in web_call("list_payments", alice)["payments"]] == [pay["payment_id"]]
    assert web_call("check_status", alice, application_id=app["application_id"])["citizen_id"] == alice_cid
    # Bob cannot read any of it, by citizen or by application.
    for tool, args in (("list_documents", {"citizen_id": alice_cid}), ("list_payments", {"citizen_id": alice_cid}),
                       ("list_payments", {"application_id": app["application_id"]}),
                       ("list_applications", {"citizen_id": alice_cid}),
                       ("check_status", {"application_id": app["application_id"]}),
                       ("get_citizen", {"citizen_id": alice_cid}),
                       ("start_renewal", {"document_id": doc["document_id"]})):
        assert web_call(tool, bob, **args)["error"] == "FORBIDDEN", tool
    assert web_call("list_payments", bob)["payments"] == []


def test_admin_manages_staff_and_records(cognito):
    _, alice, alice_cid = _register(cognito)
    staff_user(cognito, "admin@example.com", "ADMIN")
    admin_token = token_for(cognito, "admin@example.com")
    staff_sub = staff_user(cognito, "agent@example.com", "STAFF_AGENT")
    staff_token = token_for(cognito, "agent@example.com")
    assert [u["email"] for u in web_call("list_users", admin_token)["users"]] == ["agent@example.com"]
    assert web_call("list_users", staff_token)["error"] == "FORBIDDEN"
    assert web_call("list_users", alice)["error"] == "FORBIDDEN"
    assert web_call("list_citizens", staff_token)["citizens"] == []  # no work for this staff agent yet
    app = web_call("submit_application", alice, service_type="SVC-ADDRESS-CHANGE", form_data={}, citizen_id=alice_cid)
    web_call("assign_task", admin_token, application_id=app["application_id"], assignee_id=staff_sub)
    assert [c["citizen_id"] for c in web_call("list_citizens", staff_token)["citizens"]] == [alice_cid]
    assert web_call("list_citizens", alice)["error"] == "FORBIDDEN"
    doc = web_call("add_document", alice, document_type="PASSPORT", document_number="P1", issue_date="2020-01-01",
                   expiry_date="2030-01-01")
    assert web_call("update_document_status", staff_token, document_id=doc["document_id"],
                    status="REVOKED")["error"] == "FORBIDDEN"
    assert web_call("update_document_status", admin_token, document_id=doc["document_id"], status="REVOKED",
                    reason="Reported stolen")["status"] == "REVOKED"
    # Disable the staff account: the backend refuses it from then on.
    assert web_call("update_user", admin_token, user_id=staff_sub, status="DISABLED")["status"] == "DISABLED"
    assert web_call("list_my_tasks", staff_token)["error"] == "FORBIDDEN"
    assert web_call("get_my_profile", staff_token)["status"] == "DISABLED"


def test_resolve_login_by_citizen_id(cognito):
    form, _, _ = _register(cognito)
    assert web_call("resolve_login", identifier="784-1990-1234567-1")["username"] == form["email"]
    assert web_call("resolve_login", identifier="784-1990-1234567-1".lower())["username"] == form["email"]
    assert web_call("resolve_login", identifier="Alice@Example.com")["username"] == "alice@example.com"
    assert web_call("resolve_login", identifier="UNKNOWN-123")["username"] is None
    assert web_call("resolve_login", identifier="bad id;--")["username"] is None


def test_web_only_tools_are_not_published_to_the_agent():
    from pathlib import Path
    spec = json.loads((Path(__file__).resolve().parents[1] / "tool_specs" / "govease.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in spec}
    assert not names & {"resolve_login", "complete_registration"}
    assert not any("access_token" in t["inputSchema"]["properties"] for t in spec)


def test_agent_hook_strips_tokens():
    from actor_context import apply_actor
    tool_use = {"input": {"access_token": "stolen", "actor_id": "admin"}}
    assert apply_actor(tool_use, "alice")["input"] == {"actor_id": "alice"}


def test_agent_channel_still_works(cognito):
    """The Gateway path (actor_id set by the runtime, no token) sees the same user and rules."""
    _, token, cid = _register(cognito)
    sub = web_call("get_my_profile", token)["actor_id"]
    assert call("get_my_profile", sub)["citizen"]["citizen_id"] == cid
    assert call("lookup_service", service_type="SVC-ID-RENEW")["service_id"] == "SVC-ID-RENEW"
    assert call("list_users", sub)["error"] == "FORBIDDEN"
