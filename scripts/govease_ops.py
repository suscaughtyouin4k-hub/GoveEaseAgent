"""Shared helpers for the GovEase operator scripts (run with the operator's AWS credentials).

The scripts call the GovEase backend code directly, so every write is validated and audited with the
script's name as the actor. They never print passwords, password hashes or tokens.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda_functions" / "govease"))

import boto3  # noqa: E402

from govease_core import config  # noqa: E402
from govease_core.auth import Actor  # noqa: E402


def operator(name: str) -> Actor:
    return Actor(actor_id=name, role="ADMIN", channel="WEB")


def mask_email(value) -> str:
    name, _, domain = str(value or "").partition("@")
    return f"{name[:1]}***@{domain}" if domain else "-"


def cognito():
    return boto3.client("cognito-idp", region_name=config.region())


def pool_id() -> str:
    value = config.get("cognito_user_pool_id")
    if not value:
        raise SystemExit("SSM /app/workshop/govease/cognito-user-pool-id is not set. Run setup_auth_module.py --apply")
    return value


def users_with_email(idp, pool: str, email: str) -> list:
    escaped = str(email).replace("\\", "\\\\").replace('"', '\\"')
    return idp.list_users(UserPoolId=pool, Filter=f'email = "{escaped}"', Limit=10)["Users"]


def attributes(user: dict) -> dict:
    return {a["Name"]: a["Value"] for a in user.get("Attributes", user.get("UserAttributes", []))}


def all_users(idp, pool: str) -> list:
    users, token = [], None
    while True:
        page = idp.list_users(UserPoolId=pool, Limit=60, **({"PaginationToken": token} if token else {}))
        users += page["Users"]
        token = page.get("PaginationToken")
        if not token:
            return users
