"""Administration Portal: staff-assisted application submission.

A staff member finds (or registers) the citizen, checks their identity document or a
representative's authority, records consent, and only then works for the citizen:
document upload with extraction, renewal requests and new document applications.
The backend enforces all of it (assisted session per employee and citizen, expiry,
human staff only); the page only guides the steps.
"""
import streamlit as st

from . import auth as A, flows
from .i18n import error_text
from .views import _days_text, _fee_text, _type_label, flash, md, table

PENDING = "as_pending_upload"


def assisted(ctx, profile):
    st.caption(ctx.tr("assist_intro"))
    out = ctx.call("list_assisted_sessions")
    if not ctx.ok(out):
        return
    sessions = {s["citizen_id"]: s for s in out["sessions"]}
    if ctx.state.get("as_pick") not in (None, "__find__", *sessions):
        ctx.state.pop("as_pick")  # the session ended or expired
    chosen = None
    if sessions:
        options = ["__find__", *sessions]
        chosen = st.selectbox(ctx.tr("assist_active"), options, key="as_pick",
                              format_func=lambda c: ctx.tr("assist_find_other") if c == "__find__"
                              else f"{sessions[c].get('full_name') or c} · {c}")
    if chosen in sessions:
        _workspace(ctx, sessions[chosen])
    else:
        _find_citizen(ctx)


def _open(ctx, citizen_id):
    ctx.state["as_pick"] = citizen_id
    ctx.state.pop(PENDING, None)
    st.rerun()


# ---- 1. find or register, then verify and record consent ---------------------------------------
def _find_citizen(ctx):
    st.subheader(ctx.tr("assist_step_find"))
    cols = st.columns([3, 1])
    query = cols[0].text_input(ctx.tr("assist_search"), help=ctx.tr("assist_search_help"), key="as_query")
    if cols[1].button(ctx.tr("search"), key="as_search") and query.strip():
        found = ctx.call("search_citizens", query=query.strip())
        if ctx.ok(found):
            ctx.state["as_results"] = found["citizens"]
    results = ctx.state.get("as_results")
    if results is not None:
        table(ctx, [{**r, "verified": "✓" if r["identity_verified"] else ""} for r in results],
              ["citizen_id", "full_name", "national_id_masked", "date_of_birth", "email_masked", "verified"])
        if results:
            by_id = {r["citizen_id"]: r for r in results}
            cid = st.selectbox(ctx.tr("citizen"), list(by_id), key="as_found",
                               format_func=lambda c: f"{by_id[c]['full_name']} · {by_id[c]['national_id_masked']}")
            _verify_form(ctx, cid)
    with st.expander(ctx.tr("assist_register")):
        _register_form(ctx)


def _verify_form(ctx, citizen_id):
    st.subheader(ctx.tr("assist_step_verify"))
    method = st.radio(ctx.tr("verification_method"), ("ID_DOCUMENT_CHECKED", "AUTHORIZED_REPRESENTATIVE"),
                      format_func=lambda m: ctx.tr("vm_" + m), key="as_method")
    with st.form(f"as_verify_{citizen_id}"):
        fields = {}
        if method == "ID_DOCUMENT_CHECKED":
            fields["id_number_checked"] = st.text_input(ctx.tr("id_number_checked"), help=ctx.tr("id_number_help"),
                                                        key="as_idnum")
        else:
            fields["representative_name"] = st.text_input(ctx.tr("representative_name"), key="as_rep_name")
            fields["representative_id"] = st.text_input(ctx.tr("representative_id"), key="as_rep_id")
            fields["authority_reference"] = st.text_input(ctx.tr("authority_reference"),
                                                          help=ctx.tr("authority_help"), key="as_rep_ref")
        consent = st.checkbox(ctx.tr("assist_consent"), key="as_consent")
        submitted = st.form_submit_button(ctx.tr("assist_start"), key="as_start")
    if not submitted:
        return
    if not consent:
        st.error(ctx.tr("consent_required"))
        return
    out = ctx.call("start_assisted_session", citizen_id=citizen_id, verification_method=method, consent=True,
                   **{k: val.strip() for k, val in fields.items() if val.strip()})
    if ctx.ok(out):
        flash(ctx.state, "success", ctx.tr("assist_started"))
        _open(ctx, citizen_id)


def _register_form(ctx):
    st.caption(ctx.tr("assist_register_help"))
    with st.form("as_register"):
        cols = st.columns(2)
        name = cols[0].text_input(ctx.tr("full_name"), key="as_rg_name")
        nid = cols[1].text_input(ctx.tr("national_id"), key="as_rg_nid")
        checked = cols[0].text_input(ctx.tr("id_number_checked"), help=ctx.tr("id_number_again"), key="as_rg_check")
        email = cols[1].text_input(ctx.tr("email"), key="as_rg_email")
        dob = cols[0].text_input(ctx.tr("date_of_birth"), help=ctx.tr("date_format_help"), key="as_rg_dob")
        phone = cols[1].text_input(ctx.tr("phone"), help=ctx.tr("phone_help"), key="as_rg_phone")
        language = st.selectbox(ctx.tr("preferred_language"), A.LANGUAGES, format_func=lambda c: ctx.tr(f"lang_{c}"),
                                key="as_rg_lang")
        consent = st.checkbox(ctx.tr("assist_consent"), key="as_rg_consent")
        submitted = st.form_submit_button(ctx.tr("assist_register_submit"), key="as_rg_submit")
    if not submitted:
        return
    if not (name.strip() and nid.strip() and checked.strip() and email.strip()):
        st.error(ctx.tr("err_required"))
        return
    if not consent:
        st.error(ctx.tr("consent_required"))
        return
    if phone and not A.valid_phone(phone):
        st.error(ctx.tr("err_phone"))
        return
    out = ctx.call("register_verified_citizen", full_name=name.strip(), national_id=nid.strip().upper(),
                   id_number_checked=checked.strip().upper(), email=email.strip(), consent=True,
                   date_of_birth=dob.strip() or None, phone=A.normalize_phone(phone) if phone else None,
                   preferred_language=language)
    if ctx.ok(out):
        flash(ctx.state, "success", ctx.tr("assist_registered", citizen_id=out["citizen"]["citizen_id"]))
        _open(ctx, out["citizen"]["citizen_id"])


# ---- 2. work for the citizen -----------------------------------------------------------------
def _workspace(ctx, session):
    cid = session["citizen_id"]
    with st.container(border=True):
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in (
            (ctx.tr("citizen"), f"{session.get('full_name') or ''} · {cid}"),
            (ctx.tr("verification_method"), ctx.tr("vm_" + session["verification_method"])
             + (f" ({session['representative_name']})" if session.get("representative_name") else "")),
            (ctx.tr("assist_expires"), str(session["expires_at"])[11:16] + " UTC"))))
        st.caption(ctx.tr("assist_channel_help"))
        if st.button(ctx.tr("assist_end"), key="as_end"):
            if ctx.ok(ctx.call("end_assisted_session", assistance_id=session["assistance_id"])):
                ctx.state.pop("as_pick", None)
                flash(ctx.state, "info", ctx.tr("assist_ended"))
                st.rerun()
    view = st.radio(ctx.tr("assist_task"), ("as_documents", "as_renew", "as_new"), horizontal=True,
                    format_func=ctx.tr, key="as_view")
    {"as_documents": _documents, "as_renew": _renew, "as_new": _new_application}[view](ctx, cid)


def _submitted(ctx, out):
    channel = ctx.tr("channel_" + out.get("application_channel", "ONLINE"))
    if out.get("ticket_number"):
        channel += f" · {ctx.tr('ticket')} {out['ticket_number']}"
    flash(ctx.state, "success", ctx.tr("assist_submitted", application_id=out["application_id"], channel=channel))
    st.rerun()


def _documents(ctx, cid):
    docs = ctx.call("list_documents", citizen_id=cid)
    if ctx.ok(docs):
        table(ctx, [{**d, "type_label": _type_label(ctx, d.get("document_type")),
                     "status_label": ctx.tr("status_" + d.get("display_status", "VALID"))}
                    for d in docs["documents"]],
              ["type_label", "document_number", "issue_date", "expiry_date", "status_label"])
    pending = ctx.state.get(PENDING)
    if pending:
        _review(ctx, pending)
        return
    counter = ctx.state.get("as_upload_counter", 0)
    uploaded = st.file_uploader(ctx.tr("upload_document"), type=["pdf", "jpg", "jpeg", "png"],
                                key=f"as_upload_{counter}")
    st.caption(ctx.tr("assist_upload_help"))
    if uploaded is None:
        return
    with st.spinner(ctx.tr("reading_document")):
        outcome = flows.process_upload(ctx.state, ctx.backend, None, uploaded.name, uploaded.getvalue(), ctx.lang,
                                       citizen_id=cid, state_key=PENDING)
    ctx.state["as_upload_counter"] = counter + 1
    if outcome.get("error_key"):
        flash(ctx.state, "error", ctx.tr(outcome["error_key"]))
    elif outcome.get("result"):
        flash(ctx.state, "error", error_text(outcome["result"], ctx.lang))
    st.rerun()


def _review(ctx, pending):
    """Extracted values for the staff member to check with the citizen and correct before saving."""
    from .views import _document_types
    uid = pending["upload_id"]
    values = pending.get("extracted") or {}
    st.markdown(f"**{ctx.tr('review_extracted')}**: {md(pending.get('file_name'))}")
    st.caption(ctx.tr("assist_review_help"))
    for warning in pending.get("warnings") or []:
        st.warning(ctx.tr(f"warn_{warning}"))
    codes = [x["code"] for x in _document_types(ctx)]
    detected = values.get("document_type") if values.get("document_type") in codes else "OTHER"
    with st.form(f"as_review_{uid}"):
        dtype = st.selectbox(ctx.tr("document_type"), codes, index=codes.index(detected),
                             format_func=lambda c: _type_label(ctx, c), key=f"as_rv_type_{uid}")
        number = st.text_input(ctx.tr("document_number"), value=values.get("document_number") or "",
                               key=f"as_rv_number_{uid}")
        holder = st.text_input(ctx.tr("holder_name"), value=values.get("holder_name") or "", key=f"as_rv_holder_{uid}")
        issued = st.text_input(ctx.tr("issue_date"), value=values.get("issue_date") or "",
                               help=ctx.tr("date_format_help"), key=f"as_rv_issue_{uid}")
        expiry = st.text_input(ctx.tr("expiry_date"), value=values.get("expiry_date") or "",
                               help=ctx.tr("date_format_help"), key=f"as_rv_expiry_{uid}")
        authority = st.text_input(ctx.tr("issuing_authority"), value=values.get("issuing_authority") or "",
                                  key=f"as_rv_authority_{uid}")
        save = st.form_submit_button(ctx.tr("save_document"), key="as_rv_save")
        discard = st.form_submit_button(ctx.tr("discard"), key="as_rv_discard")
    if discard:
        ctx.call("cancel_upload", upload_id=uid)
        ctx.state.pop(PENDING, None)
        flash(ctx.state, "info", ctx.tr("upload_discarded"))
        st.rerun()
    if save:
        if not number.strip() or not issued.strip() or not expiry.strip():
            st.error(ctx.tr("err_required"))
            return
        out = ctx.call("save_uploaded_document", upload_id=uid, document_type=dtype, document_number=number.strip(),
                       issue_date=issued.strip(), expiry_date=expiry.strip(), holder_name=holder.strip(),
                       issuing_authority=authority.strip())
        if ctx.ok(out):
            ctx.state.pop(PENDING, None)
            flash(ctx.state, "success", ctx.tr("document_saved"))
            st.rerun()


def _renew(ctx, cid):
    plan = ctx.call("get_renewal_plan", citizen_id=cid)
    if not ctx.ok(plan):
        return
    by_id = {e["document_id"]: e for e in plan["documents"]}
    options = [e["document_id"] for e in plan["documents"] if e["eligible"]]
    if not options:
        st.info(ctx.tr("no_eligible_documents"))
        return
    chosen = st.selectbox(ctx.tr("select_document"), options, key=f"as_rn_doc_{cid}",
                          format_func=lambda i: f"{_type_label(ctx, by_id[i]['document_type'])} "
                                                f"{by_id[i]['masked_number']} — {_days_text(ctx, by_id[i]['days_remaining'])}")
    prep = ctx.call("prepare_renewal", document_id=chosen)
    if not ctx.ok(prep):
        return
    if prep["open_application"]:
        st.warning(ctx.tr("renewal_already_open", application_id=prep["open_application"]["application_id"]))
        return
    service = prep["service"]
    if prep["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))
    attachments = ctx.state.setdefault(f"as_rn_att_{chosen}", {})
    missing = []
    with st.container(border=True):
        title = service.get("name_ar") if ctx.lang == "ar" and service.get("name_ar") else service.get("service_name")
        st.markdown(f"**{md(title or service['service_id'])}** · {md(_fee_text(ctx, service))}")
        for item in prep["supporting_documents"]:
            idx = str(item["index"])
            if item["satisfied_by"]:
                st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('on_file', label=item['satisfied_by']['label']))}")
            elif idx in attachments:
                st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('uploaded_file', name=attachments[idx]['file_name']))}")
            else:
                missing.append(item["requirement"])
                st.markdown(f"❌ {md(item['requirement'])} — {md(ctx.tr('missing'))}")
                uploaded = st.file_uploader(ctx.tr("upload_supporting", requirement=item["requirement"]),
                                            type=["pdf", "jpg", "jpeg", "png"], key=f"as_rn_sup_{chosen}_{idx}")
                if uploaded is not None:
                    outcome = flows.process_supporting_upload(ctx.state, ctx.backend, uploaded.name, uploaded.getvalue(),
                                                              item["requirement"], citizen_id=cid)
                    if outcome.get("upload"):
                        attachments[idx] = outcome["upload"]
                    else:
                        flash(ctx.state, "error", ctx.tr(outcome["error_key"]) if outcome.get("error_key")
                              else error_text(outcome["result"], ctx.lang))
                    st.rerun()
    phone = st.text_input(ctx.tr("contact_phone"), value=prep["form"]["editable"].get("contact_phone") or "",
                          key=f"as_rn_phone_{chosen}")
    notes = st.text_area(ctx.tr("notes"), max_chars=500, key=f"as_rn_notes_{chosen}")
    confirmed = st.checkbox(ctx.tr("assist_citizen_confirmed"), key=f"as_rn_confirm_{chosen}")
    if missing:
        st.caption(ctx.tr("upload_missing_first"))
    if st.button(ctx.tr("submit_request"), key="as_rn_submit", type="primary", disabled=not confirmed or bool(missing)):
        if phone and not A.valid_phone(phone):
            st.error(ctx.tr("err_phone"))
            return
        out = ctx.call("submit_application", service_type=service["service_id"], citizen_id=cid, document_id=chosen,
                       application_type="RENEWAL", confirmed=True,
                       form_data={k: val for k, val in {"contact_phone": A.normalize_phone(phone) if phone else "",
                                                        "notes": notes.strip()}.items() if val},
                       attachments=[{"requirement_index": int(k), "upload_id": a["upload_id"]}
                                    for k, a in attachments.items()])
        if ctx.ok(out):
            ctx.state.pop(f"as_rn_att_{chosen}", None)
            _submitted(ctx, {**out, **_channel_of(ctx, out["application_id"])})


def _channel_of(ctx, application_id) -> dict:
    app = ctx.call("check_status", application_id=application_id)
    return {k: app.get(k) for k in ("application_channel", "ticket_number")} if "error" not in app else {}


def _new_application(ctx, cid):
    catalog = ctx.call("list_service_catalog")
    if not ctx.ok(catalog):
        return
    services = [s for s in catalog["services"] if s.get("service_type") != "RENEWAL"]
    if not services:
        st.info(ctx.tr("no_records"))
        return
    name = "name_ar" if ctx.lang == "ar" else "name"
    by_id = {s["service_id"]: s for s in services}
    sid = st.selectbox(ctx.tr("requested_service"), list(by_id), key=f"as_nw_service_{cid}",
                       format_func=lambda i: by_id[i].get(name) or by_id[i].get("name") or i)
    svc = by_id[sid]
    if svc.get("staff_only_submission"):
        _issuance_form(ctx, cid, sid)
        return
    with st.container(border=True):
        if svc.get("demonstration"):
            st.warning(ctx.tr("demo_notice"))
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in (
            (ctx.tr("renewal_fee"), _fee_text(ctx, svc)),
            (ctx.tr("department"), svc.get("department") or ctx.tr("not_configured")))))
        if svc.get("required_documents"):
            st.markdown(f"**{ctx.tr('supporting_documents')}**\n" +
                        "\n".join(f"- {md(d)}" for d in svc["required_documents"]))
    with st.form(f"as_nw_{cid}_{sid}"):
        phone = st.text_input(ctx.tr("contact_phone"), help=ctx.tr("phone_help"), key=f"as_nw_phone_{sid}")
        notes = st.text_area(ctx.tr("notes"), max_chars=500, key=f"as_nw_notes_{sid}")
        confirmed = st.checkbox(ctx.tr("assist_citizen_confirmed"), key=f"as_nw_confirm_{sid}")
        submitted = st.form_submit_button(ctx.tr("submit"), key=f"as_nw_submit_{sid}")
    if not submitted:
        return
    if not confirmed:
        st.error(ctx.tr("confirm_first"))
        return
    if phone and not A.valid_phone(phone):
        st.error(ctx.tr("err_phone"))
        return
    out = ctx.call("submit_application", service_type=sid, citizen_id=cid, confirmed=True,
                   form_data={k: val for k, val in {"contact_phone": A.normalize_phone(phone) if phone else "",
                                                    "notes": notes.strip()}.items() if val})
    if ctx.ok(out):
        _submitted(ctx, out)


VERIFIED_FIELDS = (("full_name", "full_name"), ("national_id", "national_id"), ("date_of_birth", "date_of_birth"),
                   ("email", "email"))


def _issuance_form(ctx, cid, sid):
    """New civil ID or passport: verified citizen details, requirements, supporting documents and fee."""
    prep = ctx.call("prepare_issuance", citizen_id=cid, service_type=sid)
    if not ctx.ok(prep):
        return
    svc, citizen = prep["service"], prep["citizen"]
    if prep["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))
    if not prep["authorized"]:
        st.error(prep["authorization_note"])
    if not prep["eligibility"]["eligible"]:
        st.warning(ctx.tr("issuance_holds_valid"))
    with st.container(border=True):
        st.markdown(f"**{ctx.tr('issuance_citizen')}**")
        st.caption(ctx.tr("issuance_verified_help"))
        cols = st.columns(2)
        for i, (field, label) in enumerate(VERIFIED_FIELDS):
            cols[i % 2].text_input(ctx.tr(label), value=str(citizen.get(field) or ""), disabled=True,
                                   key=f"as_is_{'name' if field == 'full_name' else field}_{cid}")
        st.markdown(f"{md(ctx.tr('verification_method'))}: "
                    f"{md(ctx.tr('vm_' + citizen['verification_method']) if citizen.get('verification_method') else '-')}"
                    + (f" · {md(ctx.tr('identity_verified_record'))}" if citizen.get("identity_verified") else ""))
    with st.container(border=True):
        title = svc.get("name_ar") if ctx.lang == "ar" and svc.get("name_ar") else svc.get("service_name")
        st.markdown(f"**{md(title or sid)}**")
        if svc.get("description"):
            st.caption(svc["description"])
        processing = ctx.tr("processing_days", days=svc["processing_days"]) if svc.get("processing_days") \
            else ctx.tr("not_configured")
        st.markdown("  \n".join(f"{md(k)}: {md(val)}" for k, val in (
            (ctx.tr("renewal_fee"), _fee_text(ctx, svc)), (ctx.tr("processing_time"), processing),
            (ctx.tr("department"), svc.get("department") or ctx.tr("not_configured")))))
        if svc.get("requirements"):
            st.markdown(f"**{ctx.tr('eligibility_notes')}**\n" + "\n".join(f"- {md(r)}" for r in svc["requirements"]))
    st.markdown(f"**{ctx.tr('supporting_documents')}**")
    attachments = ctx.state.setdefault(f"as_is_att_{cid}_{sid}", {})
    missing = []
    for item in prep["supporting_documents"]:
        idx = str(item["index"])
        if item["satisfied_by"]:
            st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('on_file', label=item['satisfied_by']['label']))}")
        elif idx in attachments:
            st.markdown(f"✅ {md(item['requirement'])} — {md(ctx.tr('uploaded_file', name=attachments[idx]['file_name']))}")
        else:
            missing.append(item["requirement"])
            st.markdown(f"❌ {md(item['requirement'])} — {md(ctx.tr('missing'))}")
            uploaded = st.file_uploader(ctx.tr("upload_supporting", requirement=item["requirement"]),
                                        type=["pdf", "jpg", "jpeg", "png"], key=f"as_is_sup_{sid}_{idx}")
            if uploaded is not None:
                outcome = flows.process_supporting_upload(ctx.state, ctx.backend, uploaded.name, uploaded.getvalue(),
                                                          item["requirement"], citizen_id=cid)
                if outcome.get("upload"):
                    attachments[idx] = outcome["upload"]
                else:
                    flash(ctx.state, "error", ctx.tr(outcome["error_key"]) if outcome.get("error_key")
                          else error_text(outcome["result"], ctx.lang))
                st.rerun()
    phone = st.text_input(ctx.tr("contact_phone"), help=ctx.tr("phone_help"), key=f"as_is_phone_{sid}")
    notes = st.text_area(ctx.tr("notes"), max_chars=500, key=f"as_is_notes_{sid}")
    confirmed = st.checkbox(ctx.tr("assist_citizen_confirmed"), key=f"as_is_confirm_{sid}")
    if missing:
        st.caption(ctx.tr("upload_missing_first"))
    ready = confirmed and not missing and prep["can_submit"]
    if st.button(ctx.tr("submit_issuance"), key="as_is_submit", type="primary", disabled=not ready):
        if phone and not A.valid_phone(phone):
            st.error(ctx.tr("err_phone"))
            return
        out = ctx.call("submit_application", service_type=sid, citizen_id=cid, confirmed=True,
                       application_type="NEW_ISSUANCE",
                       form_data={k: val for k, val in {"contact_phone": A.normalize_phone(phone) if phone else "",
                                                        "notes": notes.strip()}.items() if val},
                       attachments=[{"requirement_index": int(k), "upload_id": a["upload_id"]}
                                    for k, a in attachments.items()])
        if ctx.ok(out):
            ctx.state.pop(f"as_is_att_{cid}_{sid}", None)
            _submitted(ctx, out)
