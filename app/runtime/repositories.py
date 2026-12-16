"""SQLite repositories for conversations, briefs, runs, and events."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.chat.artifacts import validate_message_artifacts
from app.core import db_models as db
from app.core.database import get_session
from app.core.planning_brief import required_brief_fields
from app.core.planning_constraints import build_brief_projection, normalize_brief_data
from app.core.travel_memory import (
    ArchivedConversationError,
    ConversationMemoryRepository,
    MemoryJobRepository,
)
from app.core.travel_memory import utcnow as memory_utcnow
from app.runtime.models import (
    TERMINAL_STATUSES,
    DisconnectPolicy,
    RunKind,
    RunStatus,
    concurrency_key,
    validate_transition,
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: str | None, default: Any) -> Any:
    return json.loads(value) if value else default


class OwnedResourceNotFound(LookupError):
    pass


class ConversationRunActive(ValueError):
    def __init__(self, run: dict[str, Any]):
        super().__init__("conversation_run_active")
        self.run = run


class ConversationRepository:
    @staticmethod
    def _query(user_id: str):
        c, state, run, brief = db.Conversation, db.ConversationMemoryState, db.Run, db.PlanningBrief
        active = c.status == "active"
        related = sa.and_(run.conversation_id == c.id, run.user_id == c.user_id)
        planning = sa.and_(related, run.kind.in_(["chat", "travel_plan", "revision"]))
        return (
            sa.select(
                c.__table__,
                sa.func.coalesce(state.finalization_status, "none").label("finalization_status"),
                state.last_error_code.label("memory_error_code"),
                sa.and_(
                    active, sa.exists().where(planning, run.status.in_(["queued", "running"]))
                ).label("has_active_planning"),
                sa.and_(active, sa.exists().where(planning, run.status == "waiting_user")).label(
                    "has_waiting_user"
                ),
                sa.and_(
                    active,
                    sa.exists().where(
                        brief.conversation_id == c.id,
                        brief.user_id == c.user_id,
                        brief.status == "ready",
                    ),
                ).label("has_ready_brief"),
                sa.and_(
                    active,
                    sa.exists().where(
                        related,
                        run.kind.in_(["travel_plan", "revision"]),
                        run.status == "succeeded",
                        sa.func.coalesce(run.finished_at, run.updated_at, run.created_at)
                        > sa.func.coalesce(c.last_viewed_at, c.created_at),
                    ),
                ).label("has_unread_completed"),
            )
            .select_from(c)
            .outerjoin(state, state.conversation_id == c.id)
            .where(c.user_id == user_id)
        )

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    @staticmethod
    def _decode(row: sa.RowMapping) -> dict[str, Any]:
        result = dict(row)
        for field in (
            "has_active_planning",
            "has_waiting_user",
            "has_ready_brief",
            "has_unread_completed",
        ):
            result[field] = bool(result.get(field))
        return result

    @staticmethod
    def _decode_message(row: sa.RowMapping | dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["artifacts"] = validate_message_artifacts(
            _loads(result.pop("artifacts_json", None), [])
        )
        return result

    def create(self, user_id: str, title: str = "") -> dict[str, Any]:
        conversation_id = str(uuid.uuid4())
        now = utcnow()
        with get_session(self.db_path) as conn:
            conn.execute(
                sa.insert(db.Conversation).values(
                    id=conversation_id,
                    user_id=user_id,
                    title=title.strip(),
                    last_viewed_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
        return self.get(user_id, conversation_id)

    def get(self, user_id: str, conversation_id: str) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            row = (
                conn.execute(self._query(user_id).where(db.Conversation.id == conversation_id))
                .mappings()
                .one_or_none()
            )
        if not row:
            raise OwnedResourceNotFound("conversation not found")
        return self._decode(row)

    def list(
        self,
        user_id: str,
        limit: int = 50,
        related_itinerary_id: str | None = None,
    ) -> list[dict[str, Any]]:
        c = db.Conversation
        stmt = self._query(user_id)
        if related_itinerary_id:
            stmt = stmt.where(
                sa.or_(
                    sa.exists().where(
                        db.Message.conversation_id == c.id,
                        db.Message.user_id == c.user_id,
                        db.Message.related_itinerary_id == related_itinerary_id,
                    ),
                    sa.exists().where(
                        db.Run.conversation_id == c.id,
                        db.Run.user_id == c.user_id,
                        db.Run.result_itinerary_id == related_itinerary_id,
                    ),
                )
            )
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    stmt.order_by(c.updated_at.desc(), c.id.desc()).limit(max(1, min(limit, 100)))
                )
                .mappings()
                .all()
            )
        return [self._decode(row) for row in rows]

    def mark_viewed(self, user_id: str, conversation_id: str) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            result = conn.execute(
                sa.update(db.Conversation)
                .values(last_viewed_at=utcnow())
                .where(db.Conversation.id == conversation_id, db.Conversation.user_id == user_id)
            )
            if result.rowcount != 1:
                raise OwnedResourceNotFound("conversation not found")
        return self.get(user_id, conversation_id)

    def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: str,
        content: str,
        *,
        related_run_id: str | None = None,
        related_itinerary_id: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if role not in {"user", "assistant", "system"}:
            raise ValueError("invalid message role")
        message_id = str(uuid.uuid4())
        now = utcnow()
        safe_artifacts = validate_message_artifacts(artifacts)
        with get_session(self.db_path, immediate=True) as conn:
            owner = (
                conn.execute(
                    sa.select(db.Conversation.title, db.Conversation.status).where(
                        db.Conversation.id == conversation_id, db.Conversation.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not owner:
                raise OwnedResourceNotFound("conversation not found")
            if owner["status"] == "archived":
                raise ArchivedConversationError("conversation_archived")
            ConversationMemoryRepository(self.db_path).ensure_snapshot(
                user_id, conversation_id, conn
            )
            sequence = conn.execute(
                sa.select(sa.func.coalesce(sa.func.max(db.Message.sequence), 0) + 1).where(
                    db.Message.conversation_id == conversation_id
                )
            ).scalar_one()
            conn.execute(
                sa.insert(db.Message).values(
                    id=message_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    role=role,
                    content=content,
                    artifacts_json=_json(safe_artifacts),
                    sequence=sequence,
                    related_run_id=related_run_id,
                    related_itinerary_id=related_itinerary_id,
                    created_at=now,
                )
            )
            auto_title = (
                content.strip()[:24]
                if role == "user"
                and sequence == 1
                and str(owner["title"] or "").strip() in {"", "新的旅行对话"}
                else None
            )
            if auto_title:
                conn.execute(
                    sa.update(db.Conversation)
                    .values(title=auto_title, updated_at=now)
                    .where(db.Conversation.id == conversation_id)
                )
            else:
                conn.execute(
                    sa.update(db.Conversation)
                    .values(updated_at=now)
                    .where(db.Conversation.id == conversation_id)
                )
        return {
            "id": message_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "role": role,
            "content": content,
            "artifacts": safe_artifacts,
            "sequence": sequence,
            "related_run_id": related_run_id,
            "related_itinerary_id": related_itinerary_id,
            "created_at": now,
        }

    def add_user_message_and_run(
        self,
        user_id: str,
        conversation_id: str,
        content: str,
        *,
        related_run_id: str | None = None,
        related_itinerary_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically accept one user turn and create its Chat Run."""
        message_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())
        now = utcnow()
        with get_session(self.db_path, immediate=True) as conn:
            owner = (
                conn.execute(
                    sa.select(db.Conversation.title, db.Conversation.status).where(
                        db.Conversation.id == conversation_id, db.Conversation.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not owner:
                raise OwnedResourceNotFound("conversation not found")
            if owner["status"] == "archived":
                raise ArchivedConversationError("conversation_archived")
            active = (
                conn.execute(
                    sa.select(db.Run.__table__)
                    .where(
                        db.Run.conversation_id == conversation_id,
                        db.Run.user_id == user_id,
                        db.Run.kind.in_(["chat", "travel_plan", "revision"]),
                        db.Run.status.in_(["queued", "running", "waiting_user"]),
                    )
                    .order_by(db.Run.created_at.desc(), db.Run.id.desc())
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
            if active:
                raise ConversationRunActive(_decode_run(active))
            ConversationMemoryRepository(self.db_path).ensure_snapshot(
                user_id, conversation_id, conn
            )
            sequence = conn.execute(
                sa.select(sa.func.coalesce(sa.func.max(db.Message.sequence), 0) + 1).where(
                    db.Message.conversation_id == conversation_id
                )
            ).scalar_one()
            conn.execute(
                sa.insert(db.Message).values(
                    id=message_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    role="user",
                    content=content,
                    artifacts_json="[]",
                    sequence=sequence,
                    related_run_id=related_run_id,
                    related_itinerary_id=related_itinerary_id,
                    created_at=now,
                )
            )
            request = {
                "message_id": message_id,
                "text": content,
                "related_run_id": related_run_id,
                "related_itinerary_id": related_itinerary_id,
            }
            run = RunRepository(self.db_path).insert(
                conn,
                run_id=run_id,
                user_id=user_id,
                kind=RunKind.CHAT,
                concurrency_key=concurrency_key(RunKind.CHAT, conversation_id=conversation_id),
                request_snapshot=request,
                conversation_id=conversation_id,
            )
            title = str(owner["title"] or "").strip()
            if sequence == 1 and title in {"", "新的旅行对话"}:
                conn.execute(
                    sa.update(db.Conversation)
                    .values(title=content.strip()[:24], updated_at=now)
                    .where(db.Conversation.id == conversation_id)
                )
            else:
                conn.execute(
                    sa.update(db.Conversation)
                    .values(updated_at=now)
                    .where(db.Conversation.id == conversation_id)
                )
        message = {
            "id": message_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "role": "user",
            "content": content,
            "artifacts": [],
            "sequence": sequence,
            "related_run_id": related_run_id,
            "related_itinerary_id": related_itinerary_id,
            "created_at": now,
        }
        return message, run

    def messages(
        self,
        user_id: str,
        conversation_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        self.get(user_id, conversation_id)
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.Message.__table__)
                    .where(
                        db.Message.conversation_id == conversation_id,
                        db.Message.sequence > max(0, after_sequence),
                    )
                    .order_by(db.Message.sequence)
                    .limit(max(1, min(limit, 200)))
                )
                .mappings()
                .fetchall()
            )
        return [self._decode_message(row) for row in rows]

    def recent_messages(
        self,
        user_id: str,
        conversation_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Return the newest rows while preserving chronological presentation."""
        self.get(user_id, conversation_id)
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.Message.__table__)
                    .where(
                        db.Message.conversation_id == conversation_id,
                        db.Message.sequence > max(0, after_sequence),
                    )
                    .order_by(db.Message.sequence.desc())
                    .limit(max(1, min(limit, 500)))
                )
                .mappings()
                .fetchall()
            )
        return [self._decode_message(row) for row in reversed(rows)]

    def context_messages(
        self,
        user_id: str,
        conversation_id: str,
        *,
        after_sequence: int = 0,
        oldest_limit: int = 240,
        recent_limit: int = 15,
    ) -> list[dict[str, Any]]:
        """Return a bounded oldest prefix plus the true newest suffix.

        The prefix lets summarization advance without skipping source rows; the
        suffix guarantees the dialogue model still sees the latest turns even
        for conversations far beyond the historical query limit.
        """
        self.get(user_id, conversation_id)
        with get_session(self.db_path) as conn:
            oldest = (
                conn.execute(
                    sa.select(db.Message.__table__)
                    .where(
                        db.Message.conversation_id == conversation_id,
                        db.Message.sequence > max(0, after_sequence),
                    )
                    .order_by(db.Message.sequence)
                    .limit(max(1, min(oldest_limit, 500)))
                )
                .mappings()
                .fetchall()
            )
            recent = (
                conn.execute(
                    sa.select(db.Message.__table__)
                    .where(
                        db.Message.conversation_id == conversation_id,
                        db.Message.sequence > max(0, after_sequence),
                    )
                    .order_by(db.Message.sequence.desc())
                    .limit(max(1, min(recent_limit, 100)))
                )
                .mappings()
                .fetchall()
            )
        merged = {row["id"]: self._decode_message(row) for row in (*oldest, *recent)}
        return sorted(merged.values(), key=lambda row: int(row["sequence"]))

    def message_range(
        self,
        user_id: str,
        conversation_id: str,
        from_sequence: int,
        through_sequence: int,
    ) -> list[dict[str, Any]]:
        self.get(user_id, conversation_id)
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.Message.__table__)
                    .where(
                        db.Message.conversation_id == conversation_id,
                        db.Message.sequence.between(max(1, from_sequence), through_sequence),
                    )
                    .order_by(db.Message.sequence)
                )
                .mappings()
                .all()
            )
        return [self._decode_message(row) for row in rows]

    def archive(self, user_id: str, conversation_id: str) -> dict[str, Any]:
        with get_session(self.db_path, immediate=True) as conn:
            row = (
                conn.execute(
                    sa.select(db.Conversation.__table__).where(
                        db.Conversation.id == conversation_id, db.Conversation.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not row:
                raise OwnedResourceNotFound("conversation not found")
            if row["status"] == "archived":
                return self.get(user_id, conversation_id)
            ConversationMemoryRepository(self.db_path).ensure_snapshot(
                user_id, conversation_id, conn
            )
            latest = int(
                conn.execute(
                    sa.select(sa.func.coalesce(sa.func.max(db.Message.sequence), 0)).where(
                        db.Message.conversation_id == conversation_id
                    )
                ).scalar_one()
            )
            now = memory_utcnow()
            conn.execute(
                sa.update(db.Conversation)
                .values(status="archived", archived_at=now, updated_at=now)
                .where(db.Conversation.id == conversation_id)
            )
            if latest > 0:
                MemoryJobRepository(self.db_path).enqueue(
                    user_id,
                    conversation_id,
                    "archive",
                    1,
                    latest,
                    conn,
                )
                final_status = "pending"
                finalized_at = None
            else:
                final_status = "succeeded"
                finalized_at = now
            conn.execute(
                sa.update(db.ConversationMemoryState)
                .values(
                    finalization_status=final_status,
                    finalized_at=finalized_at,
                    last_error_code=None,
                    updated_at=now,
                )
                .where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                )
            )
        return self.get(user_id, conversation_id)


class PlanningBriefRepository:
    ACTIVE = {"collecting", "ready"}
    ALLOWED = {
        "collecting": {"collecting", "ready", "discarded"},
        "ready": {"collecting", "ready", "submitted", "discarded"},
        "submitted": {"submitted"},
        "discarded": {"discarded"},
    }

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    @staticmethod
    def required_missing(data: dict[str, Any]) -> list[str]:
        return required_brief_fields(data)

    def _decode(self, row: sa.RowMapping) -> dict[str, Any]:
        result = dict(row)
        result["data"] = normalize_brief_data(_loads(result.pop("data_json"), {}))
        result["missing_fields"] = _loads(result.pop("missing_fields_json"), [])
        result["submission_snapshot"] = _loads(result.pop("submission_snapshot_json"), None)
        result["memory_projection"] = _loads(result.pop("memory_projection_json", None), None)
        return result

    def _present(self, result: dict[str, Any]) -> dict[str, Any]:
        try:
            memory = ConversationMemoryRepository(self.db_path).get(
                result["user_id"], result["conversation_id"]
            )
        except Exception:
            memory = {"profile_revision": 0, "profile_snapshot": []}
        view = build_brief_projection(
            result["data"],
            revision=memory.get("profile_revision", 0),
            frozen_facts=memory.get("profile_snapshot") or [],
            projection=result.get("memory_projection"),
            match_status=result.get("memory_match_status", "none"),
            error_code=result.get("memory_match_error_code"),
        )
        return {**result, **view}

    def get(self, user_id: str, brief_id: str) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            row = (
                conn.execute(
                    sa.select(db.PlanningBrief.__table__).where(
                        db.PlanningBrief.id == brief_id, db.PlanningBrief.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
        if not row:
            raise OwnedResourceNotFound("planning brief not found")
        return self._present(self._decode(row))

    def active_for_conversation(self, user_id: str, conversation_id: str) -> dict[str, Any] | None:
        with get_session(self.db_path) as conn:
            row = (
                conn.execute(
                    sa.select(db.PlanningBrief.__table__)
                    .where(
                        db.PlanningBrief.conversation_id == conversation_id,
                        db.PlanningBrief.user_id == user_id,
                        db.PlanningBrief.status.in_(["collecting", "ready"]),
                    )
                    .order_by(db.PlanningBrief.updated_at.desc())
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
        return self._present(self._decode(row)) if row else None

    def latest_for_conversation(self, user_id: str, conversation_id: str) -> dict[str, Any] | None:
        """Return the latest brief, including an already submitted one.

        This preserves the idempotent result for a duplicate natural-language
        confirmation after the active brief has been frozen.
        """
        with get_session(self.db_path) as conn:
            row = (
                conn.execute(
                    sa.select(db.PlanningBrief.__table__)
                    .where(
                        db.PlanningBrief.conversation_id == conversation_id,
                        db.PlanningBrief.user_id == user_id,
                    )
                    .order_by(db.PlanningBrief.updated_at.desc(), db.PlanningBrief.id.desc())
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
        return self._present(self._decode(row)) if row else None

    def upsert_active(
        self,
        user_id: str,
        conversation_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        now = utcnow()
        with get_session(self.db_path, immediate=True) as conn:
            owner = (
                conn.execute(
                    sa.select(1).where(
                        db.Conversation.id == conversation_id, db.Conversation.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not owner:
                raise OwnedResourceNotFound("conversation not found")
            ConversationMemoryRepository(self.db_path).ensure_snapshot(
                user_id, conversation_id, conn
            )
            row = (
                conn.execute(
                    sa.select(db.PlanningBrief.__table__)
                    .where(
                        db.PlanningBrief.conversation_id == conversation_id,
                        db.PlanningBrief.user_id == user_id,
                        db.PlanningBrief.status.in_(["collecting", "ready"]),
                    )
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
            data = normalize_brief_data(_loads(row["data_json"], {}) if row else {})
            data.update({key: value for key, value in patch.items() if value is not None})
            data = normalize_brief_data(data)
            missing = self.required_missing(data)
            status = "collecting" if missing else "ready"
            if row:
                brief_id = row["id"]
                conn.execute(
                    sa.update(db.PlanningBrief)
                    .values(
                        status=status,
                        data_json=_json(data),
                        missing_fields_json=_json(missing),
                        updated_at=now,
                    )
                    .where(db.PlanningBrief.id == brief_id)
                )
            else:
                brief_id = str(uuid.uuid4())
                conn.execute(
                    sa.insert(db.PlanningBrief).values(
                        id=brief_id,
                        conversation_id=conversation_id,
                        user_id=user_id,
                        status=status,
                        data_json=_json(data),
                        missing_fields_json=_json(missing),
                        created_at=now,
                        updated_at=now,
                    )
                )
        return self.get(user_id, brief_id)

    def begin_memory_match(self, user_id: str, brief_id: str, fingerprint: str) -> dict[str, Any]:
        now = utcnow()
        with get_session(self.db_path) as conn:
            cursor = conn.execute(
                sa.update(db.PlanningBrief)
                .values(
                    memory_match_status="pending",
                    memory_match_error_code=None,
                    memory_context_fingerprint=fingerprint,
                    updated_at=now,
                )
                .where(
                    db.PlanningBrief.id == brief_id,
                    db.PlanningBrief.user_id == user_id,
                    db.PlanningBrief.status.in_(["collecting", "ready"]),
                )
            )
            if cursor.rowcount != 1:
                raise OwnedResourceNotFound("active planning brief not found")
        return self.get(user_id, brief_id)

    def complete_memory_match(
        self,
        user_id: str,
        brief_id: str,
        fingerprint: str,
        projection: dict[str, Any],
    ) -> bool:
        now = utcnow()
        with get_session(self.db_path) as conn:
            cursor = conn.execute(
                sa.update(db.PlanningBrief)
                .values(
                    memory_projection_json=_json(projection),
                    memory_match_status="succeeded",
                    memory_match_error_code=None,
                    memory_matched_at=now,
                    updated_at=now,
                )
                .where(
                    db.PlanningBrief.id == brief_id,
                    db.PlanningBrief.user_id == user_id,
                    db.PlanningBrief.memory_context_fingerprint == fingerprint,
                    db.PlanningBrief.status.in_(["collecting", "ready"]),
                )
            )
        return cursor.rowcount == 1

    def fail_memory_match(
        self, user_id: str, brief_id: str, fingerprint: str, error_code: str
    ) -> bool:
        now = utcnow()
        with get_session(self.db_path) as conn:
            cursor = conn.execute(
                sa.update(db.PlanningBrief)
                .values(
                    memory_match_status="failed", memory_match_error_code=error_code, updated_at=now
                )
                .where(
                    db.PlanningBrief.id == brief_id,
                    db.PlanningBrief.user_id == user_id,
                    db.PlanningBrief.memory_context_fingerprint == fingerprint,
                    db.PlanningBrief.status.in_(["collecting", "ready"]),
                )
            )
        return cursor.rowcount == 1

    def transition(self, user_id: str, brief_id: str, target: str) -> dict[str, Any]:
        current = self.get(user_id, brief_id)
        if target not in self.ALLOWED[current["status"]]:
            raise ValueError(f"invalid brief transition: {current['status']} -> {target}")
        if target == "submitted":
            raise ValueError("use submit() to preserve immutable snapshot")
        now = utcnow()
        with get_session(self.db_path) as conn:
            conn.execute(
                sa.update(db.PlanningBrief)
                .values(status=target, updated_at=now)
                .where(db.PlanningBrief.id == brief_id, db.PlanningBrief.user_id == user_id)
            )
        return self.get(user_id, brief_id)

    def submit(
        self,
        user_id: str,
        brief_id: str,
        create_run,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically freeze a ready brief and create or return its run."""
        with get_session(self.db_path, immediate=True) as conn:
            row = (
                conn.execute(
                    sa.select(db.PlanningBrief.__table__).where(
                        db.PlanningBrief.id == brief_id, db.PlanningBrief.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not row:
                raise OwnedResourceNotFound("planning brief not found")
            if row["status"] == "submitted" and row["submitted_run_id"]:
                run = (
                    conn.execute(
                        sa.select(db.Run.__table__).where(db.Run.id == row["submitted_run_id"])
                    )
                    .mappings()
                    .fetchone()
                )
                return self._present(self._decode(row)), _decode_run(run)
            if row["status"] != "ready":
                raise ValueError("planning brief is not ready")
            decoded = self._decode(row)
            memory_row = (
                conn.execute(
                    sa.select(db.ConversationMemoryState.__table__).where(
                        db.ConversationMemoryState.conversation_id == row["conversation_id"],
                        db.ConversationMemoryState.user_id == user_id,
                    )
                )
                .mappings()
                .fetchone()
            )
            memory = (
                {
                    "profile_revision": int(memory_row["profile_revision"]),
                    "profile_snapshot": _loads(memory_row["profile_snapshot_json"], []),
                }
                if memory_row
                else {"profile_revision": 0, "profile_snapshot": []}
            )
            view = build_brief_projection(
                decoded["data"],
                revision=memory["profile_revision"],
                frozen_facts=memory["profile_snapshot"],
                projection=decoded.get("memory_projection"),
                match_status=decoded.get("memory_match_status", "none"),
                error_code=decoded.get("memory_match_error_code"),
            )
            snapshot = {
                **view["data"],
                "memory_context": view["memory_context"],
                "effective_constraints": view["effective_constraints"],
                "constraint_coverage": view["constraint_coverage"],
            }
            run = create_run(conn, snapshot, row["conversation_id"])
            now = utcnow()
            conn.execute(
                sa.update(db.PlanningBrief)
                .values(
                    status="submitted",
                    submission_snapshot_json=_json(snapshot),
                    submitted_run_id=run["id"],
                    submitted_at=now,
                    updated_at=now,
                )
                .where(db.PlanningBrief.id == brief_id)
            )
        return self.get(user_id, brief_id), run

    def freeze_for_run(
        self, user_id: str, brief_id: str, run_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Freeze a ready Brief onto the existing top-level Chat Run."""

        def existing_run(conn, _snapshot, conversation_id):
            row = (
                conn.execute(
                    sa.select(db.Run.__table__).where(
                        db.Run.id == run_id,
                        db.Run.user_id == user_id,
                        db.Run.conversation_id == conversation_id,
                    )
                )
                .mappings()
                .fetchone()
            )
            return _decode_run(row)

        brief, run = self.submit(user_id, brief_id, existing_run)
        return brief, run


def _decode_run(row: sa.RowMapping | None) -> dict[str, Any]:
    if row is None:
        raise OwnedResourceNotFound("run not found")
    result = dict(row)
    result["request_snapshot"] = _loads(result.pop("request_snapshot_json"), {})
    result["error_public"] = _loads(result.pop("error_public_json"), None)
    return result


class RunRepository:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    def insert(
        self,
        conn: Session,
        *,
        run_id: str,
        user_id: str,
        kind: RunKind | str,
        concurrency_key: str,
        request_snapshot: dict[str, Any],
        conversation_id: str | None = None,
        disconnect_policy: DisconnectPolicy | str = DisconnectPolicy.CONTINUE,
        retry_of_run_id: str | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        conn.execute(
            sa.insert(db.Run).values(
                id=run_id,
                user_id=user_id,
                conversation_id=conversation_id,
                kind=RunKind(kind).value,
                status=RunStatus.QUEUED.value,
                concurrency_key=concurrency_key,
                request_snapshot_json=_json(request_snapshot),
                disconnect_policy=DisconnectPolicy(disconnect_policy).value,
                retry_of_run_id=retry_of_run_id,
                created_at=now,
                queued_at=now,
                updated_at=now,
            )
        )
        return _decode_run(
            conn.execute(sa.select(db.Run.__table__).where(db.Run.id == run_id))
            .mappings()
            .fetchone()
        )

    def get(self, user_id: str, run_id: str) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            row = (
                conn.execute(
                    sa.select(db.Run.__table__).where(
                        db.Run.id == run_id, db.Run.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
        if not row:
            raise OwnedResourceNotFound("run not found")
        return _decode_run(row)

    def get_internal(self, run_id: str) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            return _decode_run(
                conn.execute(sa.select(db.Run.__table__).where(db.Run.id == run_id))
                .mappings()
                .fetchone()
            )

    def list(
        self,
        user_id: str,
        *,
        conversation_id: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        stmt = sa.select(db.Run.__table__).where(db.Run.user_id == user_id)
        if conversation_id:
            stmt = stmt.where(db.Run.conversation_id == conversation_id)
        if active_only:
            stmt = stmt.where(db.Run.status.in_(["queued", "running", "waiting_user"]))
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    stmt.order_by(db.Run.created_at.desc(), db.Run.id.desc()).limit(
                        max(1, min(limit, 200))
                    )
                )
                .mappings()
                .all()
            )
        return [_decode_run(row) for row in rows]

    def transition(
        self,
        run_id: str,
        target: RunStatus | str,
        *,
        expected: set[RunStatus | str] | None = None,
        error_public: dict[str, Any] | None = None,
        error_internal: str | None = None,
        result_itinerary_id: str | None = None,
        outstanding_interaction_id: str | None = None,
    ) -> dict[str, Any]:
        target_status = RunStatus(target)
        with get_session(self.db_path, immediate=True) as conn:
            row = (
                conn.execute(sa.select(db.Run.__table__).where(db.Run.id == run_id))
                .mappings()
                .fetchone()
            )
            if not row:
                raise OwnedResourceNotFound("run not found")
            current = RunStatus(row["status"])
            if expected and current not in {RunStatus(value) for value in expected}:
                raise ValueError(f"run status is {current.value}")
            validate_transition(current, target_status)
            now = utcnow()
            started_at = (
                now
                if target_status is RunStatus.RUNNING and not row["started_at"]
                else row["started_at"]
            )
            finished_at = now if target_status in TERMINAL_STATUSES else None
            interaction = (
                outstanding_interaction_id if target_status is RunStatus.WAITING_USER else None
            )
            conn.execute(
                sa.update(db.Run)
                .values(
                    status=target_status.value,
                    started_at=started_at,
                    finished_at=finished_at,
                    updated_at=now,
                    error_public_json=_json(error_public) if error_public else None,
                    error_internal=error_internal,
                    result_itinerary_id=sa.func.coalesce(
                        result_itinerary_id, db.Run.result_itinerary_id
                    ),
                    outstanding_interaction_id=interaction,
                )
                .where(db.Run.id == run_id)
            )
            return _decode_run(
                conn.execute(sa.select(db.Run.__table__).where(db.Run.id == run_id))
                .mappings()
                .fetchone()
            )

    def accept_interaction(
        self,
        user_id: str,
        run_id: str,
        interaction_id: str,
        value: Any,
    ) -> tuple[dict[str, Any], bool]:
        """Persist one interrupt answer and resume the same Run exactly once."""
        now = utcnow()
        with get_session(self.db_path, immediate=True) as conn:
            row = (
                conn.execute(
                    sa.select(db.Run.__table__).where(
                        db.Run.id == run_id, db.Run.user_id == user_id
                    )
                )
                .mappings()
                .fetchone()
            )
            if not row:
                raise OwnedResourceNotFound("run not found")
            duplicate = (
                conn.execute(
                    sa.select(db.RunInteractionResponse.message_id).where(
                        db.RunInteractionResponse.run_id == run_id,
                        db.RunInteractionResponse.interaction_id == interaction_id,
                    )
                )
                .mappings()
                .fetchone()
            )
            if duplicate:
                result = _decode_run(row)
                if duplicate["message_id"]:
                    message_row = (
                        conn.execute(
                            sa.select(db.Message.__table__).where(
                                db.Message.id == duplicate["message_id"]
                            )
                        )
                        .mappings()
                        .fetchone()
                    )
                    if message_row:
                        result["accepted_message"] = ConversationRepository._decode_message(
                            message_row
                        )
                return result, False
            if row["status"] != RunStatus.WAITING_USER.value:
                raise ValueError("run is not waiting for user input")
            if row["outstanding_interaction_id"] != interaction_id:
                raise ValueError("stale or mismatched interaction")
            message_id = None
            if row["conversation_id"]:
                owner = (
                    conn.execute(
                        sa.select(db.Conversation.status).where(
                            db.Conversation.id == row["conversation_id"],
                            db.Conversation.user_id == user_id,
                        )
                    )
                    .mappings()
                    .fetchone()
                )
                if not owner:
                    raise OwnedResourceNotFound("conversation not found")
                if owner["status"] == "archived":
                    raise ArchivedConversationError("conversation_archived")
                message_id = str(uuid.uuid4())
                sequence = conn.execute(
                    sa.select(sa.func.coalesce(sa.func.max(db.Message.sequence), 0) + 1).where(
                        db.Message.conversation_id == row["conversation_id"]
                    )
                ).scalar_one()
                content = value.strip() if isinstance(value, str) else _json(value)
                conn.execute(
                    sa.insert(db.Message).values(
                        id=message_id,
                        conversation_id=row["conversation_id"],
                        user_id=user_id,
                        role="user",
                        content=content,
                        artifacts_json="[]",
                        sequence=sequence,
                        related_run_id=run_id,
                        related_itinerary_id=None,
                        created_at=now,
                    )
                )
                conn.execute(
                    sa.update(db.Conversation)
                    .values(updated_at=now)
                    .where(db.Conversation.id == row["conversation_id"])
                )
            conn.execute(
                sa.insert(db.RunInteractionResponse).values(
                    run_id=run_id,
                    interaction_id=interaction_id,
                    message_id=message_id,
                    value_json=_json(value),
                    created_at=now,
                )
            )
            conn.execute(
                sa.update(db.Run)
                .values(status="running", outstanding_interaction_id=None, updated_at=now)
                .where(db.Run.id == run_id)
            )
            resumed = (
                conn.execute(sa.select(db.Run.__table__).where(db.Run.id == run_id))
                .mappings()
                .fetchone()
            )
            message_row = (
                conn.execute(sa.select(db.Message.__table__).where(db.Message.id == message_id))
                .mappings()
                .fetchone()
                if message_id
                else None
            )
        result = _decode_run(resumed)
        if message_row:
            result["accepted_message"] = ConversationRepository._decode_message(message_row)
        return result, True

    def queued(self, limit: int = 100) -> list[dict[str, Any]]:
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.Run.__table__)
                    .where(db.Run.status == "queued")
                    .order_by(db.Run.queued_at, db.Run.id)
                    .limit(limit)
                )
                .mappings()
                .fetchall()
            )
        return [_decode_run(row) for row in rows]

    def orphaned_active(self) -> list[dict[str, Any]]:
        # Waiting runs have a durable interaction/checkpoint and no executing
        # worker to orphan. Keep them resumable across process restarts.
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.Run.__table__)
                    .where(db.Run.status == "running")
                    .order_by(db.Run.updated_at, db.Run.id)
                )
                .mappings()
                .fetchall()
            )
        return [_decode_run(row) for row in rows]


class RunEventRepository:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    def append(
        self,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        durable: bool = True,
    ) -> dict[str, Any]:
        event_id = str(uuid.uuid4())
        now = utcnow()
        with get_session(self.db_path, immediate=True) as conn:
            if not conn.execute(sa.select(1).where(db.Run.id == run_id)).mappings().fetchone():
                raise OwnedResourceNotFound("run not found")
            sequence = conn.execute(
                sa.select(sa.func.coalesce(sa.func.max(db.RunEvent.sequence), 0) + 1).where(
                    db.RunEvent.run_id == run_id
                )
            ).scalar_one()
            conn.execute(
                sa.insert(db.RunEvent).values(
                    id=event_id,
                    run_id=run_id,
                    sequence=sequence,
                    kind=kind,
                    payload_json=_json(payload),
                    durable=int(durable),
                    created_at=now,
                )
            )
        return {
            "id": event_id,
            "run_id": run_id,
            "sequence": sequence,
            "kind": kind,
            "payload": payload,
            "durable": durable,
            "created_at": now,
        }

    def after(self, run_id: str, after_sequence: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(db.RunEvent.__table__)
                    .where(
                        db.RunEvent.run_id == run_id, db.RunEvent.sequence > max(0, after_sequence)
                    )
                    .order_by(db.RunEvent.sequence)
                    .limit(max(1, min(limit, 1000)))
                )
                .mappings()
                .fetchall()
            )
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = _loads(item.pop("payload_json"), {})
            item["durable"] = bool(item["durable"])
            result.append(item)
        return result
