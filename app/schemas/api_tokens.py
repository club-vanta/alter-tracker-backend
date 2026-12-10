"""Schemas of org API tokens."""

from typing import Literal

from pydantic import BaseModel


class ApiTokenVerifyResponse(BaseModel):
    """Answer of GET /api-tokens/verify: the token is valid, and nothing else."""

    status: Literal["active"]
