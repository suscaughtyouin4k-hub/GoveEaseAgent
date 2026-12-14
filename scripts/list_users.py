"""List GovEase users: user ID, username, role and account status. No passwords, hashes or tokens.

    python scripts/list_users.py           # table
    python scripts/list_users.py --json    # JSON lines

Works in the selected modes (GOVEASE_STORAGE_MODE aws|local, GOVEASE_AUTH_MODE cognito|local) and
prints them first. Authorization: in AWS mode the caller's AWS credentials must allow reading the
records table and cognito-idp:ListUsers; in LOCAL mode the caller must be able to read the local
database file (owner-only on Linux/macOS). Each run is recorded in the GovEase audit log. Password
hashes, verification codes and tokens are never read or printed.
"""
import argparse
import json
import os
import sys

import boto3
from botocore.exceptions import ClientError

import govease_ops as ops
from govease_core import config
from govease_core.repository import Repository
from govease_core.service import GovEase

ROLES = ("ADMIN", "STAFF_AGENT", "CITIZEN")


def rows(service: GovEase | None = None, idp=None) -> list:
    service = service or GovEase(Repository())
    cognito = {}
    if config.auth_mode() == "local":
        from govease_core import local_auth
        for u in local_auth.list_users():
            cognito[u["user_id"]] = {"username": u["username"], "sign_in_status": u["status"] + (
                " (LOCKED)" if u["locked"] else ""), "enabled": u["status"] != "DISABLED", "email": u["username"]}
    else:
        idp, pool = idp or ops.cognito(), ops.pool_id()
        for u in ops.all_users(idp, pool):
            a = ops.attributes(u)
            cognito[a.get("sub")] = {"username": u["Username"], "sign_in_status": u["UserStatus"],
                                     "enabled": u["Enabled"], "email": a.get("email")}
    out, seen = [], set()
    for role in ROLES:
        for user in service.repo.query_all(f"ROLE#{role}", index="gsi2", max_items=5000):
            c = cognito.get(user["user_id"], {})
            seen.add(user["user_id"])
            out.append({"user_id": user["user_id"], "username": c.get("username") or user.get("email"),
                        "role": user.get("role"), "account_status": user.get("status"),
                        "sign_in_status": c.get("sign_in_status", "NO_SIGN_IN_ACCOUNT"),
                        "enabled": c.get("enabled"), "staff_id": user.get("staff_id"),
                        "citizen_id": user.get("citizen_id")})
    for sub, c in cognito.items():
        if sub not in seen:
            out.append({"user_id": sub, "username": c["username"], "role": "NONE (no GovEase profile yet)",
                        "account_status": "-", "sign_in_status": c["sign_in_status"], "enabled": c["enabled"],
                        "staff_id": None, "citizen_id": None})
    caller = (f"local:{os.environ.get('USERNAME') or os.environ.get('USER') or 'operator'}"
              if config.storage_mode() == "local" else
              boto3.client("sts", region_name=config.region()).get_caller_identity()["Arn"])
    service.repo.put_best_effort([service._audit(ops.operator(caller), "LIST_USERS", "USER", "ALL",
                                                 {"count": len(out)})])
    return out


def main(as_json: bool) -> int:
    try:
        summary = config.mode_summary()
        data = rows()
    except ClientError as exc:
        print(f"Not authorized or not configured: {exc.response['Error']['Code']}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - e.g. local database not initialized
        print(f"Cannot list users: {getattr(exc, 'message', exc)}", file=sys.stderr)
        return 1
    if not as_json:
        print(f"Mode: storage {summary['storage'].upper()}, sign-in {summary['auth'].upper()}"
              + (f", database {summary['database']}" if summary["database"] else ""))
    if as_json:
        for r in data:
            print(json.dumps(r, default=str))
        return 0
    cols = ("user_id", "username", "role", "account_status", "sign_in_status", "enabled", "staff_id", "citizen_id")
    widths = {c: max(len(c), *(len(str(r.get(c) or "-")) for r in data)) for c in cols} if data else {}
    print("  ".join(c.ljust(widths.get(c, len(c))) for c in cols))
    for r in data:
        print("  ".join(str(r.get(c) if r.get(c) is not None else "-").ljust(widths[c]) for c in cols))
    print(f"{len(data)} users")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true")
    sys.exit(main(parser.parse_args().json))
