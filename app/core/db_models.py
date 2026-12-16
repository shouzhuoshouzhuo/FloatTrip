"""Typed mappings for the existing SQLite schema. JSON and ISO timestamps stay TEXT."""

from sqlalchemy import (
    REAL,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    username: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("username"),)


class Itinerary(Base):
    __tablename__ = "itineraries"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    parent_id: Mapped[str | None] = mapped_column(Text)
    query: Mapped[str] = mapped_column(Text)
    modification_notes: Mapped[str | None] = mapped_column(Text)
    destination: Mapped[str | None] = mapped_column(Text)
    start_date: Mapped[str | None] = mapped_column(Text)
    end_date: Mapped[str | None] = mapped_column(Text)
    plan_json: Mapped[str] = mapped_column(Text)
    planner_state_json: Mapped[str | None] = mapped_column(Text)
    lock_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[str] = mapped_column(Text)
    root_id: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    __table_args__ = (CheckConstraint("lock_version >= 1"),)


class UserProfile(Base):
    __tablename__ = "user_profiles"
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id"), primary_key=True, nullable=True
    )
    attraction_prefs: Mapped[str | None] = mapped_column(Text)
    food_prefs: Mapped[str | None] = mapped_column(Text)
    habit_prefs: Mapped[str | None] = mapped_column(Text)
    visited_destinations: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)


class ItineraryEnrichment(Base):
    __tablename__ = "itinerary_enrichments"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    itinerary_id: Mapped[str] = mapped_column(
        Text, ForeignKey("itineraries.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    route_fingerprint: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("kind IN ('restaurant','spot_tips')"),
        Index("idx_itinerary_enrichments_route", "itinerary_id", "kind", "route_fingerprint"),
        UniqueConstraint("itinerary_id", "kind", "route_fingerprint"),
    )


class OptimizerShadowRun(Base):
    __tablename__ = "optimizer_shadow_runs"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    itinerary_id: Mapped[str] = mapped_column(
        Text, ForeignKey("itineraries.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    profile_version: Mapped[str] = mapped_column(Text)
    candidate_pool_fingerprint: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    result_json: Mapped[str | None] = mapped_column(Text)
    error_text: Mapped[str | None] = mapped_column(Text)
    first_user_edit_at: Mapped[str | None] = mapped_column(Text)
    edited_route_fingerprint: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("status IN ('running','succeeded','failed')"),
        Index("idx_optimizer_shadow_itinerary", "itinerary_id", "profile_version"),
        UniqueConstraint("itinerary_id", "profile_version", "candidate_pool_fingerprint"),
    )


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(Text, server_default=text("''"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    archived_at: Mapped[str | None] = mapped_column(Text)
    last_viewed_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("status IN ('active','archived')"),
        Index("idx_conversations_owner_updated", "user_id", updated_at.desc(), id.desc()),
    )


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    artifacts_json: Mapped[str] = mapped_column(Text, server_default=text("'[]'"))
    sequence: Mapped[int] = mapped_column(Integer)
    related_run_id: Mapped[str | None] = mapped_column(Text)
    related_itinerary_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant', 'system')"),
        Index("idx_messages_conversation_sequence", "conversation_id", "sequence"),
        UniqueConstraint("conversation_id", "sequence"),
    )


class PlanningBrief(Base):
    __tablename__ = "planning_briefs"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(Text)
    data_json: Mapped[str] = mapped_column(Text)
    missing_fields_json: Mapped[str] = mapped_column(Text, server_default=text("'[]'"))
    submission_snapshot_json: Mapped[str | None] = mapped_column(Text)
    submitted_run_id: Mapped[str | None] = mapped_column(Text)
    memory_projection_json: Mapped[str | None] = mapped_column(Text)
    memory_match_status: Mapped[str] = mapped_column(Text, server_default=text("'none'"))
    memory_match_error_code: Mapped[str | None] = mapped_column(Text)
    memory_context_fingerprint: Mapped[str | None] = mapped_column(Text)
    memory_matched_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    submitted_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("status IN ('collecting', 'ready', 'submitted', 'discarded')"),
        Index(
            "idx_one_active_brief_per_conversation",
            "conversation_id",
            unique=True,
            sqlite_where=text("status IN ('collecting', 'ready')"),
        ),
        Index("idx_briefs_conversation_status", "conversation_id", "status", updated_at.desc()),
    )


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    conversation_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    concurrency_key: Mapped[str] = mapped_column(Text)
    request_snapshot_json: Mapped[str] = mapped_column(Text)
    disconnect_policy: Mapped[str] = mapped_column(Text, server_default=text("'continue'"))
    retry_of_run_id: Mapped[str | None] = mapped_column(Text, ForeignKey("runs.id"))
    result_itinerary_id: Mapped[str | None] = mapped_column(Text, ForeignKey("itineraries.id"))
    error_public_json: Mapped[str | None] = mapped_column(Text)
    error_internal: Mapped[str | None] = mapped_column(Text)
    outstanding_interaction_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    queued_at: Mapped[str] = mapped_column(Text)
    started_at: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("kind IN ('chat', 'travel_plan', 'revision', 'spot_tips')"),
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting_user', 'succeeded', 'failed', 'cancelled')"
        ),
        CheckConstraint("disconnect_policy IN ('continue', 'cancel')"),
        Index("idx_runs_conversation", "conversation_id", "created_at", "id"),
        Index("idx_runs_owner_active", "user_id", "status", updated_at.desc()),
        Index("idx_runs_queue", "status", "queued_at", "id"),
    )


class RunEvent(Base):
    __tablename__ = "run_events"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    run_id: Mapped[str] = mapped_column(Text, ForeignKey("runs.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    durable: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        Index("idx_run_events_replay", "run_id", "sequence"),
        UniqueConstraint("run_id", "sequence"),
    )


class RunInteractionResponse(Base):
    __tablename__ = "run_interaction_responses"
    run_id: Mapped[str] = mapped_column(
        Text, ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
    )
    interaction_id: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("messages.id", ondelete="SET NULL")
    )
    value_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (Index("idx_run_interaction_message", "message_id"),)


class UserMemoryState(Base):
    __tablename__ = "user_memory_states"
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, nullable=True
    )
    revision: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    updated_at: Mapped[str] = mapped_column(Text)


class MemoryFact(Base):
    __tablename__ = "memory_facts"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(Text)
    value_text: Mapped[str] = mapped_column(Text)
    normalized_value: Mapped[str] = mapped_column(Text)
    polarity: Mapped[str] = mapped_column(Text)
    scope_type: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text, server_default=text("'{}'"))
    status: Mapped[str] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(Text)
    sensitivity: Mapped[str] = mapped_column(Text, server_default=text("'normal'"))
    source_conversation_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="SET NULL")
    )
    evidence_sequences_json: Mapped[str] = mapped_column(Text, server_default=text("'[]'"))
    confidence: Mapped[float] = mapped_column(REAL, server_default=text("1.0"))
    supersedes_id: Mapped[str | None] = mapped_column(Text, ForeignKey("memory_facts.id"))
    fingerprint: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    deleted_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint(
            "category IN ( 'attraction_preference','food_preference','dietary_requirement', 'travel_pace','budget_style','transport_preference', 'accommodation_preference','schedule_preference','companion_context', 'accessibility_need','destination_history','other_travel_preference' )"
        ),
        CheckConstraint("polarity IN ('prefer','avoid','require','fact')"),
        CheckConstraint(
            "scope_type IN ('global','destination','companion','destination_companion')"
        ),
        CheckConstraint("status IN ('active','candidate','superseded','deleted')"),
        CheckConstraint("source_kind IN ('explicit_chat','inferred_chat','manual','legacy')"),
        CheckConstraint("sensitivity IN ('normal','protected')"),
        Index("idx_memory_facts_scope", "user_id", "scope_type", "normalized_value"),
        Index("idx_memory_facts_owner_status", "user_id", "status", updated_at.desc()),
        UniqueConstraint("user_id", "fingerprint"),
    )


class ConversationMemoryState(Base):
    __tablename__ = "conversation_memory_states"
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True, nullable=True
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    profile_revision: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    profile_snapshot_json: Mapped[str] = mapped_column(Text, server_default=text("'[]'"))
    summary_json: Mapped[str | None] = mapped_column(Text)
    summarized_through_sequence: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    summary_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    estimated_context_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    finalization_status: Mapped[str] = mapped_column(Text, server_default=text("'none'"))
    finalized_at: Mapped[str | None] = mapped_column(Text)
    last_error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("finalization_status IN ('none','pending','succeeded','failed')"),
    )


class MemoryExtractionJob(Base):
    __tablename__ = "memory_extraction_jobs"
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    from_sequence: Mapped[int] = mapped_column(Integer)
    through_sequence: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[str | None] = mapped_column(Text)
    last_error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_token: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[str | None] = mapped_column(Text)
    applied_through_sequence: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    __table_args__ = (
        CheckConstraint("kind IN ('pre_summary','archive')"),
        CheckConstraint("status IN ('pending','running','succeeded','failed')"),
        Index("idx_memory_jobs_claim", "status", "next_attempt_at", "created_at"),
        UniqueConstraint("conversation_id", "kind", "from_sequence", "through_sequence"),
    )
