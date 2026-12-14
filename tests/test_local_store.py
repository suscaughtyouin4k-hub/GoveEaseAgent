"""The SQLite store (LOCAL mode) behaves like DynamoDB for every operation the backend uses: the same
operations run against moto's DynamoDB and the local store and must give the same items and outcomes."""
import threading
from decimal import Decimal

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from govease_core.local_store import ConditionFailed, ExpressionError, LocalStore, apply_update, evaluate_condition

T = "workshop-govease-records"
ITEM = {"pk": "APP#1", "sk": "META", "status": "SUBMITTED", "version": 1, "history": [{"s": "SUBMITTED"}],
        "admin_hold": {"reason": "X"}, "fee": Decimal("100"), "tags": ["a"], "flag": True, "gsi1pk": "CIT#1",
        "gsi1sk": "APP#2026"}

UPDATES = [
    ("SET #s = :s, updated_at = :now, version = version + :one", {"#s": "status"},
     {":s": "UNDER_REVIEW", ":now": "2026-12-12", ":one": 1}),
    ("SET history = list_append(if_not_exists(history, :empty), :entry)", None, {":empty": [], ":entry": [{"s": "X"}]}),
    ("SET newlist = list_append(if_not_exists(newlist, :empty), :entry)", None, {":empty": [], ":entry": [1]}),
    ("SET admin_hold.resolution = :r", None, {":r": {"action": "CLOSED"}}),
    ("SET created_at = if_not_exists(created_at, :now), version = :v", None, {":now": "T", ":v": 7}),
    ("REMOVE admin_hold, tags", None, None),
    ("SET a = :a REMOVE flag", None, {":a": "x"}),
    ("ADD seq :one", None, {":one": 1}),
    ("ADD fee :n", None, {":n": Decimal("2.5")}),
    ("SET fee = fee - :n", None, {":n": 1}),
    ("SET #x.#y = :v", {"#x": "admin_hold", "#y": "reason"}, {":v": "Y"}),
]
CONDITIONS = [
    ("attribute_not_exists(pk)", None, None),
    ("attribute_exists(pk)", None, None),
    ("version = :v", None, {":v": 1}),
    ("version = :v", None, {":v": 2}),
    ("#s = :cur AND (attribute_not_exists(version) OR version = :v)", {"#s": "status"}, {":cur": "SUBMITTED", ":v": 1}),
    ("#s IN (:a, :b)", {"#s": "status"}, {":a": "PAID", ":b": "SUBMITTED"}),
    ("#s IN (:a, :b)", {"#s": "status"}, {":a": "PAID", ":b": "FAILED"}),
    ("NOT #s = :a", {"#s": "status"}, {":a": "PAID"}),
    ("fee > :n AND fee <= :m", None, {":n": 50, ":m": 100}),
    ("begins_with(gsi1sk, :p)", None, {":p": "APP#"}),
    ("attribute_exists(admin_hold.reason)", None, None),
    ("version BETWEEN :a AND :b", None, {":a": 0, ":b": 5}),
    ("flag = :t", None, {":t": True}),
    ("not_here <> :x", None, {":x": "y"}),
]


@pytest.fixture
def both(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        attrs = ["pk", "sk", "gsi1pk", "gsi1sk"]
        table = ddb.create_table(
            TableName=T, BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in attrs],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[{"IndexName": "gsi1", "Projection": {"ProjectionType": "ALL"}, "KeySchema": [
                {"AttributeName": "gsi1pk", "KeyType": "HASH"}, {"AttributeName": "gsi1sk", "KeyType": "RANGE"}]}])
        store = LocalStore(tmp_path / "t.db")
        store.initialize()
        yield table, store


def _dynamo_update(table, key, expr, names, values, condition=None):
    kw = {"Key": key, "UpdateExpression": expr, "ReturnValues": "ALL_NEW"}
    if names:
        kw["ExpressionAttributeNames"] = names
    if values:
        kw["ExpressionAttributeValues"] = values
    if condition:
        kw["ConditionExpression"] = condition
    return table.update_item(**kw)["Attributes"]


@pytest.mark.parametrize("expr,names,values", UPDATES)
def test_updates_match_dynamodb(both, expr, names, values):
    table, store = both
    table.put_item(Item=ITEM)
    store.put(T, ITEM)
    expected = _dynamo_update(table, {"pk": "APP#1", "sk": "META"}, expr, names, values)
    actual = store.update(T, {"pk": "APP#1", "sk": "META"}, expr, names, values)
    assert actual == expected


@pytest.mark.parametrize("cond,names,values", CONDITIONS)
def test_conditions_match_dynamodb(both, cond, names, values):
    table, store = both
    table.put_item(Item=ITEM)
    store.put(T, ITEM)
    kw = {"Item": {**ITEM, "status": "CHANGED"}, "ConditionExpression": cond}
    if names:
        kw["ExpressionAttributeNames"] = names
    if values:
        kw["ExpressionAttributeValues"] = values
    try:
        table.put_item(**kw)
        dynamo_ok = True
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "ConditionalCheckFailedException"
        dynamo_ok = False
    try:
        store.put(T, kw["Item"], cond, names, values)
        local_ok = True
    except ConditionFailed:
        local_ok = False
    assert local_ok == dynamo_ok, cond


def test_update_creates_missing_item_and_conditions_on_missing_items(both):
    table, store = both
    expected = _dynamo_update(table, {"pk": "C#1", "sk": "META"}, "ADD seq :one", None, {":one": 1})
    assert store.update(T, {"pk": "C#1", "sk": "META"}, "ADD seq :one", values={":one": 1}) == expected
    with pytest.raises(ClientError):
        _dynamo_update(table, {"pk": "X", "sk": "META"}, "SET a = :a", None, {":a": 1}, "attribute_exists(pk)")
    with pytest.raises(ConditionFailed):
        store.update(T, {"pk": "X", "sk": "META"}, "SET a = :a", values={":a": 1}, condition="attribute_exists(pk)")
    assert store.get(T, {"pk": "X", "sk": "META"}) is None


def test_queries_match_dynamodb(both):
    from boto3.dynamodb.conditions import Key
    table, store = both
    for i in range(6):
        item = {"pk": f"P#{i % 2}", "sk": f"S#{i:02d}", "gsi1pk": "G", "gsi1sk": f"T#{5 - i}", "n": i}
        if i == 3:
            item.pop("gsi1sk")  # not in the index, like DynamoDB
        table.put_item(Item=item)
        store.put(T, item)
    cases = [
        (dict(KeyConditionExpression=Key("pk").eq("P#0")), dict(pk_value="P#0")),
        (dict(KeyConditionExpression=Key("pk").eq("P#1") & Key("sk").begins_with("S#0"), ScanIndexForward=False),
         dict(pk_value="P#1", sk_prefix="S#0", descending=True)),
        (dict(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("G")), dict(pk_value="G", index="gsi1")),
        (dict(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("G") & Key("gsi1sk").between("T#1", "T#4"),
              Limit=2), dict(pk_value="G", index="gsi1", sk_between=("T#1", "T#4"), limit=2)),
    ]
    for dynamo_kw, local_kw in cases:
        assert store.query(T, **local_kw) == table.query(**dynamo_kw)["Items"], local_kw


def test_transactions_are_all_or_nothing(both):
    _, store = both
    store.put(T, {"pk": "A", "sk": "META", "v": 1})
    ops = [{"Put": {"TableName": T, "Item": {"pk": "B", "sk": "META"}, "ConditionExpression": "attribute_not_exists(pk)"}},
           {"Update": {"TableName": T, "Key": {"pk": "A", "sk": "META"}, "UpdateExpression": "SET v = :n",
                       "ExpressionAttributeValues": {":n": 2, ":old": 5}, "ConditionExpression": "v = :old"}}]
    with pytest.raises(ConditionFailed):
        store.transact(ops)
    assert store.get(T, {"pk": "B", "sk": "META"}) is None and store.get(T, {"pk": "A", "sk": "META"})["v"] == 1
    with pytest.raises(ExpressionError):  # one item twice in a transaction, refused like DynamoDB
        store.transact([{"Delete": {"TableName": T, "Key": {"pk": "A", "sk": "META"}}},
                        {"ConditionCheck": {"TableName": T, "Key": {"pk": "A", "sk": "META"},
                                            "ConditionExpression": "attribute_exists(pk)"}}])


def test_data_persists_and_counters_are_atomic_across_threads(tmp_path):
    from govease_core.repository import META
    store = LocalStore(tmp_path / "p.db")
    store.initialize()
    errors = []

    def bump():
        try:
            for _ in range(25):
                store.update(T, {"pk": "COUNTER#X", "sk": META}, "ADD seq :one", values={":one": 1})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=bump) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    reopened = LocalStore(tmp_path / "p.db")
    assert reopened.get(T, {"pk": "COUNTER#X", "sk": META})["seq"] == 100


def test_invalid_expressions_are_rejected():
    with pytest.raises(ExpressionError):
        evaluate_condition("version = :missing", {}, None, {})
    with pytest.raises(ExpressionError):
        apply_update({"pk": "a"}, "SET a.b = :v", None, {":v": 1})  # parent map does not exist
    with pytest.raises(ExpressionError):
        apply_update({"pk": "a"}, "SET x = y", None, None)  # y does not exist
