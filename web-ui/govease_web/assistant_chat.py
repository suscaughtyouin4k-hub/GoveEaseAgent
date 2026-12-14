"""The assistant conversation, shared by the Citizen Portal and the Administration Portal.

One conversation shows the person's messages, their uploaded files and the assistant's replies. In the
Citizen Portal the chat input has the single upload button: a file is uploaded, read (Textract) and
reviewed by the assistant in the same conversation, and its details are saved from the form shown under
it. Writes the assistant prepares (submitting a request, booking an appointment) appear as cards that only
the person can confirm; the backend refuses confirmations from anyone else, including the assistant.
"""
import streamlit as st

from . import auth as A, flows
from .i18n import error_text
from .views import _review_form, flash, md

FILE_TYPES = ["pdf", "jpg", "jpeg", "png"]


def ready(ctx) -> bool:
    return ctx.agent is not None and (bool(ctx.config.get("runtime_arn")) or is_local(ctx))


def is_local(ctx):
    return (ctx.config.get("modes") or {}).get("storage") == "local"


def history(ctx, key: str, mode: str) -> list:
    return ctx.state.setdefault(key, [("assistant", ctx.tr("welcome" if mode == "citizen" else "admin_welcome"))])


def ask(ctx, prompt: str, key: str = "history", mode: str = "citizen") -> str:
    """Send one message in the conversation. The token is re-checked first and never sent to the agent."""
    if ctx.cognito.user_id(A.access_token(ctx.state)) != ctx.state.get("actor_id"):
        A.end_session(ctx.state)
        flash(ctx.state, "warning", ctx.tr("session_expired"))
        st.rerun()
    messages = history(ctx, key, mode)
    messages.append(("user", prompt))
    try:
        kwargs = {"access_token": A.access_token(ctx.state), "history": messages[:-1]} if is_local(ctx) else {}
        reply = ctx.agent.invoke(prompt, ctx.state["actor_id"], ctx.state["session_id"], mode=mode, language=ctx.lang, **kwargs)
    except Exception:  # noqa: BLE001 - show a message instead of a stack trace
        reply = ctx.tr("assistant_error")
    messages.append(("assistant", reply))
    return reply


def _parse(value):
    """st.chat_input returns a string, or (with files) an object with text and files."""
    if value is None:
        return "", []
    if isinstance(value, str):
        return value, []
    text = getattr(value, "text", None) if not isinstance(value, dict) else value.get("text")
    files = getattr(value, "files", None) if not isinstance(value, dict) else value.get("files")
    return text or "", list(files or [])


def _summary_text(ctx, action: dict) -> str:
    s = action.get("summary") or {}
    name = s.get("service_name_ar") if ctx.lang == "ar" and s.get("service_name_ar") else s.get("service")
    parts = [f"**{ctx.tr('action_' + s.get('action', 'UNKNOWN'))}**"]
    for label, value in ((ctx.tr("service"), name), (ctx.tr("document"), s.get("document")),
                         (ctx.tr("date"), s.get("date")), (ctx.tr("time_slot"), s.get("time_slot")),
                         (ctx.tr("branch"), s.get("branch"))):
        if value:
            parts.append(f"{md(label)}: {md(value)}")
    if s.get("fee") is not None:
        fee = f"{s.get('currency') or ''} {s['fee']}".strip()
        parts.append(f"{md(ctx.tr('renewal_fee'))}: {md(fee)}"
                     + (f" ({md(ctx.tr('demo_value'))})" if s.get("demonstration") else ""))
    return "  \n".join(parts)


def _pending_actions(ctx, key: str, mode: str) -> None:
    out = ctx.call("list_agent_actions")
    for action in out.get("actions", []) if "error" not in out else []:
        aid = action["action_id"]
        with st.container(border=True):
            st.markdown(_summary_text(ctx, action))
            st.caption(ctx.tr("action_confirm_help"))
            cols = st.columns(2)
            if cols[0].button(ctx.tr("confirm"), key=f"ac_ok_{aid}", type="primary"):
                result = ctx.call("confirm_agent_action", action_id=aid)
                text = error_text(result, ctx.lang) if "error" in result else ctx.tr(
                    "action_done", reference=result.get("application_id") or result.get("appointment_id") or "")
                history(ctx, key, mode).append(("assistant", text))
                st.rerun()
            if cols[1].button(ctx.tr("cancel"), key=f"ac_no_{aid}"):
                ctx.call("cancel_agent_action", action_id=aid)
                history(ctx, key, mode).append(("assistant", ctx.tr("action_cancelled")))
                st.rerun()


def page(ctx, mode: str = "citizen", key: str = "history", allow_upload: bool = True) -> None:
    if not ready(ctx):
        local = (ctx.config.get("modes") or {}).get("storage") == "local"
        if local:
            st.info(ctx.tr("assistant_unavailable_local"))
        else:
            st.error(ctx.tr("config_missing"))
        return
    if is_local(ctx):
        from .local_assistant import bilingual
        st.caption(bilingual(ctx.lang,
            "Local assistant • Bedrock model enabled (synthetic data only)" if ctx.agent.model_id else
            "Local guided assistant • offline commands and recommendations (no language model)",
            "المساعد المحلي • نموذج Bedrock مفعل (بيانات تجريبية فقط)" if ctx.agent.model_id else
            "مساعد محلي موجه • أوامر وتوصيات دون نموذج لغوي"))
    for role, message in history(ctx, key, mode):
        with st.chat_message(role):
            st.markdown(message)
    pending = ctx.state.get("pending_upload") if allow_upload else None
    if pending:
        with st.container(border=True):
            _review_form(ctx, pending)  # save the reviewed details to My Documents
    _pending_actions(ctx, key, mode)
    _quick_actions(ctx, key, mode)
    _task_shortcuts(ctx, key, mode)
    if is_local(ctx):
        _guided_tools(ctx, key, mode)
    value = st.chat_input(ctx.tr("input" if allow_upload else "admin_input"), key=f"{key}_input",
                          accept_file=allow_upload, file_type=FILE_TYPES if allow_upload else None)
    text, files = _parse(value)
    if not text and not files:
        return
    if files:
        upload = files[0]
        with st.spinner(ctx.tr("reading_document")):
            outcome = flows.process_upload(ctx.state, ctx.backend, ctx.agent, upload.name, upload.getvalue(), ctx.lang)
        if outcome.get("error_key"):
            flash(ctx.state, "error", ctx.tr(outcome["error_key"]))
        elif outcome.get("result"):
            flash(ctx.state, "error", error_text(outcome["result"], ctx.lang))
    if text:
        ask(ctx, text, key, mode)
    st.rerun()


def _quick_actions(ctx, key, mode):
    from .local_assistant import bilingual
    suggestions = [
        ("Recommend next steps", "اقتراح الخطوات"),
        ("My documents", "مستنداتي"),
        ("Renewal plan", "خطة التجديد"),
        ("My applications", "طلباتي"),
        ("List services", "الخدمات"),
        ("Notifications", "الإشعارات"),
    ] if mode == "citizen" else [
        ("Recommend priorities", "اقتراح الأولويات"),
        ("Dashboard statistics", "إحصائيات لوحة التحكم"),
        ("Unassigned requests", "الطلبات غير المسندة"),
        ("Staff workload", "عبء العمل"),
        ("Walk-in queue", "طابور الانتظار"),
    ]
    with st.expander(bilingual(ctx.lang, "Suggested questions", "أسئلة مقترحة"), expanded=False):
        for i, (en, ar) in enumerate(suggestions):
            if st.button(bilingual(ctx.lang,en,ar), key=f"{key}_quick_{i}"):
                ask(ctx,bilingual(ctx.lang,en,ar),key,mode)
                st.rerun()


def _guided_tools(ctx, key, mode):
    import json
    from .local_assistant import bilingual, WRITES
    token = A.access_token(ctx.state)
    try:
        tools = ctx.agent.tools(token)
    except Exception:
        return
    # Extraction is handled by the existing single upload control. No raw document key entry.
    tools = {n:s for n,s in tools.items() if n != "extract_document"}
    if not tools:
        return
    with st.expander(bilingual(ctx.lang,"Guided tools — run an authorized task","الأدوات الموجهة — تنفيذ مهمة مصرح بها")):
        name = st.selectbox(bilingual(ctx.lang,"Choose a task","اختر مهمة"), list(tools),
                            format_func=lambda n:n.replace("_"," ").capitalize(),key=f"{key}_tool")
        schema=tools[name]["inputSchema"]
        st.caption(tools[name]["description"])
        args={}
        valid=True
        with st.form(f"{key}_guided_{name}"):
            for field, prop in schema["properties"].items():
                if field in {"actor_id","confirmed"} or (mode=="citizen" and field=="citizen_id"):
                    continue
                label=field.replace("_"," ").capitalize()
                if field in schema.get("required",[]): label+=" *"
                typ=prop.get("type")
                if prop.get("enum"):
                    value=st.selectbox(label,[""]+prop["enum"],key=f"{key}_{name}_{field}")
                elif typ=="boolean":
                    value=st.selectbox(label,["",True,False],key=f"{key}_{name}_{field}")
                else:
                    value=st.text_input(label, key=f"{key}_{name}_{field}",
                                        placeholder="JSON" if typ in ("array","object") else None)
                    if value and typ in ("array","object","integer","number"):
                        try:
                            value=json.loads(value)
                        except ValueError:
                            valid=False
                if value != "":
                    args[field]=value
            submitted=st.form_submit_button(bilingual(ctx.lang,"Prepare for confirmation" if name in WRITES else "Run task",
                                                       "إعداد للتأكيد" if name in WRITES else "تنفيذ المهمة"))
        if submitted:
            required=set(schema.get("required",[]))-{"actor_id","citizen_id","confirmed"}
            if name=="submit_application":
                args.setdefault("form_data",{})
            if not valid or not required<=set(args):
                st.error(bilingual(ctx.lang,"Enter all required values in the correct format.","أدخل جميع القيم المطلوبة بالصيغة الصحيحة."))
                return
            if ctx.cognito.user_id(token)!=ctx.state.get("actor_id"):
                A.end_session(ctx.state)
                st.rerun()
            result=ctx.agent.call(token,name,args)
            history(ctx,key,mode).append(("user",name.replace("_"," ").capitalize()))
            history(ctx,key,mode).append(("assistant",ctx.agent.describe(name,result,ctx.lang)))
            st.rerun()


def _task_shortcuts(ctx, key, mode):
    """Route users to the existing task screens instead of duplicating their workflows."""
    from .local_assistant import bilingual
    if mode == "citizen":
        from .views import go_to_section
        targets = ["tab_documents", "tab_planner", "tab_renewal_request", "tab_applications",
                   "tab_payments", "tab_appointments", "tab_notifications", "tab_services"]
    else:
        from .admin_views import sections_for
        role=(ctx.state.get("profile") or {}).get("role")
        targets=[s for s in sections_for(role) if s != "adm_assistant"]
    with st.expander(bilingual(ctx.lang,"Continue a task in the portal","متابعة مهمة في البوابة")):
        st.caption(bilingual(ctx.lang,"Use these screens to verify documents, make decisions, pay, issue documents or manage accounts. Your role permissions still apply.",
                             "استخدم هذه الشاشات للتحقق من المستندات واتخاذ القرارات والدفع والإصدار وإدارة الحسابات وفق صلاحياتك."))
        for target in targets:
            if st.button(ctx.tr(target),key=f"{key}_nav_{target}"):
                if mode=="citizen":
                    go_to_section(ctx,"citizen",target)
                else:
                    ctx.state["admin_section_next"]=target
                    st.rerun()
