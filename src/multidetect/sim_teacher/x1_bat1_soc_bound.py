"""Opt-in SOC error bound for the reviewed X1 SITL BAT1 coulomb model."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re

from multidetect.autonomy.serialization import strict_json_loads

SOURCE_ROOT = Path(__file__).resolve().parents[3]
CASE_DIR = SOURCE_ROOT / 'configs/simulation/x1-bat1-coulomb-return'
REVIEW_NAME = 'bat1-soc-bound-review.json'
SCHEMA = 'x1.sitl-bat1-soc-bound-review.v1'
PROFILE_ID = 'mc-bat1-coulomb-return-inside-60'
PROFILE_SHA256 = 'f6859741dc91a74eb622759f78bdb6bf235a8cde7ce79bdfe94d0bb4661f30bd'
IMAGE_ID = 'sha256:a855264a6c539ccd15c6791484aa530f4de6049b15b79c542d60c68b9f54f577'
PATCHES = (
    ('gz-esc-electrical-53afcc82.patch', 'e22a3f2be85359b527f8e479389badcfa3b1c0e06ac2563b6cb171a7d917e18b'),
    ('gz-esc-physical-bat1-after-electrical.patch', 'd70d13357ef05a04271e0ec9ac2c8c800c24c425e3405a62fad4da8bb809149a'),
)
MASS_NOTE = '质量偏差 3.72 vs 2.837 kg，悬停功率约 1.5 倍，不外推实机'
CAPACITY_MAH = 6600
LEGACY_ERROR_PP = 54
REVIEWED_ERROR_PP = 2
MAX_ERROR_PP = 3
MAX_AGE_MS = 500


def coulomb_row(row):
    """Check the MAVLink BAT1 signature and rounded SOC/Q consistency.

    Immutable image/patch binding establishes which integrator produced the
    packet. Independently check its 6600 mAh wire mapping within 0.5 pp plus
    1 mAh of quantization. Clamp the reference at depletion as PX4 does.
    """
    fields = ('id', 'fault_bitmask', 'charge_state', 'battery_remaining',
              'current_consumed', 'current_battery')
    pack, faults, state, pct, charge, current = (row.get(key) for key in fields)
    if (not all(type(value) is int for value in (pack, faults, state, pct, charge, current))
            or pack != 0 or faults != 0 or state not in (1, 2, 3)
            or not 0 <= pct <= 100 or not 0 <= charge < 2**31 or not 0 <= current <= 20_000):
        return False
    return abs(pct * CAPACITY_MAH - 100 * max(0, CAPACITY_MAH - charge)) <= CAPACITY_MAH // 2 + 100


@dataclass(frozen=True)
class Bat1SocBound:
    soc_error_pct: float
    review_sha256: str

    def for_row(self, row):
        return self.soc_error_pct if coulomb_row(row) else LEGACY_ERROR_PP


def load_review(*, profile_id, container, case_dir=CASE_DIR, source_root=SOURCE_ROOT):
    """Admit a review only for the named profile and inspected runtime image."""
    if profile_id != PROFILE_ID or not isinstance(container, dict):
        return None
    # Collector image_id comes from inspect .Image. The display image and its
    # source label can still describe the launch plan.
    container_id = container.get('container_id')
    if (container.get('image_id') != IMAGE_ID or type(container_id) is not str
            or re.fullmatch(r'[0-9a-f]{64}', container_id) is None):
        return None
    expected = dict(schema=SCHEMA, decision='approved', basis='ASSUMED_SIM', scope='SITL-only',
                    image_id=IMAGE_ID, patch_sha256=[digest for _, digest in PATCHES], profile_id=PROFILE_ID)
    try:
        if sha256((case_dir / 'profile.json').read_bytes()).hexdigest() != PROFILE_SHA256:
            return None
        data = (case_dir / REVIEW_NAME).read_bytes()
        review = strict_json_loads(data)
        if not isinstance(review, dict) or any(review.get(key) != value for key, value in expected.items()):
            return None
        error = review.get('soc_error_pct')
        if type(error) not in (int, float) or not REVIEWED_ERROR_PP <= error <= MAX_ERROR_PP:
            return None
        if (MASS_NOTE not in (review.get('mass_note') if isinstance(review.get('mass_note'), str) else '')
                or any(not isinstance(review.get(key), str) or not review[key].strip()
                       for key in ('reviewer', 'approval_basis', 'review_report'))):
            return None
        patch_dir = source_root / 'simulation/px4/patches'
        if any(sha256((patch_dir / name).read_bytes()).hexdigest() != digest for name, digest in PATCHES):
            return None
    except (OSError, ValueError, RecursionError):
        return None
    return Bat1SocBound(float(error), sha256(data).hexdigest())
