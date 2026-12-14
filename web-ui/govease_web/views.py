"""Streamlit pages: sign-in, registration, verification, password reset and role dashboards.

Every data call carries the user's access token, and the backend enforces the
role and ownership rules. Hiding a page here is only a convenience.
"""
import re
import time

import streamlit as st

from . import auth as A, flows
from .i18n import error_text, t

APP_STATUSES = ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED", "ISSUED", "REJECTED",
                "CANCELLED", "DRAFT")
STAFF_NEXT = ("UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED", "REJECTED", "ISSUED", "CANCELLED")


class Ctx:
    def __init__(self, config, cognito, backend, lang, state, admin=None, agent=None):
        self.config, self.cognito, self.backend = config, cognito, backend
        self.lang, self.state, self.admin, self.agent = lang, state, admin, agent

    def tr(self, key, **values):
        return t(key, self.lang, **values)

    def call(self, tool, **args):
        result = self.backend.call(tool, A.access_token(self.state), **args)
        if result.get("error") == "UNAUTHENTICATED":
            A.end_session(self.state)
            flash(self.state, "warning", self.tr("session_expired"))
            st.rerun()
        return result

    def ok(self, result) -> bool:
        if "error" in result:
            st.error(error_text(result, self.lang))
            return False
        return True


def flash(state, level, text):
    state["flash"] = (level, text)


def show_flash(state):
    if "flash" in state:
        level, text = state.pop("flash")
        getattr(st, level)(text)


def file_link(container, ctx, label, url, key):
    """A link to a stored file: an S3 presigned URL, or (LOCAL file store) a short-lived local link
    served as a download. Both are issued by the backend only after its access checks."""
    if url and str(url).startswith("govease-local-file:"):
        from . import factory
        try:
            f = factory.fetch_local_file(url)
        except Exception:  # noqa: BLE001 - expired or unknown link
            container.caption(ctx.tr("link_expired"))
            return
        container.download_button(label, f["data"], file_name=f["file_name"], mime=f["content_type"], key=key)
    elif url:
        container.link_button(label, url)


def mode_banner(ctx) -> None:
    """Show the selected storage, sign-in, file and assistant modes in the sidebar."""
    m = ctx.config.get("modes") or {}
    if not m:
        return
    text = ctx.tr("mode_banner", storage=m.get("storage", "aws").upper(), auth=m.get("auth", "cognito").upper(),
                  files=m.get("files", "s3").upper())
    if m.get("storage") == "local":
        st.sidebar.warning(text + "  \n" + ctx.tr("mode_local_note", database=m.get("database") or ""))
    else:
        st.sidebar.caption(text)


def table(ctx, items, columns):
    if not items:
        st.info(ctx.tr("no_records"))
        return
    st.dataframe([{c: item.get(c, "") for c in columns} for item in items], hide_index=True, width="stretch")


# ---- unauthenticated pages ----------------------------------------------------------------------
AUTH_VIEWS = ("signin", "register", "verify", "forgot")


def _go(ctx, view, level=None, key=None, **values):
    ctx.state["auth_view_next"] = view
    if key:
        flash(ctx.state, level, ctx.tr(key, **values))
    st.rerun()


def render_auth(ctx, allowed=AUTH_VIEWS):
    if ctx.state.get("challenge"):
        return _new_password(ctx)
    if "auth_view_next" in ctx.state:
        ctx.state["auth_view"] = ctx.state.pop("auth_view_next")
    labels = {"signin": ctx.tr("sign_in"), "register": ctx.tr("register"),
              "verify": ctx.tr("verify_email"), "forgot": ctx.tr("forgot_password")}
    if ctx.state.get("auth_view") not in allowed:
        ctx.state["auth_view"] = allowed[0]
    view = st.radio(ctx.tr("sign_in"), allowed, format_func=labels.get, horizontal=True, key="auth_view",
                    label_visibility="collapsed")
    {"signin": _sign_in, "register": _register, "verify": _verify, "forgot": _forgot}[view](ctx)


def _sign_in(ctx):
    locked = A.login_locked_for(ctx.state)
    with st.form("signin_form", clear_on_submit=True):
        identifier = st.text_input(ctx.tr("email_or_citizen_id"), key="si_identifier")
        password = st.text_input(ctx.tr("password"), type="password", key="si_password")
        st.caption(ctx.tr("first_sign_in_hint"))
        submitted = st.form_submit_button(ctx.tr("sign_in"), key="si_submit", disabled=bool(locked))
    if locked:
        st.error(ctx.tr("locked", seconds=locked))
        return
    if not submitted:
        return
    code = flows.sign_in(ctx.state, ctx.cognito, ctx.backend, identifier, password)
    if code in ("ok", "new_password_required"):
        st.rerun()
    elif code == "not_confirmed":
        _go(ctx, "verify", "warning", "not_confirmed")
    elif code == "locked":
        st.error(ctx.tr("locked", seconds=A.login_locked_for(ctx.state)))
    else:
        st.error(ctx.tr(code))


def _language_select(ctx, key):
    return st.selectbox(ctx.tr("preferred_language"), A.LANGUAGES, index=A.LANGUAGES.index(ctx.lang),
                        format_func=lambda code: ctx.tr(f"lang_{code}"), key=key)


def _register(ctx):
    with st.form("register_form", clear_on_submit=True):
        form = {
            "full_name": st.text_input(ctx.tr("full_name"), key="rg_full_name"),
            "citizen_id": st.text_input(ctx.tr("citizen_id"), key="rg_citizen_id"),
            "email": st.text_input(ctx.tr("email"), key="rg_email"),
            "phone": st.text_input(ctx.tr("phone"), help=ctx.tr("phone_help"), key="rg_phone"),
            "preferred_language": _language_select(ctx, "rg_language"),
            "password": st.text_input(ctx.tr("password"), type="password", key="rg_password"),
            "confirm_password": st.text_input(ctx.tr("confirm_password"), type="password", key="rg_confirm"),
        }
        st.caption(ctx.tr("password_rules"))
        submitted = st.form_submit_button(ctx.tr("register"), key="rg_submit")
    if not submitted:
        return
    errors = A.validate_registration(form)
    if errors:
        for key in dict.fromkeys(errors):
            st.error(ctx.tr(key))
        return
    result = ctx.cognito.sign_up(form)
    if not result.ok:
        st.error(ctx.tr(result.code))
        return
    ctx.state["pending_email"] = form["email"].strip().lower()
    if result.data["confirmed"]:
        _go(ctx, "signin", "success", "signup_confirmed")
    if result.data["delivery"]:
        _go(ctx, "verify", "success", "signup_ok", destination=result.data["destination"])
    _go(ctx, "signin", "warning", "signup_no_delivery")


def _verify(ctx):
    with st.form("verify_form"):
        email = st.text_input(ctx.tr("email"), value=ctx.state.get("pending_email", ""), key="vf_email")
        code = st.text_input(ctx.tr("verification_code"), key="vf_code")
        verify = st.form_submit_button(ctx.tr("verify_email"), key="vf_submit")
        resend = st.form_submit_button(ctx.tr("resend_code"), key="vf_resend")
    if resend and email:
        result = ctx.cognito.resend_code(email)
        st.info(ctx.tr("code_sent")) if result.ok else st.error(ctx.tr(result.code))
    elif verify:
        if not email or not code:
            st.error(ctx.tr("err_required"))
            return
        result = ctx.cognito.confirm_sign_up(email, code)
        if result.ok or result.code == "already_verified":
            _go(ctx, "signin", "success", "verified_ok" if result.ok else "already_verified")
        st.error(ctx.tr(result.code))


def _forgot(ctx):
    if not ctx.state.get("reset_email"):
        with st.form("forgot_form"):
            email = st.text_input(ctx.tr("email"), key="fp_email")
            submitted = st.form_submit_button(ctx.tr("send_reset_code"), key="fp_submit")
        if submitted and email:
            result = ctx.cognito.forgot_password(email)
            if result.ok:
                ctx.state["reset_email"] = email.strip().lower()
                flash(ctx.state, "info", ctx.tr("reset_code_sent"))
                st.rerun()
            st.error(ctx.tr(result.code))
        return
    st.caption(ctx.state["reset_email"])
    with st.form("reset_form", clear_on_submit=True):
        code = st.text_input(ctx.tr("verification_code"), key="rp_code")
        password = st.text_input(ctx.tr("new_password"), type="password", key="rp_password")
        confirm = st.text_input(ctx.tr("confirm_password"), type="password", key="rp_confirm")
        st.caption(ctx.tr("password_rules"))
        submitted = st.form_submit_button(ctx.tr("set_password"), key="rp_submit")
    if st.button(ctx.tr("send_reset_code"), key="rp_restart"):
        ctx.state.pop("reset_email", None)
        st.rerun()
    if not submitted:
        return
    errors = A.validate_new_password(password, confirm) + ([] if code else ["err_required"])
    if errors:
        for key in dict.fromkeys(errors):
            st.error(ctx.tr(key))
        return
    result = ctx.cognito.confirm_forgot_password(ctx.state["reset_email"], code, password)
    if result.ok:
        ctx.state.pop("reset_email", None)
        _go(ctx, "signin", "success", "reset_ok")
    st.error(ctx.tr(result.code))


def _new_password(ctx):
    st.info(ctx.tr("new_password_required"))
    with st.form("new_password_form", clear_on_submit=True):
        password = st.text_input(ctx.tr("new_password"), type="password", key="np_password")
        confirm = st.text_input(ctx.tr("confirm_password"), type="password", key="np_confirm")
        st.caption(ctx.tr("password_rules"))
        submitted = st.form_submit_button(ctx.tr("set_password"), key="np_submit")
    if st.button(ctx.tr("sign_in"), key="np_cancel"):
        ctx.state.pop("challenge", None)
        st.rerun()
    if not submitted:
        return
    errors = A.validate_new_password(password, confirm)
    if errors:
        for key in dict.fromkeys(errors):
            st.error(ctx.tr(key))
        return
    code = flows.complete_new_password(ctx.state, ctx.cognito, ctx.backend, password)
    if code == "ok":
        st.rerun()
    st.error(ctx.tr(code))


# ---- profile completion (signed in, no role yet) ------------------------------------------------
def onboarding(ctx):
    st.subheader(ctx.tr("complete_profile"))
    if not ctx.state.get("registration_attempted"):
        ctx.state["registration_attempted"] = True
        result = ctx.call("complete_registration")  # uses the details given at sign-up
        if "error" not in result:
            flows.load_profile(ctx.state, ctx.backend, force=True)
            flash(ctx.state, "success", ctx.tr("profile_created"))
            st.rerun()
        ctx.state["registration_error"] = result
    _registration_error(ctx, ctx.state.get("registration_error"))
    st.caption(ctx.tr("complete_profile_help"))
    with st.form("profile_form"):
        full_name = st.text_input(ctx.tr("full_name"), key="pf_full_name")
        citizen_id = st.text_input(ctx.tr("citizen_id"), key="pf_citizen_id")
        phone = st.text_input(ctx.tr("phone"), help=ctx.tr("phone_help"), key="pf_phone")
        language = _language_select(ctx, "pf_language")
        submitted = st.form_submit_button(ctx.tr("submit"), key="pf_submit")
    if not submitted:
        return
    errors = A.validate_profile({"full_name": full_name, "citizen_id": citizen_id, "phone": phone,
                                 "preferred_language": language})
    if errors:
        for key in dict.fromkeys(errors):
            st.error(ctx.tr(key))
        return
    result = ctx.call("complete_registration", full_name=full_name, national_id=citizen_id.strip().upper(),
                      phone=A.normalize_phone(phone), preferred_language=language)
    if "error" in result:
        ctx.state["registration_error"] = result
        st.rerun()
    flows.load_profile(ctx.state, ctx.backend, force=True)
    flash(ctx.state, "success", ctx.tr("profile_created"))
    st.rerun()


def _registration_error(ctx, result):
    if not result:
        return
    if result.get("error") == "FORBIDDEN":
        st.warning(ctx.tr("verify_first"))
    elif result.get("error") == "CONFLICT":
        st.error(ctx.tr("citizen_id_taken"))
    elif result.get("error") == "VALIDATION_ERROR":
        st.info(ctx.tr("complete_profile_help"))
    else:
        st.error(error_text(result, ctx.lang))


# ---- shared sections ----------------------------------------------------------------------------
def go_to_section(ctx, dashboard, section):
    """Switch the sidebar page on the next run (widget state can't change after it is drawn)."""
    ctx.state[f"section_{dashboard}_next"] = section
    st.rerun()


def _section(ctx, keys, dashboard):
    if f"section_{dashboard}_next" in ctx.state:
        ctx.state[f"section_{dashboard}"] = ctx.state.pop(f"section_{dashboard}_next")
    return st.sidebar.radio(ctx.tr("tab_overview"), keys, format_func=ctx.tr, key=f"section_{dashboard}",
                            label_visibility="collapsed")


def _ask_agent(ctx, prompt):
    """Send a message in the shared conversation and return the reply."""
    from .assistant_chat import ask
    return ask(ctx, prompt)


def _agent_ready(ctx) -> bool:
    from .assistant_chat import ready
    return ready(ctx)


def assistant(ctx):
    """One conversation with the single upload button, uploaded files, messages and replies."""
    from .assistant_chat import page
    page(ctx, mode="citizen", key="history", allow_upload=True)


def _payments_due(ctx):
    result = ctx.call("list_applications")
    due = [a for a in result.get("applications", [])
           if a.get("status") == "APPROVED" and a.get("payment_status") in AWAITING_PAYMENT]
    if not due:
        return
    st.subheader(ctx.tr("payments_due"))
    for app in due:
        cols = st.columns([3, 1])
        cols[0].markdown(f"{md(app.get('service_name') or app.get('service_id'))} · {md(app['application_id'])} · "
                         f"{md(_money(ctx, app.get('fee'), app.get('currency')))}")
        if cols[1].button(ctx.tr("pay_now"), key=f"pay_now_{app['application_id']}"):
            ctx.state["tracking"] = app["application_id"]
            go_to_section(ctx, "citizen", "tab_applications")


def _notifications(ctx):
    st.subheader(ctx.tr("notifications"))
    result = ctx.call("list_notifications", limit=20)
    if not ctx.ok(result):
        return
    items = result["notifications"]
    table(ctx, items, ["created_at", "type", "message", "status"])
    unread = [n for n in items if n.get("status") == "UNREAD"]
    if unread and st.button(ctx.tr("mark_read"), key="mark_read"):
        for note in unread:
            ctx.call("mark_notification_read", notification_id=note["notification_id"])
        st.rerun()


# ---- CITIZEN ------------------------------------------------------------------------------------
def citizen(ctx):
    st.header(ctx.tr("dash_CITIZEN"))
    section = _section(ctx, ["tab_overview", "tab_services", "tab_documents", "tab_planner", "tab_renewal_request",
                             "tab_applications", "tab_payments",
                             "tab_appointments", "tab_notifications", "tab_assistant"], "citizen")
    record_status = ((ctx.state.get("profile") or {}).get("citizen") or {}).get("status", "ACTIVE")
    if record_status != "ACTIVE":
        st.warning(ctx.tr("record_not_active_" + record_status))
    if section == "tab_overview":
        citizen_profile = (ctx.state.get("profile") or {}).get("citizen") or {}
        st.subheader(ctx.tr("profile"))
        st.write({ctx.tr("full_name"): citizen_profile.get("full_name"),
                  ctx.tr("citizen_id"): citizen_profile.get("national_id"),
                  ctx.tr("email"): citizen_profile.get("email"), ctx.tr("phone"): citizen_profile.get("phone"),
                  ctx.tr("preferred_language"): ctx.tr(f"lang_{citizen_profile.get('preferred_language', 'en')}")})
        _payments_due(ctx)
        _notifications(ctx)
    elif section == "tab_notifications":
        from .notification_views import centre
        centre(ctx)
    elif section == "tab_documents":
        my_documents(ctx)
    elif section == "tab_planner":
        renewal_planner(ctx)
    elif section == "tab_renewal_request":
        renewal_request(ctx)
    elif section == "tab_services":
        service_catalog(ctx)
    elif section == "tab_applications":
        my_applications(ctx)
    elif section == "tab_payments":
        result = ctx.call("list_payments")
        if ctx.ok(result):
            st.caption(ctx.tr("sim_gateway_short"))
            payments = [{**p, "amount_text": _money(ctx, p.get("amount"), p.get("currency")),
                         "status_label": ctx.tr("pay_status_" + p.get("status", "PENDING")),
                         "date": (p.get("paid_at") or p.get("created_at", ""))[:10]} for p in result["payments"]]
            table(ctx, payments, ["payment_id", "application_id", "amount_text", "status_label", "date",
                                  "transaction_reference"])
            for p in payments:
                if p.get("status") in ("PAID", "REFUNDED"):
                    receipt_button(ctx, p["payment_id"], key=f"rcpt_{p['payment_id']}")
    elif section == "tab_appointments":
        result = ctx.call("list_appointments")
        if ctx.ok(result):
            table(ctx, result["appointments"], ["appointment_id", "service_id", "branch", "date", "time_slot",
                                                "status"])
    else:
        assistant(ctx)


# ---- My Documents -------------------------------------------------------------------------------
STATUS_COLORS = {"VALID": "green", "EXPIRING_SOON": "orange", "EXPIRED": "red", "UNDER_RENEWAL": "blue",
                 "INVALID": "gray", "SUPERSEDED": "gray"}
RENEWABLE = ("ACTIVE", "VALID", "EXPIRING_SOON", "EXPIRED")
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~:$])")


def md(text) -> str:
    """Escape user or document text before it goes into Markdown."""
    return _MD_SPECIAL.sub(r"\\\1", str(text or ""))


def _document_types(ctx) -> list:
    if "doc_types" not in ctx.state:
        result = ctx.call("list_document_types")
        if "error" in result:
            return [{"code": "OTHER", "en": "Other", "ar": "أخرى"}]
        ctx.state["doc_types"] = result["document_types"]
    return ctx.state["doc_types"]


def _type_label(ctx, code) -> str:
    for item in _document_types(ctx):
        if item["code"] == code:
            return item["ar" if ctx.lang == "ar" else "en"]
    return str(code or "")


def my_documents(ctx):
    st.subheader(ctx.tr("my_documents"))
    _upload_section(ctx)
    result = ctx.call("list_documents")
    if not ctx.ok(result):
        return
    docs = [d for d in result["documents"] if d.get("display_status") != "SUPERSEDED"]
    history = [d for d in result["documents"] if d.get("display_status") == "SUPERSEDED"]
    if not docs and not history:
        st.info(ctx.tr("no_documents"))
        return
    columns = st.columns(2)  # Streamlit stacks columns on narrow screens
    for i, doc in enumerate(docs):
        with columns[i % 2]:
            _document_card(ctx, doc)
    if history:
        with st.expander(ctx.tr("document_history", count=len(history))):
            for doc in history:
                _document_card(ctx, doc)


def _document_card(ctx, doc):
    status = doc.get("display_status", "VALID")
    doc_id = doc["document_id"]
    with st.container(border=True):
        st.markdown(f"**{md(_type_label(ctx, doc.get('document_type')))}**  \n"
                    f":{STATUS_COLORS.get(status, 'gray')}[● {ctx.tr('status_' + status)}]")
        details = [(ctx.tr("document_number"), doc.get("document_number")),
                   (ctx.tr("holder_name"), doc.get("holder_name")),
                   (ctx.tr("issue_date"), doc.get("issue_date")), (ctx.tr("expiry_date"), doc.get("expiry_date")),
                   (ctx.tr("issuing_authority"), doc.get("issuing_authority"))]
        st.markdown("  \n".join(f"{md(label)}: {md(value)}" for label, value in details if value))
        if doc.get("source") in ("ISSUED_BY_STAFF", "EXTERNAL_VERIFIED"):
            st.caption(ctx.tr("renewed_document", date=str(doc.get("registered_at", ""))[:10]))
        if doc.get("superseded_by"):
            st.caption(ctx.tr("superseded_note", date=str(doc.get("superseded_at", ""))[:10]))
        if doc.get("demonstration_record"):
            st.caption(ctx.tr("demo_record_badge"))
        left, right = st.columns(2)
        if doc.get("s3_key"):
            links = (ctx.state.get("doc_links") or {}).get(doc_id)
            if links and links["expires_at"] > time.time():
                file_link(left, ctx, ctx.tr("view"), links["view_url"], f"view_{doc_id}")
                file_link(right, ctx, ctx.tr("download"), links["download_url"], f"download_{doc_id}")
                st.caption(ctx.tr("link_expires"))
            elif left.button(ctx.tr("get_link"), key=f"link_{doc_id}"):
                out = ctx.call("get_document_url", document_id=doc_id)
                if ctx.ok(out):
                    ctx.state.setdefault("doc_links", {})[doc_id] = {
                        "view_url": out["view_url"], "download_url": out["download_url"],
                        "expires_at": time.time() + int(out["expires_in"]) - 15}
                    st.rerun()
        if doc.get("status") in RENEWABLE and status != "VALID":
            if right.button(ctx.tr("start_renewal"), key=f"renew_{doc_id}"):
                open_renewal_request(ctx, doc_id)


def _upload_section(ctx):
    pending = ctx.state.get("pending_upload")
    if pending:
        _review_form(ctx, pending)
        return
    counter = ctx.state.get("upload_counter", 0)
    uploaded = st.file_uploader(ctx.tr("upload_document"), type=["pdf", "jpg", "jpeg", "png"],
                                key=f"doc_upload_{counter}")
    st.caption(ctx.tr("upload_help"))
    if uploaded is None:
        return
    with st.spinner(ctx.tr("reading_document")):
        outcome = flows.process_upload(ctx.state, ctx.backend, ctx.agent,
                                       uploaded.name, uploaded.getvalue(), ctx.lang)
    ctx.state["upload_counter"] = counter + 1  # clear the uploader so the file is processed once
    if outcome.get("error_key"):
        flash(ctx.state, "error", ctx.tr(outcome["error_key"]))
    elif outcome.get("result"):
        flash(ctx.state, "error", error_text(outcome["result"], ctx.lang))
    st.rerun()


def _review_form(ctx, pending):
    uid = pending["upload_id"]
    values = pending.get("extracted") or {}
    st.markdown(f"**{ctx.tr('review_extracted')}**: {md(pending.get('file_name'))}")
    st.caption(ctx.tr("review_help"))
    for warning in pending.get("warnings") or []:
        st.warning(ctx.tr(f"warn_{warning}"))
    if ctx.state.get("history") and ctx.agent is not None:
        st.caption(ctx.tr("assistant_reviewed"))
    types = _document_types(ctx)
    codes = [x["code"] for x in types]
    detected = values.get("document_type") if values.get("document_type") in codes else "OTHER"
    with st.form(f"review_form_{uid}"):
        document_type = st.selectbox(ctx.tr("document_type"), codes, index=codes.index(detected),
                                     format_func=lambda c: _type_label(ctx, c), key=f"rv_type_{uid}")
        number = st.text_input(ctx.tr("document_number"), value=values.get("document_number") or "",
                               key=f"rv_number_{uid}")
        holder = st.text_input(ctx.tr("holder_name"), value=values.get("holder_name") or "", key=f"rv_holder_{uid}")
        issued = st.text_input(ctx.tr("issue_date"), value=values.get("issue_date") or "",
                               help=ctx.tr("date_format_help"), key=f"rv_issue_{uid}")
        expiry = st.text_input(ctx.tr("expiry_date"), value=values.get("expiry_date") or "",
                               help=ctx.tr("date_format_help"), key=f"rv_expiry_{uid}")
        authority = st.text_input(ctx.tr("issuing_authority"), value=values.get("issuing_authority") or "",
                                  key=f"rv_authority_{uid}")
        save = st.form_submit_button(ctx.tr("save_document"), key="rv_save")
        discard = st.form_submit_button(ctx.tr("discard"), key="rv_discard")
    if discard:
        ctx.call("cancel_upload", upload_id=uid)
        ctx.state.pop("pending_upload", None)
        flash(ctx.state, "info", ctx.tr("upload_discarded"))
        st.rerun()
    if save:
        if not number.strip() or not issued.strip() or not expiry.strip():
            st.error(ctx.tr("err_required"))
            return
        result = ctx.call("save_uploaded_document", upload_id=uid, document_type=document_type,
                          document_number=number.strip(), issue_date=issued.strip(), expiry_date=expiry.strip(),
                          holder_name=holder.strip(), issuing_authority=authority.strip())
        if not ctx.ok(result):
            return
        ctx.state.pop("pending_upload", None)
        flash(ctx.state, "success", ctx.tr("document_saved"))
        st.rerun()


# ---- Renewal planner ----------------------------------------------------------------------------
STATUS_DOTS = {"VALID": "🟢", "EXPIRING_SOON": "🟠", "EXPIRED": "🔴", "UNDER_RENEWAL": "🔵", "INVALID": "⚪"}
WEEKDAYS = {"en": ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"),
            "ar": ("الأحد", "الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت")}
MONTHS = {"en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
                 "October", "November", "December"),
          "ar": ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر",
                 "نوفمبر", "ديسمبر")}


def _money(ctx, amount, currency) -> str:
    if amount is None or amount == "":
        return ctx.tr("fee_not_configured")
    if isinstance(amount, str):  # some catalog rows store the fee as text, e.g. "AED 500"
        return amount
    value = f"{amount:,.2f}".rstrip("0").rstrip(".") if isinstance(amount, float) else f"{amount:,}"
    if not currency or currency == "CURRENCY_NOT_CONFIGURED":
        return f"{value} ({ctx.tr('currency_not_configured')})"
    return f"{currency} {value}"


def _days_text(ctx, days) -> str:
    if days is None:
        return "—"
    if days > 0:
        return ctx.tr("days_left", days=days)
    return ctx.tr("expires_today") if days == 0 else ctx.tr("expired_ago", days=-days)


def renewal_planner(ctx):
    st.subheader(ctx.tr("renewal_planner"))
    plan = ctx.call("get_renewal_plan")
    if not ctx.ok(plan):
        return
    if plan["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))
    st.caption(ctx.tr("planner_thresholds", days=plan["expiring_soon_days"],
                      reminders=", ".join(str(d) for d in plan["reminder_days"])))
    counts, upcoming = plan["counts"], plan["upcoming"]
    cols = st.columns(4)
    cols[0].metric(ctx.tr("status_EXPIRING_SOON"), counts["EXPIRING_SOON"])
    cols[1].metric(ctx.tr("status_EXPIRED"), counts["EXPIRED"])
    cols[2].metric(ctx.tr("status_UNDER_RENEWAL"), counts["UNDER_RENEWAL"])
    cost = " + ".join(_money(ctx, c["total"], c["currency"]) for c in upcoming["costs"]) or ctx.tr("no_cost")
    cols[3].metric(ctx.tr("upcoming_cost", days=upcoming["within_days"]), cost)
    if upcoming["fee_not_configured"]:
        st.caption(ctx.tr("fees_missing", count=upcoming["fee_not_configured"]))
    if not plan["documents"]:
        st.info(ctx.tr("no_documents"))
        return
    view = st.radio(ctx.tr("planner_view"), ("list", "calendar"), horizontal=True, key="planner_view",
                    format_func=lambda x: ctx.tr(f"view_{x}"))
    if view == "calendar":
        _planner_calendar(ctx, plan["documents"])
    else:
        for entry in plan["documents"]:
            _planner_item(ctx, entry, plan["expiring_soon_days"])
    _planner_questions(ctx)


def _planner_item(ctx, entry, soon_days):
    renewal = entry.get("renewal") or {}
    status = entry["status"]
    with st.container(border=True):
        st.markdown(f"**{md(_type_label(ctx, entry['document_type']))}** {md(entry['masked_number'])}  \n"
                    f":{STATUS_COLORS.get(status, 'gray')}[● {ctx.tr('status_' + status)}] · "
                    f"{md(_days_text(ctx, entry['days_remaining']))}")
        fee = _money(ctx, renewal.get("fee"), renewal.get("currency")) if renewal else ctx.tr("no_renewal_service")
        if renewal.get("demonstration") and renewal.get("fee") is not None:
            fee += f" — {ctx.tr('demo_value')}"
        processing = (ctx.tr("processing_days", days=renewal["processing_days"])
                      if renewal.get("processing_days") is not None else ctx.tr("not_configured"))
        rows = [(ctx.tr("expiry_date"), entry["expiry_date"]), (ctx.tr("renewal_fee"), fee),
                (ctx.tr("processing_time"), processing),
                (ctx.tr("eligibility"), ctx.tr("eligible_yes") if entry["eligible"] else ctx.tr("eligible_no"))]
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in rows))
        st.caption(ctx.tr("elig_" + entry["eligibility_reason"], days=soon_days))
        if entry.get("reminder_threshold_days"):
            st.caption(ctx.tr("reminder_reached", days=entry["reminder_threshold_days"]))
        elif entry.get("next_reminder_date"):
            st.caption(ctx.tr("next_reminder", date=entry["next_reminder_date"]))
        if renewal.get("required_documents"):
            with st.expander(ctx.tr("required_documents")):
                st.markdown("\n".join(f"- {md(item)}" for item in renewal["required_documents"]))
        if entry["eligible"] and st.button(ctx.tr("renew_now"), key=f"renew_now_{entry['document_id']}"):
            open_renewal_request(ctx, entry["document_id"])


def _planner_calendar(ctx, entries):
    import calendar as cal
    by_month = {}
    for entry in entries:
        if entry.get("expiry_date"):
            by_month.setdefault(entry["expiry_date"][:7], []).append(entry)
    lang = "ar" if ctx.lang == "ar" else "en"
    for month in sorted(by_month):
        year, mon = int(month[:4]), int(month[5:7])
        items = by_month[month]
        marks = {}
        for entry in items:
            marks.setdefault(int(entry["expiry_date"][8:10]), []).append(STATUS_DOTS.get(entry["status"], "⚪"))
        st.markdown(f"#### {MONTHS[lang][mon - 1]} {year}")
        weeks = cal.Calendar(firstweekday=6).monthdayscalendar(year, mon)  # weeks start on Sunday
        header = "| " + " | ".join(WEEKDAYS[lang]) + " |\n|" + "---|" * 7
        body = "\n".join("| " + " | ".join(
            "" if d == 0 else (f"**{d}** {''.join(marks[d])}" if d in marks else str(d)) for d in week) + " |"
            for week in weeks)
        st.markdown(header + "\n" + body)
        st.markdown("\n".join(
            f"- {STATUS_DOTS.get(e['status'], '⚪')} {md(e['expiry_date'])}: "
            f"{md(_type_label(ctx, e['document_type']))} {md(e['masked_number'])} — "
            f"{md(ctx.tr('status_' + e['status']))}, {md(_days_text(ctx, e['days_remaining']))}" for e in items))


def _planner_questions(ctx):
    if not _agent_ready(ctx):
        return
    st.markdown(f"**{ctx.tr('ask_assistant')}**")
    left, right = st.columns(2)
    question = None
    if left.button(ctx.tr("ask_expiring"), key="ask_expiring"):
        question = ctx.tr("ask_expiring_prompt")
    if right.button(ctx.tr("ask_costs"), key="ask_costs"):
        question = ctx.tr("ask_costs_prompt")
    if question:
        with st.spinner(ctx.tr("assistant_thinking")):
            reply = _ask_agent(ctx, question)
        st.caption(ctx.tr("assistant_in_chat"))
        with st.chat_message("assistant"):
            st.write(reply)


# ---- Renewal request ----------------------------------------------------------------------------
APP_STATUS_COLORS = {"DRAFT": "gray", "SUBMITTED": "blue", "UNDER_REVIEW": "orange",
                     "ADDITIONAL_INFO_REQUIRED": "orange", "APPROVED": "green", "ISSUED": "green",
                     "REJECTED": "red", "CANCELLED": "gray"}
PROGRESS = ("SUBMITTED", "UNDER_REVIEW", "APPROVED", "COMPLETED")
PREFILLED_LABELS = (("full_name", "full_name"), ("national_id", "citizen_id"), ("date_of_birth", "date_of_birth"),
                    ("email", "email"), ("document_type", "document_type"), ("document_number", "document_number"),
                    ("document_expiry_date", "expiry_date"), ("issuing_authority", "issuing_authority"))


def open_renewal_request(ctx, document_id):
    ctx.state["renewal_request"] = {"document_id": document_id, "attachments": {}}
    go_to_section(ctx, "citizen", "tab_renewal_request")


def _fee_text(ctx, service) -> str:
    text = _money(ctx, service.get("fee"), service.get("currency"))
    if service.get("demonstration") and service.get("fee") is not None:
        text += f" — {ctx.tr('demo_value')}"
    return text


def renewal_request(ctx):
    st.subheader(ctx.tr("renewal_request"))
    request = ctx.state.setdefault("renewal_request", {"attachments": {}})
    plan = ctx.call("get_renewal_plan")
    if not ctx.ok(plan):
        return
    by_id = {e["document_id"]: e for e in plan["documents"]}
    # Eligible documents, plus documents already under renewal so their open request can be tracked.
    options = [e["document_id"] for e in plan["documents"] if e["eligible"] or e["status"] == "UNDER_RENEWAL"]
    if request.get("document_id") in by_id and request["document_id"] not in options:
        options.insert(0, request["document_id"])  # show why the chosen document cannot be renewed
    if not options:
        st.info(ctx.tr("no_eligible_documents"))
        return
    chosen = st.selectbox(
        ctx.tr("select_document"), options,
        index=options.index(request["document_id"]) if request.get("document_id") in options else 0,
        format_func=lambda i: f"{_type_label(ctx, by_id[i]['document_type'])} {by_id[i]['masked_number']} — "
                              f"{_days_text(ctx, by_id[i]['days_remaining'])}", key="rr_document")
    if chosen != request.get("document_id"):
        request = ctx.state["renewal_request"] = {"document_id": chosen, "attachments": {}}
    prep = ctx.call("prepare_renewal", document_id=chosen)
    if not ctx.ok(prep):
        return
    if prep["open_application"]:
        st.warning(ctx.tr("renewal_already_open", application_id=prep["open_application"]["application_id"]))
        if st.button(ctx.tr("track_application"), key="rr_track_open"):
            ctx.state["tracking"] = prep["open_application"]["application_id"]
            go_to_section(ctx, "citizen", "tab_applications")
        return
    if not prep["eligibility"]["eligible"]:
        st.warning(ctx.tr("elig_" + prep["eligibility"]["eligibility_reason"], days=plan["expiring_soon_days"]))
        return
    service = prep["service"]
    if prep["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))

    # 1. Service, fee, time and requirements, straight from the services table.
    with st.container(border=True):
        title = service.get("name_ar") if ctx.lang == "ar" and service.get("name_ar") else service.get("service_name")
        st.markdown(f"**{md(title or service['service_id'])}**")
        if service.get("description"):
            st.caption(service["description"])
        if service.get("validity_months"):
            st.caption(ctx.tr("validity_text", months=service["validity_months"]))
        processing = (ctx.tr("processing_days", days=service["processing_days"])
                      if service.get("processing_days") is not None else ctx.tr("not_configured"))
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in (
            (ctx.tr("department"), service.get("department") or ctx.tr("not_configured")),
            (ctx.tr("renewal_fee"), _fee_text(ctx, service)), (ctx.tr("processing_time"), processing))))
        st.markdown(f"**{ctx.tr('renewal_requirements')}**")
        if service.get("requirements"):
            st.markdown("\n".join(f"- {md(r)}" for r in service["requirements"]))
        else:
            st.caption(ctx.tr("requirements_not_configured"))

    # 2. Supporting documents: on file, uploaded now, or missing.
    st.markdown(f"**{ctx.tr('supporting_documents')}**")
    supporting = prep["supporting_documents"]
    if not supporting:
        st.caption(ctx.tr("no_supporting_required"))
    attachments = request["attachments"]
    for item in supporting:
        idx = item["index"]
        if item["satisfied_by"]:
            st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('on_file', label=item['satisfied_by']['label']))}")
        elif str(idx) in attachments:
            st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('uploaded_file', name=attachments[str(idx)]['file_name']))}")
        else:
            st.markdown(f"❌ {md(item['requirement'])} — {md(ctx.tr('missing'))}")
            counter = request.get("counter", 0)
            uploaded = st.file_uploader(ctx.tr("upload_supporting", requirement=item["requirement"]),
                                        type=["pdf", "jpg", "jpeg", "png"], key=f"rr_sup_{chosen}_{idx}_{counter}")
            if uploaded is not None:
                with st.spinner(ctx.tr("reading_document")):
                    outcome = flows.process_supporting_upload(ctx.state, ctx.backend, uploaded.name,
                                                              uploaded.getvalue(), item["requirement"])
                request["counter"] = counter + 1
                if outcome.get("upload"):
                    attachments[str(idx)] = outcome["upload"]
                elif outcome.get("error_key"):
                    flash(ctx.state, "error", ctx.tr(outcome["error_key"]))
                else:
                    flash(ctx.state, "error", error_text(outcome["result"], ctx.lang))
                st.rerun()
    missing = [i["requirement"] for i in supporting if not i["satisfied_by"] and str(i["index"]) not in attachments]

    # 3. The application form: verified fields are read-only; contact details can be changed.
    st.markdown(f"**{ctx.tr('application_form')}**")
    st.caption(ctx.tr("prefilled_help"))
    prefilled, editable = prep["form"]["prefilled"], prep["form"]["editable"]
    left, right = st.columns(2)
    for i, (field, label) in enumerate(PREFILLED_LABELS):
        if field in prefilled:
            value = _type_label(ctx, prefilled[field]) if field == "document_type" else prefilled[field]
            (left if i % 2 == 0 else right).text_input(ctx.tr(label), value=str(value), disabled=True,
                                                       key=f"rr_pre_{field}_{chosen}")
    phone = st.text_input(ctx.tr("contact_phone"), value=editable.get("contact_phone") or "",
                          help=ctx.tr("phone_help"), key=f"rr_phone_{chosen}")
    language = st.selectbox(ctx.tr("preferred_language"), A.LANGUAGES,
                            index=A.LANGUAGES.index(editable.get("preferred_language", "en"))
                            if editable.get("preferred_language") in A.LANGUAGES else 0,
                            format_func=lambda c: ctx.tr(f"lang_{c}"), key=f"rr_lang_{chosen}")
    notes = st.text_area(ctx.tr("notes"), max_chars=500, key=f"rr_notes_{chosen}")

    # 4. Review and explicit confirmation.
    with st.container(border=True):
        st.markdown(f"**{ctx.tr('review_application')}**")
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in (
            (ctx.tr("document"), f"{_type_label(ctx, prep['document']['document_type'])} "
                                 f"{prep['document']['masked_number']}"),
            (ctx.tr("renewal_fee"), _fee_text(ctx, service)),
            (ctx.tr("supporting_documents"), ctx.tr("all_attached") if not missing
             else ctx.tr("still_missing", items=", ".join(missing))))))
        confirmed = st.checkbox(ctx.tr("confirm_submission"), key=f"rr_confirm_{chosen}")
        ready = confirmed and not missing
        if missing:
            st.caption(ctx.tr("upload_missing_first"))
        if st.button(ctx.tr("submit_request"), key="rr_submit", type="primary", disabled=not ready):
            if phone and not A.valid_phone(phone):
                st.error(ctx.tr("err_phone"))
                return
            result = ctx.call("submit_application", service_type=service["service_id"],
                              form_data={"contact_phone": A.normalize_phone(phone), "preferred_language": language,
                                         "notes": notes.strip()},
                              citizen_id=prefilled.get("citizen_id"), document_id=chosen,
                              application_type="RENEWAL", confirmed=True,
                              attachments=[{"requirement_index": int(k), "upload_id": a["upload_id"]}
                                           for k, a in attachments.items()])
            if not ctx.ok(result):
                return
            ctx.state.pop("renewal_request", None)
            ctx.state["tracking"] = result["application_id"]
            flash(ctx.state, "success", ctx.tr("request_submitted", application_id=result["application_id"]))
            go_to_section(ctx, "citizen", "tab_applications")


# ---- Service catalog ----------------------------------------------------------------------------
def service_catalog(ctx):
    st.subheader(ctx.tr("service_catalog"))
    result = ctx.call("list_service_catalog")
    if not ctx.ok(result):
        return
    if result.get("demonstration_data"):
        st.warning(ctx.tr("demo_notice"))
    kind = st.radio(ctx.tr("process_type"), ("ALL", "NEW_ISSUANCE", "RENEWAL"), horizontal=True,
                    format_func=lambda k: ctx.tr("an_all") if k == "ALL" else ctx.tr("ptype_" + k), key="cat_kind")
    items = [x for x in result["services"] if kind == "ALL" or x.get("service_type") == kind]
    if not items:
        st.info(ctx.tr("no_records"))
    for svc in items:
        name = svc.get("name_ar") if ctx.lang == "ar" and svc.get("name_ar") else svc.get("name")
        with st.container(border=True):
            st.markdown(f"**{md(name or svc['service_id'])}** · "
                        f"{md(ctx.tr('ptype_' + svc['service_type']) if svc.get('service_type') else '')}")
            if svc.get("description"):
                st.caption(svc["description"])
            rows = [(ctx.tr("renewal_fee"), _fee_text(ctx, svc)),
                    (ctx.tr("processing_time"), ctx.tr("processing_days", days=svc["timeline_days"])
                     if svc.get("timeline_days") else ctx.tr("not_configured")),
                    (ctx.tr("validity_label"), ctx.tr("validity_text", months=svc["validity_months"])
                     if svc.get("validity_months") else ctx.tr("not_configured")),
                    (ctx.tr("department"), svc.get("department") or ctx.tr("not_configured"))]
            st.markdown("  \n".join(f"{md(k)}: {md(v)}" for k, v in rows))
            if svc.get("required_documents"):
                st.markdown(f"**{ctx.tr('supporting_documents')}**\n" +
                            "\n".join(f"- {md(d)}" for d in svc["required_documents"]))
            if svc.get("requirements"):
                st.markdown(f"**{ctx.tr('eligibility_notes')}**\n" + "\n".join(f"- {md(r)}" for r in svc["requirements"]))
            if svc.get("service_type") == "RENEWAL":
                if st.button(ctx.tr("renew_from_documents"), key=f"cat_renew_{svc['service_id']}"):
                    go_to_section(ctx, "citizen", "tab_planner")
            elif svc.get("staff_only_submission"):
                _book_form(ctx, svc)  # civil ID and passport issuance: staff submit it at the centre
            else:
                _apply_form(ctx, svc)


SLOTS = tuple(f"{h:02d}:{m}" for h in range(8, 16) for m in ("00", "30"))


def _book_form(ctx, svc):
    """New civil IDs and passports are applied for in person: the citizen books a visit."""
    from datetime import date, timedelta
    sid = svc["service_id"]
    st.info(ctx.tr("apply_in_person"))
    with st.expander(ctx.tr("book_appointment")):
        with st.form(f"bk_{sid}"):
            day = st.date_input(ctx.tr("appointment_date"), value=date.today() + timedelta(days=1), key=f"bk_date_{sid}")
            slot = st.selectbox(ctx.tr("time_slot"), SLOTS, index=2, key=f"bk_slot_{sid}")
            submitted = st.form_submit_button(ctx.tr("book_appointment"), key=f"bk_submit_{sid}")
        if submitted:
            out = ctx.call("book_appointment", service_type=sid, preferred_date=day.isoformat(), time_slot=slot)
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("appointment_booked", date=out["date"], time=out["time_slot"],
                                                   branch=out["branch"]))
                st.rerun()


def _apply_form(ctx, svc):
    """Apply for a new issuance. The fee and requirements come from the process version shown."""
    sid = svc["service_id"]
    with st.expander(ctx.tr("apply_new")):
        with st.form(f"apply_{sid}"):
            phone = st.text_input(ctx.tr("contact_phone"), help=ctx.tr("phone_help"), key=f"ap_phone_{sid}")
            notes = st.text_area(ctx.tr("notes"), max_chars=500, key=f"ap_notes_{sid}")
            confirm = st.checkbox(ctx.tr("confirm_application"), key=f"ap_confirm_{sid}")
            submitted = st.form_submit_button(ctx.tr("submit"), key=f"ap_submit_{sid}")
        if not submitted:
            return
        if not confirm:
            st.error(ctx.tr("confirm_first"))
            return
        if phone and not A.valid_phone(phone):
            st.error(ctx.tr("err_phone"))
            return
        citizen_id = ((ctx.state.get("profile") or {}).get("citizen") or {}).get("citizen_id")
        out = ctx.call("submit_application", service_type=sid, citizen_id=citizen_id,
                       form_data={k: val for k, val in {"contact_phone": A.normalize_phone(phone),
                                                        "notes": notes.strip()}.items() if val})
        if ctx.ok(out):
            ctx.state["tracking"] = out["application_id"]
            flash(ctx.state, "success", ctx.tr("application_submitted", application_id=out["application_id"]))
            go_to_section(ctx, "citizen", "tab_applications")


# ---- My Applications ----------------------------------------------------------------------------
def my_applications(ctx):
    st.subheader(ctx.tr("my_applications"))
    with st.form("track_form", clear_on_submit=True):
        app_id = st.text_input(ctx.tr("track_by_id"), key="tr_id")
        if st.form_submit_button(ctx.tr("track_application"), key="tr_submit") and app_id.strip():
            ctx.state["tracking"] = app_id.strip()
    if ctx.state.get("tracking"):
        _application_detail(ctx, ctx.state["tracking"])
    result = ctx.call("list_applications")
    if not ctx.ok(result):
        return
    if not result["applications"]:
        st.info(ctx.tr("no_applications"))
    for app in result["applications"]:
        status = app.get("status", "SUBMITTED")
        with st.container(border=True):
            st.markdown(f"**{md(app.get('service_name') or app.get('service_id'))}** · "
                        f"{md(ctx.tr('app_type_' + _app_type(app)))}  \n"
                        f":{APP_STATUS_COLORS.get(status, 'gray')}[● {ctx.tr('app_status_' + status)}] · "
                        f"{md(ctx.tr('pay_status_' + app.get('payment_status', 'NOT_DUE')))}  \n"
                        f"{md(app['application_id'])} · {md(app.get('submitted_date') or app.get('created_at', '')[:10])}")
            if st.button(ctx.tr("track_application"), key=f"track_{app['application_id']}"):
                ctx.state["tracking"] = app["application_id"]
                st.rerun()


def _application_detail(ctx, application_id):
    app = ctx.call("check_status", application_id=application_id)
    if app.get("error"):
        st.error(ctx.tr("application_not_found") if app["error"] in ("not found", "FORBIDDEN", "VALIDATION_ERROR")
                 else error_text(app, ctx.lang))  # the same message for missing and not-yours
        ctx.state.pop("tracking", None)
        return
    status = app.get("status", "SUBMITTED")
    with st.container(border=True):
        st.markdown(f"### {md(app.get('service_name') or app.get('service_id'))}")
        st.markdown(f":{APP_STATUS_COLORS.get(status, 'gray')}[● {ctx.tr('app_status_' + status)}]")
        if status in PROGRESS:
            st.progress((PROGRESS.index(status) + 1) / len(PROGRESS))
        form = app.get("form_data") or {}
        fee = {"fee": app.get("fee"), "currency": app.get("currency"), "demonstration": app.get("fee_demonstration")}
        rows = [(ctx.tr("application"), app["application_id"]),
                (ctx.tr("application_type"), ctx.tr("app_type_" + _app_type(app))),
                (ctx.tr("department"), app.get("department") or ctx.tr("not_configured")),
                (ctx.tr("submitted_date"), app.get("submitted_date") or str(app.get("created_at", ""))[:10]),
                (ctx.tr("renewal_fee"), _fee_text(ctx, fee)),
                (ctx.tr("payment_status"), ctx.tr("pay_status_" + app.get("payment_status", "NOT_DUE")))]
        if form.get("document_type"):
            rows.append((ctx.tr("document"), f"{_type_label(ctx, form['document_type'])} "
                                             f"{_mask(form.get('document_number'))}"))
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in rows))
        if app.get("attachments"):
            st.markdown(f"**{ctx.tr('supporting_documents')}**")
            st.markdown("\n".join(f"- {md(a['requirement'])}: {md(a.get('file_name') or a.get('label'))}"
                                  for a in app["attachments"]))
        decision = app.get("last_decision") or {}
        if decision.get("reason") and decision.get("status") in ("REJECTED", "ADDITIONAL_INFO_REQUIRED"):
            st.warning(ctx.tr("last_decision", status=ctx.tr("app_status_" + decision["status"]),
                              reason=decision["reason"]))
        if status == "ADDITIONAL_INFO_REQUIRED":
            _resubmit_form(ctx, app)
        if status in ("COMPLETED", "ISSUED") and app.get("issued_document_id"):
            st.success(ctx.tr("renewed_available"))
            if st.button(ctx.tr("open_my_documents"), key=f"open_docs_{app['application_id']}"):
                go_to_section(ctx, "citizen", "tab_documents")
        if app.get("application_type") == "RENEWAL" and status in ("SUBMITTED", "UNDER_REVIEW",
                                                                   "ADDITIONAL_INFO_REQUIRED", "APPROVED"):
            _external_issuance(ctx, app)
        if status == "APPROVED" and app.get("payment_status") in AWAITING_PAYMENT:
            _checkout(ctx, app, fee)
        if app.get("payment_status") == "PAID" and app.get("payment_id"):
            receipt_button(ctx, app["payment_id"], key=f"rcpt_app_{app['application_id']}")
        st.markdown(f"**{ctx.tr('status_history')}**")
        st.markdown("\n".join(
            f"- {md(str(h.get('at', ''))[:16].replace('T', ' '))} — {md(ctx.tr('app_status_' + h.get('status', '')))}"
            + (f": {md(h['note'])}" if h.get("note") else "") for h in app.get("status_history") or [])
            or ctx.tr("no_records"))
        if st.button(ctx.tr("close"), key="tr_close"):
            ctx.state.pop("tracking", None)
            st.rerun()


def _external_issuance(ctx, app):
    """The renewed document was issued elsewhere: the citizen uploads it for staff verification."""
    aid, claim = app["application_id"], app.get("external_issuance") or {}
    if claim.get("status") == "PENDING_VERIFICATION":
        st.info(ctx.tr("external_pending"))
        return
    if claim.get("status") == "REJECTED":
        st.warning(ctx.tr("external_rejected_citizen", reason=claim.get("rejection_reason", "")))
    with st.expander(ctx.tr("issued_elsewhere")):
        st.caption(ctx.tr("issued_elsewhere_help"))
        counter = ctx.state.get(f"ext_counter_{aid}", 0)
        with st.form(f"ext_form_{aid}_{counter}"):
            number = st.text_input(ctx.tr("document_number"), key=f"ex_num_{aid}")
            cols = st.columns(2)
            issued = cols[0].text_input(ctx.tr("issue_date"), help=ctx.tr("date_format_help"), key=f"ex_iss_{aid}")
            expiry = cols[1].text_input(ctx.tr("expiry_date"), help=ctx.tr("date_format_help"), key=f"ex_exp_{aid}")
            authority = st.text_input(ctx.tr("issuing_authority"), key=f"ex_auth_{aid}")
            uploaded = st.file_uploader(ctx.tr("issued_file"), type=["pdf", "jpg", "jpeg", "png"], key=f"ex_file_{aid}")
            submitted = st.form_submit_button(ctx.tr("submit_for_verification"), key=f"ex_submit_{aid}")
        if not submitted:
            return
        if not (number.strip() and issued.strip() and expiry.strip() and authority.strip() and uploaded is not None):
            st.error(ctx.tr("issue_required"))
            return
        outcome = flows.process_supporting_upload(ctx.state, ctx.backend, uploaded.name, uploaded.getvalue(),
                                                  ctx.tr("issued_file"), purpose="EXTERNAL")
        if not outcome.get("upload"):
            st.error(ctx.tr(outcome["error_key"]) if outcome.get("error_key") else error_text(outcome["result"], ctx.lang))
            return
        out = ctx.call("submit_external_document", application_id=aid, upload_id=outcome["upload"]["upload_id"],
                       document_number=number.strip(), issue_date=issued.strip(), expiry_date=expiry.strip(),
                       issuing_authority=authority.strip())
        if ctx.ok(out):
            ctx.state[f"ext_counter_{aid}"] = counter + 1
            flash(ctx.state, "success", ctx.tr("external_submitted"))
            st.rerun()


def _resubmit_form(ctx, app):
    """The citizen tells the reviewer the correction is done (ADDITIONAL_INFO_REQUIRED -> UNDER_REVIEW)."""
    with st.form(f"resubmit_{app['application_id']}"):
        note = st.text_area(ctx.tr("resubmit_note"), max_chars=500, key=f"rs_note_{app['application_id']}")
        if st.form_submit_button(ctx.tr("resubmit"), key=f"rs_submit_{app['application_id']}"):
            out = ctx.call("update_application_status", application_id=app["application_id"],
                           new_status="UNDER_REVIEW", note=note.strip() or None)
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("resubmitted"))
                st.rerun()


AWAITING_PAYMENT = ("PENDING", "FAILED", "DUE")
TEST_OUTCOMES = ("TEST_APPROVED", "TEST_DECLINED", "TEST_INSUFFICIENT_FUNDS", "TEST_GATEWAY_ERROR")


def _checkout(ctx, app, fee):
    """Simulated test checkout. No card details are asked for or stored: the citizen picks a test outcome."""
    aid = app["application_id"]
    st.warning(ctx.tr("sim_gateway_notice"))
    st.info(ctx.tr("payment_due_notice", amount=_fee_text(ctx, fee)))
    if app.get("payment_status") == "FAILED":
        st.error(ctx.tr("last_payment_failed"))
    outcome = st.radio(ctx.tr("test_outcome"), TEST_OUTCOMES, format_func=lambda o: ctx.tr("outcome_" + o),
                       key=f"pay_outcome_{aid}")
    if st.button(ctx.tr("pay_test"), key=f"pay_submit_{aid}", type="primary"):
        started = ctx.call("start_payment", application_id=aid)  # the amount comes from the approved application
        if not ctx.ok(started):
            return
        result = ctx.call("complete_simulated_payment", payment_id=started["payment_id"], test_outcome=outcome)
        if not ctx.ok(result):
            return
        if result["status"] == "PAID":
            flash(ctx.state, "success", ctx.tr("payment_succeeded", reference=result["transaction_reference"]))
        else:
            flash(ctx.state, "error", ctx.tr("payment_failed", reason=result.get("failure_reason", "")))
        st.rerun()


def receipt_button(ctx, payment_id, key):
    """Download a demonstration receipt (built from the backend's receipt data)."""
    from .receipts import receipt_pdf
    receipt = ctx.call("get_payment_receipt", payment_id=payment_id)
    if "error" in receipt:
        return
    st.download_button(ctx.tr("download_receipt"), receipt_pdf(receipt), mime="application/pdf",
                       file_name=f"govease-demo-receipt-{receipt.get('receipt_number') or payment_id}.pdf", key=key)


def _app_type(app: dict) -> str:
    t = app.get("application_type") or "GENERAL"
    return "NEW_ISSUANCE" if t == "GENERAL" and app.get("process_type") == "NEW_ISSUANCE" else t


def _mask(number) -> str:
    s = str(number or "")
    keep = 4 if len(s) > 6 else 2 if len(s) > 3 else 0
    return "•" * (len(s) - keep) + s[len(s) - keep:]


# Staff agents and administrators use the separate Administration Portal (admin_app.py).
DASHBOARDS = {"citizen": citizen, "onboarding": onboarding}
