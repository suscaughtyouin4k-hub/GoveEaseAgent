"""Cognito admin calls for staff accounts, made with the web server's AWS credentials.

The dashboard calls these only after the backend has confirmed the caller is an
ADMIN, and the role itself is granted by the backend (create_user), which checks
ADMIN again. A Cognito user without a backend user record has no role at all.
"""
import boto3
from botocore.exceptions import ClientError


class CognitoAdmin:
    def __init__(self, region: str, user_pool_id: str | None = None, pool_name: str = "workshop-gateway-auth",
                 client=None):
        self.client = client or boto3.client("cognito-idp", region_name=region)
        self._pool_id = user_pool_id
        self.pool_name = pool_name

    def pool_id(self) -> str | None:
        if self._pool_id:
            return self._pool_id
        for page in self.client.get_paginator("list_user_pools").paginate(MaxResults=60):
            for pool in page.get("UserPools", []):
                if pool["Name"] == self.pool_name:
                    self._pool_id = pool["Id"]
                    return self._pool_id
        return None

    def create_user(self, email: str, full_name: str):
        """Create a sign-in account. Cognito emails a temporary password. Returns (sub, error)."""
        try:
            resp = self.client.admin_create_user(
                UserPoolId=self.pool_id(), Username=email.strip().lower(), DesiredDeliveryMediums=["EMAIL"],
                UserAttributes=[{"Name": "email", "Value": email.strip().lower()},
                                {"Name": "email_verified", "Value": "true"},
                                {"Name": "name", "Value": " ".join(full_name.split())}])
        except ClientError as exc:
            return None, exc.response["Error"]["Code"]
        attrs = {a["Name"]: a["Value"] for a in resp["User"].get("Attributes", [])}
        return attrs.get("sub"), None

    def set_enabled(self, email: str, enabled: bool) -> bool:  # noqa: D102 (documented below)
        """Best effort: the backend status is what authorization uses."""
        try:
            if enabled:
                self.client.admin_enable_user(UserPoolId=self.pool_id(), Username=email)
            else:
                self.client.admin_disable_user(UserPoolId=self.pool_id(), Username=email)
                self.client.admin_user_global_sign_out(UserPoolId=self.pool_id(), Username=email)
        except ClientError:
            return False
        return True


class LocalAdmin:
    """Staff accounts in GOVEASE_AUTH_MODE=local. The temporary password is delivered to the local outbox
    file (the development stand-in for the email Cognito sends); it must be changed at the first sign-in."""

    def __init__(self):
        from govease_core import local_auth
        self.backend = local_auth

    def pool_id(self) -> str:
        return "local"

    def create_user(self, email: str, full_name: str):
        try:
            out = self.backend.admin_create_user(email, " ".join(full_name.split()))
        except self.backend.AuthError as exc:
            return None, {"account_exists": "UsernameExistsException"}.get(exc.code, exc.code)
        self.backend._send(email.strip().lower(), "Your GovEase staff account",
                           f"Your temporary password is {out['temporary_password']}. You must change it at your "
                           "first sign-in to the Administration Portal. It expires in 7 days.")
        return out["user_id"], None

    def set_enabled(self, email: str, enabled: bool) -> bool:
        try:
            self.backend.set_enabled(email, enabled)
        except self.backend.AuthError:
            return False
        return True
