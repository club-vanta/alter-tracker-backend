"""Helpers to read database errors raised through SQLAlchemy."""

from sqlalchemy.exc import IntegrityError


def violated_constraint(exc: IntegrityError) -> str | None:
    """
    Name of the constraint an IntegrityError violated, or None when the driver did not report one.

    Reads psycopg's exc.orig.diag.constraint_name with getattr, so it also
    works for errors whose orig is not a psycopg exception.
    """
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None
