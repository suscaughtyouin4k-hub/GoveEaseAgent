"""scripts/grant_admin.py against mocked AWS."""
import importlib.util
import sys
from pathlib import Path

import pytest

from conftest import PASSWORD, sign_up_verified, token_for, web_call

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load():
    spec = importlib.util.spec_from_file_location("grant_admin", SCRIPTS / "grant_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _confirmed(env, email):
    env.idp.admin_create_user(UserPoolId=env.pool_id, Username=email, MessageAction="SUPPRESS",
                              UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"},
                                              {"Name": "name", "Value": "Sonic Admin"}])
    env.idp.admin_set_user_password(UserPoolId=env.pool_id, Username=email, Password=PASSWORD, Permanent=True)


def test_existing_account_becomes_admin_once(cognito):
    grant = _load()
    email = "sonicdash92722@example.com"
    _confirmed(cognito, email)
    assert "would create an ADMIN profile" in grant.run(email, apply=False)
    assert not [i for i in cognito.records.scan()["Items"] if i["pk"].startswith("USER#")]  # dry run
    out = grant.run(email, apply=True)
    assert "is now ADMIN, staff ID STF-0001, status ACTIVE" in out
    assert "already ADMIN" in grant.run(email, apply=True)
    token = token_for(cognito, email)  # the same password still works: nothing about it changed
    profile = web_call("get_my_profile", token)
    assert profile["role"] == "ADMIN" and profile["user"]["full_name"] == "Sonic Admin"
    assert "staff" in web_call("list_staff", token)
    audits = [i for i in cognito.records.scan()["Items"] if i.get("entity_type") == "AUDIT"
              and i.get("actor_id") == "grant_admin.py"]
    assert audits and audits[0]["changes"]["role"] == "ADMIN"
    assert len(cognito.idp.list_users(UserPoolId=cognito.pool_id)["Users"]) == 1  # no second account


def test_refuses_unknown_unverified_and_citizen_accounts(cognito):
    grant = _load()
    assert "no Cognito user" in grant.run("nobody@example.com", apply=True)
    cognito.idp.admin_create_user(UserPoolId=cognito.pool_id, Username="new@example.com", MessageAction="SUPPRESS",
                                  UserAttributes=[{"Name": "email", "Value": "new@example.com"}])
    assert "must be enabled, confirmed and have a verified email" in grant.run("new@example.com", apply=True)
    form = sign_up_verified(cognito)
    web_call("complete_registration", token_for(cognito, form["email"]))
    assert "has a CITIZEN profile" in grant.run(form["email"], apply=True)
    assert web_call("get_my_profile", token_for(cognito, form["email"]))["role"] == "CITIZEN"


@pytest.mark.skipif(__import__("conftest").TEST_STORAGE == "local",
                    reason="AWS mode only: LOCAL mode always has the records store")
def test_reports_when_the_records_table_is_not_configured(cognito, monkeypatch):
    from govease_core import config
    monkeypatch.setattr(config, "get", lambda name: None if name == "records_table" else "x")
    assert _load().run("someone@example.com", apply=True).startswith("Not possible yet")


@pytest.mark.parametrize("status", ["DISABLED"])
def test_disabled_staff_profile_is_reactivated_as_admin(cognito, status):
    grant = _load()
    email = "staff@example.com"
    _confirmed(cognito, email)
    sub = next(a["Value"] for a in cognito.idp.list_users(UserPoolId=cognito.pool_id)["Users"][0]["Attributes"]
               if a["Name"] == "sub")
    cognito.records.put_item(Item={"pk": f"USER#{sub}", "sk": "META", "entity_type": "USER", "user_id": sub,
                                   "email": email, "role": "STAFF_AGENT", "status": status, "version": 1,
                                   "department": "Civil Registry", "gsi2pk": "ROLE#STAFF_AGENT", "gsi2sk": email})
    assert "would promote the existing profile to ADMIN" in grant.run(email, apply=False)
    assert "is now ADMIN" in grant.run(email, apply=True)
