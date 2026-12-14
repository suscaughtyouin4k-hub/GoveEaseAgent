"""Notification centre (both portals) and notification delivery (administrators).

Notifications are always stored in the app; email and SMS are sent only when configured and wanted.
Messages are shown in the interface language when an Arabic text exists, otherwise in English.
"""
import streamlit as st

from .views import flash, md, table

CHANNEL_KEYS = ("EMAIL", "SMS")


def _text(ctx, note: dict) -> str:
    return note.get("message_ar") if ctx.lang == "ar" and note.get("message_ar") else note.get("message", "")


def _delivery_text(ctx, note: dict) -> str:
    parts = []
    for channel in ("IN_APP", *CHANNEL_KEYS):
        d = (note.get("deliveries") or {}).get(channel)
        if not d:
            if channel != "IN_APP" and not note.get("dispatched_at"):
                parts.append(f"{ctx.tr('channel_' + channel)}: {ctx.tr('delivery_WAITING')}")
            continue
        status = ctx.tr("delivery_" + d["status"]) + (f" ({ctx.tr('reason_' + d['reason'])})" if d.get("reason") else "")
        parts.append(f"{ctx.tr('channel_' + channel)}: {status} \u00b7 {str(d.get('at', ''))[:16].replace('T', ' ')}")
    return " | ".join(parts)


def centre(ctx, key="nc"):
    count = ctx.call("unread_notification_count")
    unread = count.get("unread", 0) if "error" not in count else 0
    st.caption(ctx.tr("nc_unread", count=unread))
    cols = st.columns([2, 1])
    view = cols[0].radio(ctx.tr("nc_show"), ("UNREAD", "ALL"), horizontal=True,
                         format_func=lambda x: ctx.tr("nc_" + x), key=f"{key}_view")
    if unread and cols[1].button(ctx.tr("nc_mark_all"), key=f"{key}_all"):
        if ctx.ok(ctx.call("mark_all_notifications_read")):
            st.rerun()
    out = ctx.call("list_notifications", unread_only=view == "UNREAD", limit=50)
    if not ctx.ok(out):
        return
    notes = out["notifications"]
    if not notes:
        st.info(ctx.tr("nc_empty"))
    for note in notes:
        with st.container(border=True):
            dot = "\U0001F535 " if note.get("status") == "UNREAD" else ""
            st.markdown(f"{dot}{md(_text(ctx, note))}")
            st.caption(f"{str(note.get('created_at', ''))[:16].replace('T', ' ')} UTC \u00b7 "
                       f"{ctx.tr('nc_status_' + note.get('status', 'UNREAD'))}  \n{_delivery_text(ctx, note)}")
            if note.get("status") == "UNREAD" and st.button(ctx.tr("mark_read"), key=f"{key}_read_{note['notification_id']}"):
                if ctx.ok(ctx.call("mark_notification_read", notification_id=note["notification_id"])):
                    st.rerun()
    _preferences(ctx, key)


def _preferences(ctx, key):
    data = ctx.call("get_notification_preferences")
    if "error" in data:
        return
    prefs = data["preferences"]
    with st.expander(ctx.tr("nc_preferences")):
        available = data["channels_available"]
        if not any(available.values()):
            st.info(ctx.tr("nc_in_app_only"))
        with st.form(f"{key}_prefs"):
            email = st.checkbox(ctx.tr("nc_email"), value=bool(prefs.get("email")), key=f"{key}_email",
                                disabled=not available["EMAIL"] or not data["has_email"])
            sms = st.checkbox(ctx.tr("nc_sms"), value=bool(prefs.get("sms")), key=f"{key}_sms",
                              disabled=not available["SMS"] or not data["has_phone"])
            reminders = st.checkbox(ctx.tr("nc_reminders", days=", ".join(str(d) for d in data["reminder_days"])),
                                    value=bool(prefs.get("expiry_reminders", True)), key=f"{key}_reminders")
            language = st.selectbox(ctx.tr("preferred_language"), ("en", "ar"),
                                    index=1 if data["preferred_language"] == "ar" else 0,
                                    format_func=lambda c: ctx.tr(f"lang_{c}"), key=f"{key}_lang")
            st.caption(ctx.tr("nc_privacy"))
            if st.form_submit_button(ctx.tr("save"), key=f"{key}_save"):
                out = ctx.call("update_notification_preferences", email=email, sms=sms, expiry_reminders=reminders,
                               preferred_language=language)
                if ctx.ok(out):
                    flash(ctx.state, "success", ctx.tr("done"))
                    st.rerun()


def delivery_admin(ctx):
    """ADMIN: channel configuration, last scheduled runs, waiting deliveries, run a job now."""
    data = ctx.call("notification_overview")
    if not ctx.ok(data):
        return
    st.subheader(ctx.tr("nd_title"))
    cols = st.columns(3)
    cols[0].metric(ctx.tr("channel_EMAIL"), ctx.tr("nd_on") if data["channels"]["EMAIL"] else ctx.tr("nd_off"))
    cols[1].metric(ctx.tr("channel_SMS"), ctx.tr("nd_on") if data["channels"]["SMS"] else ctx.tr("nd_off"))
    cols[2].metric(ctx.tr("nd_pending"), data["pending_delivery"])
    if not any(data["channels"].values()):
        st.info(ctx.tr("nd_fallback"))
    st.caption(ctx.tr("nd_reminder_days", days=", ".join(str(d) for d in data["reminder_days"])))
    rows = [{"job": ctx.tr("job_" + job), "last_run_at": (info or {}).get("last_run_at") or "-",
             "result": ", ".join(f"{k}: {val}" for k, val in ((info or {}).get("last_result") or {}).items()
                                 if not isinstance(val, list))}
            for job, info in data["jobs"].items()]
    table(ctx, rows, ["job", "last_run_at", "result"])
    cols = st.columns(2)
    for i, job in enumerate(("expiry_reminders", "dispatch_notifications")):
        if cols[i].button(ctx.tr("nd_run", job=ctx.tr("job_" + job)), key=f"nd_run_{job}"):
            out = ctx.call("run_notification_job", job=job)
            if ctx.ok(out):
                flash(ctx.state, "success", ctx.tr("nd_ran", job=ctx.tr("job_" + job)))
                st.rerun()
    if data["recent_failures"]:
        st.markdown(f"**{ctx.tr('nd_failures')}**")
        table(ctx, [{"notification_id": f["notification_id"], "event": f.get("event"),
                     "detail": "; ".join(f"{c}: {d.get('error')}" for c, d in (f.get("deliveries") or {}).items()
                                         if d.get("status") == "FAILED")} for f in data["recent_failures"]],
              ["notification_id", "event", "detail"])
