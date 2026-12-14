"""GovEase tool Lambda behind the workshop-gateway MCP Gateway.

The six original tools keep their names and required inputs. New tools for the
Document Renewal and Issuance System are routed to govease_core.service.
Resource names come from environment variables or SSM (govease_core.config).
"""
import dataclasses
import inspect
import logging
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError

from govease_core import auth, config, identity as identity_mod, notifications
from govease_core.common import DomainError, Forbidden, NotConfigured, Unauthenticated, to_jsonable
from govease_core.repository import Repository
from govease_core.service import GovEase

log = logging.getLogger()
log.setLevel(logging.INFO)


@lru_cache(maxsize=None)
def _translate():
    return boto3.client("translate", region_name=config.region())


# ---- legacy tool that does not touch the data model ------------------------------------------
# extract_document now lives in govease_core.service (with an ownership check) and
# govease_core.documents (Textract). Its name, input and "fields" output are unchanged.
def translate_text(text, target_language):
    r = _translate().translate_text(Text=text, SourceLanguageCode="auto", TargetLanguageCode=target_language)
    return {"translated_text": r["TranslatedText"], "source_language": r["SourceLanguageCode"],
            "target_language": r["TargetLanguageCode"]}


# Tools that need no actor and no data model.
PLAIN_TOOLS = {"translate_text": translate_text}

# Tools implemented by GovEase methods; each method takes the actor first.
# lookup_service, submit_application, check_status and book_appointment are the legacy tools.
SERVICE_TOOLS = (
    "extract_document", "lookup_service", "submit_application", "check_status", "book_appointment",
    "register_citizen", "get_my_profile", "create_user", "update_user", "get_citizen",
    "find_citizen_by_national_id", "add_document", "list_documents", "list_expiring_documents",
    "create_service", "start_renewal", "list_applications", "update_application_status",
    "record_payment", "update_payment_status", "update_appointment_status", "list_appointments",
    "assign_task", "list_my_tasks", "update_task_status", "issue_walkin_ticket", "list_walkin_queue",
    "update_walkin_ticket", "list_notifications", "mark_notification_read", "query_audit_log",
    "list_payments", "list_users", "list_citizens", "update_document_status", "list_document_types", "get_renewal_plan",
    # Web-only: deliberately absent from tool_specs/govease.json, so the agent cannot call them.
    "resolve_login", "complete_registration", "create_document_upload", "extract_upload",
    "save_uploaded_document", "cancel_upload", "get_document_url", "prepare_renewal", "verify_supporting_upload",
    # Administration portal (web-only).
    "list_staff", "list_departments", "list_services", "update_service", "list_tasks", "admin_dashboard",
    "admin_report", "get_settings", "update_settings", "list_request_queue", "request_queue_counts",
    "decide_application", "auto_assign", "auto_assign_unassigned", "get_attachment_url",
    # Payments (simulated gateway, web-only).
    "start_payment", "complete_simulated_payment", "get_payment_receipt", "payment_overview",
    # Issuance (web-only).
    "register_issued_document", "submit_external_document", "verify_external_document", "get_upload_url",
    # Administration dashboard analytics (web-only, ADMIN).
    "dashboard_analytics",
    # Process configuration (web-only, ADMIN for changes) and the public catalog (also the agent).
    "create_process", "update_process", "set_process_status", "list_processes", "get_process",
    "list_service_catalog",
    # Walk-in queue (web-only; public_queue needs no sign-in and returns ticket numbers only).
    "call_next_ticket", "recall_ticket", "start_service", "complete_service", "cancel_ticket", "mark_no_show",
    "link_ticket_application", "queue_dashboard", "public_queue", "walkin_report",
    # Staff-assisted submission (web-only, human staff in the Administration Portal).
    "search_citizens", "register_verified_citizen", "start_assisted_session", "end_assisted_session",
    "list_assisted_sessions", "prepare_issuance",
    # Citizen lifecycle (web-only, administrators in the portal; DECEASED needs two authorized people).
    "set_citizen_status", "lifecycle_overview", "request_deceased_status", "request_status_correction",
    "review_lifecycle_case", "list_lifecycle_cases", "close_held_application", "set_lifecycle_authority",
    # AI agent tools (also usable from the portals) and the person's confirmation of agent writes.
    "get_my_documents", "get_expiring_documents", "get_service_requirements", "calculate_renewal_fees",
    "submit_renewal", "get_my_applications", "get_payment_status", "get_document_status", "get_renewal_history",
    "get_admin_statistics", "get_unassigned_requests", "get_staff_workload", "get_walk_in_queue",
    "confirm_agent_action", "cancel_agent_action", "list_agent_actions",
    # Notification centre, preferences and delivery (web-only; the jobs also run from EventBridge Scheduler).
    "mark_all_notifications_read", "unread_notification_count", "get_notification_preferences",
    "update_notification_preferences", "run_notification_job", "notification_overview", "get_notification_delivery",
)

# The tools the AI agent can call through the AgentCore Gateway (tool_specs/govease.json lists exactly
# these). READ tools answer; CONFIRM tools only prepare an action that the person confirms in the portal
# (confirm_agent_action, web sign-in only). Everything else is web-only. The backend still checks the
# caller's role, status and ownership in every tool.
TOOLS = {
    # Original workshop tools.
    "extract_document": "READ", "lookup_service": "READ", "submit_application": "CONFIRM", "check_status": "READ",
    "book_appointment": "CONFIRM", "translate_text": "READ",
    # Citizen assistant.
    "get_my_profile": "READ", "list_service_catalog": "READ", "list_notifications": "READ",
    "get_my_documents": "READ", "get_expiring_documents": "READ", "get_renewal_plan": "READ",
    "get_service_requirements": "READ", "calculate_renewal_fees": "READ", "submit_renewal": "CONFIRM",
    "get_my_applications": "READ", "get_payment_status": "READ", "get_document_status": "READ",
    "get_renewal_history": "READ",
    # Administration assistant (role and department are checked by each tool).
    "get_admin_statistics": "READ", "get_unassigned_requests": "READ", "get_staff_workload": "READ",
    "get_walk_in_queue": "READ",
}
CONFIRM_TOOLS = {name for name, kind in TOOLS.items() if kind == "CONFIRM"}
NO_ACTOR = {"lookup_service", "resolve_login"}
NEEDS_IDENTITY = {"complete_registration"}
LEGACY_TOOLS = {"extract_document", "translate_text", "lookup_service", "list_service_catalog", "submit_application",
                "check_status", "book_appointment"}


def _tool_name(context) -> str:
    # The Gateway passes "<target>___<tool>" in the client context; strip the target prefix.
    raw = context.client_context.custom["bedrockAgentCoreToolName"]
    return raw.split("___")[-1] if "___" in raw else raw.split("__")[-1]


def _actor(repo: Repository, actor_id):
    if not repo.has_records or not actor_id:
        return auth.resolve(None, actor_id)
    return auth.resolve(repo.get("USER", str(actor_id)), actor_id)


def _call(tool: str, args: dict):
    # Two caller channels:
    # - web app: sends the user's Cognito access token; the identity comes from the verified token
    #   and any actor_id in the request is ignored.
    # - agent via Gateway: actor_id is set by the runtime's ActorContextHook from the verified payload.
    token = args.pop("access_token", None)
    actor_id = args.pop("actor_id", None)
    identity = None
    if token is not None:
        identity = identity_mod.verify(token)
        actor_id = identity.sub
    elif tool in NEEDS_IDENTITY:
        raise Unauthenticated("Sign in to complete your registration")
    if tool in PLAIN_TOOLS:
        return PLAIN_TOOLS[tool](**args)
    if tool not in SERVICE_TOOLS:
        return {"error": "UNKNOWN_TOOL", "message": f"Unknown tool {tool}"}
    repo = Repository()
    if tool not in LEGACY_TOOLS and not repo.has_records:
        raise NotConfigured("The records table is not configured. Run scripts/provision_records_table.sh")
    method = getattr(GovEase(repo), tool)
    actor = None if tool in NO_ACTOR else _actor(repo, actor_id)
    if actor is not None and identity is not None:
        actor = dataclasses.replace(actor, channel="WEB")  # a verified person, not the AI agent
    if identity is not None and tool == "register_citizen" and not actor.is_registered:
        # Web self-registration must go through the verified-email path.
        raise Forbidden("Use complete_registration after verifying your email")
    if tool in NO_ACTOR:
        positional = ()
    elif tool in NEEDS_IDENTITY:
        positional = (actor, identity)
    else:
        positional = (actor,)
    try:
        inspect.signature(method).bind(*positional, **args)
    except TypeError as exc:
        return {"error": "VALIDATION_ERROR", "message": f"Invalid arguments for {tool}: {exc}"}
    if identity is None and tool in CONFIRM_TOOLS and actor is not None and actor.is_registered:
        # A write requested by the AI agent waits for the person's confirmation in the portal.
        return GovEase(repo).propose_agent_action(actor, tool, args)
    return method(*positional, **args)


def _scheduled(event) -> bool:
    """EventBridge Scheduler sends {"source": "govease.scheduler", "job": "..."} without a tool name."""
    return isinstance(event, dict) and event.get("source") == "govease.scheduler" and "job" in event


def handler(event, context):
    if _scheduled(event):
        try:
            result = notifications.scheduled_job(GovEase(Repository()), str(event["job"]))
            log.info("scheduled job=%s result=%s", event["job"], result)
            return to_jsonable({"job": event["job"], "result": result})
        except DomainError as exc:
            log.info("scheduled job=%s domain_error=%s", event.get("job"), exc.code)
            return exc.to_dict()
    tool = _tool_name(context)
    args = dict(event or {})
    try:
        return to_jsonable(_call(tool, args))
    except DomainError as exc:
        log.info("tool=%s domain_error=%s", tool, exc.code)
        return exc.to_dict()
    except ClientError as exc:
        log.exception("tool=%s aws_error=%s", tool, exc.response["Error"]["Code"])
        return {"error": "INTERNAL_ERROR", "message": "A backend service call failed. Check the Lambda logs."}
    except Exception:  # noqa: BLE001 - never leak internals to the model
        log.exception("tool=%s unexpected error", tool)
        return {"error": "INTERNAL_ERROR", "message": "Unexpected error. Check the Lambda logs."}
