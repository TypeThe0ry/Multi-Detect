"""Pure, source-agnostic projection of the visible battery interval."""
from fractions import Fraction
from math import ceil, inf, nextafter

from .x1_mission_first import Battery, Bounds, Quality

BASIS = "ASSUMED_SIM"


def _scalar(x):
    if type(x) not in (int, float) or not -1e15 <= x <= 1e15:
        raise ValueError("not a finite numeric measurement")
    return Fraction(str(x))


def _round_float(x, direction):
    f = float(x)
    if (direction == inf and f < x) or (direction == -inf and f > x):
        return nextafter(f, direction)
    return f


def battery_from_visible_wh(row, capacity_wh):
    """The common live/oracle projection of exactly one outward-quantized b pair."""
    if row is None or capacity_wh is None:
        return Battery(None, None, capacity_wh, quality=Quality.MISSING)
    try:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ValueError("expected a Wh pair")
        lo, hi = map(_scalar, row)
        cap = _scalar(capacity_wh)
        if (not 0 <= lo <= hi <= Fraction(ceil(10 * cap), 10) or lo > cap
                or (lo * 10).denominator != 1 or (hi * 10).denominator != 1):
            raise ValueError("out-of-domain Wh pair")
    except ValueError:
        return Battery(None, None, capacity_wh, quality=Quality.INVALID)
    hi = min(hi, cap)
    center = float((lo + hi) / 2)
    error = _round_float(max(Fraction(center) - lo, hi - Fraction(center)), inf)
    return Battery(center, error, _round_float(cap, inf), Bounds(
        _round_float(lo, -inf), _round_float(hi, inf)))
