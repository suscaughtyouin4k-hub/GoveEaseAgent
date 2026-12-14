"""Create a synthetic citizen with demonstration documents to practise the citizen lifecycle.

"Omar Synthetic (demo)" gets a civil ID, a passport and a driving licence, all made-up demonstration
records. Registering a DECEASED status for him (two authorized administrators) shows that only the
document types configured in Settings ("invalidate_on_death", workshop default civil ID and passport)
become INVALID, the driving licence is kept, reminders stop and open requests are held. Running the
script again changes nothing. Writes go through the GovEase backend code and are audited
(actor "seed_lifecycle_demo.py").

    python scripts/seed_lifecycle_demo.py
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda_functions" / "govease"))

from govease_core.auth import Actor  # noqa: E402
from govease_core.repository import Repository, unique_key  # noqa: E402
from govease_core.service import GovEase  # noqa: E402

OPERATOR = Actor(actor_id="seed_lifecycle_demo.py", role="ADMIN", channel="WEB")
CITIZEN = dict(full_name="Omar Synthetic (demo)", national_id="784-0000-0000002-0", email="omar.synthetic@example.com",
               date_of_birth="1950-06-01", preferred_language="en")


def documents(today: date) -> list:
    return [("NATIONAL_ID", "DEMO-CID-0002", today - timedelta(days=900), today + timedelta(days=60)),
            ("PASSPORT", "DEMO-SP-0002", today - timedelta(days=1500), today + timedelta(days=400)),
            ("DRIVING_LICENSE", "DEMO-DL-0002", today - timedelta(days=700), today + timedelta(days=30))]


def seed(service: GovEase | None = None, today: date | None = None) -> list:
    service = service or GovEase(Repository())
    lock = service.repo.get_key(unique_key("NATIONAL_ID", CITIZEN["national_id"]))
    if lock:
        return [f"synthetic citizen {lock['citizen_id']} already exists, not changed"]
    cid = service._create_citizen(OPERATOR, extra={"demonstration_record": True}, **CITIZEN)["citizen"]["citizen_id"]
    report = [f"synthetic citizen {cid} created"]
    for dtype, number, issued, expiry in documents(today or date.today()):
        doc = service.add_document(OPERATOR, document_type=dtype, document_number=number,
                                   issue_date=issued.isoformat(), expiry_date=expiry.isoformat(), citizen_id=cid)
        report.append(f"  {dtype} {doc['document_id']} (demonstration record)")
    return report


if __name__ == "__main__":
    for line in seed():
        print(line)
