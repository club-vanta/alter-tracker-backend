"""
The pieces that let an org route take a user or an API token (token scopes spec 6.2 to 6.4):
RequestPrincipal, OrgActor, ActorRef, can_see_contact and require_org_access.
"""

import uuid

import pytest
from sqlmodel import Session

from app.core.deps import OrgActor, RequestPrincipal, can_see_contact, require_org_access, resolve_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission, effective_permissions
from app.models.models import Organization, OrgRole
from app.services.actors import ActorRef
from app.services.api_tokens import TokenPrincipal
from tests.conftest import make_org, make_org_member, make_user

ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
TOKEN_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _token(org_id: uuid.UUID = ORG_ID, *stored: str) -> TokenPrincipal:
    return TokenPrincipal(token_id=TOKEN_ID, org_id=org_id, name="Puerta", permissions=effective_permissions(stored))


# -- ActorRef --


@pytest.mark.parametrize(("user_id", "token_id"), [(None, None), (7, TOKEN_ID)])
def test_actor_ref_needs_exactly_one_actor(user_id: int | None, token_id: uuid.UUID | None):
    """
    Verify that an ActorRef with no actor, or with a user and a token, raises ValueError.

    WHY: a row naming a user and a token at once would break the CHECK of each actor pair (spec 5.3).
    """
    with pytest.raises(ValueError, match="exactly one of user_id"):
        ActorRef(user_id=user_id, token_id=token_id)


def test_actor_ref_event_fields_name_the_token():
    """
    Verify that a token's ActorRef fills actor_token_id and leaves actor_id null.

    WHY: an EventLog written by a token carries actor_token_id and actor_id NULL (spec 11).
    """
    assert ActorRef(user_id=None, token_id=TOKEN_ID).event_fields() == {"actor_id": None, "actor_token_id": TOKEN_ID}
    assert ActorRef(user_id=7, token_id=None).event_fields() == {"actor_id": 7, "actor_token_id": None}


# -- RequestPrincipal and OrgActor --


def test_request_principal_needs_exactly_one_caller(session: Session):
    """
    Verify that a RequestPrincipal with no caller, or with a user and a token, raises ValueError.

    WHY: every decision branches on which one is set; both would let a token borrow a user's access.
    """
    user = make_user(session, username="door")

    with pytest.raises(ValueError, match="exactly one of user and token"):
        RequestPrincipal(user=None, token=None)
    with pytest.raises(ValueError, match="exactly one of user and token"):
        RequestPrincipal(user=user, token=_token())


def test_org_actor_of_a_token_logs_and_records_the_token():
    """
    Verify that a token's OrgActor gives its id and name to the logs and its id to the actor columns.

    WHY: logs and the audit trail must say which integration acted (spec 11 and 12).
    """
    actor = OrgActor(org_id=ORG_ID, user=None, token=_token(), access=None)

    assert actor.log_fields("admin") == {"token_id": str(TOKEN_ID), "token_name": "Puerta"}
    assert actor.actor_ref() == ActorRef(user_id=None, token_id=TOKEN_ID)


def test_org_actor_of_a_user_logs_under_the_routes_key(session: Session, org: Organization):
    """
    Verify that a user's OrgActor logs the username under the key the route passes.

    WHY: OCI Logging queries filter on admin= and staff=; a token must not change the user logs (spec 12).
    """
    user = make_user(session, username="boss")
    make_org_member(session, org=org, user=user, role=OrgRole.ADMIN)
    actor = OrgActor(org_id=org.id, user=user, token=None, access=resolve_org_access(session, user, org.id))

    assert actor.log_fields("admin") == {"admin": "boss"}
    assert actor.actor_ref() == ActorRef(user_id=user.id, token_id=None)


# -- can_see_contact for a token --


@pytest.mark.parametrize(
    ("org_id", "stored", "expected"),
    [
        (ORG_ID, ("contact:read",), True),
        (ORG_ID, ("contact:edit", "guests:edit"), True),
        (ORG_ID, ("guests:read", "bans:read", "events:read", "stats:read"), False),
        # contact:edit without guests:edit is dropped, and with it the contact:read it implies (spec 4.3).
        (ORG_ID, ("contact:edit",), False),
        (uuid.UUID("33333333-3333-3333-3333-333333333333"), ("contact:read",), False),
    ],
    ids=["contact-read", "contact-edit", "no-contact", "dropped-edit", "other-org"],
)
def test_can_see_contact_for_a_token(org_id: uuid.UUID, stored: tuple[str, ...], expected: bool):
    """
    Verify that a token sees contact only with contact:read in its effective permissions, and only in its org.

    WHY: contact denies by default; a token without contact:read must read null, like a STAFF (spec 8.2).
    """
    principal = RequestPrincipal(user=None, token=_token(org_id, *stored))

    assert can_see_contact(ORG_ID, principal, None) is expected


def test_can_see_contact_for_a_user_needs_the_access_of_that_org(session: Session, org: Organization):
    """
    Verify that an admin's access to one org shows no contact of another org.

    WHY: the access must be the one of the org of the request; a mixed-up access would leak contact.
    """
    boss = make_user(session, username="boss")
    make_org_member(session, org=org, user=boss, role=OrgRole.ADMIN)
    other = make_org(session, name="Otra", slug="otra")
    principal = RequestPrincipal(user=boss, token=None)

    assert can_see_contact(org.id, principal, resolve_org_access(session, boss, org.id)) is True
    assert can_see_contact(other.id, principal, resolve_org_access(session, boss, org.id)) is False
    assert can_see_contact(org.id, principal, None) is False


# -- require_org_access --


def test_require_org_access_is_one_object_per_combination():
    """
    Verify that require_org_access returns the same object for the same arguments and another for others.

    WHY: FastAPI caches dependencies by object; one per combination keeps one check
    per request and a stable openapi.json.
    """
    first = require_org_access(OrgPermission.GUESTS_BAN, ApiTokenPermission.BANS_EDIT)

    assert require_org_access(OrgPermission.GUESTS_BAN, ApiTokenPermission.BANS_EDIT) is first
    assert require_org_access(OrgPermission.GUESTS_BAN, ApiTokenPermission.BANS_EDIT, external=1) is not first
    assert (first.user_permission, first.token_permission, first.external) == (
        OrgPermission.GUESTS_BAN,
        ApiTokenPermission.BANS_EDIT,
        0,
    )
