"""Shared X1 request renderer. V1 retains both historical encodings."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from .serialization import AutonomyContractError

RECOVERY_KEYS = frozenset('bcfhlnpqrsu')
MAX_EXTENSION_TOKENS = 180
TOKENIZER_SHA256 = "41927bd314d17d7d7fadb44e10cd0919f7b71528d7741596d8cbd15c6945ec44"
V2_LEGEND = (
    ' X1 wire 2: b=remaining Wh, h=hard time left ([] means no independent cutoff), '
    'p=plan time, q=reserve Wh/s, s=stage/phase. c=installed suffix, l=landing options, '
    'n=immediate landing, r=retask; path rows end in [WhLo,WhHi,sLo,sHi,mask]. '
    'mask bits 0/1/2/3 mean terrain/obstacle/survey/executable, 4/5 mean collisions, '
    '6 energy needed to keep control, 7 immediate. f bits 0..5 mean installed, control, '
    'tasks complete, auto recovery, complete retask set, complete landing set. '
    'u=[tag,sLo,sHi,...] is sustainable flight; 1 proves all delays, 2 uses the complete l set. '
    'Missing means unknown. Return is home (pad 0) only.'
)

TOKENIZER_PIN = Path('/data/models/huggingface/hub/models--LiquidAI--LFM3-Omni-2B/snapshots/21d75123f86c1f7ffb4bef1ea202710c4e7ebe67/tokenizer.json')


@dataclass(frozen=True, slots=True)
class VisibleTicketFacts:
    """Only frozen public values from the ticket's scoped producers."""

    b: tuple | None = None
    c: tuple | None = None
    f: int | None = None
    h: tuple | None = None
    l: tuple | None = None
    n: tuple | None = None
    p: tuple | None = None
    q: tuple | None = None
    r: tuple | None = None
    s: tuple | None = None
    u: tuple | None = None


@dataclass(frozen=True)
class RenderedX1Request:
    request: Mapping[str, Any]
    user_content: str


def negotiate_x1_wire_version(request: Mapping[str, Any]) -> Literal[1, 2]:
    """Validate the envelope's version marker and recovery presence only."""
    if 'wire_v' not in request:
        if 'recovery' in request:
            raise AutonomyContractError('recovery requires wire_v=2')
        return 1
    version = request['wire_v']
    if type(version) is not int or version != 2:
        raise AutonomyContractError(f'unsupported X1 wire_v: {version!r}')
    if 'recovery' not in request:
        raise AutonomyContractError('wire_v=2 requires recovery')
    return 2


def _require(condition, field):
    if not condition:
        raise AutonomyContractError(f'invalid X1 wire_v=2 recovery.{field}')


def _seq(value, size, field):
    _require(isinstance(value, (list, tuple)) and len(value) == size, field)
    return value


def _enum(value, upper, field):
    _require(type(value) is int and 0 <= value <= upper, field)
    return value


def _scalar(value, *, wh, upper, quantizing, field):
    _require(type(value) in (int, float) and 0 <= value <= 9999, field)
    number = Decimal(str(value))
    limit = Decimal('999.9') if wh else Decimal(9999)
    _require(number.is_finite() and 0 <= number <= limit, field)
    rounded = number.quantize(Decimal('.1') if wh else Decimal(1),
                              rounding=ROUND_CEILING if upper else ROUND_FLOOR)
    _require(quantizing or rounded == number, field)
    return int(rounded) if rounded == int(rounded) else float(rounded)


def recovery_values(raw, *, quantizing=False):
    """Validate the closed layout and normalize numbers; never truncate a set."""
    _require(isinstance(raw, Mapping) and raw.keys() <= RECOVERY_KEYS, '*')

    def scalar(v, key, *, wh=False, upper=False):
        return _scalar(v, wh=wh, upper=upper, quantizing=quantizing, field=key)

    def pair(v, key, *, wh=False, unknown=False):
        a, b = _seq(v, 2, key)
        if unknown and a is None and b is None:
            return [None, None]
        lo, hi = scalar(a, key, wh=wh), scalar(b, key, wh=wh, upper=True)
        _require(a <= b, key)  # before outward rounding
        return [lo, hi]

    def j(v, key):
        _seq(v, 5, key)
        mask = _enum(v[4], 255, key)
        _require(mask & 17 != 17 and mask & 34 != 34, key)
        _require(not mask & 128 or (key == 'n' and mask & 12 == 12), key)
        return [*pair(v[:2], key, wh=True, unknown=True),
                *pair(v[2:4], key, unknown=True), mask]

    result = {}
    for key in sorted(raw):
        v = raw[key]
        if key in ('b', 'p', 'h'):
            result[key] = [] if key == 'h' and v in ([], ()) else pair(v, key, wh=key == 'b')
        elif key == 'f':
            result[key] = _enum(v, 63, key)
        elif key == 'c':
            result[key] = j(v, key)
        elif key in ('n', 'r'):
            _seq(v, 6, key)
            result[key] = [_enum(v[0], 10 if key == 'n' else 7, key), *j(v[1:], key)]
        elif key == 'l':
            _require(isinstance(v, (tuple, list)) and len(v) <= 2, key)
            rows = []
            for row in v:
                _seq(row, 8, key)
                rows.append([_enum(row[0], 10, key), *pair(row[1:3], key), *j(row[3:], key)])
            _require(len({row[0] for row in rows}) == len(rows) and
                     sum(row[0] != 0 for row in rows) <= 1, key)
            result[key] = sorted(rows, key=lambda row: row[0])
            _require(quantizing or result[key] == rows, key)
        elif key == 'q':
            a, b = _seq(v, 2, key)
            result[key] = [scalar(a, key, wh=True, upper=True), scalar(b, key, upper=True)]
        elif key == 's':
            a, b = _seq(v, 2, key)
            result[key] = [_enum(a, 63, key), _enum(b, 4, key)]
        elif key == 'u':
            _require(isinstance(v, (tuple, list)) and len(v) in (3, 5), key)
            tag = _enum(v[0], 2, key)
            _seq(v, 5 if tag == 1 else 3, key)
            result[key] = [tag, *pair(v[1:3], key), *(scalar(x, key) for x in v[3:])]
    if result.get('u', [None])[0] == 2:
        _require(bool(result.get('l')) and bool(result.get('f', 0) & 32), 'u')
    return result


def _compact(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def parse_x1_request(content: str):
    """Parse a rendered message without accepting duplicate evidence or NaN."""
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise AutonomyContractError(f'duplicate X1 JSON key: {k}')
            result[k] = v
        return result

    def invalid(value):
        raise AutonomyContractError(f'invalid X1 JSON number: {value}')

    def finite(value):
        number = float(value)
        if not -float('inf') < number < float('inf'):
            invalid(value)
        return number

    return json.loads(content, object_pairs_hook=unique, parse_constant=invalid, parse_float=finite)


@lru_cache(maxsize=1)
def _pinned_tokenizer():
    from tokenizers import Tokenizer

    source = TOKENIZER_PIN.read_bytes()
    if sha256(source).hexdigest() != TOKENIZER_SHA256:
        raise AutonomyContractError('X1 wire tokenizer pin mismatch')
    return Tokenizer.from_str(source.decode('utf-8'))


def assert_v2_token_budget(request: Mapping[str, Any]) -> int:
    """Count the extension only, with the parent dataset's pinned tokenizer."""
    if negotiate_x1_wire_version(request) != 2:
        raise AutonomyContractError('extension budget requires wire_v=2')
    extension = {'wire_v': 2, 'recovery': recovery_values(request['recovery'])}
    count = len(_pinned_tokenizer().encode(_compact(extension), add_special_tokens=False).ids)
    if count > MAX_EXTENSION_TOKENS:
        raise AutonomyContractError(f'X1 wire extension uses {count} tokens (limit {MAX_EXTENSION_TOKENS})')
    return count


def render_x1_request(
    *, task: str, base_request: Mapping[str, Any], wire: VisibleTicketFacts | None = None,
    perception: Mapping[str, Any] | None = None, style: Literal['live', 'canonical'] = 'live',
) -> RenderedX1Request:
    """Render producer facts or replay the exact v2 object, never consult a sidecar."""
    version = negotiate_x1_wire_version(base_request)
    request = dict(base_request)
    if perception is not None:
        if 'perception' in request:
            raise AutonomyContractError('perception was supplied twice')
        request['perception'] = dict(perception)
    if wire is not None:
        if version == 2 or not isinstance(wire, VisibleTicketFacts):
            raise AutonomyContractError('expected one set of X1 v2 ticket facts')
        facts = {f.name: v for f in fields(wire) if (v := getattr(wire, f.name)) is not None}
        progress = request.get('mission_progress')
        if isinstance(progress, Mapping):
            facts.pop('s', None)
            if 'remaining_time_s' in progress:
                facts.pop('p', None)
        request.update(wire_v=2, recovery=recovery_values(facts, quantizing=True))
        version = 2
    if version == 2:
        assert_v2_token_budget(request)
        request['recovery'] = recovery_values(request['recovery'])
        try:
            content = _compact({'task': task, 'request': request})
        except (ValueError, TypeError) as exc:
            raise AutonomyContractError('invalid X1 v2 JSON') from exc
        return RenderedX1Request(parse_x1_request(content)['request'], content)
    if style == 'canonical':
        from .serialization import canonical_json

        return RenderedX1Request(request, canonical_json({'task': task, 'request': request}))
    if style != 'live':
        raise ValueError('style must be live or canonical')
    return RenderedX1Request(request, json.dumps({'task': task, 'request': request}))
