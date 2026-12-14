"""A stand-in for Amazon Textract AnalyzeDocument used by the tests.

It reads the uploaded synthetic PDF from (mocked) S3 and turns each printed
"Label: Value" line into FORMS key/value blocks, the way Textract reports them.
With queries=True it also answers the six QUERIES the backend asks.
"""
import re

import boto3
from botocore.exceptions import ClientError

_QUERY_LABELS = {"DOC_TYPE": "Document Type", "DOC_NUMBER": ("Card Number", "Passport No", "Licence No",
                                                             "Licence Number", "Registration No"),
                 "NAME": "Full Name", "ISSUE_DATE": "Date of Issue", "EXPIRY_DATE": "Date of Expiry",
                 "AUTHORITY": "Issuing Authority"}


def pdf_lines(data: bytes) -> list:
    return [m.decode("latin-1").replace("\\(", "(").replace("\\)", ")") for m in re.findall(rb"\((.*?)(?<!\\)\) Tj", data)]


def response_from_lines(lines: list, queries: bool = False, confidence: float = 95.0) -> dict:
    blocks, counter = [], [0]

    def new_id():
        counter[0] += 1
        return f"b{counter[0]}"

    def words(text):
        ids = []
        for w in text.split():
            wid = new_id()
            blocks.append({"Id": wid, "BlockType": "WORD", "Text": w})
            ids.append(wid)
        return ids

    pairs = {}
    for line in lines:
        blocks.append({"Id": new_id(), "BlockType": "LINE", "Text": line})
        if ": " in line:
            label, value = line.split(": ", 1)
            pairs[label] = value
            vid, kid = new_id(), new_id()
            blocks.append({"Id": vid, "BlockType": "KEY_VALUE_SET", "EntityTypes": ["VALUE"], "Confidence": 90.0,
                           "Relationships": [{"Type": "CHILD", "Ids": words(value)}]})
            blocks.append({"Id": kid, "BlockType": "KEY_VALUE_SET", "EntityTypes": ["KEY"], "Confidence": 90.0,
                           "Relationships": [{"Type": "CHILD", "Ids": words(label)},
                                             {"Type": "VALUE", "Ids": [vid]}]})
    if queries:
        for alias, labels in _QUERY_LABELS.items():
            labels = (labels,) if isinstance(labels, str) else labels
            answer = next((pairs[label] for label in labels if label in pairs), None)
            qid = new_id()
            query = {"Id": qid, "BlockType": "QUERY", "Query": {"Text": alias, "Alias": alias}}
            if answer:
                rid = new_id()
                blocks.append({"Id": rid, "BlockType": "QUERY_RESULT", "Text": answer, "Confidence": confidence})
                query["Relationships"] = [{"Type": "ANSWER", "Ids": [rid]}]
            blocks.append(query)
    return {"Blocks": blocks}


class FakeTextract:
    def __init__(self, queries=True, fail_with=None, region="us-west-2"):
        self.queries, self.fail_with, self.calls = queries, fail_with, []
        self.s3 = boto3.client("s3", region_name=region)

    def analyze_document(self, Document, FeatureTypes, QueriesConfig=None):  # noqa: N803 - boto3 names
        self.calls.append({"Document": Document, "FeatureTypes": FeatureTypes, "QueriesConfig": QueriesConfig})
        if self.fail_with:
            raise ClientError({"Error": {"Code": self.fail_with, "Message": "fake"}}, "AnalyzeDocument")
        if "Bytes" in Document:  # GOVEASE_FILE_STORE=local sends the file itself
            data = Document["Bytes"]
        else:
            obj = Document["S3Object"]
            data = self.s3.get_object(Bucket=obj["Bucket"], Key=obj["Name"])["Body"].read()
        return response_from_lines(pdf_lines(data), queries=self.queries)
