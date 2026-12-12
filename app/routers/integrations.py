"""
Integrations router (API token only, never a user's JWT)

POST /integrations/registrations  -> request to go to the org's next open alter (202, no body)
"""

from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import require_token_permission
from app.models.models import ApiTokenPermission
from app.openapi_examples.registrations_examples import (
    CREATE_REGISTRATION_REQUEST_EXAMPLES,
    CREATE_REGISTRATION_RESPONSES,
)
from app.schemas import RegistrationCreateRequest
from app.services.api_tokens import TokenPrincipal
from app.services.phone import InvalidPhoneError, mask_phone, normalize_phone
from app.services.registrations import RegistrationClosedError, create_registration_request
from app.services.telegram import InvalidTelegramError, mask_telegram, normalize_telegram

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/integrations", tags=["integrations"])


@router.post(
    "/registrations",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    summary="Request to go to the next open alter (website form)",
    responses=CREATE_REGISTRATION_RESPONSES,
)
async def create_registration(
    payload: Annotated[RegistrationCreateRequest, Body(openapi_examples=CREATE_REGISTRATION_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    principal: TokenPrincipal = Depends(require_token_permission(ApiTokenPermission.REGISTRATIONS_CREATE)),
) -> Response:
    """
    Store a pending request for staff of the token's org to review.

    Every valid request answers 202 with no body: a number that already
    asked, is banned or is already going gets the same answer, so the form
    reveals nothing (staff see it as signals). 409 {"detail":
    "registration_closed"} if meetup_id is not the org's next open alter
    (it changed, started, was finalized, or is not of this org). 422
    {"detail": "invalid_phone"} if the number is not usable, then 422
    {"detail": "invalid_telegram"} if the handle breaks Telegram's rules
    (a-z, 0-9 and _, 5 to 32 characters, after removing @ or a t.me link).
    """
    try:
        phone = normalize_phone(payload.phone)
    except InvalidPhoneError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid_phone") from None
    try:
        telegram = normalize_telegram(payload.telegram_username)
    except InvalidTelegramError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid_telegram") from None

    try:
        created = create_registration_request(
            session,
            principal=principal,
            meetup_id=payload.meetup_id,
            phone=phone,
            telegram_username=telegram,
            alias=payload.alias,
            referred_by=payload.referred_by,
            now=datetime.now(UTC),
        )
    except RegistrationClosedError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="registration_closed") from None
    session.commit()

    log.info(
        "Registration request received",
        org_id=str(principal.org_id),
        token_id=str(principal.token_id),
        meetup_id=str(payload.meetup_id),
        phone=mask_phone(phone),
        telegram=mask_telegram(telegram),
        created=created,
    )
    return Response(status_code=status.HTTP_202_ACCEPTED)
