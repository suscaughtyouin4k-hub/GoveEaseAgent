"""Give (or remove) citizen lifecycle authority for an existing ADMIN user, as the operator.

Lifecycle authority lets an administrator request or review a DECEASED status and its corrections.
In the portal, only an administrator who already holds it can grant it to another administrator; this
script is how the first holders are set up. Two holders are needed, because every DECEASED status and
every correction must be approved by a second authorized administrator. The change is audited
(actor "grant_lifecycle_authority.py").

    python scripts/grant_lifecycle_authority.py admin1@example.com admin2@example.com
    python scripts/grant_lifecycle_authority.py --revoke admin2@example.com
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda_functions" / "govease"))

from govease_core.common import new_id, now_iso  # noqa: E402
from govease_core.repository import Repository, key, unique_key  # noqa: E402

OPERATOR = "grant_lifecycle_authority.py"


def set_authority(email: str, granted: bool = True, repo: Repository | None = None) -> str:
    repo = repo or Repository()
    lock = repo.get_key(unique_key("USER_EMAIL", email.strip().lower()))
    user = repo.get("USER", lock["user_id"]) if lock else None
    if not user:
        return f"{email}: no user with this email"
    if granted and (user.get("role") != "ADMIN" or user.get("status") != "ACTIVE"):
        return f"{email}: not an active ADMIN, not changed"
    ts = now_iso()
    audit_id = new_id("AUDIT")
    repo.txn().update(key("USER", user["user_id"]), "SET lifecycle_authority = :g, updated_at = :now",
                      {":g": granted, ":now": ts}).put({
        "pk": f"AUDIT#USER#{user['user_id']}", "sk": f"{ts}#{audit_id}", "entity_type": "AUDIT", "audit_id": audit_id,
        "timestamp": ts, "actor_id": OPERATOR, "actor_role": "OPERATOR", "action": "LIFECYCLE_AUTHORITY",
        "target_type": "USER", "target_id": user["user_id"], "changes": {"granted": granted},
        "gsi3pk": f"ACTOR#{OPERATOR}", "gsi3sk": ts}).commit("Could not change the user. Try again")
    return f"{email}: lifecycle authority {'granted' if granted else 'removed'}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("emails", nargs="+")
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    for email in args.emails:
        print(set_authority(email, not args.revoke))
    return 0


if __name__ == "__main__":
    sys.exit(main())
