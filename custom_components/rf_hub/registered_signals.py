"""Validated RAW and fixed RF signal definitions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType

from .contracts import DefinitionRef, Fields, RxSignal, Scalar, TxSignal
from .definition_schema import Path, Schema, read_definition
from .yaml_reader import YamlLimits

_MAX_PULSES = 512
_MAX_PULSE_US = 100_000
_MAX_FRAME_US = 500_000
_MAX_BURST_US = 2_000_000
_MAX_TOTAL_FRAMES = 32
_MAX_CODE_BITS = 64
_MAX_TOLERANCE_US = 5_000
_MAX_TOLERANCE_PCT = 30
_DEFAULT_YAML_LIMITS = YamlLimits()

type _Interval = tuple[int, int]
type _PulseRanges = tuple[_Interval, ...]
type _PulseOptions = tuple[_PulseRanges, ...]


def _same_scalar(left: Scalar, right: Scalar) -> bool:
    return type(left) is type(right) and left == right


def _match_ranges(value: Iterable[int], ranges: _PulseRanges) -> bool:
    return all(
        lower <= pulse <= upper
        for pulse, (lower, upper) in zip(value, ranges, strict=True)
    )


def _overlapping_ranges(left: _PulseRanges, right: _PulseRanges) -> bool:
    return all(
        max(a_lower, b_lower) <= min(a_upper, b_upper)
        for (a_lower, a_upper), (b_lower, b_upper) in zip(left, right, strict=True)
    )


@dataclass(frozen=True, slots=True)
class FixedEncoding:
    """Signed mark/space pairs used to encode binary symbols."""

    zero_us: tuple[int, int]
    one_us: tuple[int, int]


@dataclass(frozen=True, slots=True)
class SignalDefinition:
    """An exact revision of a waveform and its reception rules.

    Use load_signal for validation of incoming definition data.
    """

    ref: DefinitionRef
    strategy: str
    frequency_hz: int
    modulation: str
    timings_us: tuple[int, ...]
    total_frames: int
    tolerance_us: int
    tolerance_pct: int
    required_metadata: Fields
    code: str | None = None
    encoding: FixedEncoding | None = None
    comparison: str | None = None
    mask: str | None = None
    schema_version: int = 1
    _ranges: _PulseRanges = field(init=False, repr=False)
    _symbols: _PulseOptions = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "required_metadata", MappingProxyType(dict(self.required_metadata))
        )
        object.__setattr__(self, "_ranges", self._pulse_ranges(self.timings_us))
        encoding = self.encoding
        symbols = (
            (
                self._pulse_ranges(encoding.zero_us),
                self._pulse_ranges(encoding.one_us),
            )
            if encoding is not None
            else ()
        )
        object.__setattr__(self, "_symbols", symbols)

    def tx_signal(self) -> TxSignal:
        """Return one nominal frame and its transmission count."""
        return TxSignal(
            self.modulation, self.frequency_hz, self.timings_us, self.total_frames
        )

    def match(
        self, event: RxSignal, *, check_metadata: bool = True
    ) -> tuple[int | None] | None:
        """Match one complete frame and return the full fixed code when applicable."""
        timings = event.timings_us
        if (
            len(timings) != len(self.timings_us)
            or event.frequency_hz not in (None, self.frequency_hz)
            or event.modulation not in (None, self.modulation)
        ):
            return None
        if check_metadata and any(
            key not in event.metadata or not _same_scalar(value, event.metadata[key])
            for key, value in self.required_metadata.items()
        ):
            return None
        if self.code is None:
            return (None,) if _match_ranges(timings, self._ranges) else None

        full_code = 0
        for index, expected in enumerate(self.code):
            pair = timings[2 * index : 2 * index + 2]
            matches = [
                bit
                for bit, ranges in enumerate(self._symbols)
                if _match_ranges(pair, ranges)
            ]
            if len(matches) != 1:
                return None
            bit = matches[0]
            if (self.mask is None or self.mask[index] == "1") and bit != int(expected):
                return None
            full_code = (full_code << 1) | bit
        return (full_code,)

    def overlaps(self, other: SignalDefinition) -> bool:
        """Return whether both signals could accept one capture at their radio target."""
        if (
            self.frequency_hz != other.frequency_hz
            or self.modulation != other.modulation
            or len(self.timings_us) != len(other.timings_us)
        ):
            return False
        if any(
            not _same_scalar(self.required_metadata[key], other.required_metadata[key])
            for key in self.required_metadata.keys() & other.required_metadata.keys()
        ):
            return False

        # Compare a pair at a time to keep the mark and space of a fixed symbol
        # together. A final unpaired mark is only possible in two RAW definitions.
        return all(
            any(
                _overlapping_ranges(left, right)
                for left in self._pulse_options(index)
                for right in other._pulse_options(index)
            )
            for index in range(0, len(self.timings_us), 2)
        )

    def _pulse_ranges(self, timings: Iterable[int]) -> _PulseRanges:
        ranges: list[_Interval] = []
        for pulse in timings:
            duration = abs(pulse)
            tolerance = max(self.tolerance_us, duration * self.tolerance_pct // 100)
            lower = max(1, duration - tolerance)
            upper = duration + tolerance
            ranges.append((lower, upper) if pulse > 0 else (-upper, -lower))
        return tuple(ranges)

    def _pulse_options(self, offset: int) -> _PulseOptions:
        if self.code is None:
            return (self._ranges[offset : offset + 2],)
        index = offset // 2
        if self.mask is not None and self.mask[index] == "0":
            return self._symbols
        return (self._symbols[int(self.code[index])],)


def _timings(
    schema: Schema, value: object, path: Path, *, pair: bool = False
) -> tuple[int, ...]:
    entries = schema.sequence(value, path)
    if pair and len(entries) != 2:
        raise schema.error(path, "expected a mark/space pair")
    if not 1 <= len(entries) <= _MAX_PULSES:
        raise schema.error(path, f"expected between 1 and {_MAX_PULSES} pulses")
    pulses: list[int] = []
    for index, pulse in enumerate(entries):
        lower, upper = (1, _MAX_PULSE_US) if index % 2 == 0 else (-_MAX_PULSE_US, -1)
        pulses.append(schema.integer(pulse, (*path, index), lower, upper))
    return tuple(pulses)


def _binary(schema: Schema, value: object, path: Path) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= _MAX_CODE_BITS
        or any(bit not in "01" for bit in value)
    ):
        raise schema.error(
            path, f"expected a binary string of 1..{_MAX_CODE_BITS} bits"
        )
    return value


def _metadata(schema: Schema, value: object) -> Fields:
    path = ("required_metadata",)
    metadata: dict[str, Scalar] = {}
    for key, entry in schema.mapping(value, path).items():
        if not key.strip():
            raise schema.error((*path, key), "expected a non-empty key")
        if (
            entry is None
            or type(entry) in (int, str, bool)
            or (type(entry) is float and isfinite(entry))
        ):
            metadata[key] = entry
        else:
            raise schema.error((*path, key), "expected a finite scalar or null")
    return metadata


def _fixed(
    schema: Schema, document: Mapping[str, object]
) -> tuple[str, FixedEncoding, str, str | None]:
    code = _binary(schema, document["code"], ("code",))
    encoding_doc = schema.mapping(
        document["encoding"], ("encoding",), keys=("zero_us", "one_us")
    )
    zero = _timings(schema, encoding_doc["zero_us"], ("encoding", "zero_us"), pair=True)
    one = _timings(schema, encoding_doc["one_us"], ("encoding", "one_us"), pair=True)
    encoding = FixedEncoding((zero[0], zero[1]), (one[0], one[1]))
    comparison = schema.identifier(document["comparison"], ("comparison",))
    if comparison == "exact":
        if "mask" in document:
            raise schema.error(("mask",), "mask is only allowed with masked comparison")
        return code, encoding, comparison, None
    if comparison != "masked":
        raise schema.error(("comparison",), "expected exact or masked")
    if "mask" not in document:
        raise schema.error(("mask",), "required with masked comparison")
    mask = _binary(schema, document["mask"], ("mask",))
    if len(mask) != len(code) or "1" not in mask:
        raise schema.error(
            ("mask",), "expected one bit per code bit and at least one 1"
        )
    return code, encoding, comparison, mask


def load_signal(
    data: str | bytes | Mapping[str, object],
    *,
    source: str = "<signal>",
    limits: YamlLimits = _DEFAULT_YAML_LIMITS,
) -> SignalDefinition:
    """Validate a versioned signal from YAML text or a form data mapping."""
    document, ref, schema = read_definition(data, source=source, limits=limits)
    strategy = schema.identifier(document.get("strategy"), ("strategy",))
    match strategy:
        case "raw":
            signal_keys = ("timings_us",)
            optional_keys = ("required_metadata",)
        case "fixed":
            signal_keys = ("code", "encoding", "comparison")
            optional_keys = ("required_metadata", "mask")
        case _:
            raise schema.error(("strategy",), "expected raw or fixed")
    schema.mapping(
        document,
        (),
        keys=(
            "schema_version",
            "id",
            "revision",
            "strategy",
            "frequency_hz",
            "modulation",
            "total_frames",
            "tolerance_us",
            "tolerance_pct",
            *signal_keys,
        ),
        optional_keys=optional_keys,
    )
    schema.integer(document["schema_version"], ("schema_version",), 1, 1)
    frequency = schema.integer(document["frequency_hz"], ("frequency_hz",), 1)
    if document["modulation"] != "ook":
        raise schema.error(("modulation",), "expected ook")
    total_frames = schema.integer(
        document["total_frames"], ("total_frames",), 1, _MAX_TOTAL_FRAMES
    )
    tolerance_us = schema.integer(
        document["tolerance_us"], ("tolerance_us",), 0, _MAX_TOLERANCE_US
    )
    tolerance_pct = schema.integer(
        document["tolerance_pct"], ("tolerance_pct",), 0, _MAX_TOLERANCE_PCT
    )
    metadata = _metadata(schema, document.get("required_metadata", {}))
    if strategy == "raw":
        timings = _timings(schema, document["timings_us"], ("timings_us",))
        frame_path = ("timings_us",)
        code, encoding, comparison, mask = None, None, None, None
    else:
        code, encoding, comparison, mask = _fixed(schema, document)
        pairs = {"0": encoding.zero_us, "1": encoding.one_us}
        timings = tuple(pulse for bit in code for pulse in pairs[bit])
        frame_path = ("code",)

    duration = sum(abs(pulse) for pulse in timings)
    if duration > _MAX_FRAME_US:
        raise schema.error(frame_path, f"nominal frame exceeds {_MAX_FRAME_US} µs")
    if duration * total_frames > _MAX_BURST_US:
        raise schema.error(
            ("total_frames",), f"nominal burst exceeds {_MAX_BURST_US} µs"
        )

    signal = SignalDefinition(
        ref=ref,
        strategy=strategy,
        frequency_hz=frequency,
        modulation="OOK",
        timings_us=timings,
        total_frames=total_frames,
        tolerance_us=tolerance_us,
        tolerance_pct=tolerance_pct,
        required_metadata=metadata,
        code=code,
        encoding=encoding,
        comparison=comparison,
        mask=mask,
    )
    if encoding is not None and _overlapping_ranges(*signal._symbols):
        raise schema.error(("encoding",), "zero and one symbol pulse ranges overlap")
    return signal
