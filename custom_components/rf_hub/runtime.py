"""Coordinate RF devices on the transport's event loop."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from math import isfinite
from time import monotonic
from types import MappingProxyType
from weakref import WeakValueDictionary

from .contracts import (
    Action,
    ContractError,
    CounterPolicy,
    CounterState,
    DecodedFrame,
    DefinitionRef,
    Effect,
    Fields,
    Instance,
    RadioStatus,
    RadioTarget,
    RadioTransport,
    RxSignal,
    Scalar,
    StateOrigin,
    TransportBinding,
    TransportError,
    TransportFailureKind,
    TransportStatus,
    TxSignal,
)
from .profile import Catalog, SignalStrategy, Strategy, StructuredStrategy

_LOGGER = logging.getLogger(__name__)
_DEFAULT_RX_WINDOW = 0.350
_HISTORY_LIMIT = 256

type FrameContent = int | bytes | tuple[tuple[str, Scalar], ...]
type FrameKey = tuple[str, DefinitionRef, FrameContent, Scalar]
type RepeatKey = tuple[object, FrameKey]
type EchoKey = tuple[str, FrameKey]
type StateListener = Callable[[DeviceSnapshot], None]
type QueuedCapture = tuple[RxSignal, float, tuple[DeviceRuntime, ...]]


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    """Current values, evidence by field and independent radio availability."""

    values: Fields
    origins: Mapping[str, StateOrigin]
    transport: TransportStatus

    @property
    def rf_sync(self) -> RadioStatus:
        return self.transport.rx

    def origin(self, field: str) -> StateOrigin:
        return self.origins.get(field, StateOrigin.UNKNOWN)


@dataclass(slots=True)
class _Transmitter:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0
    next_send: float = 0.0


def _available_tx(binding: TransportBinding) -> str:
    status = binding.status
    if status.tx is not RadioStatus.AVAILABLE or status.tx_id is None:
        raise TransportError(TransportFailureKind.UNAVAILABLE, "TX is unavailable")
    return status.tx_id


def _prepare_tx(
    strategy: Strategy, instance: Instance, action: Action, counters: CounterState
) -> TxSignal:
    policy = strategy.counter_policy
    counter = counters.reserve(instance, policy) if policy is not None else None
    return strategy.prepare_tx(instance, action, counter=counter)


class _FrameHistory[Key]:
    """Track recent frames with both time and capacity limits."""

    def __init__(self) -> None:
        self._deadlines: dict[Key, float] = {}

    def contains(self, key: Key, now: float) -> bool:
        return self._deadlines.get(key, now) > now

    def remember(self, key: Key, now: float, deadline: float) -> None:
        for entry, expires in tuple(self._deadlines.items()):
            if expires <= now:
                del self._deadlines[entry]
        self._deadlines.pop(key, None)
        self._deadlines[key] = deadline
        if len(self._deadlines) > _HISTORY_LIMIT:
            del self._deadlines[next(iter(self._deadlines))]

    def discard(self, matches: Callable[[Key], bool]) -> None:
        for key in tuple(self._deadlines):
            if matches(key):
                del self._deadlines[key]


def _frame_key(frame: DecodedFrame, strategy: Strategy) -> FrameKey:
    content: FrameContent | None = frame.raw
    if content is None:
        content = tuple(sorted(frame.fields.items()))
    action = frame.fields["action"] if isinstance(strategy, SignalStrategy) else None
    return (frame.event.receiver_id, frame.protocol, content, action)


class DeviceRuntime:
    """The adapter-facing handle to one active device registration."""

    def __init__(
        self, runtime: RFHubRuntime, instance: Instance, strategy: Strategy
    ) -> None:
        self._runtime = runtime
        self._instance = instance
        self._strategy = strategy
        self._token = object()
        self._binding: TransportBinding
        self._closed = False
        self._lock = runtime._instance_locks.setdefault(instance.id, asyncio.Lock())
        self._listeners: dict[object, StateListener] = {}
        self._snapshot = DeviceSnapshot(
            MappingProxyType({}), MappingProxyType({}), TransportStatus()
        )
        self._rx_versions: dict[str, int] = {}

    @property
    def snapshot(self) -> DeviceSnapshot:
        return self._snapshot

    def subscribe(self, listener: StateListener) -> Callable[[], None]:
        """Observe subsequent snapshot changes and return an unsubscribe callback."""
        self._require_active()
        token = object()
        self._listeners[token] = listener

        def unsubscribe() -> None:
            self._listeners.pop(token, None)

        return unsubscribe

    def close(self) -> None:
        """Release the transport binding and invalidate queued device actions."""
        if self._closed:
            return
        self._closed = True
        del self._runtime._devices[self._instance.id]
        self._listeners.clear()
        self._runtime._repeats.discard(lambda key: key[0] is self._token)
        self._binding.async_close()
        self._update_status(self._binding.status)

    async def async_send(self, action: Action) -> None:
        """Dispatch one logical action and propagate its transport outcome."""
        self._require_active()
        effect = self._strategy.tx_effect(action)

        async with (
            self._lock,
            self._runtime._reserve_transmitter(self._available_tx) as transmitter,
        ):
            await self._dispatch(action, effect, transmitter)

    def _require_active(self) -> None:
        if self._closed:
            raise TransportError(TransportFailureKind.UNAVAILABLE, "Device is closed")

    def _available_tx(self) -> str:
        self._require_active()
        return _available_tx(self._binding)

    async def _dispatch(
        self, action: Action, effect: Effect, transmitter: _Transmitter
    ) -> None:
        signal = _prepare_tx(
            self._strategy, self._instance, action, self._runtime._counters
        )
        echoes = self._tx_echoes(signal)
        prior_rx = {name: self._rx_versions.get(name) for name in effect.changes}
        self._runtime._pending_echoes.update(echoes)

        origin: StateOrigin | None = None
        try:
            await self._runtime._send(self._binding, signal, transmitter)
        except TransportError as error:
            origin = (
                StateOrigin.UNKNOWN
                if error.kind is TransportFailureKind.UNCERTAIN
                else None
            )
            raise
        except (asyncio.CancelledError, Exception):
            origin = StateOrigin.UNKNOWN
            raise
        else:
            origin = StateOrigin.TX_ASSUMED
        finally:
            self._runtime._pending_echoes.difference_update(echoes)
            if echoes and origin is not None:
                now = self._runtime._clock()
                window = self._runtime._rx_window(self._strategy.rx_ref)
                deadline = max(now, transmitter.next_send) + window
                for echo in echoes:
                    self._runtime._echoes.remember(echo, now, deadline)

            if origin is not None and not self._closed:
                changes = {
                    name: value
                    for name, value in effect.changes.items()
                    if prior_rx[name] == self._rx_versions.get(name)
                }
                self._apply(changes, origin)

    def _tx_echoes(self, signal: TxSignal) -> tuple[EchoKey, ...]:
        receiver = self._binding.status.rx_id
        if receiver is None:
            return ()

        event = RxSignal(
            receiver, signal.timings_us, signal.frequency_hz, signal.modulation
        )
        return tuple(
            (self._instance.id, _frame_key(frame, self._strategy))
            for frame in self._strategy.echo_frames(event)
        )

    def _receive(self, signal: RxSignal) -> None:
        if not self._closed:
            self._runtime._receive(signal)

    def _update_status(self, status: TransportStatus) -> None:
        previous = self._snapshot
        if (
            status.rx is not RadioStatus.AVAILABLE
            or previous.transport.rx_id != status.rx_id
        ):
            self._runtime._repeats.discard(lambda key: key[0] is self._token)
        self._publish(DeviceSnapshot(previous.values, previous.origins, status))

    def _observe(self, frame: DecodedFrame) -> None:
        effect = self._strategy.effect(frame)
        for name in effect.changes:
            self._rx_versions[name] = self._rx_versions.get(name, 0) + 1
        self._apply(effect.changes, self._strategy.rx_origin(frame))

    def _apply(self, changes: Fields, origin: StateOrigin) -> None:
        if not changes:
            return
        previous = self._snapshot
        values = dict(previous.values)
        if origin is not StateOrigin.UNKNOWN:
            values.update(changes)
        origins = dict(previous.origins)
        origins.update(dict.fromkeys(changes, origin))
        self._publish(
            DeviceSnapshot(
                MappingProxyType(values), MappingProxyType(origins), previous.transport
            )
        )

    def _publish(self, snapshot: DeviceSnapshot) -> None:
        if snapshot == self._snapshot:
            return
        self._snapshot = snapshot
        for token, listener in tuple(self._listeners.items()):
            if self._snapshot is not snapshot:
                break
            if token in self._listeners:
                try:
                    listener(snapshot)
                except Exception:
                    _LOGGER.exception("Error in RF Hub state listener")


class RFHubRuntime:
    """Own active devices, counter allocations and shared radio arbitration."""

    def __init__(
        self,
        catalog: Catalog,
        transport: RadioTransport,
        *,
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rx_windows: Mapping[DefinitionRef, float] | None = None,
    ) -> None:
        self._catalog = catalog
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._rx_windows = dict(rx_windows or {})
        if any(
            not isfinite(window) or window <= 0 for window in self._rx_windows.values()
        ):
            raise ValueError("RX windows must be finite and positive")
        self._devices: dict[str, DeviceRuntime] = {}
        self._instance_locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._counters = CounterState()
        self._group_policies: dict[str, CounterPolicy | None] = {}
        self._transmitters: dict[str, _Transmitter] = {}
        self._repeats: _FrameHistory[RepeatKey] = _FrameHistory()
        self._echoes: _FrameHistory[EchoKey] = _FrameHistory()
        self._pending_echoes: set[EchoKey] = set()
        self._captures: WeakValueDictionary[int, RxSignal] = WeakValueDictionary()
        self._rx_queue: deque[QueuedCapture] = deque()

    async def async_send_test(
        self,
        instance: Instance,
        action: Action,
        *,
        counters: CounterState | None = None,
    ) -> None:
        """Send a test action using shared TX timing and flow-owned counters."""
        strategy = self._catalog.strategy(instance.profile)
        strategy.validate_instance(instance)
        if instance.tx_id is None:
            raise TransportError(TransportFailureKind.UNAVAILABLE, "No transmitter")
        strategy.tx_effect(action)

        tx = RadioTarget(instance.tx_id, strategy.frequency_hz, strategy.modulation)
        binding = self._transport.async_bind(tx=tx)
        try:
            async with self._reserve_transmitter(
                lambda: _available_tx(binding)
            ) as transmitter:
                signal = _prepare_tx(
                    strategy, instance, action, counters or CounterState()
                )
                await self._send(binding, signal, transmitter)
        finally:
            binding.async_close()

    def register(self, instance: Instance) -> DeviceRuntime:
        """Validate, bind and return a new active device handle."""
        strategy = self._catalog.strategy(instance.profile)
        strategy.validate_instance(instance)
        group = instance.counter_group
        self._validate_registration(instance, strategy.counter_policy)

        tx = (
            RadioTarget(instance.tx_id, strategy.frequency_hz, strategy.modulation)
            if instance.tx_id is not None
            else None
        )
        rx = (
            RadioTarget(instance.rx_id, strategy.frequency_hz, strategy.modulation)
            if instance.rx_id is not None
            else None
        )
        device = DeviceRuntime(self, instance, strategy)
        device._binding = self._transport.async_bind(
            tx=tx,
            rx=rx,
            on_signal=device._receive if rx is not None else None,
            on_status=device._update_status,
        )
        try:
            # Binding can notify existing listeners synchronously. They may register
            # another device before this binding is ready to be published.
            self._validate_registration(instance, strategy.counter_policy)
            self._validate_rx_binding(device)
        except ContractError:
            device._binding.async_close()
            raise
        self._devices[instance.id] = device
        if group is not None:
            self._group_policies[group] = strategy.counter_policy
        device._update_status(device._binding.status)
        return device

    def _validate_registration(
        self, instance: Instance, policy: CounterPolicy | None
    ) -> None:
        if instance.id in self._devices:
            raise ContractError("id", f"duplicate active instance {instance.id!r}")
        group = instance.counter_group
        if group is not None and self._group_policies.get(group, policy) != policy:
            raise ContractError(
                "counter_group", f"incompatible counter policy for {group!r}"
            )

    def _validate_rx_binding(self, device: DeviceRuntime) -> None:
        instance = device._instance
        if instance.rx_id is None:
            return
        receiver = device._binding.status.rx_id or instance.rx_id
        strategy = device._strategy
        for other in self._devices.values():
            bound = other._instance
            other_receiver = other._binding.status.rx_id or bound.rx_id
            if receiver != other_receiver:
                continue
            other_strategy = other._strategy
            if isinstance(strategy, SignalStrategy) and isinstance(
                other_strategy, SignalStrategy
            ):
                for name, signal in strategy.rx_signals.items():
                    for other_name, other_signal in other_strategy.rx_signals.items():
                        if signal.overlaps(other_signal):
                            raise ContractError(
                                "rx_id",
                                f"RX action {name!r} overlaps action {other_name!r} of instance {bound.id!r}",
                            )
                continue
            if (
                not isinstance(strategy, StructuredStrategy)
                or not isinstance(other_strategy, StructuredStrategy)
                or strategy.rx_ref != other_strategy.rx_ref
            ):
                continue
            common = instance.identity.keys() & bound.identity.keys()
            if all(instance.identity[name] == bound.identity[name] for name in common):
                raise ContractError(
                    "rx_id", f"RX identity overlaps instance {bound.id!r}"
                )

    def _rx_window(self, protocol: DefinitionRef) -> float:
        return self._rx_windows.get(protocol, _DEFAULT_RX_WINDOW)

    @asynccontextmanager
    async def _reserve_transmitter(
        self, available_tx: Callable[[], str]
    ) -> AsyncIterator[_Transmitter]:
        while True:
            transmitter_id = available_tx()
            transmitter = self._transmitter(transmitter_id)
            transmitter.users += 1
            try:
                async with transmitter.lock:
                    if transmitter_id != available_tx():
                        continue
                    while (delay := transmitter.next_send - self._clock()) > 0:
                        await self._sleep(delay)
                        if transmitter_id != available_tx():
                            break
                    else:
                        yield transmitter
                        return
            finally:
                transmitter.users -= 1

    async def _send(
        self, binding: TransportBinding, signal: TxSignal, transmitter: _Transmitter
    ) -> None:
        duration = sum(abs(pulse) for pulse in signal.timings_us) * signal.total_frames
        transmitter.next_send = self._clock() + duration / 1_000_000
        await binding.async_send(signal)

    def _transmitter(self, transmitter_id: str) -> _Transmitter:
        now = self._clock()
        for name, transmitter in tuple(self._transmitters.items()):
            if not transmitter.users and transmitter.next_send <= now:
                del self._transmitters[name]
        return self._transmitters.setdefault(transmitter_id, _Transmitter())

    def _receive(self, signal: RxSignal) -> None:
        # Register the capture before calling listeners, which may replace a binding
        # while the transport is still fanning out this same object.
        identity = id(signal)
        if identity in self._captures:
            return
        if len(self._captures) >= _HISTORY_LIMIT:
            self._captures.pop(next(iter(self._captures)), None)
        self._captures[identity] = signal

        candidates = tuple(
            device
            for device in self._devices.values()
            if self._is_receiving(device, signal.receiver_id)
        )
        queue = self._rx_queue
        queue.append((signal, self._clock(), candidates))
        if len(queue) > 1:
            return
        try:
            while queue:
                self._route(*queue[0])
                queue.popleft()
        finally:
            queue.clear()

    def _route(
        self, signal: RxSignal, now: float, candidates: tuple[DeviceRuntime, ...]
    ) -> None:
        protocols: dict[DefinitionRef, list[DeviceRuntime]] = {}
        registered: list[tuple[DeviceRuntime, DecodedFrame]] = []
        for device in candidates:
            strategy = device._strategy
            if signal.frequency_hz not in (None, strategy.frequency_hz):
                continue
            if signal.modulation not in (None, strategy.modulation):
                continue
            if isinstance(strategy, StructuredStrategy):
                protocols.setdefault(strategy.rx_ref, []).append(device)
                continue
            registered.extend((device, frame) for frame in strategy.decode(signal))
            if len(registered) > 1:
                return

        routed: list[tuple[DeviceRuntime, DecodedFrame]] = []
        matched_protocol = None
        for ref, devices in protocols.items():
            for frame in devices[0]._strategy.decode(signal):
                matches = [
                    device
                    for device in devices
                    if isinstance(device._strategy, StructuredStrategy)
                    and device._strategy.matches(
                        device._instance, frame, receiver_id=signal.receiver_id
                    )
                ]
                if not matches:
                    continue
                if registered:
                    return
                if matched_protocol is not None and matched_protocol != ref:
                    return
                matched_protocol = ref
                if len(matches) == 1:
                    routed.append((matches[0], frame))

        for device, frame in registered or routed:
            if not self._is_receiving(device, signal.receiver_id):
                continue
            fingerprint = _frame_key(frame, device._strategy)
            echo = (device._instance.id, fingerprint)
            if echo in self._pending_echoes or self._echoes.contains(echo, now):
                continue
            key = (device._token, fingerprint)
            repeated = self._repeats.contains(key, now)
            self._repeats.remember(key, now, now + self._rx_window(frame.protocol))
            if not repeated:
                device._observe(frame)

    @staticmethod
    def _is_receiving(device: DeviceRuntime, receiver: str) -> bool:
        status = device._binding.status
        return (
            not device._closed
            and status.rx is RadioStatus.AVAILABLE
            and status.rx_id == receiver
        )
