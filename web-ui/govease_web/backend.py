"""Call the GovEase tool Lambda directly from the web server.

The user's Cognito access token goes with every call, and the Lambda derives the
identity from it. The browser never talks to AWS, and the token is never logged.
"""
import base64
import json

import boto3
from botocore.exceptions import ClientError


class Backend:
    def __init__(self, function_name: str, region: str, invoker=None, uploader=None,
                 direct_upload_fallback: bool = True):
        self.function_name = function_name
        self.region = region
        self._invoker = invoker  # tests pass an in-process handler
        self._uploader = uploader  # tests pass an S3 writer
        self.direct_upload_fallback = direct_upload_fallback
        self._client = None

    def upload_file(self, upload: dict, data: bytes) -> str | None:
        """Send the file to the exact key the backend chose. Returns None or an error key.

        The backend's presigned POST allows only that key, content type and size, for 5 minutes.
        If the Lambda role may not write to the bucket (S3 answers 403), the web server writes the
        same key with its own credentials; the backend still verifies the file before using it.
        """
        if self._uploader:
            return self._uploader(upload, data)
        import requests  # installed with Streamlit
        post = upload["upload"]
        try:
            resp = requests.post(post["url"], data=post["fields"], timeout=60,
                                 files={"file": ("document", data, upload["content_type"])})
        except requests.RequestException:
            return "upload_failed"
        if resp.status_code in (200, 201, 204):
            return None
        if resp.status_code == 403 and self.direct_upload_fallback:
            try:
                boto3.client("s3", region_name=self.region).put_object(
                    Bucket=upload["bucket"], Key=upload["document_key"], Body=data,
                    ContentType=upload["content_type"])
                return None
            except ClientError:
                return "upload_failed"
        return "upload_failed"

    def _lambda(self):
        if self._client is None:
            self._client = boto3.client("lambda", region_name=self.region)
        return self._client

    def call(self, tool: str, access_token: str | None = None, **args) -> dict:
        payload = {k: val for k, val in args.items() if val is not None and val != ""}
        if access_token:
            payload["access_token"] = access_token
        if self._invoker:
            return self._invoker(tool, payload)
        context = base64.b64encode(json.dumps(
            {"custom": {"bedrockAgentCoreToolName": f"govease___{tool}"}}).encode()).decode()
        try:
            resp = self._lambda().invoke(FunctionName=self.function_name, Payload=json.dumps(payload).encode(),
                                         ClientContext=context)
        except ClientError as exc:
            return {"error": "BACKEND_UNAVAILABLE", "message": exc.response["Error"]["Code"]}
        body = resp["Payload"].read()
        if resp.get("FunctionError"):
            return {"error": "INTERNAL_ERROR", "message": "The backend failed"}
        result = json.loads(body or b"null")
        return result if isinstance(result, dict) else {"error": "INTERNAL_ERROR", "message": "Bad response"}
