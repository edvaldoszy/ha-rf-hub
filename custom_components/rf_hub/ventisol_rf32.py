# SPDX-License-Identifier: Apache-2.0

"""Ventisol Aires 32-bit OOK codec."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import reduce
from operator import xor
from types import MappingProxyType
from typing import ClassVar, NamedTuple

from .contracts import (
    ContractError,
    CounterPolicy,
    DecodedFrame,
    DefinitionRef,
    Fields,
    RxSignal,
    Scalar,
    TxSignal,
)

FREQUENCY = 433_920_000
FRAME_COUNT = 10
FRAME_DURATION_US = 40_080
MAX_ADDRESS = 0xFFFFF
_FIELD_RANGES = MappingProxyType(
    {
        "address": (0, MAX_ADDRESS),
        "command": (0, 31),
        "counter": (0, 7),
    }
)

_ZERO = (220, -760)
_ONE = (700, -280)
_FOOTER = (220, -8500)


class Frame(NamedTuple):
    """A checksum-valid frame, possibly carrying an unknown command."""

    address: int
    command: int
    counter: int


def encode_frame(address: Scalar, command: Scalar, counter: Scalar) -> int:
    """Pack fields and append the four-bit checksum."""
    address = _validate_field("address", address)
    command = _validate_field("command", command)
    counter = _validate_field("counter", counter)
    frame = (address << 12) | (command << 7) | (counter << 4)
    return frame | (_nibble_xor(frame) ^ 0xA)


def _nibble_xor(frame: int) -> int:
    return reduce(xor, ((frame >> shift) & 15 for shift in range(0, 32, 4)), 0)


def decode_frame(frame: int) -> Frame | None:
    """Unpack a 32-bit word when its checksum is valid."""
    if (
        type(frame) is not int
        or not 0 <= frame <= 0xFFFFFFFF
        or _nibble_xor(frame) != 0xA
    ):
        return None
    return Frame(frame >> 12, (frame >> 7) & 31, (frame >> 4) & 7)


def encode_timings(frame: int) -> list[int]:
    """Encode one frame including the inter-frame space."""
    if type(frame) is not int or not 0 <= frame <= 0xFFFFFFFF:
        raise ContractError("frame", "expected a 32-bit word")
    timings = []
    for bit in range(31, -1, -1):
        timings.extend(_ONE if frame & (1 << bit) else _ZERO)
    timings.extend(_FOOTER)
    return timings


def _iter_frames(timings: Sequence[int]) -> Iterator[tuple[int, Frame]]:
    """Decode segments bounded by idle spaces or an event boundary."""
    start = 0
    for index, pulse in enumerate(timings):
        if pulse <= -2500:
            # A gap should follow the footer mark, never a data mark.
            if (
                index - start == 65
                and (decoded := _decode_segment(timings[start:index])) is not None
            ):
                yield decoded
            start = index + 1
    if (decoded := _decode_segment(timings[start:])) is not None:
        yield decoded


def _decode_segment(pulses: Sequence[int]) -> tuple[int, Frame] | None:
    if len(pulses) not in (64, 65):
        return None
    if len(pulses) == 65 and not 140 <= pulses[-1] <= 360:
        return None
    frame = 0
    for index in range(0, 64, 2):
        mark, space = pulses[index], -pulses[index + 1]
        short, long = sorted((mark, space))
        if not (
            140 <= short <= 360
            and 590 <= long <= 900
            and 840 <= mark + space <= 1130
            and 2 * short <= long
        ):
            return None
        frame = (frame << 1) | (mark > space)
    if (decoded := decode_frame(frame)) is None:
        return None
    return frame, decoded


def _validate_field(name: str, value: object) -> int:
    minimum, maximum = _FIELD_RANGES[name]
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContractError(name, f"expected an integer in {minimum}…{maximum}")
    return value


def format_address(address: int) -> str:
    """Return a validated Ventisol address as five uppercase hex digits."""
    return f"{_validate_field('address', address):05X}"


@dataclass(frozen=True, slots=True)
class VentisolRF32Codec:
    """Ventisol's stateless RF32 codec and its revisioned parameters."""

    ref: ClassVar[DefinitionRef] = DefinitionRef("ventisol_rf32", 1)
    field_ranges: ClassVar[Mapping[str, tuple[int, int]]] = _FIELD_RANGES
    modulation: ClassVar[str] = "OOK"
    frequency_hz: ClassVar[int] = FREQUENCY
    counter_policy: ClassVar[CounterPolicy] = CounterPolicy(field="counter", modulus=8)
    frame_duration_us: ClassVar[int] = FRAME_DURATION_US
    burst_duration_us: ClassVar[int] = FRAME_DURATION_US * FRAME_COUNT

    def encode(self, fields: Fields) -> TxSignal:
        if not isinstance(fields, Mapping):
            raise ContractError("fields", "expected a mapping")
        for name in fields:
            if name not in self.field_ranges:
                raise ContractError(f"fields.{name}", "unknown RF32 field")
        word = encode_frame(
            fields.get("address"), fields.get("command"), fields.get("counter")
        )
        return TxSignal(
            modulation=self.modulation,
            frequency_hz=self.frequency_hz,
            timings_us=tuple(encode_timings(word)),
            total_frames=FRAME_COUNT,
        )

    def decode(self, event: RxSignal) -> tuple[DecodedFrame, ...]:
        if event.frequency_hz not in (None, self.frequency_hz):
            return ()
        if event.modulation not in (None, self.modulation):
            return ()
        return tuple(
            DecodedFrame(
                protocol=self.ref,
                fields=decoded._asdict(),
                event=event,
                raw=word,
            )
            for word, decoded in _iter_frames(event.timings_us)
        )


CODEC = VentisolRF32Codec()
