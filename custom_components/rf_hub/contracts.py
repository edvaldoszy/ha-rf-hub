"""Home Assistant-independent contracts for RF signals and definitions."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import Protocol

type Scalar = str | bool | int | float | None
type Fields = Mapping[str, Scalar]


class ContractError(ValueError):
    """An invalid argument to a model or strategy."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(f"{field}: {message}")


class TransportFailureKind(StrEnum):
    """Operational outcomes an adapter can report to the runtime."""

    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class StateOrigin(StrEnum):
    """Evidence behind an individual device state field."""

    UNKNOWN = "unknown"
    TX_ASSUMED = "tx_assumed"
    RX_OBSERVED = "rx_observed"
    DEVICE_REPORTED = "device_reported"


class TransportError(RuntimeError):
    """An operational failure from a radio adapter."""

    def __init__(self, kind: TransportFailureKind, message: str) -> None:
        self.kind = kind
        super().__init__(message)


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(name, "expected a non-empty string")


def _require_positive_integer(value: int, name: str) -> None:
    if type(value) is not int or value < 1:
        raise ContractError(name, "expected a positive integer")


def _freeze_fields(values: Fields, name: str) -> Fields:
    if not isinstance(values, Mapping):
        raise ContractError(name, "expected a mapping")
    snapshot = dict(values)
    for key, value in snapshot.items():
        _require_text(key, name)
        if value is None or type(value) in (str, bool, int):
            continue
        if type(value) is float and isfinite(value):
            continue
        raise ContractError(f"{name}.{key}", "expected a finite scalar or null")
    return MappingProxyType(snapshot)


def _freeze_timings(values: Sequence[int], *, tx: bool) -> tuple[int, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise ContractError("timings_us", "expected a sequence of integers")
    snapshot = tuple(values)
    if tx and not snapshot:
        raise ContractError("timings_us", "expected at least one TX pulse")
    for index, value in enumerate(snapshot):
        if type(value) is not int or (tx and value == 0):
            raise ContractError(f"timings_us[{index}]", "expected a signed pulse in µs")
    return snapshot


@dataclass(frozen=True, slots=True)
class DefinitionRef:
    """The exact revision of a named protocol or profile."""

    id: str
    revision: int

    def __post_init__(self) -> None:
        _require_text(self.id, "id")
        _require_positive_integer(self.revision, "revision")


@dataclass(frozen=True, slots=True)
class TxSignal:
    """One frame waveform in µs, frequency in Hz and total frames to transmit."""

    modulation: str
    frequency_hz: int
    timings_us: tuple[int, ...]
    total_frames: int

    def __post_init__(self) -> None:
        _require_text(self.modulation, "modulation")
        _require_positive_integer(self.frequency_hz, "frequency_hz")
        _require_positive_integer(self.total_frames, "total_frames")
        object.__setattr__(
            self, "timings_us", _freeze_timings(self.timings_us, tx=True)
        )


@dataclass(frozen=True, slots=True, weakref_slot=True)
class RxSignal:
    """Captured pulses in µs, with optional frequency in Hz and modulation.

    Marks are positive and spaces are negative. Empty captures and zero-length
    noise entries can be passed to a decoder for framing validation. Additional
    adapter metadata uses named scalars, with numeric units defined by the adapter.
    """

    receiver_id: str
    timings_us: tuple[int, ...]
    frequency_hz: int | None = None
    modulation: str | None = None
    metadata: Fields = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_text(self.receiver_id, "receiver_id")
        if self.frequency_hz is not None:
            _require_positive_integer(self.frequency_hz, "frequency_hz")
        if self.modulation is not None:
            _require_text(self.modulation, "modulation")
        object.__setattr__(
            self, "timings_us", _freeze_timings(self.timings_us, tx=False)
        )
        object.__setattr__(self, "metadata", _freeze_fields(self.metadata, "metadata"))


class RadioDirection(StrEnum):
    TX = "tx"
    RX = "rx"


class RadioStatus(StrEnum):
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    AVAILABLE = "available"


@dataclass(frozen=True, slots=True)
class RadioTarget:
    """Configured radio reference and required capabilities."""

    reference: str
    frequency_hz: int
    modulation: str

    def __post_init__(self) -> None:
        _require_text(self.reference, "reference")
        _require_positive_integer(self.frequency_hz, "frequency_hz")
        _require_text(self.modulation, "modulation")


@dataclass(frozen=True, slots=True)
class TransportStatus:
    """Availability and resolved identities for a consumer's two directions."""

    tx: RadioStatus = RadioStatus.DISABLED
    rx: RadioStatus = RadioStatus.DISABLED
    tx_id: str | None = None
    rx_id: str | None = None


class TransportBinding(Protocol):
    """Runtime operations on a single consumer's configured radios."""

    @property
    def status(self) -> TransportStatus: ...

    async def async_send(self, signal: TxSignal) -> None: ...

    def async_reconfigure(
        self, *, tx: RadioTarget | None = None, rx: RadioTarget | None = None
    ) -> None:
        """Replace both directions. An omitted target disables its direction."""
        ...

    def async_close(self) -> None:
        """Release the consumer and make subsequent sends unavailable."""
        ...


class RadioTransport(Protocol):
    """Transport injected into the runtime. Callbacks run on its event loop."""

    def async_bind(
        self,
        *,
        tx: RadioTarget | None = None,
        rx: RadioTarget | None = None,
        on_signal: Callable[[RxSignal], None] | None = None,
        on_status: Callable[[TransportStatus], None] | None = None,
    ) -> TransportBinding:
        """Bind a consumer. Read status for the initial value, then observe changes.

        Deliver each capture as a new signal object, shared by all callbacks
        for that capture on the receiver.
        """
        ...


@dataclass(frozen=True, slots=True)
class DecodedFrame:
    """Validated fields and their provenance, with an optional raw frame key."""

    protocol: DefinitionRef
    fields: Fields
    event: RxSignal
    raw: int | bytes | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.protocol, DefinitionRef):
            raise ContractError("protocol", "expected an exact protocol reference")
        if not isinstance(self.event, RxSignal):
            raise ContractError("event", "expected an RX signal")
        if self.raw is not None and type(self.raw) not in (int, bytes):
            raise ContractError("raw", "expected an integer or bytes")
        object.__setattr__(self, "fields", _freeze_fields(self.fields, "fields"))


@dataclass(frozen=True, slots=True)
class Action:
    """A request for an action defined by a profile."""

    id: str
    parameters: Fields = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_text(self.id, "id")
        object.__setattr__(
            self, "parameters", _freeze_fields(self.parameters, "parameters")
        )


@dataclass(frozen=True, slots=True)
class Effect:
    """Partial state updates, possibly empty."""

    changes: Fields = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "changes", _freeze_fields(self.changes, "changes"))


@dataclass(frozen=True, slots=True)
class Instance:
    """Persistent identity and bindings of a configured device."""

    id: str
    profile: DefinitionRef
    identity: Fields
    tx_id: str | None = None
    rx_id: str | None = None
    counter_group: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.id, "id")
        if not isinstance(self.profile, DefinitionRef):
            raise ContractError("profile", "expected an exact profile reference")
        for name in ("tx_id", "rx_id", "counter_group"):
            value = getattr(self, name)
            if value is not None:
                _require_text(value, name)
        object.__setattr__(self, "identity", _freeze_fields(self.identity, "identity"))


@dataclass(frozen=True, slots=True)
class CounterPolicy:
    """Counter field and unsigned range, shared by equivalent policies."""

    field: str
    modulus: int
    initial: int = 0

    def __post_init__(self) -> None:
        _require_text(self.field, "field")
        _require_positive_integer(self.modulus, "modulus")
        if type(self.initial) is not int or not 0 <= self.initial < self.modulus:
            raise ContractError("initial", "expected an integer within the modulus")

    def advance(self, value: int) -> int:
        if type(value) is not int or not 0 <= value < self.modulus:
            raise ContractError(self.field, "counter is outside the configured policy")
        return (value + 1) % self.modulus


class CounterState:
    """Runtime-owned in-memory allocations keyed by instance or explicit group."""

    def __init__(self) -> None:
        self._next: dict[tuple[str, str], tuple[CounterPolicy, int]] = {}

    def reserve(self, instance: Instance, policy: CounterPolicy) -> int:
        """Consume the next counter; callers arbitrate the send separately."""
        key = (
            ("group", instance.counter_group)
            if instance.counter_group is not None
            else ("instance", instance.id)
        )
        stored_policy, value = self._next.get(key, (policy, policy.initial))
        if stored_policy != policy:
            raise ContractError(
                "counter_group" if key[0] == "group" else "counter",
                f"incompatible counter policy for {key[1]!r}",
            )
        self._next[key] = (policy, policy.advance(value))
        return value


class Codec(Protocol):
    """Stateless waveform encoding and decoding for one protocol revision."""

    @property
    def ref(self) -> DefinitionRef: ...

    @property
    def frequency_hz(self) -> int: ...

    @property
    def modulation(self) -> str: ...

    @property
    def field_ranges(self) -> Mapping[str, tuple[int, int]]: ...

    @property
    def counter_policy(self) -> CounterPolicy | None: ...

    def encode(self, fields: Fields) -> TxSignal: ...

    def decode(self, event: RxSignal) -> tuple[DecodedFrame, ...]: ...


class IdentificationOutcome(StrEnum):
    """What an identification session learned from one capture."""

    WAITING = "waiting"
    INCOMPATIBLE = "incompatible"
    CONFIRMED = "confirmed"
    MISMATCH = "mismatch"


class IdentificationSession(Protocol):
    """Evidence gathered during one attempt to identify a device."""

    @property
    def identity(self) -> Fields | None:
        """Return the first candidate, which remains provisional until confirmed."""
        ...

    @property
    def quiet_until(self) -> float | None:
        """Return the monotonic deadline before arming the second capture."""
        ...

    def observe(
        self, signal: RxSignal, *, now: float, confirming: bool
    ) -> IdentificationOutcome:
        """Process one capture in the initial or explicitly armed second stage."""
        ...


class IdentificationStrategy(Protocol):
    """Optional protocol-specific instructions and factory for a capture session."""

    @property
    def button_translation_key(self) -> str: ...

    @property
    def capture_timeout_seconds(self) -> float: ...

    @property
    def test_action(self) -> Action: ...

    def new_session(self) -> IdentificationSession: ...

    def format_identity(self, identity: Fields) -> str: ...


@dataclass(frozen=True, slots=True)
class IdentityInput:
    """Protocol-specific text representation for one manual identity field."""

    parse: Callable[[str], int]
    format: Callable[[int], str]
    example: str
    description_key: str


class TxStrategy(Protocol):
    """Operations supplied by a strategy with a TX direction."""

    def prepare_tx(
        self, instance: Instance, action: Action, *, counter: int | None = None
    ) -> TxSignal: ...

    def tx_effect(self, action: Action) -> Effect: ...


class RxStrategy[Observation](Protocol):
    """Interpret decoded frames or another observation, such as a signal match."""

    def decode(self, event: RxSignal) -> tuple[Observation, ...]: ...

    def matches(self, instance: Instance, observation: Observation, /) -> bool: ...

    def effect(self, observation: Observation, /) -> Effect: ...
