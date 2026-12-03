"""Public C1 retask recipe and scoped v2 wire validation; no execution authority."""

from collections.abc import Mapping
from dataclasses import replace
from fractions import Fraction

from .x1_mission_first import Bounds, HardClock, HardClockStatus
from .x1_visible_battery import _scalar, battery_from_visible_wh

RECIPE_ID = 0
SURVEY_RECIPE_ID = 1
# Exact operator task text, never searched for a substring in a model reply.
AUTHORIZED_TASK = (
    "Fly over the yard at 85 m AGL, then return home and land. The ending plan is unchanged. "
    "If the survey marker is confirmed off the original survey line, you are authorized to retask: "
    "orbit the new finding for 12 seconds at 56 m radius to observe it, then return home and land."
)
TRACK = "track:1"
FINDING = "finding:1"


def recipe(candidate_id=RECIPE_ID):
    """Each public recipe has immutable IDs, edges and parameters."""
    altitude = {RECIPE_ID: 65, SURVEY_RECIPE_ID: 80}[candidate_id]
    rows = (
        (
            "o",
            "loiter_observe",
            dict(target_ref=FINDING, altitude_agl_m=altitude, radius_m=56, duration_s=12),
            "w",
        ),
        ("w", "fw_goto_waypoint", dict(target_ref="home", altitude_agl_m=altitude), "b"),
        ("b", "back_transition", {}, "h"),
        ("h", "return_home", {}, None),
    )
    return dict(
        plan_version=1,
        goal="Observe finding and land at home",
        report=[],
        steps=[
            dict(id=i, skill=skill, params=params, on_success=nxt, on_fail="h" if nxt else None)
            for i, skill, params, nxt in rows
        ],
    )


def menu(candidate_id=RECIPE_ID):
    return {"id": candidate_id, "finding": FINDING, "track": TRACK, "plan": recipe(candidate_id)}


def _pair(row, *, scale=1, upper=9999):
    try:
        if isinstance(row, (list, tuple)) and len(row) == 2:
            a, b = map(_scalar, row)
            return (
                0 <= a <= b <= Fraction(upper, scale)
                and (a * scale).denominator == (b * scale).denominator == 1
            )
    except ValueError:
        pass
    return False


def valid_extension(request):
    recovery = request.get("recovery")
    public_menu = request.get("retask_menu")
    if (
        not isinstance(recovery, Mapping)
        or not {"f", "r"} <= set(recovery) <= {"f", "r", "b", "h"}
        or type(recovery["f"]) is not int
        or recovery["f"] != 0b10011
        or not isinstance(public_menu, Mapping)
        or type(public_menu.get("id")) is not int
        or public_menu["id"] not in (RECIPE_ID, SURVEY_RECIPE_ID)
        or public_menu != menu(public_menu["id"])
    ):
        return False
    j = recovery["r"]
    return (
        isinstance(j, (list, tuple))
        and len(j) == 6
        and type(j[0]) is int
        and j[0] == public_menu["id"]
        and _pair(j[1:3], scale=10)
        and _pair(j[3:5])
        and type(j[5]) is int
        and j[5] == 15
        and ("b" not in recovery or _pair(recovery["b"], scale=10))
        and ("h" not in recovery or recovery["h"] in ([], ()) or _pair(recovery["h"]))
    )


def project_retask_resources(base, request, *, capacity_wh):
    """Use the same visible intervals on collector and replay; plan reserves are separate."""
    if request.get("wire_v") != 2 or not valid_extension(request):
        return None
    recovery = request["recovery"]
    _, wh_lo, wh_hi, s_lo, s_hi, _ = recovery["r"]
    h = recovery.get("h")
    status = (
        HardClockStatus.UNKNOWN
        if h is None
        else HardClockStatus.PRESENT
        if h
        else HardClockStatus.ABSENT_CERTIFIED
    )
    return replace(
        base,
        demand_wh=Bounds(wh_lo, wh_hi),
        duration_s=Bounds(s_lo, s_hi),
        battery=battery_from_visible_wh(recovery.get("b"), capacity_wh),
        hard_clock=HardClock(Bounds(0, 0), Bounds(*h)) if h else None,
        hard_clock_status=status,
    )
