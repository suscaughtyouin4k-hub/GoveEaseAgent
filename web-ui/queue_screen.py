"""
GovEase public queue screen for the Renewal Centre waiting area.

Shows ticket numbers, counters and estimated waits only. It never asks for a
sign-in and the backend tool it calls (public_queue) returns no citizen data.
Run it on the waiting-room display:
    streamlit run queue_screen.py --server.port 8503
Options in the URL: ?branch=MAIN&lang=ar
"""
import streamlit as st

from govease_web import factory, ui
from govease_web.i18n import error_text, t

REFRESH_SECONDS = 10


def _board(backend, branch: str, lang: str) -> None:
    data = backend.call("public_queue", branch=branch)
    if "error" in data:
        st.error(error_text(data, lang))
        return
    st.subheader(t("queue_now_serving", lang))
    serving = data["now_serving"]
    if serving:
        cols = st.columns(min(4, len(serving)))
        for i, item in enumerate(serving[:8]):
            cols[i % len(cols)].metric(t("queue_counter", lang) + f" {item.get('counter') or ''}",
                                       item["ticket_number"])
    else:
        st.info("—")
    st.subheader(t("queue_next", lang))
    if not data["waiting"]:
        st.info(t("queue_empty", lang))
    else:
        st.dataframe([{t("ticket", lang): w["ticket_number"],
                       t("queue_estimate", lang): t("minutes", lang, n=w["estimated_wait_minutes"])
                       if w.get("estimated_wait_minutes") is not None else t("no_estimate", lang)}
                      for w in data["waiting"]], hide_index=True, width="stretch")
    st.caption(t("queue_updated", lang, at=data["updated_at"][11:16] + " UTC"))


def main() -> None:
    st.set_page_config(page_title="GovEase Queue", layout="wide")
    params = st.query_params
    lang = "ar" if params.get("lang") == "ar" else "en"
    ui.apply_style(lang)
    branch = (params.get("branch") or "MAIN").upper()
    st.title(t("queue_screen_title", lang) + f" · {branch}")
    backend = factory.make_backend(factory.load_config())

    @st.fragment(run_every=REFRESH_SECONDS)
    def board():
        _board(backend, branch, lang)

    board()


if __name__ == "__main__":
    main()
