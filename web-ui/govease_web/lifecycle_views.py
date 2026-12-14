"""Administration Portal: citizen lifecycle (ADMIN only).

Suspension and reactivation need a reason and confirmation. A DECEASED status and its correction are
requested by one administrator with lifecycle authority and applied only after a second one reviews
them. The backend enforces every rule; this page shows what will change before anyone confirms.
"""
from datetime import date

import streamlit as st

from .views import _type_label, flash, md, table


def lifecycle(ctx, profile):
    st.caption(ctx.tr("lc_intro"))
    _pending(ctx)
    st.divider()
    _citizen(ctx)
    st.divider()
    _authority(ctx)


def _done(ctx, key="done", **values):
    flash(ctx.state, "success", ctx.tr(key, **values))
    st.rerun()


# ---- second review -----------------------------------------------------------------------------
def _pending(ctx):
    st.subheader(ctx.tr("lc_pending"))
    out = ctx.call("list_lifecycle_cases")
    if not ctx.ok(out):
        return
    cases = out["cases"]
    table(ctx, [{**c, "type_label": ctx.tr("lc_type_" + c["case_type"])} for c in cases],
          ["case_id", "type_label", "citizen_id", "full_name", "date_of_death", "evidence_reference", "reason",
           "requested_by", "requested_at"])
    if not cases:
        return
    by_id = {c["case_id"]: c for c in cases}
    case_id = st.selectbox(ctx.tr("lc_case"), list(by_id), key="lc_case_pick",
                           format_func=lambda i: f"{ctx.tr('lc_type_' + by_id[i]['case_type'])} \u00b7 "
                                                 f"{by_id[i].get('full_name') or by_id[i]['citizen_id']}")
    case = by_id[case_id]
    if case["requested_by"] == ctx.state.get("actor_id"):
        st.info(ctx.tr("lc_own_request"))
    preview = case.get("preview") or {}
    if preview:
        _preview(ctx, preview)
    with st.form(f"lc_review_{case_id}"):
        decision = st.radio(ctx.tr("lc_decision"), ("APPROVE", "REJECT"), horizontal=True,
                            format_func=lambda d: ctx.tr("lc_" + d), key="lc_decision")
        note = st.text_area(ctx.tr("lc_review_note"), max_chars=500, key="lc_note")
        confirm = st.checkbox(ctx.tr("lc_confirm_review"), key="lc_review_confirm")
        submitted = st.form_submit_button(ctx.tr("lc_submit_review"), key="lc_review_submit")
    if submitted:
        out = ctx.call("review_lifecycle_case", case_id=case_id, approve=decision == "APPROVE", confirm=confirm,
                       note=note.strip() or None)
        if ctx.ok(out):
            _done(ctx, "lc_reviewed", status=out["status"])


def _preview(ctx, preview):
    rows = [{**d, "type": _type_label(ctx, d["document_type"]), "action": ctx.tr("lc_will_invalidate")}
            for d in preview.get("documents_to_invalidate", [])]
    rows += [{**d, "type": _type_label(ctx, d["document_type"]), "action": ctx.tr("lc_will_keep")}
             for d in preview.get("documents_kept", [])]
    st.markdown(f"**{ctx.tr('lc_effects')}**")
    st.caption(ctx.tr("lc_rule", types=", ".join(_type_label(ctx, t) for t in preview.get("rule_document_types", []))
                      or ctx.tr("lc_rule_none")))
    table(ctx, rows, ["type", "masked_number", "status", "action"])
    held = preview.get("applications_to_hold") or []
    st.caption(ctx.tr("lc_will_hold", count=len(held)) + (": " + ", ".join(a["application_id"] for a in held)
                                                          if held else ""))


# ---- one citizen ---------------------------------------------------------------------------------
def _citizen(ctx):
    st.subheader(ctx.tr("lc_citizen"))
    cid = st.text_input(ctx.tr("citizen_id"), key="lc_cid").strip()
    if not cid:
        return
    data = ctx.call("lifecycle_overview", citizen_id=cid)
    if not ctx.ok(data):
        return
    citizen, authority = data["citizen"], data["you_have_lifecycle_authority"]
    status = citizen.get("status") or "ACTIVE"
    with st.container(border=True):
        st.markdown(f"**{md(citizen.get('full_name'))}** \u00b7 {md(data['national_id_masked'])} \u00b7 "
                    f"{md(ctx.tr('citizen_status_' + status))}"
                    + (f" \u00b7 {md(ctx.tr('lc_date_of_death'))}: {md(citizen['date_of_death'])}"
                       if citizen.get("date_of_death") else ""))
        if citizen.get("demonstration_record"):
            st.caption(ctx.tr("demo_record"))
        table(ctx, [{**c, "type_label": ctx.tr("lc_type_" + c["case_type"]),
                     "status_label": ctx.tr("lc_status_" + c["status"])} for c in data["cases"]],
              ["case_id", "type_label", "status_label", "requested_by", "reviewed_by", "reason", "requested_at"])
    if not authority:
        st.caption(ctx.tr("lc_no_authority"))
    if status == "DECEASED":
        if authority:
            _correction_form(ctx, cid)
            _held(ctx, cid)
        return
    _status_form(ctx, cid, status)
    if authority:
        _deceased_form(ctx, cid, data["preview"])


def _status_form(ctx, cid, status):
    new = "ACTIVE" if status == "SUSPENDED" else "SUSPENDED"
    with st.expander(ctx.tr("lc_reactivate" if new == "ACTIVE" else "lc_suspend")):
        with st.form(f"lc_status_{cid}"):
            reason = st.text_area(ctx.tr("reason"), max_chars=500, key="lc_status_reason")
            confirm = st.checkbox(ctx.tr("lc_confirm_status", status=ctx.tr("citizen_status_" + new)),
                                  key="lc_status_confirm")
            submitted = st.form_submit_button(ctx.tr("lc_reactivate" if new == "ACTIVE" else "lc_suspend"),
                                              key="lc_status_submit")
        if submitted:
            out = ctx.call("set_citizen_status", citizen_id=cid, status=new, reason=reason.strip(), confirm=confirm)
            if ctx.ok(out):
                _done(ctx)


def _deceased_form(ctx, cid, preview):
    with st.expander(ctx.tr("lc_register_deceased")):
        st.warning(ctx.tr("lc_deceased_warning"))
        _preview(ctx, preview)
        with st.form(f"lc_deceased_{cid}"):
            day = st.date_input(ctx.tr("lc_date_of_death"), value=date.today(), key="lc_dod")
            evidence = st.text_input(ctx.tr("lc_evidence"), help=ctx.tr("lc_evidence_help"), key="lc_evidence")
            reason = st.text_area(ctx.tr("reason"), max_chars=500, key="lc_reason")
            confirm = st.checkbox(ctx.tr("lc_confirm_deceased"), key="lc_confirm")
            submitted = st.form_submit_button(ctx.tr("lc_request_review"), key="lc_deceased_submit")
        if submitted:
            out = ctx.call("request_deceased_status", citizen_id=cid, date_of_death=day.isoformat(),
                           evidence_reference=evidence.strip(), reason=reason.strip(), confirm=confirm)
            if ctx.ok(out):
                _done(ctx, "lc_requested")


def _correction_form(ctx, cid):
    with st.expander(ctx.tr("lc_correction")):
        st.caption(ctx.tr("lc_correction_help"))
        with st.form(f"lc_correction_{cid}"):
            evidence = st.text_input(ctx.tr("lc_evidence"), key="lc_fix_evidence")
            reason = st.text_area(ctx.tr("reason"), max_chars=500, key="lc_fix_reason")
            confirm = st.checkbox(ctx.tr("lc_confirm_correction"), key="lc_fix_confirm")
            submitted = st.form_submit_button(ctx.tr("lc_request_review"), key="lc_fix_submit")
        if submitted:
            out = ctx.call("request_status_correction", citizen_id=cid, evidence_reference=evidence.strip(),
                           reason=reason.strip(), confirm=confirm)
            if ctx.ok(out):
                _done(ctx, "lc_requested")


def _held(ctx, cid):
    out = ctx.call("list_request_queue", queue="ON_HOLD")
    if not ctx.ok(out):
        return
    held = [a for a in out["applications"] if a.get("citizen_id") == cid]
    st.markdown(f"**{ctx.tr('lc_held')}**")
    table(ctx, held, ["application_id", "service_name", "application_type", "status", "payment_status"])
    if not held:
        return
    with st.form(f"lc_close_{cid}"):
        aid = st.selectbox(ctx.tr("application"), [a["application_id"] for a in held], key="lc_close_app")
        reason = st.text_area(ctx.tr("reason"), max_chars=500, key="lc_close_reason")
        confirm = st.checkbox(ctx.tr("lc_confirm_close"), key="lc_close_confirm")
        submitted = st.form_submit_button(ctx.tr("lc_close"), key="lc_close_submit")
    if submitted:
        if ctx.ok(ctx.call("close_held_application", application_id=aid, reason=reason.strip(), confirm=confirm)):
            _done(ctx)


# ---- lifecycle authority ----------------------------------------------------------------------------
def _authority(ctx):
    st.subheader(ctx.tr("lc_authority"))
    st.caption(ctx.tr("lc_authority_help"))
    out = ctx.call("list_staff")
    if not ctx.ok(out):
        return
    admins = [u for u in out["staff"] if u.get("role") == "ADMIN"]
    table(ctx, [{**u, "authority": "\u2713" if u.get("lifecycle_authority") else ""} for u in admins],
          ["staff_id", "full_name", "email", "authority"])
    others = [u for u in admins if u["user_id"] != ctx.state.get("actor_id")]
    if not others:
        return
    with st.form("lc_authority_form"):
        uid = st.selectbox(ctx.tr("lc_admin"), [u["user_id"] for u in others], key="lc_auth_user",
                           format_func=lambda i: next(u.get("full_name") or u["email"] for u in others
                                                      if u["user_id"] == i))
        grant = st.radio(ctx.tr("lc_authority"), ("GRANT", "REVOKE"), horizontal=True,
                         format_func=lambda g: ctx.tr("lc_" + g), key="lc_auth_grant")
        reason = st.text_input(ctx.tr("reason"), key="lc_auth_reason")
        submitted = st.form_submit_button(ctx.tr("save"), key="lc_auth_submit")
    if submitted:
        if ctx.ok(ctx.call("set_lifecycle_authority", user_id=uid, granted=grant == "GRANT", reason=reason.strip())):
            _done(ctx)
