"""Frozen conversion of pre-Alembic profiles, also accepted on legacy imports."""

import hashlib
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import Connection


def _memory_fingerprint(
    category: str,
    normalized_value: str,
    polarity: str,
    scope_type: str = "global",
    scope_key: str = "{}",
) -> str:
    raw = "\x1f".join((category, normalized_value, polarity, scope_type, scope_key))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _migrate_legacy_profiles(conn: Connection) -> None:
    """Backfill the retired four-list profile without treating plans as visits."""
    rows = (
        conn.exec_driver_sql(
            "SELECT user_id,attraction_prefs,food_prefs,habit_prefs,visited_destinations "
            "FROM user_profiles"
        )
        .mappings()
        .all()
    )
    now = datetime.now(timezone.utc).isoformat()
    mapping = (
        ("attraction_prefs", "attraction_preference", "prefer", "active"),
        ("food_prefs", "food_preference", "prefer", "active"),
        ("habit_prefs", "travel_pace", "prefer", "active"),
        ("visited_destinations", "destination_history", "fact", "candidate"),
    )
    for row in rows:
        inserted_active = False
        for column, category, polarity, status in mapping:
            try:
                values = json.loads(row[column] or "[]")
            except (TypeError, json.JSONDecodeError):
                values = []
            for value in values if isinstance(values, list) else []:
                text = str(value).strip()
                if not text:
                    continue
                normalized = " ".join(text.casefold().split())
                fingerprint = _memory_fingerprint(category, normalized, polarity)
                fact_id = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"tripagent:{row['user_id']}:{fingerprint}")
                )
                result = conn.exec_driver_sql(
                    """INSERT OR IGNORE INTO memory_facts(
                       id,user_id,category,value_text,normalized_value,polarity,
                       scope_type,scope_key,status,source_kind,sensitivity,
                       evidence_sequences_json,confidence,fingerprint,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,'legacy','normal','[]',0.5,?,?,?)""",
                    (
                        fact_id,
                        row["user_id"],
                        category,
                        text,
                        normalized,
                        polarity,
                        "global",
                        "{}",
                        status,
                        fingerprint,
                        now,
                        now,
                    ),
                )
                if status == "active" and result.rowcount > 0:
                    inserted_active = True
        conn.exec_driver_sql(
            "INSERT OR IGNORE INTO user_memory_states(user_id,revision,updated_at) VALUES(?,?,?)",
            (row["user_id"], 1 if inserted_active else 0, now),
        )


def import_legacy_data(conn: Connection) -> None:
    # Pending modifications were replaced by durable run interactions.
    conn.exec_driver_sql("DROP TABLE IF EXISTS pending_modifications")
    _migrate_legacy_profiles(conn)
