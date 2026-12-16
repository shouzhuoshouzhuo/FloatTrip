"""Asynchronous, route-versioned attraction-tip enrichment."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.core.enrichments import load_payload, save_payload
from app.planning.nodes import make_spot_tips_node
from app.planning.schemas import TravelPlanState


def load_tip_enrichment(itinerary_id: str, user_id: str, fingerprint: str, conn: Session) -> dict[str, Any] | None:
    return load_payload(conn, itinerary_id, user_id, "spot_tips", fingerprint)


def save_tip_enrichment(itinerary_id: str, user_id: str, fingerprint: str, tips: dict[str, str], conn: Session) -> None:
    save_payload(conn, itinerary_id, user_id, "spot_tips", {"route_fingerprint": fingerprint, "tips": tips})


async def generate_tip_enrichment(plan: dict[str, Any], planner_state: dict[str, Any]) -> dict[str, str]:
    route = []
    for day in plan.get("days") or []:
        route.append({
            "day": day.get("day"), "theme": day.get("theme", ""),
            "spots": [
                {"name": item.get("name"), "period": item.get("period"),
                 "start_time": item.get("start_time"), "end_time": item.get("end_time")}
                for item in day.get("timeline") or [] if item.get("type") == "attraction"
            ],
        })
    state = TravelPlanState(
        query=str(planner_state.get("query") or plan.get("query") or "旅行行程"),
        destination=plan.get("destination"), days=len(route), route=route,
        travel_start_date=(date.fromisoformat(plan["start_date"]) if plan.get("start_date") else None),
        weather_forecast=plan.get("weather_forecast") or [],
        effective_constraints=plan.get("effective_constraints") or [],
    )
    result = await make_spot_tips_node(None)(state)
    tips = dict(result.get("spot_tips") or {})
    if any(day["spots"] for day in route) and not tips:
        # The legacy graph node intentionally swallows provider failures so a
        # formal planning run can finish.  In the independent worker an empty
        # result is a failed enrichment: persisting it as success would hide
        # the retry action from the user.
        raise RuntimeError("spot tips returned no usable attraction tips")
    return tips
