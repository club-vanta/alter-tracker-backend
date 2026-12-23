"""
Creating and changing the API tokens of an organization, with their rules and audit events.

Rules (token scopes spec 4.3, 5.2, 8.1, 8.2 and 13.2):

- requires hold on the effective permissions; registrations:create goes alone.
- A token with contact:* expires, at most CONTACT_MAX_DAYS from now.
- not_before is before expires_at.
- The creator cap: every key granted needs its creator_needs in the editor's permissions.
  A roll, a reactivation or a loosened restriction puts every key back in use, so it
  checks them all. Removing a key, a rename or a disable never checks the cap.
- At most MAX_TOKENS_PER_ORG tokens that are not deleted, counted under lock_org.

The cross-field rules run on the resulting token: a PATCH is partial, and a token could
otherwise drop its expiry with {"expires_at": null} while it keeps contact:read.
A rename or a disable alone skips them: stopping a compromised token always works.

Every function adds to the caller's transaction and never commits; the change and its
EventLog are committed together by the router. Each checks everything before it changes
anything, so a rejected write leaves nothing pending in the session.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlmodel import Session, col, select

from app.core.permissions import OrgPermission
from app.core.permissions import in_catalog_order as in_role_catalog_order
from app.core.token_permissions import (
    CONTACT_MAX_DAYS,
    CONTACT_PERMISSIONS,
    MAX_TOKENS_PER_ORG,
    TOKEN_PERMISSIONS,
    ApiTokenPermission,
    dropped_permissions,
    effective_permissions,
    implied_read,
    in_catalog_order,
    normalize_permissions,
)
from app.models.models import ApiTokenStatus, EventLog, EventType, OrgApiToken
from app.services.api_tokens import generate_secret, hash_secret
from app.services.org_lock import lock_org

_REASON_MAX = 500
# Longer permission lists name the first keys and "and N more" (spec 11).
_PERMISSIONS_TEXT_MAX = 300


class InvalidTokenError(Exception):
    """The token breaks a rule of the catalog or of its restrictions (422)."""


class CreatorCapError(Exception):
    """The change would give the token something the editor lacks (403)."""


class TokenLimitError(Exception):
    """The org already has MAX_TOKENS_PER_ORG tokens (409)."""


@dataclass(frozen=True)
class TokenSettings:
    """What a token is allowed: its stored permissions and its restrictions."""

    permissions: list[ApiTokenPermission]
    not_before: datetime | None = None
    expires_at: datetime | None = None
    ip_in: list[str] = field(default_factory=list[str])
    ip_not_in: list[str] = field(default_factory=list[str])


@dataclass(frozen=True)
class TokenChanges:
    """
    The fields a PATCH sent (sent) and their values. ip_filter in sent means both lists.

    name, status, permissions and the lists are never None when sent: the schema rejects null.
    """

    sent: frozenset[str]
    name: str | None = None
    status: str | None = None
    permissions: list[ApiTokenPermission] | None = None
    not_before: datetime | None = None
    expires_at: datetime | None = None
    ip_in: list[str] | None = None
    ip_not_in: list[str] | None = None


# -- Texts -----------------------------------------------------------------------


def _when(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


def _names(permissions: Iterable[str]) -> str:
    """The keys, comma separated, cut to the first ones and "and N more" past _PERMISSIONS_TEXT_MAX."""
    keys = list(permissions)
    text = ""
    for shown, key in enumerate(keys):
        candidate = key if not text else f"{text}, {key}"
        if len(candidate) > _PERMISSIONS_TEXT_MAX:
            return f"{text} and {len(keys) - shown} more"
        text = candidate
    return text


def _ip_summary(ip_in: Sequence[str], ip_not_in: Sequence[str]) -> str:
    # Never the IPs themselves: anyone with events:view_all reads the reason.
    if not ip_in and not ip_not_in:
        return "no ip filter"
    return f"ip filter {len(ip_in)} in, {len(ip_not_in)} not_in"


def token_event(event_type: EventType, token: OrgApiToken, actor_id: int | None, what: str) -> EventLog:
    """The audit event of a token change. Never the secret, the hash or the IPs."""
    return EventLog(
        event_type=event_type,
        org_id=token.org_id,
        actor_id=actor_id,
        reason=f"API token '{token.name[:100]}' (id={token.id}) {what}"[:_REASON_MAX],
    )


# -- Rules -----------------------------------------------------------------------


def check_creator_cap(
    permissions: Iterable[ApiTokenPermission], editor: frozenset[OrgPermission], org_id: uuid.UUID
) -> None:
    """403 unless the editor has the creator_needs of every key (spec 8.1 rule 3)."""
    for permission in in_catalog_order(permissions):
        missing = in_role_catalog_order(TOKEN_PERMISSIONS[permission].creator_needs - editor)
        if missing:
            raise CreatorCapError(
                f"Cannot grant '{permission}': you lack '{missing[0]}' in organization {org_id}. "
                "Ask an organization admin to create this token."
            )


def check_token_rules(settings: TokenSettings, now: datetime, action: str) -> None:
    """422 unless the token meets the rules that cross fields (spec 4.3, 8.2, 9.2), as it would be stored."""
    keys = [permission.value for permission in settings.permissions]
    if ApiTokenPermission.REGISTRATIONS_CREATE in settings.permissions and len(settings.permissions) > 1:
        raise InvalidTokenError(
            f"Cannot {action}: 'registrations:create' cannot be combined with other permissions. "
            "Create a separate token for the website's form."
        )
    dropped = dropped_permissions(keys)
    if dropped:
        effective = effective_permissions(keys)
        permission = ApiTokenPermission(dropped[0])
        missing = [p.value for p in in_catalog_order(TOKEN_PERMISSIONS[permission].requires - effective)]
        raise InvalidTokenError(
            f"Cannot {action}: '{permission}' requires {', '.join(repr(m) for m in missing)}. "
            f"Add {'it' if len(missing) == 1 else 'them'}, or remove '{permission}'."
        )
    if CONTACT_PERMISSIONS & effective_permissions(keys):
        latest = now + timedelta(days=CONTACT_MAX_DAYS)
        if settings.expires_at is None or settings.expires_at > latest:
            raise InvalidTokenError(
                f"Cannot {action}: a token with contact:read or contact:edit must expire within "
                f"{CONTACT_MAX_DAYS} days (by {_when(latest)}). Set expires_at, or remove the contact permissions."
            )
    if settings.not_before is not None and settings.expires_at is not None:
        if settings.not_before >= settings.expires_at:
            raise InvalidTokenError(
                f"Cannot {action}: not_before ({_when(settings.not_before)}) must be before "
                f"expires_at ({_when(settings.expires_at)}). Move one of them."
            )


def _loosens(old: OrgApiToken, new: TokenSettings, reactivates: bool) -> bool:
    """
    Whether the change puts back in use something the token could not do before (spec 8.1 rule 6).

    Tightening is only: not_in grows (or stays) and in stays, or shrinks without emptying.
    Ranges compare as normalized text, not by containment: replacing a range by a narrower
    one counts as loosening, which only asks for the cap.
    """
    if reactivates:
        return True
    if old.not_before is not None and (new.not_before is None or new.not_before < old.not_before):
        return True
    if new.expires_at is None and old.expires_at is not None:
        return True
    if new.expires_at is not None and old.expires_at is not None and new.expires_at > old.expires_at:
        return True
    old_in, new_in = set(old.ip_in), set(new.ip_in)
    in_tightened = new_in == old_in or (bool(old_in) and bool(new_in) and new_in <= old_in)
    return not (in_tightened and set(new.ip_not_in) >= set(old.ip_not_in))


# -- Writes ----------------------------------------------------------------------


def create_token(
    session: Session,
    *,
    org_id: uuid.UUID,
    name: str,
    settings: TokenSettings,
    editor: frozenset[OrgPermission],
    actor_id: int,
    now: datetime,
) -> tuple[OrgApiToken, str]:
    """A new token and its secret, with EventLog(API_TOKEN_CREATED). Takes lock_org for the token limit."""
    stored = normalize_permissions(settings.permissions)
    settings = TokenSettings(stored, settings.not_before, settings.expires_at, settings.ip_in, settings.ip_not_in)
    check_token_rules(settings, now, "create API token")
    check_creator_cap(stored, editor, org_id)

    lock_org(session, org_id)
    count = session.exec(
        select(func.count())
        .select_from(OrgApiToken)
        .where(col(OrgApiToken.org_id) == org_id, col(OrgApiToken.status) != ApiTokenStatus.DELETED.value)
    ).one()
    if count >= MAX_TOKENS_PER_ORG:
        raise TokenLimitError(
            f"Cannot create API token: organization {org_id} already has {count} tokens, "
            f"the most it can have ({MAX_TOKENS_PER_ORG}). Delete a token it no longer uses first."
        )

    secret = generate_secret()
    token = OrgApiToken(
        org_id=org_id,
        name=name,
        permissions=[permission.value for permission in stored],
        not_before=settings.not_before,
        expires_at=settings.expires_at,
        ip_in=list(settings.ip_in),
        ip_not_in=list(settings.ip_not_in),
        secret_hash=hash_secret(secret),
        created_by_id=actor_id,
    )
    parts = [f"created with {_names(token.permissions)}"]
    if token.not_before is not None:
        parts.append(f"not_before {_when(token.not_before)}")
    if token.expires_at is not None:
        parts.append(f"expires {_when(token.expires_at)}")
    parts.append(_ip_summary(token.ip_in, token.ip_not_in))
    session.add(token)
    session.add(token_event(EventType.API_TOKEN_CREATED, token, actor_id, "; ".join(parts)))
    return token, secret


def update_token(
    session: Session,
    token: OrgApiToken,
    changes: TokenChanges,
    *,
    editor: frozenset[OrgPermission],
    actor_id: int,
    now: datetime,
) -> list[str]:
    """
    Apply a PATCH to token (loaded FOR UPDATE by the caller) and add EventLog(API_TOKEN_UPDATED).

    Returns what changed, for the log; empty when nothing did (no event).
    """
    sent = changes.sent
    name = changes.name if "name" in sent and changes.name is not None else token.name
    status = changes.status if "status" in sent and changes.status is not None else token.status
    old_keys = list(token.permissions)
    if "permissions" in sent and changes.permissions is not None:
        new_permissions = normalize_permissions(changes.permissions)
        new_keys = [permission.value for permission in new_permissions]
    else:
        # Kept as stored, unknown keys included: only a PATCH of permissions rewrites them.
        new_permissions = [ApiTokenPermission(key) for key in old_keys if key in ApiTokenPermission]
        new_keys = old_keys
    if "ip_filter" in sent and changes.ip_in is not None and changes.ip_not_in is not None:
        ip_in, ip_not_in = list(changes.ip_in), list(changes.ip_not_in)
    else:
        ip_in, ip_not_in = list(token.ip_in), list(token.ip_not_in)
    result = TokenSettings(
        permissions=new_permissions,
        not_before=changes.not_before if "not_before" in sent else token.not_before,
        expires_at=changes.expires_at if "expires_at" in sent else token.expires_at,
        ip_in=ip_in,
        ip_not_in=ip_not_in,
    )

    granted = [key for key in new_keys if key not in old_keys]
    # A read now covered by a granted edit is not lost: the event does not call it revoked.
    covered = {read.value for key in new_permissions if (read := implied_read(key)) is not None}
    revoked = [key for key in old_keys if key not in new_keys and key not in covered]
    restrictions_changed = (
        result.not_before != token.not_before
        or result.expires_at != token.expires_at
        or result.ip_in != list(token.ip_in)
        or result.ip_not_in != list(token.ip_not_in)
    )
    reactivates = status == ApiTokenStatus.ACTIVE.value and token.status != ApiTokenStatus.ACTIVE.value

    if granted or revoked or restrictions_changed or reactivates:
        check_token_rules(result, now, f"update API token {token.id}")
    if _loosens(token, result, reactivates):
        check_creator_cap(new_permissions, editor, token.org_id)
    else:
        # What the change puts in use: a stored key whose requires were missing comes alive too.
        gained = effective_permissions(new_keys) - effective_permissions(old_keys)
        check_creator_cap(gained, editor, token.org_id)

    parts: list[str] = []
    if name != token.name:
        parts.append("renamed")
    if status != token.status:
        parts.append(f"status {status}")
    if granted:
        parts.append(f"granted {_names(granted)}")
    if revoked:
        parts.append(f"revoked {_names(revoked)}")
    if result.not_before != token.not_before:
        parts.append(f"not_before {_when(result.not_before) if result.not_before else 'removed'}")
    if result.expires_at != token.expires_at:
        parts.append(f"expires {_when(result.expires_at) if result.expires_at else 'removed'}")
    if result.ip_in != list(token.ip_in) or result.ip_not_in != list(token.ip_not_in):
        parts.append(f"ip filter changed ({_ip_summary(result.ip_in, result.ip_not_in)})")
    if not parts:
        return []

    token.name = name
    token.status = status
    token.permissions = new_keys
    token.not_before = result.not_before
    token.expires_at = result.expires_at
    token.ip_in = result.ip_in
    token.ip_not_in = result.ip_not_in
    session.add(token)
    session.add(token_event(EventType.API_TOKEN_UPDATED, token, actor_id, f"updated: {'; '.join(parts)}"))
    return parts


def roll_token(
    session: Session,
    token: OrgApiToken,
    *,
    grace_seconds: int,
    editor: frozenset[OrgPermission],
    actor_id: int,
    now: datetime,
) -> str:
    """
    Give token a new secret and return it, with EventLog(API_TOKEN_ROLLED).

    The current secret keeps working for grace_seconds (0 kills it at once); only one previous
    secret is kept. A new secret puts every key back in use: the cap checks them all.
    """
    check_creator_cap(effective_permissions(token.permissions), editor, token.org_id)
    secret = generate_secret()
    if grace_seconds > 0:
        token.prev_secret_hash = token.secret_hash
        token.prev_expires_at = now + timedelta(seconds=grace_seconds)
    else:
        token.prev_secret_hash = None
        token.prev_expires_at = None
    token.secret_hash = hash_secret(secret)
    session.add(token)
    session.add(
        token_event(EventType.API_TOKEN_ROLLED, token, actor_id, f"rolled, old secret valid for {grace_seconds}s")
    )
    return secret
