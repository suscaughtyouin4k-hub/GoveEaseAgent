"""Make an existing Cognito user a GovEase administrator.

    python scripts/grant_admin.py --email sonicdash92722@gmail.com            # check only
    python scripts/grant_admin.py --email sonicdash92722@gmail.com --apply    # write the ADMIN profile

The account must already exist in the user pool, be confirmed and enabled, and have a verified email.
The GovEase profile (role ADMIN, staff ID) is written through the backend and audited with this script as
the actor. Passwords and tokens are never read or changed, and no second account is created. Running it
again changes nothing. A user who already has a CITIZEN profile is not converted (staff and citizen
accounts are kept separate); create a separate staff account instead.
"""
import argparse
import sys

from botocore.exceptions import ClientError

import govease_ops as ops
from govease_core import config
from govease_core.common import DomainError
from govease_core.repository import Repository
from govease_core.service import GovEase

OPERATOR = ops.operator("grant_admin.py")


def run(email: str, apply: bool, service: GovEase | None = None, idp=None) -> str:
    if config.storage_mode() == "aws" and not config.get("records_table"):
        return ("Not possible yet: the GovEase records table is not configured "
                "(SSM /app/workshop/govease/records-table). Ask the account owner to create it first.")
    service = service or GovEase(Repository())
    if config.auth_mode() == "local":
        from govease_core import local_auth
        found = local_auth.find_user(email)
        matches = [{"Enabled": found["status"] != "DISABLED",
                    "UserStatus": "CONFIRMED" if found["status"] == "CONFIRMED" else found["status"],
                    "Attributes": [{"Name": "sub", "Value": found["user_id"]}, {"Name": "email", "Value": found["email"]},
                                   {"Name": "email_verified", "Value": "true" if found["email_verified"] else "false"},
                                   {"Name": "name", "Value": found.get("name") or ""}]}] if found else []
    else:
        idp, pool = idp or ops.cognito(), ops.pool_id()
        matches = [u for u in ops.users_with_email(idp, pool, email)
                   if ops.attributes(u).get("email", "").lower() == email.lower()]
    if len(matches) != 1:
        return f"{email}: {'no' if not matches else 'more than one'} Cognito user with this email. Nothing changed."
    user = matches[0]
    attrs = ops.attributes(user)
    if not (user.get("Enabled") and user.get("UserStatus") in ("CONFIRMED", "FORCE_CHANGE_PASSWORD")
            and attrs.get("email_verified") == "true"):
        return (f"{email}: the account must be enabled, confirmed and have a verified email "
                f"(now {user.get('UserStatus')}, enabled {user.get('Enabled')}, "
                f"email_verified {attrs.get('email_verified')}). Nothing changed.")
    sub = attrs["sub"]
    try:
        profile = service.repo.get("USER", sub)
    except ClientError as exc:
        return f"Cannot read the records table: {exc.response['Error']['Code']}. Nothing changed."
    if profile and profile.get("role") == "ADMIN":
        return f"{email} ({sub}) is already ADMIN ({profile.get('staff_id')}, {profile.get('status')}). Nothing changed."
    if profile and profile.get("role") == "CITIZEN":
        return (f"{email} ({sub}) has a CITIZEN profile (citizen {profile.get('citizen_id')}). Not converted: "
                "use a separate account for administration. Nothing changed.")
    if not apply:
        action = "promote the existing profile to ADMIN" if profile else "create an ADMIN profile"
        return f"{email} ({sub}): would {action}. Re-run with --apply."
    try:
        if profile:
            out = service.update_user(OPERATOR, user_id=sub, role="ADMIN", status="ACTIVE")
        else:
            out = service.create_user(OPERATOR, user_id=sub, email=attrs["email"], role="ADMIN",
                                      full_name=attrs.get("name"))
    except DomainError as exc:
        return f"{email}: not changed: {exc.message}"
    return f"{email} ({sub}) is now ADMIN, staff ID {out.get('staff_id')}, status {out.get('status')}."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--email", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(run(args.email.strip(), args.apply))
    except ClientError as exc:
        sys.exit(f"AWS error: {exc.response['Error']['Code']}")
