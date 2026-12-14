"""Operator scripts of the authentication module, against mocked AWS: linking the existing workshop
citizens, demonstration staff accounts with forced password change, and the user listing."""
import importlib.util
import json
import sys
from pathlib import Path

import boto3
import pytest

import handler as lambda_handler
from conftest import PASSWORD, REGION, ctx, staff_user, token_for, web_call
from govease_core import identity

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
LEGACY = [{"citizen_id": "CIT-01", "name": "Aisha Synthetic", "contact": "aisha@example.com", "language": "ar"},
          {"citizen_id": "CIT-02", "name": "David Synth", "contact": "david@example.com", "language": "en"},
          {"citizen_id": "CIT-03", "name": "Omar Synthe", "contact": "omar@example.com", "language": "ar"},
          {"citizen_id": "CIT-04", "name": "Maryam Synthetic Dm", "contact": "maryam@example.com", "language": "en"}]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def legacy(cognito):
    ddb = cognito.ddb
    ddb.create_table(TableName="workshop-govease-citizens", BillingMode="PAY_PER_REQUEST",
                     AttributeDefinitions=[{"AttributeName": "citizen_id", "AttributeType": "S"}],
                     KeySchema=[{"AttributeName": "citizen_id", "KeyType": "HASH"}])
    for row in LEGACY:
        ddb.Table("workshop-govease-citizens").put_item(Item=row)
    cognito.ssm.put_parameter(Name="/app/workshop/govease/citizens-table", Value="workshop-govease-citizens",
                              Type="String")
    idp = cognito.idp
    for email in ("aisha@example.com", "david@example.com"):  # confirmed, verified
        idp.admin_create_user(UserPoolId=cognito.pool_id, Username=email, MessageAction="SUPPRESS",
                              UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])
        idp.admin_set_user_password(UserPoolId=cognito.pool_id, Username=email, Password=PASSWORD, Permanent=True)
    # Omar's account exists but the email is not verified: no link.
    idp.admin_create_user(UserPoolId=cognito.pool_id, Username="omar@example.com", MessageAction="SUPPRESS",
                          UserAttributes=[{"Name": "email", "Value": "omar@example.com"}])
    idp.admin_set_user_password(UserPoolId=cognito.pool_id, Username="omar@example.com", Password=PASSWORD, Permanent=True)
    cognito.legacy_rows = lambda: ddb.Table("workshop-govease-citizens").scan()["Items"]
    return cognito


def test_existing_citizens_are_linked_only_after_identity_verification(legacy):
    link = _load("link_existing_citizens")
    dry = link.run(apply=False)
    assert dry[0].startswith("CIT-01: would import citizen record; would link to verified account")
    assert not legacy.records.scan()["Items"]  # dry run writes nothing
    out = link.run(apply=True)
    assert "CIT-01: citizen record imported; linked to verified account" in out[0]
    assert "CIT-02: citizen record imported; linked to verified account" in out[1]
    assert "CIT-03: citizen record imported; not linked (no confirmed account with this verified email" in out[2]
    assert "CIT-04: citizen record imported; not linked" in out[3]
    assert sorted(legacy.legacy_rows(), key=lambda r: r["citizen_id"]) == LEGACY  # source table unchanged
    again = link.run(apply=True)
    assert all("citizen record exists" in line for line in again)
    assert "already linked to user" in again[0] and "already linked to user" in again[1]
    users = [i for i in legacy.records.scan()["Items"] if i["pk"].startswith("USER#")]
    assert sorted((u["citizen_id"], u["role"]) for u in users) == [("CIT-01", "CITIZEN"), ("CIT-02", "CITIZEN")]
    # The linked citizen signs in and sees their own existing record; another citizen does not.
    aisha = token_for(legacy, "aisha@example.com")
    profile = web_call("get_my_profile", aisha)
    assert (profile["role"], profile["citizen"]["citizen_id"], profile["citizen"]["preferred_language"]) == \
           ("CITIZEN", "CIT-01", "ar")
    assert web_call("get_citizen", aisha, citizen_id="CIT-02")["error"] == "FORBIDDEN"
    assert web_call("list_staff", aisha)["error"] == "FORBIDDEN"


def test_unlinked_existing_citizen_is_linked_when_they_sign_up_with_the_same_verified_email(legacy):
    _load("link_existing_citizens").run(apply=True)
    original = identity.verify
    identity.verify = lambda token: identity.Identity(sub="maryam-sub", username="maryam@example.com", attributes={
        "sub": "maryam-sub", "email": "maryam@example.com", "email_verified": "true", "name": "Maryam"})
    try:
        out = lambda_handler.handler({"access_token": "t", "national_id": "784199912345678"}, ctx("complete_registration"))
        again = lambda_handler.handler({"access_token": "t"}, ctx("complete_registration"))
    finally:
        identity.verify = original
    assert out["linked_existing_record"] is True and out["citizen"]["citizen_id"] == "CIT-04"
    assert again["error"] == "CONFLICT"  # one account per person
    citizens = [i for i in legacy.records.scan()["Items"] if i["pk"].startswith("CITIZEN#")]
    assert len(citizens) == 4  # no duplicate citizen record


def test_demo_staff_accounts_are_created_once_with_forced_password_change(legacy, tmp_path, monkeypatch):
    monkeypatch.setenv("GOVEASE_SECRETS_DIR", str(tmp_path))
    demo = _load("create_demo_staff")
    assert all("would create" in line for line in demo.run(apply=False))
    first = demo.run(apply=True)
    import re
    assert [re.search(r"GovEase profile (\w+) STF-\d{4}", line).group(1) for line in first] == [
        "ADMIN", "STAFF_AGENT", "STAFF_AGENT", "STAFF_AGENT"]
    assert all("FORCE_CHANGE_PASSWORD" in line for line in first)
    second = demo.run(apply=True)
    assert all("not changed" in line for line in second)  # no duplicates
    users = legacy.idp.list_users(UserPoolId=legacy.pool_id, Filter='email ^= "govease."')["Users"]
    assert len(users) == 4 and {u["UserStatus"] for u in users} == {"FORCE_CHANGE_PASSWORD"}
    lines = (tmp_path / "demo-temporary-passwords.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    email, password = lines[1].split("\t")[1:3]
    assert len(password) == 16 and any(c.isupper() for c in password) and any(c.isdigit() for c in password)
    assert password not in "\n".join(first)  # never printed
    challenge = legacy.idp.initiate_auth(ClientId=legacy.client_id, AuthFlow="USER_PASSWORD_AUTH",
                                         AuthParameters={"USERNAME": email, "PASSWORD": password})
    assert challenge["ChallengeName"] == "NEW_PASSWORD_REQUIRED" and "AuthenticationResult" not in challenge
    profiles = {u["email"]: u for u in legacy.records.scan()["Items"] if u["pk"].startswith("USER#")}
    assert profiles["govease.staff1.demo@example.com"]["department"] == "Civil Registry"
    assert profiles["govease.admin.demo@example.com"]["staff_id"].startswith("STF-")


def test_user_listing_shows_roles_and_statuses_without_secrets(legacy, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GOVEASE_SECRETS_DIR", str(tmp_path))
    _load("link_existing_citizens").run(apply=True)
    _load("create_demo_staff").run(apply=True)
    listing = _load("list_users")
    assert listing.main(as_json=True) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    by_name = {r["username"]: r for r in rows}
    assert by_name["govease.admin.demo@example.com"]["role"] == "ADMIN"
    assert by_name["govease.staff2.demo@example.com"]["sign_in_status"] == "FORCE_CHANGE_PASSWORD"
    assert (by_name["aisha@example.com"]["role"], by_name["aisha@example.com"]["citizen_id"]) == ("CITIZEN", "CIT-01")
    assert by_name["omar@example.com"]["role"].startswith("NONE")
    assert set(rows[0]) == {"user_id", "username", "role", "account_status", "sign_in_status", "enabled", "staff_id",
                            "citizen_id"}
    secrets = (tmp_path / "demo-temporary-passwords.txt").read_text(encoding="utf-8").split("\t")[2::3]
    text = json.dumps(rows)
    assert PASSWORD not in text and not any(s in text for s in secrets)
    assert listing.main(as_json=False) == 0
    assert "users" in capsys.readouterr().out


def test_staff_admin_rbac_after_setup(legacy, tmp_path, monkeypatch):
    """Public registration creates citizens only; staff and admin accounts come from administrators."""
    monkeypatch.setenv("GOVEASE_SECRETS_DIR", str(tmp_path))
    _load("create_demo_staff").run(apply=True)
    admin_sub = staff_user(legacy, "ops-admin@example.com", "ADMIN")
    admin = token_for(legacy, "ops-admin@example.com")
    staff = web_call("list_staff", admin)["staff"]
    assert {s["email"] for s in staff} >= {"govease.staff1.demo@example.com", "govease.admin.demo@example.com"}
    staff1 = next(s for s in staff if s["email"] == "govease.staff1.demo@example.com")
    assert web_call("update_user", admin, user_id=staff1["user_id"], status="DISABLED")["status"] == "DISABLED"
    assert web_call("update_user", admin, user_id=admin_sub, status="DISABLED")["error"] == "FORBIDDEN"  # not self
