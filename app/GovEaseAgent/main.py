import os
from datetime import datetime, timezone

from bedrock_agentcore.identity.auth import requires_access_token
from bedrock_agentcore.memory.integrations.strands.config import AgentCoreMemoryConfig
from bedrock_agentcore.memory.integrations.strands.session_manager import AgentCoreMemorySessionManager
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient

from actor_context import apply_actor
from prompts import build_content, system_prompt

REGION = "us-west-2"
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5-5")
# Injected by the AgentCore CLI at deploy time.
GATEWAY_URL = os.environ.get("AGENTCORE_GATEWAY_WORKSHOP_GATEWAY_URL", "")
CREDENTIAL = os.environ.get("CREDENTIAL_WORKSHOP_GATEWAY_OAUTH_NAME", "workshop-gateway-oauth")
MEMORY_ID = os.environ.get("MEMORY_GOVEASE_MEMORY_ID", "")
# Set by setup.sh in agentcore.json envVars.
SCOPE = os.environ.get("GATEWAY_SCOPE", "workshop-gateway/invoke")

model = BedrockModel(model_id=MODEL_ID, region_name=REGION)


class ActorContextHook(HookProvider):
    """Overwrite actor_id in every tool call with the caller from the runtime payload."""

    def __init__(self, actor_id):
        self.actor_id = actor_id

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeToolCallEvent, self._before_tool)

    def _before_tool(self, event: BeforeToolCallEvent) -> None:
        apply_actor(event.tool_use, self.actor_id)


@requires_access_token(provider_name=CREDENTIAL, scopes=[SCOPE], auth_flow="M2M")
def _gateway_token(*, access_token: str = "") -> str:
    """Gateway bearer token from AgentCore Identity: no client secret in code or environment."""
    return access_token


def _session_manager(payload, context):
    """Per-user memory: actor_id comes from the caller, the session from the runtime."""
    if not MEMORY_ID:
        return None
    actor_id = str(payload.get("actor_id") or "anonymous")
    session_id = getattr(context, "session_id", None) or str(payload.get("session_id") or "default-session")
    return AgentCoreMemorySessionManager(
        AgentCoreMemoryConfig(memory_id=MEMORY_ID, session_id=session_id, actor_id=actor_id),
        region_name=REGION,
    )


def run_agent(payload, context, content, local_tools=()):
    today = datetime.now(timezone.utc).strftime("%A, %d %B %Y")
    # mode chooses the instructions only (Citizen Portal or Administration Portal); the backend decides
    # what the verified user may see or do.
    mode = "admin" if payload.get("mode") == "admin" else "citizen"
    kwargs = {"model": model, "system_prompt": system_prompt(mode, payload.get("language"), today),
              "tools": list(local_tools),
              "hooks": [ActorContextHook(payload.get("actor_id"))]}
    session_manager = _session_manager(payload, context)
    if session_manager:
        kwargs["session_manager"] = session_manager
    if not GATEWAY_URL:
        return str(Agent(**kwargs)(content))
    gateway = MCPClient(url=GATEWAY_URL, headers={"Authorization": f"Bearer {_gateway_token()}"})
    with gateway:
        kwargs["tools"] = kwargs["tools"] + gateway.list_tools_sync()
        return str(Agent(**kwargs)(content))


app = BedrockAgentCoreApp()


@app.entrypoint
def handler(payload, context):
    return run_agent(payload, context, build_content(payload), local_tools=())


if __name__ == "__main__":
    app.run()
