"""Create the workshop's demonstration processes for new civil IDs and passports, and optionally a
synthetic citizen record to practise with.

Both processes are NEW_ISSUANCE, so only renewal-centre staff can submit them for a citizen
(Administration Portal -> Assisted Submission). Fees, times and requirements are demonstration
values, not official ones. Existing services are never changed: a service that already exists is
skipped. Every write goes through the GovEase backend code, so it is validated, versioned and audited
(actor "seed_issuance_demo.py").

    pip install boto3
    python scripts/seed_issuance_demo.py [--department "Civil Registry"] [--synthetic-citizen]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda_functions" / "govease"))

from govease_core.auth import Actor  # noqa: E402
from govease_core.common import DomainError  # noqa: E402
from govease_core.repository import Repository  # noqa: E402
from govease_core.service import GovEase  # noqa: E402

OPERATOR = Actor(actor_id="seed_issuance_demo.py", role="ADMIN", channel="WEB")

PROCESSES = {
    "SVC-CIVILID-NEW": dict(
        name_en="New Civil ID (demo)", name_ar="إصدار بطاقة هوية مدنية جديدة (تجريبي)", service_type="NEW_ISSUANCE",
        document_type="NATIONAL_ID", description="First civil ID card for a citizen. Apply in person at the "
        "Renewal Centre; staff check your identity and submit the application for you.",
        fee="100", currency="AED", processing_days=7, validity_months=60,
        required_documents=["Birth certificate", "Personal photo"],
        eligibility_rules={"one_valid_document_per_type": True},
        eligibility_notes=["Only for citizens who do not hold a valid civil ID",
                           "Demonstration process for the GovEase workshop, not an official service"],
        approval_requirements={"approver_role": "STAFF_AGENT", "approval_note_required": False},
        workflow_stages=["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE"],
        demonstration=True),
    "SVC-PASSPORT-NEW": dict(
        name_en="New Passport (demo)", name_ar="إصدار جواز سفر جديد (تجريبي)", service_type="NEW_ISSUANCE",
        document_type="PASSPORT", description="First passport for a citizen. Apply in person at the Renewal "
        "Centre; staff check your identity and submit the application for you.",
        fee="300", currency="AED", processing_days=10, validity_months=60,
        required_documents=["Current civil ID", "Personal photo"],
        eligibility_rules={"one_valid_document_per_type": True},
        eligibility_notes=["Only for citizens who do not hold a valid passport",
                           "Demonstration process for the GovEase workshop, not an official service"],
        approval_requirements={"approver_role": "STAFF_AGENT", "approval_note_required": False},
        workflow_stages=["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE"],
        demonstration=True),
}

SYNTHETIC_CITIZEN = dict(full_name="Sara Synthetic (demo)", national_id="784-0000-0000001-0",
                         email="sara.synthetic@example.com", date_of_birth="1995-03-14",
                         phone="+971 50 000 0001", preferred_language="ar")


def seed(department: str | None, synthetic_citizen: bool = False, service=None) -> list:
    service = service or GovEase(Repository())
    report = []
    for sid, cfg in PROCESSES.items():
        if service.repo.get_service(sid):
            report.append(f"{sid}: already exists, not changed")
            continue
        out = service.create_process(OPERATOR, service_id=sid, reason="Workshop demonstration process",
                                     department=department, **cfg)
        report.append(f"{sid}: created version {out['process_version']}")
    if synthetic_citizen:
        try:
            out = service._create_citizen(OPERATOR, extra={"demonstration_record": True}, **SYNTHETIC_CITIZEN)
            report.append(f"synthetic citizen {out['citizen']['citizen_id']} created")
        except DomainError as exc:
            report.append(f"synthetic citizen not created: {exc.message}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--department", default="Civil Registry",
                        help="department that handles the requests (must be a configured department)")
    parser.add_argument("--synthetic-citizen", action="store_true",
                        help="also create the synthetic citizen 'Sara Synthetic (demo)'")
    args = parser.parse_args()
    try:
        for line in seed(args.department or None, args.synthetic_citizen):
            print(line)
    except DomainError as exc:
        print(f"Not created: {exc.message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
