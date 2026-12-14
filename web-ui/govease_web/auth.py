"""Amazon Cognito sign-up, email verification, sign-in, password reset and sessions.

Passwords go straight to Cognito, which stores only salted hashes (SRP verifiers).
This module never stores or logs a password. Tokens live only in the server-side
Streamlit session, never in the browser, the URL or the agent payload.
"""
import re
import time
from dataclasses import dataclass, field

import boto3
from botocore.exceptions import ClientError

IDLE_TIMEOUT = 15 * 60          # sign out after 15 minutes without activity
MAX_SESSION = 8 * 60 * 60       # absolute session lifetime
REFRESH_MARGIN = 5 * 60         # refresh the access token 5 minutes before it expires
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 60

LANGUAGES = ("en", "ar")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")
_PHONE = re.compile(r"^\+[1-9][0-9]{6,14}$")
_CITIZEN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{4,31}$")
_AUTH_KEYS = ("auth", "actor_id", "profile", "profile_at", "session_id", "history", "admin_history", "challenge",
              "pending_email", "reset_email", "registration_attempted", "registration_error",
              "pending_upload", "doc_links", "doc_types", "renewal_request", "tracking",
              "ai_reviews", "att_links")


@dataclass
class Result:
    ok: bool
    code: str = ""
    data: dict = field(default_factory=dict)


# ---- validation ---------------------------------------------------------------------------------
def normalize_phone(phone: str) -> str:
    return re.sub(r"[\s()-]", "", phone or "")


def password_problems(password: str) -> list:
    problems = []
    if len(password or "") < 8:
        problems.append("pw_length")
    if not re.search(r"[A-Z]", password or ""):
        problems.append("pw_upper")
    if not re.search(r"[a-z]", password or ""):
        problems.append("pw_lower")
    if not re.search(r"[0-9]", password or ""):
        problems.append("pw_digit")
    if not re.search(r"[^A-Za-z0-9]", password or ""):
        problems.append("pw_symbol")
    return problems


def valid_phone(phone: str) -> bool:
    return bool(_PHONE.match(normalize_phone(phone)))


def valid_email(email: str) -> bool:
    return bool(_EMAIL.match((email or "").strip()))


def validate_registration(form: dict) -> list:
    """Return message keys for every problem in the registration form."""
    errors = []
    for name in ("full_name", "citizen_id", "email", "phone", "password", "confirm_password"):
        if not str(form.get(name) or "").strip():
            errors.append("err_required")
            break
    if form.get("email") and not valid_email(form["email"]):
        errors.append("err_email")
    errors += validate_profile(form, check_required=False)
    errors += password_problems(form.get("password", ""))
    if form.get("password") != form.get("confirm_password"):
        errors.append("err_password_match")
    return errors


def validate_profile(form: dict, check_required: bool = True) -> list:
    """Checks shared by registration and profile completion."""
    errors = []
    if check_required and any(not str(form.get(n) or "").strip() for n in ("full_name", "citizen_id", "phone")):
        errors.append("err_required")
    if form.get("phone") and not _PHONE.match(normalize_phone(form["phone"])):
        errors.append("err_phone")
    if form.get("citizen_id") and not _CITIZEN_ID.match(form["citizen_id"].strip()):
        errors.append("err_citizen_id")
    if form.get("preferred_language") not in LANGUAGES:
        errors.append("err_language")
    if form.get("full_name") and len(form["full_name"].strip()) > 120:
        errors.append("err_full_name")
    return errors


def validate_new_password(password: str, confirm: str) -> list:
    errors = password_problems(password)
    if password != confirm:
        errors.append("err_password_match")
    return errors


# ---- Cognito ------------------------------------------------------------------------------------
class CognitoAuth:
    def __init__(self, client_id: str, region: str, client=None):
        self.client_id = client_id
        self.client = client or boto3.client("cognito-idp", region_name=region)

    @staticmethod
    def _fail(exc: ClientError, mapping: dict, default: str = "generic_error") -> Result:
        code = exc.response["Error"]["Code"]
        if code in ("TooManyRequestsException", "LimitExceededException", "TooManyFailedAttemptsException"):
            return Result(False, "too_many_requests")
        return Result(False, mapping.get(code, default))

    def sign_up(self, form: dict) -> Result:
        email = form["email"].strip().lower()
        attributes = [
            {"Name": "email", "Value": email},
            {"Name": "name", "Value": " ".join(form["full_name"].split())},
            {"Name": "phone_number", "Value": normalize_phone(form["phone"])},
            {"Name": "locale", "Value": form["preferred_language"]},
            # Holds the citizen id until the profile is created after email verification.
            # The backend enforces uniqueness then; this attribute is never used for authorization.
            {"Name": "preferred_username", "Value": form["citizen_id"].strip().upper()},
        ]
        try:
            resp = self.client.sign_up(ClientId=self.client_id, Username=email, Password=form["password"],
                                       UserAttributes=attributes)
        except ClientError as exc:
            message = exc.response["Error"].get("Message", "")
            if exc.response["Error"]["Code"] == "NotAuthorizedException" and "SignUp is not permitted" in message:
                return Result(False, "signup_disabled")
            return self._fail(exc, {"UsernameExistsException": "account_exists",
                                    "InvalidPasswordException": "weak_password",
                                    "InvalidParameterException": "invalid_input"})
        delivery = resp.get("CodeDeliveryDetails") or {}
        return Result(True, data={"confirmed": bool(resp.get("UserConfirmed")),
                                  "delivery": delivery.get("DeliveryMedium", ""),
                                  "destination": delivery.get("Destination", "")})

    def confirm_sign_up(self, email: str, code: str) -> Result:
        try:
            self.client.confirm_sign_up(ClientId=self.client_id, Username=email.strip().lower(),
                                        ConfirmationCode=code.strip())
        except ClientError as exc:
            return self._fail(exc, {"CodeMismatchException": "bad_code", "ExpiredCodeException": "expired_code",
                                    "NotAuthorizedException": "already_verified",
                                    "UserNotFoundException": "bad_code"})
        return Result(True)

    def resend_code(self, email: str) -> Result:
        try:
            self.client.resend_confirmation_code(ClientId=self.client_id, Username=email.strip().lower())
        except ClientError as exc:
            # Do not reveal whether the account exists.
            if exc.response["Error"]["Code"] in ("UserNotFoundException", "InvalidParameterException"):
                return Result(True)
            return self._fail(exc, {})
        return Result(True)

    def sign_in(self, username: str, password: str) -> Result:
        try:
            resp = self.client.initiate_auth(ClientId=self.client_id, AuthFlow="USER_PASSWORD_AUTH",
                                             AuthParameters={"USERNAME": username, "PASSWORD": password})
        except ClientError as exc:
            # One message for a wrong password and an unknown user, so accounts cannot be enumerated.
            return self._fail(exc, {"NotAuthorizedException": "invalid_credentials",
                                    "UserNotFoundException": "invalid_credentials",
                                    "UserNotConfirmedException": "not_confirmed",
                                    "PasswordResetRequiredException": "reset_required",
                                    "InvalidParameterException": "invalid_credentials"})
        if resp.get("ChallengeName") == "NEW_PASSWORD_REQUIRED":
            return Result(False, "new_password_required", {"session": resp["Session"], "username": username})
        if resp.get("ChallengeName"):
            return Result(False, "unsupported_challenge")
        return Result(True, data=resp["AuthenticationResult"])

    def respond_new_password(self, username: str, session: str, new_password: str) -> Result:
        try:
            resp = self.client.respond_to_auth_challenge(
                ClientId=self.client_id, ChallengeName="NEW_PASSWORD_REQUIRED", Session=session,
                ChallengeResponses={"USERNAME": username, "NEW_PASSWORD": new_password})
        except ClientError as exc:
            return self._fail(exc, {"InvalidPasswordException": "weak_password",
                                    "NotAuthorizedException": "session_expired",
                                    "CodeMismatchException": "session_expired"})
        if "AuthenticationResult" not in resp:
            return Result(False, "unsupported_challenge")
        return Result(True, data=resp["AuthenticationResult"])

    def forgot_password(self, email: str) -> Result:
        try:
            self.client.forgot_password(ClientId=self.client_id, Username=email.strip().lower())
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("UserNotFoundException", "InvalidParameterException",
                                                 "NotAuthorizedException"):
                return Result(True)  # same answer whether or not the account exists
            return self._fail(exc, {})
        return Result(True)

    def confirm_forgot_password(self, email: str, code: str, new_password: str) -> Result:
        try:
            self.client.confirm_forgot_password(ClientId=self.client_id, Username=email.strip().lower(),
                                                ConfirmationCode=code.strip(), Password=new_password)
        except ClientError as exc:
            return self._fail(exc, {"CodeMismatchException": "bad_code", "ExpiredCodeException": "expired_code",
                                    "InvalidPasswordException": "weak_password",
                                    "UserNotFoundException": "bad_code"})
        return Result(True)

    def refresh(self, refresh_token: str) -> Result:
        try:
            resp = self.client.initiate_auth(ClientId=self.client_id, AuthFlow="REFRESH_TOKEN_AUTH",
                                             AuthParameters={"REFRESH_TOKEN": refresh_token})
        except ClientError as exc:
            return self._fail(exc, {}, default="session_expired")
        return Result(True, data=resp["AuthenticationResult"])

    def sign_out(self, access_token: str) -> None:
        """Revoke every token issued to this user session (best effort)."""
        try:
            self.client.global_sign_out(AccessToken=access_token)
        except ClientError:
            pass

    def user_id(self, access_token: str):
        """Return the verified Cognito sub for a token, or None."""
        try:
            user = self.client.get_user(AccessToken=access_token)
        except ClientError:
            return None
        return {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}.get("sub")


# ---- local authentication (GOVEASE_AUTH_MODE=local) -----------------------------------------------
class LocalAuth:
    """Same interface and result codes as CognitoAuth, backed by govease_core.local_auth (passwords hashed
    with scrypt in the local database; codes delivered to the local outbox file)."""
    mode = "local"

    def __init__(self):
        from govease_core import local_auth
        self.backend = local_auth

    def _call(self, fn, *args, mapping=None, **kwargs) -> Result:
        try:
            out = fn(*args, **kwargs)
        except self.backend.AuthError as exc:
            code = (mapping or {}).get(exc.code, exc.code)
            return Result(False, code)
        return Result(True, data=out or {})

    def sign_up(self, form: dict) -> Result:
        attributes = {"name": " ".join(form["full_name"].split()), "phone_number": normalize_phone(form["phone"]),
                      "locale": form["preferred_language"],
                      "preferred_username": form["citizen_id"].strip().upper()}
        result = self._call(self.backend.sign_up, form["email"], form["password"], attributes,
                            mapping={"invalid_input": "invalid_input"})
        if result.ok:
            result.data = {"confirmed": False, "delivery": "LOCAL_OUTBOX", "destination": result.data["destination"]}
        return result

    def confirm_sign_up(self, email: str, code: str) -> Result:
        return self._call(self.backend.confirm_sign_up, email, code)

    def resend_code(self, email: str) -> Result:
        return self._call(self.backend.resend_code, email)

    def sign_in(self, username: str, password: str) -> Result:
        result = self._call(self.backend.sign_in, username, password,
                            mapping={"disabled": "invalid_credentials", "locked": "too_many_requests"})
        if not result.ok:
            return result
        if result.data.get("challenge") == "NEW_PASSWORD_REQUIRED":
            return Result(False, "new_password_required", {"session": result.data["session"], "username": username})
        return Result(True, data=result.data["tokens"])

    def respond_new_password(self, username: str, session: str, new_password: str) -> Result:
        return self._call(self.backend.respond_new_password, username, session, new_password)

    def forgot_password(self, email: str) -> Result:
        return self._call(self.backend.forgot_password, email)

    def confirm_forgot_password(self, email: str, code: str, new_password: str) -> Result:
        return self._call(self.backend.confirm_forgot_password, email, code, new_password)

    def refresh(self, refresh_token: str) -> Result:
        return self._call(self.backend.refresh, refresh_token, mapping={"session_expired": "session_expired"})

    def sign_out(self, access_token: str) -> None:
        self.backend.sign_out(access_token)

    def user_id(self, access_token: str):
        try:
            return self.backend.verify(access_token)["sub"]
        except self.backend.AuthError:
            return None


# ---- server-side session ------------------------------------------------------------------------
def start_session(state, tokens: dict, sub: str, session_id: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    for k in _AUTH_KEYS:
        state.pop(k, None)
    state["auth"] = {"access_token": tokens["AccessToken"], "refresh_token": tokens.get("RefreshToken"),
                     "expires_at": now + int(tokens.get("ExpiresIn", 3600)), "login_at": now, "last_activity": now}
    state["actor_id"] = sub
    state["session_id"] = session_id


def check_session(state, now: float | None = None) -> str:
    """Return none, ok, refresh, idle or expired."""
    auth = state.get("auth")
    if not auth:
        return "none"
    now = time.time() if now is None else now
    if now - auth["login_at"] > MAX_SESSION:
        return "expired"
    if now - auth["last_activity"] > IDLE_TIMEOUT:
        return "idle"
    if auth["expires_at"] - now < REFRESH_MARGIN:
        return "refresh" if auth.get("refresh_token") else "expired"
    return "ok"


def apply_refresh(state, tokens: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    state["auth"]["access_token"] = tokens["AccessToken"]
    state["auth"]["expires_at"] = now + int(tokens.get("ExpiresIn", 3600))


def touch(state, now: float | None = None) -> None:
    if state.get("auth"):
        state["auth"]["last_activity"] = time.time() if now is None else now


def access_token(state):
    return (state.get("auth") or {}).get("access_token")


def end_session(state) -> None:
    for k in _AUTH_KEYS:
        state.pop(k, None)


def login_locked_for(state, now: float | None = None) -> int:
    until = state.get("login_locked_until", 0)
    remaining = int(until - (time.time() if now is None else now))
    return max(0, remaining)


def record_login_failure(state, now: float | None = None) -> None:
    state["login_failures"] = state.get("login_failures", 0) + 1
    if state["login_failures"] >= MAX_FAILED_LOGINS:
        state["login_locked_until"] = (time.time() if now is None else now) + LOCKOUT_SECONDS
        state["login_failures"] = 0


def reset_login_failures(state) -> None:
    state.pop("login_failures", None)
    state.pop("login_locked_until", None)
