"""Document files in the private documents bucket, and Textract extraction.

- Uploads use presigned POST policies created here: one exact key chosen by the
  backend, one content type, a size range and a 5-minute lifetime.
- Before extraction the backend re-reads the object and checks its size, SHA-256
  and file signature, so the stored file is exactly what the citizen declared.
- Downloads use 5-minute presigned GET URLs, issued only after an ownership check.
- GOVEASE_FILE_STORE=local keeps the files in a private folder (.govease-local/files) instead of S3, with
  the same rules: uploads accept one exact key and size, downloads are one-time-use style links that
  expire after 5 minutes and are issued only after the backend's access checks. Textract then reads
  the file bytes directly.
"""
import hashlib
import os
import re
from datetime import date
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from . import config
from .common import NotFound, ValidationError

URL_TTL = 300
CONTENT_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}
EXTENSIONS = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
SIGNATURES = {"application/pdf": (b"%PDF-",), "image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",)}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,511}$")


def max_upload_bytes() -> int:
    try:
        return max(1, int(os.environ.get("MAX_UPLOAD_BYTES", str(5 * 1024 * 1024))))
    except ValueError:
        return 5 * 1024 * 1024


@lru_cache(maxsize=None)
def _s3():
    return boto3.client("s3", region_name=config.region(),
                        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))


@lru_cache(maxsize=None)
def _textract():
    return boto3.client("textract", region_name=config.region())


def reset():
    for fn in (_s3, _textract):
        getattr(fn, "cache_clear", lambda: None)()  # tests may have replaced the function


def bucket() -> str:
    return config.get("documents_bucket")


# ---- validation -----------------------------------------------------------------------------
def safe_file_name(name) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._")[:100]
    return base or "document"


def check_content_type(file_name: str, content_type) -> str:
    ext = os.path.splitext(file_name)[1].lower()
    ctype = str(content_type or "").strip().lower()
    if ext not in EXTENSIONS:
        raise ValidationError("Upload a PDF, JPG or PNG file")
    if ctype and ctype != EXTENSIONS[ext]:
        raise ValidationError("The file type does not match its extension")
    return EXTENSIONS[ext]


def check_sha256(value) -> str:
    sha = str(value or "").strip().lower()
    if not _SHA256.match(sha):
        raise ValidationError("sha256 must be the 64-character hex SHA-256 of the file")
    return sha


def check_key(document_key) -> str:
    key = str(document_key or "").strip()
    if not _KEY.match(key) or ".." in key or "//" in key:
        raise ValidationError("document_key is not a valid document key")
    return key


def signature_matches(content_type: str, head: bytes) -> bool:
    return any(head.startswith(sig) for sig in SIGNATURES.get(content_type, ()))


# ---- local file store (GOVEASE_FILE_STORE=local) ------------------------------------------------
LOCAL_UPLOAD_URL = "govease-local-upload"
LOCAL_LINK = "govease-local-file:"


def local_files() -> bool:
    return config.file_store() == "local"


def _local_path(key: str):
    from pathlib import Path
    root = (Path(config.local_dir()) / "files").resolve()
    path = (root / check_key(key)).resolve()
    if root not in path.parents:
        raise ValidationError("document_key is not a valid document key")
    return path


def local_write(key: str, data: bytes, expected_size: int | None = None) -> None:
    """Used by the in-process upload in LOCAL mode; the backend still verifies size, SHA-256 and type."""
    if expected_size is not None and len(data) != int(expected_size):
        raise ValidationError("The file size does not match the upload")
    if len(data) > max_upload_bytes():
        raise ValidationError("The file is too large")
    path = _local_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _links_db():
    from . import repository
    conn = repository.local_store()._conn()
    conn.execute("CREATE TABLE IF NOT EXISTS file_links (token_hash TEXT PRIMARY KEY, file_key TEXT NOT NULL, "
                 "file_name TEXT, content_type TEXT, disposition TEXT, expires_at INTEGER NOT NULL)")
    return conn


def fetch_local_link(url: str) -> dict:
    """Bytes for a link issued by presigned_download in LOCAL mode, if it has not expired."""
    import time as _time
    token = str(url or "")[len(LOCAL_LINK):]
    row = _links_db().execute("SELECT file_key, file_name, content_type, disposition, expires_at FROM file_links "
                              "WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    if not row or row[4] < _time.time():
        raise NotFound("This link has expired. Open the document again")
    return {"data": _local_path(row[0]).read_bytes(), "file_name": row[1], "content_type": row[2],
            "attachment": row[3] == "attachment"}


# ---- S3 ------------------------------------------------------------------------------------
def presigned_upload(key: str, content_type: str, size: int) -> dict:
    if local_files():
        return {"url": LOCAL_UPLOAD_URL, "fields": {"key": key, "Content-Type": content_type}, "size": size}
    return _s3().generate_presigned_post(
        Bucket=bucket(), Key=key, Fields={"Content-Type": content_type},
        Conditions=[{"Content-Type": content_type}, ["content-length-range", size, size]],
        ExpiresIn=URL_TTL)


def read_object(key: str) -> bytes:
    if local_files():
        path = _local_path(key)
        if not path.exists():
            raise NotFound("The file has not been uploaded yet")
        if path.stat().st_size > max_upload_bytes():
            raise ValidationError("The file is too large")
        return path.read_bytes()
    try:
        head = _s3().head_object(Bucket=bucket(), Key=key)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            raise NotFound("The file has not been uploaded yet") from None
        raise
    if head["ContentLength"] > max_upload_bytes():
        raise ValidationError("The file is too large")
    return _s3().get_object(Bucket=bucket(), Key=key)["Body"].read()


def delete_object(key: str) -> None:
    if local_files():
        try:
            _local_path(key).unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        _s3().delete_object(Bucket=bucket(), Key=key)
    except ClientError:
        pass  # best effort; the bucket lifecycle (if any) cleans up


def presigned_download(key: str, file_name: str, content_type: str, attachment: bool) -> str:
    disposition = f'{"attachment" if attachment else "inline"}; filename="{safe_file_name(file_name)}"'
    if local_files():
        import secrets as _secrets
        import time as _time
        token = _secrets.token_urlsafe(24)
        _links_db().execute("INSERT INTO file_links VALUES (?,?,?,?,?,?)", (
            hashlib.sha256(token.encode()).hexdigest(), check_key(key), safe_file_name(file_name),
            content_type or "application/octet-stream", "attachment" if attachment else "inline",
            int(_time.time()) + URL_TTL))
        return LOCAL_LINK + token
    return _s3().generate_presigned_url(
        "get_object", ExpiresIn=URL_TTL,
        Params={"Bucket": bucket(), "Key": key, "ResponseContentDisposition": disposition,
                "ResponseContentType": content_type or "application/octet-stream"})


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- Textract ------------------------------------------------------------------------------
QUERIES = (
    ("DOC_TYPE", "What type of document is this?"),
    ("DOC_NUMBER", "What is the document number?"),
    ("NAME", "What is the full name of the document holder?"),
    ("ISSUE_DATE", "What is the date of issue?"),
    ("EXPIRY_DATE", "What is the date of expiry?"),
    ("AUTHORITY", "What is the issuing authority?"),
)
_ALIAS_FIELD = {"DOC_TYPE": "document_type", "DOC_NUMBER": "document_number", "NAME": "holder_name",
                "ISSUE_DATE": "issue_date", "EXPIRY_DATE": "expiry_date", "AUTHORITY": "issuing_authority"}
# Form keys (lower case, most specific first) that map to each field.
_FORM_KEYS = {
    "document_number": ("document number", "document no", "passport number", "passport no", "civil id number",
                        "civil id no", "id number", "id no", "licence number", "license number", "licence no",
                        "license no", "registration number", "registration no", "card number", "card no"),
    "holder_name": ("full name", "holder name", "name of holder", "owner name", "owner", "name"),
    "issue_date": ("date of issue", "issue date", "issued on", "date issued"),
    "expiry_date": ("date of expiry", "expiry date", "expiration date", "valid until", "valid till", "expires", "expiry"),
    "issuing_authority": ("issuing authority", "issued by", "issuing office", "authority", "place of issue"),
}
_TYPE_WORDS = (
    ("PASSPORT", r"passport|جواز"),
    ("DRIVING_LICENSE", r"driv(?:ing|er'?s?)\s*licen[cs]e|رخصة\s*القيادة"),
    ("BUSINESS_LICENSE", r"(?:business|trade|commercial)\s*licen[cs]e|رخصة\s*تجارية"),
    ("VEHICLE_REGISTRATION", r"vehicle\s*registration|registration\s*card|mulkiya|ملكية"),
    ("NATIONAL_ID", r"civil\s*id|national\s*id|identity\s*card|id\s*card|emirates\s*id|البطاقة\s*المدنية|هوية"),
)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def analyze(key: str) -> dict:
    document = {"Bytes": read_object(key)} if local_files() else {"S3Object": {"Bucket": bucket(), "Name": key}}
    return _textract().analyze_document(
        Document=document, FeatureTypes=["FORMS", "QUERIES"],
        QueriesConfig={"Queries": [{"Text": text, "Alias": alias} for alias, text in QUERIES]})


def _child_text(block: dict, blocks: dict) -> str:
    words = []
    for rel in block.get("Relationships", []):
        if rel["Type"] == "CHILD":
            words += [blocks[c]["Text"] for c in rel["Ids"] if c in blocks and blocks[c]["BlockType"] == "WORD"]
    return " ".join(words)


def form_fields(response: dict) -> dict:
    """Key/value pairs from the FORMS analysis (same output as the original tool)."""
    blocks = {b["Id"]: b for b in response.get("Blocks", [])}
    fields = {}
    for b in response.get("Blocks", []):
        if b["BlockType"] == "KEY_VALUE_SET" and "KEY" in b.get("EntityTypes", []):
            key = _child_text(b, blocks)
            if not key:
                continue
            value = ""
            for rel in b.get("Relationships", []):
                if rel["Type"] == "VALUE" and rel["Ids"] and rel["Ids"][0] in blocks:
                    value = _child_text(blocks[rel["Ids"][0]], blocks)
            fields[key] = value
    return fields


def _query_answers(response: dict) -> dict:
    blocks = {b["Id"]: b for b in response.get("Blocks", [])}
    answers = {}
    for b in response.get("Blocks", []):
        if b["BlockType"] != "QUERY":
            continue
        alias = (b.get("Query") or {}).get("Alias")
        for rel in b.get("Relationships", []):
            if rel["Type"] == "ANSWER":
                results = [blocks[i] for i in rel["Ids"] if i in blocks]
                if results:
                    best = max(results, key=lambda r: r.get("Confidence", 0))
                    answers[alias] = (best.get("Text", ""), float(best.get("Confidence", 0)))
    return answers


def parse_date(text) -> str | None:
    """Normalize common document date formats to YYYY-MM-DD. Day-first is assumed for d/m/y."""
    s = str(text or "").strip().lower()
    candidates = []
    m = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", s)
    if m:
        candidates.append((int(m[1]), int(m[2]), int(m[3])))
    m = re.search(r"\b(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4})\b", s)
    if m:
        first, second, year = int(m[1]), int(m[2]), int(m[3])
        if first <= 12 < second:      # only month-first is possible, e.g. 03/25/2030
            candidates.append((year, first, second))
        else:                         # day-first, e.g. 25/03/2030 or 05/03/2030
            candidates.append((year, second, first))
    m = re.search(r"\b(\d{1,2})[\s-]*([a-z]{3})[a-z]*[\s,-]*(\d{4})\b", s)
    if m and m[2] in _MONTHS:
        candidates.append((int(m[3]), _MONTHS[m[2]], int(m[1])))
    m = re.search(r"\b([a-z]{3})[a-z]*\s+(\d{1,2}),?\s+(\d{4})\b", s)
    if m and m[1] in _MONTHS:
        candidates.append((int(m[3]), _MONTHS[m[1]], int(m[2])))
    for y, mo, d in candidates:
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            continue
    return None


def detect_type(*texts) -> str | None:
    joined = " ".join(str(t or "") for t in texts).lower()
    for code, pattern in _TYPE_WORDS:
        if re.search(pattern, joined):
            return code
    return None


def _clean_number(text) -> str | None:
    value = re.sub(r"[^A-Za-z0-9-]", "", str(text or "").upper())
    return value[:64] or None


def _clean_text(text, limit=120) -> str | None:
    value = " ".join(str(text or "").split())
    return value[:limit] or None


def extract_fields(response: dict) -> dict:
    """Map Textract output to document fields, with confidence and the raw text used."""
    answers = _query_answers(response)
    forms = form_fields(response)
    lines = [b.get("Text", "") for b in response.get("Blocks", []) if b["BlockType"] == "LINE"]
    raw, confidence = {}, {}
    for alias, field in _ALIAS_FIELD.items():
        text, conf = answers.get(alias, ("", 0.0))
        if text and conf >= 40:
            raw[field], confidence[field] = text, conf
    lowered = {k.lower().strip(" :"): val for k, val in forms.items()}
    for field, keys in _FORM_KEYS.items():
        if field in raw:
            continue
        for k in keys:
            match = next((val for form_key, val in lowered.items() if k in form_key and val), None)
            if match:
                raw[field], confidence[field] = match, 60.0
                break
    values = {
        "document_type": detect_type(raw.get("document_type")) or detect_type(*lines, *forms),
        "document_number": _clean_number(raw.get("document_number")),
        "holder_name": _clean_text(raw.get("holder_name")),
        "issue_date": parse_date(raw.get("issue_date")),
        "expiry_date": parse_date(raw.get("expiry_date")),
        "issuing_authority": _clean_text(raw.get("issuing_authority")),
    }
    if values["document_type"] and "document_type" not in confidence:
        confidence["document_type"] = 50.0
    warnings = []
    if values["issue_date"] and values["expiry_date"] and values["expiry_date"] <= values["issue_date"]:
        warnings.append("EXPIRY_BEFORE_ISSUE")
    missing = [f for f in ("document_number", "expiry_date") if not values[f]]
    if missing:
        warnings.append("MISSING_FIELDS")
    return {"values": values, "confidence": {k: round(c, 1) for k, c in confidence.items()},
            "raw": {k: _clean_text(val, 200) for k, val in raw.items()}, "warnings": warnings}


def names_match(document_name: str | None, profile_name: str | None) -> bool | None:
    """True when every word of the shorter name appears in the longer one."""
    if not document_name or not profile_name:
        return None
    a, b = (set(re.findall(r"\w+", n.lower())) for n in (document_name, profile_name))
    if not a or not b:
        return None
    shorter, longer = sorted((a, b), key=len)
    return shorter <= longer
