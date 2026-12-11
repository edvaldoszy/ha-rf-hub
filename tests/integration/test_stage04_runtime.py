"""Exercise the RF runtime through its transport and adapter boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

import pytest

from custom_components.rf_hub.contracts import (
    Action,
    ContractError,
    CounterState,
    DefinitionRef,
    Instance,
    RadioStatus,
    RadioTarget,
    RxSignal,
    TransportError,
    TransportFailureKind,
    TransportStatus,
    TxSignal,
)
from custom_components.rf_hub.profile import (
    Catalog,
    StructuredStrategy,
    builtin_catalog,
)
from custom_components.rf_hub.runtime import RFHubRuntime, StateOrigin
from custom_components.rf_hub.ventisol_rf32 import (
    CODEC,
    FREQUENCY,
    encode_frame,
    encode_timings,
)

PROFILE = DefinitionRef("ventisol.aires", 1)
BURST = 0.4008
RX_WINDOW = 0.350


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds


@dataclass
class Binding:
    radio: SimulatedRadio
    tx: RadioTarget | None
    rx: RadioTarget | None
    on_signal: Callable[[RxSignal], None] | None
    on_status: Callable[[TransportStatus], None] | None
    status: TransportStatus = field(init=False)

    def __post_init__(self) -> None:
        self.status = self.radio.status(self.tx, self.rx)

    async def async_send(self, signal: TxSignal) -> None:
        assert self.status.tx is RadioStatus.AVAILABLE
        assert self.status.tx_id is not None
        self.radio.sent.append((self.radio.clock(), self.status.tx_id, signal))
        if self.radio.on_send is not None:
            await self.radio.on_send(signal)

    def async_reconfigure(
        self, *, tx: RadioTarget | None = None, rx: RadioTarget | None = None
    ) -> None:
        self.tx = tx
        self.rx = rx
        self.radio.refresh()

    def async_close(self) -> None:
        self.radio.bindings.remove(self)
        self.status = TransportStatus()


@dataclass
class SimulatedRadio:
    clock: Clock
    aliases: dict[str, str | None] = field(default_factory=dict)
    offline: set[str] = field(default_factory=set)
    bindings: list[Binding] = field(default_factory=list)
    sent: list[tuple[float, str, TxSignal]] = field(default_factory=list)
    on_send: Callable[[TxSignal], Awaitable[None]] | None = None

    def _resolve(self, target: RadioTarget | None) -> tuple[RadioStatus, str | None]:
        if target is None:
            return RadioStatus.DISABLED, None
        reference = self.aliases.get(target.reference, target.reference)
        if reference is None or reference in self.offline:
            return RadioStatus.UNAVAILABLE, reference
        return RadioStatus.AVAILABLE, reference

    def status(self, tx: RadioTarget | None, rx: RadioTarget | None) -> TransportStatus:
        tx_status, tx_id = self._resolve(tx)
        rx_status, rx_id = self._resolve(rx)
        return TransportStatus(tx_status, rx_status, tx_id, rx_id)

    def async_bind(
        self,
        *,
        tx: RadioTarget | None = None,
        rx: RadioTarget | None = None,
        on_signal: Callable[[RxSignal], None] | None = None,
        on_status: Callable[[TransportStatus], None] | None = None,
    ) -> Binding:
        binding = Binding(self, tx, rx, on_signal, on_status)
        self.bindings.append(binding)
        return binding

    def refresh(self) -> None:
        changed = []
        for binding in self.bindings:
            status = self.status(binding.tx, binding.rx)
            if status != binding.status:
                binding.status = status
                changed.append((binding, status))
        for binding, status in changed:
            if binding.on_status:
                binding.on_status(status)

    def receive(self, event: RxSignal) -> None:
        for binding in tuple(self.bindings):
            if (
                binding.status.rx_id == event.receiver_id
                and binding.status.rx is RadioStatus.AVAILABLE
                and binding.on_signal
            ):
                binding.on_signal(event)

    def sent_fields(self) -> list[tuple[int, int, int]]:
        frames = []
        for _, _, signal in self.sent:
            (frame,) = CODEC.decode(RxSignal("test", signal.timings_us))
            frames.append(
                (
                    frame.fields["address"],
                    frame.fields["command"],
                    frame.fields["counter"],
                )
            )
        return frames


def setup_runtime(catalog=None, **kwargs):
    clock = Clock()
    radio = SimulatedRadio(clock)
    return (
        clock,
        radio,
        RFHubRuntime(
            catalog or builtin_catalog(),
            radio,
            clock=clock,
            sleep=clock.sleep,
            **kwargs,
        ),
    )


def fan(
    id: str,
    address: int,
    *,
    tx: str | None = "tx",
    rx: str | None = "rx",
    group: str | None = None,
    profile: DefinitionRef = PROFILE,
) -> Instance:
    return Instance(id, profile, {"address": address}, tx, rx, group)


def receive_word(
    radio: SimulatedRadio,
    address: int,
    command: int,
    counter: int = 0,
    *,
    receiver: str = "rx",
    frequency: int | None = None,
    modulation: str | None = None,
    corrupt: bool = False,
) -> None:
    word = encode_frame(address, command, counter)
    if corrupt:
        word ^= 1
    radio.receive(
        RxSignal(receiver, tuple(encode_timings(word)), frequency, modulation)
    )


def test_shared_receiver_routes_valid_frames_by_resolved_receiver_and_address():
    _, radio, runtime = setup_runtime()
    radio.aliases["receiver.entity"] = "rx"
    first = runtime.register(fan("first", 1, rx="receiver.entity"))
    second = runtime.register(fan("second", 2, tx=None))
    first_updates = []
    second_updates = []
    first.subscribe(first_updates.append)
    second.subscribe(second_updates.append)
    initial = first.snapshot

    assert initial.values == {}
    assert initial.origin("percentage") is StateOrigin.UNKNOWN
    assert initial.rf_sync is RadioStatus.AVAILABLE
    assert second.snapshot.transport.tx is RadioStatus.DISABLED
    receive_word(radio, 1, 16, receiver="different-receiver")
    receive_word(radio, 1, 16, frequency=FREQUENCY + 1)
    receive_word(radio, 1, 16, modulation="FSK")
    receive_word(radio, 1, 16, corrupt=True)
    receive_word(radio, 3, 16)
    assert first.snapshot == initial
    assert second.snapshot.values == {}
    assert first_updates == second_updates == []

    receive_word(radio, 1, 16)
    receive_word(radio, 2, 17, frequency=FREQUENCY, modulation="OOK")
    assert first.snapshot.values == {"percentage": 17, "last_speed": 1}
    assert first.snapshot.origins == {
        "percentage": "rx_observed",
        "last_speed": "rx_observed",
    }
    assert second.snapshot.values == {"current_direction": "reverse"}
    assert second.snapshot.origins == {"current_direction": "rx_observed"}
    assert initial.values == {}
    with pytest.raises(TypeError):
        first.snapshot.values["percentage"] = 100
    assert len(first_updates) == len(second_updates) == 1
    assert not radio.sent


def test_duplicate_identity_on_resolved_receiver_is_rejected_and_late_collision_drops_rx():
    _, radio, runtime = setup_runtime()
    radio.aliases.update({"rx.alias": "rx", "rx.later": None})
    first = runtime.register(fan("first", 1))
    with pytest.raises(ValueError):
        runtime.register(fan("duplicate", 1, rx="rx.alias"))
    assert len(radio.bindings) == 1
    later = runtime.register(fan("later", 1, rx="rx.later"))
    assert later.snapshot.rf_sync is RadioStatus.UNAVAILABLE

    receive_word(radio, 1, 16)
    assert first.snapshot.values["percentage"] == 17
    radio.aliases["rx.later"] = "rx"
    radio.refresh()
    receive_word(radio, 1, 18)
    assert first.snapshot.values["percentage"] == 17
    assert later.snapshot.values == {}
    later.close()
    receive_word(radio, 1, 18)
    assert first.snapshot.values["percentage"] == 33
    assert not radio.sent


def test_receive_concatenated_frames_and_ignore_empty_effects():
    _, radio, runtime = setup_runtime()
    first = runtime.register(fan("first", 1))
    second = runtime.register(fan("second", 2))
    timings = (
        encode_timings(encode_frame(1, 16, 0))
        + encode_timings(encode_frame(2, 18, 0))
        + encode_timings(encode_frame(1, 22, 1))
    )
    radio.receive(RxSignal("rx", timings))
    assert first.snapshot.values == {"percentage": 0, "last_speed": 1}
    assert second.snapshot.values == {"percentage": 33, "last_speed": 2}

    updates = []
    first.subscribe(updates.append)
    receive_word(radio, 1, 2)
    receive_word(radio, 1, 31)
    assert updates == []
    assert not radio.sent


def test_repeat_window_slides_and_accepts_exact_boundary():
    clock, radio, runtime = setup_runtime()
    device = runtime.register(fan("fan", 1))

    receive_word(radio, 1, 16)
    clock.now = 0.250
    receive_word(radio, 1, 18)
    receive_word(radio, 1, 16)
    assert device.snapshot.values["percentage"] == 33
    clock.now = 0.500
    receive_word(radio, 1, 16)
    assert device.snapshot.values["percentage"] == 33
    clock.now += RX_WINDOW
    receive_word(radio, 1, 16)
    assert device.snapshot.values["percentage"] == 17
    assert not radio.sent


def test_rx_disconnect_resets_repeat_history_and_preserves_evidence():
    _, radio, runtime = setup_runtime()
    device = runtime.register(fan("fan", 1))
    updates = []
    unsubscribe = device.subscribe(updates.append)
    receive_word(radio, 1, 16)
    receive_word(radio, 1, 18)
    radio.offline.add("rx")
    radio.refresh()
    assert device.snapshot.rf_sync is RadioStatus.UNAVAILABLE
    assert device.snapshot.transport.tx is RadioStatus.AVAILABLE
    assert device.snapshot.values["percentage"] == 33
    radio.offline.clear()
    radio.refresh()
    assert device.snapshot.rf_sync is RadioStatus.AVAILABLE
    assert device.snapshot.values["percentage"] == 33
    assert device.snapshot.origins["percentage"] == "rx_observed"
    receive_word(radio, 1, 16)
    assert device.snapshot.values["percentage"] == 17
    assert len(updates) == 5
    unsubscribe()
    receive_word(radio, 1, 17)
    assert len(updates) == 5
    assert not radio.sent


def test_tx_serializes_by_instance_and_resolved_transmitter_with_independent_radios():
    async def scenario():
        _, radio, runtime = setup_runtime()
        radio.aliases["tx.alias"] = "tx"
        first = runtime.register(fan("first", 1, rx=None))
        second = runtime.register(fan("second", 2, tx="tx.alias", rx=None))
        third = runtime.register(fan("third", 3, tx="other-tx", rx=None))
        unblock = asyncio.Event()
        started = asyncio.Event()

        async def send(_signal):
            if len(radio.sent) == 1:
                started.set()
                await unblock.wait()

        radio.on_send = send
        active = asyncio.create_task(first.async_send(Action("speed_1")))
        await asyncio.wait_for(started.wait(), timeout=2)
        same_instance = asyncio.create_task(first.async_send(Action("reverse")))
        shared_tx = asyncio.create_task(second.async_send(Action("speed_2")))
        await asyncio.wait_for(third.async_send(Action("speed_3")), timeout=2)
        assert [tx for _, tx, _ in radio.sent] == ["tx", "other-tx"]
        unblock.set()
        await asyncio.gather(active, same_instance, shared_tx)
        shared = [time for time, tx, _ in radio.sent if tx == "tx"]
        assert shared == pytest.approx([0.0, BURST, BURST * 2])
        assert [
            counter for address, _, counter in radio.sent_fields() if address == 1
        ] == [0, 1]
        assert [
            counter for address, _, counter in radio.sent_fields() if address == 2
        ] == [0]
        assert first.snapshot.values == {
            "percentage": 17,
            "last_speed": 1,
            "current_direction": "reverse",
        }
        assert set(first.snapshot.origins.values()) == {"tx_assumed"}

    asyncio.run(scenario())


def test_setup_test_binds_tx_only_and_serializes_with_installed_devices():
    async def scenario():
        _, radio, runtime = setup_runtime()
        radio.aliases["tx.alias"] = "tx"
        active_device = runtime.register(fan("active", 1, rx=None))
        preview = fan("preview", 2, tx="tx.alias")
        counters = CounterState()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def send(_signal):
            if len(radio.sent) == 1:
                assert len(radio.bindings) == 2
                assert radio.bindings[-1].rx is None
                entered.set()
                await release.wait()

        radio.on_send = send
        test = asyncio.create_task(
            runtime.async_send_test(preview, Action("speed_1"), counters=counters)
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        active = asyncio.create_task(active_device.async_send(Action("off")))
        await asyncio.sleep(0)
        assert radio.sent_fields() == [(2, 16, 0)]
        release.set()
        await asyncio.gather(test, active)
        assert len(radio.bindings) == 1
        await runtime.async_send_test(preview, Action("speed_1"), counters=counters)
        assert len(radio.bindings) == 1
        assert radio.sent_fields() == [(2, 16, 0), (1, 22, 0), (2, 16, 1)]
        assert [time for time, _, _ in radio.sent] == pytest.approx(
            [0.0, BURST, BURST * 2]
        )
        runtime.register(preview)
        assert len(radio.bindings) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", list(TransportFailureKind))
def test_setup_test_releases_temporary_binding_after_transport_error(failure):
    async def scenario():
        _, radio, runtime = setup_runtime()
        preview = fan("preview", 2)

        async def reject(_signal):
            raise TransportError(failure, "test failed")

        radio.on_send = reject
        with pytest.raises(TransportError) as raised:
            await runtime.async_send_test(preview, Action("speed_1"))
        assert raised.value.kind is failure
        assert radio.sent_fields() == [(2, 16, 0)]
        assert radio.bindings == []

        radio.offline.add("tx")
        with pytest.raises(TransportError) as raised:
            await runtime.async_send_test(preview, Action("speed_1"))
        assert raised.value.kind is TransportFailureKind.UNAVAILABLE
        assert radio.sent_fields() == [(2, 16, 0)]
        assert radio.bindings == []

    asyncio.run(scenario())


def test_setup_test_releases_temporary_binding_when_cancelled():
    async def scenario():
        _, radio, runtime = setup_runtime()
        preview = fan("preview", 2)
        entered = asyncio.Event()

        async def send(_signal):
            entered.set()
            await asyncio.Future()

        radio.on_send = send
        task = asyncio.create_task(runtime.async_send_test(preview, Action("speed_1")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert radio.bindings == []
        radio.on_send = None
        await runtime.async_send_test(preview, Action("speed_1"))
        assert [time for time, _, _ in radio.sent] == pytest.approx([0.0, BURST])

    asyncio.run(scenario())


def test_groups_share_counters_even_on_distinct_transmitters_and_wrap_after_eight_actions():
    async def scenario():
        _, radio, runtime = setup_runtime()
        first = runtime.register(fan("first", 1, rx=None, group="group"))
        second = runtime.register(
            fan("second", 2, tx="other-tx", rx=None, group="group")
        )
        for index in range(9):
            await (first if index % 2 == 0 else second).async_send(Action("timer_1h"))
        assert radio.sent_fields() == [
            (1 if index % 2 == 0 else 2, 2, index % 8) for index in range(9)
        ]
        assert all(signal.total_frames == 10 for _, _, signal in radio.sent)
        assert first.snapshot.values == second.snapshot.values == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", list(TransportFailureKind))
def test_failed_or_uncertain_dispatch_consumes_one_counter(failure):
    async def scenario():
        _, radio, runtime = setup_runtime()
        device = runtime.register(fan("fan", 1))
        await device.async_send(Action("speed_1"))
        await device.async_send(Action("reverse"))
        previous = device.snapshot

        async def send(_signal):
            raise TransportError(failure, "simulated failure")

        radio.on_send = send
        with pytest.raises(TransportError) as raised:
            await device.async_send(Action("speed_2"))
        assert raised.value.kind == failure
        assert device.snapshot.values == previous.values
        if failure is TransportFailureKind.UNCERTAIN:
            assert device.snapshot.origins == {
                "percentage": "unknown",
                "last_speed": "unknown",
                "current_direction": "tx_assumed",
            }
        else:
            assert device.snapshot == previous

        radio.on_send = None
        await device.async_send(Action("off"))
        assert radio.sent_fields() == [(1, 16, 0), (1, 17, 1), (1, 18, 2), (1, 22, 3)]
        assert [time for time, _, _ in radio.sent] == pytest.approx(
            [0, BURST, BURST * 2, BURST * 3]
        )
        assert device.snapshot.values == {
            "percentage": 0,
            "last_speed": 1,
            "current_direction": "reverse",
        }

    asyncio.run(scenario())


def test_invalid_unavailable_and_queued_cancel_do_not_reserve_counter():
    async def scenario():
        _, radio, runtime = setup_runtime()
        first = runtime.register(fan("first", 1, rx=None))
        second = runtime.register(fan("second", 2, rx=None))

        with pytest.raises(ContractError):
            await second.async_send(Action("missing"))
        radio.offline.add("tx")
        radio.refresh()
        with pytest.raises(TransportError) as raised:
            await second.async_send(Action("off"))
        assert raised.value.kind is TransportFailureKind.UNAVAILABLE
        radio.offline.clear()
        radio.refresh()

        entered = asyncio.Event()
        release = asyncio.Event()

        async def send(_signal):
            entered.set()
            await release.wait()

        radio.on_send = send
        active = asyncio.create_task(first.async_send(Action("off")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        queued = asyncio.create_task(second.async_send(Action("speed_1")))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert second.snapshot.values == {}
        release.set()
        await active
        await second.async_send(Action("speed_1"))
        assert radio.sent_fields() == [(1, 22, 0), (2, 16, 0)]

    asyncio.run(scenario())


def test_cancel_after_dispatch_consumes_counter_marks_unknown_and_suppresses_echo():
    async def scenario():
        _, radio, runtime = setup_runtime()
        device = runtime.register(fan("fan", 1))
        receive_word(radio, 1, 16, counter=4)
        entered = asyncio.Event()
        never = asyncio.Event()

        async def send(_signal):
            entered.set()
            await never.wait()

        radio.on_send = send
        active = asyncio.create_task(device.async_send(Action("speed_2")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        receive_word(radio, 1, 18)
        assert device.snapshot.values == {"percentage": 17, "last_speed": 1}
        assert device.snapshot.origins == {
            "percentage": "unknown",
            "last_speed": "unknown",
        }
        radio.on_send = None
        await device.async_send(Action("reverse"))
        assert radio.sent_fields() == [(1, 18, 0), (1, 17, 1)]
        assert radio.sent[1][0] == pytest.approx(BURST)

    asyncio.run(scenario())


def test_echo_before_and_after_dispatch_is_ignored_and_physical_rx_wins_per_field():
    async def scenario():
        clock, radio, runtime = setup_runtime()
        first = runtime.register(fan("first", 1))
        second = runtime.register(fan("second", 2))

        async def send(signal):
            radio.receive(RxSignal("rx", signal.timings_us))
            assert first.snapshot.values == {}
            receive_word(radio, 1, 16, counter=1)
            receive_word(radio, 1, 17)
            receive_word(radio, 2, 18)
            clock.now = 0.500

        radio.on_send = send
        await first.async_send(Action("speed_1"))
        assert first.snapshot.values == {
            "percentage": 17,
            "last_speed": 1,
            "current_direction": "reverse",
        }
        assert set(first.snapshot.origins.values()) == {"rx_observed"}
        assert second.snapshot.values["percentage"] == 33

        clock.now = 0.500 + RX_WINDOW - 0.001
        receive_word(radio, 1, 18, counter=2)
        receive_word(radio, 1, 16)
        assert first.snapshot.values["percentage"] == 33
        clock.now = 0.500 + RX_WINDOW
        receive_word(radio, 1, 16)
        assert first.snapshot.values["percentage"] == 17
        assert len(radio.sent) == 1

    asyncio.run(scenario())


def test_definite_transport_rejection_releases_echo_correlation():
    async def scenario():
        _, radio, runtime = setup_runtime()
        device = runtime.register(fan("fan", 1))

        async def send(_signal):
            raise TransportError(TransportFailureKind.FAILED, "rejected")

        radio.on_send = send
        with pytest.raises(TransportError):
            await device.async_send(Action("speed_1"))
        receive_word(radio, 1, 16)
        assert device.snapshot.origins["percentage"] == "rx_observed"
        assert len(radio.sent) == 1

    asyncio.run(scenario())


def test_close_drops_queued_and_late_updates_and_keeps_counter_across_registration():
    async def scenario():
        clock, radio, runtime = setup_runtime()
        device = runtime.register(fan("fan", 1))
        original_rx = radio.bindings[0].on_signal
        assert original_rx is not None
        entered = asyncio.Event()
        release = asyncio.Event()
        updates = []
        device.subscribe(updates.append)

        async def send(_signal):
            entered.set()
            await release.wait()

        radio.on_send = send
        active = asyncio.create_task(device.async_send(Action("speed_1")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        queued = asyncio.create_task(device.async_send(Action("off")))
        await asyncio.sleep(0)
        device.close()
        device.close()
        reregistered = runtime.register(fan("fan", 1, tx="another-tx"))
        original_rx(RxSignal("rx", encode_timings(encode_frame(1, 18, 0))))
        receive_word(radio, 1, 16)
        assert reregistered.snapshot.values == {}
        replacement_send = asyncio.create_task(
            reregistered.async_send(Action("reverse"))
        )
        await asyncio.sleep(0)
        assert len(radio.sent) == 1

        release.set()
        await active
        with pytest.raises(TransportError) as raised:
            await queued
        assert raised.value.kind is TransportFailureKind.UNAVAILABLE
        await replacement_send
        assert device.snapshot.values == {}
        receive_word(radio, 1, 16)
        assert reregistered.snapshot.values == {"current_direction": "reverse"}
        clock.now = BURST + RX_WINDOW
        receive_word(radio, 1, 16)
        assert reregistered.snapshot.values["percentage"] == 17
        assert radio.sent_fields() == [(1, 16, 0), (1, 17, 1)]
        assert not updates

    asyncio.run(scenario())


@dataclass(frozen=True)
class SyntheticCodec:
    """Recognize the test waveform under a different protocol and frequency."""

    ref = DefinitionRef("synthetic_codec", 1)
    frequency_hz = FREQUENCY + 1
    modulation = CODEC.modulation
    field_ranges = CODEC.field_ranges
    counter_policy = None

    def encode(self, fields):
        return replace(CODEC.encode(fields), frequency_hz=self.frequency_hz)

    def decode(self, event):
        if event.frequency_hz not in (None, self.frequency_hz):
            return ()
        decodable = replace(event, frequency_hz=None)
        return tuple(
            replace(frame, protocol=self.ref, event=event)
            for frame in CODEC.decode(decodable)
        )


@dataclass(frozen=True)
class SyntheticTelemetryStrategy(StructuredStrategy):
    def rx_origin(self, frame):
        return StateOrigin.DEVICE_REPORTED


class SyntheticCatalog(Catalog):
    def strategy(self, ref):
        strategy = super().strategy(ref)
        if strategy.codec.ref == SyntheticCodec.ref:
            return SyntheticTelemetryStrategy(strategy.profile, strategy.codec)
        return strategy


def test_no_frequency_uses_unique_protocol_identity_and_drops_cross_protocol_collisions():
    builtin = builtin_catalog()
    catalog = SyntheticCatalog(builtin.protocols, builtin.profiles)
    catalog.protocols.register(SyntheticCodec())
    synthetic_profile = DefinitionRef("synthetic_sensor", 1)
    catalog.profiles.register(
        replace(
            catalog.profiles.resolve(PROFILE),
            ref=synthetic_profile,
            codec_ref=SyntheticCodec.ref,
            capabilities=frozenset({"rx"}),
        )
    )
    _, radio, runtime = setup_runtime(catalog)
    first = runtime.register(fan("first", 1))
    sensor = runtime.register(fan("sensor", 1, profile=synthetic_profile, tx=None))
    third = runtime.register(fan("third", 3))

    receive_word(radio, 1, 18)
    assert first.snapshot.values == sensor.snapshot.values == {}
    receive_word(radio, 3, 18)
    assert third.snapshot.origins["percentage"] == "rx_observed"

    receive_word(radio, 1, 18, frequency=FREQUENCY)
    assert first.snapshot.origins["percentage"] == "rx_observed"
    assert sensor.snapshot.values == {}
    receive_word(radio, 1, 16, frequency=SyntheticCodec.frequency_hz)
    assert sensor.snapshot.values["percentage"] == 17
    assert sensor.snapshot.origins["percentage"] == "device_reported"
    assert first.snapshot.values["percentage"] == 33
    assert not radio.sent


def test_repeat_history_evicts_oldest_entries_at_its_capacity():
    _, radio, runtime = setup_runtime()
    first = runtime.register(fan("first", 1))
    for address in (2, 3, 4):
        runtime.register(fan(f"fan-{address}", address))
    receive_word(radio, 1, 16)
    receive_word(radio, 1, 18)

    known_commands = (22, 16, 18, 28, 10, 15, 12, 4, 17)
    for address in (2, 3, 4, 1):
        for command in known_commands:
            for counter in range(8):
                if address == 1 and (command, counter) in ((16, 0), (18, 0)):
                    continue
                receive_word(radio, address, command, counter)

    assert first.snapshot.values["percentage"] == 100
    receive_word(radio, 1, 16)
    assert first.snapshot.values["percentage"] == 17


def test_custom_rx_window_is_used_for_repetitions():
    clock, radio, runtime = setup_runtime(rx_windows={CODEC.ref: 0.125})
    device = runtime.register(fan("fan", 1))
    receive_word(radio, 1, 16)
    receive_word(radio, 1, 18)
    clock.now = 0.125
    receive_word(radio, 1, 16)
    assert device.snapshot.values["percentage"] == 17


def test_uncertain_tx_preserves_during_dispatch_rx_evidence():
    async def scenario():
        _, radio, runtime = setup_runtime()
        device = runtime.register(fan("fan", 1))

        async def send(_signal):
            receive_word(radio, 1, 22)
            raise TransportError(TransportFailureKind.UNCERTAIN, "result unknown")

        radio.on_send = send
        with pytest.raises(TransportError):
            await device.async_send(Action("speed_1"))
        assert device.snapshot.values == {"percentage": 0}
        assert device.snapshot.origins == {
            "percentage": "rx_observed",
            "last_speed": "unknown",
        }

    asyncio.run(scenario())


def test_queued_tx_rearbitrates_when_reference_resolves_to_a_different_transmitter():
    async def scenario():
        _, radio, runtime = setup_runtime()
        radio.aliases["tx.alias"] = "tx"
        first = runtime.register(fan("first", 1))
        second = runtime.register(fan("second", 2, tx="tx.alias"))
        third = runtime.register(fan("third", 3, tx="new-tx"))
        first_entered = asyncio.Event()
        new_entered = asyncio.Event()
        release_first = asyncio.Event()
        release_new = asyncio.Event()

        async def send(_signal):
            address, _, _ = radio.sent_fields()[-1]
            if address == 1:
                first_entered.set()
                await release_first.wait()
            elif address == 3:
                new_entered.set()
                await release_new.wait()

        radio.on_send = send
        active = asyncio.create_task(first.async_send(Action("off")))
        await asyncio.wait_for(first_entered.wait(), timeout=2)
        queued = asyncio.create_task(second.async_send(Action("off")))
        await asyncio.sleep(0)
        radio.aliases["tx.alias"] = "new-tx"
        radio.refresh()
        new_active = asyncio.create_task(third.async_send(Action("off")))
        await asyncio.wait_for(new_entered.wait(), timeout=2)
        release_first.set()
        await asyncio.wait_for(active, timeout=2)
        assert len(radio.sent) == 2
        release_new.set()
        await asyncio.wait_for(asyncio.gather(new_active, queued), timeout=2)
        assert [
            (tx, address)
            for (_, tx, _), (address, _, _) in zip(
                radio.sent, radio.sent_fields(), strict=True
            )
        ] == [
            ("tx", 1),
            ("new-tx", 3),
            ("new-tx", 2),
        ]
        assert radio.sent[-1][0] == pytest.approx(BURST)

    asyncio.run(scenario())


def test_shared_capture_does_not_reach_replacement_created_during_fanout():
    _, radio, runtime = setup_runtime()
    first = runtime.register(fan("first", 1))
    runtime.register(fan("second", 2))
    replacements = []

    def replace(_snapshot):
        first.close()
        replacements.append(runtime.register(fan("first", 1)))

    first.subscribe(replace)
    receive_word(radio, 1, 16)

    (replacement,) = replacements
    assert not replacement.snapshot.values
    receive_word(radio, 1, 16)
    assert replacement.snapshot.values["percentage"] == 17
    assert not radio.sent


def test_reentrant_capture_routes_after_all_frames_of_previous_capture():
    _, radio, runtime = setup_runtime()
    first = runtime.register(fan("first", 1))
    second = runtime.register(fan("second", 2))
    first.subscribe(lambda _snapshot: receive_word(radio, 2, 18))
    updates = []
    second.subscribe(updates.append)

    radio.receive(
        RxSignal(
            "rx",
            encode_timings(encode_frame(1, 16, 0))
            + encode_timings(encode_frame(2, 16, 0)),
        )
    )

    assert [snapshot.values["percentage"] for snapshot in updates] == [17, 33]
    assert not radio.sent


def test_queued_capture_keeps_the_registrations_active_on_arrival():
    _, radio, runtime = setup_runtime()
    first = runtime.register(fan("first", 1))
    second = runtime.register(fan("second", 2))
    replacements = []

    def receive_then_replace(_snapshot):
        receive_word(radio, 2, 18)
        second.close()
        replacements.append(runtime.register(fan("second", 2)))

    first.subscribe(receive_then_replace)
    receive_word(radio, 1, 16)

    (replacement,) = replacements
    assert not replacement.snapshot.values
    receive_word(radio, 2, 18)
    assert replacement.snapshot.values["percentage"] == 33


def test_reentrant_registration_cannot_overwrite_active_handle_during_bind():
    class RefreshingRadio(SimulatedRadio):
        def async_bind(self, **kwargs):
            binding = super().async_bind(**kwargs)
            self.refresh()
            return binding

    radio = RefreshingRadio(Clock())
    runtime = RFHubRuntime(builtin_catalog(), radio)
    existing = runtime.register(fan("existing", 1))
    nested = []
    existing.subscribe(
        lambda _snapshot: nested.append(runtime.register(fan("new", 2, rx="nested-rx")))
    )
    radio.offline.add("rx")

    with pytest.raises(ContractError, match="duplicate active instance"):
        runtime.register(fan("new", 2, rx="outer-rx"))

    assert len(radio.bindings) == 2
    (surviving,) = nested
    receive_word(radio, 2, 16, receiver="nested-rx")
    assert surviving.snapshot.values["percentage"] == 17
    surviving.close()
    assert len(radio.bindings) == 1
