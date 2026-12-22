"""
Helpers for the migration tests.

The test database is built with create_all, so it always has the shape of
the latest models. A test of migration NNNN first runs the downgrade() of
every later migration to get back to the schema right after NNNN, and
runs their upgrade() again when it needs the latest shape.

A test that seeds data after run_downgrades_after("NNNN") with NNNN older than
0035 runs on the schema before org roles: make_org and make_org_member need
org_roles, so it seeds orgs and members with the *_pre_roles helpers.
"""

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlmodel import Session

from app.models.models import Organization, OrgRole, User

VERSIONS_DIR = Path(__file__).parent.parent / "alembic" / "versions"


def load_migration(revision: str) -> ModuleType:
    """Import alembic/versions/{revision}_*.py as a module."""
    matches = sorted(VERSIONS_DIR.glob(f"{revision}_*.py"))
    assert len(matches) == 1, f"Expected one migration file for revision {revision}, found {matches}"
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", matches[0])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def revisions_after(revision: str) -> list[str]:
    """The NNNN prefixes of the migrations newer than revision, oldest first."""
    prefixes = {path.name.split("_", 1)[0] for path in VERSIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.py")}
    return sorted(prefix for prefix in prefixes if int(prefix) > int(revision))


def run_downgrades_after(session: Session, revision: str) -> None:
    """Run downgrade() of every migration newer than revision, newest first."""
    with Operations.context(MigrationContext.configure(session.connection())):
        for later in reversed(revisions_after(revision)):
            load_migration(later).downgrade()


def run_upgrades_after(session: Session, revision: str) -> None:
    """Run upgrade() of every migration newer than revision, oldest first."""
    with Operations.context(MigrationContext.configure(session.connection())):
        for later in revisions_after(revision):
            load_migration(later).upgrade()


def make_org_pre_roles(session: Session, *, name: str, slug: str) -> Organization:
    """An organization inserted with raw SQL, for a schema before migration 0035 (no system roles)."""
    org_id = uuid.uuid4()
    session.connection().execute(
        text("INSERT INTO organizations (id, name, slug, created_at) VALUES (:id, :name, :slug, now())"),
        {"id": org_id, "name": name, "slug": slug},
    )
    org = session.get(Organization, org_id)
    assert org is not None
    return org


def make_member_pre_roles(session: Session, *, org: Organization, user: User, role: OrgRole | str) -> None:
    """A membership with the old user_organizations.role column, for a schema before migration 0035."""
    session.connection().execute(
        text("INSERT INTO user_organizations (user_id, org_id, role) VALUES (:user_id, :org_id, :role)"),
        {"user_id": user.id, "org_id": org.id, "role": str(role)},
    )
