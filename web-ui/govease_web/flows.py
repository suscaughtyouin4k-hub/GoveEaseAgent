"""Sign-in, session upkeep and role routing, independent of the Streamlit widgets."""
import hashlib
import os
import re
import time
import uuid

from . import auth as A
from .i18n import t

PROFILE_TTL = 60  # seconds before the role is re-read from the backend
DASHBOARDS = {"CITIZEN": "citizen", "STAFF_AGENT": "staff_portal", "ADMIN": "staff_portal"}


def dashboard_for(role: str | None) -> str:
    """Role to dashboard. Anyone without a role (new users) goes to profile completion."""
    return DASHBOARDS.get(role or "", "onboarding")


def sign_in(state, cognito: A.CognitoAuth, backend, identifier: str, password: str, now=None) -> str:
    """Sign in with an email or citizen ID. Returns 'ok' or a message key."""
    now = time.time() if now is None else now
    if A.login_locked_for(state, now):
        return "locked"
    ident = (identifier or "").strip()
    if not ident or not password:
        return "err_required"
    if "@" in ident:
        username = ident.lower()
    else:
        username = backend.call("resolve_login", identifier=ident).get("username")
    if not username:
        A.record_login_failure(state, now)
        return "invalid_credentials"
    result = cognito.sign_in(username, password)
    if result.ok:
        return finish_sign_in(state, cognito, backend, result.data, now)
    if result.code == "new_password_required":
        state["challenge"] = result.data
    elif result.code == "not_confirmed":
        state["pending_email"] = username
    elif result.code == "invalid_credentials":
        A.record_login_failure(state, now)
    return result.code


def complete_new_password(state, cognito, backend, new_password: str, now=None) -> str:
    challenge = state.get("challenge") or {}
    result = cognito.respond_new_password(challenge.get("username", ""), challenge.get("session", ""), new_password)
    if not result.ok:
        return result.code
    return finish_sign_in(state, cognito, backend, result.data, now)


def finish_sign_in(state, cognito, backend, tokens: dict, now=None) -> str:
    sub = cognito.user_id(tokens.get("AccessToken"))
    if not sub:
        return "invalid_credentials"
    A.start_session(state, tokens, sub, str(uuid.uuid4()), now)
    A.reset_login_failures(state)
    load_profile(state, backend, force=True, now=now)
    return "ok"


def load_profile(state, backend, force=False, now=None):
    """Role and profile come from the backend, which checks the token itself."""
    now = time.time() if now is None else now
    if not force and state.get("profile") and now - state.get("profile_at", 0) < PROFILE_TTL:
        return state["profile"]
    result = backend.call("get_my_profile", A.access_token(state))
    if result.get("error") == "UNAUTHENTICATED":
        A.end_session(state)
        return None
    if "error" in result:
        return result
    state["profile"], state["profile_at"] = result, now
    return result


def ensure_session(state, cognito, now=None) -> str:
    """Refresh or end the session as needed. Returns none, ok, idle or expired."""
    now = time.time() if now is None else now
    status = A.check_session(state, now)
    if status == "refresh":
        result = cognito.refresh(state["auth"]["refresh_token"])
        if result.ok:
            A.apply_refresh(state, result.data, now)
            status = "ok"
        else:
            status = "expired"
    if status in ("idle", "expired"):
        sign_out(state, cognito)
        return status
    if status == "ok":
        A.touch(state, now)
    return status


UPLOAD_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
UPLOAD_SIGNATURES = {"application/pdf": b"%PDF-", "image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def display_file_name(name: str) -> str:
    return re.sub(r"[^\w.\- ]", "_", os.path.basename(str(name or "")))[:80] or "document"


def check_file(file_name: str, data: bytes):
    """Quick checks before upload. The backend repeats them on the stored object. Returns (type, error)."""
    ctype = UPLOAD_TYPES.get(os.path.splitext(str(file_name or ""))[1].lower())
    if not ctype:
        return None, "file_type_unsupported"
    if not data or len(data) > MAX_UPLOAD_BYTES:
        return None, "file_too_large"
    if not data.startswith(UPLOAD_SIGNATURES[ctype]):
        return None, "file_content_mismatch"
    return ctype, None


def process_upload(state, backend, agent, file_name: str, data: bytes, lang: str, citizen_id: str | None = None,
                   state_key: str = "pending_upload") -> dict:
    """Upload, verify and read a document, then ask the assistant about it in the same chat.

    Returns {"ok": True}, {"error_key": ...} or {"result": <backend error>}.
    """
    ctype, error = check_file(file_name, data)
    if error:
        return {"error_key": error}
    token = A.access_token(state)
    upload = backend.call("create_document_upload", token, file_name=display_file_name(file_name),
                          content_type=ctype, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                          citizen_id=citizen_id)  # staff pass the citizen they are assisting
    if "error" in upload:
        return {"result": upload}
    error = backend.upload_file(upload, data)
    if error:
        backend.call("cancel_upload", token, upload_id=upload["upload_id"])
        return {"error_key": error}
    extracted = backend.call("extract_upload", token, upload_id=upload["upload_id"])
    if "error" in extracted:
        return {"result": extracted}
    state[state_key] = {**extracted, "file_name": display_file_name(file_name)}
    if agent is not None:
        if hasattr(agent, "model_id"):
            history = state.setdefault("history", [("assistant", t("welcome", lang))])
            history.append(("user", t("upload_chat_message", lang, file_name=display_file_name(file_name))))
            history.append(("assistant", agent.describe("extract_document", extracted, lang)))
        else:
            ask_agent_about_upload(state, agent, display_file_name(file_name), extracted["document_key"], lang)
    return {"ok": True}


def process_supporting_upload(state, backend, file_name: str, data: bytes, requirement: str,
                              purpose: str = "SUPPORTING", citizen_id: str | None = None) -> dict:
    """Upload and verify a file attached to an application: a supporting document (citizen), a newly
    issued document (staff, purpose ISSUED) or an externally issued one (citizen, purpose EXTERNAL).
    Returns {"upload": ...} or an error."""
    ctype, error = check_file(file_name, data)
    if error:
        return {"error_key": error}
    token = A.access_token(state)
    slot = backend.call("create_document_upload", token, file_name=display_file_name(file_name), content_type=ctype,
                        size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), purpose=purpose,
                        requirement=requirement, citizen_id=citizen_id)
    if "error" in slot:
        return {"result": slot}
    error = backend.upload_file(slot, data)
    if error:
        backend.call("cancel_upload", token, upload_id=slot["upload_id"])
        return {"error_key": error}
    verified = backend.call("verify_supporting_upload", token, upload_id=slot["upload_id"])
    if "error" in verified:
        return {"result": verified}
    return {"upload": {"upload_id": verified["upload_id"], "file_name": verified["file_name"]}}


def ask_agent_about_upload(state, agent, file_name: str, document_key: str, lang: str) -> None:
    """Add the upload and the assistant's review to the existing conversation."""
    history = state.setdefault("history", [("assistant", t("welcome", lang))])
    history.append(("user", t("upload_chat_message", lang, file_name=file_name)))
    try:
        kwargs = {"access_token": A.access_token(state)} if hasattr(agent, "model_id") else {}
        reply = agent.invoke(t("upload_agent_prompt", lang, file_name=file_name), state["actor_id"],
                             state["session_id"], document_key=document_key, mode="citizen", language=lang, **kwargs)
    except Exception:  # noqa: BLE001 - the upload itself succeeded; the review is optional
        reply = t("assistant_unavailable", lang)
    history.append(("assistant", reply))


def sign_out(state, cognito) -> None:
    token = A.access_token(state)
    if token:
        cognito.sign_out(token)
    A.end_session(state)
