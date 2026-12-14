"""Shared fixtures: moto-backed DynamoDB and SSM with the workshop table shapes.

GOVEASE_TEST_STORAGE=local runs every test with the SQLite storage (GOVEASE_STORAGE_MODE=local) instead
of DynamoDB. The GovEase tables are then served by the local store through a boto3-style table facade,
so tests that inspect tables directly work unchanged; other AWS services stay mocked by moto.
"""
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lambda_functions" / "govease"))
sys.path.insert(0, str(ROOT / "app" / "GovEaseAgent"))
sys.path.insert(0, str(ROOT / "web-ui"))

from govease_core import common, config, documents, identity, repository  # noqa: E402
import handler as lambda_handler  # noqa: E402

REGION = "us-west-2"
FIXED_NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
LEGACY_APP = {"application_id": "APP-CIT-01-SVC-ID-RENEW", "citizen_id": "CIT-01",
              "service_id": "SVC-ID-RENEW", "status": "SUBMITTED"}
SERVICES = [
    {"service_id": "SVC-ID-RENEW", "name": "National ID Renewal", "fee": Decimal("100"), "timeline_days": 5},
    {"service_id": "SVC-LICENSE-RENEW", "name": "Business License Renewal", "fee": "AED 500", "timeline_days": 10},
    {"service_id": "SVC-ADDRESS-CHANGE", "name": "Address Change", "fee": Decimal("0"), "timeline_days": 2},
]


TEST_STORAGE = os.environ.get("GOVEASE_TEST_STORAGE", "aws").strip().lower()


class LocalTable:
    """The subset of the boto3 DynamoDB Table API that the tests use, over the local SQLite store."""

    def __init__(self, store, name):
        self.store, self.name = store, name

    def _guard(self, operation, fn):
        from botocore.exceptions import ClientError
        from govease_core.local_store import ConditionFailed
        try:
            return fn()
        except ConditionFailed:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": "The conditional request failed"}}, operation) from None

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None, ExpressionAttributeValues=None,
                 **_):
        self._guard("PutItem", lambda: self.store.put(self.name, Item, ConditionExpression, ExpressionAttributeNames,
                                                      ExpressionAttributeValues))
        return {}

    def get_item(self, Key, **_):
        item = self.store.get(self.name, Key)
        return {"Item": item} if item else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, ExpressionAttributeNames=None,
                    ConditionExpression=None, **_):
        new = self._guard("UpdateItem", lambda: self.store.update(
            self.name, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues, ConditionExpression))
        return {"Attributes": new}

    def delete_item(self, Key, **_):
        self.store.delete(self.name, Key)
        return {}

    def scan(self, Select=None, **_):
        items = self.store.scan(self.name)
        return {"Count": len(items)} if Select == "COUNT" else {"Items": items, "Count": len(items)}

    def query(self, KeyConditionExpression, ExpressionAttributeValues=None, ExpressionAttributeNames=None,
              IndexName=None, **_):
        from govease_core.local_store import evaluate_condition
        items = [i for i in self.store.scan(self.name)
                 if (not IndexName or (isinstance(i.get(f"{IndexName}pk"), str) and isinstance(i.get(f"{IndexName}sk"), str)))
                 and evaluate_condition(KeyConditionExpression, i, ExpressionAttributeNames, ExpressionAttributeValues)]
        return {"Items": items, "Count": len(items)}


def stored_setting(env, name):
    """A portal-editable setting as stored by the selected storage mode (SSM in aws mode)."""
    if TEST_STORAGE == "local":
        return repository.local_store().get_setting(name)
    return env.ssm.get_parameter(Name=f"/app/workshop/govease/{name}")["Parameter"]["Value"]


class LocalResource:
    def __init__(self, real, store):
        self._real, self._store = real, store
        self.meta = real.meta

    def Table(self, name):  # noqa: N802 - boto3 API name
        from govease_core.local_store import TABLE_KEYS
        return LocalTable(self._store, name) if name in TABLE_KEYS else self._real.Table(name)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _create_records_table(ddb, name):
    attrs = ["pk", "sk", "gsi1pk", "gsi1sk", "gsi2pk", "gsi2sk", "gsi3pk", "gsi3sk"]
    ddb.create_table(
        TableName=name, BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in attrs],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[
            {"IndexName": f"gsi{i}", "Projection": {"ProjectionType": "ALL"},
             "KeySchema": [{"AttributeName": f"gsi{i}pk", "KeyType": "HASH"},
                           {"AttributeName": f"gsi{i}sk", "KeyType": "RANGE"}]}
            for i in (1, 2, 3)])


@pytest.fixture
def aws(monkeypatch, tmp_path):
    for k in ("SERVICES_TABLE", "APPLICATIONS_TABLE", "DOCUMENTS_BUCKET", "RECORDS_TABLE", "LEGACY_OPEN_ACCESS",
              "COGNITO_USER_POOL_ID", "COGNITO_WEB_CLIENT_ID", "DOCUMENT_TYPES_JSON", "MAX_UPLOAD_BYTES",
              "EXPIRING_SOON_DAYS", "EXPIRY_WARNING_DAYS", "RENEWAL_REMINDER_DAYS", "SERVICE_DATA_IS_DEMO",
              "RENEWAL_SETTINGS_JSON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setattr(common, "utcnow", lambda: FIXED_NOW)
    for k in ("GOVEASE_STORAGE_MODE", "GOVEASE_AUTH_MODE", "GOVEASE_FILE_STORE", "GOVEASE_LOCAL_DB",
              "GOVEASE_LOCAL_DIR", "GOVEASE_LOCAL_SSM"):
        monkeypatch.delenv(k, raising=False)
    if TEST_STORAGE == "local":
        monkeypatch.setenv("GOVEASE_STORAGE_MODE", "local")
        monkeypatch.setenv("GOVEASE_LOCAL_DIR", str(tmp_path / "govease-local"))
        monkeypatch.setenv("GOVEASE_FILE_STORE", "s3")      # files stay in (mocked) S3 for these tests
        monkeypatch.setenv("GOVEASE_LOCAL_SSM", "read")     # tests configure settings through (mocked) SSM
    with mock_aws():
        config.reset()
        repository.reset()
        identity.reset()
        documents.reset()
        lambda_handler._translate.cache_clear()
        if TEST_STORAGE == "local":
            repository.local_store().initialize()
            original = boto3.resource

            def resource(*args, **kwargs):
                real = original(*args, **kwargs)
                name = args[0] if args else kwargs.get("service_name")
                return LocalResource(real, repository.local_store()) if name == "dynamodb" else real
            monkeypatch.setattr(boto3, "resource", resource)
        ddb = boto3.resource("dynamodb", region_name=REGION)
        ddb.create_table(TableName="workshop-govease-services", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "service_id", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "service_id", "KeyType": "HASH"}])
        ddb.create_table(TableName="workshop-govease-applications", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "application_id", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "application_id", "KeyType": "HASH"}])
        boto3.client("s3", region_name=REGION).create_bucket(
            Bucket="workshop-govease-docs", CreateBucketConfiguration={"LocationConstraint": REGION})
        for s in SERVICES:
            ddb.Table("workshop-govease-services").put_item(Item=s)
        ddb.Table("workshop-govease-applications").put_item(Item=dict(LEGACY_APP))
        ssm = boto3.client("ssm", region_name=REGION)
        for name, value in (("services-table", "workshop-govease-services"),
                            ("applications-table", "workshop-govease-applications"),
                            ("documents-bucket", "workshop-govease-docs")):
            ssm.put_parameter(Name=f"/app/workshop/govease/{name}", Value=value, Type="String")
        yield SimpleNamespace(ddb=ddb, ssm=ssm)
        config.reset()
        repository.reset()
        documents.reset()


@pytest.fixture
def env(aws):
    """Full environment including the new records table."""
    _create_records_table(aws.ddb.meta.client, "workshop-govease-records")
    aws.ssm.put_parameter(Name="/app/workshop/govease/records-table", Value="workshop-govease-records", Type="String")
    config.reset()
    aws.records = aws.ddb.Table("workshop-govease-records")
    return aws


PASSWORD = "Demo@1234"


@pytest.fixture
def cognito(env):
    """A user pool and public web client like workshop-gateway-auth / workshop-web, wired into the Lambda."""
    idp = boto3.client("cognito-idp", region_name=REGION)
    pool_id = idp.create_user_pool(
        PoolName="workshop-gateway-auth", AutoVerifiedAttributes=["email"],
        Policies={"PasswordPolicy": {"MinimumLength": 8, "RequireUppercase": True, "RequireLowercase": True,
                                     "RequireNumbers": True, "RequireSymbols": True}})["UserPool"]["Id"]
    client_id = idp.create_user_pool_client(
        UserPoolId=pool_id, ClientName="workshop-web",
        ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])["UserPoolClient"]["ClientId"]
    env.ssm.put_parameter(Name="/app/workshop/govease/cognito-user-pool-id", Value=pool_id, Type="String")
    env.ssm.put_parameter(Name="/app/workshop/govease/web-client-id", Value=client_id, Type="String")
    config.reset()
    env.idp, env.pool_id, env.client_id = idp, pool_id, client_id
    return env


def registration_form(**overrides):
    form = {"full_name": "Alice Example", "citizen_id": "784-1990-1234567-1", "email": "alice@example.com",
            "phone": "+971 50 123 4567", "preferred_language": "en", "password": PASSWORD,
            "confirm_password": PASSWORD}
    form.update(overrides)
    return form


def sign_up_verified(env, **overrides):
    """Sign up through the web auth module, confirm, and mark the email verified like Cognito does."""
    from govease_web.auth import CognitoAuth
    form = registration_form(**overrides)
    auth = CognitoAuth(env.client_id, REGION)
    assert auth.sign_up(form).ok
    assert auth.confirm_sign_up(form["email"], "123456").ok
    env.idp.admin_update_user_attributes(UserPoolId=env.pool_id, Username=form["email"].lower(),
                                         UserAttributes=[{"Name": "email_verified", "Value": "true"}])
    return form


def token_for(env, email, password=PASSWORD):
    return env.idp.initiate_auth(ClientId=env.client_id, AuthFlow="USER_PASSWORD_AUTH",
                                 AuthParameters={"USERNAME": email, "PASSWORD": password}
                                 )["AuthenticationResult"]["AccessToken"]


def staff_user(env, email, role, password=PASSWORD, department=None, name=None):
    """Create a Cognito user plus a backend user record with an elevated role (operator path)."""
    env.idp.admin_create_user(UserPoolId=env.pool_id, Username=email, MessageAction="SUPPRESS",
                              UserAttributes=[{"Name": "email", "Value": email},
                                              {"Name": "email_verified", "Value": "true"}])
    env.idp.admin_set_user_password(UserPoolId=env.pool_id, Username=email, Password=password, Permanent=True)
    sub = next(a["Value"] for a in env.idp.admin_get_user(UserPoolId=env.pool_id, Username=email)["UserAttributes"]
               if a["Name"] == "sub")
    item = {"pk": f"USER#{sub}", "sk": "META", "user_id": sub, "role": role, "status": "ACTIVE",
            "email": email, "version": 1, "gsi2pk": f"ROLE#{role}", "gsi2sk": email}
    if department:
        item["department"] = department
    if name:
        item["full_name"] = name
    env.records.put_item(Item=item)
    return sub


def web_call(tool, token=None, **args):
    """Call the Lambda the way the web app does: with an access token, not an actor id."""
    if token is not None:
        args["access_token"] = token
    return lambda_handler.handler(args, ctx(tool))


class FakeAgent:
    """Records what the web app sends to the agent runtime."""

    def __init__(self):
        self.calls = []

    def invoke(self, prompt, actor_id, session_id, document_key=None, mode="citizen", language="en"):
        self.calls.append({"prompt": prompt, "actor_id": actor_id, "session_id": session_id,
                           "document_key": document_key, "mode": mode, "language": language})
        return f"echo: {prompt}"


def s3_uploader(upload, data):
    """Stands in for the browser-free presigned POST: writes exactly the key the backend chose."""
    boto3.client("s3", region_name=REGION).put_object(Bucket=upload["bucket"], Key=upload["document_key"], Body=data,
                                                      ContentType=upload["content_type"])
    return None


def in_process_backend():
    from govease_web.backend import Backend
    return Backend("workshop-govease-tools", REGION, uploader=s3_uploader,
                   invoker=lambda tool, payload: lambda_handler.handler(dict(payload), ctx(tool)))


@pytest.fixture
def web(cognito, monkeypatch):
    """The Streamlit app wired to moto Cognito/DynamoDB/S3, the in-process Lambda and a fake agent."""
    from fake_textract import FakeTextract
    from govease_web import factory
    from govease_web.admin_ops import CognitoAdmin
    from govease_web.auth import CognitoAuth
    agent = FakeAgent()
    textract = FakeTextract()
    monkeypatch.setattr(documents, "_textract", lambda: textract)
    settings = {"client_id": cognito.client_id, "runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:1:runtime/x",
                "user_pool_id": cognito.pool_id, "tools_function": "workshop-govease-tools"}
    monkeypatch.setattr(factory, "load_config", lambda: dict(settings))
    monkeypatch.setattr(factory, "make_cognito", lambda c: CognitoAuth(c["client_id"], REGION))
    monkeypatch.setattr(factory, "make_backend", lambda c: in_process_backend())
    monkeypatch.setattr(factory, "make_admin", lambda c: CognitoAdmin(REGION, c["user_pool_id"]))
    monkeypatch.setattr(factory, "make_agent", lambda c: agent)
    cognito.agent, cognito.textract = agent, textract
    return cognito


def issue_document(caller, application_id, citizen_id, number, expiry="2031-12-11", issue="2026-12-12",
                   authority="Synthetic Issuing Authority (demo)", purpose="ISSUED", document_type=None):
    """Upload a demonstration record as the issued document and register it.

    caller(tool, **args) calls the Lambda as the acting person, e.g.
    lambda tool, **a: web_as("staff-sub", tool, **a)  or  lambda tool, **a: web_call(tool, token, **a).
    Returns (registration result, upload slot).
    """
    import hashlib
    sys.path.insert(0, str(ROOT / "scripts"))
    from make_synthetic_documents import demo_issued_document
    data = demo_issued_document(document_type or "NATIONAL_ID", number, "Alice Example", issue, expiry, authority)
    slot = caller("create_document_upload", file_name=f"{number}.pdf", content_type="application/pdf",
                  size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose=purpose,
                  citizen_id=citizen_id)
    assert "error" not in slot, slot
    boto3.client("s3", region_name=REGION).put_object(Bucket=slot["bucket"], Key=slot["document_key"], Body=data)
    assert caller("verify_supporting_upload", upload_id=slot["upload_id"])["status"] == "VERIFIED"
    tool = "register_issued_document" if purpose == "ISSUED" else "submit_external_document"
    args = dict(application_id=application_id, upload_id=slot["upload_id"], document_number=number, issue_date=issue,
                expiry_date=expiry, issuing_authority=authority)
    if document_type and purpose == "ISSUED":
        args["document_type"] = document_type
    return caller(tool, **args), slot


def web_as(actor_id, tool, **args):
    """Call the Lambda as a person signed in to a portal (WEB channel) with a fixed user id.

    Token verification itself is covered in test_backend_auth.py; here it is replaced so tests can
    use the readable ids of the people fixture (admin-sub, staff-sub, ...).
    """
    original = identity.verify
    identity.verify = lambda token: identity.Identity(sub=actor_id, username=actor_id,
                                                      attributes={"sub": actor_id, "email_verified": "true"})
    try:
        return lambda_handler.handler({**args, "access_token": "test-token"}, ctx(tool))
    finally:
        identity.verify = original


def ctx(tool):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": f"govease___{tool}"}))


def call(tool, actor=None, **args):
    """Call the Lambda as the AI agent through the Gateway. Agent writes wait for the person's
    confirmation; this helper confirms them as that person (see agent_call for the raw reply)."""
    out = agent_call(tool, actor, **args)
    if isinstance(out, dict) and out.get("confirmation_required"):
        return web_as(actor, "confirm_agent_action", action_id=out["action_id"])
    return out


def agent_call(tool, actor=None, **args):
    if actor is not None:
        args["actor_id"] = actor
    return lambda_handler.handler(args, ctx(tool))


@pytest.fixture
def people(env):
    """An admin, a staff agent and two registered citizens."""
    records = env.records
    for uid, role in (("admin-sub", "ADMIN"), ("staff-sub", "STAFF_AGENT"), ("staff2-sub", "STAFF_AGENT")):
        records.put_item(Item={"pk": f"USER#{uid}", "sk": "META", "user_id": uid, "role": role,
                               "status": "ACTIVE", "email": f"{uid}@example.com", "version": 1})
    alice = call("register_citizen", "alice-sub", full_name="Alice Example", national_id="784199012345671",
                 date_of_birth="1990-05-01", email="alice@example.com", phone="+971 50 123 4567")
    bob = call("register_citizen", "bob-sub", full_name="Bob Example", national_id="784198512345672",
               date_of_birth="1985-01-20", email="bob@example.com")
    return SimpleNamespace(alice=alice["citizen"]["citizen_id"], bob=bob["citizen"]["citizen_id"])
