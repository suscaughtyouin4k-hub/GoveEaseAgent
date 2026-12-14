"""Storage for GovEase, in one of two explicitly selected modes (GOVEASE_STORAGE_MODE):

- aws (default): DynamoDB - the records table (single-table design) and the existing services and
  applications tables. Existing tables are never re-created; every create uses a condition so nothing
  is overwritten.
- local: a persistent SQLite file (local_store.py) with the same items, keys, indexes, expressions and
  transaction semantics, for development when the AWS tables cannot be provisioned.

Repository() returns the implementation for the selected mode. The mode is never changed because of an
AWS error.
"""
import logging
from functools import lru_cache

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from . import config
from .common import Conflict, NotConfigured

log = logging.getLogger(__name__)
META = "META"


@lru_cache(maxsize=None)
def _resource():
    return boto3.resource("dynamodb", region_name=config.region())


_STORES: dict = {}


def local_store():
    """The SQLite store at GOVEASE_LOCAL_DB (one per path, shared by threads)."""
    from .local_store import LocalStore
    path = config.local_db_path()
    if path not in _STORES:
        _STORES[path] = LocalStore(path)
    return _STORES[path]


def reset():
    _resource.cache_clear()
    for store in _STORES.values():
        store.close()
    _STORES.clear()


# ---- key builders ---------------------------------------------------------------------------
def key(entity: str, entity_id: str) -> dict:
    return {"pk": f"{entity}#{entity_id}", "sk": META}


def unique_key(kind: str, value: str) -> dict:
    return {"pk": f"UNIQUE#{kind}#{value}", "sk": META}


class Txn:
    """Collects TransactWriteItems operations. Native Python values are accepted
    because the resource-backed client serializes them."""

    def __init__(self, repo: "Repository"):
        self.repo = repo
        self.ops = []

    def put(self, item: dict, *, table: str | None = None, new: bool = True, key_attr: str = "pk",
            condition: str | None = None, values: dict | None = None):
        op = {"TableName": table or self.repo.records_name, "Item": item}
        if condition:
            op["ConditionExpression"] = condition
            if values:
                op["ExpressionAttributeValues"] = values
        elif new:
            op["ConditionExpression"] = f"attribute_not_exists({key_attr})"
        self.ops.append({"Put": op})
        return self

    def update(self, item_key: dict, expression: str, values: dict, *, names: dict | None = None,
               condition: str | None = None, table: str | None = None):
        op = {"TableName": table or self.repo.records_name, "Key": item_key,
              "UpdateExpression": expression, "ExpressionAttributeValues": values}
        if names:
            op["ExpressionAttributeNames"] = names
        if condition:
            op["ConditionExpression"] = condition
        self.ops.append({"Update": op})
        return self

    def delete(self, item_key: dict, *, table: str | None = None):
        self.ops.append({"Delete": {"TableName": table or self.repo.records_name, "Key": item_key}})
        return self

    def check(self, item_key: dict, condition: str, *, values: dict | None = None,
              names: dict | None = None, table: str | None = None):
        op = {"TableName": table or self.repo.records_name, "Key": item_key, "ConditionExpression": condition}
        if values:
            op["ExpressionAttributeValues"] = values
        if names:
            op["ExpressionAttributeNames"] = names
        self.ops.append({"ConditionCheck": op})
        return self

    def commit(self, conflict_message: str):
        if not self.ops:
            return
        if getattr(self.repo, "mode", "aws") == "local":
            from .local_store import ConditionFailed
            try:
                self.repo.store.transact(self.ops)
            except ConditionFailed:
                log.info("local transaction cancelled")
                raise Conflict(conflict_message) from None
            return
        try:
            _resource().meta.client.transact_write_items(TransactItems=self.ops)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("TransactionCanceledException", "ConditionalCheckFailedException"):
                reasons = [r.get("Code") for r in exc.response.get("CancellationReasons", [])]
                log.info("transaction cancelled: %s", reasons)
                raise Conflict(conflict_message) from None
            raise


class DynamoRepository:
    mode = "aws"

    def __init__(self):
        self.services_name = config.get("services_table")
        self.applications_name = config.get("applications_table")
        self._records_name = config.get("records_table")

    # ---- tables -------------------------------------------------------------------------
    @property
    def has_records(self) -> bool:
        return bool(self._records_name)

    @property
    def records_name(self) -> str:
        if not self._records_name:
            raise NotConfigured("The records table is not configured. Run scripts/provision_records_table.sh")
        return self._records_name

    def _records(self):
        return _resource().Table(self.records_name)

    def txn(self) -> Txn:
        return Txn(self)

    # ---- records table ------------------------------------------------------------------
    def get(self, entity: str, entity_id: str) -> dict | None:
        return self._records().get_item(Key=key(entity, entity_id), ConsistentRead=True).get("Item")

    def get_key(self, item_key: dict) -> dict | None:
        return self._records().get_item(Key=item_key, ConsistentRead=True).get("Item")

    def query(self, pk_value: str, *, index: str | None = None, sk_prefix: str | None = None,
              sk_between: tuple | None = None, newest_first: bool = False, limit: int = 50) -> list:
        n = index or ""
        cond = Key(f"{n}pk" if index else "pk").eq(pk_value)
        sk_name = f"{n}sk" if index else "sk"
        if sk_prefix:
            cond = cond & Key(sk_name).begins_with(sk_prefix)
        elif sk_between:
            cond = cond & Key(sk_name).between(*sk_between)
        kwargs = {"KeyConditionExpression": cond, "ScanIndexForward": not newest_first, "Limit": limit}
        if index:
            kwargs["IndexName"] = index
        return self._records().query(**kwargs).get("Items", [])

    def query_all(self, pk_value: str, *, index: str | None = None, sk_prefix: str | None = None,
                  sk_between: tuple | None = None, max_items: int = 1000) -> list:
        """Like query, but follows pages up to max_items (for dashboards and reports)."""
        n = index or ""
        cond = Key(f"{n}pk" if index else "pk").eq(pk_value)
        sk_name = f"{n}sk" if index else "sk"
        if sk_prefix:
            cond = cond & Key(sk_name).begins_with(sk_prefix)
        elif sk_between:
            cond = cond & Key(sk_name).between(*sk_between)
        kwargs = {"KeyConditionExpression": cond, "ScanIndexForward": False}
        if index:
            kwargs["IndexName"] = index
        items = []
        while len(items) < max_items:
            page = self._records().query(**kwargs)
            items += page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return items[:max_items]

    def next_counter(self, counter_pk: str) -> int:
        resp = self._records().update_item(
            Key={"pk": counter_pk, "sk": META}, UpdateExpression="ADD seq :one",
            ExpressionAttributeValues={":one": 1}, ReturnValues="UPDATED_NEW")
        return int(resp["Attributes"]["seq"])

    def put_best_effort(self, items: list) -> None:
        """Write derived items (index, audit) for legacy callers without failing the call."""
        if not self.has_records:
            return
        table = self._records()
        for item in items:
            try:
                table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            except ClientError as exc:
                log.warning("best-effort write of %s failed: %s", item.get("pk"), exc.response["Error"]["Code"])

    # ---- existing tables ----------------------------------------------------------------
    def get_application(self, application_id: str) -> dict | None:
        return _resource().Table(self.applications_name).get_item(
            Key={"application_id": application_id}, ConsistentRead=True).get("Item")

    def put_application(self, item: dict) -> None:
        try:
            _resource().Table(self.applications_name).put_item(
                Item=item, ConditionExpression="attribute_not_exists(application_id)")
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict("An application with this id already exists") from None
            raise

    def scan_services(self) -> list:
        table = _resource().Table(self.services_name)
        resp = table.scan()
        items = resp.get("Items", [])
        while "LastEvaluatedKey" in resp:
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items += resp.get("Items", [])
        return items

    def get_service(self, service_id: str) -> dict | None:
        return _resource().Table(self.services_name).get_item(Key={"service_id": service_id}).get("Item")

    def update_service(self, service_id: str, sets: dict) -> dict:
        names = {f"#f{i}": k for i, k in enumerate(sets)}
        expr = "SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(sets)))
        values = {f":v{i}": val for i, val in enumerate(sets.values())}
        try:
            return _resource().Table(self.services_name).update_item(
                Key={"service_id": service_id}, UpdateExpression=expr, ExpressionAttributeNames=names,
                ExpressionAttributeValues=values, ConditionExpression="attribute_exists(service_id)",
                ReturnValues="ALL_NEW")["Attributes"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict(f"Service {service_id} does not exist") from None
            raise

    def put_service(self, item: dict) -> None:
        try:
            _resource().Table(self.services_name).put_item(
                Item=item, ConditionExpression="attribute_not_exists(service_id)")
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict(f"Service {item['service_id']} already exists") from None
            raise


class LocalRepository:
    """SQLite implementation with the same methods and behaviour as DynamoRepository."""
    mode = "local"
    records_name = "workshop-govease-records"
    services_name = "workshop-govease-services"
    applications_name = "workshop-govease-applications"
    has_records = True

    def __init__(self):
        self.store = local_store()
        if not self.store.initialized():
            raise NotConfigured(f"GOVEASE_STORAGE_MODE=local, but the local database {self.store.path} is not "
                                "initialized. Run: python scripts/init_local_db.py")

    def txn(self) -> Txn:
        return Txn(self)

    def get(self, entity: str, entity_id: str) -> dict | None:
        return self.store.get(self.records_name, key(entity, entity_id))

    def get_key(self, item_key: dict) -> dict | None:
        return self.store.get(self.records_name, item_key)

    def query(self, pk_value: str, *, index: str | None = None, sk_prefix: str | None = None,
              sk_between: tuple | None = None, newest_first: bool = False, limit: int = 50) -> list:
        return self.store.query(self.records_name, pk_value, index=index, sk_prefix=sk_prefix,
                                sk_between=sk_between, descending=newest_first, limit=limit)

    def query_all(self, pk_value: str, *, index: str | None = None, sk_prefix: str | None = None,
                  sk_between: tuple | None = None, max_items: int = 1000) -> list:
        return self.store.query(self.records_name, pk_value, index=index, sk_prefix=sk_prefix,
                                sk_between=sk_between, descending=True, limit=max_items)

    def next_counter(self, counter_pk: str) -> int:
        item = self.store.update(self.records_name, {"pk": counter_pk, "sk": META}, "ADD seq :one",
                                 values={":one": 1})
        return int(item["seq"])

    def put_best_effort(self, items: list) -> None:
        from .local_store import ConditionFailed
        for item in items:
            try:
                self.store.put(self.records_name, item, condition="attribute_not_exists(pk)")
            except ConditionFailed:
                log.warning("best-effort write of %s skipped: it already exists", item.get("pk"))

    def get_application(self, application_id: str) -> dict | None:
        return self.store.get(self.applications_name, {"application_id": application_id})

    def put_application(self, item: dict) -> None:
        from .local_store import ConditionFailed
        try:
            self.store.put(self.applications_name, item, condition="attribute_not_exists(application_id)")
        except ConditionFailed:
            raise Conflict("An application with this id already exists") from None

    def scan_services(self) -> list:
        return self.store.scan(self.services_name)

    def get_service(self, service_id: str) -> dict | None:
        return self.store.get(self.services_name, {"service_id": service_id})

    def update_service(self, service_id: str, sets: dict) -> dict:
        from .local_store import ConditionFailed
        names = {f"#f{i}": k for i, k in enumerate(sets)}
        expr = "SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(sets)))
        values = {f":v{i}": val for i, val in enumerate(sets.values())}
        try:
            return self.store.update(self.services_name, {"service_id": service_id}, expr, names=names,
                                     values=values, condition="attribute_exists(service_id)")
        except ConditionFailed:
            raise Conflict(f"Service {service_id} does not exist") from None

    def put_service(self, item: dict) -> None:
        from .local_store import ConditionFailed
        try:
            self.store.put(self.services_name, item, condition="attribute_not_exists(service_id)")
        except ConditionFailed:
            raise Conflict(f"Service {item['service_id']} already exists") from None


class Repository:
    """Repository() returns the implementation for the selected GOVEASE_STORAGE_MODE (aws or local).
    There is no automatic fallback: an AWS error never switches the mode."""

    def __new__(cls):
        return LocalRepository() if config.storage_mode() == "local" else DynamoRepository()
