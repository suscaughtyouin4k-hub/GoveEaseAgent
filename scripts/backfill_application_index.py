"""Add application index items to the records table for applications that do not
have one yet, so legacy applications appear in list_applications.

Reads the applications table and never writes to it. Each index item is written
only if it does not exist. Safe to re-run.

    pip install boto3
    python scripts/backfill_application_index.py [--dry-run]
"""
import os
import sys
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "us-west-2")


def main(dry_run: bool) -> int:
    ssm = boto3.client("ssm", region_name=REGION)
    param = lambda n: ssm.get_parameter(Name=f"/app/workshop/govease/{n}")["Parameter"]["Value"]  # noqa: E731
    apps, records = param("applications-table"), param("records-table")
    ddb = boto3.resource("dynamodb", region_name=REGION)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    created = skipped = 0
    kwargs = {}
    while True:
        page = ddb.Table(apps).scan(**kwargs)
        for app in page.get("Items", []):
            aid = app["application_id"]
            status = app.get("status", "SUBMITTED")
            ts = app.get("created_at", now)
            item = {"pk": f"APPLICATION#{aid}", "sk": "META", "entity_type": "APPLICATION_INDEX",
                    "application_id": aid, "citizen_id": app.get("citizen_id", "UNKNOWN"),
                    "service_id": app.get("service_id", "UNKNOWN"), "status": status, "created_at": ts,
                    "updated_at": app.get("updated_at", ts), "backfilled_at": now,
                    "gsi1pk": f"CITIZEN#{app.get('citizen_id', 'UNKNOWN')}", "gsi1sk": f"APPLICATION#{ts}",
                    "gsi2pk": f"APPLICATION#STATUS#{status}", "gsi2sk": app.get("updated_at", ts)}
            if dry_run:
                print("would index", aid, status)
                created += 1
                continue
            try:
                ddb.Table(records).put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
                created += 1
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                skipped += 1
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    print(f"{'would create' if dry_run else 'created'} {created}, already indexed {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main("--dry-run" in sys.argv))
