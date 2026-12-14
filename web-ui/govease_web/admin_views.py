"""Renewal Administration Portal pages for ADMIN and STAFF_AGENT users.

STAFF_AGENT is a human renewal-centre employee, not the GovEase AI agent. The
backend enforces every rule (roles, department scope, assignment); hiding pages
and buttons here is only for convenience.
"""
import csv
import io

import streamlit as st

from . import auth as A, flows
from .i18n import error_text
from .assisted_views import assisted
from .lifecycle_views import lifecycle
from .views import file_link
from .views import APP_STATUSES, STAFF_NEXT, _money, _type_label, flash, md, table

ADMIN_SECTIONS = ("adm_dashboard", "adm_assistant", "adm_citizens", "adm_assisted", "adm_renewals", "adm_new_requests", "adm_staff",
                  "adm_tasks", "adm_payments", "adm_services", "adm_walkins", "adm_lifecycle", "adm_notifications",
                  "adm_reports", "adm_settings")
STAFF_SECTIONS = ("adm_dashboard", "adm_assistant", "adm_citizens", "adm_assisted", "adm_renewals", "adm_new_requests", "adm_tasks",
                  "adm_payments", "adm_services", "adm_walkins", "adm_notifications")
ADMIN_ONLY = set(ADMIN_SECTIONS) - set(STAFF_SECTIONS)
PAYMENT_STATUSES = ("PENDING", "PAID", "FAILED", "REFUNDED")
APP_TYPES = ("RENEWAL", "NEW_ISSUANCE", "GENERAL")


def sections_for(role: str) -> tuple:
    return ADMIN_SECTIONS if role == "ADMIN" else STAFF_SECTIONS


def render(ctx, profile: dict) -> None:
    role = profile.get("role")
    sections = sections_for(role)
    if ctx.state.get("admin_section_next") in sections:
        ctx.state["admin_section"] = ctx.state.pop("admin_section_next")
    section = st.sidebar.radio(ctx.tr("admin_menu"), sections, format_func=ctx.tr, key="admin_section")
    st.header(ctx.tr(section))
    PAGES[section](ctx, profile)


def _lines(text) -> list:
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def _csv(rows: list) -> bytes:
    if not rows:
        return b""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")  # BOM so spreadsheet apps read Arabic correctly


def _staff_options(ctx):
    result = ctx.call("list_staff", status="ACTIVE")
    return result.get("staff", []) if "error" not in result else []


def _departments(ctx) -> list:
    result = ctx.call("list_departments")
    return result.get("departments", []) if "error" not in result else []


# ---- Dashboard ----------------------------------------------------------------------------------
def dashboard(ctx, profile):
    if profile.get("role") == "ADMIN":
        return analytics_dashboard(ctx, profile)
    data = ctx.call("admin_dashboard")
    if not ctx.ok(data):
        return
    if data["scope"] != "ALL":
        st.caption(ctx.tr("staff_scope", department=data.get("department") or ctx.tr("not_configured")))
    row = st.columns(4)
    row[0].metric(ctx.tr("m_open_renewals"), data["open_renewal_requests"])
    row[1].metric(ctx.tr("m_open_new"), data["open_new_document_requests"])
    row[2].metric(ctx.tr("m_unassigned"), data["unassigned_open_requests"])
    row[3].metric(ctx.tr("m_open_tasks"), data["open_tasks"])
    row = st.columns(4)
    row[0].metric(ctx.tr("m_payments_due"), data["payments_due"])
    row[1].metric(ctx.tr("m_walkins", branch=data["branch"]), data["walkins_waiting"])
    row[2].metric(ctx.tr("m_expiring_30"), data["documents_expiring_30_days"])
    if "staff" in data:
        row[3].metric(ctx.tr("m_staff_active"), data["staff"]["active"])
        row = st.columns(4)
        row[0].metric(ctx.tr("m_staff_inactive"), data["staff"]["inactive"])
        row[1].metric(ctx.tr("m_over_capacity"), data["staff"]["over_capacity"])
        row[2].metric(ctx.tr("m_payments_pending"), data["payments_pending_confirmation"])
        overview = ctx.call("payment_overview")
        if "error" not in overview:
            row = st.columns(3)
            row[0].metric(ctx.tr("pv_received"), _totals_text(ctx, overview["received_totals"]))
            row[1].metric(ctx.tr("pv_outstanding"), _totals_text(ctx, overview["outstanding_totals"]))
            row[2].metric(ctx.tr("pv_expected"), _totals_text(ctx, overview["expected_totals"]))
    st.subheader(ctx.tr("applications_by_status"))
    table(ctx, [{"status": ctx.tr("app_status_" + s), **{ctx.tr("app_type_" + t): c.get(t, 0) for t in APP_TYPES}}
                for s, c in data["applications_by_status"].items()],
          ["status", *(ctx.tr("app_type_" + t) for t in APP_TYPES)])


# ---- Analytics dashboard (ADMIN) ----------------------------------------------------------------
KPI_ROWS = (
    ("an_people_docs", ("citizens_total", "active_staff_agents", "documents_total", "documents_expired",
                        "documents_expiring_soon")),
    ("an_requests", ("new_renewal_requests", "new_issuance_requests", "new_other_requests", "unassigned_tasks",
                     "assigned_tasks")),
    ("an_outcomes", ("approved_applications", "rejected_applications", "completed_applications")),
)


def _queue_for(app: dict) -> str:
    status = app.get("status")
    if status in OPEN_STATUSES and not app.get("assignee"):
        return "UNASSIGNED"
    if status == "APPROVED":
        return {"PAID": "PAID"}.get(app.get("payment_status"),
                                    "AWAITING_PAYMENT" if app.get("payment_status") in ("PENDING", "FAILED", "DUE")
                                    else "APPROVED")
    return {"SUBMITTED": "ASSIGNED", "UNDER_REVIEW": "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED": "CORRECTION_REQUIRED",
            "REJECTED": "REJECTED", "COMPLETED": "COMPLETED", "ISSUED": "COMPLETED"}.get(status, "UNASSIGNED")


def _analytics_filters(ctx) -> dict:
    from datetime import date, timedelta
    from .views import _document_types
    with st.expander(ctx.tr("an_filters"), expanded=True):
        cols = st.columns(3)
        all_dates = cols[0].checkbox(ctx.tr("an_all_dates"), value=False, key="an_all_dates")
        dates = cols[0].date_input(ctx.tr("an_date_range"), value=(date.today() - timedelta(days=365), date.today()),
                                   key="an_dates", disabled=all_dates)
        department = cols[1].selectbox(ctx.tr("department"), ["", *_departments(ctx)],
                                       format_func=lambda d: d or ctx.tr("all_departments"), key="an_dept")
        codes = [t["code"] for t in _document_types(ctx)]
        document_type = cols[2].selectbox(ctx.tr("document_type"), ["", *codes],
                                          format_func=lambda c: _type_label(ctx, c) if c else ctx.tr("an_all"),
                                          key="an_doc_type")
        cols = st.columns(3)
        app_type = cols[0].selectbox(ctx.tr("application_type"), ["", *APP_TYPES],
                                     format_func=lambda t: ctx.tr("app_type_" + t) if t else ctx.tr("an_all"),
                                     key="an_app_type")
        status = cols[1].selectbox(ctx.tr("status"), ["", *APP_STATUSES, "COMPLETED"],
                                   format_func=lambda x: ctx.tr("app_status_" + x) if x else ctx.tr("an_all"),
                                   key="an_status")
    filters = {"department": department or None, "document_type": document_type or None,
               "application_type": app_type or None, "status": status or None}
    if not all_dates and isinstance(dates, (tuple, list)) and len(dates) == 2:
        filters.update(date_from=dates[0].isoformat(), date_to=dates[1].isoformat())
    return filters


def _money_rows(ctx, rows) -> str:
    return " + ".join(_money(ctx, r["total"], r["currency"]) for r in rows) or "0"


def analytics_dashboard(ctx, profile):
    import pandas as pd
    filters = _analytics_filters(ctx)
    data = ctx.call("dashboard_analytics", **filters)
    if not ctx.ok(data):
        return
    st.caption(ctx.tr("an_generated", at=data["generated_at"][:16].replace("T", " ")))
    kpis = data["kpis"]
    for title, keys in KPI_ROWS:
        st.markdown(f"**{ctx.tr(title)}**")
        cols = st.columns(len(keys))
        for col, k in zip(cols, keys):
            col.metric(ctx.tr("kpi_" + k), kpis[k])
    st.caption(ctx.tr("an_citizens_in_range", count=kpis["citizens_registered_in_range"]))

    # Actual money received is shown apart from amounts that have not been received.
    revenue = data["revenue"]
    if data["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))
    left, right = st.columns(2)
    with left.container(border=True):
        st.markdown(f"**{ctx.tr('an_actual')}**")
        st.metric(ctx.tr("kpi_payments_received"), _money_rows(ctx, revenue["received"]))
        st.caption(ctx.tr("an_actual_help", count=sum(r["count"] for r in revenue["received"]),
                          refunds=_money_rows(ctx, revenue["refunded"])))
    with right.container(border=True):
        st.markdown(f"**{ctx.tr('an_not_received')}**")
        cols = st.columns(2)
        cols[0].metric(ctx.tr("kpi_outstanding"), _money_rows(ctx, revenue["outstanding_approved"]))
        cols[1].metric(ctx.tr("kpi_expected"), _money_rows(ctx, revenue["expected_pending"]))
        st.caption(ctx.tr("an_not_revenue"))

    charts = data["charts"]
    exports = {"kpis": [{"kpi": k, "value": val} for k, val in kpis.items()] +
               [{"kpi": f"{name}_{r['currency']}", "value": r["total"]} for name in
                ("received", "refunded", "outstanding_approved", "expected_pending") for r in revenue[name]]}

    def chart(title, rows, index, columns, kind="bar", export=None):
        st.subheader(ctx.tr(title))
        exports[export or title] = rows
        if not rows:
            st.info(ctx.tr("no_records"))
            return
        frame = pd.DataFrame(rows).set_index(index)
        frame = frame[[c for c in columns if c in frame.columns]].fillna(0)
        frame = frame.rename(columns=lambda c: ctx.tr("an_col_" + c) if ("an_col_" + c) in _known() else c)
        (st.line_chart if kind == "line" else st.bar_chart)(frame)

    left, right = st.columns(2)
    with left:
        chart("an_monthly_apps", charts["monthly_applications"], "month", list(APP_TYPES))
    with right:
        currencies = sorted({k for row in charts["monthly_payments_received"] for k in row if k != "month"})
        chart("an_monthly_payments", charts["monthly_payments_received"], "month", currencies)
    left, right = st.columns(2)
    with left:
        chart("an_status_dist", [{"status": ctx.tr("app_status_" + r["status"]), "count": r["count"]}
                                 for r in charts["status_distribution"]], "status", ["count"])
    with right:
        chart("an_doc_types", [{**r, "document_type": _type_label(ctx, r["document_type"])}
                               for r in charts["document_types"]], "document_type",
              ["total", "EXPIRING_SOON", "EXPIRED"])
    chart("an_workload", charts["staff_workload"], "name", ["open_tasks", "in_progress_tasks", "workload_capacity"])

    st.subheader(ctx.tr("an_recent"))
    recent = data["recent_applications"]
    exports["an_recent"] = recent
    names = _staff_names(ctx, profile)
    table(ctx, [{**a, "status_label": ctx.tr("app_status_" + (a.get("status") or "SUBMITTED")),
                 "type_label": ctx.tr("app_type_" + _app_type(a)),
                 "assignee_name": names.get(a.get("assignee"), a.get("assignee") or ctx.tr("unassigned")),
                 "fee_text": _money(ctx, a.get("fee"), a.get("currency"))} for a in recent],
          ["application_id", "type_label", "service_name", "department", "status_label", "assignee_name",
           "fee_text", "submitted_date"])
    if recent:
        cols = st.columns([3, 1])
        chosen = cols[0].selectbox(ctx.tr("application"), [a["application_id"] for a in recent], key="an_recent_pick")
        if cols[1].button(ctx.tr("an_open_request"), key="an_open"):
            app = next(a for a in recent if a["application_id"] == chosen)
            app_type = _app_type(app)
            ctx.state["rq_jump"] = {"app_type": app_type, "queue": _queue_for(app), "application_id": chosen}
            ctx.state["admin_section_next"] = "adm_renewals" if app_type == "RENEWAL" else "adm_new_requests"
            if app_type != "RENEWAL":
                ctx.state["rq_new_kind"] = app_type
            st.rerun()

    st.subheader(ctx.tr("an_exports"))
    cols = st.columns(4)
    for i, (name, rows) in enumerate(exports.items()):
        if rows:
            cols[i % 4].download_button(f"{ctx.tr('download_csv')}: {ctx.tr(name) if name in _known() else name}",
                                        _csv(rows), file_name=f"govease-dashboard-{name}.csv", mime="text/csv",
                                        key=f"an_csv_{name}")


def _known():
    from .i18n import STRINGS
    return STRINGS


# ---- Citizens -----------------------------------------------------------------------------------
def citizens(ctx, profile):
    if profile.get("role") != "ADMIN":
        st.caption(ctx.tr("citizens_scope"))
    status = st.selectbox(ctx.tr("status"), ("ACTIVE", "SUSPENDED", "DECEASED"),
                          format_func=lambda s: ctx.tr("citizen_status_" + s), key="adm_cit_status") \
        if profile.get("role") == "ADMIN" else None
    result = ctx.call("list_citizens", limit=100, status=status)
    if not ctx.ok(result):
        return
    rows = result["citizens"]
    table(ctx, rows, ["citizen_id", "full_name", "national_id", "email", "phone"])
    with st.form("adm_find_citizen"):
        national_id = st.text_input(ctx.tr("find_citizen"), key="adm_find_id")
        found_submit = st.form_submit_button(ctx.tr("search"), key="adm_find_submit")
    selected = None
    if found_submit and national_id.strip():
        found = ctx.call("find_citizen_by_national_id", national_id=national_id.strip())
        if ctx.ok(found):
            selected = found["citizen_id"]
    elif rows:
        selected = st.selectbox(ctx.tr("citizen"), [c["citizen_id"] for c in rows],
                                format_func=lambda i: next(f"{c.get('full_name')} ({i})" for c in rows
                                                           if c["citizen_id"] == i), key="adm_citizen_pick")
    if selected:
        _citizen_detail(ctx, selected)


def _citizen_detail(ctx, citizen_id):
    citizen = ctx.call("get_citizen", citizen_id=citizen_id)
    if not ctx.ok(citizen):
        return
    with st.container(border=True):
        if citizen.get("status", "ACTIVE") != "ACTIVE":
            st.warning(ctx.tr("citizen_status_" + citizen["status"]) +
                       (f" · {citizen['date_of_death']}" if citizen.get("date_of_death") else ""))
        st.markdown(f"**{md(citizen.get('full_name'))}** · {md(citizen.get('national_id'))}  \n"
                    f"{md(citizen.get('email'))} · {md(citizen.get('phone'))}")
        docs = ctx.call("list_documents", citizen_id=citizen_id)
        if ctx.ok(docs):
            st.markdown(f"**{ctx.tr('tab_documents')}**")
            table(ctx, [{**d, "type": _type_label(ctx, d.get("document_type")),
                         "status_label": ctx.tr("status_" + d.get("display_status", "VALID"))}
                        for d in docs["documents"]],
                  ["document_id", "type", "document_number", "expiry_date", "status_label"])
        apps = ctx.call("list_applications", citizen_id=citizen_id)
        if ctx.ok(apps):
            st.markdown(f"**{ctx.tr('tab_applications')}**")
            table(ctx, apps["applications"], ["application_id", "service_id", "application_type", "status",
                                              "payment_status", "assignee"])


# ---- Renewal Requests / New Document Requests ---------------------------------------------------
def renewal_requests(ctx, profile):
    _requests(ctx, profile, "RENEWAL")


def new_document_requests(ctx, profile):
    """New issuance requests (civil ID, passport and other NEW_ISSUANCE processes) and other requests."""
    kind = st.radio(ctx.tr("application_type"), ("NEW_ISSUANCE", "GENERAL"), horizontal=True,
                    format_func=lambda t: ctx.tr("app_type_" + t), key="rq_new_kind")
    _requests(ctx, profile, kind)


def _app_type(a: dict) -> str:
    t = a.get("application_type") or "GENERAL"
    return "NEW_ISSUANCE" if t == "GENERAL" and a.get("process_type") == "NEW_ISSUANCE" else t


QUEUE_ORDER = ("UNASSIGNED", "ASSIGNED", "UNDER_REVIEW", "CORRECTION_REQUIRED", "APPROVED", "AWAITING_PAYMENT",
               "PAID", "EXTERNAL_VERIFICATION", "ON_HOLD", "REJECTED", "COMPLETED")
OPEN_STATUSES = ("SUBMITTED", "UNDER_REVIEW", "ADDITIONAL_INFO_REQUIRED", "APPROVED")


def _requests(ctx, profile, app_type):
    is_admin = profile.get("role") == "ADMIN"
    jump = ctx.state.get("rq_jump")
    if jump and jump.get("app_type") == app_type:  # opened from the dashboard's recent applications
        ctx.state.pop("rq_jump")
        ctx.state[f"rq_queue_{app_type}"] = jump["queue"]
        ctx.state[f"rq_dept_{app_type}"] = ""
        ctx.state[f"rq_pick_{app_type}"] = jump["application_id"]
    counts = ctx.call("request_queue_counts", application_type=app_type).get("counts", {})
    queue = st.radio(ctx.tr("queue"), QUEUE_ORDER, horizontal=True, key=f"rq_queue_{app_type}",
                     format_func=lambda q: f"{ctx.tr('queue_' + q)} ({counts.get(q, 0)})")
    department = None
    if is_admin:
        options = ["", *_departments(ctx)]
        department = st.selectbox(ctx.tr("department"), options, format_func=lambda d: d or ctx.tr("all_departments"),
                                  key=f"rq_dept_{app_type}")
        if queue == "UNASSIGNED" and counts.get("UNASSIGNED") and \
                st.button(ctx.tr("auto_assign_all"), key=f"rq_auto_all_{app_type}"):
            out = ctx.call("auto_assign_unassigned", application_type=app_type)
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("auto_assigned_result", assigned=len(out["assigned"]),
                                                   skipped=len(out["skipped"])))
                st.rerun()
    result = ctx.call("list_request_queue", queue=queue, application_type=app_type, department=department or None)
    if not ctx.ok(result):
        return
    apps = result["applications"]
    names = _staff_names(ctx, profile)
    table(ctx, [{**a, "status_label": ctx.tr("app_status_" + a.get("status", "SUBMITTED")),
                 "payment_label": ctx.tr("pay_status_" + a.get("payment_status", "NOT_DUE")),
                 "assignee_name": names.get(a.get("assignee"), a.get("assignee") or ctx.tr("unassigned")),
                 "channel_label": ctx.tr("channel_" + a["application_channel"]) if a.get("application_channel") else ""}
                for a in apps],
          ["application_id", "citizen_id", "service_name", "department", "status_label", "payment_label",
           "assignee_name", "channel_label", "submitted_date"])
    if not apps:
        return
    chosen = st.selectbox(ctx.tr("application"), [a["application_id"] for a in apps], key=f"rq_pick_{app_type}")
    _request_detail(ctx, profile, chosen, names)


def _staff_names(ctx, profile) -> dict:
    names = {ctx.state.get("actor_id"): ctx.tr("you")}
    if profile.get("role") == "ADMIN":
        for u in ctx.call("list_staff").get("staff", []):
            names.setdefault(u["user_id"], f"{u.get('full_name') or u['email']} ({u.get('staff_id', '')})")
    return names


def _request_detail(ctx, profile, application_id, names):
    app = ctx.call("check_status", application_id=application_id)
    if not ctx.ok(app):
        return
    status = app.get("status", "SUBMITTED")
    with st.container(border=True):
        form = app.get("form_data") or {}
        st.markdown("  \n".join(f"{md(k)}: {md(v)}" for k, v in (
            (ctx.tr("application"), app["application_id"]), (ctx.tr("citizen"), app.get("citizen_id")),
            (ctx.tr("full_name"), form.get("full_name")),
            (ctx.tr("document"), f"{_type_label(ctx, form['document_type'])} {form.get('document_number', '')}"
             if form.get("document_type") else None),
            (ctx.tr("application_type"), ctx.tr("app_type_" + _app_type(app))),
            (ctx.tr("service"), app.get("service_name") or app.get("service_id")),
            (ctx.tr("department"), app.get("department") or ctx.tr("not_configured")),
            (ctx.tr("status"), ctx.tr("app_status_" + status)),
            (ctx.tr("payment_status"), ctx.tr("pay_status_" + app.get("payment_status", "NOT_DUE"))),
            (ctx.tr("assignee"), names.get(app.get("assignee"), app.get("assignee") or ctx.tr("unassigned"))),
            (ctx.tr("application_channel"), ctx.tr("channel_" + app["application_channel"])
             + (f" · {ctx.tr('ticket')} {app['ticket_number']}" if app.get("ticket_number") else "")
             if app.get("application_channel") else None),
            (ctx.tr("submitted_by"), (names.get(app.get("submitted_by"), app.get("submitted_by")) +
                                      (f" ({ctx.tr('assisted_label')}: {ctx.tr('vm_' + app['verification_method'])})"
                                       if app.get("assisted") and app.get("verification_method") else ""))
             if app.get("assisted") else None))
            if v))
        decision = app.get("last_decision")
        if decision and decision.get("reason"):
            st.info(ctx.tr("last_decision", status=ctx.tr("app_status_" + decision["status"]), reason=decision["reason"]))
        _attachments(ctx, app)
        st.markdown(f"**{ctx.tr('status_history')}**")
        st.markdown("\n".join(f"- {md(str(h.get('at', ''))[:16].replace('T', ' '))} · "
                              f"{md(ctx.tr('app_status_' + h.get('status', '')))} ({md(names.get(h.get('by'), h.get('by')))})"
                              + (f": {md(h['note'])}" if h.get("note") else "")
                              for h in app.get("status_history") or []) or ctx.tr("no_records"))
    if app.get("admin_hold"):
        st.warning(ctx.tr("on_hold_notice", reason=ctx.tr("hold_" + app["admin_hold"].get("reason", "ON_HOLD"))))
    if app.get("assisted") and app.get("submitted_by") == profile.get("actor_id") and status in OPEN_STATUSES:
        st.warning(ctx.tr("you_submitted_this"))
    _decision_panel(ctx, profile, app)
    if (app.get("external_issuance") or {}).get("status") == "PENDING_VERIFICATION":
        _external_panel(ctx, profile, app)
    if profile.get("role") == "ADMIN" and status in OPEN_STATUSES:
        _assignment_panel(ctx, app)


def _attachments(ctx, app):
    attachments = app.get("attachments") or []
    if not attachments:
        return
    st.markdown(f"**{ctx.tr('supporting_documents')}**")
    reviews = ctx.state.setdefault("ai_reviews", {})
    for i, item in enumerate(attachments):
        key = f"{app['application_id']}_{i}"
        cols = st.columns([3, 1, 1])
        cols[0].markdown(f"{md(item['requirement'])}: {md(item.get('file_name') or item.get('label'))}")
        links = (ctx.state.get("att_links") or {}).get(key)
        if links:
            file_link(cols[1], ctx, ctx.tr("view"), links["view_url"], f"att_view_{key}")
        elif cols[1].button(ctx.tr("get_link"), key=f"att_link_{key}"):
            out = ctx.call("get_attachment_url", application_id=app["application_id"], index=i)
            if ctx.ok(out):
                ctx.state.setdefault("att_links", {})[key] = out
                st.rerun()
        if ctx.agent is not None and \
                cols[2].button(ctx.tr("ai_check"), key=f"att_ai_{key}"):
            out = links or ctx.call("get_attachment_url", application_id=app["application_id"], index=i)
            if ctx.ok(out) and out.get("document_key"):
                try:
                    reviews[key] = ctx.agent.invoke(ctx.tr("ai_check_prompt", requirement=item["requirement"]),
                                                    ctx.state["actor_id"], ctx.state["session_id"],
                                                    document_key=out["document_key"], mode="admin",
                                                    language=ctx.lang, **({"access_token": A.access_token(ctx.state)} if hasattr(ctx.agent, "model_id") else {}))
                except Exception:  # noqa: BLE001
                    reviews[key] = ctx.tr("assistant_error")
        if key in reviews:
            st.info(f"{ctx.tr('ai_advisory')}\n\n{reviews[key]}")


def _decision_panel(ctx, profile, app):
    status = app.get("status", "SUBMITTED")
    aid = app["application_id"]
    can_decide = profile.get("role") == "ADMIN" or app.get("assignee") == ctx.state.get("actor_id")
    st.markdown(f"**{ctx.tr('decisions')}**")
    st.caption(ctx.tr("human_decision_note"))
    if not can_decide:
        st.caption(ctx.tr("only_assignee_decides"))
        return

    def decide(decision, reason="", issued=None):
        args = {"application_id": aid, "decision": decision, "reason": reason.strip() or None}
        if issued:
            args["issued_document"] = issued
        if ctx.ok(ctx.call("decide_application", **args)):
            flash(ctx.state, "success", ctx.tr("decision_saved", status=ctx.tr("decision_" + decision)))
            st.rerun()

    if status == "SUBMITTED":
        if st.button(ctx.tr("decision_START_REVIEW"), key=f"dc_start_{aid}", type="primary"):
            decide("START_REVIEW")
    elif status == "UNDER_REVIEW":
        reason = st.text_area(ctx.tr("decision_reason"), help=ctx.tr("reason_help"), key=f"dc_reason_{aid}")
        cols = st.columns(3)
        if cols[0].button(ctx.tr("decision_APPROVE"), key=f"dc_approve_{aid}", type="primary"):
            decide("APPROVE", reason)
        for col, decision in ((cols[1], "REJECT"), (cols[2], "REQUEST_CORRECTION")):
            if col.button(ctx.tr("decision_" + decision), key=f"dc_{decision.lower()}_{aid}"):
                if len(reason.strip()) < 5:
                    st.error(ctx.tr("reason_required"))
                else:
                    decide(decision, reason)
    elif status == "APPROVED":
        if app.get("payment_status") not in ("PAID", "NOT_DUE"):
            st.caption(ctx.tr("waiting_for_payment"))
        else:
            _issue_form(ctx, app)
    elif status == "ADDITIONAL_INFO_REQUIRED":
        st.caption(ctx.tr("waiting_for_citizen"))
    else:
        st.caption(ctx.tr("no_further_action"))


def _issue_form(ctx, app):
    """Register the newly issued document (file + details). Completes the application in one step."""
    aid = app["application_id"]
    form = app.get("form_data") or {}
    st.markdown(f"**{ctx.tr('register_issued')}**")
    st.caption(ctx.tr("demo_record_notice"))
    counter = ctx.state.get(f"issue_counter_{aid}", 0)
    with st.form(f"issue_form_{aid}_{counter}"):
        document_type = None
        if not app.get("renewal_id"):
            from .views import _document_types
            codes = [t["code"] for t in _document_types(ctx)]
            document_type = st.selectbox(ctx.tr("document_type"), codes, format_func=lambda c: _type_label(ctx, c),
                                         key=f"is_type_{aid}")
        else:
            st.caption(f"{ctx.tr('document_type')}: {_type_label(ctx, form.get('document_type'))}")
        number = st.text_input(ctx.tr("document_number"), key=f"is_num_{aid}")
        cols = st.columns(2)
        issued = cols[0].text_input(ctx.tr("issue_date"), help=ctx.tr("date_format_help"), key=f"is_iss_{aid}")
        expiry = cols[1].text_input(ctx.tr("expiry_date"), help=ctx.tr("date_format_help"), key=f"is_exp_{aid}")
        authority = st.text_input(ctx.tr("issuing_authority"), value=form.get("issuing_authority", ""),
                                  key=f"is_auth_{aid}")
        uploaded = st.file_uploader(ctx.tr("issued_file"), type=["pdf", "jpg", "jpeg", "png"], key=f"is_file_{aid}")
        submitted = st.form_submit_button(ctx.tr("register_and_complete"), key=f"is_submit_{aid}")
    if not submitted:
        return
    if not (number.strip() and issued.strip() and expiry.strip() and authority.strip() and uploaded is not None):
        st.error(ctx.tr("issue_required"))
        return
    outcome = flows.process_supporting_upload(ctx.state, ctx.backend, uploaded.name, uploaded.getvalue(),
                                              ctx.tr("issued_file"), purpose="ISSUED", citizen_id=app["citizen_id"])
    if not outcome.get("upload"):
        st.error(ctx.tr(outcome["error_key"]) if outcome.get("error_key") else error_text(outcome["result"], ctx.lang))
        return
    out = ctx.call("register_issued_document", application_id=aid, upload_id=outcome["upload"]["upload_id"],
                   document_number=number.strip(), issue_date=issued.strip(), expiry_date=expiry.strip(),
                   issuing_authority=authority.strip(), document_type=document_type)
    if ctx.ok(out):
        ctx.state[f"issue_counter_{aid}"] = counter + 1
        flash(ctx.state, "success", ctx.tr("issued_registered", document_id=out["document"]["document_id"]))
        st.rerun()


def _external_panel(ctx, profile, app):
    """The citizen uploaded a document issued elsewhere; staff verify it before it replaces the old one."""
    aid, claim = app["application_id"], app["external_issuance"]
    st.markdown(f"**{ctx.tr('external_verification')}**")
    st.markdown("  \n".join(f"{md(k)}: {md(v)}" for k, v in (
        (ctx.tr("document_number"), claim.get("document_number")), (ctx.tr("issue_date"), claim.get("issue_date")),
        (ctx.tr("expiry_date"), claim.get("expiry_date")),
        (ctx.tr("issuing_authority"), claim.get("issuing_authority")), (ctx.tr("file"), claim.get("file_name")))))
    links = (ctx.state.get("att_links") or {}).get(f"ext_{aid}")
    if links:
        file_link(st, ctx, ctx.tr("view"), links["view_url"], f"ext_view_{aid}")
    elif st.button(ctx.tr("get_link"), key=f"ext_link_{aid}"):
        out = ctx.call("get_upload_url", upload_id=claim["upload_id"])
        if ctx.ok(out):
            ctx.state.setdefault("att_links", {})[f"ext_{aid}"] = out
            st.rerun()
    if not (profile.get("role") == "ADMIN" or app.get("assignee") == ctx.state.get("actor_id")):
        st.caption(ctx.tr("only_assignee_decides"))
        return
    reason = st.text_input(ctx.tr("decision_reason"), key=f"ext_reason_{aid}")
    cols = st.columns(2)
    if cols[0].button(ctx.tr("accept_external"), key=f"ext_accept_{aid}", type="primary"):
        if ctx.ok(ctx.call("verify_external_document", application_id=aid, approve=True, reason=reason.strip() or None)):
            flash(ctx.state, "success", ctx.tr("external_accepted"))
            st.rerun()
    if cols[1].button(ctx.tr("reject_external"), key=f"ext_reject_{aid}"):
        if len(reason.strip()) < 5:
            st.error(ctx.tr("reason_required"))
        elif ctx.ok(ctx.call("verify_external_document", application_id=aid, approve=False, reason=reason.strip())):
            flash(ctx.state, "success", ctx.tr("external_rejected"))
            st.rerun()


def _assignment_panel(ctx, app):
    aid = app["application_id"]
    staff = _staff_options(ctx)
    st.markdown(f"**{ctx.tr('assignment')}**")
    allow_other = st.checkbox(ctx.tr("allow_other_department"), key=f"as_other_{aid}")
    eligible = [u for u in staff if u.get("role") == "STAFF_AGENT" and (
        allow_other or not app.get("department") or
        str(u.get("department") or "").casefold() == str(app["department"]).casefold())]
    eligible = [u for u in eligible if u["user_id"] != app.get("assignee")]
    if not app.get("assignee") and st.button(ctx.tr("auto_assign"), key=f"as_auto_{aid}"):
        out = ctx.call("auto_assign", application_id=aid)
        if ctx.ok(out):
            flash(ctx.state, "success", ctx.tr("done"))
            st.rerun()
    if not eligible:
        st.info(ctx.tr("no_active_staff"))
        return
    with st.form(f"as_form_{aid}"):
        assignee = st.selectbox(
            ctx.tr("assignee"), [u["user_id"] for u in eligible], key=f"as_user_{aid}",
            format_func=lambda i: next(f"{u.get('full_name') or u['email']} · {u.get('department') or '?'} · "
                                       f"{u['open_tasks']}/{u.get('workload_capacity', '?')}"
                                       for u in eligible if u["user_id"] == i))
        priority = st.selectbox(ctx.tr("priority"), ("NORMAL", "HIGH", "URGENT", "LOW"), key=f"as_priority_{aid}")
        reason = st.text_input(ctx.tr("reassign_reason"), key=f"as_reason_{aid}") if app.get("assignee") else ""
        label = ctx.tr("reassign") if app.get("assignee") else ctx.tr("assign_task")
        if st.form_submit_button(label, key=f"as_submit_{aid}"):
            if app.get("assignee") and len(reason.strip()) < 5:
                st.error(ctx.tr("reason_required"))
                return
            out = ctx.call("assign_task", application_id=aid, assignee_id=assignee, priority=priority,
                           reason=reason.strip() or None, allow_other_department=allow_other)
            if ctx.ok(out):
                for warning in out.get("warnings") or []:
                    flash(ctx.state, "warning", ctx.tr("warn_" + warning))
                if not out.get("warnings"):
                    flash(ctx.state, "success", ctx.tr("done"))
                st.rerun()


def _assign_form(ctx, application_id=None, key="assign"):
    """Task Assignments page: assign any open request by ID."""
    staff = [u for u in _staff_options(ctx) if u.get("role") == "STAFF_AGENT"]
    if not staff:
        st.info(ctx.tr("no_active_staff"))
        return
    with st.form(key):
        app_id = st.text_input(ctx.tr("application"), key=f"{key}_app")
        assignee = st.selectbox(
            ctx.tr("assignee"), [u["user_id"] for u in staff], key=f"{key}_user",
            format_func=lambda i: next(f"{u.get('full_name') or u['email']} · {u.get('department') or '?'} · "
                                       f"{u['open_tasks']}/{u.get('workload_capacity', '?')}"
                                       for u in staff if u["user_id"] == i))
        reason = st.text_input(ctx.tr("reassign_reason_optional"), key=f"{key}_reason")
        allow_other = st.checkbox(ctx.tr("allow_other_department"), key=f"{key}_other")
        if st.form_submit_button(ctx.tr("assign_task"), key=f"{key}_submit") and app_id.strip():
            out = ctx.call("assign_task", application_id=app_id.strip(), assignee_id=assignee,
                           reason=reason.strip() or None, allow_other_department=allow_other)
            if ctx.ok(out):
                for warning in out.get("warnings") or []:
                    flash(ctx.state, "warning", ctx.tr("warn_" + warning))
                if not out.get("warnings"):
                    flash(ctx.state, "success", ctx.tr("done"))
                st.rerun()


# ---- Staff Management (ADMIN) -------------------------------------------------------------------
def staff_management(ctx, profile):
    result = ctx.call("list_staff")
    if not ctx.ok(result):
        return
    staff = result["staff"]
    table(ctx, [{**u, "status_label": ctx.tr("account_" + u.get("status", "ACTIVE")),
                 "role_label": ctx.tr("role_" + u.get("role", "STAFF_AGENT")),
                 "workload": f"{u['open_tasks']}/{u.get('workload_capacity', '—')}"} for u in staff],
          ["staff_id", "full_name", "email", "department", "role_label", "status_label", "workload"])
    departments = _departments(ctx)

    st.subheader(ctx.tr("create_staff"))
    with st.form("staff_create", clear_on_submit=True):
        name = st.text_input(ctx.tr("full_name"), key="sc_name")
        email = st.text_input(ctx.tr("email"), key="sc_email")
        department = (st.selectbox(ctx.tr("department"), departments, key="sc_dept") if departments
                      else st.text_input(ctx.tr("department"), key="sc_dept_text"))
        role = st.selectbox(ctx.tr("role"), ("STAFF_AGENT", "ADMIN"), format_func=lambda r: ctx.tr("role_" + r),
                            key="sc_role")
        capacity = st.number_input(ctx.tr("workload_capacity"), min_value=1, max_value=500, value=10, key="sc_cap")
        submitted = st.form_submit_button(ctx.tr("create_staff"), key="sc_submit")
    if submitted:
        if not name.strip() or not A.valid_email(email) or (role == "STAFF_AGENT" and not str(department).strip()):
            st.error(ctx.tr("err_required"))
        else:
            # Re-check the ADMIN role with the backend right before using Cognito admin credentials.
            current = flows.load_profile(ctx.state, ctx.backend, force=True) or {}
            if current.get("role") != "ADMIN":
                st.error(ctx.tr("unauthorized_view"))
                return
            sub, error = ctx.admin.create_user(email, name)
            if error:
                st.error(ctx.tr("staff_cognito_denied", message=error))
                return
            out = ctx.call("create_user", user_id=sub, email=email.strip().lower(), role=role, full_name=name.strip(),
                           department=str(department).strip() or None, workload_capacity=int(capacity))
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("staff_created_id", email=out["email"], staff_id=out["staff_id"]))
                st.rerun()

    if not staff:
        return
    st.subheader(ctx.tr("edit_staff"))
    user_id = st.selectbox(ctx.tr("account"), [u["user_id"] for u in staff], key="se_user",
                           format_func=lambda i: next(f"{u.get('staff_id', '')} {u.get('full_name') or u['email']}"
                                                      for u in staff if u["user_id"] == i))
    user = next(u for u in staff if u["user_id"] == user_id)
    with st.form(f"staff_edit_{user_id}"):
        name = st.text_input(ctx.tr("full_name"), value=user.get("full_name") or "", key=f"se_name_{user_id}")
        dept_options = sorted(set(departments) | ({user["department"]} if user.get("department") else set()))
        department = (st.selectbox(ctx.tr("department"), dept_options,
                                   index=dept_options.index(user["department"]) if user.get("department") in dept_options
                                   else 0, key=f"se_dept_{user_id}") if dept_options
                      else st.text_input(ctx.tr("department"), value=user.get("department") or "",
                                         key=f"se_dept_text_{user_id}"))
        role = st.selectbox(ctx.tr("role"), ("STAFF_AGENT", "ADMIN"), index=0 if user.get("role") != "ADMIN" else 1,
                            format_func=lambda r: ctx.tr("role_" + r), key=f"se_role_{user_id}")
        capacity = st.number_input(ctx.tr("workload_capacity"), min_value=1, max_value=500,
                                   value=int(user.get("workload_capacity") or 10), key=f"se_cap_{user_id}")
        save = st.form_submit_button(ctx.tr("save"), key="se_save")
    if save:
        out = ctx.call("update_user", user_id=user_id, full_name=name.strip() or None, department=department or None,
                       role=role if role != user.get("role") else None, workload_capacity=int(capacity))
        if ctx.ok(out):
            flash(ctx.state, "success", ctx.tr("done"))
            st.rerun()
    left, right = st.columns(2)
    active = user.get("status") == "ACTIVE"
    if left.button(ctx.tr("deactivate") if active else ctx.tr("activate"), key=f"se_toggle_{user_id}"):
        out = ctx.call("update_user", user_id=user_id, status="DISABLED" if active else "ACTIVE")
        if ctx.ok(out):
            ctx.admin.set_enabled(user["email"], not active)  # best effort; the backend status is authoritative
            flash(ctx.state, "success", ctx.tr("done"))
            st.rerun()


# ---- Task Assignments ---------------------------------------------------------------------------
def tasks(ctx, profile):
    result = ctx.call("list_tasks")
    if not ctx.ok(result):
        return
    items = result["tasks"]
    table(ctx, items, ["task_id", "application_id", "assignee_id", "priority", "status", "due_date", "created_at"])
    if profile.get("role") == "ADMIN":
        st.subheader(ctx.tr("assign_task"))
        _assign_form(ctx, key="tk_assign")
    mine = [t for t in items if t.get("assignee_id") == ctx.state.get("actor_id")]
    if mine:
        with st.form("tk_update"):
            task_id = st.selectbox(ctx.tr("task"), [t["task_id"] for t in mine], key="tk_id")
            status = st.selectbox(ctx.tr("new_status"), ("IN_PROGRESS", "DONE", "OPEN"), key="tk_status")
            if st.form_submit_button(ctx.tr("update_status"), key="tk_submit"):
                if ctx.ok(ctx.call("update_task_status", task_id=task_id, status=status)):
                    flash(ctx.state, "success", ctx.tr("done"))
                    st.rerun()


# ---- Payments -----------------------------------------------------------------------------------
def _totals_text(ctx, totals) -> str:
    return " + ".join(_money(ctx, t["total"], t["currency"]) for t in totals) or "0"


def payments(ctx, profile):
    st.caption(ctx.tr("sim_gateway_short"))
    views = ("pv_received", "pv_outstanding", "pv_expected", "pv_records") if profile.get("role") == "ADMIN" \
        else ("pv_records",)
    view = st.radio(ctx.tr("payment_view"), views, horizontal=True, format_func=ctx.tr, key="pm_view")
    if view != "pv_records":
        data = ctx.call("payment_overview")
        if not ctx.ok(data):
            return
        if data["demonstration_fees"]:
            st.warning(ctx.tr("demo_notice"))
        cols = st.columns(3)
        cols[0].metric(ctx.tr("pv_received"), _totals_text(ctx, data["received_totals"]))
        cols[1].metric(ctx.tr("pv_outstanding"), _totals_text(ctx, data["outstanding_totals"]))
        cols[2].metric(ctx.tr("pv_expected"), _totals_text(ctx, data["expected_totals"]))
        if view == "pv_received":
            rows = [{**r, "amount_text": _money(ctx, r.get("amount"), r.get("currency"))} for r in data["received"]]
            table(ctx, rows, ["receipt_number", "payment_id", "application_id", "citizen_id", "amount_text",
                              "payment_date", "transaction_reference", "gateway"])
            if rows:
                from .views import receipt_button
                chosen = st.selectbox(ctx.tr("payment"), [r["payment_id"] for r in rows], key="pm_receipt_pick")
                receipt_button(ctx, chosen, key=f"pm_receipt_{chosen}")
        else:
            rows = data["outstanding" if view == "pv_outstanding" else "expected"]
            table(ctx, [{**r, "fee_text": _money(ctx, r.get("fee"), r.get("currency")),
                         "status_label": ctx.tr("app_status_" + r.get("status", "SUBMITTED")),
                         "payment_label": ctx.tr("pay_status_" + r.get("payment_status", "NOT_DUE"))} for r in rows],
                  ["application_id", "citizen_id", "service_name", "department", "status_label", "payment_label",
                   "fee_text", "submitted_date"])
        return
    status = st.selectbox(ctx.tr("status"), PAYMENT_STATUSES, format_func=lambda s: ctx.tr("payment_" + s),
                          key="pm_status")
    result = ctx.call("list_payments", status=status)
    if not ctx.ok(result):
        return
    items = result["payments"]
    table(ctx, [{**p, "amount_text": _money(ctx, p.get("amount"), p.get("currency"))} for p in items],
          ["payment_id", "application_id", "citizen_id", "amount_text", "gateway", "transaction_reference",
           "created_at"])
    if items:
        with st.form("pm_update"):
            payment_id = st.selectbox(ctx.tr("payment"), [p["payment_id"] for p in items], key="pm_id")
            new = st.selectbox(ctx.tr("new_status"), ("PAID", "FAILED", "REFUNDED"),
                               format_func=lambda s: ctx.tr("payment_" + s), key="pm_new")
            if st.form_submit_button(ctx.tr("update_status"), key="pm_submit"):
                if ctx.ok(ctx.call("update_payment_status", payment_id=payment_id, status=new)):
                    flash(ctx.state, "success", ctx.tr("done"))
                    st.rerun()


# ---- Services and renewal processes -------------------------------------------------------------
OPTIONAL_STAGES = ("CORRECTION", "EXTERNAL_ISSUANCE")


def _stages(fee_text, service_type, correction, external) -> list:
    try:
        has_fee = float(fee_text or 0) > 0
    except ValueError:
        has_fee = True  # let the backend report the bad fee
    stages = ["SUBMISSION", "REVIEW"] + (["CORRECTION"] if correction else []) + ["APPROVAL"]
    stages += (["PAYMENT"] if has_fee else []) + ["ISSUANCE"]
    return stages + (["EXTERNAL_ISSUANCE"] if external and service_type == "RENEWAL" else [])


def services(ctx, profile):
    result = ctx.call("list_processes")
    if not ctx.ok(result):
        return
    rows = result["processes"]
    if any(r.get("demonstration") for r in rows):
        st.warning(ctx.tr("demo_notice"))
    name_field = "name_ar" if ctx.lang == "ar" else "name"
    table(ctx, [{**r, "display_name": r.get(name_field) or r.get("name"),
                 "type_label": ctx.tr("ptype_" + r["service_type"]) if r.get("service_type") else "?",
                 "status_label": ctx.tr("account_ACTIVE" if r.get("status") == "ACTIVE" else "account_DISABLED"),
                 "fee_text": _money(ctx, r.get("fee"), r.get("currency")), "version": r.get("process_version", "?")}
                for r in rows],
          ["service_id", "display_name", "type_label", "document_type", "department", "fee_text", "timeline_days",
           "status_label", "version"])
    is_admin = profile.get("role") == "ADMIN"
    if not is_admin:
        st.caption(ctx.tr("services_read_only"))
    choice = st.selectbox(ctx.tr("service"), (["__new__"] if is_admin else []) + [r["service_id"] for r in rows],
                          format_func=lambda i: ctx.tr("new_process") if i == "__new__" else i, key="pr_pick")
    if choice is None:
        return
    current = next((r for r in rows if r["service_id"] == choice), {})
    if is_admin:
        _process_form(ctx, current)
        if current:
            _process_status(ctx, current)
    if current:
        _process_history(ctx, current["service_id"])


def _process_form(ctx, svc):
    from .views import _document_types
    sid = svc.get("service_id", "__new__")
    service_type = st.selectbox(ctx.tr("process_type"), ("RENEWAL", "NEW_ISSUANCE"),
                                index=0 if svc.get("service_type", "RENEWAL") == "RENEWAL" else 1,
                                format_func=lambda t: ctx.tr("ptype_" + t), key=f"pr_type_{sid}")
    rules = svc.get("eligibility_rules") or {}
    approval = svc.get("approval_requirements") or {}
    stages = svc.get("workflow_stages") or []
    codes = [t["code"] for t in _document_types(ctx)]
    departments = _departments(ctx)
    with st.form(f"pr_form_{sid}"):
        new_id = st.text_input(ctx.tr("service_id"), value="SVC-" if not svc else svc["service_id"], disabled=bool(svc),
                               key=f"pr_id_{sid}")
        cols = st.columns(2)
        name_en = cols[0].text_input(ctx.tr("name_en"), value=svc.get("name", ""), key=f"pr_name_{sid}")
        name_ar = cols[1].text_input(ctx.tr("name_ar"), value=svc.get("name_ar", ""), key=f"pr_name_ar_{sid}")
        cols = st.columns(2)
        dtype = cols[0].selectbox(ctx.tr("document_type"), codes,
                                  index=codes.index(svc["document_type"]) if svc.get("document_type") in codes else 0,
                                  format_func=lambda c: _type_label(ctx, c), key=f"pr_doc_{sid}")
        dept_options = sorted(set(departments) | ({svc["department"]} if svc.get("department") else set())) or [""]
        dept = cols[1].selectbox(ctx.tr("department"), dept_options,
                                 index=dept_options.index(svc["department"]) if svc.get("department") in dept_options
                                 else 0, key=f"pr_dept_{sid}")
        description = st.text_area(ctx.tr("description"), value=svc.get("description", ""), key=f"pr_desc_{sid}")
        cols = st.columns(4)
        fee = cols[0].text_input(ctx.tr("renewal_fee"), value=str(svc.get("fee", "0")), key=f"pr_fee_{sid}")
        currency = cols[1].text_input(ctx.tr("currency"), value=svc.get("currency") or "", key=f"pr_cur_{sid}")
        days = cols[2].number_input(ctx.tr("processing_days_label"), min_value=1, max_value=365,
                                    value=int(svc.get("timeline_days") or 7), key=f"pr_days_{sid}")
        validity = cols[3].number_input(ctx.tr("validity_months"), min_value=1, max_value=240,
                                        value=int(svc.get("validity_months") or 60), key=f"pr_valid_{sid}")
        required = st.text_area(ctx.tr("supporting_documents"), value="\n".join(svc.get("required_documents") or []),
                                help=ctx.tr("one_per_line"), key=f"pr_req_{sid}")
        notes = st.text_area(ctx.tr("eligibility_notes"), value="\n".join(svc.get("requirements") or []),
                             help=ctx.tr("one_per_line"), key=f"pr_notes_{sid}")
        st.markdown(f"**{ctx.tr('eligibility_rules')}**")
        if service_type == "RENEWAL":
            cols = st.columns(3)
            window = cols[0].number_input(ctx.tr("renewal_window"), min_value=1, max_value=3650,
                                          value=int(rules.get("renewal_window_days") or svc.get("renewal_window_days")
                                                    or 90), key=f"pr_window_{sid}")
            allow_expired = cols[1].checkbox(ctx.tr("allow_expired"), value=rules.get("allow_expired", True),
                                             key=f"pr_expired_{sid}")
            grace = cols[2].text_input(ctx.tr("grace_days"), value=str(rules.get("max_days_after_expiry") or ""),
                                       help=ctx.tr("grace_help"), key=f"pr_grace_{sid}")
            eligibility = {"renewal_window_days": int(window), "allow_expired": allow_expired}
            if grace.strip():
                eligibility["max_days_after_expiry"] = grace.strip()
        else:
            one = st.checkbox(ctx.tr("one_per_type"), value=rules.get("one_valid_document_per_type", True),
                              key=f"pr_one_{sid}")
            eligibility = {"one_valid_document_per_type": one}
        st.markdown(f"**{ctx.tr('workflow_stages')}**")
        cols = st.columns(3)
        approver = cols[0].selectbox(ctx.tr("approver_role"), ("STAFF_AGENT", "ADMIN"),
                                     index=1 if approval.get("approver_role") == "ADMIN" else 0,
                                     format_func=lambda r: ctx.tr("role_" + r), key=f"pr_approver_{sid}")
        note_required = cols[1].checkbox(ctx.tr("approval_note_required"),
                                         value=bool(approval.get("approval_note_required")), key=f"pr_note_{sid}")
        correction = cols[2].checkbox(ctx.tr("stage_CORRECTION"), value=not stages or "CORRECTION" in stages,
                                      key=f"pr_corr_{sid}")
        external = st.checkbox(ctx.tr("stage_EXTERNAL_ISSUANCE"), value=not stages or "EXTERNAL_ISSUANCE" in stages,
                               disabled=service_type != "RENEWAL", key=f"pr_ext_{sid}")
        st.caption(ctx.tr("stages_help"))
        demo = st.checkbox(ctx.tr("demo_flag"), value=bool(svc.get("demonstration", True)), key=f"pr_demo_{sid}")
        reason = st.text_input(ctx.tr("change_reason"), key=f"pr_reason_{sid}")
        submitted = st.form_submit_button(ctx.tr("publish_version"), key=f"pr_submit_{sid}")
    if not submitted:
        return
    if len(reason.strip()) < 5:
        st.error(ctx.tr("reason_required"))
        return
    fields = {"name_en": name_en, "name_ar": name_ar, "service_type": service_type, "document_type": dtype,
              "department": dept or None, "description": description, "fee": fee.strip() or "0",
              "currency": currency.strip() or None, "processing_days": int(days), "validity_months": int(validity),
              "required_documents": _lines(required), "eligibility_notes": _lines(notes),
              "eligibility_rules": eligibility,
              "approval_requirements": {"approver_role": approver, "approval_note_required": note_required},
              "workflow_stages": _stages(fee, service_type, correction, external), "demonstration": demo,
              "reason": reason.strip()}
    if svc:
        out = ctx.call("update_process", service_id=svc["service_id"],
                       expected_version=int(svc.get("process_version") or 0), **fields)
    else:
        out = ctx.call("create_process", service_id=new_id.strip(), **fields)
    if ctx.ok(out):
        flash(ctx.state, "success", ctx.tr("process_published", version=out["process_version"]))
        st.rerun()


def _process_status(ctx, svc):
    active = svc.get("status", "ACTIVE") == "ACTIVE"
    cols = st.columns([3, 1])
    reason = cols[0].text_input(ctx.tr("status_reason"), key=f"pr_status_reason_{svc['service_id']}")
    if cols[1].button(ctx.tr("deactivate") if active else ctx.tr("activate"), key=f"pr_toggle_{svc['service_id']}"):
        if len(reason.strip()) < 5:
            st.error(ctx.tr("reason_required"))
            return
        if ctx.ok(ctx.call("set_process_status", service_id=svc["service_id"], active=not active,
                           reason=reason.strip())):
            flash(ctx.state, "success", ctx.tr("done"))
            st.rerun()


def _process_history(ctx, service_id):
    out = ctx.call("get_process", service_id=service_id)
    if not ctx.ok(out):
        return
    st.subheader(ctx.tr("version_history"))
    versions = out["versions"]
    table(ctx, [{**x, "changed": ", ".join(x.get("changed_fields") or [])} for x in versions],
          ["version", "action", "created_at", "created_by", "reason", "changed"])
    if versions:
        pick = st.selectbox(ctx.tr("version"), [x["version"] for x in versions], key=f"pr_ver_{service_id}")
        with st.expander(ctx.tr("version_config", version=pick)):
            st.json(next(x["config"] for x in versions if x["version"] == pick))


# ---- Walk-in queue ------------------------------------------------------------------------------
TICKET_COLUMNS = ("ticket_number", "status_label", "service_counter", "citizen_id", "service_label", "arrived_at",
                  "called_at", "recall_count", "applications")


def _ticket_rows(ctx, tickets) -> list:
    name = "service_name_ar" if ctx.lang == "ar" else "service_name"
    return [{**t, "status_label": ctx.tr("ticket_" + ("IN_SERVICE" if t["status"] == "SERVING" else t["status"])),
             "service_label": t.get(name) or t.get("service_name") or t.get("service_id") or "",
             "applications": ", ".join(t.get("application_ids") or []),
             "estimate": ctx.tr("minutes", n=t["estimated_wait_minutes"])
             if t.get("estimated_wait_minutes") is not None else ctx.tr("no_estimate")} for t in tickets]


def walkins(ctx, profile):
    branch = (st.text_input(ctx.tr("branch"), value="MAIN", key="wk_branch").strip() or "MAIN").upper()
    views = ("wk_queue", "wk_issue") + (("wk_report",) if profile.get("role") == "ADMIN" else ())
    view = st.radio(ctx.tr("adm_walkins"), views, horizontal=True, format_func=ctx.tr, key="wk_view",
                    label_visibility="collapsed")
    {"wk_queue": _queue_view, "wk_issue": _issue_ticket_form, "wk_report": _walkin_report}[view](ctx, branch)


def _issue_ticket_form(ctx, branch):
    catalog = ctx.call("list_service_catalog")
    services = catalog.get("services", []) if "error" not in catalog else []
    name = "name_ar" if ctx.lang == "ar" else "name"
    mode = st.radio(ctx.tr("identify_by"), ("citizen_id", "national_id"), horizontal=True, format_func=ctx.tr,
                    key="wk_id_mode")
    with st.form("wk_issue", clear_on_submit=True):
        ident = st.text_input(ctx.tr(mode), key="wk_ident")
        service = st.selectbox(ctx.tr("requested_service"), [s["service_id"] for s in services], key="wk_service",
                               format_func=lambda i: next((s.get(name) or s.get("name") or i)
                                                          for s in services if s["service_id"] == i))
        arrival = st.text_input(ctx.tr("arrival_time"), placeholder="HH:MM", help=ctx.tr("arrival_help"),
                                key="wk_arrival")
        submitted = st.form_submit_button(ctx.tr("issue_ticket"), key="wk_issue_submit")
    if not submitted:
        return
    if not ident.strip() or not service:
        st.error(ctx.tr("ticket_fields_required"))
        return
    out = ctx.call("issue_walkin_ticket", branch=branch, service_type=service, arrival_time=arrival.strip() or None,
                   **{mode: ident.strip()})
    if ctx.ok(out):
        flash(ctx.state, "success", ctx.tr("ticket_issued", number=out["ticket_number"]))
        st.rerun()


def _queue_view(ctx, branch):
    data = ctx.call("queue_dashboard", branch=branch)
    if not ctx.ok(data):
        return
    today = data["today"]
    row = st.columns(4)
    row[0].metric(ctx.tr("q_waiting"), today["waiting"])
    row[1].metric(ctx.tr("q_issued"), today["issued"])
    row[2].metric(ctx.tr("q_completed"), today["completed"])
    row[3].metric(ctx.tr("q_no_show"), today["no_show"])
    row = st.columns(4)
    none = ctx.tr("no_estimate")
    row[0].metric(ctx.tr("q_avg_wait"), ctx.tr("minutes", n=today["average_wait_minutes"])
                  if today["average_wait_minutes"] is not None else none)
    row[1].metric(ctx.tr("q_avg_service"), ctx.tr("minutes", n=data["average_service_minutes"])
                  if data["average_service_minutes"] is not None else none)
    row[2].metric(ctx.tr("q_counters"), data["active_counters"])
    row[3].metric(ctx.tr("q_cancelled"), today["cancelled"])
    st.caption(ctx.tr("estimate_basis_" + (data["estimate_basis"] or "NONE"), n=data["estimate_sample"]))
    cols = st.columns([2, 1])
    counter = cols[0].text_input(ctx.tr("your_counter"), key="wk_my_counter")
    if cols[1].button(ctx.tr("call_next"), key="wk_call_next", disabled=not data["waiting"]):
        if not counter.strip():
            st.error(ctx.tr("counter_required"))
        else:
            out = ctx.call("call_next_ticket", branch=branch, counter=counter.strip())
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("ticket_called", number=out["ticket_number"],
                                                   counter=out["service_counter"]))
                st.rerun()
    st.subheader(ctx.tr("now_serving"))
    live = _ticket_rows(ctx, data["live"])
    table(ctx, live, list(TICKET_COLUMNS))
    st.subheader(ctx.tr("waiting_list"))
    waiting = _ticket_rows(ctx, data["waiting"])
    table(ctx, waiting, ["position", "ticket_number", "citizen_id", "service_label", "arrived_at", "estimate"])
    st.caption(ctx.tr("public_screen_hint"))
    if live or waiting:
        _ticket_actions(ctx, live + waiting)


def _ticket_actions(ctx, tickets):
    st.subheader(ctx.tr("ticket_actions"))
    by_id = {t["ticket_id"]: t for t in tickets}
    tid = st.selectbox(ctx.tr("ticket"), list(by_id), key="wk_ticket",
                       format_func=lambda i: f"{by_id[i]['ticket_number']} · {by_id[i]['status_label']}")
    t = by_id[tid]
    status = "IN_SERVICE" if t["status"] == "SERVING" else t["status"]
    done = None
    if status == "CALLED":
        cols = st.columns(3)
        if cols[0].button(ctx.tr("recall"), key=f"wk_recall_{tid}"):
            done = ctx.call("recall_ticket", ticket_id=tid)
        if cols[1].button(ctx.tr("start_service"), key=f"wk_start_{tid}"):
            done = ctx.call("start_service", ticket_id=tid)
        if cols[2].button(ctx.tr("ticket_NO_SHOW"), key=f"wk_noshow_{tid}"):
            done = ctx.call("mark_no_show", ticket_id=tid)
    if status == "IN_SERVICE":
        st.caption(ctx.tr("visit_link_hint"))
        with st.form(f"wk_complete_{tid}"):
            app_id = st.text_input(ctx.tr("application_optional"), key=f"wk_app_{tid}")
            note = st.text_input(ctx.tr("note_optional"), key=f"wk_note_{tid}")
            if st.form_submit_button(ctx.tr("complete_service"), key=f"wk_complete_submit_{tid}"):
                done = ctx.call("complete_service", ticket_id=tid, application_id=app_id.strip() or None,
                                note=note.strip() or None)
        cols = st.columns([2, 1])
        link = cols[0].text_input(ctx.tr("application_id"), key=f"wk_link_app_{tid}")
        if cols[1].button(ctx.tr("link_application"), key=f"wk_link_{tid}") and link.strip():
            done = ctx.call("link_ticket_application", ticket_id=tid, application_id=link.strip())
    if status in ("WAITING", "CALLED"):
        cols = st.columns([2, 1])
        reason = cols[0].text_input(ctx.tr("cancel_reason"), key=f"wk_reason_{tid}")
        if cols[1].button(ctx.tr("cancel_ticket"), key=f"wk_cancel_{tid}"):
            if len(reason.strip()) < 3:
                st.error(ctx.tr("reason_required"))
            else:
                done = ctx.call("cancel_ticket", ticket_id=tid, reason=reason.strip())
    if done is not None and ctx.ok(done):
        flash(ctx.state, "success", ctx.tr("done"))
        st.rerun()


def _walkin_report(ctx, branch):
    from datetime import date as _date, timedelta as _delta
    cols = st.columns(2)
    end = cols[1].date_input(ctx.tr("date_to"), value=_date.today(), key="wk_rep_to")
    start = cols[0].date_input(ctx.tr("date_from"), value=end - _delta(days=6), key="wk_rep_from")
    data = ctx.call("walkin_report", branch=branch, date_from=start.isoformat(), date_to=end.isoformat())
    if not ctx.ok(data):
        return
    st.subheader(ctx.tr("r_walkin_days"))
    table(ctx, data["days"], list(data["days"][0].keys()) if data["days"] else [])
    if data["days"]:
        st.download_button(ctx.tr("download_csv"), _csv(data["days"]), file_name="govease-walkins-by-day.csv",
                           mime="text/csv", key="csv_walkin_days")
    st.subheader(ctx.tr("r_walkin_counters"))
    rows = [{k: c[k] for k in ("counter", "served", "average_service_minutes")} for c in data["counters"]]
    table(ctx, rows, ["counter", "served", "average_service_minutes"])
    if rows:
        st.download_button(ctx.tr("download_csv"), _csv(rows), file_name="govease-walkins-by-counter.csv",
                           mime="text/csv", key="csv_walkin_counters")


# ---- Reports (ADMIN) ----------------------------------------------------------------------------
def reports(ctx, profile):
    data = ctx.call("admin_report")
    if not ctx.ok(data):
        return
    if data["demonstration_data"]:
        st.warning(ctx.tr("demo_notice"))
    st.caption(ctx.tr("report_generated", at=data["generated_at"], total=data["total_applications"]))
    for key, title in (("applications_by_status_and_type", "r_by_status"), ("applications_by_department", "r_by_dept"),
                       ("applications_by_service", "r_by_service"), ("payments", "r_payments"),
                       ("documents_expiring", "r_expiring"), ("staff_workload", "r_workload")):
        rows = data[key]
        st.subheader(ctx.tr(title))
        table(ctx, rows, list(rows[0].keys()) if rows else [])
        if rows:
            st.download_button(ctx.tr("download_csv"), _csv(rows), file_name=f"govease-{key}.csv",
                               mime="text/csv", key=f"csv_{key}")


# ---- Settings (ADMIN) ---------------------------------------------------------------------------
def settings(ctx, profile):
    data = ctx.call("get_settings")
    if not ctx.ok(data):
        return
    sources = data["sources"]
    st.caption(ctx.tr("settings_sources", renewal=sources["renewal_settings"], departments=sources["departments"]))
    with st.form("settings_form"):
        soon = st.number_input(ctx.tr("expiring_soon_setting"), min_value=1, max_value=3650,
                               value=int(data["expiring_soon_days"]), key="st_soon")
        reminders = st.text_input(ctx.tr("reminder_setting"), value=", ".join(str(d) for d in data["reminder_days"]),
                                  key="st_reminders")
        demo = st.checkbox(ctx.tr("demo_setting"), value=bool(data["service_data_is_demo"]), key="st_demo")
        auto = st.checkbox(ctx.tr("auto_assign_setting"), value=bool(data.get("auto_assign_on_submit")),
                           key="st_auto_assign")
        from .views import _document_types
        codes = [t["code"] for t in _document_types(ctx)]
        invalidate = st.multiselect(ctx.tr("invalidate_on_death_setting"), codes,
                                    default=[c for c in data.get("invalidate_on_death", []) if c in codes],
                                    format_func=lambda c: _type_label(ctx, c), help=ctx.tr("invalidate_on_death_help"),
                                    key="st_invalidate")
        register = st.checkbox(ctx.tr("staff_register_setting"), value=bool(data.get("staff_can_register_citizens", True)),
                               key="st_staff_register")
        departments = st.text_area(ctx.tr("departments_setting"), value="\n".join(data["departments"]),
                                   help=ctx.tr("one_per_line"), key="st_departments")
        if st.form_submit_button(ctx.tr("save"), key="st_submit"):
            try:
                days = [int(x) for x in reminders.replace("،", ",").split(",") if x.strip()]
            except ValueError:
                st.error(ctx.tr("err_reminders"))
                return
            out = ctx.call("update_settings", expiring_soon_days=int(soon), reminder_days=days,
                           service_data_is_demo=demo, departments=_lines(departments), auto_assign_on_submit=auto,
                           staff_can_register_citizens=register, invalidate_on_death=invalidate)
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("done"))
                st.rerun()
    st.subheader(ctx.tr("document_types_setting"))
    table(ctx, data["document_types"], ["code", "en", "ar"])
    st.caption(ctx.tr("document_types_help"))


PAGES = {"adm_dashboard": dashboard, "adm_citizens": citizens, "adm_renewals": renewal_requests,
         "adm_new_requests": new_document_requests, "adm_staff": staff_management, "adm_tasks": tasks,
         "adm_payments": payments, "adm_services": services, "adm_walkins": walkins, "adm_reports": reports,
         "adm_settings": settings, "adm_assisted": assisted, "adm_lifecycle": lifecycle,
         "adm_assistant": lambda ctx, profile: _assistant(ctx),
         "adm_notifications": lambda ctx, profile: _notification_page(ctx, profile)}


def _notification_page(ctx, profile):
    from .notification_views import centre, delivery_admin
    centre(ctx, key="anc")
    if profile.get("role") == "ADMIN":
        st.divider()
        delivery_admin(ctx)


def _assistant(ctx):
    """Statistics, workload and request review help. Advice only: decisions stay on the request pages."""
    from .assistant_chat import page
    st.caption(ctx.tr("admin_assistant_help"))
    page(ctx, mode="admin", key="admin_history", allow_upload=False)
