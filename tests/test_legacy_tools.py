"""The six original tools keep working, with and without the new records table."""
import pytest
from unittest.mock import MagicMock

from conftest import LEGACY_APP, call
from govease_core import config, documents
import handler as lambda_handler


def test_lookup_service_by_id_and_name(aws):
    assert call("lookup_service", service_type="SVC-ID-RENEW")["name"] == "National ID Renewal"
    assert call("lookup_service", service_type="business license renewal")["service_id"] == "SVC-LICENSE-RENEW"
    missing = call("lookup_service", service_type="passport")
    assert missing["error"] == "not found"
    assert {s["service_id"] for s in missing["available_services"]} == {"SVC-ID-RENEW", "SVC-LICENSE-RENEW",
                                                                        "SVC-ADDRESS-CHANGE"}


@pytest.mark.skipif(__import__("conftest").TEST_STORAGE == "local",
                    reason="AWS mode only: LOCAL mode always has the records store")
def test_legacy_tools_work_without_records_table(aws):
    result = call("submit_application", "CIT-01", service_type="SVC-ID-RENEW", form_data={}, citizen_id="CIT-01")
    assert result["application_id"].startswith("APP-20261212-")
    assert call("check_status", application_id=result["application_id"])["status"] == "SUBMITTED"
    assert call("book_appointment", service_type="ID renewal", preferred_date="next Monday") == {
        "confirmed": True, "service_type": "ID renewal", "date": "next Monday"}
    assert call("list_documents", "CIT-01")["error"] == "NOT_CONFIGURED"


def test_submit_application_never_overwrites(env):
    apps = env.ddb.Table("workshop-govease-applications")
    first = call("submit_application", service_type="SVC-ID-RENEW", form_data={"a": 1}, citizen_id="CIT-01")
    second = call("submit_application", service_type="SVC-ID-RENEW", form_data={"a": 2}, citizen_id="CIT-01")
    assert first["application_id"] != second["application_id"]
    assert first["timeline_days"] == 5
    # The legacy item is untouched, and both new applications exist.
    assert apps.get_item(Key={"application_id": LEGACY_APP["application_id"]})["Item"] == LEGACY_APP
    assert apps.get_item(Key={"application_id": first["application_id"]})["Item"]["form_data"] == {"a": 1}
    assert apps.get_item(Key={"application_id": second["application_id"]})["Item"]["form_data"] == {"a": 2}
    # The index item lets the new application show up in queries.
    index = env.records.get_item(Key={"pk": f"APPLICATION#{first['application_id']}", "sk": "META"})["Item"]
    assert index["gsi1pk"] == "CITIZEN#CIT-01"


def test_submit_application_keeps_unknown_service_type(aws):
    result = call("submit_application", service_type="SVC-NEW", form_data={}, citizen_id="CIT-02")
    assert result["service_id"] == "SVC-NEW"


def test_check_status_returns_legacy_application(aws):
    assert call("check_status", application_id=LEGACY_APP["application_id"]) == LEGACY_APP
    assert call("check_status", application_id="APP-NOPE") == {"error": "not found"}


def test_legacy_open_access_can_be_disabled(aws, monkeypatch):
    monkeypatch.setenv("LEGACY_OPEN_ACCESS", "false")
    assert call("check_status", "unknown", application_id=LEGACY_APP["application_id"])["error"] == "FORBIDDEN"


def test_extract_document_and_translate(aws, monkeypatch):
    textract = MagicMock()
    textract.analyze_document.return_value = {"Blocks": [
        {"Id": "k", "BlockType": "KEY_VALUE_SET", "EntityTypes": ["KEY"],
         "Relationships": [{"Type": "CHILD", "Ids": ["w1"]}, {"Type": "VALUE", "Ids": ["v"]}]},
        {"Id": "v", "BlockType": "KEY_VALUE_SET", "EntityTypes": ["VALUE"],
         "Relationships": [{"Type": "CHILD", "Ids": ["w2"]}]},
        {"Id": "w1", "BlockType": "WORD", "Text": "Name"},
        {"Id": "w2", "BlockType": "WORD", "Text": "Alice"},
    ]}
    translate = MagicMock()
    translate.translate_text.return_value = {"TranslatedText": "مرحبا", "SourceLanguageCode": "en",
                                             "TargetLanguageCode": "ar"}
    monkeypatch.setattr(documents, "_textract", lambda: textract)
    monkeypatch.setattr(lambda_handler, "_translate", lambda: translate)
    out = call("extract_document", "someone", document_key="samples/national-id.pdf")
    # The original output is unchanged; the parsed fields are added alongside.
    assert out["document_key"] == "samples/national-id.pdf" and out["fields"] == {"Name": "Alice"}
    assert out["extracted"]["holder_name"] == "Alice"
    assert textract.analyze_document.call_args.kwargs["Document"]["S3Object"]["Bucket"] == "workshop-govease-docs"
    assert call("translate_text", text="Hello", target_language="ar")["translated_text"] == "مرحبا"


def test_env_vars_take_precedence_over_ssm(aws, monkeypatch):
    monkeypatch.setenv("DOCUMENTS_BUCKET", "from-env")
    config.reset()
    assert config.get("documents_bucket") == "from-env"
    assert config.get("services_table") == "workshop-govease-services"
    assert config.get("records_table") is None


def test_unknown_tool_and_bad_arguments(aws):
    assert call("drop_tables")["error"] == "UNKNOWN_TOOL"
    assert call("lookup_service", wrong="x")["error"] == "VALIDATION_ERROR"
