"""Adapter for Home Assistant's official radio_frequency integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import probatio
from homeassistant.components import radio_frequency as rf
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import (
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from rf_protocols.commands.ook import OOKCommand

from .contracts import (
    RadioDirection,
    RadioStatus,
    RadioTarget,
    RxSignal,
    TransportError,
    TransportFailureKind,
    TransportStatus,
    TxSignal,
)

_LOGGER = logging.getLogger(__name__)
_DATA_KEY = "rf_hub_transport"
_RX_RETRY_SECONDS = 5

type _Cancel = Callable[[], None]
type _ScheduleRetry = Callable[[Callable[[], None]], _Cancel]


@dataclass(frozen=True, slots=True)
class RadioCandidate:
    """A compatible radio and its current Home Assistant availability."""

    reference: str
    entity_id: str
    available: bool


@dataclass(slots=True)
class _Receiver:
    radio: RadioCandidate
    bindings: set[HomeAssistantBinding] = field(default_factory=set)
    unsubscribe: _Cancel | None = None
    cancel_retry: _Cancel | None = None


class HomeAssistantBinding:
    """One runtime consumer's TX/RX targets and current status."""

    def __init__(
        self,
        transport: HomeAssistantTransport,
        tx: RadioTarget | None,
        rx: RadioTarget | None,
        on_signal: Callable[[RxSignal], None] | None,
    ) -> None:
        self._transport = transport
        self._tx = tx
        self._rx = rx
        self._on_signal = on_signal
        self._on_status: Callable[[TransportStatus], None] | None = None
        self._status = TransportStatus()
        self._closed = False

    @property
    def status(self) -> TransportStatus:
        return self._status

    async def async_send(
        self, signal: TxSignal, *, context: Context | None = None
    ) -> None:
        """Send a waveform once, optionally propagating Home Assistant context."""
        if self._closed or self._tx is None:
            raise TransportError(
                TransportFailureKind.UNAVAILABLE, "No active transmitter"
            )
        await self._transport._async_send(self._tx, signal, context)

    @callback
    def async_reconfigure(
        self, *, tx: RadioTarget | None = None, rx: RadioTarget | None = None
    ) -> None:
        """Replace both targets. An omitted target disables its direction."""
        if self._closed:
            raise TransportError(
                TransportFailureKind.UNAVAILABLE, "Radio binding is closed"
            )
        self._tx = tx
        self._rx = rx
        self._transport._async_refresh()

    @callback
    def async_close(self) -> None:
        """Release this consumer, including its callbacks."""
        if self._closed:
            return
        self._closed = True
        self._on_signal = None
        self._on_status = None
        self._status = TransportStatus()
        self._transport._bindings.remove(self)
        self._transport._async_refresh()


class HomeAssistantTransport:
    """Discover radios and share subscriptions among runtime consumers."""

    def __init__(
        self, hass: HomeAssistant, *, schedule_retry: _ScheduleRetry | None = None
    ) -> None:
        self._hass = hass
        self._schedule_retry = schedule_retry or self._async_schedule_retry
        self._bindings: set[HomeAssistantBinding] = set()
        self._receivers: dict[str, _Receiver] = {}
        self._state_listeners: dict[str, _Cancel] = {}
        self._remove_registry_listener: _Cancel | None = None

    @callback
    def async_discover(
        self, direction: RadioDirection, frequency_hz: int, modulation: str
    ) -> tuple[RadioCandidate, ...]:
        """List compatible radios, including temporarily unavailable ones."""
        try:
            modulation_type = rf.ModulationType(modulation)
        except ValueError:
            return ()
        discover = (
            rf.async_get_transmitters
            if direction is RadioDirection.TX
            else rf.async_get_receivers
        )
        try:
            entity_ids = discover(self._hass, frequency_hz, modulation_type)
        except HomeAssistantError:
            return ()
        registry = er.async_get(self._hass)
        candidates = []
        for entity_id in sorted(entity_ids):
            entry = registry.async_get(entity_id)
            candidates.append(
                RadioCandidate(
                    entry.id if entry else entity_id,
                    entity_id,
                    self._async_is_available(entity_id),
                )
            )
        return tuple(candidates)

    @callback
    def async_validate(
        self, direction: RadioDirection, target: RadioTarget
    ) -> RadioCandidate | None:
        """Resolve a compatible selection, including an offline selection."""
        entity_id = er.async_resolve_entity_id(
            er.async_get(self._hass), target.reference
        )
        return next(
            (
                candidate
                for candidate in self.async_discover(
                    direction, target.frequency_hz, target.modulation
                )
                if candidate.entity_id == entity_id
            ),
            None,
        )

    @callback
    def async_bind(
        self,
        *,
        tx: RadioTarget | None = None,
        rx: RadioTarget | None = None,
        on_signal: Callable[[RxSignal], None] | None = None,
        on_status: Callable[[TransportStatus], None] | None = None,
    ) -> HomeAssistantBinding:
        """Bind a consumer. Read its initial status after binding."""
        binding = HomeAssistantBinding(self, tx, rx, on_signal)
        self._bindings.add(binding)
        self._async_refresh()
        binding._on_status = on_status
        return binding

    @callback
    def _async_is_available(self, entity_id: str) -> bool:
        state = self._hass.states.get(entity_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    async def _async_send(
        self, target: RadioTarget, signal: TxSignal, context: Context | None
    ) -> None:
        entity_id = er.async_resolve_entity_id(
            er.async_get(self._hass), target.reference
        )
        if entity_id is None or not self._async_is_available(entity_id):
            raise TransportError(
                TransportFailureKind.UNAVAILABLE, "Transmitter is offline"
            )
        if self.async_validate(RadioDirection.TX, target) is None or not any(
            radio.entity_id == entity_id
            for radio in self.async_discover(
                RadioDirection.TX, signal.frequency_hz, signal.modulation
            )
        ):
            raise TransportError(
                TransportFailureKind.FAILED,
                "Transmitter does not support the requested signal",
            )
        try:
            command = OOKCommand(
                frequency=signal.frequency_hz,
                timings=list(signal.timings_us),
                repeat_count=signal.total_frames - 1,
            )
        except (ValueError, probatio.Invalid) as err:
            raise TransportError(TransportFailureKind.FAILED, str(err)) from err
        try:
            await rf.async_send_command(self._hass, entity_id, command, context=context)
        except HomeAssistantError as err:
            kind = TransportFailureKind.UNCERTAIN
            if err.translation_domain == rf.DOMAIN:
                if err.translation_key in {"component_not_loaded", "entity_not_found"}:
                    kind = TransportFailureKind.UNAVAILABLE
                elif err.translation_key in {
                    "unsupported_frequency",
                    "unsupported_modulation",
                }:
                    kind = TransportFailureKind.FAILED
            raise TransportError(kind, str(err)) from err
        except Exception as err:
            raise TransportError(TransportFailureKind.UNCERTAIN, str(err)) from err

    @callback
    def _async_refresh(self) -> None:
        registry = er.async_get(self._hass)
        watched: set[str] = set()
        selections = {}
        receivers: dict[str, _Receiver] = {}
        for binding in self._bindings:
            for target in (binding._tx, binding._rx):
                if target and (
                    entity_id := er.async_resolve_entity_id(registry, target.reference)
                ):
                    watched.add(entity_id)

            tx = (
                self.async_validate(RadioDirection.TX, binding._tx)
                if binding._tx
                else None
            )
            rx = (
                self.async_validate(RadioDirection.RX, binding._rx)
                if binding._rx
                else None
            )
            selections[binding] = (tx, rx)
            if rx and rx.available:
                if rx.reference not in receivers:
                    previous = self._receivers.get(rx.reference)
                    if previous and previous.radio == rx:
                        previous.bindings.clear()
                        receivers[rx.reference] = previous
                    else:
                        receivers[rx.reference] = _Receiver(rx)
                receivers[rx.reference].bindings.add(binding)

        self._async_watch(watched, any(b._tx or b._rx for b in self._bindings))
        for reference, receiver in self._receivers.items():
            if receivers.get(reference) is not receiver:
                self._async_remove_receiver(receiver)
        self._receivers = receivers
        for receiver in receivers.values():
            if receiver.unsubscribe is None and receiver.cancel_retry is None:
                self._async_subscribe(receiver)

        changes = []
        for binding, (tx, rx) in selections.items():
            rx_subscription = receivers.get(rx.reference) if rx else None
            status = TransportStatus(
                tx=_radio_status(binding._tx, bool(tx and tx.available)),
                rx=_radio_status(
                    binding._rx, bool(rx_subscription and rx_subscription.unsubscribe)
                ),
                tx_id=tx.reference if tx else None,
                rx_id=rx.reference if rx else None,
            )
            if binding.status != status:
                binding._status = status
                changes.append((binding, status))
        for binding, status in changes:
            if binding._on_status and binding.status is status:
                try:
                    binding._on_status(status)
                except Exception:
                    _LOGGER.exception("Error in RF Hub availability callback")

    @callback
    def _async_watch(self, watched: set[str], has_targets: bool) -> None:
        for entity_id in self._state_listeners.keys() - watched:
            self._state_listeners.pop(entity_id)()
        for entity_id in watched - self._state_listeners.keys():
            self._state_listeners[entity_id] = async_track_state_change_event(
                self._hass, entity_id, self._async_state_changed
            )
        if has_targets and self._remove_registry_listener is None:
            self._remove_registry_listener = self._hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_registry_changed
            )
        elif not has_targets and self._remove_registry_listener is not None:
            self._remove_registry_listener()
            self._remove_registry_listener = None

    @callback
    def _async_state_changed(self, event: Event[EventStateChangedData]) -> None:
        old = event.data["old_state"]
        new = event.data["new_state"]
        if (
            old is None
            or new is None
            or (old.state == STATE_UNAVAILABLE) != (new.state == STATE_UNAVAILABLE)
        ):
            self._async_refresh()

    @callback
    def _async_registry_changed(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        old_entity_id = event.data.get("old_entity_id", entity_id)
        if entity_id.startswith("radio_frequency.") or old_entity_id.startswith(
            "radio_frequency."
        ):
            self._async_refresh()

    @callback
    def _async_subscribe(self, receiver: _Receiver) -> None:
        reference = receiver.radio.reference
        unsubscribe: _Cancel | None = None

        @callback
        def receive(event: rf.RadioFrequencyReceivedSignal) -> None:
            if unsubscribe is None or receiver.unsubscribe is not unsubscribe:
                return
            signal = RxSignal(
                reference, tuple(event.timings), event.frequency, event.modulation.value
            )
            for binding in tuple(receiver.bindings):
                if binding in receiver.bindings and binding._on_signal:
                    try:
                        binding._on_signal(signal)
                    except Exception:
                        _LOGGER.exception("Error in RF Hub signal callback")

        try:
            unsubscribe = rf.async_subscribe_receiver(
                self._hass, receiver.radio.entity_id, receive
            )
        except Exception:
            _LOGGER.debug(
                "Could not subscribe to RF receiver %s", reference, exc_info=True
            )

            @callback
            def retry() -> None:
                if self._receivers.get(reference) is receiver:
                    receiver.cancel_retry = None
                    self._async_refresh()

            receiver.cancel_retry = self._schedule_retry(retry)
        else:
            receiver.unsubscribe = unsubscribe

    @callback
    def _async_schedule_retry(self, retry: Callable[[], None]) -> _Cancel:
        return self._hass.loop.call_later(_RX_RETRY_SECONDS, retry).cancel

    @staticmethod
    @callback
    def _async_remove_receiver(receiver: _Receiver) -> None:
        receiver.bindings.clear()
        if receiver.unsubscribe is not None:
            unsubscribe = receiver.unsubscribe
            receiver.unsubscribe = None
            unsubscribe()
        if receiver.cancel_retry is not None:
            receiver.cancel_retry()
            receiver.cancel_retry = None


def _radio_status(target: RadioTarget | None, available: bool) -> RadioStatus:
    if target is None:
        return RadioStatus.DISABLED
    return RadioStatus.AVAILABLE if available else RadioStatus.UNAVAILABLE


@callback
def async_get_transport(hass: HomeAssistant) -> HomeAssistantTransport:
    """Return the shared RF Hub transport for this Home Assistant instance."""
    transport = hass.data.get(_DATA_KEY)
    if transport is None:
        transport = hass.data[_DATA_KEY] = HomeAssistantTransport(hass)
    return transport
