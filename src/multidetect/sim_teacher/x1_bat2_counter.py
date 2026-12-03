"""Frame-bound diagnostics for the X1 SITL ESC shadow battery."""

from __future__ import annotations

import re
from dataclasses import dataclass

BAT2_ENV = "MULTIDETECT_X1_BAT2_COUNTER"
BAT2_SCOPE_ENV = "MULTIDETECT_X1_BAT2_COUNTER_SCOPE"
BAT2_IMAGE = "sha256:2d5e6212195a0a3d011a58ddd654ed3866c889a3ebc0eb5fac4fdbca48c987aa"
PACK_UPPER_MV = 16_800
MAX_AGE_MS = 500
HEARTBEAT_MAX_AGE_NS = 1_500_000_000
PX4_PEER = (1, 1)


@dataclass(frozen=True)
class Bat2CounterEvidence:
    scope_sha256: str
    container_id: str
    episode_id: str
    arm_received_ns: int
    frame_received_ns: int
    frame_boot_ms: int
    packet_received_ns: int
    preceding_pose_boot_ms: int
    current_consumed_mah: int
    used_wh_upper_at_packet: float


@dataclass(frozen=True)
class Bat2CounterSnapshot:
    counter: Bat2Counter
    arm_ns: int
    heartbeat_ns: int
    pose_boot_ms: int
    packet: tuple[int, int, int]  # Receive ns, preceding PX4 pose boot ms, reported mAh.

    def evidence(self, *, now_ns, boot_ms):
        received_ns, pose_ms, charge = self.packet
        if (type(now_ns) is not int or type(boot_ms) is not int
                or not 0 <= now_ns - self.heartbeat_ns <= HEARTBEAT_MAX_AGE_NS
                or not 0 <= now_ns - received_ns <= MAX_AGE_MS * 1_000_000
                or not 0 <= boot_ms - pose_ms <= MAX_AGE_MS
                or not 0 <= boot_ms - self.pose_boot_ms <= MAX_AGE_MS):
            return None
        return Bat2CounterEvidence(
            self.counter.scope, self.counter.container_id, self.counter.episode_id,
            self.arm_ns, now_ns, boot_ms, received_ns, pose_ms, charge,
            # Cover up to 1 mAh of integer quantization. The reading is for the packet.
            (charge + 1) * PACK_UPPER_MV / 1_000_000,
        )


class Bat2Counter:
    """Owned by one reader and accessed under that reader's snapshot lock."""

    def __init__(self, scope, container_id, episode_id):
        self.scope = scope
        self.container_id = container_id
        self.episode_id = episode_id
        self.disarmed_seen = self.invalid = False
        self.heartbeat_ns = self.arm_ns = self.pose = self.packet = self.high_water = None

    @classmethod
    def for_episode(cls, scope, container, episode_id, env):
        # image_id is Docker inspect .Image, even when the display image comes from the launch plan.
        container_id = container.get("container_id")
        if (env.get(BAT2_ENV) != "1" or type(scope) is not str
                or re.fullmatch(r"[a-f0-9]{64}", scope) is None or env.get(BAT2_SCOPE_ENV) != scope
                or container.get("image_id") != BAT2_IMAGE
                or type(container_id) is not str
                or re.fullmatch(r"[a-f0-9]{64}", container_id) is None
                or type(episode_id) is not str or not episode_id):
            return None
        return cls(scope, container_id, episode_id)

    def observe(self, kind, row, ns):
        if self.invalid or (row.get("_source_system"), row.get("_source_component")) != PX4_PEER:
            return
        if kind == "LOCAL_POSITION_NED":
            boot_ms = row.get("time_boot_ms")
            if type(boot_ms) is not int or not 0 <= boot_ms < 2**32:
                self.invalid = True
            elif self.pose is not None and (boot_ms < self.pose[0] or ns < self.pose[1]):
                self.invalid = True
            else:
                self.pose = (boot_ms, ns)
        elif kind == "HEARTBEAT":
            mode = row.get("base_mode")
            if (type(mode) is not int or not 0 <= mode <= 255
                    or (self.heartbeat_ns is not None and ns < self.heartbeat_ns)):
                self.invalid = True
            elif mode & 128:
                if self.heartbeat_ns is None or ns - self.heartbeat_ns > HEARTBEAT_MAX_AGE_NS:
                    self.invalid = True
                elif self.arm_ns is None:
                    if self.disarmed_seen and self.pose is not None:
                        self.arm_ns = ns
                    else:
                        self.invalid = True
            elif self.arm_ns is not None:
                self.invalid = True
            else:
                self.disarmed_seen = True
            self.heartbeat_ns = ns
        elif kind == "BATTERY_STATUS" and type(row.get("id")) is int and row["id"] == 1:
            if self.arm_ns is None:
                return
            charge = row.get("current_consumed")
            if (type(charge) is not int or not 0 <= charge < 2**31
                    or (self.high_water is not None and charge < self.high_water)
                    or (self.packet is not None and ns <= self.packet[0])):
                self.invalid = True
                return
            self.high_water = charge
            # A new unjoinable packet supersedes the old one, keeping its high water.
            self.packet = None
            pose_ms, pose_ns = self.pose
            if (self.arm_ns <= pose_ns <= ns and ns > self.arm_ns
                    and 0 <= ns - pose_ns <= MAX_AGE_MS * 1_000_000):
                self.packet = (ns, pose_ms, charge)

    def snapshot(self):
        if self.invalid or self.packet is None:
            return None
        return Bat2CounterSnapshot(self, self.arm_ns, self.heartbeat_ns, self.pose[0], self.packet)
