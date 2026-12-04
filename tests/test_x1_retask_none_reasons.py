"""Diagnostics-only helper: names the guards that make preview_retask return None."""
from types import SimpleNamespace

from multidetect.sim_teacher.x1_visible_retask import retask_none_reasons


def test_reasons_for_unprepared_live_scope():
    live = SimpleNamespace(mission_first_enabled=False, visible_provider=None, corridor=None,
                           retask_bounds=None, pad=None, _visible_capability=None, builder=None)
    frame = SimpleNamespace(active_motion_index=3, revision=2, retask_boundary=False, vtol_state="mc",
                            retask_gimbal_ready=False)
    request = {"actions": ["continue"]}
    reasons = retask_none_reasons(live, frame, request, None, task="other", route_slot=SimpleNamespace(boundary=0, end=1),
                                  executor_supported=False, lifecycle="approach")
    for label in ("task_not_authorized", "executor_unsupported", "mission_first_disabled", "no_visible_provider",
                  "no_corridor_or_bounds_or_pad", "lifecycle_not_none", "revision_not_1", "retask_boundary_false",
                  "not_fw", "gimbal_not_ready", "retask_not_offered", "finding_not_same_ticket"):
        assert label in reasons
