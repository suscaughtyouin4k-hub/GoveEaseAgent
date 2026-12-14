"""Verify Cognito access tokens sent by the GovEase web app.

Cognito GetUser proves the token is valid, unexpired and not signed out. The
token's own claims must also name the expected user pool and web client, so a
token from another pool or app client is rejected. The token is never logged,
stored or passed to the agent.
"""
import base64
import json
from dataclasses import dataclass, field
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError

from . import config
from .common import NotConfigured, Unauthenticated

_REJECT = ("NotAuthorizedException", "UserNotFoundException", "InvalidParameterException",
           "PasswordResetRequiredException", "UserNotConfirmedException")


@dataclass(frozen=True)
class Identity:
    sub: str
    username: str
    attributes: dict = field(default_factory=dict)

    @property
    def email(self) -> str:
        return self.attributes.get("email", "").strip().lower()

    @property
    def email_verified(self) -> bool:
        return str(self.attributes.get("email_verified", "")).lower() == "true"


@lru_cache(maxsize=None)
def _cognito(region: str):
    return boto3.client("cognito-idp", region_name=region)


def reset():
    _cognito.cache_clear()


def _claims(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise Unauthenticated("Sign in again")
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError):
        raise Unauthenticated("Sign in again") from None


def verify(token) -> Identity:
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise Unauthenticated("Sign in again")
    if config.auth_mode() == "local":  # GOVEASE_AUTH_MODE=local: tokens issued by local_auth
        from . import local_auth
        try:
            user = local_auth.verify(token)
        except local_auth.AuthError:
            raise Unauthenticated("Your session has ended. Sign in again") from None
        return Identity(sub=user["sub"], username=user["username"], attributes=user["attributes"])
    pool_id = config.get("cognito_user_pool_id")
    clients = config.get("web_client_id")
    if not pool_id or not clients:
        raise NotConfigured("Web sign-in is not configured on the backend. Run scripts/configure_web_auth.sh")
    region = pool_id.split("_", 1)[0]
    claims = _claims(token)
    allowed = {c.strip() for c in clients.split(",") if c.strip()}
    if (claims.get("iss") != f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
            or claims.get("token_use") != "access" or claims.get("client_id") not in allowed):
        raise Unauthenticated("Sign in again")
    try:
        user = _cognito(region).get_user(AccessToken=token)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in _REJECT:
            raise Unauthenticated("Your session has ended. Sign in again") from None
        raise
    attrs = {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}
    if not attrs.get("sub") or attrs["sub"] != claims.get("sub"):
        raise Unauthenticated("Sign in again")
    return Identity(sub=attrs["sub"], username=user.get("Username", ""), attributes=attrs)
