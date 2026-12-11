"""Exercise synthetic registered signals through the runtime and radio bindings."""

import asyncio
from pathlib import Path

import pytest
from test_stage04_runtime import fan, receive_word, setup_runtime

from custom_components.rf_hub.contracts import (
    Action,
    ContractError,
    Instance,
    RadioStatus,
    RxSignal,
    StateOrigin,
)
from custom_components.rf_hub.profile import (
    Catalog,
    builtin_catalog,
    load_signal_profile,
)
from custom_components.rf_hub.registered_signals import load_signal
from custom_components.rf_hub.ventisol_rf32 import encode_frame, encode_timings
from custom_components.rf_hub.yaml_reader import read_yaml

FIXTURES = Path(__file__).parents[1] / "fixtures"
RAW = (203, -710, 301, -1650)
ZERO = (170, -670)
ONE = (760, -190)


@pytest.fixture
def raw_document():
    return read_yaml((FIXTURES / "stage07_synthetic_raw.yaml").read_bytes())


@pytest.fixture
def fixed_document():
    return read_yaml((FIXTURES / "stage07_synthetic_fixed.yaml").read_bytes())


def catalog_with(*documents):
    builtin = builtin_catalog()
    catalog = Catalog(builtin.protocols, builtin.profiles)
    for document in documents:
        catalog.signals.register(load_signal(document))
    return catalog


def signal_action(signal, **effect):
    return {
        "signal": {"id": signal["id"], "revision": signal["revision"]},
        "effect": effect,
    }


def profile_document(signal, actions, capabilities):
    return {
        "schema_version": 1,
        "id": signal["id"] + "-profile",
        "revision": 1,
        "strategy": signal["strategy"],
        "capabilities": capabilities,
        "actions": actions,
    }


def register_profile(catalog, signal, actions, capabilities):
    document = profile_document(signal, actions, capabilities)
    profile = load_signal_profile(document, catalog.signals)
    catalog.profiles.register(profile)
    return profile


def test_runtime_raw_tx_rx_and_repetition_preserve_state_origins(raw_document):
    alternate = raw_document | {"id": "synthetic.raw.off", "timings_us": [90, -400]}
    catalog = catalog_with(raw_document, alternate)
    profile = register_profile(
        catalog,
        raw_document,
        {
            "activate": {
                "tx": signal_action(raw_document, active=True),
                "rx": signal_action(raw_document, active=True),
            },
            "stop": {
                "tx": signal_action(alternate, active=False),
                "rx": signal_action(alternate, active=False),
            },
        },
        ["tx", "rx"],
    )
    clock, radio, runtime = setup_runtime(catalog)
    radio.aliases["proxy.entity"] = "rx"
    device = runtime.register(
        Instance("synthetic", profile.ref, {}, "tx", "proxy.entity")
    )

    assert device.snapshot.rf_sync is RadioStatus.AVAILABLE
    assert device.snapshot.values == {}
    assert not radio.sent
    radio.receive(RxSignal("other", RAW))
    assert device.snapshot.values == {}

    async def scenario():
        async def loopback(_):
            radio.receive(RxSignal("rx", (204, *RAW[1:])))
            assert device.snapshot.values == {}

        radio.on_send = loopback
        await device.async_send(Action("activate"))
        radio.on_send = None
        assert device.snapshot.origin("active") is StateOrigin.TX_ASSUMED
        assert device.snapshot.values == {"active": True}
        ((_, _, signal),) = radio.sent
        assert signal == load_signal(raw_document).tx_signal()
        radio.receive(RxSignal("rx", RAW))
        assert device.snapshot.origin("active") is StateOrigin.TX_ASSUMED

        clock.now = 1.0
        radio.receive(RxSignal("rx", RAW))
        assert device.snapshot.origin("active") is StateOrigin.RX_OBSERVED
        await device.async_send(Action("stop"))
        assert device.snapshot.values == {"active": False}
        clock.now = 1.1
        radio.receive(RxSignal("rx", (203, -711, *RAW[2:])))
        assert device.snapshot.values == {"active": False}
        clock.now = 1.5
        radio.receive(RxSignal("rx", RAW))
        assert device.snapshot.values == {"active": True}
        assert device.snapshot.origin("active") is StateOrigin.RX_OBSERVED
        assert len(radio.sent) == 2

    asyncio.run(scenario())


def test_fixed_echo_uses_full_code_under_mask(fixed_document):
    catalog = catalog_with(fixed_document)
    profile = register_profile(
        catalog,
        fixed_document,
        {
            "activate": {
                "tx": signal_action(fixed_document, active=True),
                "rx": signal_action(fixed_document, active=True),
            }
        },
        ["tx", "rx"],
    )
    _, radio, runtime = setup_runtime(catalog)
    device = runtime.register(Instance("synthetic", profile.ref, {}, "tx", "rx"))

    async def scenario():
        await device.async_send(Action("activate"))
        sent = radio.sent[0][2]
        assert sent.timings_us == ZERO + ZERO + ONE + ZERO
        radio.receive(RxSignal("rx", sent.timings_us))
        assert device.snapshot.origin("active") is StateOrigin.TX_ASSUMED

        radio.receive(RxSignal("rx", ZERO + ZERO + ONE + ONE))
        assert device.snapshot.origin("active") is StateOrigin.RX_OBSERVED
        assert len(radio.sent) == 1

    asyncio.run(scenario())


def test_tx_only_and_rx_only_use_independent_bindings(raw_document):
    received = raw_document | {"id": "synthetic.received"}
    catalog = catalog_with(raw_document, received)
    outgoing = register_profile(
        catalog, raw_document, {"on": {"tx": signal_action(raw_document)}}, ["tx"]
    )
    incoming = register_profile(
        catalog, received, {"on": {"rx": signal_action(received, active=True)}}, ["rx"]
    )
    _, radio, runtime = setup_runtime(catalog)
    tx = runtime.register(Instance("sender", outgoing.ref, {}, tx_id="tx"))
    rx = runtime.register(Instance("listener", incoming.ref, {}, rx_id="rx"))
    assert tx.snapshot.transport.rx is RadioStatus.DISABLED
    assert rx.snapshot.transport.tx is RadioStatus.DISABLED
    assert not radio.sent
    radio.receive(RxSignal("rx", RAW))
    assert rx.snapshot.values == {"active": True}
    assert tx.snapshot.values == {}
    assert not radio.sent
    asyncio.run(tx.async_send(Action("on")))
    assert len(radio.sent) == 1


def test_profile_rejects_overlapping_actions_and_incompatible_signal_references(
    raw_document, fixed_document
):
    other_frequency = raw_document | {
        "id": "synthetic.other-frequency",
        "frequency_hz": raw_document["frequency_hz"] + 1,
    }
    catalog = catalog_with(raw_document, fixed_document, other_frequency)
    raw_action = {"rx": signal_action(raw_document)}
    for second in (raw_document, fixed_document, other_frequency):
        actions = {"first": raw_action, "second": {"rx": signal_action(second)}}
        with pytest.raises(ValueError, match=r"actions\.second\.rx"):
            load_signal_profile(
                profile_document(raw_document, actions, ["rx"]), catalog.signals
            )


def test_cross_strategy_overlap_rejected_on_resolved_receiver_and_on_late_rx(
    raw_document, fixed_document
):
    raw_document["timings_us"] = list(ZERO + ZERO + ONE + ONE)
    catalog = catalog_with(raw_document, fixed_document)
    raw = register_profile(
        catalog,
        raw_document,
        {"on": {"rx": signal_action(raw_document, raw=True)}},
        ["rx"],
    )
    fixed = register_profile(
        catalog,
        fixed_document,
        {"on": {"rx": signal_action(fixed_document, fixed=True)}},
        ["rx"],
    )
    _, radio, runtime = setup_runtime(catalog)
    first = runtime.register(Instance("raw", raw.ref, {}, rx_id="rx"))
    radio.aliases.update({"rx.alias": "rx", "rx.later": None})
    with pytest.raises(ContractError, match="rx_id"):
        runtime.register(Instance("overlap", fixed.ref, {}, rx_id="rx.alias"))
    assert len(radio.bindings) == 1

    second = runtime.register(Instance("fixed", fixed.ref, {}, rx_id="rx.later"))
    assert second.snapshot.rf_sync is RadioStatus.UNAVAILABLE
    radio.aliases["rx.later"] = "rx"
    radio.refresh()
    assert second.snapshot.rf_sync is RadioStatus.AVAILABLE
    radio.receive(RxSignal("rx", tuple(raw_document["timings_us"])))
    assert first.snapshot.values == {}
    assert second.snapshot.values == {}

    second.close()
    radio.receive(RxSignal("rx", tuple(raw_document["timings_us"])))
    assert first.snapshot.values == {"raw": True}
    assert not radio.sent


def test_missing_frequency_can_create_dynamic_ambiguity(raw_document):
    other_frequency = raw_document | {
        "id": "synthetic.other-channel",
        "frequency_hz": raw_document["frequency_hz"] + 1,
    }
    catalog = catalog_with(raw_document, other_frequency)
    low_profile = register_profile(
        catalog,
        raw_document,
        {"on": {"rx": signal_action(raw_document, low=True)}},
        ["rx"],
    )
    high_profile = register_profile(
        catalog,
        other_frequency,
        {"on": {"rx": signal_action(other_frequency, high=True)}},
        ["rx"],
    )
    _, radio, runtime = setup_runtime(catalog)
    low = runtime.register(Instance("low", low_profile.ref, {}, rx_id="rx"))
    high = runtime.register(Instance("high", high_profile.ref, {}, rx_id="rx"))
    radio.receive(RxSignal("rx", RAW))
    assert low.snapshot.values == high.snapshot.values == {}
    radio.receive(RxSignal("rx", RAW, raw_document["frequency_hz"]))
    radio.receive(RxSignal("rx", RAW, other_frequency["frequency_hz"]))
    assert low.snapshot.values == {"low": True}
    assert high.snapshot.values == {"high": True}
    assert not radio.sent


def test_registered_and_structured_candidates_are_checked_before_effects(raw_document):
    # Construct a synthetic Ventisol word through the existing codec for cross-strategy
    # ambiguity coverage. This is not a captured waveform.
    timings = tuple(encode_timings(encode_frame(37, 16, 0)))
    raw_document["timings_us"] = list(timings)
    catalog = catalog_with(raw_document)
    raw = register_profile(
        catalog,
        raw_document,
        {"on": {"rx": signal_action(raw_document, raw=True)}},
        ["rx"],
    )
    _, radio, runtime = setup_runtime(catalog)
    first = runtime.register(fan("structured", 37, tx=None))
    second = runtime.register(Instance("raw", raw.ref, {}, rx_id="rx"))
    radio.receive(RxSignal("rx", timings))
    assert first.snapshot.values == second.snapshot.values == {}

    receive_word(radio, 37, 18)
    assert first.snapshot.values == {"percentage": 33, "last_speed": 2}
    assert second.snapshot.values == {}
    assert not radio.sent
