"""
GovEase web app: bilingual (English / Arabic), right-to-left aware, with Amazon
Cognito sign-in and role dashboards for CITIZEN, STAFF_AGENT and ADMIN users.

Configuration comes from web_config.json or environment variables:
    client_id / COGNITO_WEB_CLIENT_ID        public Cognito app client (no secret)
    runtime_arn / AGENT_RUNTIME_ARN           deployed AgentCore Runtime (assistant)
    user_pool_id / COGNITO_USER_POOL_ID       optional; found by name if missing
    tools_function / GOVEASE_TOOLS_FUNCTION   optional; default workshop-govease-tools

Security model:
- Cognito stores passwords as salted hashes; this app never stores or logs them.
- Tokens stay in the server-side Streamlit session. The session ends after 15
  minutes of inactivity or 8 hours, and sign-out revokes the tokens in Cognito.
- Every data request carries the access token to the GovEase Lambda, which
  verifies it and enforces role and ownership rules. The UI only hides pages.
- The agent receives the verified user id, never a token or password.
- The app calls AWS with your local credentials, so bind it to 127.0.0.1.

Run locally:
    pip install streamlit boto3
    streamlit run app.py --server.address 127.0.0.1 --server.port 8501
"""
import streamlit as st

from govease_web import factory, flows, ui, views
from govease_web.i18n import error_text, t

def main() -> None:
    st.set_page_config(page_title="GovEase", page_icon="🏛️", layout="wide")
    state = st.session_state
    lang = ui.language_selector(t("language"))
    ui.apply_style(lang)
    st.title(t("app_title", lang))

    try:
        config = factory.load_config()
    except Exception as exc:  # noqa: BLE001 - an invalid or unavailable mode is shown, never guessed
        st.error(t("mode_error", lang, message=str(exc)))
        return
    # Fail closed: without a configured client nothing is reachable.
    if not config["client_id"]:
        st.error(t("config_missing", lang))
        return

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
        views.render_auth(ctx)
        return

    profile = flows.load_profile(state, ctx.backend)
    if profile is None:  # the backend rejected the token
        views.flash(state, "warning", t("session_expired", lang))
        st.rerun()
    if st.sidebar.button(t("sign_out", lang), key="sign_out"):
        flows.sign_out(state, ctx.cognito)
        views.flash(state, "info", t("signed_out", lang))
        st.query_params.clear()
        st.rerun()
    if "error" in profile:
        st.error(error_text(profile, lang))
        return
    if profile.get("status") == "DISABLED":
        st.error(t("account_disabled", lang))
        return

    role = profile.get("role")
    email = ((profile.get("user") or {}).get("email")) or ""
    st.sidebar.caption(t("signed_in_as", lang, email=email, role=t(f"role_{role}", lang)))

    # Each role lands on its own dashboard. A different requested view is refused.
    target = flows.dashboard_for(role)
    requested = st.query_params.get("view")
    if requested and requested != target:
        st.warning(t("unauthorized_view", lang))
    if requested != target:
        st.query_params["view"] = target
    if target == "staff_portal":  # renewal-centre staff and administrators work in the separate portal
        st.info(t("use_admin_portal", lang, url=config.get("admin_portal_url") or "http://127.0.0.1:8502"))
        return
    views.DASHBOARDS[target](ctx)


if __name__ == "__main__":
    main()
