"""Create the first ADMIN user record for your own web UI account.

Signs in with the workshop-web Cognito client to read your user id (sub) with
GetUser, so no Cognito admin permissions are needed. The record is written only
if it does not exist yet.

    pip install boto3
    python scripts/bootstrap_admin.py
"""
import getpass
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "us-west-2")
CONFIG = Path(__file__).resolve().parents[1] / "web-ui" / "web_config.json"


def main() -> int:
    client_id = os.environ.get("COGNITO_WEB_CLIENT_ID") or json.loads(CONFIG.read_text(encoding="utf-8"))["client_id"]
    table = boto3.client("ssm", region_name=REGION).get_parameter(
        Name="/app/workshop/govease/records-table")["Parameter"]["Value"]
    email = input("Email: ").strip().lower()
    password = getpass.getpass("Password: ")
    cognito = boto3.client("cognito-idp", region_name=REGION)
    auth = cognito.initiate_auth(ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
                                 AuthParameters={"USERNAME": email, "PASSWORD": password})
    token = auth.get("AuthenticationResult", {}).get("AccessToken")
    if not token:
        print("Sign-in needs a challenge (for example a new password). Sign in to the web UI first.")
        return 1
    attrs = {a["Name"]: a["Value"] for a in cognito.get_user(AccessToken=token)["UserAttributes"]}
    sub = attrs["sub"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    item = {"pk": f"USER#{sub}", "sk": "META", "entity_type": "USER", "user_id": sub, "email": email,
            "role": "ADMIN", "status": "ACTIVE", "created_at": now, "updated_at": now, "version": 1,
            "gsi2pk": "ROLE#ADMIN", "gsi2sk": email}
    ddb = boto3.resource("dynamodb", region_name=REGION).meta.client
    try:
        ddb.transact_write_items(TransactItems=[
            {"Put": {"TableName": table, "Item": item, "ConditionExpression": "attribute_not_exists(pk)"}},
            {"Put": {"TableName": table, "Item": {"pk": f"UNIQUE#USER_EMAIL#{email}", "sk": "META", "user_id": sub},
                     "ConditionExpression": "attribute_not_exists(pk)"}},
            {"Put": {"TableName": table, "Item": {
                "pk": f"AUDIT#USER#{sub}", "sk": f"{now}#BOOTSTRAP", "entity_type": "AUDIT", "audit_id": "BOOTSTRAP",
                "timestamp": now, "actor_id": "bootstrap_admin.py", "actor_role": "OPERATOR", "action": "CREATE",
                "target_type": "USER", "target_id": sub, "changes": {"role": "ADMIN"},
                "gsi3pk": "ACTOR#bootstrap_admin.py", "gsi3sk": now}}},
        ])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "TransactionCanceledException":
            print(f"A user record for {sub} or the email {email} already exists. Nothing changed.")
            return 0
        raise
    print(f"{email} ({sub}) is now ADMIN in {table}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
