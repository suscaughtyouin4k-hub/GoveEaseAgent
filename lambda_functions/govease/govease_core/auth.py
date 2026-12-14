"""Actor resolution and role checks.

The actor id is set by the agent runtime (ActorContextHook) from the verified
payload, never by the model. A missing user record means GUEST.
"""
from dataclasses import dataclass

from .common import Forbidden

# STAFF_AGENT is a human renewal-centre employee, not the GovEase AI agent.
CITIZEN, ADMIN, STAFF_AGENT, GUEST = "CITIZEN", "ADMIN", "STAFF_AGENT", "GUEST"
STAFF_ROLES = (ADMIN, STAFF_AGENT)


@dataclass(frozen=True)
class Actor:
    actor_id: str
    role: str
    citizen_id: str | None = None
    status: str = "ACTIVE"
    department: str | None = None  # staff only: the renewal centre department they work in
    # WEB: a person signed in to a portal (token verified). AGENT: the AI assistant through the Gateway.
    channel: str = "AGENT"

    @property
    def is_human_staff(self) -> bool:
        """An active ADMIN or STAFF_AGENT acting in person through a portal, never through the AI agent."""
        return self.is_staff and self.channel == "WEB" and self.status == "ACTIVE"

    @property
    def is_registered(self) -> bool:
        return self.role != GUEST

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES

    @property
    def is_admin(self) -> bool:
        return self.role == ADMIN

    @property
    def recipient_keys(self) -> list:
        keys = [f"USER#{self.actor_id}"]
        if self.citizen_id:
            keys.append(f"CITIZEN#{self.citizen_id}")
        return keys


def resolve(user_item: dict | None, actor_id: str | None) -> Actor:
    actor_id = str(actor_id or "anonymous")
    if not user_item:
        return Actor(actor_id=actor_id, role=GUEST)
    return Actor(actor_id=actor_id, role=user_item.get("role", CITIZEN),
                 citizen_id=user_item.get("citizen_id"), status=user_item.get("status", "ACTIVE"),
                 department=user_item.get("department"))


def require_human_staff(actor: Actor, *roles: str) -> None:
    """Official decisions: only authorized people in the Administration Portal, never the AI agent."""
    require_role(actor, *(roles or STAFF_ROLES))
    if actor.channel != "WEB":
        raise Forbidden("Only authorized renewal-centre staff can do this, in the Administration Portal. "
                        "The AI assistant cannot approve, reject, request corrections, assign work or confirm payments")


def require_active(actor: Actor) -> None:
    if not actor.is_registered:
        raise Forbidden("Register first with register_citizen, or ask an administrator for an account")
    if actor.status != "ACTIVE":
        raise Forbidden("This account is disabled")


def require_role(actor: Actor, *roles: str) -> None:
    require_active(actor)
    if actor.role not in roles:
        raise Forbidden(f"This action requires one of the roles: {', '.join(roles)}")


def require_citizen_access(actor: Actor, citizen_id: str | None) -> None:
    """Staff may access any citizen; a citizen only their own records."""
    require_active(actor)
    if actor.is_staff:
        return
    if not actor.citizen_id or citizen_id != actor.citizen_id:
        raise Forbidden("You can only access your own records")
