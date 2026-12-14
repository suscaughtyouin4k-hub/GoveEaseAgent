"""Bind every Gateway tool call to the verified caller.

The web UI sends actor_id (the Cognito sub it verified) in the runtime payload.
The model must never choose the identity the backend authorizes, so this value
replaces any actor_id the model put into tool arguments.
"""


def apply_actor(tool_use: dict, actor_id: str | None) -> dict:
    """Set tool_use["input"]["actor_id"] in place and return the tool_use."""
    tool_input = tool_use.get("input")
    if not isinstance(tool_input, dict):
        tool_input = {}
        tool_use["input"] = tool_input
    tool_input.pop("actor_id", None)
    # Tokens never travel through the agent; drop any the model tries to supply.
    tool_input.pop("access_token", None)
    if actor_id:
        tool_input["actor_id"] = str(actor_id)
    return tool_use
