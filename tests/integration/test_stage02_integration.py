"""Exercise the public boundaries that the transport and runtime will consume."""

from dataclasses import dataclass, field

from custom_components.rf_hub.contracts import (
    Action,
    CounterState,
    DefinitionRef,
    Instance,
    RxSignal,
    TxSignal,
)
from custom_components.rf_hub.profile import builtin_catalog


@dataclass
class SimulatedRadio:
    """Store signal objects without inspecting protocol-specific fields."""

    sent: list[TxSignal] = field(default_factory=list)

    def send(self, signal: TxSignal) -> None:
        self.sent.append(signal)

    def receive(self, receiver_id: str) -> RxSignal:
        return RxSignal(receiver_id, self.sent[-1].timings_us)


def test_prepared_signal_and_observed_effect_through_transport_boundary():
    ref = DefinitionRef("ventisol.aires", 1)
    strategy = builtin_catalog().strategy(ref)
    instance = Instance("fan", ref, {"address": 4660}, tx_id="tx", rx_id="rx")
    other = Instance("other", ref, {"address": 4661}, rx_id="rx")
    counters = CounterState()
    radio = SimulatedRadio()

    policy = strategy.codec.counter_policy
    assert policy is not None
    action = Action("speed_4")
    signal = strategy.prepare_tx(
        instance, action, counter=counters.reserve(instance, policy)
    )
    radio.send(signal)
    assert strategy.tx_effect(action).changes == {"percentage": 67, "last_speed": 4}
    assert radio.sent == [signal]
    assert signal.total_frames == 10

    incoming = radio.receive("rx")
    (frame,) = strategy.decode(incoming)
    assert frame.event is incoming
    assert frame.event.frequency_hz is None
    assert strategy.matches(instance, frame)
    assert not strategy.matches(other, frame)
    assert strategy.effect(frame) == strategy.tx_effect(action)
    assert radio.sent == [signal]
