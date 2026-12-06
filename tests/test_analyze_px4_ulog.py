from __future__ import annotations

import struct

from scripts.analyze_px4_ulog import _parse_internal, render_markdown


def _message(kind: str, payload: bytes) -> bytes:
    return struct.pack("<HB", len(payload), ord(kind)) + payload


def _synthetic_ulog() -> bytes:
    data = bytearray(struct.pack("<8sQ", b"ULog\x01\x12\x35", 0))
    data.extend(_message("F", b"vehicle_status:bool failsafe;uint8_t nav_state"))
    data.extend(_message("F", b"cpuload:uint64_t timestamp;float load"))
    data.extend(
        _message("A", struct.pack("<BH", 0, 1) + b"vehicle_status:bool failsafe;uint8_t nav_state")
    )
    data.extend(_message("A", struct.pack("<BH", 0, 2) + b"cpuload:uint64_t timestamp;float load"))
    data.extend(_message("D", struct.pack("<H?B", 1, True, 4)))
    data.extend(_message("D", struct.pack("<HQf", 2, 1_000_000, 0.25)))
    data.extend(_message("D", struct.pack("<HQf", 2, 4_000_000, 0.75)))
    data.extend(_message("L", struct.pack("<BQ", ord("2"), 3_500_000) + b"lockstep stalled\0"))
    return bytes(data)


def test_minimal_parser_reads_topics_gaps_failsafe_and_console():
    parsed = _parse_internal(_synthetic_ulog())
    report = render_markdown(parsed, gap_seconds=1.0)

    assert len(parsed.topics["cpuload"].rows) == 2
    assert "3.000000" in report
    assert "failsafe=1" in report
    assert "load=0.75" in report
    assert "lockstep stalled" in report
    assert parsed.console[0].timestamp_us == 3_500_000
    assert parsed.console[0].level == ord("2")
    assert "Parser: `minimal`" in report


def test_minimal_parser_resolves_real_ulog_add_message_from_format():
    data = bytearray(struct.pack("<8sQ", b"ULog\x01\x12\x35", 0))
    data.extend(_message("F", b"cpuload:uint64_t timestamp;float load"))
    # Real PX4 ULogs put only the topic name in an Add Logged Message record;
    # the format comes from the preceding Format record.
    data.extend(_message("A", struct.pack("<BH", 0, 7) + b"cpuload"))
    data.extend(_message("D", struct.pack("<HQf", 7, 2_000_000, 0.5)))

    parsed = _parse_internal(bytes(data))

    assert parsed.topics["cpuload"].fields == [
        ("uint64_t", "timestamp"),
        ("float", "load"),
    ]
    assert parsed.topics["cpuload"].rows == [{"timestamp": 2_000_000, "load": 0.5}]


def test_minimal_parser_distinguishes_flag_bits_dropouts_and_tagged_logging():
    data = bytearray(struct.pack("<8sQ", b"ULog\x01\x12\x35", 0))
    data.extend(_message("B", bytes(40)))  # Flag Bits, not a dropout.
    data.extend(_message("C", struct.pack("<BHQ", ord("4"), 17, 8_000_000) + b"sensor timeout"))
    data.extend(_message("O", struct.pack("<H", 250)))

    parsed = _parse_internal(bytes(data))

    assert [(m.timestamp_us, m.level, m.text) for m in parsed.console] == [
        (8_000_000, ord("4"), "[17] sensor timeout")
    ]
    assert len(parsed.warnings) == 1
    assert parsed.warnings[0].endswith(": 250 ms")
    assert parsed.dropouts[0].before_hrt_us is None  # Console records are not topic samples.
    assert parsed.dropouts[0].after_hrt_us is None
