"""Ownership of local retrieval indexes. The caller owns the SQLite transaction."""

import sqlite3
from typing import Literal


DEMO_OWNER_ID = "demo"
Visibility = Literal["private", "public_demo"]


def upgrade_legacy_ownership(
    db: sqlite3.Connection, *, owner_id: str = DEMO_OWNER_ID, visibility: Visibility = "public_demo",
) -> None:
    if not owner_id or visibility not in {"private", "public_demo"}:
        raise ValueError("Invalid knowledge base ownership.")
    if not db.in_transaction:
        raise ValueError("A metadata migration requires an explicit transaction.")
    columns = {row[1] for row in db.execute("PRAGMA table_info(core_knowledge_bases)")}
    if not {"id", "name", "created_at"} <= columns:
        raise ValueError("Unrecognized knowledge base schema.")
    already_present = {"owner_id", "visibility"} & columns
    if not already_present:
        db.execute("ALTER TABLE core_knowledge_bases ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'demo'")
        db.execute(
            "ALTER TABLE core_knowledge_bases ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private' "
            "CHECK (visibility IN ('private', 'public_demo'))"
        )
        db.execute("UPDATE core_knowledge_bases SET owner_id = ?, visibility = ?", (owner_id, visibility))
    elif len(already_present) != 2:
        raise ValueError("Incomplete knowledge base ownership schema.")
    db.execute("CREATE INDEX IF NOT EXISTS core_kb_owner ON core_knowledge_bases(owner_id, created_at, id)")
    db.execute("CREATE INDEX IF NOT EXISTS core_kb_visibility ON core_knowledge_bases(visibility, created_at, id)")
