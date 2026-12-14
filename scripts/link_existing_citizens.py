"""Link the existing workshop citizens (workshop-govease-citizens) to authenticated GovEase user profiles.

    python scripts/link_existing_citizens.py            # report what would happen
    python scripts/link_existing_citizens.py --apply    # import and link

The original table is only read, never changed. For each record (CIT-01, CIT-02, ...):
1. A GovEase citizen record with the same citizen ID is created in the records table if it is not there
   (name, contact email, language; marked legacy_source).
2. It is linked to a Cognito account only after identity verification: exactly one Cognito user whose
   email is verified, whose account is confirmed and enabled, and whose email equals the contact email
   on the government record. That user gets a CITIZEN profile for this citizen.
3. Otherwise it stays unlinked. When the citizen later signs up and verifies the same email, the backend
   links the account automatically; staff can also help in person.
Nothing is linked twice: an account or citizen that already has a link is reported and skipped.
"""
import argparse
import sys

import boto3
from botocore.exceptions import ClientError

import govease_ops as ops
from govease_core import config
from govease_core.common import Conflict, now_iso
from govease_core.repository import Repository, key
from govease_core.service import GovEase

OPERATOR = ops.operator("link_existing_citizens.py")


def _citizen_item(row: dict) -> dict:
    contact = str(row.get("contact") or "").strip()
    language = str(row.get("language") or "en").lower()
    ts = now_iso()
    item = {**key("CITIZEN", row["citizen_id"]), "entity_type": "CITIZEN", "citizen_id": row["citizen_id"],
            "full_name": str(row.get("name") or "").strip() or row["citizen_id"],
            "email": contact.lower() if "@" in contact else None, "phone": None if "@" in contact else contact or None,
            "preferred_language": language if language in ("en", "ar") else "en", "status": "ACTIVE",
            "legacy_source": "workshop-govease-citizens", "registered_by": OPERATOR.actor_id,
            "created_at": ts, "updated_at": ts, "version": 1,
            "gsi2pk": "CITIZEN#STATUS#ACTIVE", "gsi2sk": ts}
    return {k: v for k, v in item.items() if v is not None}


def run(apply: bool, service: GovEase | None = None, idp=None) -> list:
    service = service or GovEase(Repository())
    repo, idp = service.repo, idp or ops.cognito()
    pool = ops.pool_id()
    source = config.get("citizens_table") or "workshop-govease-citizens"
    rows = sorted(boto3.resource("dynamodb", region_name=config.region()).Table(source).scan()["Items"],
                  key=lambda r: r["citizen_id"])
    report = []
    for row in rows:
        cid = row["citizen_id"]
        citizen = repo.get("CITIZEN", cid)
        if citizen:
            status = "citizen record exists"
        elif apply:
            citizen = _citizen_item(row)
            txn = repo.txn().put(citizen)
            txn.put(service._audit(OPERATOR, "CREATE", "CITIZEN", cid, {"source": "workshop-govease-citizens"}))
            txn.commit(f"Citizen {cid} already exists")
            status = "citizen record imported"
        else:
            citizen, status = _citizen_item(row), "would import citizen record"
        email = citizen.get("email")
        linked = repo.query(f"CITIZEN#{cid}", index="gsi1", sk_prefix="USER#", limit=5)
        if linked:
            report.append(f"{cid}: {status}; already linked to user {linked[0]['user_id']}")
            continue
        if not email:
            report.append(f"{cid}: {status}; no email on the record, not linked (staff can link after an ID check)")
            continue
        candidates = [u for u in ops.users_with_email(idp, pool, email)
                      if ops.attributes(u).get("email", "").lower() == email.lower()]
        verified = [u for u in candidates if u.get("Enabled") and u.get("UserStatus") == "CONFIRMED"
                    and ops.attributes(u).get("email_verified") == "true"]
        if len(verified) != 1:
            why = "no confirmed account with this verified email" if not verified else "more than one account"
            report.append(f"{cid}: {status}; not linked ({why} for {ops.mask_email(email)}); links at sign-up")
            continue
        sub = ops.attributes(verified[0])["sub"]
        existing = repo.get("USER", sub)
        if existing:
            report.append(f"{cid}: {status}; account {sub} already has a {existing.get('role')} profile "
                          f"(citizen {existing.get('citizen_id')}), not changed")
            continue
        if not apply:
            report.append(f"{cid}: {status}; would link to verified account {sub} ({ops.mask_email(email)})")
            continue
        try:
            service._link_user(OPERATOR, citizen, sub, email, "LEGACY_EMAIL_VERIFIED_BY_OPERATOR")
            report.append(f"{cid}: {status}; linked to verified account {sub} ({ops.mask_email(email)})")
        except Conflict as exc:
            report.append(f"{cid}: {status}; not linked: {exc.message}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    try:
        for line in run(parser.parse_args().apply):
            print(line)
    except ClientError as exc:
        sys.exit(f"AWS error: {exc.response['Error']['Code']}")
