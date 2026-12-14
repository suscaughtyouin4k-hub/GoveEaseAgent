"""Persistent SQLite storage for GovEase LOCAL mode (GOVEASE_STORAGE_MODE=local).

It stores the same items as the DynamoDB tables (records single table with gsi1-gsi3, services,
applications) and evaluates the DynamoDB expression subset the backend uses, so the service code,
validation and authorization rules are identical in both modes:
- UpdateExpression: SET (=, +, -, if_not_exists, list_append, nested map paths), REMOVE, ADD;
- ConditionExpression: =, <>, <, <=, >, >=, BETWEEN, IN, AND, OR, NOT, parentheses,
  attribute_exists, attribute_not_exists, begins_with, contains, size;
- queries on the table key and the three GSIs with begins_with / between and both sort orders;
- all-or-nothing transactions with conditions (TransactWriteItems semantics, including the rule that one
  transaction may touch an item only once).
Numbers are returned as Decimal, like boto3's DynamoDB resource.
"""
import base64
import json
import os
import re
import sqlite3
import threading
import time
from decimal import Decimal
from pathlib import Path

SCHEMA_VERSION = 1
GSI = ("gsi1", "gsi2", "gsi3")
# table -> (partition key, sort key or None)
TABLE_KEYS = {"workshop-govease-records": ("pk", "sk"),
              "workshop-govease-services": ("service_id", None),
              "workshop-govease-applications": ("application_id", None)}


class ConditionFailed(Exception):
    """A condition in a write or transaction was false (ConditionalCheckFailed / TransactionCanceled)."""


class ExpressionError(ValueError):
    """The expression is not valid, or uses a feature this store does not support."""


# ---- values ------------------------------------------------------------------------------------
def _encode(value):
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, Decimal)):
        return {"$n": str(value)}
    if isinstance(value, float):
        return {"$n": repr(value)}
    if isinstance(value, bytes):
        return {"$b": base64.b64encode(value).decode()}
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return {"$set": [_encode(v) for v in sorted(value, key=str)]}
    raise TypeError(f"Unsupported type for storage: {type(value).__name__}")


def _decode(value):
    if isinstance(value, dict):
        if set(value) == {"$n"}:
            return Decimal(value["$n"])
        if set(value) == {"$b"}:
            return base64.b64decode(value["$b"])
        if set(value) == {"$set"}:
            return {_decode(v) for v in value["$set"]}
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def _norm(value):
    """Python values as DynamoDB returns them (numbers as Decimal)."""
    return _decode(_encode(value))


# ---- expressions ---------------------------------------------------------------------------------
_TOKEN = re.compile(r"\s*(?:(<>|<=|>=|=|<|>|\(|\)|,|\.|\[|\]|\+|-)|(:[A-Za-z0-9_]+)|(#[A-Za-z0-9_]+)|"
                    r"([A-Za-z_][A-Za-z0-9_\-]*)|(\d+))")
_KEYWORDS = {"AND", "OR", "NOT", "IN", "BETWEEN", "SET", "REMOVE", "ADD", "DELETE"}
_MISSING = object()


def _tokens(text: str) -> list:
    out, pos = [], 0
    text = text or ""
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ExpressionError(f"Cannot parse expression near: {text[pos:pos + 20]!r}")
        punct, val, name, word, num = m.groups()
        if punct:
            out.append(("P", punct))
        elif val:
            out.append(("V", val))
        elif name:
            out.append(("N", name))
        elif word:
            out.append(("K", word.upper()) if word.upper() in _KEYWORDS else ("W", word))
        else:
            out.append(("I", int(num)))
        pos = m.end()
    return out


class _Parser:
    def __init__(self, text, names, values):
        self.t, self.i = _tokens(text), 0
        self.names, self.values = names or {}, values or {}

    def peek(self, kind=None, value=None, offset=0):
        if self.i + offset >= len(self.t):
            return None
        tok = self.t[self.i + offset]
        if kind and tok[0] != kind or value is not None and tok[1] != value:
            return None
        return tok

    def take(self, kind=None, value=None):
        tok = self.peek(kind, value)
        if not tok:
            raise ExpressionError(f"Expected {value or kind} at token {self.i} of {self.t}")
        self.i += 1
        return tok

    def done(self):
        return self.i >= len(self.t)

    # paths and operands
    def path(self) -> list:
        parts = [self._name()]
        while True:
            if self.peek("P", "."):
                self.take()
                parts.append(self._name())
            elif self.peek("P", "["):
                self.take()
                parts.append(self.take("I")[1])
                self.take("P", "]")
            else:
                return parts

    def _name(self):
        kind, text = self.take()
        if kind == "N":
            if text not in self.names:
                raise ExpressionError(f"Undefined attribute name {text}")
            return self.names[text]
        if kind == "W":
            return text
        raise ExpressionError(f"Expected an attribute name, got {text}")

    def operand(self):
        """Returns a function item -> value (or _MISSING)."""
        if self.peek("V"):
            name = self.take()[1]
            if name not in self.values:
                raise ExpressionError(f"Undefined value {name}")
            value = _norm(self.values[name])
            return lambda item: value
        if self.peek("W") and self.peek("P", "(", 1):
            fn = self.take()[1]
            self.take("P", "(")
            args = []
            while not self.peek("P", ")"):
                if fn in ("if_not_exists", "attribute_exists", "attribute_not_exists", "size") and not args:
                    p = self.path()
                    args.append(("path", p))
                else:
                    args.append(("op", self.operand()))
                if self.peek("P", ","):
                    self.take()
            self.take("P", ")")
            return self._function(fn, args)
        p = self.path()
        return lambda item: _get(item, p)

    def _function(self, fn, args):
        if fn == "if_not_exists":
            p, default = args[0][1], args[1][1]
            return lambda item: (lambda v: default(item) if v is _MISSING else v)(_get(item, p))
        if fn == "list_append":
            a, b = args[0][1], args[1][1]

            def append(item):
                x, y = a(item), b(item)
                if not isinstance(x, list) or not isinstance(y, list):
                    raise ExpressionError("list_append needs two lists")
                return x + y
            return append
        if fn == "size":
            p = args[0][1]
            return lambda item: (lambda v: _MISSING if v is _MISSING else Decimal(len(v)))(_get(item, p))
        if fn in ("attribute_exists", "attribute_not_exists"):
            p = args[0][1]
            want = fn == "attribute_exists"
            return lambda item: (_get(item, p) is not _MISSING) == want
        if fn in ("begins_with", "contains"):
            a, b = args[0][1], args[1][1]

            def check(item):
                x, y = a(item), b(item)
                if x is _MISSING or y is _MISSING:
                    return False
                if fn == "begins_with":
                    return isinstance(x, str) and isinstance(y, str) and x.startswith(y)
                return y in x if isinstance(x, (str, list, set)) else False
            return check
        raise ExpressionError(f"Unsupported function {fn}")

    # update expression
    def value_expression(self):
        left = self.operand()
        if self.peek("P", "+") or self.peek("P", "-"):
            op = self.take()[1]
            right = self.operand()

            def arith(item):
                x, y = left(item), right(item)
                if not isinstance(x, Decimal) or not isinstance(y, Decimal):
                    raise ExpressionError("+ and - need numbers")
                return x + y if op == "+" else x - y
            return arith
        return left

    def update(self):
        actions = []
        while not self.done():
            clause = self.take("K")[1]
            while True:
                if clause == "SET":
                    p = self.path()
                    self.take("P", "=")
                    actions.append(("SET", p, self.value_expression()))
                elif clause == "REMOVE":
                    actions.append(("REMOVE", self.path(), None))
                elif clause == "ADD":
                    p = self.path()
                    actions.append(("ADD", p, self.operand()))
                else:
                    raise ExpressionError(f"Unsupported clause {clause}")
                if self.peek("P", ","):
                    self.take()
                    continue
                break
        return actions

    # condition expression
    def condition(self):
        return self._or()

    def _or(self):
        left = self._and()
        while self.peek("K", "OR"):
            self.take()
            right = self._and()
            left = (lambda a, b: lambda item: a(item) or b(item))(left, right)
        return left

    def _and(self):
        left = self._not()
        while self.peek("K", "AND"):
            self.take()
            right = self._not()
            left = (lambda a, b: lambda item: a(item) and b(item))(left, right)
        return left

    def _not(self):
        if self.peek("K", "NOT"):
            self.take()
            inner = self._not()
            return lambda item: not inner(item)
        return self._primary()

    def _primary(self):
        if self.peek("P", "("):
            self.take()
            inner = self._or()
            self.take("P", ")")
            return inner
        left = self.operand()
        if self.peek("P") and self.peek()[1] in ("=", "<>", "<", "<=", ">", ">="):
            op = self.take()[1]
            right = self.operand()
            return lambda item: _compare(op, left(item), right(item))
        if self.peek("K", "BETWEEN"):
            self.take()
            low = self.operand()
            self.take("K", "AND")
            high = self.operand()
            return lambda item: _compare(">=", left(item), low(item)) and _compare("<=", left(item), high(item))
        if self.peek("K", "IN"):
            self.take()
            self.take("P", "(")
            options = [self.operand()]
            while self.peek("P", ","):
                self.take()
                options.append(self.operand())
            self.take("P", ")")
            return lambda item: any(_compare("=", left(item), o(item)) for o in options)
        return lambda item: left(item) is True  # a function such as attribute_exists


def _compare(op, x, y):
    if x is _MISSING or y is _MISSING:
        return op == "<>" and not (x is _MISSING and y is _MISSING)
    if op == "=":
        return type(x) is type(y) and x == y
    if op == "<>":
        return not (type(x) is type(y) and x == y)
    if type(x) is not type(y) or not isinstance(x, (str, Decimal, bytes)):
        return False
    return {"<": x < y, "<=": x <= y, ">": x > y, ">=": x >= y}[op]


def _get(item, path):
    current = item
    for part in path:
        if isinstance(part, int):
            if not isinstance(current, list) or part >= len(current):
                return _MISSING
            current = current[part]
        else:
            if not isinstance(current, dict) or part not in current:
                return _MISSING
            current = current[part]
    return current


def _set(item, path, value):
    current = item
    for part in path[:-1]:
        nxt = current.get(part, _MISSING) if isinstance(current, dict) else _MISSING
        if not isinstance(nxt, (dict, list)):
            raise ExpressionError("The document path provided in the update expression is invalid for update")
        current = nxt
    last = path[-1]
    if isinstance(last, int):
        if not isinstance(current, list):
            raise ExpressionError("List index used on a non-list")
        if last >= len(current):
            current.append(value)
        else:
            current[last] = value
    elif isinstance(current, dict):
        current[last] = value
    else:
        raise ExpressionError("The document path provided in the update expression is invalid for update")


def _remove(item, path):
    parent = _get(item, path[:-1]) if len(path) > 1 else item
    last = path[-1]
    if isinstance(parent, dict):
        parent.pop(last, None)
    elif isinstance(parent, list) and isinstance(last, int) and last < len(parent):
        parent.pop(last)


def evaluate_condition(expression, item, names=None, values=None) -> bool:
    if not expression:
        return True
    parser = _Parser(expression, names, values)
    fn = parser.condition()
    if not parser.done():
        raise ExpressionError(f"Unexpected text in condition: {expression}")
    return bool(fn(item or {}))


def apply_update(item: dict, expression: str, names=None, values=None) -> dict:
    """A new item with the update applied (the input is not changed)."""
    parser = _Parser(expression, names, values)
    actions = parser.update()
    before = json.loads(json.dumps(_encode(item)))
    snapshot = _decode(before)  # every right-hand side reads the item before the update, like DynamoDB
    result = _decode(json.loads(json.dumps(before)))
    for kind, path, fn in actions:
        if kind == "SET":
            value = fn(snapshot)
            if value is _MISSING:
                raise ExpressionError("The provided expression refers to an attribute that does not exist")
            _set(result, path, value)
        elif kind == "REMOVE":
            _remove(result, path)
        elif kind == "ADD":
            add = fn(snapshot)
            current = _get(result, path)
            if current is _MISSING:
                _set(result, path, add)
            elif isinstance(current, Decimal) and isinstance(add, Decimal):
                _set(result, path, current + add)
            elif isinstance(current, set) and isinstance(add, set):
                _set(result, path, current | add)
            else:
                raise ExpressionError("ADD needs a number or a set")
    return result


# ---- the store --------------------------------------------------------------------------------------
class LocalStore:
    """One SQLite file. Thread-safe: one connection per thread, writes in IMMEDIATE transactions."""

    def __init__(self, path):
        self.path = str(path)
        self._local = threading.local()

    # connection and schema
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def initialized(self) -> bool:
        if not Path(self.path).exists():
            return False
        row = self._conn().execute("SELECT name FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
        return bool(row)

    def initialize(self) -> bool:
        """Create the schema if missing. Returns True if it was created now."""
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        created = not self.initialized()
        conn = self._conn()
        conn.executescript(f"""
            CREATE TABLE IF NOT EXISTS items (
                tbl TEXT NOT NULL, pk TEXT NOT NULL, sk TEXT NOT NULL, data TEXT NOT NULL,
                gsi1pk TEXT, gsi1sk TEXT, gsi2pk TEXT, gsi2sk TEXT, gsi3pk TEXT, gsi3sk TEXT,
                PRIMARY KEY (tbl, pk, sk));
            CREATE INDEX IF NOT EXISTS items_gsi1 ON items (tbl, gsi1pk, gsi1sk);
            CREATE INDEX IF NOT EXISTS items_gsi2 ON items (tbl, gsi2pk, gsi2sk);
            CREATE INDEX IF NOT EXISTS items_gsi3 ON items (tbl, gsi3pk, gsi3sk);
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT OR IGNORE INTO meta (name, value) VALUES ('schema_version', '{SCHEMA_VERSION}');
            INSERT OR IGNORE INTO meta (name, value) VALUES ('created_at', '{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}');
        """)
        if os.name != "nt":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return created

    # keys and rows
    @staticmethod
    def _key_parts(table: str, key: dict) -> tuple:
        if table not in TABLE_KEYS:
            raise ExpressionError(f"Unknown local table {table}")
        hash_name, range_name = TABLE_KEYS[table]
        pk = key.get(hash_name)
        sk = key.get(range_name) if range_name else ""
        if not isinstance(pk, str) or (range_name and not isinstance(sk, str)):
            raise ExpressionError(f"Missing or invalid key for {table}: {key}")
        return str(pk), str(sk)

    def _row(self, conn, table, pk, sk):
        row = conn.execute("SELECT data FROM items WHERE tbl=? AND pk=? AND sk=?", (table, pk, sk)).fetchone()
        return _decode(json.loads(row[0])) if row else None

    def _write(self, conn, table, item):
        pk, sk = self._key_parts(table, item)
        gsi = []
        for name in GSI:
            a, b = item.get(f"{name}pk"), item.get(f"{name}sk")
            ok = isinstance(a, str) and isinstance(b, str)
            gsi += [a if ok else None, b if ok else None]
        conn.execute("INSERT OR REPLACE INTO items (tbl, pk, sk, data, gsi1pk, gsi1sk, gsi2pk, gsi2sk, gsi3pk, gsi3sk) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (table, pk, sk, json.dumps(_encode(item)), *gsi))

    # single operations
    def get(self, table: str, key: dict):
        pk, sk = self._key_parts(table, key)
        return self._row(self._conn(), table, pk, sk)

    def put(self, table: str, item: dict, condition=None, names=None, values=None):
        self.transact([{"Put": {"TableName": table, "Item": item, "ConditionExpression": condition,
                                "ExpressionAttributeNames": names, "ExpressionAttributeValues": values}}])

    def update(self, table: str, key: dict, expression: str, names=None, values=None, condition=None) -> dict:
        return self.transact([{"Update": {"TableName": table, "Key": key, "UpdateExpression": expression,
                                          "ExpressionAttributeNames": names, "ExpressionAttributeValues": values,
                                          "ConditionExpression": condition}}])[0]

    def delete(self, table: str, key: dict, condition=None, names=None, values=None):
        self.transact([{"Delete": {"TableName": table, "Key": key, "ConditionExpression": condition,
                                   "ExpressionAttributeNames": names, "ExpressionAttributeValues": values}}])

    def transact(self, ops: list) -> list:
        """Apply all operations or none. Raises ConditionFailed when any condition is false."""
        if len(ops) > 100:
            raise ExpressionError("A transaction can contain at most 100 operations")
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen, results, writes = set(), [], []
            for op in ops:
                (kind, body), = op.items()
                table = body["TableName"]
                key_src = body.get("Item") if kind == "Put" else body["Key"]
                pk, sk = self._key_parts(table, key_src)
                if (table, pk, sk) in seen:
                    raise ExpressionError("Transaction request cannot include multiple operations on one item")
                seen.add((table, pk, sk))
                current = self._row(conn, table, pk, sk)
                names, values = body.get("ExpressionAttributeNames"), body.get("ExpressionAttributeValues")
                if not evaluate_condition(body.get("ConditionExpression"), current or {}, names, values):
                    raise ConditionFailed(f"Condition failed for {table} {pk} {sk}")
                if kind == "Put":
                    new = _norm(dict(body["Item"]))
                    writes.append(("put", table, new))
                    results.append(new)
                elif kind == "Update":
                    base = current or _norm(dict(body["Key"]))
                    new = apply_update(base, body["UpdateExpression"], names, values)
                    hash_name, range_name = TABLE_KEYS[table]
                    for k in (hash_name, range_name):
                        if k and new.get(k) != base.get(k):
                            raise ExpressionError("Cannot update attribute " + k + ": it is part of the key")
                    writes.append(("put", table, new))
                    results.append(new)
                elif kind == "Delete":
                    writes.append(("delete", table, (pk, sk)))
                    results.append(current)
                elif kind == "ConditionCheck":
                    results.append(current)
                else:
                    raise ExpressionError(f"Unsupported operation {kind}")
            for action, table, payload in writes:
                if action == "put":
                    self._write(conn, table, payload)
                else:
                    conn.execute("DELETE FROM items WHERE tbl=? AND pk=? AND sk=?", (table, *payload))
            conn.execute("COMMIT")
            return results
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # reads
    def query(self, table: str, pk_value: str, *, index=None, sk_prefix=None, sk_between=None,
              descending=False, limit=None) -> list:
        pk_col, sk_col = (f"{index}pk", f"{index}sk") if index else ("pk", "sk")
        if index and index not in GSI:
            raise ExpressionError(f"Unknown index {index}")
        sql = f"SELECT data FROM items WHERE tbl=? AND {pk_col}=?"
        args = [table, pk_value]
        if index:
            sql += f" AND {sk_col} IS NOT NULL"
        if sk_prefix:
            sql += f" AND substr({sk_col}, 1, ?) = ?"
            args += [len(sk_prefix), sk_prefix]
        elif sk_between:
            sql += f" AND {sk_col} BETWEEN ? AND ?"
            args += list(sk_between)
        order = "DESC" if descending else "ASC"
        sql += f" ORDER BY {sk_col} {order}, pk {order}, sk {order}"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [_decode(json.loads(r[0])) for r in self._conn().execute(sql, args)]

    def scan(self, table: str) -> list:
        return [_decode(json.loads(r[0])) for r in
                self._conn().execute("SELECT data FROM items WHERE tbl=? ORDER BY pk, sk", (table,))]

    def count(self, table: str) -> int:
        return self._conn().execute("SELECT COUNT(*) FROM items WHERE tbl=?", (table,)).fetchone()[0]

    # settings (portal-editable configuration in LOCAL mode)
    def get_setting(self, name: str):
        row = self._conn().execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def put_setting(self, name: str, value: str) -> None:
        self._conn().execute("INSERT OR REPLACE INTO settings (name, value, updated_at) VALUES (?,?,?)",
                             (name, value, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))

    def meta(self) -> dict:
        return dict(self._conn().execute("SELECT name, value FROM meta").fetchall())

    def set_meta(self, name: str, value: str) -> None:
        self._conn().execute("INSERT OR REPLACE INTO meta (name, value) VALUES (?,?)", (name, value))
