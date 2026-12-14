"""Initialize the GovEase LOCAL development database (SQLite).

    set GOVEASE_STORAGE_MODE=local                  (PowerShell: $env:GOVEASE_STORAGE_MODE="local")
    python scripts/init_local_db.py                 # schema, settings and demonstration processes
    python scripts/init_local_db.py --import-aws    # also copy existing workshop records from AWS (read only)

Runs only with GOVEASE_STORAGE_MODE=local, so it can never write to the AWS tables. It is idempotent:
existing local items are kept. The database file is GOVEASE_LOCAL_DB (default .govease-local/govease.db),
readable only by you on Linux/macOS.

--import-aws reads, and never changes, workshop-govease-services, workshop-govease-applications (APP-*
records only; other tools' records such as PLANNER#... are skipped) and workshop-govease-citizens, and
copies them into the local database marked with their source. It needs read access to those tables.
"""
import argparse
import sys
from decimal import Decimal

import govease_ops as ops  # noqa: F401 - sets the import path
from govease_core import config
from govease_core.common import Conflict, DomainError, now_iso
from govease_core.repository import Repository, key, local_store

OPERATOR = ops.operator("init_local_db.py")
DEPARTMENTS = '["Civil Registry", "Licensing", "Vehicle Services"]'
COMMON = dict(approval_requirements={"approver_role": "STAFF_AGENT", "approval_note_required": False},
              demonstration=True)
RENEWALS = {
    "SVC-ID-RENEW": dict(name_en="Civil ID renewal (demo)", name_ar="تجديد البطاقة المدنية (تجريبي)",
                         document_type="NATIONAL_ID", department="Civil Registry", fee="100", currency="AED",
                         processing_days=5, validity_months=60, required_documents=["Current civil ID"]),
    "SVC-PASSPORT-RENEW": dict(name_en="Passport renewal (demo)", name_ar="تجديد جواز السفر (تجريبي)",
                               document_type="PASSPORT", department="Civil Registry", fee="300", currency="AED",
                               processing_days=10, validity_months=60, required_documents=["Current passport"]),
    "SVC-LICENSE-RENEW": dict(name_en="Business licence renewal (demo)", name_ar="تجديد الرخصة التجارية (تجريبي)",
                              document_type="BUSINESS_LICENSE", department="Licensing", fee="500", currency="AED",
                              processing_days=10, validity_months=12, required_documents=["Current business licence"]),
    "SVC-VEHICLE-REG": dict(name_en="Vehicle registration renewal (demo)", name_ar="تجديد تسجيل المركبة (تجريبي)",
                            document_type="VEHICLE_REGISTRATION", department="Vehicle Services", fee="150",
                            currency="AED", processing_days=3, validity_months=12,
                            required_documents=["Current vehicle registration"]),
}


def require_local() -> None:
    if config.storage_mode() != "local":
        sys.exit("Refusing to run: set GOVEASE_STORAGE_MODE=local first (this script only writes the local database).")


def demo_processes(service) -> list:
    report = []
    for sid, cfg in RENEWALS.items():
        if service.repo.get_service(sid):
            report.append(f"{sid}: exists, kept")
            continue
        out = service.create_process(
            OPERATOR, service_id=sid, reason="Local demonstration process", service_type="RENEWAL",
            description=f"{cfg['name_en']}. Demonstration values, not official.",
            eligibility_rules={"renewal_window_days": 90, "allow_expired": True}, eligibility_notes=[
                "Demonstration process for local development"],
            workflow_stages=["SUBMISSION", "REVIEW", "CORRECTION", "APPROVAL", "PAYMENT", "ISSUANCE"],
            **cfg, **COMMON)
        report.append(f"{sid}: created version {out['process_version']} (demonstration)")
    import seed_issuance_demo
    report += seed_issuance_demo.seed("Civil Registry", service=service)
    return report


def import_aws(service) -> list:
    """Read-only copies of the workshop tables."""
    import boto3
    ddb = boto3.resource("dynamodb", region_name=config.region())
    report, store, ts = [], service.repo.store, now_iso()
    for row in ddb.Table("workshop-govease-services").scan()["Items"]:
        if service.repo.get_service(row["service_id"]):
            report.append(f"service {row['service_id']}: local version kept")
            continue
        store.put(service.repo.services_name, {**row, "imported_from": "workshop-govease-services",
                                               "imported_at": ts}, condition="attribute_not_exists(service_id)")
        report.append(f"service {row['service_id']}: imported")
    for row in ddb.Table("workshop-govease-applications").scan()["Items"]:
        aid = str(row.get("application_id", ""))
        if not aid.startswith("APP-"):
            continue  # records of other tools (for example PLANNER#...) are not applications
        if service.repo.get_application(aid):
            report.append(f"application {aid}: local copy kept")
            continue
        store.put(service.repo.applications_name, {**row, "imported_from": "workshop-govease-applications",
                                                   "imported_at": ts}, condition="attribute_not_exists(application_id)")
        report.append(f"application {aid}: imported")
    import link_existing_citizens
    for row in ddb.Table("workshop-govease-citizens").scan()["Items"]:
        cid = row["citizen_id"]
        if service.repo.get("CITIZEN", cid):
            report.append(f"citizen {cid}: local record kept")
            continue
        try:
            service.repo.txn().put(link_existing_citizens._citizen_item(row)).put(
                service._audit(OPERATOR, "CREATE", "CITIZEN", cid, {"source": "workshop-govease-citizens"})).commit(
                "exists")
            report.append(f"citizen {cid}: imported (not linked to any account)")
        except Conflict:
            report.append(f"citizen {cid}: exists")
    return report


def main(import_from_aws: bool) -> int:
    require_local()
    store = local_store()
    created = store.initialize()
    print(f"Mode: storage LOCAL, database {store.path} ({'created' if created else 'exists'})")
    if store.get_setting("departments") is None:
        store.put_setting("departments", DEPARTMENTS)
        print("Settings: departments set")
    store.set_meta("initialized_at", now_iso())
    from govease_core.service import GovEase
    service = GovEase(Repository())
    try:
        for line in demo_processes(service):
            print("  " + line)
        if import_from_aws:
            print("Importing from AWS (read only):")
            for line in import_aws(service):
                print("  " + line)
    except DomainError as exc:
        print(f"Stopped: {exc.message}")
        return 1
    counts = {name: store.count(name) for name in ("workshop-govease-records", "workshop-govease-services",
                                                   "workshop-govease-applications")}
    print("Items:", ", ".join(f"{k.split('-')[-1]} {v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--import-aws", action="store_true")
    try:
        sys.exit(main(parser.parse_args().import_aws))
    except Exception as exc:  # noqa: BLE001 - e.g. no AWS credentials for --import-aws
        sys.exit(f"Failed: {type(exc).__name__}: {exc}")
