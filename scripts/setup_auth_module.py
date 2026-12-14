"""Check and set up the AWS resources the GovEase authentication and user module needs.

    python scripts/setup_auth_module.py            # check only: identity, resources, permissions
    python scripts/setup_auth_module.py --apply    # also create what is missing
    python scripts/setup_auth_module.py --apply --enable-email-verification
                                                   # also turn on Cognito email verification for sign-up

Additive and idempotent: existing tables, items, parameters, users and policies are never changed or
deleted. With --apply it creates only what is missing:
  - DynamoDB table workshop-govease-records (users, citizens, documents, ...; PITR on);
  - SSM /app/workshop/govease/records-table, cognito-user-pool-id, web-client-id, departments;
  - inline policy govease-backend-access on the tools Lambda role (the workshop role allows only plain
    DynamoDB reads and writes; the backend also needs transactions, file deletion and settings writes);
  - Lambda timeout of at least 30 seconds.
Every check that needs a permission the caller does not have is reported, not guessed.
"""
import argparse
import json
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = "us-west-2"
PREFIX = "/app/workshop/govease/"
TABLE = "workshop-govease-records"
POOL_NAME, WEB_CLIENT = "workshop-gateway-auth", "workshop-web"
FUNCTION = "workshop-govease-tools"
DEPARTMENTS = ["Civil Registry", "Licensing", "Vehicle Services"]
ROOT = Path(__file__).resolve().parents[1]


def ok(msg):
    print(f"  OK    {msg}")


def todo(msg):
    print(f"  TODO  {msg}")


def fail(msg):
    print(f"  FAIL  {msg}")


def code(exc):
    return exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__


def enable_email_verification(idp, pool: dict) -> None:
    """UpdateUserPool resets settings it is not given, so every current setting is copied and only email
    auto-verification is added. The previous settings are saved first for rollback."""
    backup = ROOT / f"cognito-pool-backup-{pool['Id']}.json"
    if not backup.exists():
        backup.write_text(json.dumps(pool, default=str, indent=2), encoding="utf-8")
    keys = ["Policies", "DeletionProtection", "LambdaConfig", "AutoVerifiedAttributes", "VerificationMessageTemplate",
            "SmsAuthenticationMessage", "UserAttributeUpdateSettings", "MfaConfiguration", "DeviceConfiguration",
            "EmailConfiguration", "SmsConfiguration", "UserPoolTags", "AdminCreateUserConfig", "UserPoolAddOns",
            "AccountRecoverySetting", "UserPoolTier"]
    update = {k: pool[k] for k in keys if k in pool}
    update["AutoVerifiedAttributes"] = sorted(set(update.get("AutoVerifiedAttributes", [])) | {"email"})
    acu = dict(update.get("AdminCreateUserConfig", {}))
    acu.pop("UnusedAccountValidityDays", None)
    update["AdminCreateUserConfig"] = acu
    update.setdefault("AccountRecoverySetting", {"RecoveryMechanisms": [{"Priority": 1, "Name": "verified_email"}]})
    idp.update_user_pool(UserPoolId=pool["Id"], **update)
    ok(f"email verification turned on (previous settings saved to {backup.name})")


def main(apply: bool, enable_verification: bool = False) -> int:
    sts = boto3.client("sts", region_name=REGION)
    me = sts.get_caller_identity()
    account = me["Account"]
    print(f"Caller {me['Arn']}  account {account}  region {REGION}  ({'apply' if apply else 'check only'})")
    ddb, ssm = boto3.client("dynamodb", region_name=REGION), boto3.client("ssm", region_name=REGION)
    idp, lam, iam = (boto3.client("cognito-idp", region_name=REGION), boto3.client("lambda", region_name=REGION),
                     boto3.client("iam"))
    problems = 0

    print("Existing data (never modified):")
    for t in ("workshop-govease-citizens", "workshop-govease-applications", "workshop-govease-services"):
        try:
            d = ddb.describe_table(TableName=t)["Table"]
            ok(f"{t}: {d['TableStatus']}, about {d.get('ItemCount')} items")
        except ClientError as exc:
            fail(f"{t}: {code(exc)}")
            problems += 1

    print("Cognito:")
    pool_id = client_id = None
    pools = [p for p in idp.list_user_pools(MaxResults=60)["UserPools"] if p["Name"] == POOL_NAME]
    if pools:
        pool_id = pools[0]["Id"]
        pool = idp.describe_user_pool(UserPoolId=pool_id)["UserPool"]
        ok(f"user pool {POOL_NAME} = {pool_id}, about {pool.get('EstimatedNumberOfUsers')} users")
        admin_only = pool.get("AdminCreateUserConfig", {}).get("AllowAdminCreateUserOnly")
        (ok if not admin_only else todo)(f"public sign-up {'allowed' if not admin_only else 'disabled'}")
        verified = "email" in (pool.get("AutoVerifiedAttributes") or [])
        if verified:
            ok("email verification on")
        elif apply and enable_verification:
            try:
                enable_email_verification(idp, pool)
            except ClientError as exc:
                fail(f"email verification could not be turned on: {code(exc)}. Ask the account owner to add "
                     "'email' to the pool's auto-verified attributes")
                problems += 1
        else:
            todo("email verification off: re-run with --apply --enable-email-verification")
        policy = pool.get("Policies", {}).get("PasswordPolicy", {})
        ok(f"password policy: min {policy.get('MinimumLength')}, upper/lower/number/symbol "
           f"{[policy.get(k) for k in ('RequireUppercase', 'RequireLowercase', 'RequireNumbers', 'RequireSymbols')]}, "
           f"temporary passwords valid {policy.get('TemporaryPasswordValidityDays')} days")
        clients = [c for c in idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]
                   if c["ClientName"] == WEB_CLIENT]
        if clients:
            client_id = clients[0]["ClientId"]
            c = idp.describe_user_pool_client(UserPoolId=pool_id, ClientId=client_id)["UserPoolClient"]
            ok(f"app client {WEB_CLIENT} = {client_id}, no secret: {'ClientSecret' not in c}, "
               f"flows {c.get('ExplicitAuthFlows')}")
        else:
            fail(f"app client {WEB_CLIENT} not found")
            problems += 1
    else:
        fail(f"user pool {POOL_NAME} not found")
        return 1

    print("Records table:")
    try:
        d = ddb.describe_table(TableName=TABLE)["Table"]
        ok(f"{TABLE} exists ({d['TableStatus']})")
    except ClientError as exc:
        if code(exc) != "ResourceNotFoundException":
            fail(f"describe {TABLE}: {code(exc)}")
            return 1
        if not apply:
            todo(f"create {TABLE}")
        else:
            try:
                attrs = [{"AttributeName": a, "AttributeType": "S"}
                         for a in ("pk", "sk", "gsi1pk", "gsi1sk", "gsi2pk", "gsi2sk", "gsi3pk", "gsi3sk")]
                gsis = [{"IndexName": f"gsi{n}", "KeySchema": [{"AttributeName": f"gsi{n}pk", "KeyType": "HASH"},
                                                               {"AttributeName": f"gsi{n}sk", "KeyType": "RANGE"}],
                         "Projection": {"ProjectionType": "ALL"}} for n in (1, 2, 3)]
                ddb.create_table(TableName=TABLE, BillingMode="PAY_PER_REQUEST", AttributeDefinitions=attrs,
                                 KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                                            {"AttributeName": "sk", "KeyType": "RANGE"}],
                                 GlobalSecondaryIndexes=gsis,
                                 Tags=[{"Key": "app", "Value": "govease"}, {"Key": "workshop-team", "Value": "govease"}])
                ddb.get_waiter("table_exists").wait(TableName=TABLE)
                ok(f"created {TABLE}")
            except ClientError as exc2:
                fail(f"create {TABLE}: {code(exc2)} (not permitted?)")
                return 1
    if apply:
        try:
            ddb.update_continuous_backups(TableName=TABLE, PointInTimeRecoverySpecification={
                "PointInTimeRecoveryEnabled": True})
            ok("point-in-time recovery on")
        except ClientError as exc:
            todo(f"point-in-time recovery: {code(exc)}")

    print("SSM parameters:")
    wanted = {"records-table": TABLE, "cognito-user-pool-id": pool_id, "web-client-id": client_id,
              "departments": json.dumps(DEPARTMENTS)}
    for name, value in wanted.items():
        try:
            current = ssm.get_parameter(Name=PREFIX + name)["Parameter"]["Value"]
            ok(f"{PREFIX}{name} = {current[:70]} (kept)")
        except ClientError as exc:
            if code(exc) != "ParameterNotFound":
                fail(f"{PREFIX}{name}: {code(exc)}")
                problems += 1
            elif not apply:
                todo(f"create {PREFIX}{name} = {value}")
            else:
                try:
                    ssm.put_parameter(Name=PREFIX + name, Value=value, Type="String")
                    ok(f"created {PREFIX}{name} = {value}")
                except ClientError as exc2:
                    fail(f"create {PREFIX}{name}: {code(exc2)}")
                    problems += 1

    print("Tools Lambda:")
    try:
        cfg = lam.get_function_configuration(FunctionName=FUNCTION)
        role_name = cfg["Role"].split("/")[-1]
        ok(f"{FUNCTION}: {cfg['Runtime']}, timeout {cfg['Timeout']} s, memory {cfg['MemorySize']} MB, role {role_name}, "
           f"code {cfg['CodeSize']} bytes, last modified {cfg['LastModified']}")
        if cfg["Timeout"] < 30:
            if apply:
                lam.update_function_configuration(FunctionName=FUNCTION, Timeout=30)
                lam.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)
                ok("timeout raised to 30 s")
            else:
                todo("raise timeout to 30 s")
    except ClientError as exc:
        fail(f"{FUNCTION}: {code(exc)}")
        return 1
    document = json.loads((ROOT / "iam" / "govease-tools-lambda-policy.json").read_text(encoding="utf-8"))
    bucket = ssm.get_parameter(Name=PREFIX + "documents-bucket")["Parameter"]["Value"]
    text = json.dumps(document).replace("REGION", REGION).replace("ACCOUNT_ID", account).replace("DOCUMENTS_BUCKET", bucket)
    try:
        existing = iam.list_role_policies(RoleName=role_name)["PolicyNames"]
        if "govease-backend-access" in existing:
            ok(f"inline policy govease-backend-access on {role_name} (kept)")
        elif not apply:
            todo(f"add inline policy govease-backend-access to {role_name} (from iam/govease-tools-lambda-policy.json)")
        else:
            iam.put_role_policy(RoleName=role_name, PolicyName="govease-backend-access", PolicyDocument=text)
            ok(f"added inline policy govease-backend-access to {role_name}")
    except ClientError as exc:
        fail(f"inline policy on {role_name}: {code(exc)}. Ask the account owner to add "
             "iam/govease-tools-lambda-policy.json to the Lambda role; without it transactions fail")
        problems += 1
    print("Done." if not problems else f"Done with {problems} problem(s).")
    return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--enable-email-verification", action="store_true")
    args = parser.parse_args()
    sys.exit(main(args.apply, args.enable_email_verification))
