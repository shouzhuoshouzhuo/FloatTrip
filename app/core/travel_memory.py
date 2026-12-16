"""Structured travel memory persistence and conversation snapshots."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core import db_models as db
from app.core.database import get_session

FACT_CATEGORIES = {
    "attraction_preference",
    "food_preference",
    "dietary_requirement",
    "travel_pace",
    "budget_style",
    "transport_preference",
    "accommodation_preference",
    "schedule_preference",
    "companion_context",
    "accessibility_need",
    "destination_history",
    "other_travel_preference",
}
POLARITIES = {"prefer", "avoid", "require", "fact"}
SCOPE_TYPES = {"global", "destination", "companion", "destination_companion"}
FACT_STATUSES = {"active", "candidate", "superseded", "deleted"}
SOURCE_KINDS = {"explicit_chat", "inferred_chat", "manual", "legacy"}
_PROHIBITED_VALUE_PATTERNS = (
    re.compile(r"\b\d{15,18}[0-9Xx]\b"),
    re.compile(r"\b1[3-9]\d{9}\b"),
    re.compile(r"\b(?:\d[ -]?){16,19}\b"),
    re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I),
    re.compile(r"(?:身份证|护照|银行卡|信用卡|手机号|电话号码|微信号|邮箱|精确住址)"),
)


class MemoryNotFound(LookupError):
    pass


class MemoryLeaseLost(RuntimeError):
    """This extraction attempt no longer owns the right to write results."""


class ArchivedConversationError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_value(value: str) -> str:
    return " ".join(str(value).strip().casefold().split())


def is_prohibited_memory_value(value: str) -> bool:
    return any(pattern.search(str(value or "")) for pattern in _PROHIBITED_VALUE_PATTERNS)


def canonical_scope_key(scope_type: str, scope_key: Any = None) -> str:
    if scope_type not in SCOPE_TYPES:
        raise ValueError("invalid memory scope")
    if scope_type == "global":
        return "{}"
    if isinstance(scope_key, str):
        try:
            parsed = json.loads(scope_key)
        except json.JSONDecodeError:
            parsed = {scope_type: scope_key}
    elif isinstance(scope_key, dict):
        parsed = scope_key
    else:
        parsed = {}
    cleaned = {
        str(key): normalize_value(str(value)) for key, value in parsed.items() if str(value).strip()
    }
    required_keys = {
        "destination": {"destination"},
        "companion": {"companion"},
        "destination_companion": {"destination", "companion"},
    }[scope_type]
    if not required_keys <= cleaned.keys():
        raise ValueError("scoped memory requires " + " and ".join(sorted(required_keys)))
    normalized = {key: cleaned[key] for key in sorted(required_keys)}
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def memory_fingerprint(
    category: str,
    normalized_value: str,
    polarity: str,
    scope_type: str,
    scope_key: str,
) -> str:
    raw = "\x1f".join((category, normalized_value, polarity, scope_type, scope_key))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def decode_fact(row: sa.RowMapping | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["scope_key"] = json.loads(result.get("scope_key") or "{}")
    result["evidence_sequences"] = json.loads(result.pop("evidence_sequences_json", "[]") or "[]")
    result.pop("fingerprint", None)
    return result


def decode_memory_state(row: sa.RowMapping | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["profile_snapshot"] = json.loads(result.pop("profile_snapshot_json", "[]") or "[]")
    result["summary"] = json.loads(result.pop("summary_json", "null") or "null")
    return result


class MemoryRepository:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    @staticmethod
    def _ensure_revision(conn: Session, user_id: str) -> int:
        now = utcnow()
        conn.execute(
            sa.insert(db.UserMemoryState)
            .prefix_with("OR IGNORE")
            .values(user_id=user_id, revision=0, updated_at=now)
        )
        row = (
            conn.execute(
                sa.select(db.UserMemoryState.revision).where(db.UserMemoryState.user_id == user_id)
            )
            .mappings()
            .fetchone()
        )
        return int(row["revision"])

    @staticmethod
    def _bump_revision(conn: Session, user_id: str) -> int:
        MemoryRepository._ensure_revision(conn, user_id)
        now = utcnow()
        conn.execute(
            sa.update(db.UserMemoryState)
            .values(revision=db.UserMemoryState.revision + 1, updated_at=now)
            .where(db.UserMemoryState.user_id == user_id)
        )
        return int(
            conn.execute(
                sa.select(db.UserMemoryState.revision).where(db.UserMemoryState.user_id == user_id)
            )
            .mappings()
            .fetchone()["revision"]
        )

    def revision(self, user_id: str) -> int:
        with get_session(self.db_path) as conn:
            return self._ensure_revision(conn, user_id)

    def list(self, user_id: str, *, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        chosen = statuses or {"active", "candidate"}
        if not chosen <= FACT_STATUSES:
            raise ValueError("invalid memory status")
        fact = db.MemoryFact
        with get_session(self.db_path) as conn:
            rows = (
                conn.execute(
                    sa.select(fact.__table__)
                    .where(fact.user_id == user_id, fact.status.in_(sorted(chosen)))
                    .order_by(fact.category, fact.updated_at.desc(), fact.id)
                )
                .mappings()
                .all()
            )
        return [decode_fact(row) for row in rows]

    def snapshot(
        self, user_id: str, conn: Session | None = None
    ) -> tuple[int, list[dict[str, Any]]]:
        if conn is None:
            with get_session(self.db_path) as owned:
                return self.snapshot(user_id, owned)
        revision = self._ensure_revision(conn, user_id)
        rows = (
            conn.execute(
                sa.select(db.MemoryFact.__table__)
                .where(db.MemoryFact.user_id == user_id, db.MemoryFact.status == "active")
                .order_by(db.MemoryFact.category, db.MemoryFact.updated_at.desc(), db.MemoryFact.id)
            )
            .mappings()
            .fetchall()
        )
        return revision, [decode_fact(row) for row in rows]

    def get(self, user_id: str, fact_id: str, conn: Session | None = None) -> dict[str, Any]:
        if conn is None:
            with get_session(self.db_path) as owned:
                return self.get(user_id, fact_id, owned)
        row = (
            conn.execute(
                sa.select(db.MemoryFact.__table__).where(
                    db.MemoryFact.id == fact_id, db.MemoryFact.user_id == user_id
                )
            )
            .mappings()
            .fetchone()
        )
        if not row:
            raise MemoryNotFound("memory fact not found")
        return decode_fact(row)

    def create(
        self,
        user_id: str,
        *,
        category: str,
        value_text: str,
        polarity: str = "fact",
        scope_type: str = "global",
        scope_key: Any = None,
        status: str = "active",
        source_kind: str = "manual",
        sensitivity: str = "normal",
        source_conversation_id: str | None = None,
        evidence_sequences: list[int] | None = None,
        confidence: float = 1.0,
        supersedes_id: str | None = None,
        conn: Session | None = None,
    ) -> dict[str, Any]:
        if conn is None:
            with get_session(self.db_path) as owned:
                return self.create(
                    user_id,
                    category=category,
                    value_text=value_text,
                    polarity=polarity,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    status=status,
                    source_kind=source_kind,
                    sensitivity=sensitivity,
                    source_conversation_id=source_conversation_id,
                    evidence_sequences=evidence_sequences,
                    confidence=confidence,
                    supersedes_id=supersedes_id,
                    conn=owned,
                )
        if category not in FACT_CATEGORIES or polarity not in POLARITIES:
            raise ValueError("invalid memory fact")
        if status not in FACT_STATUSES or source_kind not in SOURCE_KINDS:
            raise ValueError("invalid memory metadata")
        if sensitivity not in {"normal", "protected"}:
            raise ValueError("invalid memory sensitivity")
        text = str(value_text).strip()
        normalized = normalize_value(text)
        if not normalized or len(text) > 500:
            raise ValueError("memory value must contain 1-500 characters")
        if is_prohibited_memory_value(text):
            raise ValueError("prohibited personal data cannot be stored as memory")
        scope_json = canonical_scope_key(scope_type, scope_key)
        fingerprint = memory_fingerprint(category, normalized, polarity, scope_type, scope_json)
        existing = (
            conn.execute(
                sa.select(db.MemoryFact.__table__).where(
                    db.MemoryFact.user_id == user_id, db.MemoryFact.fingerprint == fingerprint
                )
            )
            .mappings()
            .fetchone()
        )
        now = utcnow()
        evidence_json = json.dumps(
            sorted({int(value) for value in (evidence_sequences or [])}),
            separators=(",", ":"),
        )
        if existing:
            old_status = existing["status"]
            if old_status in {"deleted", "superseded"} and source_kind != "manual":
                # Replaying an extraction job must never resurrect something
                # the user forgot or a fact that a correction replaced.
                return self.get(user_id, existing["id"], conn)
            target_status = "active" if status == "active" or old_status == "active" else status
            conn.execute(
                sa.update(db.MemoryFact)
                .values(
                    status=target_status,
                    source_kind=source_kind,
                    sensitivity=sensitivity,
                    source_conversation_id=sa.func.coalesce(
                        source_conversation_id, db.MemoryFact.source_conversation_id
                    ),
                    evidence_sequences_json=evidence_json,
                    confidence=sa.func.max(db.MemoryFact.confidence, float(confidence)),
                    deleted_at=None,
                    updated_at=now,
                )
                .where(db.MemoryFact.id == existing["id"])
            )
            if target_status == "active" and old_status != "active":
                self._bump_revision(conn, user_id)
            return self.get(user_id, existing["id"], conn)
        fact_id = str(uuid.uuid4())
        conn.execute(
            sa.insert(db.MemoryFact).values(
                id=fact_id,
                user_id=user_id,
                category=category,
                value_text=text,
                normalized_value=normalized,
                polarity=polarity,
                scope_type=scope_type,
                scope_key=scope_json,
                status=status,
                source_kind=source_kind,
                sensitivity=sensitivity,
                source_conversation_id=source_conversation_id,
                evidence_sequences_json=evidence_json,
                confidence=max(0.0, min(float(confidence), 1.0)),
                supersedes_id=supersedes_id,
                fingerprint=fingerprint,
                created_at=now,
                updated_at=now,
            )
        )
        if status == "active":
            self._bump_revision(conn, user_id)
        return self.get(user_id, fact_id, conn)

    def replace(self, user_id: str, fact_id: str, **changes: Any) -> dict[str, Any]:
        with get_session(self.db_path, immediate=True) as conn:
            old = self.get(user_id, fact_id, conn)
            if old["status"] not in {"active", "candidate"}:
                raise ValueError("memory fact cannot be edited")
            conn.execute(
                sa.update(db.MemoryFact)
                .values(status="superseded", updated_at=utcnow())
                .where(db.MemoryFact.id == fact_id)
            )
            if old["status"] == "active":
                self._bump_revision(conn, user_id)
            return self.create(
                user_id,
                category=changes.get("category", old["category"]),
                value_text=changes.get("value_text", old["value_text"]),
                polarity=changes.get("polarity", old["polarity"]),
                scope_type=changes.get("scope_type", old["scope_type"]),
                scope_key=changes.get("scope_key", old["scope_key"]),
                status="active",
                source_kind="manual",
                sensitivity=old["sensitivity"],
                supersedes_id=fact_id,
                conn=conn,
            )

    def approve(self, user_id: str, fact_id: str) -> dict[str, Any]:
        with get_session(self.db_path, immediate=True) as conn:
            fact = self.get(user_id, fact_id, conn)
            if fact["status"] != "candidate":
                raise ValueError("only candidate memory can be approved")
            conn.execute(
                sa.update(db.MemoryFact)
                .values(status="active", updated_at=utcnow())
                .where(db.MemoryFact.id == fact_id)
            )
            self._bump_revision(conn, user_id)
            return self.get(user_id, fact_id, conn)

    def delete(self, user_id: str, fact_id: str, conn: Session | None = None) -> dict[str, Any]:
        if conn is None:
            with get_session(self.db_path, immediate=True) as owned:
                return self.delete(user_id, fact_id, owned)
        fact = self.get(user_id, fact_id, conn)
        if fact["status"] == "deleted":
            return fact
        now = utcnow()
        conn.execute(
            sa.update(db.MemoryFact)
            .values(status="deleted", deleted_at=now, updated_at=now)
            .where(db.MemoryFact.id == fact_id)
        )
        if fact["status"] == "active":
            self._bump_revision(conn, user_id)
        return self.get(user_id, fact_id, conn)

    def supersede(self, user_id: str, fact_id: str, conn: Session | None = None) -> dict[str, Any]:
        if conn is None:
            with get_session(self.db_path, immediate=True) as owned:
                return self.supersede(user_id, fact_id, owned)
        fact = self.get(user_id, fact_id, conn)
        if fact["status"] == "superseded":
            return fact
        if fact["status"] == "deleted":
            return fact
        conn.execute(
            sa.update(db.MemoryFact)
            .values(status="superseded", updated_at=utcnow())
            .where(db.MemoryFact.id == fact_id)
        )
        if fact["status"] == "active":
            self._bump_revision(conn, user_id)
        return self.get(user_id, fact_id, conn)

    @staticmethod
    def format_for_prompt(facts: list[dict[str, Any]]) -> str:
        if not facts:
            return "（尚无已确认的长期旅行记忆）"
        lines = []
        for fact in facts:
            scope = fact.get("scope_type", "global")
            scope_key = fact.get("scope_key") or {}
            scope_label = (
                "全局"
                if scope == "global"
                else f"{scope}:{json.dumps(scope_key, ensure_ascii=False)}"
            )
            lines.append(
                f"- [{fact.get('category')}/{fact.get('polarity')}/{scope_label}] "
                f"{fact.get('value_text')}"
            )
        return "\n".join(lines)


class ConversationMemoryRepository:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path
        self.facts = MemoryRepository(db_path)

    def ensure_snapshot(self, user_id: str, conversation_id: str, conn: Session) -> dict[str, Any]:
        row = (
            conn.execute(
                sa.select(db.ConversationMemoryState.__table__).where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                )
            )
            .mappings()
            .fetchone()
        )
        if row:
            return decode_memory_state(row)
        owner = (
            conn.execute(
                sa.select(db.Conversation.status).where(
                    db.Conversation.id == conversation_id, db.Conversation.user_id == user_id
                )
            )
            .mappings()
            .fetchone()
        )
        if not owner:
            raise MemoryNotFound("conversation not found")
        if owner["status"] == "archived":
            raise ArchivedConversationError("conversation_archived")
        revision, snapshot = self.facts.snapshot(user_id, conn)
        now = utcnow()
        conn.execute(
            sa.insert(db.ConversationMemoryState).values(
                conversation_id=conversation_id,
                user_id=user_id,
                profile_revision=revision,
                profile_snapshot_json=json.dumps(
                    snapshot, ensure_ascii=False, separators=(",", ":")
                ),
                created_at=now,
                updated_at=now,
            )
        )
        return self.get(user_id, conversation_id, conn)

    def get(
        self,
        user_id: str,
        conversation_id: str,
        conn: Session | None = None,
    ) -> dict[str, Any]:
        if conn is None:
            with get_session(self.db_path) as owned:
                return self.get(user_id, conversation_id, owned)
        row = (
            conn.execute(
                sa.select(db.ConversationMemoryState.__table__).where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                )
            )
            .mappings()
            .fetchone()
        )
        if not row:
            raise MemoryNotFound("conversation memory not initialized")
        return decode_memory_state(row)

    def update_summary(
        self,
        user_id: str,
        conversation_id: str,
        summary: dict[str, Any],
        through_sequence: int,
        estimated_tokens: int,
    ) -> dict[str, Any]:
        with get_session(self.db_path) as conn:
            now = utcnow()
            conn.execute(
                sa.update(db.ConversationMemoryState)
                .values(
                    summary_json=json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
                    summarized_through_sequence=through_sequence,
                    summary_count=db.ConversationMemoryState.summary_count + 1,
                    estimated_context_tokens=estimated_tokens,
                    updated_at=now,
                )
                .where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                    db.ConversationMemoryState.summarized_through_sequence < through_sequence,
                )
            )
            return self.get(user_id, conversation_id, conn)

    def record_estimate(self, user_id: str, conversation_id: str, tokens: int) -> None:
        with get_session(self.db_path) as conn:
            conn.execute(
                sa.update(db.ConversationMemoryState)
                .values(estimated_context_tokens=tokens, updated_at=utcnow())
                .where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                )
            )


class MemoryJobRepository:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = db_path

    def enqueue(
        self,
        user_id: str,
        conversation_id: str,
        kind: str,
        from_sequence: int,
        through_sequence: int,
        conn: Session | None = None,
    ) -> dict[str, Any] | None:
        if through_sequence < from_sequence or through_sequence <= 0:
            return None
        if kind not in {"pre_summary", "archive"}:
            raise ValueError("invalid memory job kind")
        if conn is None:
            with get_session(self.db_path) as owned:
                return self.enqueue(
                    user_id,
                    conversation_id,
                    kind,
                    from_sequence,
                    through_sequence,
                    owned,
                )
        now = utcnow()
        job_id = str(uuid.uuid4())
        conn.execute(
            sa.insert(db.MemoryExtractionJob)
            .prefix_with("OR IGNORE")
            .values(
                id=job_id,
                conversation_id=conversation_id,
                user_id=user_id,
                kind=kind,
                from_sequence=max(1, int(from_sequence)),
                through_sequence=int(through_sequence),
                status="pending",
                created_at=now,
                updated_at=now,
            )
        )
        row = (
            conn.execute(
                sa.select(db.MemoryExtractionJob.__table__).where(
                    db.MemoryExtractionJob.conversation_id == conversation_id,
                    db.MemoryExtractionJob.kind == kind,
                    db.MemoryExtractionJob.from_sequence == max(1, int(from_sequence)),
                    db.MemoryExtractionJob.through_sequence == int(through_sequence),
                )
            )
            .mappings()
            .fetchone()
        )
        return dict(row) if row else None

    @staticmethod
    def _deadline(seconds: float) -> str:
        if seconds <= 0:
            raise ValueError("lease duration must be positive")
        return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

    @staticmethod
    def require_lease(job: dict[str, Any], conn: Session) -> dict[str, Any]:
        row = (
            conn.execute(
                sa.select(db.MemoryExtractionJob.__table__).where(
                    db.MemoryExtractionJob.id == job["id"],
                    db.MemoryExtractionJob.status == "running",
                    db.MemoryExtractionJob.lease_owner == job.get("lease_owner"),
                    db.MemoryExtractionJob.lease_token == job.get("lease_token"),
                    db.MemoryExtractionJob.lease_expires_at > utcnow(),
                )
            )
            .mappings()
            .fetchone()
        )
        if not row:
            raise MemoryLeaseLost("memory extraction lease expired or replaced")
        return dict(row)

    def claim_next(self, owner: str, *, lease_seconds: float = 120) -> dict[str, Any] | None:
        if not owner:
            raise ValueError("lease owner is required")
        with get_session(self.db_path, immediate=True) as conn:
            now = utcnow()
            # Only abandoned leases are recoverable. Startup never resets live work.
            # NULL leases are jobs left by the pre-lease version after it was stopped.
            expired = (
                conn.execute(
                    sa.select(db.MemoryExtractionJob.__table__).where(
                        db.MemoryExtractionJob.status == "running",
                        sa.or_(
                            db.MemoryExtractionJob.lease_expires_at.is_(None),
                            db.MemoryExtractionJob.lease_expires_at <= now,
                        ),
                    )
                )
                .mappings()
                .fetchall()
            )
            for old in expired:
                terminal = int(old["attempts"]) >= 5
                conn.execute(
                    sa.update(db.MemoryExtractionJob)
                    .values(
                        status="failed" if terminal else "pending",
                        lease_owner=None,
                        lease_token=None,
                        lease_expires_at=None,
                        next_attempt_at=None,
                        last_error_code="LeaseExpired",
                        updated_at=now,
                    )
                    .where(db.MemoryExtractionJob.id == old["id"])
                )
                if terminal and old["kind"] == "archive":
                    conn.execute(
                        sa.update(db.ConversationMemoryState)
                        .values(
                            finalization_status="failed",
                            last_error_code="LeaseExpired",
                            updated_at=now,
                        )
                        .where(db.ConversationMemoryState.conversation_id == old["conversation_id"])
                    )
            row = (
                conn.execute(
                    sa.select(db.MemoryExtractionJob.__table__)
                    .where(
                        db.MemoryExtractionJob.status == "pending",
                        sa.or_(
                            db.MemoryExtractionJob.next_attempt_at.is_(None),
                            db.MemoryExtractionJob.next_attempt_at <= now,
                        ),
                    )
                    .order_by(db.MemoryExtractionJob.created_at, db.MemoryExtractionJob.id)
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
            if not row:
                return None
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(
                    status="running",
                    attempts=db.MemoryExtractionJob.attempts + 1,
                    lease_owner=owner,
                    lease_token=str(uuid.uuid4()),
                    lease_expires_at=self._deadline(lease_seconds),
                    updated_at=now,
                )
                .where(db.MemoryExtractionJob.id == row["id"])
            )
            return dict(
                conn.execute(
                    sa.select(db.MemoryExtractionJob.__table__).where(
                        db.MemoryExtractionJob.id == row["id"]
                    )
                )
                .mappings()
                .fetchone()
            )

    def renew(self, job: dict[str, Any], *, lease_seconds: float = 120) -> bool:
        with get_session(self.db_path, immediate=True) as conn:
            try:
                self.require_lease(job, conn)
            except MemoryLeaseLost:
                return False
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(lease_expires_at=self._deadline(lease_seconds), updated_at=utcnow())
                .where(db.MemoryExtractionJob.id == job["id"])
            )
            return True

    def release(self, job: dict[str, Any]) -> None:
        """Graceful shutdown releases only our own live attempt; keep its progress."""
        with get_session(self.db_path, immediate=True) as conn:
            self.require_lease(job, conn)
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(
                    status="pending",
                    attempts=sa.func.max(0, db.MemoryExtractionJob.attempts - 1),
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    next_attempt_at=None,
                    updated_at=utcnow(),
                )
                .where(db.MemoryExtractionJob.id == job["id"])
            )

    def complete(self, job: dict[str, Any]) -> None:
        with get_session(self.db_path, immediate=True) as conn:
            row = self.require_lease(job, conn)
            if row["applied_through_sequence"] < row["through_sequence"]:
                raise ValueError("memory job still has unapplied messages")
            now = utcnow()
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(
                    status="succeeded",
                    finished_at=now,
                    last_error_code=None,
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .where(db.MemoryExtractionJob.id == job["id"])
            )
            if row["kind"] == "archive":
                conn.execute(
                    sa.update(db.ConversationMemoryState)
                    .values(
                        finalization_status="succeeded",
                        finalized_at=now,
                        last_error_code=None,
                        updated_at=now,
                    )
                    .where(db.ConversationMemoryState.conversation_id == row["conversation_id"])
                )

    def fail(self, job: dict[str, Any], error_code: str) -> None:
        with get_session(self.db_path, immediate=True) as conn:
            row = self.require_lease(job, conn)
            attempts = int(row["attempts"])
            terminal = attempts >= 5
            delay = min(2 ** max(0, attempts - 1) * 30, 7200)
            next_at = None if terminal else self._deadline(delay)
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(
                    status="failed" if terminal else "pending",
                    next_attempt_at=next_at,
                    last_error_code=error_code,
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=utcnow(),
                )
                .where(db.MemoryExtractionJob.id == job["id"])
            )
            if terminal and row["kind"] == "archive":
                conn.execute(
                    sa.update(db.ConversationMemoryState)
                    .values(
                        finalization_status="failed",
                        last_error_code=error_code,
                        updated_at=utcnow(),
                    )
                    .where(db.ConversationMemoryState.conversation_id == row["conversation_id"])
                )

    def retry_archive(self, user_id: str, conversation_id: str) -> dict[str, Any]:
        with get_session(self.db_path, immediate=True) as conn:
            row = (
                conn.execute(
                    sa.select(db.MemoryExtractionJob.__table__)
                    .where(
                        db.MemoryExtractionJob.conversation_id == conversation_id,
                        db.MemoryExtractionJob.user_id == user_id,
                        db.MemoryExtractionJob.kind == "archive",
                    )
                    .order_by(db.MemoryExtractionJob.created_at.desc())
                    .limit(1)
                )
                .mappings()
                .fetchone()
            )
            if not row:
                raise MemoryNotFound("archive memory job not found")
            if row["status"] != "failed":
                raise ValueError("archive memory job is not failed")
            conn.execute(
                sa.update(db.MemoryExtractionJob)
                .values(
                    status="pending",
                    attempts=0,
                    next_attempt_at=None,
                    last_error_code=None,
                    updated_at=utcnow(),
                )
                .where(db.MemoryExtractionJob.id == row["id"])
            )
            conn.execute(
                sa.update(db.ConversationMemoryState)
                .values(finalization_status="pending", last_error_code=None, updated_at=utcnow())
                .where(
                    db.ConversationMemoryState.conversation_id == conversation_id,
                    db.ConversationMemoryState.user_id == user_id,
                )
            )
            return dict(
                conn.execute(
                    sa.select(db.MemoryExtractionJob.__table__).where(
                        db.MemoryExtractionJob.id == row["id"]
                    )
                )
                .mappings()
                .fetchone()
            )
