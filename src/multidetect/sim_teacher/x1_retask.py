"""Serial X1 route slot and scoped preflight checks for an exact airborne suffix."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_mission import X1AirborneStep, X1MissionStep


@dataclass(frozen=True, slots=True)
class InstalledStep:
    revision: int
    step: X1AirborneStep


@dataclass(frozen=True, slots=True)
class _Route:
    revision: int
    boundary: int
    steps: tuple[X1AirborneStep, ...]
    plan_sha256: str
    finding_step_ids: frozenset[str]
    finding_error_m: float | None
    scoped_suffix_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class _NominalMC:
    revision: int
    plan_sha256: str
    steps: tuple[X1MissionStep, ...]
    suffix_digests: tuple[str, ...]


@dataclass(slots=True)
class _NominalFW:
    revision: int
    plan_sha256: str
    steps: tuple[X1MissionStep, ...]
    done: list
    mismatch: dict | None = None


@dataclass(frozen=True, slots=True)
class NominalMCProgress:
    frame_id: int
    revision: int
    index: int
    plan_sha256: str
    suffix_sha256: str
    steps: tuple[X1MissionStep, ...]
    waypoint_completed: bool = False


class AirborneRouteSlot:
    """Single writer. Installation changes the cursor and revision as one value."""

    def __init__(self):
        self._route = None
        self._nominal_mc = None
        self._nominal_mc_waypoint_completed = False
        self._nominal_fw = None
        self.boundary = None
        self.prepared = None

    def install_nominal_mc(self, revision, plan_sha256, steps):
        """The collector owns the sealed command stream and its landing lifecycle."""
        if self._nominal_mc is not None:
            raise RuntimeError("nominal MC route is already installed")
        if tuple(step.primitive for step in steps) != (
            "vtol_takeoff", "mc_goto_waypoint", "mc_return_to_home", "vtol_land"
        ):
            raise ValueError("unexpected nominal MC lowering")
        steps = tuple(steps[1:])
        self._nominal_mc = _NominalMC(revision, plan_sha256, steps, tuple(
            self._nominal_mc_digest(plan_sha256, steps[i:]) for i in range(2)))

    @staticmethod
    def _nominal_mc_digest(plan_sha256, steps):
        return canonical_sha256({"compiled_plan_sha256": plan_sha256,
                                 "steps": [asdict(step) for step in steps]})

    def clear_nominal_mc(self):
        self._nominal_mc = None
        self._nominal_mc_waypoint_completed = False

    def note_nominal_mc_waypoint(self, command):
        route = self._nominal_mc
        if route is not None and route.steps[0].command is command:
            self._nominal_mc_waypoint_completed = True

    def nominal_mc_progress(self, frame, index, active_command):
        """Freeze the actual runner cursor after dispatch success, never from a ticket hash."""
        route = self._nominal_mc
        if (route is None or self._route is not None or type(index) is not int or index not in (0, 1)
                or frame.revision != route.revision or frame.active_motion_index != index
                or active_command is None or active_command is not route.steps[index].command):
            return None
        steps = route.steps[index:]
        digest = self._nominal_mc_digest(route.plan_sha256, steps)
        if digest != route.suffix_digests[index]:
            return None
        return NominalMCProgress(frame.frame_id, route.revision, index, route.plan_sha256, digest, steps,
                                 index == 1 and self._nominal_mc_waypoint_completed)

    def install_nominal_fw(self, revision, plan_sha256, steps):
        """Collector-owned FW corridor cursor: the runner executes these steps in order (ASSUMED_SIM)."""
        if self._nominal_fw is not None:
            raise RuntimeError("nominal FW route is already installed")
        self._nominal_fw = _NominalFW(revision, plan_sha256, tuple(steps), [])

    def note_fw_step_done(self, index, command):
        """Record one successfully completed motion command, strictly in order and equal to the plan."""
        route = self._nominal_fw
        if route is None or type(index) is not int or index != len(route.done) or index + 1 >= len(route.steps):
            return False
        expected = route.steps[index + 1].command
        if expected is None or command is None or command.to_dict() != expected.to_dict():
            route.mismatch = {"index": index, "expected": expected.to_dict() if expected is not None else None,
                              "got": command.to_dict() if command is not None else None}
            return False
        route.done.append(index)
        return True

    def fw_cursor_readback(self, frame, index):
        """Suffix identity for the boundary tick, only if every earlier motion completed as planned."""
        route = self._nominal_fw
        if (route is None or self._route is not None or type(index) is not int or index < 1
                or route.mismatch is not None or frame.revision != route.revision
                or frame.active_motion_index != index or len(route.done) != index
                or index + 1 >= len(route.steps)):
            return None
        suffix = route.steps[index + 1:]
        return {
            "installed_suffix_sha256": canonical_sha256(
                {"compiled_plan_sha256": route.plan_sha256, "steps": [asdict(step) for step in suffix]}),
            "confirmed_step_id": suffix[0].source_step_id,
            "confirmed_step_index": index + 1,
            "confirmed_terminal_step_id": suffix[-1].source_step_id,
            "confirmed_terminal_primitive": suffix[-1].primitive,
            "revision": route.revision,
        }

    def fw_cursor_status(self):
        route = self._nominal_fw
        return None if route is None else {"done": list(route.done), "mismatch": route.mismatch}

    def enter_tick(self, boundary):
        self.boundary = boundary
        self.prepared = None

    def stage(self, plan, revision, steps, *, plan_sha256, finding_error_m=None):
        if self.boundary is not None and steps:
            finding_ids = frozenset(
                step.id for step in plan.steps if step.params.get("target_ref") == "finding:1"
            )
            self.prepared = plan, _Route(revision + 1, self.boundary, tuple(steps),
                                         plan_sha256, finding_ids, finding_error_m)

    def stage_scoped(self, plan, revision, offer):
        """Prepare the exact preview only after the runner's current readback check."""
        from .x1_visible_retask import suffix_sha256

        if (self._route is not None or self.boundary is None or self.boundary != offer.boundary
                or revision != offer.key[3] or not offer.matches_plan(plan)
                or suffix_sha256(offer.steps) != offer.suffix_sha256 or self.prepared is not None):
            return False
        self.prepared = plan, _Route(revision + 1, self.boundary, offer.steps, offer.plan_sha256,
                                     frozenset({plan.steps[0].id}), offer.reading.error_bound_m,
                                     offer.suffix_sha256)
        return True

    def replace_remaining(self, plan, expected_revision):
        prepared = self.prepared
        self.prepared = None
        if (self.boundary is None or prepared is None or prepared[0] is not plan
                or prepared[1].boundary != self.boundary
                or prepared[1].revision != expected_revision + 1 or expected_revision >= 2**31 - 1
                or self._route is not None):
            return False
        self._route = prepared[1]
        return True

    @property
    def end(self):
        route = self._route
        return route.boundary + len(route.steps) if route is not None else None

    def starts_at(self, index):
        return self._route is not None and self._route.boundary == index

    def remaining_at(self, index):
        route = self.installed_at(index)
        return route.steps[index - route.boundary:] if route is not None else ()

    def installed_at(self, index):
        route = self._route
        if route is not None and type(index) is int and route.boundary <= index < self.end:
            return route

    def at(self, index):
        route = self._route
        if route is None or not route.boundary <= index < self.end:
            return None
        return InstalledStep(route.revision, route.steps[index - route.boundary])
