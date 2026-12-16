"""Route-versioned JSON payloads shared by the restaurant and spot tip workers."""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.core.db_models import ItineraryEnrichment


def load_payload(
    session: Session, itinerary_id: str, user_id: str, kind: str, fingerprint: str
) -> dict[str, Any] | None:
    row = ItineraryEnrichment
    payload = session.scalar(
        select(row.payload_json).where(
            row.itinerary_id == itinerary_id,
            row.user_id == user_id,
            row.kind == kind,
            row.route_fingerprint == fingerprint,
        )
    )
    return json.loads(payload) if payload is not None else None


def save_payload(
    session: Session, itinerary_id: str, user_id: str, kind: str, payload: dict[str, Any]
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    stmt = insert(ItineraryEnrichment).values(
        id=str(uuid.uuid4()),
        itinerary_id=itinerary_id,
        user_id=user_id,
        kind=kind,
        route_fingerprint=payload["route_fingerprint"],
        payload_json=json.dumps(payload, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["itinerary_id", "kind", "route_fingerprint"],
            set_={
                "payload_json": stmt.excluded.payload_json,
                "updated_at": stmt.excluded.updated_at,
            },
            where=ItineraryEnrichment.user_id == user_id,
        )
    )
