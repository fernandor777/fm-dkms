"""Declarative base for ORM mapping of the migration-owned schema (MVP-006).

Alembic migrations own every DDL statement, including CHECK constraints, triggers, deferred
foreign keys and grants. These mapped classes only mirror columns for ORM reads and writes.
They are not used by `create_all` and are not domain objects: domain DTOs stay detached.
"""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Explicit naming convention so any future ORM-declared constraint still gets stable names.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
