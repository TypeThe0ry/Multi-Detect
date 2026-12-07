"""Maps X1 collector-loop state onto the supervisor surface GoalHost drives.

X1 flights have no MissionSupervisor; the collector tick owns telemetry, the route
and the native return.  ``X1GoalPort`` exposes just the attributes and calls that
``goal_driver`` uses, so ``GoalHost`` runs unchanged on top of it.  The port holds
no policy: it reads a snapshot, forwards a return to the injected native-return
callable, and refuses retask until a signed candidate path is wired in.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any

from multidetect.autonomy.goal_session import Blocker

Snapshot = Callable[[], Mapping[str, Any]]


class X1GoalPort:
    def __init__(self, snapshot: Snapshot, *, start_native_return: Callable[[str], None],
                 stage_retask: Callable[[Any], bool] | None = None) -> None:
        self._snapshot = snapshot
        self._start_native_return = start_native_return
        self._stage_retask = stage_retask
        self.goal_mode = False
        self.action = "continue"
        self.reason = ""
        self.finished: str | None = None
        self.returns: list[str] = []
        self.retasks: list[bool] = []
        self.executor = SimpleNamespace(done=False)
        self.energy_estimate: dict[str, Any] = {}
        self._remaining_energy: float | None = None
        self.refresh()

    def refresh(self) -> Mapping[str, Any]:
        """Re-read telemetry; call once per goal step before observing."""
        snap = self._snapshot()
        self._remaining_energy = snap.get("remaining_energy_wh")
        self.energy_estimate = {
            "return_energy_wh": snap.get("return_energy_wh"),
            "reserve_energy_wh": snap.get("reserve_energy_wh") or 0.0,
            "action_margin_s": snap.get("time_margin_s"),
        }
        self.executor.done = bool(snap.get("route_done", False))
        return snap

    def landed(self) -> bool:
        return bool(self._snapshot().get("landed", False))

    def classify(self, _sup: Any = None) -> tuple[Blocker, str]:
        snap = self._snapshot()
        raw = snap.get("blocker") or "none"
        try:
            return Blocker(raw), str(snap.get("blocker_detail", ""))
        except ValueError:
            return Blocker.NONE, f"unknown blocker {raw}"

    def report_envelope_violation(self, reason: str, *, action: str = "return_now") -> str:
        self.action, self.reason = action, reason
        if action == "return_now" and not self.returns:
            self._start_native_return(reason)
        self.returns.append(reason)
        return action

    def request_retask(self, candidate: Any, *, mode: str = "replace", planner: Any = None, **_: Any) -> bool:
        ok = bool(self._stage_retask(candidate)) if self._stage_retask is not None else False
        self.retasks.append(ok)
        return ok

    def finish(self, status: str = "stopped") -> None:
        self.finished = status
