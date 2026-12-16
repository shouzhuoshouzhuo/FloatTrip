"""用户记忆读写：偏好提取、行程保存、历史查询。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core import db_models as db

# ─── 行程保存 / 查询 ─────────────────────────────────────────


def save_itinerary(
    user_id: str,
    plan: dict,
    query: str,
    conn: Session,
    *,
    parent_id: str | None = None,
    modification_notes: str | None = None,
    planner_state: dict | None = None,
) -> str:
    plan_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    root_id = plan_id
    version = 1
    if parent_id:
        parent = (
            conn.execute(
                sa.select(db.Itinerary.id, db.Itinerary.root_id, db.Itinerary.version).where(
                    db.Itinerary.id == parent_id, db.Itinerary.user_id == user_id
                )
            )
            .mappings()
            .fetchone()
        )
        if not parent:
            raise ValueError("base itinerary not found or not owned by user")
        root_id = parent["root_id"] or parent["id"]
        version = int(parent["version"] or 1) + 1
    conn.execute(
        sa.insert(db.Itinerary).values(
            id=plan_id,
            user_id=user_id,
            parent_id=parent_id,
            query=query,
            modification_notes=modification_notes,
            destination=plan.get("destination", ""),
            start_date=plan.get("start_date", ""),
            end_date=plan.get("end_date", ""),
            plan_json=json.dumps(plan, ensure_ascii=False),
            planner_state_json=(
                json.dumps(planner_state, ensure_ascii=False) if planner_state else None
            ),
            root_id=root_id,
            version=version,
            created_at=now,
        )
    )
    return plan_id


def load_itinerary(plan_id: str, conn: Session) -> dict | None:
    row = (
        conn.execute(
            sa.select(
                db.Itinerary.id,
                db.Itinerary.parent_id,
                db.Itinerary.root_id,
                db.Itinerary.version,
                db.Itinerary.lock_version,
                db.Itinerary.plan_json,
                db.Itinerary.modification_notes,
                db.Itinerary.planner_state_json,
            ).where(db.Itinerary.id == plan_id)
        )
        .mappings()
        .fetchone()
    )
    if not row:
        return None
    return {
        "plan": json.loads(row["plan_json"]),
        "id": row["id"],
        "parent_id": row["parent_id"],
        "root_id": row["root_id"] or row["id"],
        "version": int(row["version"] or 1),
        "lock_version": int(row["lock_version"] or 1),
        "modification_notes": row["modification_notes"],
        "planner_state": json.loads(row["planner_state_json"])
        if row["planner_state_json"]
        else None,
    }


def update_plan_json(
    plan_id: str,
    user_id: str,
    new_plan: dict,
    conn: Session,
    *,
    expected_lock_version: int,
) -> bool:
    """用乐观锁更新行程；版本已变化时不覆盖其他请求的编辑。"""
    cur = conn.execute(
        sa.update(db.Itinerary)
        .values(
            plan_json=json.dumps(new_plan, ensure_ascii=False),
            lock_version=db.Itinerary.lock_version + 1,
        )
        .where(
            db.Itinerary.id == plan_id,
            db.Itinerary.user_id == user_id,
            db.Itinerary.lock_version == expected_lock_version,
        )
    )
    return cur.rowcount > 0


def list_itineraries(user_id: str, conn: Session) -> list[dict[str, Any]]:
    rows = (
        conn.execute(
            sa.select(
                db.Itinerary.id,
                db.Itinerary.parent_id,
                db.Itinerary.root_id,
                db.Itinerary.version,
                db.Itinerary.destination,
                db.Itinerary.start_date,
                db.Itinerary.end_date,
                db.Itinerary.created_at,
            )
            .where(db.Itinerary.user_id == user_id)
            .order_by(db.Itinerary.created_at.desc())
            .limit(50)
        )
        .mappings()
        .fetchall()
    )
    return [dict(r) for r in rows]


def list_itineraries_page(
    user_id: str,
    conn: Session,
    *,
    limit: int,
    cursor: tuple[str, str] | None = None,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    """Return a stable, cursor-paginated history slice ordered newest first."""
    item = db.Itinerary
    stmt = sa.select(
        item.id,
        item.parent_id,
        item.root_id,
        item.version,
        item.destination,
        item.start_date,
        item.end_date,
        item.created_at,
    ).where(item.user_id == user_id)
    if cursor:
        stmt = stmt.where(sa.tuple_(item.created_at, item.id) < cursor)
    rows = (
        conn.execute(stmt.order_by(item.created_at.desc(), item.id.desc()).limit(limit + 1))
        .mappings()
        .all()
    )
    has_more = len(rows) > limit
    items = [dict(row) for row in rows[:limit]]
    next_cursor = None
    if has_more and items:
        tail = items[-1]
        next_cursor = (str(tail["created_at"]), str(tail["id"]))
    return items, next_cursor


def summarize_plan_for_prompt(plan: dict) -> str:
    """提取行程摘要用于 planner 修改模式的 prompt 注入。"""
    lines = [
        f"目的地：{plan.get('destination', '')}，{plan.get('start_date', '')} 至 {plan.get('end_date', '')}"
    ]
    for day in plan.get("days", []):
        spots = [t["name"] for t in day.get("timeline", []) if t.get("type") == "attraction"]
        lines.append(f"第{day['day']}天（{day.get('date', '')}）：{'、'.join(spots) or '无景点'}")
    return "\n".join(lines)
