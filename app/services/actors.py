"""
Who did an action: a user or an API token, never both (token scopes spec 6.4).

Every column that records an actor has a user sibling and a token sibling
(for example banned_by_id and banned_by_token_id, or EventLog's actor_id and
actor_token_id). ActorRef carries both, so a write never names a user and a
token at once. Routes build it with OrgActor.actor_ref() (app/core/deps.py).
"""

import uuid
from dataclasses import dataclass
from typing import TypedDict


class EventActorFields(TypedDict):
    actor_id: int | None
    actor_token_id: uuid.UUID | None


@dataclass(frozen=True)
class ActorRef:
    """The user id or the API token id of whoever acts. Exactly one is set."""

    user_id: int | None
    token_id: uuid.UUID | None

    def __post_init__(self) -> None:
        if (self.user_id is None) == (self.token_id is None):
            raise ValueError(
                f"Cannot build an actor: exactly one of user_id ({self.user_id}) and token_id "
                f"({self.token_id}) must be set. Build it with OrgActor.actor_ref()."
            )

    def event_fields(self) -> EventActorFields:
        """The actor columns of an EventLog: EventLog(**actor.event_fields(), ...)."""
        return {"actor_id": self.user_id, "actor_token_id": self.token_id}
