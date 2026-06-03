"""FastAPI dependencies — injectable singletons (overridable in tests)."""
from __future__ import annotations

from .db import Database, get_db
from .pos import PosStore, get_pos


def db_dep() -> Database:
    return get_db()


def pos_dep() -> PosStore:
    return get_pos()
