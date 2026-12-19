"""Pure-Python geographic boundary and locality matching for business discovery."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Optional, Sequence


def normalize_place_text(value: Optional[str]) -> str:
    """Normalize multilingual place names (Latin, Arabic, CJK, etc.) for comparison."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().strip()
    if not text:
        return ""
    return " ".join(re.findall(r"[^\W_]+", text, re.UNICODE))


def _ring_bbox(ring: Sequence[Sequence[float]]) -> tuple[float, float, float, float]:
    xs = [float(pt[0]) for pt in ring]
    ys = [float(pt[1]) for pt in ring]
    return (min(ys), min(xs), max(ys), max(xs))


def geojson_bbox(geojson: Optional[dict[str, Any]]) -> Optional[tuple[float, float, float, float]]:
    """Return ``(south, west, north, east)`` enclosing a GeoJSON Polygon/MultiPolygon."""
    if not isinstance(geojson, dict):
        return None
    gtype = geojson.get("type")
    coords = geojson.get("coordinates")
    if not coords or gtype not in {"Polygon", "MultiPolygon"}:
        return None
    polygons = [coords] if gtype == "Polygon" else coords
    south, west, north, east = 90.0, 180.0, -90.0, -180.0
    found = False
    for poly in polygons:
        if not poly or not poly[0]:
            continue
        for pt in poly[0]:
            if len(pt) < 2:
                continue
            lon, lat = float(pt[0]), float(pt[1])
            south = min(south, lat)
            north = max(north, lat)
            west = min(west, lon)
            east = max(east, lon)
            found = True
    return (south, west, north, east) if found else None


def _point_near_segment(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    tol: float,
) -> bool:
    """Whether point (px, py) lies within ``tol`` degrees of segment (x1,y1)-(x2,y2)."""
    dx, dy = x2 - x1, y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-18:
        return (px - x1) ** 2 + (py - y1) ** 2 <= tol * tol
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg_len_sq))
    cx, cy = x1 + t * dx, y1 + t * dy
    return (px - cx) ** 2 + (py - cy) ** 2 <= tol * tol


def _point_in_ring(lat: float, lon: float, ring: Sequence[Sequence[float]], *, edge_tol: float = 0.0015) -> bool:
    """Ray-casting point-in-ring test over GeoJSON ``[lon, lat]`` coordinates."""
    n = len(ring)
    if n < 3:
        return False
    min_y, min_x, max_y, max_x = _ring_bbox(ring)
    if lat < min_y - edge_tol or lat > max_y + edge_tol or lon < min_x - edge_tol or lon > max_x + edge_tol:
        return False

    inside = False
    x1, y1 = float(ring[0][0]), float(ring[0][1])
    for i in range(1, n + 1):
        pt = ring[i % n]
        x2, y2 = float(pt[0]), float(pt[1])
        if edge_tol > 0.0 and _point_near_segment(lon, lat, x1, y1, x2, y2, edge_tol):
            return True
        if (y1 > lat) != (y2 > lat):
            x_intersect = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
            if lon < x_intersect:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _point_in_polygon(lat: float, lon: float, polygon: Sequence[Sequence[Sequence[float]]], *, edge_tol: float = 0.0015) -> bool:
    if not polygon or not polygon[0]:
        return False
    if not _point_in_ring(lat, lon, polygon[0], edge_tol=edge_tol):
        return False
    # Exclude interior holes (enclaves of other jurisdictions) strictly.
    for hole in polygon[1:]:
        if hole and _point_in_ring(lat, lon, hole, edge_tol=0.0):
            return False
    return True


def point_in_geojson(
    lat: float,
    lon: float,
    geojson: Optional[dict[str, Any]],
    *,
    edge_tol: float = 0.0015,
) -> bool:
    """Return True if ``(lat, lon)`` lies inside a GeoJSON Polygon or MultiPolygon."""
    if not isinstance(geojson, dict):
        return False
    gtype = geojson.get("type")
    coords = geojson.get("coordinates")
    if not coords:
        return False
    if gtype == "Polygon":
        return _point_in_polygon(lat, lon, coords, edge_tol=edge_tol)
    if gtype == "MultiPolygon":
        return any(_point_in_polygon(lat, lon, poly, edge_tol=edge_tol) for poly in coords)
    return False


def _locality_matches_aliases(locality: Optional[str], address: Optional[str], aliases: set[str]) -> bool:
    """Whether a locality/address text clearly matches any target city alias."""
    if not aliases:
        return False
    norm_loc = normalize_place_text(locality)
    if norm_loc:
        if norm_loc in aliases:
            return True
        # Match multi-part strings like "Dubai, UAE", "Dubai Design District",
        # or "Al Quoz - Dubai - United Arab Emirates".
        for alias in aliases:
            if len(alias) >= 3 and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", norm_loc):
                return True
    norm_addr = normalize_place_text(address)
    if norm_addr:
        for alias in aliases:
            if len(alias) >= 3 and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", norm_addr):
                return True
    return False


def is_within_requested_area(
    *,
    lat: Optional[float],
    lon: Optional[float],
    locality: Optional[str],
    address: Optional[str] = None,
    country: Optional[str] = None,
    target_city: str = "",
    target_country: str = "",
    alt_names: Iterable[str] = (),
    boundary_geojson: Optional[dict[str, Any]] = None,
    bbox: Optional[tuple[float, float, float, float]] = None,
) -> tuple[bool, str]:
    """Determine whether a discovered place belongs to the requested city/area.

    Priority:
    1. Explicit country code mismatch always rejects.
    2. When an authoritative GeoJSON city polygon and coordinates exist, use
       exact point-in-polygon containment so subdistricts, boroughs, Arabic/local
       script names, and blank locality fields inside the city are accepted while
       neighboring cities inside the rectangular bbox are rejected.
    3. When no polygon is available, fall back to multilingual alias/substring
       matching on locality/address plus bbox containment for blank localities.
    """
    t_country = (target_country or "").strip().upper()
    r_country = (country or "").strip().upper()
    if t_country and r_country and len(t_country) == 2 and len(r_country) == 2 and t_country != r_country:
        return False, f"country_mismatch:{r_country}!={t_country}"

    has_coords = lat is not None and lon is not None
    has_polygon = isinstance(boundary_geojson, dict) and boundary_geojson.get("type") in {"Polygon", "MultiPolygon"}

    if has_polygon and has_coords:
        if point_in_geojson(float(lat), float(lon), boundary_geojson):
            return True, "inside_boundary_polygon"
        return False, "outside_boundary_polygon"

    # Without a polygon, check bbox first if provided.
    if bbox is not None and has_coords:
        south, west, north, east = bbox
        if not (south <= float(lat) <= north and west <= float(lon) <= east):
            return False, "outside_bbox"

    aliases = {
        norm
        for raw in (target_city, *alt_names)
        for norm in (normalize_place_text(raw),)
        if norm
    }
    if not aliases:
        return True, "no_city_constraint"

    norm_loc = normalize_place_text(locality)
    if not norm_loc:
        # Empty string "" or NULL locality within the requested bbox/country is retained.
        return True, "blank_locality_in_area"

    if _locality_matches_aliases(locality, address, aliases):
        return True, "locality_alias_match"

    return False, f"locality_mismatch:{norm_loc}"
