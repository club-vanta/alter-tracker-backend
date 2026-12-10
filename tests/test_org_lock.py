"""
Per-organization advisory lock (app.services.org_lock).

The test session runs inside one transaction that is rolled back at the end,
so a lock it takes is held until the test finishes. A second connection
from test_engine plays the concurrent request.
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session

from app.models.models import Organization
from app.services.org_lock import lock_org, org_lock_key
from tests.conftest import make_org, test_engine

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


def test_org_lock_key_is_a_signed_int64():
    """WHY: pg_advisory_xact_lock takes a bigint; a key out of range fails at runtime."""
    top = uuid.UUID(int=2**128 - 1)
    other = uuid.UUID("0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")

    for org_id in (top, other):
        key = org_lock_key(org_id)
        assert INT64_MIN <= key <= INT64_MAX
        assert org_lock_key(org_id) == key
    assert org_lock_key(top) != org_lock_key(other)


def test_lock_org_blocks_another_connection(session: Session, org: Organization):
    """WHY: The lock must stop a concurrent transaction of the same org, and only of that org."""
    other_org = make_org(session, name="Other Org", slug="other-org-lock")

    lock_org(session, org.id)

    conn = test_engine.connect()
    try:
        same = conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)}).scalar()
        other = conn.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": org_lock_key(other_org.id)}
        ).scalar()
    finally:
        conn.rollback()
        conn.close()

    assert same is False
    assert other is True
