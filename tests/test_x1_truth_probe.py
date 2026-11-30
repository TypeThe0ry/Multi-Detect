import json
import struct
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from scripts import x1_truth_probe as probe

CID = "f" * 64


def sample(sample_us, *, x="1.0", ref_timestamp=1000, publish=None):
    publish = publish if publish is not None else sample_us + 30
    return f"""
TOPIC: {probe.TOPIC} instance 0 #1
    timestamp: {publish} (0.000001 seconds ago)
    timestamp_sample: {sample_us} ({publish - sample_us} us before timestamp)
    ref_timestamp: {ref_timestamp}
    ref_lat: 42.001211
    ref_lon: -93.000321
    ref_alt: 344.90000
    x: {x}
    y: 12.00000
    z: -20.00000
    xy_valid: True
    z_valid: True
    xy_global: True
    z_global: True
    xy_reset_counter: 0
    z_reset_counter: 0
    vxy_max: inf
"""


def cmd(stdout="", exit=0, stderr=""):
    return dict(stdout=stdout, exit=exit, stderr=stderr)


def test_listener_normal_hz_and_static():
    result = probe.listener_summary(
        [cmd(sample(3_000)), cmd(sample(103_000)), cmd(sample(203_000))]
    )
    assert result["valid"] and result["observed_sample_hz"] == 10
    assert result["position_static"] is True and not result["stalled"] and not result["backwards"]
    assert (
        result["timestamp"],
        result["timestamp_sample"],
        result["ref_lat"],
        result["ref_lon"],
        result["ref_alt"],
    ) == (203_030, 203_000, 42.001211, -93.000321, 344.9)
    assert result["xy_valid"] and result["z_valid"]
    assert len(result["samples"][0]["raw_stdout_sha256"]) == 64


@pytest.mark.parametrize(
    "samples, reason, flag",
    [
        ([cmd("never published"), cmd("never published")], "topic_not_published", None),
        ([cmd("Topic foo did not match any known topics", 255)] * 2, "topic_not_published", None),
        ([cmd(sample(3_000, x="nan")), cmd(sample(103_000))], "invalid_samples", "nan"),
        ([cmd(sample(3_000, x="inf")), cmd(sample(103_000))], "invalid_samples", "non_finite"),
        ([cmd(sample(3_000)), cmd(sample(3_000))], "timestamp_stalled", "stalled"),
        ([cmd(sample(103_000)), cmd(sample(3_000))], "timestamp_backwards", "backwards"),
        (
            [cmd(sample(3_000)), cmd(sample(103_000, ref_timestamp=1001))],
            "reference_or_reset_changed",
            "reference_or_reset_changed",
        ),
        (
            [
                cmd(sample(3_000).replace(probe.TOPIC, "vehicle_local_position")),
                cmd(sample(103_000)),
            ],
            "invalid_samples",
            None,
        ),
        (
            [
                cmd(sample(3_000).replace("    timestamp_sample:", "     unavailable_sample:")),
                cmd(sample(103_000)),
            ],
            "invalid_samples",
            None,
        ),
    ],
)
def test_listener_rejection(samples, reason, flag):
    result = probe.listener_summary(samples)
    assert (
        result["status"] == "not_available" and not result["valid"] and result["reason"] == reason
    )
    if flag:
        assert result[flag]
    json.dumps(result, allow_nan=False)


def _fake_run(*, image=probe.IMAGE_ID, version=probe.PX4_PIN, reboot=False):
    calls = []
    count = 0

    def run(argv, *, timeout=5):
        nonlocal count
        calls.append(argv)
        if argv[1:3] == ["container", "inspect"]:
            return cmd(
                json.dumps([dict(Id=CID, Image=image, State=dict(Running=True, StartedAt="boot"))])
            )
        if argv[1] == "top":
            pid = 9001 if not reboot or sum(a[1] == "top" for a in calls) == 1 else 9002
            return cmd(f"PID COMMAND\n{pid} px4\n")
        if argv[1] == "exec":
            assert argv[2] == CID
            if argv[3].endswith("-ver"):
                return cmd(f"PX4 git-hash: {version}\n")
            if argv[3].endswith("-listener"):
                assert argv[4:] == [probe.TOPIC, "-i", "0", "-n", "1"]
                count += 1
                return cmd(sample(count * 10_000))
            if argv[3].endswith("-uorb"):
                if argv[4:] == ["top", "-a", "-1"]:
                    return cmd(
                        "\x1b[KTOPIC NAME INST #SUB RATE #Q SIZE\n"
                        f"\x1b[K{probe.TOPIC} 0 0 30 1 112\n"
                    )
                assert argv[4:] == ["status"]
                return cmd(
                    "TOPIC NAME INST #SUB #Q SIZE PATH\n"
                    f"{probe.TOPIC} 0 0 1 112 /obj/{probe.TOPIC}0\n"
                )
            if argv[3:] == ["gz", "topic", "-l"]:
                return cmd("/world/iowa/dynamic_pose/info\n/world/iowa/clock\n/foo\n")
            if argv[3] == "find":
                return cmd("")
        raise AssertionError(argv)

    return run, calls


def test_existing_probe_uses_exact_id():
    run, calls = _fake_run()
    result = probe.probe("container-name", samples=3, interval=0.0, run=run)
    assert result["valid"] and result["identity"]["px4_host_pid"] == 9001
    assert result["uorb_top"]["groundtruth_instance0"]["rate_hz"] == 30
    assert result["uorb_topics"]["groundtruth_status"] == "ok"
    assert result["gazebo"]["fallback_status"] == "topic_candidates_only"
    assert result["ulog"]["status"] == "not_available"
    assert calls[-1] == ["docker", "container", "inspect", "--", CID]


@pytest.mark.parametrize("which", ["image", "revision", "boot"])
def test_wrong_identity(which):
    kwargs = {
        "image": dict(image="sha256:" + "b" * 64),
        "revision": dict(version="c" * 40),
        "boot": dict(reboot=True),
    }[which]
    run, calls = _fake_run(**kwargs)
    result = probe.probe("container-name", samples=2, interval=0.0, run=run)
    assert result["status"] == "not_available" and not result["valid"]
    if which == "image":
        assert result["reason"] == "image_mismatch"
        assert calls == [["docker", "container", "inspect", "--", "container-name"]]
    elif which == "revision":
        assert result["reason"] == "px4_revision_mismatch_or_unavailable" and len(calls) == 2
    else:
        assert (
            result["reason"] == "container_or_px4_boot_changed" and not result["listener"]["valid"]
        )


def _rec(kind, payload):
    return struct.pack("<Hc", len(payload), kind) + payload


def test_ulog_subscriptions_are_not_samples(tmp_path):
    path = tmp_path / "active.ulg"
    common = (
        probe.MAGIC
        + b"\x01"
        + bytes(8)
        + _rec(b"F", b"placeholder:uint64_t timestamp;")
        + _rec(b"A", struct.pack("<BH", 0, 1) + probe.TOPIC.encode())
        + _rec(b"A", struct.pack("<BH", 2, 2) + b"vehicle_status")
        + _rec(b"D", struct.pack("<HQ", 2, 1_000))
    )
    path.write_bytes(common + b"\x01")
    row = probe.ulog_topics(path)
    assert (
        row["truncated_tail"]
        and row["topics"] == ["vehicle_status"]
        and not row["groundtruth_logged"]
    )
    assert len(row["subscriptions"]) == 2
    path.write_bytes(common + _rec(b"D", struct.pack("<HQ", 1, 1_000)))
    row = probe.ulog_topics(path)
    assert row["groundtruth_logged"] and not row["truncated_tail"]
    path.write_bytes(b"bad log")
    assert probe.read_ulog(path)["status"] == "not_available"


@pytest.mark.parametrize(
    "stamps, confirmed", [([1, 10**10, 2 * 10**10, 30 * 10**9 + 1], True), ([10**10, 1], False)]
)
def test_hover_uses_sim_time(stamps, confirmed):
    times = iter(stamps)
    reports = []

    def fixture(cid, **kwargs):
        reports.append(cid)
        assert kwargs["acquire_ulog"] is False
        return dict(valid=True, status="ok", reason=None)

    result = probe.observe_hover(
        CID,
        lambda: next(times),
        docker="docker",
        samples=3,
        interval=0,
        timeout=60,
        monotonic=lambda: 0,
        sleep=lambda _s: None,
        probe_fn=fixture,
    )
    assert reports == [CID] and result["hover"]["confirmed"] is confirmed
    if confirmed:
        assert result["hover"]["elapsed_sim_s"] == 30
    else:
        assert result["reason"] == "hover_not_confirmed" and not result["valid"]


def test_launch_routes_to_demo_no_sitl(tmp_path, monkeypatch):
    from scripts import run_x1_autonomy_demo as demo

    @dataclass
    class Plan:
        image: str = "mutable"
        steps_per_episode: int = 4
        vtol_hover_mission: bool = False
        task_text: str = ""

    site = SimpleNamespace(
        scenario=tmp_path / "scenario.json",
        terrain="dem",
        home="home",
        source={
            "mission_compile_runtime": {
                "safety_policy": {
                    "minimum_relative_altitude_m": 30,
                    "maximum_relative_altitude_m": 80,
                }
            }
        },
    )
    monkeypatch.setattr(demo, "load_site", lambda *_: site)
    monkeypatch.setattr(demo.long_range, "collection_plan", lambda *_: Plan())
    monkeypatch.setattr(probe, "observe_hover", lambda *_a, **_k: dict(valid=True, status="ok"))

    def fly(args, plan, steps, mission, record, *, mc_hover_observer):
        assert (
            plan.image == probe.IMAGE_ID and plan.steps_per_episode == 0 and plan.vtol_hover_mission
        )
        assert [s.primitive for s in steps] == ["vtol_takeoff", "vtol_land"]
        assert steps[0].takeoff_height_m == 40 and mission["nominal_mc"]
        episode = args.output / "episode"
        episode.mkdir()
        (episode / "episode.json").write_text(
            json.dumps(dict(status="complete", mc_hover_probe=mc_hover_observer(CID, None)))
        )
        return episode

    monkeypatch.setattr(demo, "fly", fly)
    args = SimpleNamespace(
        world="rw_farm_iowa_w6km",
        scenario=site.scenario,
        slot=7,
        flight_dir=tmp_path / "run",
        docker="unused",
        samples=2,
        interval=0.0,
        hover_wall_timeout=1,
        ulog=None,
    )
    result = probe.launch(args)
    assert result["valid"] and result["episode_status"] == "complete"
    assert result["ulog"]["status"] == "not_available"


def test_publisher_observed_is_not_truth_admission():
    rows = [
        cmd(
            sample(t)
            .replace("xy_valid: True", "xy_valid: False")
            .replace("z_valid: True", "z_valid: False")
        )
        for t in (3_000, 103_000)
    ]
    report = probe.listener_summary(rows)
    assert report["publisher_observed"] and not report["valid"]
    assert report["samples"][0]["reason"] == "position_or_global_validity_flag_false"


def flight_sample(hrt, x, *, y=0.07763, z=-84.50604, vx=7.20392, ref_alt=318.63864):
    # PR149 probe1 first sample (and rebased timestamps for provider tests).
    return f"""TOPIC: {probe.TOPIC} instance 0 #1
    timestamp: {hrt} (0.004000 seconds ago)
    timestamp_sample: {hrt} (0 us before timestamp)
    ref_timestamp: 3252000
    ref_lat: 42.015000
    ref_lon: -93.710000
    ref_alt: {ref_alt}
    x: {x}
    y: {y}
    z: {z}
    vx: {vx}
    vy: 0.01774
    vz: -0.00792
    xy_valid: False
    z_valid: False
    v_xy_valid: False
    v_z_valid: False
    xy_global: True
    z_global: True
    xy_reset_counter: 0
    z_reset_counter: 0
    vxy_reset_counter: 0
    vz_reset_counter: 0
    dist_bottom: nan
    dist_bottom_valid: False
"""


def test_pinned_probe_admits_consistent_unflagged_publisher():
    def read(text, start):
        return {**cmd(text), "host_begin_monotonic_ns": start, "host_end_monotonic_ns": start + 100_000_000}

    old = read(flight_sample(95_536_000, 120.79459), 1_000_000_000)
    new = read(flight_sample(95_876_000, 123.24488, y=0.08366, z=-84.50869), 1_340_000_000)
    assert not probe.listener_summary([old, new])["valid"]
    result = probe.listener_summary([old, new], pinned_sitl=True)
    assert result["valid"] and result["publisher_status"] == "sim_publisher_unflagged"
    assert result["observed_sample_hz"] == pytest.approx(2.941176)
    assert all(not sample["xy_valid"] and not sample["nan"] for sample in result["samples"])
    broken = {**new, "stdout": new["stdout"].replace("123.24488", "133.24488")}
    result = probe.listener_summary([old, broken], pinned_sitl=True)
    assert not result["valid"] and result["sim_reason"] == "mc_truth_motion_inconsistent"
