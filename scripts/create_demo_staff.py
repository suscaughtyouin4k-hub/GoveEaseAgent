"""Create the demonstration administrator and staff agent accounts (once).

    python scripts/create_demo_staff.py            # report what would happen
    python scripts/create_demo_staff.py --apply    # create the missing accounts

Each account is a Cognito user created by the operator with a random temporary password (no email is
sent) and the status FORCE_CHANGE_PASSWORD, so the person must choose a new password at the first
sign-in (the Administration Portal asks for it). The pool's policy makes temporary passwords expire after
its configured number of days. The GovEase profile (role, staff ID, department) is created through the
backend and audited. Existing accounts are never changed or duplicated.

Temporary passwords are not printed. They are appended to a file in your home folder
(~/.govease/demo-temporary-passwords.txt) that you should read, hand over securely and then delete.
"""
import argparse
import os
import secrets
import string
import sys
from datetime import datetime, timezone
from pathlib import Path

from botocore.exceptions import ClientError

import govease_ops as ops
from govease_core.repository import Repository
from govease_core.service import GovEase

OPERATOR = ops.operator("create_demo_staff.py")
ACCOUNTS = (
    ("govease.admin.demo@example.com", "ADMIN", "GovEase Demo Administrator", None),
    ("govease.staff1.demo@example.com", "STAFF_AGENT", "GovEase Demo Staff One", "Civil Registry"),
    ("govease.staff2.demo@example.com", "STAFF_AGENT", "GovEase Demo Staff Two", "Licensing"),
    ("govease.staff3.demo@example.com", "STAFF_AGENT", "GovEase Demo Staff Three", "Vehicle Services"),
)


def temporary_password(length: int = 16) -> str:
    """Random, with upper and lower case letters, digits and symbols (meets the pool policy)."""
    symbols = "!@#$%^&*-_=+?"
    pools = (string.ascii_uppercase, string.ascii_lowercase, string.digits, symbols)
    chars = [secrets.choice(p) for p in pools]
    chars += [secrets.choice("".join(pools)) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def password_file() -> Path:
    path = Path(os.environ.get("GOVEASE_SECRETS_DIR") or Path.home() / ".govease") / "demo-temporary-passwords.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _remember(email: str, password: str) -> Path:
    path = password_file()
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ}\t{email}\t{password}\t"
                     "temporary: must be changed at first sign-in\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def run(apply: bool, service: GovEase | None = None, idp=None) -> list:
    service = service or GovEase(Repository())
    idp, pool = idp or ops.cognito(), ops.pool_id()
    report = []
    for email, role, name, department in ACCOUNTS:
        matches = ops.users_with_email(idp, pool, email)
        if len(matches) > 1:
            report.append(f"{email}: more than one Cognito user has this email, not changed")
            continue
        if matches:
            user = matches[0]
            sub, state = ops.attributes(user)["sub"], f"exists in Cognito ({user['UserStatus']})"
        elif not apply:
            report.append(f"{email}: would create {role}" + (f" in {department}" if department else ""))
            continue
        else:
            password = temporary_password()
            created = idp.admin_create_user(
                UserPoolId=pool, Username=email, TemporaryPassword=password, MessageAction="SUPPRESS",
                UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"},
                                {"Name": "name", "Value": name}])["User"]
            sub = ops.attributes(created)["sub"]
            path = _remember(email, password)
            state = f"created in Cognito ({created['UserStatus']}), temporary password saved to {path}"
        profile = service.repo.get("USER", sub)
        if profile:
            report.append(f"{email}: {state}; GovEase profile exists ({profile.get('role')}, "
                          f"{profile.get('staff_id') or '-'}), not changed")
            continue
        if not apply:
            report.append(f"{email}: {state}; would create the {role} profile")
            continue
        out = service.create_user(OPERATOR, user_id=sub, email=email, role=role, full_name=name, department=department)
        report.append(f"{email}: {state}; GovEase profile {out['role']} {out.get('staff_id')}"
                      + (f" ({department})" if department else ""))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    try:
        for line in run(parser.parse_args().apply):
            print(line)
    except ClientError as exc:
        sys.exit(f"AWS error: {exc.response['Error']['Code']}")
