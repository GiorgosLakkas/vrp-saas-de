"""Google Maps directions URL generation for drivers, outside the solver.

Google Maps URLs support up to nine waypoints on some desktop platforms
but only three in mobile browsers. The default of three avoids silently
dropping stops on drivers' phones. Each leg's origin is the previous leg's
destination, and the final leg always returns to the depot.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from urllib.parse import urlencode

Coordinate = tuple[float, float]  # (lat, lon)
BASE_URL = "https://www.google.com/maps/dir/?"


def _point(point: Coordinate) -> str:
    lat, lon = point
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("invalid navigation coordinates")
    return f"{lat:.6f},{lon:.6f}"


def google_maps_leg_urls(
    depot: Coordinate,
    stops: Sequence[Coordinate],
    *,
    max_waypoints: int = 3,
) -> list[str]:
    """Create consecutive, URL-encoded directions links with no lost stops.

    Set max_waypoints=9 for desktop-only usage; leave 3 for universal mobile
    links. Every customer stop occurs exactly once as a destination or waypoint,
    except the joining point repeated as the next leg's origin.
    """
    if not 1 <= max_waypoints <= 9:
        raise ValueError("max_waypoints must be between 1 and 9")
    if not stops:
        return []
    nodes = [depot, *stops, depot]
    links: list[str] = []
    index = 0
    while index < len(nodes) - 1:
        last = min(index + max_waypoints + 1, len(nodes) - 1)
        data = {
            "api": "1",
            "origin": _point(nodes[index]),
            "destination": _point(nodes[last]),
            "travelmode": "driving",
        }
        between = nodes[index + 1:last]
        if between:
            data["waypoints"] = "|".join(map(_point, between))
        url = BASE_URL + urlencode(data)
        if len(url) > 2048:
            raise ValueError("Google Maps URL too long")
        links.append(url)
        index = last
    return links
