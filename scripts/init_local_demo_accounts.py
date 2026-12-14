"""Create the LOCAL demonstration accounts (once): 1 ADMIN, 3 STAFF_AGENT and 4 CITIZEN accounts with
synthetic citizen records and documents.

    $env:GOVEASE_STORAGE_MODE="local"; $env:GOVEASE_AUTH_MODE="local"
    python scripts/init_local_db.py
    python scripts/init_local_demo_accounts.py

Runs only with GOVEASE_STORAGE_MODE=local and GOVEASE_AUTH_MODE=local; it never creates Cognito users.
Every account gets a random temporary password (status FORCE_CHANGE_PASSWORD), which must be changed at
the first sign-in and expires after 7 days. Passwords are not printed: they are written to
.govease-local/demo-temporary-passwords.txt (owner-only on Linux/macOS). Read it, hand passwords over
securely, then delete the file. Re-running creates nothing twice and never resets a password.
All people and documents are synthetic (example.com addresses, DEMO document numbers).
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import govease_ops as ops  # noqa: F401 - sets the import path
from govease_core import config, local_auth
from govease_core.common import DomainError, now_iso
from govease_core.repository import Repository
from govease_core.service import GovEase

OPERATOR = ops.operator("init_local_demo_accounts.py")
STAFF = (("demo.admin@example.com", "ADMIN", "Demo Administrator", None),
         ("demo.staff1@example.com", "STAFF_AGENT", "Demo Staff Civil Registry", "Civil Registry"),
         ("demo.staff2@example.com", "STAFF_AGENT", "Demo Staff Licensing", "Licensing"),
         ("demo.staff3@example.com", "STAFF_AGENT", "Demo Staff Vehicle Services", "Vehicle Services"))
CITIZENS = (("demo.citizen1@example.com", "Layla Synthetic (demo)", "784-1990-0000001-1", "en", 20),
            ("demo.citizen2@example.com", "Omar Synthetic (demo)", "784-1985-0000002-2", "ar", 60),
            ("demo.citizen3@example.com", "Sara Synthetic (demo)", "784-1995-0000003-3", "en", -10),
            ("demo.citizen4@example.com", "Yusuf Synthetic (demo)", "784-1978-0000004-4", "ar", 400))


def password_file() -> Path:
    return Path(config.local_dir()) / "demo-temporary-passwords.txt"


def _remember(email: str, role: str, password: str) -> None:
    path = password_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{now_iso()}\t{role}\t{email}\t{password}\ttemporary: change at first sign-in, expires in 7 days\n")
    if os.name != "nt":
        os.chmod(path, 0o600)


def _account(email: str, role: str, name: str):
    existing = local_auth.find_user(email)
    if existing:
        return existing["user_id"], f"sign-in exists ({existing['status']})"
    out = local_auth.admin_create_user(email, name)
    _remember(email, role, out["temporary_password"])
    return out["user_id"], "sign-in created (FORCE_CHANGE_PASSWORD)"


def run(today: date | None = None) -> list:
    if config.storage_mode() != "local" or config.auth_mode() != "local":
        sys.exit("Refusing to run: set GOVEASE_STORAGE_MODE=local and GOVEASE_AUTH_MODE=local first.")
    service, today = GovEase(Repository()), today or date.today()
    report = []
    for email, role, name, department in STAFF:
        user_id, state = _account(email, role, name)
        profile = service.repo.get("USER", user_id)
        if not profile:
            profile = service.create_user(OPERATOR, user_id=user_id, email=email, role=role, full_name=name,
                                          department=department)
            state += f"; {role} profile {profile.get('staff_id')} created"
        report.append(f"{email}: {state}; role {profile['role']}")
    for i, (email, name, national_id, lang, expiry_days) in enumerate(CITIZENS, start=1):
        user_id, state = _account(email, "CITIZEN", name)
        profile = service.repo.get("USER", user_id)
        if not profile:
            citizen = service._create_citizen(OPERATOR, name, national_id, email, f"19{80 + i}-0{i}-1{i}",
                                              f"+97150000000{i}", lang, None,
                                              extra={"demonstration_record": True, "identity_verified": True})["citizen"]
            service._link_user(OPERATOR, citizen, user_id, email, "LOCAL_DEMO")
            expiry = today + timedelta(days=expiry_days)
            for dtype, number, issued, exp in (
                    ("NATIONAL_ID", f"DEMO-CID-{i:04d}", expiry - timedelta(days=5 * 365), expiry),
                    ("PASSPORT", f"DEMO-SP-{i:04d}", today - timedelta(days=400), today + timedelta(days=1400))):
                service.add_document(OPERATOR, document_type=dtype, document_number=number, issue_date=issued.isoformat(),
                                     expiry_date=exp.isoformat(), citizen_id=citizen["citizen_id"])
            state += f"; citizen {citizen['citizen_id']} with 2 synthetic documents created"
        else:
            state += f"; CITIZEN profile exists ({profile.get('citizen_id')})"
        report.append(f"{email}: {state}")
    return report


if __name__ == "__main__":
    try:
        for line in run():
            print(line)
    except DomainError as exc:
        sys.exit(f"Stopped: {exc.message}")
    print(f"Temporary passwords (if any were created) are in {password_file()}. Read them, then delete the file.")
