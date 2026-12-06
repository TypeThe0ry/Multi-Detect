"""One circular fence on the collector-owned MAVLink 2 link; the reader owns RX."""
from __future__ import annotations

import math
import os
import sys
import time

MAV_MISSION_TYPE_FENCE = 1
MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION = 5004
MAV_FRAME_GLOBAL_INT = 5
MAV_MISSION_ACCEPTED = 0
MAV_MISSION_OPERATION_CANCELLED = 15
GF_ACTION_RTL = 3


class SitlFenceMission:
    def __init__(self, connection, reader, peer, send_lock):
        self.mav = connection.mav
        self.reader = reader
        self.peer = peer
        self.sender = (self.mav.srcSystem, self.mav.srcComponent)
        self.send_lock = send_lock

    def _send(self, method, *args):
        with self.send_lock:
            after_ns = time.monotonic_ns()
            getattr(self.mav, method)(*self.peer, *args, MAV_MISSION_TYPE_FENCE)
        return after_ns

    def _receive(self, after_ns, *types):
        from .streams import MavlinkReader

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            self.reader.raise_if_failed()
            state = self.reader.latest_control_state()
            for name in types:
                message = state.get(name)
                if message is None or state.received_monotonic_ns.get(name, -1) < after_ns:
                    continue
                row = MavlinkReader._mapping(message)
                if ((row.get("_source_system"), row.get("_source_component")) == self.peer
                        and (row.get("target_system"), row.get("target_component")) == self.sender
                        and row.get("mission_type") == MAV_MISSION_TYPE_FENCE):
                    return name, row
            time.sleep(0.01)
        raise RuntimeError(f"PX4 fence response timed out: {' or '.join(types)}")

    @staticmethod
    def _accepted(row):
        if row.get("type") != MAV_MISSION_ACCEPTED:
            raise RuntimeError(f"PX4 fence command rejected: {row.get('type')}")

    def upload(self, circle):
        lat_e7, lon_e7, radius_m = circle
        stamp = self._send("mission_count_send", 1)
        try:
            name, row = self._receive(stamp, "MISSION_ACK", "MISSION_REQUEST_INT", "MISSION_REQUEST")
            if name == "MISSION_ACK":
                self._accepted(row)
                raise RuntimeError("PX4 fence ACK arrived before the item request")
            if row.get("seq") != 0:
                raise RuntimeError("PX4 requested an invalid fence sequence")
            # A legacy MISSION_REQUEST also requests the corresponding INT item.
            stamp = self._send("mission_item_int_send", 0, MAV_FRAME_GLOBAL_INT,
                               MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION, 0, 0, radius_m, 0, 0, 0,
                               lat_e7, lon_e7, 0)
            self._accepted(self._receive(stamp, "MISSION_ACK")[1])
            return stamp
        except Exception:
            self._send("mission_ack_send", MAV_MISSION_OPERATION_CANCELLED)
            raise

    def verify(self, circle=None):
        stamp = self._send("mission_request_list_send")
        accepted = False
        try:
            _, row = self._receive(stamp, "MISSION_COUNT")
            count = row.get("count")
            expected = int(circle is not None)
            if count != expected:
                raise RuntimeError(f"PX4 fence readback count mismatch: {count}; expected {expected}")
            if circle is not None:
                stamp = self._send("mission_request_int_send", 0)
                name, row = self._receive(stamp, "MISSION_ITEM_INT", "MISSION_ACK")
                lat_e7, lon_e7, radius_m = circle
                radius = row.get("param1")
                # GLOBAL (0) is also an absolute frame; INT x/y still use degE7.
                if (name != "MISSION_ITEM_INT" or row.get("seq") != 0
                        or row.get("command") != MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION
                        or row.get("frame") not in (0, MAV_FRAME_GLOBAL_INT)
                        or (row.get("x"), row.get("y")) != (lat_e7, lon_e7)
                        or type(radius) not in (int, float)
                        or not math.isclose(radius, radius_m, rel_tol=1e-6)):
                    raise RuntimeError("PX4 fence readback item mismatch")
            accepted = True
        finally:
            # PX4 enters SENDLIST even for an empty fence. Close the download
            # before the next count/clear request or it may be rejected as busy.
            self._send("mission_ack_send", MAV_MISSION_ACCEPTED if accepted else MAV_MISSION_OPERATION_CANCELLED)

    def clear(self):
        stamp = self._send("mission_clear_all_send")
        self._accepted(self._receive(stamp, "MISSION_ACK")[1])
        if os.environ.get("X1_FENCE_DIAG") == "1":
            self._diagnose_readback()
        self.verify()

    def _diagnose_readback(self):
        """Diagnostic only (X1_FENCE_DIAG=1): ask for the fence count several times after the clear ACK and
        report each outcome on stderr.  Every raw reply is also in the episode MAVLink log.  Does not change
        the verdict: clear() still runs the normal verify afterwards."""
        for attempt in range(1, 6):
            stamp = self._send("mission_request_list_send")
            try:
                _, row = self._receive(stamp, "MISSION_COUNT")
                outcome = f"count={row.get('count')}"
            except RuntimeError as exc:
                outcome = str(exc)
            finally:
                self._send("mission_ack_send", MAV_MISSION_OPERATION_CANCELLED)
            print(f"FENCE_DIAG attempt={attempt} t_ns={time.monotonic_ns()} {outcome}", file=sys.stderr, flush=True)
            time.sleep(0.5)
