"""Advisory event-based timing, never a new route or physical location estimate."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ZONE = "Europe/Berlin"
GRACE_SECONDS = 300
ANCHOR_MAX_AGE_SECONDS = 1800


def _start(release, zone):
    # Reject nonexistent and ambiguous civil start times rather than choose a fold.
    civil = datetime.combine(date.fromisoformat(release["delivery_date"]),
                             datetime.strptime(release["shift_start"], "%H:%M").time())
    candidates = set()
    for fold in (0, 1):
        utc = civil.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == civil:
            candidates.add(utc)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _stamp(value, zone):
    return value.astimezone(zone).isoformat(timespec="seconds")


def route_timing(release, route, progress, orders, now):
    """Compute only the next pending ETA from a recent contiguous delivered prefix.

    The anchor is server receipt of delivery, used as a departure proxy.
    No speed, traffic, positioning, legal compliance or actual arrival claim.
    """
    try:
        zone = ZoneInfo(ZONE)
    except ZoneInfoNotFoundError:
        return {"available": False, "reason": "timezone_unavailable"}
    start = _start(release, zone)
    if start is None:
        return {"available": False, "reason": "ambiguous_start"}
    active = (release["status"] == "released"
              and now.astimezone(zone).date().isoformat() == release["delivery_date"])
    details = route["stops_detail"]
    states = progress["stops"]
    delivered_prefix = 0
    for stop in states:
        if stop["status"] != "delivered":
            break
        delivered_prefix += 1
    # Require an uninterrupted delivered prefix followed only by pending stops.
    next_index = delivered_prefix
    estimate = None
    anchor = None
    if (active and 0 < next_index < len(states)
            and all(s["status"] == "pending" for s in states[next_index:])):
        candidate = datetime.fromisoformat(states[next_index - 1]["recorded_at"])
        age = (now - candidate).total_seconds()
        if (candidate.tzinfo is not None and candidate >= start
                and 0 <= age <= ANCHOR_MAX_AGE_SECONDS):
            remaining = details[next_index]["arrival_seconds"] - details[next_index - 1]["departure_seconds"]
            predicted = candidate + timedelta(seconds=remaining)
            if remaining >= 0 and predicted >= now:
                estimate, anchor = predicted, candidate
    result = []
    for i, (detail, state) in enumerate(zip(details, states)):
        planned = start + timedelta(seconds=detail["arrival_seconds"])
        latest_offset = orders.get(state["order_id"], {}).get("latest_seconds")
        latest = start + timedelta(seconds=latest_offset) if latest_offset is not None else None
        overdue = active and state["status"] == "pending" and now > planned + timedelta(seconds=GRACE_SECONDS)
        eta = estimate if i == next_index else None
        result.append({
            "sequence": state["sequence"],
            "planned_arrival": _stamp(planned, zone),
            "latest_arrival": _stamp(latest, zone) if latest is not None else None,
            "unreported_overdue": overdue,
            "estimated_arrival": _stamp(eta, zone) if eta is not None else None,
            "anchor_reported_at": _stamp(anchor, zone) if eta is not None else None,
            "estimated_delay_seconds": round((eta - planned).total_seconds()) if eta is not None else None,
            "estimated_window_miss": eta > latest if eta is not None and latest is not None else None,
        })
    return {"available": True, "timezone": ZONE, "live": active,
            "as_of": _stamp(now, zone), "stops": result}
