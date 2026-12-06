"""Goal-level outer loop: keep deciding until the task is done and the vehicle is home.

A one-sentence task is a *goal*, not a single plan.  The session is complete only
when the task work finished (or was deliberately abandoned) AND landing at home is
confirmed.  A finished plan with an unmet goal, a blocker (low energy, weather,
no-fly, occlusion, unreachable target) or a rejected retask never ends the
session: the decider (Altair) is asked again for the next move.  Deterministic
code here only validates the decider's choice and forces a return when energy or
the decision budget leaves no other safe option.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum


class GoalPhase(str, Enum):
    ACTIVE = "active"
    WAITING = "waiting"
    RETURNING = "returning"
    COMPLETE = "complete"
    ABORTED = "aborted"


class Blocker(str, Enum):
    NONE = "none"
    LOW_ENERGY = "low_energy"
    WEATHER = "weather"
    NO_FLY = "no_fly"
    OCCLUDED = "occluded"
    TARGET_UNREACHABLE = "target_unreachable"
    RETASK_REJECTED = "retask_rejected"


class GoalMove(str, Enum):
    CONTINUE = "continue"
    RETASK = "retask"
    WAIT = "wait"
    DEGRADE = "degrade"
    RETURN = "return"


@dataclass(frozen=True, slots=True)
class GoalObservation:
    plan_finished: bool = False
    goal_satisfied: bool = False
    blocker: Blocker = Blocker.NONE
    energy_margin_wh: float | None = None  # remaining minus return demand minus reserve
    time_margin_s: float | None = None  # hard-clock margin
    landed_home: bool = False
    detail: str = ""


@dataclass(frozen=True, slots=True)
class GoalDecision:
    move: GoalMove
    reason: str = ""
    params: dict = field(default_factory=dict)  # wait: {"wait_s"}; degrade: {"scope"}


@dataclass(frozen=True, slots=True)
class GoalConfig:
    max_wait_s: float = 120.0
    max_waits: int = 5
    max_degrades: int = 3
    max_decisions: int = 200
    max_idle: int = 3  # consecutive continues on a finished plan with the goal unmet
    degrade_scopes: tuple[str, ...] = ("shrink_radius", "shorter_dwell", "skip_leg")


Decider = Callable[[GoalObservation, "GoalSession"], GoalDecision]


@dataclass
class GoalSession:
    decider: Decider
    config: GoalConfig = field(default_factory=GoalConfig)
    phase: GoalPhase = GoalPhase.ACTIVE
    waits: int = 0
    degrades: int = 0
    decisions: int = 0
    idle: int = 0
    log: list[dict] = field(default_factory=list)

    def _note(self, move: GoalMove, reason: str, forced: bool) -> GoalDecision:
        self.log.append(
            {"move": move.value, "reason": reason, "forced": forced, "phase": self.phase.value}
        )
        return GoalDecision(move, reason)

    def step(self, obs: GoalObservation) -> GoalDecision:
        """Return the next move; advances the phase.  Idempotent once terminal."""
        if self.phase in (GoalPhase.COMPLETE, GoalPhase.ABORTED):
            return GoalDecision(GoalMove.RETURN, "terminal")
        if self.phase is GoalPhase.RETURNING:
            if obs.landed_home:
                self.phase = GoalPhase.COMPLETE
            reason = "landed" if obs.landed_home else "returning"
            last = self.log[-1] if self.log else None
            if last and last["move"] == "return" and last["reason"] == reason:
                return GoalDecision(GoalMove.RETURN, reason)
            return self._note(GoalMove.RETURN, reason, False)
        low = obs.energy_margin_wh is not None and obs.energy_margin_wh <= 0
        late = obs.time_margin_s is not None and obs.time_margin_s <= 0
        if obs.blocker is Blocker.LOW_ENERGY or low or late:
            self.phase = GoalPhase.RETURNING
            return self._note(GoalMove.RETURN, "energy/time margin exhausted", True)
        if obs.goal_satisfied:
            self.phase = GoalPhase.RETURNING
            return self._note(GoalMove.RETURN, "goal satisfied", True)
        if not obs.plan_finished and obs.blocker is Blocker.NONE:
            # Observing a running plan is not a decision; it must not spend the budget.
            self.phase = GoalPhase.ACTIVE
            last = self.log[-1] if self.log else None
            if last and last["move"] == "continue" and last["reason"] == "plan running":
                return GoalDecision(GoalMove.CONTINUE, "plan running")
            return self._note(GoalMove.CONTINUE, "plan running", True)
        self.decisions += 1
        if self.decisions > self.config.max_decisions:
            self.phase = GoalPhase.RETURNING
            return self._note(GoalMove.RETURN, "decision budget exhausted", True)
        try:
            choice = self.decider(obs, self)
        except Exception as exc:  # decider failure must never strand the vehicle
            self.phase = GoalPhase.RETURNING
            return self._note(GoalMove.RETURN, f"decider failed: {type(exc).__name__}", True)
        move, reason = choice.move, choice.reason
        override = None
        if move is GoalMove.WAIT:
            wait_s = choice.params.get("wait_s")
            if not isinstance(wait_s, (int, float)) or not 0 < wait_s <= self.config.max_wait_s:
                override = "invalid wait_s"
            elif self.waits >= self.config.max_waits:
                override = "wait budget exhausted"
            else:
                self.waits += 1
                self.phase = GoalPhase.WAITING
        elif move is GoalMove.DEGRADE:
            if choice.params.get("scope") not in self.config.degrade_scopes:
                override = "invalid degrade scope"
            elif self.degrades >= self.config.max_degrades:
                override = "degrade budget exhausted"
            else:
                self.degrades += 1
                self.phase = GoalPhase.ACTIVE
        elif move is GoalMove.RETURN:
            self.phase = GoalPhase.RETURNING
        else:
            self.phase = GoalPhase.ACTIVE
        if move is GoalMove.CONTINUE and (obs.plan_finished or obs.blocker is not Blocker.NONE):
            self.idle += 1
            if self.idle > self.config.max_idle:
                override = "idle budget exhausted"
        elif move is not GoalMove.CONTINUE:
            self.idle = 0
        if override is not None:
            self.phase = GoalPhase.RETURNING
            return self._note(GoalMove.RETURN, override, True)
        self._note(move, reason, False)
        return GoalDecision(move, reason, dict(choice.params))
