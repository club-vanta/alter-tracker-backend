"""
Who sees a guest's contact data (phone, Instagram, Telegram) in a response.

Redaction happens when a response schema is serialized, so it covers ORM
objects, model_validate and hand-built responses alike, and never touches
the database. It denies by default: a route that does not run contact_scope
(or contact_scope_user) sends null.
"""

import re
import uuid
from contextvars import ContextVar

from fastapi import Depends

from app.core.deps import (
    OrgAccess,
    RequestPrincipal,
    can_see_contact,
    get_org_access,
    get_org_access_for,
    get_request_principal,
)
from app.models.models import EventType

CONTACT_VISIBLE: ContextVar[bool] = ContextVar("contact_visible", default=False)

# A phone as an event reason carries it: masked, or whole when too short to mask.
_PHONE_IN_REASON = re.compile(r"\+[\d*]{4,}")
# A phone as a person types it in free text: "+54 9 11 5555-1234", "11 5555-1234" (token scopes spec 8.2).
# Bounded so it never starts or ends inside a word, a UUID or a key=value.
# No "/" separator on purpose: a typed date ("23/12/2026") has 8 digits and must stay readable.
_TYPED_PHONE = re.compile(r"(?<![\w-])\+?\(?\d[\d\s().*-]*\d(?![\w-])")
# A typed candidate is a phone from this many digits on: "turno 2 - 3 - 4 - 5" stays.
_TYPED_PHONE_MIN_DIGITS = 8
# What the code writes in reasons and must stay readable: its id=N pairs (at most 9 digits,
# so a typed "id=1155551234" is not protected), UUIDs, and ISO dates and times.
_PROTECTED_IN_REASON = re.compile(
    r"\b(?:mazmo_user_id|guest_id|meetup_id|id)=\d{1,9}(?!\d)"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|(?<![\d-])\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?(?![\d-])",
    re.IGNORECASE,
)
# A Telegram change reason carries the handles whole, with their @.
_TELEGRAM_IN_REASON = re.compile(r"@\w+")
# A merge reason names the absorbed guest's handle after "telegram" (taken or dropped).
_TELEGRAM_IN_MERGE_REASON = re.compile(r"(?i)(telegram(?: dropped:)? )@\w+")


async def contact_scope(
    org_id: uuid.UUID,
    principal: RequestPrincipal = Depends(get_request_principal),
    access: OrgAccess | None = Depends(get_org_access_for),
) -> None:
    """
    Dependency of every org route a user or an API token may call: decide whether this request sees contact data.

    async on purpose: FastAPI runs sync dependencies in a threadpool with a copy
    of the context, so the value would not reach the serialization.
    It reads the request's cached principal and access, so it adds no query.
    A non-member user gets the 403 of get_org_access_for here, before the route's own check.
    A token of another org sees no contact; require_org_access gives it the 403.
    """
    CONTACT_VISIBLE.set(can_see_contact(org_id, principal, access))


async def contact_scope_user(access: OrgAccess = Depends(get_org_access)) -> None:
    """
    contact_scope for the org routes only users may call (only the JWT scheme in OpenAPI).

    It reads the request's cached get_org_access, so it adds no query.
    A non-member gets the 403 of get_org_access here, before the route's own check.
    """
    CONTACT_VISIBLE.set(can_see_contact(access.org_id, RequestPrincipal(user=access.user, token=None), access))


def contact_value[T](value: T | None) -> T | None:
    """The value, or None for who may not see contact data."""
    return value if CONTACT_VISIBLE.get() else None


def redact_phone_in_reason(reason: str | None) -> str | None:
    """
    The reason with any phone number replaced, for who may not see contact data.

    First the phones the code writes (with +, masked or not), then the ones a person
    types, outside the spans the code writes (ids, UUIDs, dates). Only phones: a typed
    @telegram or Instagram stays.
    """
    if reason is None or CONTACT_VISIBLE.get():
        return reason
    reason = _PHONE_IN_REASON.sub("[hidden]", reason)
    parts: list[str] = []
    start = 0
    for protected in _PROTECTED_IN_REASON.finditer(reason):
        parts.extend((_hide_typed_phones(reason[start : protected.start()]), protected.group(0)))
        start = protected.end()
    parts.append(_hide_typed_phones(reason[start:]))
    return "".join(parts)


def _hide_typed_phones(text: str) -> str:
    def hide(candidate: re.Match[str]) -> str:
        digits = sum(char.isdigit() for char in candidate.group(0))
        return "[hidden]" if digits >= _TYPED_PHONE_MIN_DIGITS else candidate.group(0)

    return _TYPED_PHONE.sub(hide, text)


def redact_event_reason(reason: str | None, event_type: str) -> str | None:
    """
    An event's reason for who may not see contact data: without phones, nor
    the Telegram handles of a Telegram change or a merge.
    """
    reason = redact_phone_in_reason(reason)
    if reason is None or CONTACT_VISIBLE.get():
        return reason
    if event_type == EventType.GUEST_TELEGRAM_CHANGED:
        return _TELEGRAM_IN_REASON.sub("[hidden]", reason)
    if event_type == EventType.GUESTS_MERGED:
        return _TELEGRAM_IN_MERGE_REASON.sub(r"\1[hidden]", reason)
    return reason
