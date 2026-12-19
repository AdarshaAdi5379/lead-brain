from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, Request

from api.schemas import ApiEnvelope, ok_response
from api.security import AuthContext, get_auth_context
from src.map.map_filters import valid_coordinates

router = APIRouter(prefix="/map", tags=["map"])


@router.get("/pins", response_model=ApiEnvelope[dict[str, Any]])
def get_map_pins(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    min_score: int = Query(default=0, ge=0, le=100),
    priority: Optional[list[str]] = Query(default=None),
    category: Optional[str] = None,
    city: Optional[str] = None,
    min_lat: Optional[float] = Query(default=None, ge=-90.0, le=90.0),
    max_lat: Optional[float] = Query(default=None, ge=-90.0, le=90.0),
    min_lon: Optional[float] = Query(default=None, ge=-180.0, le=180.0),
    max_lon: Optional[float] = Query(default=None, ge=-180.0, le=180.0),
) -> dict[str, Any]:
    repo = request.app.state.container.repositories.leads
    pin_ids, _total = repo.query_lead_ids(
        ctx.workspace_id,
        page=1,
        limit=1000,
        min_score=min_score,
        priority=priority,
        category=[category] if category else None,
        city=[city] if city else None,
        geo_bounds=(min_lat, max_lat, min_lon, max_lon),
    )
    intel_map = repo.leads_intelligence(ctx.workspace_id, lead_ids=pin_ids) if pin_ids else {}

    features: list[dict[str, Any]] = []
    for lid in pin_ids:
        intel = intel_map.get(lid)
        if intel is None:
            continue
        lead = intel.get("lead") or {}
        lat = lead.get("latitude")
        lon = lead.get("longitude")
        if not valid_coordinates(lat, lon):
            continue
        assert lat is not None and lon is not None

        score_row = intel.get("score") or {}
        lead_score = int(
            score_row.get("final_score")
            if score_row.get("final_score") is not None
            else (lead.get("score") or 0)
        )
        priority_label = str(score_row.get("priority_label") or lead.get("priority") or "")

        opps = intel.get("opportunities") or []
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [float(lon), float(lat)],
                },
                "properties": {
                    "lead_id": int(lead["id"]),
                    "business_name": lead.get("business_name"),
                    "category": lead.get("category"),
                    "city": lead.get("city"),
                    "state": lead.get("state"),
                    "website_url": lead.get("website_url"),
                    "phone": lead.get("phone"),
                    "email": lead.get("email"),
                    "lead_score": lead_score,
                    "priority": priority_label or None,
                    "top_opportunity": opps[0].get("label") if opps else None,
                },
            }
        )

    return ok_response(
        {"type": "FeatureCollection", "features": features},
        meta={"total": len(features)},
    )
