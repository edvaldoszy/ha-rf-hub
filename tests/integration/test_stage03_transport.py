"""Exercise the RF Hub adapter against the official Core radio_frequency API."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

import probatio
from homeassistant import auth, config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import radio_frequency as rf
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.runner import create_event_loop
from homeassistant.setup import async_setup_component

from custom_components.rf_hub.contracts import (
    Action,
    Instance,
    RadioDirection,
    RadioStatus,
    RadioTarget,
    StateOrigin,
    TransportError,
    TransportFailureKind,
    TxSignal,
)
from custom_components.rf_hub.profile import (
    Catalog,
    builtin_catalog,
    load_signal_profile,
)
from custom_components.rf_hub.registered_signals import load_signal
from custom_components.rf_hub.runtime import RFHubRuntime
from custom_components.rf_hub.transport import (
    HomeAssistantTransport,
    async_get_transport,
)

MIN_HZ = 433_000_000
MAX_HZ = 434_000_000
FREQUENCY_HZ = 433_920_000
PULSES = (220, -760, 700, -8500)


class BenchTransmitter(rf.RadioFrequencyTransmitterEntity):
    def __init__(self, name, *, registered=True):
        self._attr_name = name
        self._attr_unique_id = name if registered else None
        self.send = AsyncMock()
        self.contexts = []

    @property
    def supported_frequency_ranges(self):
        return [(MIN_HZ, MAX_HZ)]

    async def async_send_command(self, command):
        self.contexts.append(self._context)
        await self.send(command)


class BenchReceiver(rf.RadioFrequencyReceiverEntity):
    def __init__(self, name):
        self._attr_name = name
        self._attr_unique_id = name
        self.subscription_attempts = 0
        self.unsubscribes = 0
        self.fail_subscription = False
        self.subscribers = []

    @property
    def supported_frequency_ranges(self):
        return [(MIN_HZ, MAX_HZ)]

    def async_subscribe_received_signal(self, signal_callback):
        self.subscription_attempts += 1
        if self.fail_subscription:
            raise HomeAssistantError("simulated subscription failure")
        self.subscribers.append(signal_callback)
        unsubscribe = super().async_subscribe_received_signal(signal_callback)

        def remove():
            self.unsubscribes += 1
            unsubscribe()

        return remove

    def receive(self, frequency=None, *, timings=PULSES):
        self._handle_received_signal(
            rf.RadioFrequencyReceivedSignal(list(timings), frequency)
        )


class ManualScheduler:
    def __init__(self):
        self.pending = []

    def __call__(self, retry):
        self.pending.append(retry)

        def cancel():
            self.pending.remove(retry)

        return cancel

    def run_next(self):
        self.pending.pop(0)()


@pytest.fixture
def exercise(tmp_path):
    async def run(scenario):
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        loader.async_setup(hass)
        assert await async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        try:
            await scenario(hass)
        finally:
            await hass.async_block_till_done()
            await hass.async_stop(force=True)

    def execute(scenario):
        with asyncio.Runner(loop_factory=create_event_loop) as runner:
            runner.run(asyncio.wait_for(run(scenario), timeout=10))

    return execute


async def add_radios(hass, *entities):
    assert await async_setup_component(hass, "radio_frequency", {})
    await hass.data[rf.DATA_COMPONENT].async_add_entities(list(entities))
    await hass.async_block_till_done()


def reference(hass, entity):
    entry = er.async_get(hass).async_get(entity.entity_id)
    return entry.id if entry is not None else entity.entity_id


def target(reference, frequency=FREQUENCY_HZ, modulation="OOK"):
    return RadioTarget(reference, frequency, modulation)


async def set_available(hass, entity, available):
    entity._attr_available = available
    entity.async_write_ha_state()
    await hass.async_block_till_done()


def test_core_discovery_and_ook_command(exercise):
    async def scenario(hass):
        adapter = async_get_transport(hass)
        assert adapter is async_get_transport(hass)
        assert adapter.async_discover(RadioDirection.TX, FREQUENCY_HZ, "OOK") == ()
        tx = BenchTransmitter("Bench TX", registered=False)
        await add_radios(hass, tx)

        for frequency in (MIN_HZ, MAX_HZ):
            (candidate,) = adapter.async_discover(RadioDirection.TX, frequency, "OOK")
            assert candidate.reference == candidate.entity_id == tx.entity_id
            assert candidate.available
        for frequency in (MIN_HZ - 1, MAX_HZ + 1):
            assert adapter.async_discover(RadioDirection.TX, frequency, "OOK") == ()
        assert adapter.async_discover(RadioDirection.TX, FREQUENCY_HZ, "FSK") == ()
        assert adapter.async_discover(RadioDirection.RX, FREQUENCY_HZ, "OOK") == ()

        await set_available(hass, tx, False)
        (candidate,) = adapter.async_discover(RadioDirection.TX, FREQUENCY_HZ, "OOK")
        assert not candidate.available
        assert (
            adapter.async_validate(RadioDirection.TX, target(tx.entity_id)) == candidate
        )
        assert adapter.async_validate(RadioDirection.RX, target(tx.entity_id)) is None
        binding = adapter.async_bind(tx=target(candidate.reference))
        assert binding.status.tx is RadioStatus.UNAVAILABLE
        assert binding.status.rx is RadioStatus.DISABLED
        tx.send.assert_not_called()

        await set_available(hass, tx, True)
        assert binding.status.tx is RadioStatus.AVAILABLE
        for frames in (1, 10):
            context = Context()
            await binding.async_send(
                TxSignal("OOK", FREQUENCY_HZ, PULSES, frames), context=context
            )
            (command,) = tx.send.await_args.args
            assert command.modulation is rf.ModulationType.OOK
            assert command.frequency == FREQUENCY_HZ
            assert command.timings == list(PULSES)
            assert command.repeat_count == frames - 1
            assert tx.contexts[-1] is context
        assert tx.send.await_count == 2
        binding.async_close()

    exercise(scenario)


@pytest.mark.parametrize(
    ("strategy", "timings", "frames"),
    [
        ("raw", (203, -710, 301, -1650), 3),
        ("fixed", (170, -670, 170, -670, 760, -190, 170, -670), 2),
    ],
)
def test_registered_signals_through_core_adapter(exercise, strategy, timings, frames):
    path = Path(__file__).parents[1] / "fixtures" / f"stage07_synthetic_{strategy}.yaml"
    signal = load_signal(path.read_bytes(), source=str(path))

    async def scenario(hass):
        tx = BenchTransmitter("Synthetic TX")
        rx = BenchReceiver("Synthetic RX")
        await add_radios(hass, tx, rx)
        builtin = builtin_catalog()
        catalog = Catalog(builtin.protocols, builtin.profiles)
        catalog.signals.register(signal)
        action = {
            "signal": {"id": signal.ref.id, "revision": 1},
            "effect": {"on": True},
        }
        profile = load_signal_profile(
            {
                "schema_version": 1,
                "id": f"synthetic.{strategy}-profile",
                "revision": 1,
                "strategy": strategy,
                "capabilities": ["tx", "rx"],
                "actions": {"on": {"tx": action, "rx": action}},
            },
            catalog.signals,
        )
        catalog.profiles.register(profile)
        runtime = RFHubRuntime(catalog, async_get_transport(hass))
        device = runtime.register(
            Instance("synthetic", profile.ref, {}, tx.entity_id, rx.entity_id)
        )
        assert device.snapshot.rf_sync is RadioStatus.AVAILABLE
        tx.send.assert_not_called()
        rx.receive(timings=timings)
        assert device.snapshot.values == {"on": True}
        assert device.snapshot.origin("on") is StateOrigin.RX_OBSERVED
        tx.send.assert_not_called()

        await device.async_send(Action("on"))
        tx.send.assert_awaited_once()
        (command,) = tx.send.await_args.args
        assert command.modulation is rf.ModulationType.OOK
        assert command.timings == list(timings)
        assert command.frequency == FREQUENCY_HZ
        assert command.repeat_count == frames - 1
        device.close()

    exercise(scenario)


def test_partial_setup_failure_retries_and_independent_directions(exercise):
    async def scenario(hass):
        tx, rx = BenchTransmitter("Bench TX"), BenchReceiver("Bench RX")
        await add_radios(hass, tx, rx)
        scheduler = ManualScheduler()
        adapter = HomeAssistantTransport(hass, schedule_retry=scheduler)
        receiver_id = reference(hass, rx)
        for frequency in (MIN_HZ, FREQUENCY_HZ, MAX_HZ):
            (candidate,) = adapter.async_discover(RadioDirection.RX, frequency, "OOK")
            assert candidate.reference == receiver_id
            assert candidate.entity_id == rx.entity_id
        for frequency in (MIN_HZ - 1, MAX_HZ + 1):
            assert adapter.async_discover(RadioDirection.RX, frequency, "OOK") == ()
        assert adapter.async_discover(RadioDirection.RX, FREQUENCY_HZ, "FSK") == ()
        received = []
        statuses = []
        rx.fail_subscription = True
        first = adapter.async_bind(
            tx=target(reference(hass, tx)),
            rx=target(receiver_id),
            on_signal=received.append,
            on_status=statuses.append,
        )
        second = adapter.async_bind(rx=target(rx.entity_id))
        assert first.status.tx is RadioStatus.AVAILABLE
        assert first.status.rx is second.status.rx is RadioStatus.UNAVAILABLE
        assert (rx.subscription_attempts, len(scheduler.pending)) == (1, 1)
        tx.send.assert_not_called()

        await first.async_send(TxSignal("OOK", FREQUENCY_HZ, PULSES, 1))
        tx.send.assert_awaited_once()
        await hass.async_block_till_done()
        await set_available(hass, tx, False)
        with pytest.raises(TransportError) as error:
            await first.async_send(TxSignal("OOK", FREQUENCY_HZ, PULSES, 1))
        assert error.value.kind is TransportFailureKind.UNAVAILABLE

        rx.fail_subscription = False
        scheduler.run_next()
        assert first.status.tx is RadioStatus.UNAVAILABLE
        assert first.status.rx is second.status.rx is RadioStatus.AVAILABLE
        assert statuses[-1] == first.status
        assert len(scheduler.pending) == 0
        assert rx.subscription_attempts == 2
        rx.receive()
        rx.receive(FREQUENCY_HZ)
        assert [event.frequency_hz for event in received] == [None, FREQUENCY_HZ]
        assert all(event.receiver_id == receiver_id for event in received)
        assert all(event.timings_us == PULSES for event in received)
        assert all(
            event.modulation == "OOK" and not event.metadata for event in received
        )
        tx.send.assert_awaited_once()

        first.async_close()
        assert rx.unsubscribes == 0
        second.async_close()
        second.async_close()
        assert rx.unsubscribes == 1

    exercise(scenario)


@pytest.mark.parametrize(
    "failure",
    [
        HomeAssistantError("send failed"),
        TimeoutError(),
        probatio.Invalid("send failed"),
    ],
)
def test_dispatch_error_is_uncertain_and_is_never_retried(exercise, failure):
    async def scenario(hass):
        tx, rx = BenchTransmitter("Bench TX"), BenchReceiver("Bench RX")
        await add_radios(hass, tx, rx)
        received = []
        binding = async_get_transport(hass).async_bind(
            tx=target(tx.entity_id), rx=target(rx.entity_id), on_signal=received.append
        )
        with pytest.raises(TransportError) as error:
            await binding.async_send(TxSignal("OOK", MAX_HZ + 1, PULSES, 1))
        assert error.value.kind is TransportFailureKind.FAILED
        tx.send.assert_not_called()

        tx.send.side_effect = failure
        with pytest.raises(TransportError) as error:
            await binding.async_send(TxSignal("OOK", FREQUENCY_HZ, PULSES, 1))
        assert error.value.kind is TransportFailureKind.UNCERTAIN
        assert error.value.__cause__ is failure
        tx.send.assert_awaited_once()
        rx.receive()
        assert len(received) == 1

        tx.send.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await binding.async_send(TxSignal("OOK", FREQUENCY_HZ, PULSES, 1))
        assert tx.send.await_count == 2
        binding.async_close()

    exercise(scenario)


def test_reconfigure_rename_and_reconnect_release_old_subscriptions(exercise):
    async def scenario(hass):
        tx, next_tx = BenchTransmitter("Bench TX"), BenchTransmitter("Next TX")
        rx, next_rx = BenchReceiver("Bench RX"), BenchReceiver("Next RX")
        await add_radios(hass, tx, next_tx, rx, next_rx)
        adapter = async_get_transport(hass)
        listeners = hass.bus.async_listeners()
        first_received, second_received, statuses = [], [], []
        rx_id, next_rx_id = reference(hass, rx), reference(hass, next_rx)
        first = adapter.async_bind(
            tx=target(tx.entity_id),
            rx=target(rx_id),
            on_signal=first_received.append,
            on_status=statuses.append,
        )
        second = adapter.async_bind(
            rx=target(rx.entity_id), on_signal=second_received.append
        )
        active_listeners = hass.bus.async_listeners()
        for event_type in (EVENT_STATE_CHANGED, er.EVENT_ENTITY_REGISTRY_UPDATED):
            assert active_listeners[event_type] == listeners.get(event_type, 0) + 1
        assert rx.subscription_attempts == 1
        original_callback = rx.subscribers[0]
        rx.receive()
        assert len(first_received) == len(second_received) == 1

        first.async_reconfigure(
            tx=target(reference(hass, next_tx)), rx=target(next_rx_id)
        )
        assert first.status.tx_id == reference(hass, next_tx)
        assert first.status.rx_id == next_rx_id
        assert rx.unsubscribes == 0
        assert next_rx.subscription_attempts == 1
        rx.receive()
        next_rx.receive()
        assert [event.receiver_id for event in first_received] == [rx_id, next_rx_id]
        assert len(second_received) == 2

        second.async_close()
        assert rx.unsubscribes == 1
        original_callback(rf.RadioFrequencyReceivedSignal(list(PULSES)))
        assert len(second_received) == 2

        await set_available(hass, next_rx, False)
        assert first.status.rx is RadioStatus.UNAVAILABLE
        assert first.status.tx is RadioStatus.AVAILABLE
        assert next_rx.unsubscribes == 1
        disconnected_callback = next_rx.subscribers[0]
        await set_available(hass, next_tx, False)
        await set_available(hass, next_rx, True)
        assert first.status.rx is RadioStatus.AVAILABLE
        assert first.status.tx is RadioStatus.UNAVAILABLE
        assert next_rx.subscription_attempts == 2
        previous = len(first_received)
        disconnected_callback(rf.RadioFrequencyReceivedSignal(list(PULSES)))
        assert len(first_received) == previous

        old_name = next_rx.entity_id
        renamed = "radio_frequency.renamed_rx"
        er.async_get(hass).async_update_entity(old_name, new_entity_id=renamed)
        await hass.async_block_till_done()
        assert next_rx.entity_id == renamed
        assert first.status.rx_id == next_rx_id
        assert first.status.rx is RadioStatus.AVAILABLE
        next_rx.receive()
        assert first_received[-1].receiver_id == next_rx_id
        await set_available(hass, next_tx, True)
        assert first.status.tx is RadioStatus.AVAILABLE

        late_callback = next_rx.subscribers[-1]
        first.async_close()
        count = len(statuses)
        event_count = len(first_received)
        late_callback(rf.RadioFrequencyReceivedSignal(list(PULSES)))
        await set_available(hass, next_tx, False)
        await set_available(hass, next_rx, False)
        await set_available(hass, next_rx, True)
        assert len(statuses) == count
        assert len(first_received) == event_count
        assert next_rx.unsubscribes == next_rx.subscription_attempts
        final_listeners = hass.bus.async_listeners()
        for event_type in (EVENT_STATE_CHANGED, er.EVENT_ENTITY_REGISTRY_UPDATED):
            assert final_listeners.get(event_type, 0) == listeners.get(event_type, 0)
        tx.send.assert_not_called()
        next_tx.send.assert_not_called()

    exercise(scenario)


def test_last_unload_cancels_failed_subscription_retry(exercise):
    async def scenario(hass):
        rx = BenchReceiver("Bench RX")
        await add_radios(hass, rx)
        rx.fail_subscription = True
        scheduler = ManualScheduler()
        adapter = HomeAssistantTransport(hass, schedule_retry=scheduler)
        binding = adapter.async_bind(rx=target(rx.entity_id))
        (retry,) = scheduler.pending
        binding.async_close()
        assert not scheduler.pending
        rx.fail_subscription = False
        retry()
        await set_available(hass, rx, False)
        await set_available(hass, rx, True)
        assert rx.subscription_attempts == 1
        assert not rx.subscribers

    exercise(scenario)


def test_binding_recovers_when_radio_entity_is_replaced(exercise):
    async def scenario(hass):
        adapter = async_get_transport(hass)
        received = []
        entity_id = "radio_frequency.bench_rx"
        binding = adapter.async_bind(rx=target(entity_id), on_signal=received.append)
        assert binding.status.rx is RadioStatus.UNAVAILABLE
        rx = BenchReceiver("Bench RX")
        await add_radios(hass, rx)
        assert rx.entity_id == entity_id
        assert binding.status.rx is RadioStatus.AVAILABLE
        receiver_id = reference(hass, rx)
        assert binding.status.rx_id == receiver_id

        component = hass.data[rf.DATA_COMPONENT]
        await component.async_remove_entity(entity_id)
        await hass.async_block_till_done()
        assert binding.status.rx is RadioStatus.UNAVAILABLE
        assert rx.unsubscribes == 1

        new_rx = BenchReceiver("Bench RX")
        await component.async_add_entities([new_rx])
        await hass.async_block_till_done()
        assert binding.status.rx is RadioStatus.AVAILABLE
        assert binding.status.rx_id == receiver_id
        assert new_rx.subscription_attempts == 1
        new_rx.receive()
        assert len(received) == 1
        assert received[0].receiver_id == receiver_id
        binding.async_close()

    exercise(scenario)
