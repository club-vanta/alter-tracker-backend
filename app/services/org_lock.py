"""
Per-organization advisory lock.

Writes that decide which guest a person is (the meetup sync, a phone change,
a guest merge, the approval of a registration request) serialize on one
Postgres advisory lock per org, so two of them never interleave and leave
duplicate guests or RSVPs behind.

The lock is transaction-scoped (pg_advisory_xact_lock): Postgres releases it
at commit or rollback. Never a session-level lock: Session(engine) returns
its connection to the pool on every commit, and a session lock would stay
with that pooled connection.
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session


def org_lock_key(org_id: uuid.UUID) -> int:
    """The org's advisory lock key: its first 8 bytes as a signed int64 (Postgres bigint)."""
    return int.from_bytes(org_id.bytes[:8], "big", signed=True)


def lock_org(session: Session, org_id: uuid.UUID) -> None:
    """Wait for the org's advisory lock; it is held until the session's transaction ends."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org_id)})
