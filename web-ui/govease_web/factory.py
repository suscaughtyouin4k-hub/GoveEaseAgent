"""Configuration and service construction. Tests replace the make_* functions.

Modes are explicit (environment variables) and never changed because of an error:
- GOVEASE_STORAGE_MODE=aws (default): the portals call the deployed Lambda, which uses DynamoDB.
  GOVEASE_STORAGE_MODE=local: the portals run the same backend code in this process with the SQLite
  database (GOVEASE_LOCAL_DB, default .govease-local/govease.db).
- GOVEASE_AUTH_MODE=cognito (default) or local (only with local storage).
- GOVEASE_FILE_STORE=s3 or local (default: local with local storage, s3 otherwise).
"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from .admin_ops import CognitoAdmin, LocalAdmin
from .auth import CognitoAuth, LocalAuth
from .backend import Backend
from .chat import AgentClient

REGION = os.environ.get("AWS_REGION", "us-west-2")
_LAMBDA_SRC = Path(__file__).resolve().parents[2] / "lambda_functions" / "govease"


def _backend_code():
    """The backend package, for LOCAL mode (same code as the Lambda)."""
    if str(_LAMBDA_SRC) not in sys.path:
        sys.path.insert(0, str(_LAMBDA_SRC))
    import handler  # noqa: E402
    from govease_core import config, documents  # noqa: E402
    return handler, config, documents


def modes() -> dict:
    """The selected modes, validated. Raises on an invalid value instead of guessing."""
    storage = (os.environ.get("GOVEASE_STORAGE_MODE") or "aws").strip().lower()
    if storage not in ("aws", "local"):
        raise ValueError(f"GOVEASE_STORAGE_MODE must be aws or local (got {storage!r})")
    if storage == "aws":
        auth = (os.environ.get("GOVEASE_AUTH_MODE") or "cognito").strip().lower()
        if auth != "cognito":
            raise ValueError("GOVEASE_AUTH_MODE=local needs GOVEASE_STORAGE_MODE=local")
        return {"storage": "aws", "auth": "cognito", "files": "s3", "database": None,
                "assistant": "deployed AgentCore runtime"}
    _, config, _ = _backend_code()
    return {**config.mode_summary(), "assistant": "local interactive assistant"}


def load_config() -> dict:
    """web_config.json first, then environment variables. No secrets are read here."""
    config = {}
    path = os.environ.get("WEB_CONFIG", "web_config.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    config["client_id"] = config.get("client_id") or os.environ.get("COGNITO_WEB_CLIENT_ID", "")
    config["runtime_arn"] = config.get("runtime_arn") or os.environ.get("AGENT_RUNTIME_ARN", "")
    config["user_pool_id"] = config.get("user_pool_id") or os.environ.get("COGNITO_USER_POOL_ID", "")
    config["tools_function"] = (config.get("tools_function") or os.environ.get("GOVEASE_TOOLS_FUNCTION")
                                or "workshop-govease-tools")
    config["admin_portal_url"] = (config.get("admin_portal_url") or os.environ.get("GOVEASE_ADMIN_PORTAL_URL")
                                  or "http://127.0.0.1:8502")
    config["modes"] = modes()
    if config["modes"]["auth"] == "local":
        config["client_id"] = "local"
    if config["modes"]["storage"] == "local":
        config["runtime_arn"] = ""  # the deployed agent's tools cannot read the local database
    return config


def make_cognito(config):
    if config.get("modes", {}).get("auth") == "local":
        return LocalAuth()
    return CognitoAuth(config["client_id"], REGION)


def _local_uploader(upload: dict, data: bytes):
    _, _, documents = _backend_code()
    try:
        documents.local_write(upload["document_key"], data, upload["upload"].get("size"))
    except Exception:  # noqa: BLE001 - reported to the user as a failed upload
        return "upload_failed"
    return None


def make_backend(config):
    if config.get("modes", {}).get("storage") != "local":
        return Backend(config["tools_function"], REGION)
    handler, _, documents = _backend_code()

    def invoke(tool, payload):
        ctx = SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": f"govease___{tool}"}))
        return handler.handler(dict(payload), ctx)
    return Backend(config["tools_function"], REGION, invoker=invoke,
                   uploader=_local_uploader if documents.local_files() else None)


def make_admin(config):
    if config.get("modes", {}).get("auth") == "local":
        return LocalAdmin()
    return CognitoAdmin(REGION, config.get("user_pool_id") or None)


def make_agent(config):
    if config.get("modes", {}).get("storage") == "local":
        from .local_assistant import LocalAgent
        return LocalAgent(config, REGION)
    return AgentClient(config["runtime_arn"], REGION) if config.get("runtime_arn") else None


def fetch_local_file(url: str) -> dict:
    _, _, documents = _backend_code()
    return documents.fetch_local_link(url)
