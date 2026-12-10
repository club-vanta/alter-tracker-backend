"""
API tokens router

GET /api-tokens/verify  -> whether the calling API token is valid (for integrations)
"""

import structlog
from fastapi import APIRouter, Depends

from app.core.deps import get_token_principal
from app.openapi_examples.api_tokens_examples import VERIFY_API_TOKEN_RESPONSES
from app.schemas import ApiTokenVerifyResponse
from app.services.api_tokens import TokenPrincipal

log = structlog.get_logger(__name__)
router = APIRouter(tags=["api-tokens"])


@router.get(
    "/api-tokens/verify",
    response_model=ApiTokenVerifyResponse,
    summary="Check that the calling API token is valid",
    responses=VERIFY_API_TOKEN_RESPONSES,
)
async def verify_api_token(
    _principal: TokenPrincipal = Depends(get_token_principal),
) -> ApiTokenVerifyResponse:
    """
    Answer 200 if the Authorization: Bearer API token is valid, 401 if not.

    Says nothing else about the token or its org: the Worker uses it only to
    check its own configuration.
    """
    return ApiTokenVerifyResponse(status="active")
