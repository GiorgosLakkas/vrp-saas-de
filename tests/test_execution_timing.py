"""Deterministic timing and API isolation checks."""
from datetime import datetime, timezone

from app.services.execution_timing import route_timing
from test_execution import setup_release
from test_planning import workspace


def utc(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def fixture():
    release = {"delivery_date": "2026-12-01", "shift_start": "06:00", "status": "released"}
    route = {"stops_detail": [
        {"arrival_seconds": 600, "departure_seconds": 660},
        {"arrival_seconds": 1200, "departure_seconds": 1260},
        {"arrival_seconds": 1800, "departure_seconds": 1860},
    ]}
    progress = {"stops": [
        {"sequence": 1, "order_id": "A", "status": "delivered", "recorded_at": "2026-12-01T05:20:00+00:00"},
        {"sequence": 2, "order_id": "B", "status": "pending", "recorded_at": None},
        {"sequence": 3, "order_id": "C", "status": "pending", "recorded_at": None},
    ]}
    return release, route, progress, {"B": {"latest_seconds": 1500}}


def test_recent_prefix_estimate_and_overdue():
    args = fixture()
    result = route_timing(*args, utc("2026-12-01T05:26:00+00:00"))
    first, second, third = result["stops"]
    assert first["estimated_arrival"] is None
    assert second["planned_arrival"] == "2026-12-01T06:20:00+01:00"
    assert second["estimated_arrival"] == "2026-12-01T06:29:00+01:00"
    assert second["estimated_delay_seconds"] == 540
    assert second["estimated_window_miss"] is True
    assert second["unreported_overdue"] is True
    assert third["estimated_arrival"] is None


def test_suppresses_unreliable_estimates():
    for status in ("arrived", "failed", "skipped", "delivered"):
        args = fixture()
        args[2]["stops"][2]["status"] = status
        assert route_timing(*args, utc("2026-12-01T05:26:00+00:00"))["stops"][1]["estimated_arrival"] is None
    args = fixture()
    assert route_timing(*args, utc("2026-12-01T05:30:00+00:00"))["stops"][1]["estimated_arrival"] is None
    args[0]["status"] = "cancelled"
    result = route_timing(*args, utc("2026-12-01T05:26:00+00:00"))
    assert not result["live"] and not result["stops"][1]["unreported_overdue"]
    args = fixture()
    result = route_timing(*args, utc("2026-12-02T05:26:00+00:00"))
    assert not result["live"] and result["stops"][1]["estimated_arrival"] is None


def test_dst_rejects_ambiguous_and_missing_start():
    for day in ("2026-03-29", "2026-10-25"):
        args = fixture()
        args[0].update(delivery_date=day, shift_start="02:30")
        assert route_timing(*args, utc("2026-12-01T05:26:00+00:00")) == {
            "available": False, "reason": "ambiguous_start"}
    args = fixture()
    args[0].update(delivery_date="2026-03-29", shift_start="01:55")
    result = route_timing(*args, utc("2026-03-29T01:00:00+00:00"))
    assert result["stops"][0]["planned_arrival"] == "2026-03-29T03:05:00+02:00"


def test_timing_opt_in_and_company_access(workspace):
    client,ha,hv,hb,first,_,_,release,_,url,_ = setup_release(workspace)
    assert "timing" not in client.get(url+"/progress",headers=ha).json()["routes"][0]
    path = url+"/progress?include_timing=true"
    assert client.get(path,headers=hb).status_code == 404
    assert client.get(path,headers={"Authorization":"Bearer "+first}).status_code == 401
    response = client.get(path,headers=hv)
    assert response.status_code == 200
    timing = response.json()["routes"][0]["timing"]
    assert timing["available"] and timing["timezone"] == "Europe/Berlin"
    assert timing["stops"][0]["estimated_arrival"] is None
    assert client.get(url,headers=ha).json() == release
