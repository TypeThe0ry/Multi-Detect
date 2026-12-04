"""A survey marker is a ground object: every retask variant finding must sit on the DEM ground."""
import json
from pathlib import Path

import pytest

from scripts import run_x1_autonomy_demo as demo
from scripts import generate_x1_assumed_sim_bounds as bounds

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("variant", bounds.RETASK_EVENT_VARIANTS)
def test_variant_finding_is_on_the_dem_ground(variant):
    terrain = demo.load_local_dem_grid(ROOT / f"simulation/terrain/{bounds.WORLD}.dem.json")
    schedule = json.loads((ROOT / bounds.retask_event_pins(variant).schedule).read_text())
    position = schedule["faults"][0]["values"]["position_estimate"]
    north, east = terrain.local_from_wgs84(position["lat_deg"], position["lon_deg"])
    assert position["alt_amsl_m"] == pytest.approx(terrain.sample_local(north, east).elevation_m, abs=0.01)
