"""Departure timing for the sealed return-inside ASSUMED_SIM case."""
from __future__ import annotations

import time

from .x1_scenario import CollectorScenario


class ReturnInsideScenario(CollectorScenario):
    """Let the injected battery settle during the existing post-takeoff hold."""

    def start(self):
        super().start()
        deadline = time.monotonic() + 45.0
        origin = self.worker.timeline.origin
        last_prime = 0.0
        while time.monotonic() < deadline:
            self.check()
            self.reader.raise_if_failed()
            boot_ms = self.clock()
            if boot_ms is None or not origin <= boot_ms < origin + 15_000:
                break
            last_prime = self._prime_visible_clock(boot_ms, last_prime)
            if self._departure_ready(boot_ms):
                self.record({"message_type": "scenario_inside_departure_ready", "observed_boot_ms": boot_ms,
                             "receive_monotonic_ns": time.monotonic_ns()})
                return
            time.sleep(0.02)
        raise RuntimeError("return-inside battery did not settle during the post-takeoff hold")

    def _prime_visible_clock(self, boot_ms, last_prime, *, interval_s=0.5):
        """Keep the visible clock stamp current across the injected fault.

        The injection changes the parameter and fault generations. The clock
        continuity rule compares each frame with the previous capture, so the
        first capture after the injection (the ticket frame, when no capture
        happened during the hold) can never be continuous. Capturing during
        the hold makes the ticket frame follow a same-generation capture; the
        continuity rule itself is unchanged.
        """
        now = time.monotonic()
        if not self.markers or now - last_prime < interval_s:
            return last_prime
        self._motion_data(0, boot_ms, self.reader.latest_control_state(),
                          now_ns=time.monotonic_ns(), include_mission_first=True)
        return now

    def _departure_ready(self, boot_ms):
        # The parent consumes this marker on the first eligible decision tick.
        marker = self.markers[0] if self.markers else None
        if marker is None or boot_ms - marker["observed_boot_ms"] < 5_000:
            return False
        state = self.reader.latest_control_state()
        received = state.received_monotonic_ns.get("BATTERY_STATUS", 0)
        if received <= marker["receive_monotonic_ns"]:
            return False
        row = self._fresh_sample("BATTERY_STATUS", max_age_ms=500, state=state) or {}
        pct = row.get("battery_remaining")
        return row.get("id") == 0 and type(pct) is int and 0 <= pct <= self.faults[0].values["pct"] + 2

    def tick(self, index, gimbal, *, lifecycle=None, active_mc_command=None, **kwargs):
        if lifecycle is None and not self.processed_events:
            # The collector supplies the exact command object only after a successful
            # DO_REPOSITION ACK. A boundary/wait tick cannot consume the one event.
            self.check()
            if index != 0 or active_mc_command is not self.cadence_steps[1].command:
                return
        return super().tick(index, gimbal, lifecycle=lifecycle,
                            active_mc_command=active_mc_command, **kwargs)
