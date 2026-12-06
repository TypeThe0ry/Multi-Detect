from hashlib import sha256
import json

from scripts import x1_longphase_audit as audit


def test_geometric_touchdown_without_counter_keeps_long_phase_unknown(tmp_path, monkeypatch):
    (tmp_path / 'flight').mkdir()
    result = tmp_path / 'flight/result.json'
    result.write_text(json.dumps({'flight': {'native_handoff': dict(
        action='return', confirmed=True, landed_by_native=True,
        touchdown_certification={'state': 'certified'},
    )}}))
    mavlink = tmp_path / 'mavlink.jsonl'
    before = dict(message_type='scenario_visible_truth_sample', hrt_us=1_000_000, received_us=999_000,
                  x=202.0, y=0.0, z=-84.0, vx=5.0, vy=0.0, vz=0.0)
    command = dict(message_type='scenario_native_command', action='return', command=20,
                   sent_monotonic_ns=1_000_000_000, ack_result=0)
    mavlink.write_text('\n'.join(map(json.dumps, (before, command))) + '\n')
    inputs = dict(attempt=str(tmp_path), mavlink=str(mavlink), mavlink_sha256=sha256(mavlink.read_bytes()).hexdigest(),
                  template_sha256='1' * 64, schedule_sha256='2' * 64, dem_sha256='3' * 64,
                  ticket={'radius_m': 202.0}, recovery_preview={'home': None}, recorded_mc_phase_inputs=None)
    monkeypatch.setattr(audit, 'read_attempt', lambda _: inputs)
    observed = audit.audit_attempt(tmp_path)
    assert observed['touchdown_state'] == 'certified'
    assert observed['last_truth_before_command']['radius_from_ned_origin_m'] == 202
    assert observed['coverage'] == 'unknown'
    assert observed['reason'] == 'same_frame_counter_not_archived'
    assert observed['recovery_preview']['home'] is None and 'energy' not in observed


def test_raw_hrt_overlap_is_only_inventory(tmp_path):
    path = tmp_path / 'raw.jsonl'
    path.write_text(json.dumps(dict(end_us=500, samples=[[10, [0, 0, 0, 0]]])) + '\n')
    result = audit.inventory(path, 'esc')
    assert result == dict(path=str(path), sha256=sha256(path.read_bytes()).hexdigest(), rows=1,
                          process_bound_rows=0, samples=1, host_us=[500, 500], hrt_us=[10, 10])
