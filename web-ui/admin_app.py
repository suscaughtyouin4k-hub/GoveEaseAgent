"""
GovEase Renewal Administration Portal, for renewal-centre staff (STAFF_AGENT)
and administrators (ADMIN). STAFF_AGENT means a human employee, not the AI agent.

It uses the same Cognito pool, web client, backend and styling as the Citizen
Portal (app.py), but only staff and administrator accounts can use it. The
backend checks the role, department and assignment on every request.

Run locally, next to the Citizen Portal:
    streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502
"""
import streamlit as st

from govease_web import admin_views, auth as A, factory, flows, ui, views
from govease_web.i18n import error_text, t

STAFF_ROLES = ("ADMIN", "STAFF_AGENT")


def main() -> None:
    st.set_page_config(page_title="GovEase Administration", page_icon="🏛️", layout="wide")
    state = st.session_state
    lang = ui.language_selector(t("language"))
    ui.apply_style(lang)
    st.title(t("admin_title", lang))

    try:
        config = factory.load_config()
    except Exception as exc:  # noqa: BLE001 - an invalid or unavailable mode is shown, never guessed
        st.error(t("mode_error", lang, message=str(exc)))
        return
    if not config["client_id"]:
        st.error(t("config_missing", lang))
        return
    # The AI agent may help staff read supporting documents (advisory only). It cannot make decisions:
    # the backend accepts approvals, rejections, corrections, assignments and payment confirmations only
    # from a person signed in here.
    ctx = views.Ctx(config, factory.make_cognito(config), factory.make_backend(config), lang, state,
                    admin=factory.make_admin(config), agent=factory.make_agent(config))
    views.mode_banner(ctx)
    status = flows.ensure_session(state, ctx.cognito)
    if status == "idle":
        views.flash(state, "warning", t("session_idle", lang))
    elif status == "expired":
        views.flash(state, "warning", t("session_expired", lang))
    views.show_flash(state)
    if status != "ok":
        st.caption(t("admin_signin_help", lang))
        views.render_auth(ctx, allowed=("signin", "forgot"))
        return

    profile = flows.load_profile(state, ctx.backend)
    if profile is None:
        views.flash(state, "warning", t("session_expired", lang))
        st.rerun()
    if "error" in profile:
        st.error(error_text(profile, lang))
        return
    if profile.get("role") not in STAFF_ROLES:
        # Citizens are not signed out of Cognito (that would end their Citizen Portal session too).
        A.end_session(state)
        views.flash(state, "error", t("admin_portal_only", lang))
        st.rerun()
    if profile.get("status") != "ACTIVE":
        A.end_session(state)
        views.flash(state, "error", t("account_disabled", lang))
        st.rerun()

    user = profile.get("user") or {}
    st.sidebar.caption(t("signed_in_staff", lang, name=user.get("full_name") or user.get("email", ""),
                         role=t(f"role_{profile['role']}", lang), staff_id=user.get("staff_id") or "—",
                         department=user.get("department") or "—"))
    if st.sidebar.button(t("sign_out", lang), key="sign_out"):
        flows.sign_out(state, ctx.cognito)
        views.flash(state, "info", t("signed_out", lang))
        st.rerun()
    admin_views.render(ctx, profile)


if __name__ == "__main__":
    main()
