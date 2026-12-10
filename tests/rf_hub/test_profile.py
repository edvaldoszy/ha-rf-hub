"""Exercise built-in profile behavior and its schema through public entry points."""

import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

import pytest

from custom_components.rf_hub.contracts import (
    Action,
    ContractError,
    DecodedFrame,
    DefinitionRef,
    Instance,
    RxSignal,
)
from custom_components.rf_hub.profile import (
    DefinitionReferenceError,
    FanEntity,
    ProfileError,
    StructuredStrategy,
    TimerButton,
    builtin_catalog,
    load_profile,
)
from custom_components.rf_hub.yaml_reader import YamlError, read_yaml

_PROFILE_REF = DefinitionRef("ventisol.aires", 1)
_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "ventisol_rf32_baseline.json"
    ).read_text(encoding="utf-8")
)
_ACTION_NAMES = (
    "off",
    "speed_1",
    "speed_2",
    "speed_3",
    "speed_4",
    "speed_5",
    "speed_6",
    "forward",
    "reverse",
    "timer_1h",
    "timer_2h",
    "timer_4h",
)
_TX_CASES = [case for case in _VECTORS["tx"] if case["id"][3:] in _ACTION_NAMES]
_PROFILE_YAML = (
    files("custom_components.rf_hub")
    .joinpath("profiles", "ventisol.aires.yaml")
    .read_text(encoding="utf-8")
)


@pytest.fixture
def catalog():
    return builtin_catalog()


@pytest.fixture
def strategy(catalog):
    return catalog.strategy(_PROFILE_REF)


def test_entities_and_profile_revisions(strategy):
    profile = strategy.profile
    assert profile.capabilities == {"tx", "rx"}
    assert profile.identity_fields == ("address",)
    assert profile.codec_ref == DefinitionRef("ventisol_rf32", 1)
    assert tuple(profile.actions) == _ACTION_NAMES
    assert profile.entities == {
        "fan": FanEntity(
            "off",
            _ACTION_NAMES[1:7],
            {"forward": "forward", "reverse": "reverse"},
        ),
        "timer_1h": TimerButton("timer_1h", 1),
        "timer_2h": TimerButton("timer_2h", 2),
        "timer_4h": TimerButton("timer_4h", 4),
    }
    with pytest.raises(TypeError):
        profile.actions["off"] = None
    with pytest.raises(TypeError):
        profile.entities["fan"].direction_actions["forward"] = "reverse"
    with pytest.raises(TypeError):
        profile.actions["off"].effect.changes["percentage"] = 99


@pytest.mark.parametrize("case", _TX_CASES, ids=lambda case: case["id"])
def test_prepare_tx_and_effect(strategy, case):
    name = case["id"][3:]
    fields = case["fields"]
    instance = Instance(
        "device", _PROFILE_REF, {"address": fields["address"]}, tx_id="tx-1"
    )
    signal = strategy.prepare_tx(instance, Action(name), counter=fields["counter"])
    assert signal.timings_us == tuple(case["timings_us"])
    assert signal.total_frames == 10
    expected = next(item for item in _VECTORS["rx"] if item["id"] == f"rx_{name}")
    assert strategy.tx_effect(Action(name)).changes == expected["fan_effects"][0]


@pytest.mark.parametrize("case", _VECTORS["rx"], ids=lambda case: case["id"])
def test_rx_routing_and_effects(strategy, case):
    signal = RxSignal("rx-1", case["timings_us"], metadata={"rssi_dbm": -70})
    frames = strategy.decode(signal)
    assert [strategy.effect(frame).changes for frame in frames] == case["fan_effects"]
    for frame in frames:
        instance = Instance(
            "device", _PROFILE_REF, {"address": frame.fields["address"]}, rx_id="rx-1"
        )
        assert strategy.matches(instance, frame)
        assert not strategy.matches(replace(instance, rx_id="rx-2"), frame)
        assert not strategy.matches(
            replace(instance, identity={"address": frame.fields["address"] ^ 1}), frame
        )
        assert frame.event.metadata == {"rssi_dbm": -70}


def test_profile_strategy_in_combined_instance(strategy):
    sent = []
    instance = Instance(
        "device", _PROFILE_REF, {"address": 4660}, tx_id="tx-1", rx_id="rx-1"
    )
    sent.append(strategy.prepare_tx(instance, Action("speed_6"), counter=3))
    (frame,) = strategy.decode(RxSignal("rx-1", sent[0].timings_us))
    assert strategy.matches(instance, frame)
    assert strategy.effect(frame).changes == {"percentage": 100, "last_speed": 6}
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("instance", "action", "counter", "field"),
    [
        (
            Instance("device", _PROFILE_REF, {"address": 4660}),
            Action("off"),
            0,
            "tx_id/rx_id",
        ),
        (
            Instance("device", _PROFILE_REF, {"address": 4660}, rx_id="rx-1"),
            Action("off"),
            0,
            "tx_id",
        ),
        (
            Instance("device", _PROFILE_REF, {"address": True}, tx_id="tx-1"),
            Action("off"),
            0,
            "identity.address",
        ),
        (
            Instance("device", _PROFILE_REF, {"wrong": 4660}, tx_id="tx-1"),
            Action("off"),
            0,
            "identity",
        ),
        (
            Instance(
                "device",
                DefinitionRef("ventisol.aires", 2),
                {"address": 4660},
                tx_id="tx-1",
            ),
            Action("off"),
            0,
            "profile",
        ),
        (
            Instance("device", _PROFILE_REF, {"address": 4660}, tx_id="tx-1"),
            Action("bad"),
            0,
            "actions.bad",
        ),
        (
            Instance("device", _PROFILE_REF, {"address": 4660}, tx_id="tx-1"),
            Action("off", {"speed": 2}),
            0,
            "actions.off.parameters",
        ),
        (
            Instance("device", _PROFILE_REF, {"address": 4660}, tx_id="tx-1"),
            Action("off"),
            None,
            "counter",
        ),
    ],
)
def test_tx_contract_diagnostics(strategy, instance, action, counter, field):
    with pytest.raises(ContractError) as failure:
        strategy.prepare_tx(instance, action, counter=counter)
    assert failure.value.field == field


@pytest.mark.parametrize(
    ("old", "new", "kind", "field"),
    [
        ("schema_version: 1", "schema_version: 2", ProfileError, "schema_version"),
        ("strategy: structured", "strategy: raw", ProfileError, "strategy"),
        (
            "protocol:\n  id: ventisol_rf32\n  revision: 1",
            "protocol:\n  id: ventisol_rf32\n  revision: 2",
            DefinitionReferenceError,
            "protocol",
        ),
        (
            "identity_fields: [address]",
            "identity_fields: [typo]",
            DefinitionReferenceError,
            "identity_fields.0",
        ),
        (
            "identity_fields: [address]",
            "identity_fields: [command]",
            DefinitionReferenceError,
            "identity_fields.0",
        ),
        (
            "command_field: command",
            "command_field: counter",
            DefinitionReferenceError,
            "command_field",
        ),
        (
            "speed_6: {command: 12,",
            "speed_6: {command: true,",
            ProfileError,
            "actions.speed_6.command",
        ),
        (
            "speed_6: {command: 12,",
            "speed_6: {command: 32,",
            ProfileError,
            "actions.speed_6.command",
        ),
        (
            "speed_6: {command: 12,",
            "speed_6: {command: 15,",
            ProfileError,
            "actions.speed_6.command",
        ),
        (
            "speed_6: {command: 12,",
            "speed_6: {code: 12,",
            ProfileError,
            "actions.speed_6.code",
        ),
        (
            "{command: 25, effect: {}}\nentities:",
            "{command: 2, effect: {}}\nentities:",
            ProfileError,
            "rx_effects.11.command",
        ),
        (
            "{command: 12, effect: {percentage: 100, last_speed: 6}}\n  -",
            "{command: 12, effect: {percentage: 100, last_speed: 7}}\n  -",
            ProfileError,
            "rx_effects.6.effect.last_speed",
        ),
        (
            "off_action: off",
            "off_action: missing",
            DefinitionReferenceError,
            "entities.fan.off_action",
        ),
        (
            "duration_hours: 4",
            "duration_hours: 0",
            ProfileError,
            "entities.timer_4h.duration_hours",
        ),
        (
            "- {command: 2, effect: {}}",
            "- {command: 2, effect: {percentage: 0}}",
            ProfileError,
            "entities.timer_1h.action",
        ),
        (
            "action: timer_2h, duration_hours: 2",
            "action: timer_1h, duration_hours: 2",
            ProfileError,
            "entities.timer_2h.duration_hours",
        ),
    ],
)
def test_schema_diagnostics(catalog, old, new, kind, field):
    assert old in _PROFILE_YAML
    document = _PROFILE_YAML.replace(old, new, 1)
    with pytest.raises(kind) as failure:
        load_profile(document, catalog.protocols, source="bad.yaml")
    message = str(failure.value)
    assert message.startswith("bad.yaml:")
    assert message.split(":")[1].isdigit()
    assert message.split(":")[2].isdigit()
    assert f"ventisol.aires@1 {field}:" in message


def test_invalid_yaml_preserves_lexical_error(catalog):
    with pytest.raises(YamlError):
        load_profile("id: &anchor ventisol.aires", catalog.protocols)


def test_exact_revision_registry(catalog):
    profile = catalog.profiles.resolve(_PROFILE_REF)
    with pytest.raises(DefinitionReferenceError, match="duplicate definition"):
        catalog.profiles.register(profile)
    with pytest.raises(DefinitionReferenceError, match="unknown definition"):
        catalog.profiles.resolve(DefinitionRef("ventisol.aires", 2))
    next_profile = replace(profile, ref=DefinitionRef("ventisol.aires", 2))
    catalog.profiles.register(next_profile)
    assert catalog.profiles.resolve(_PROFILE_REF) is profile
    assert catalog.profiles.resolve(next_profile.ref) is next_profile


def test_direction_specific_profiles(catalog):
    document = read_yaml(_PROFILE_YAML)
    document["capabilities"] = ["rx"]
    document["actions"] = {}
    document["entities"] = {}
    rx_only = load_profile(json.dumps(document), catalog.protocols)
    strategy = StructuredStrategy(rx_only, catalog.protocols.resolve(rx_only.codec_ref))
    instance = Instance("device", rx_only.ref, {"address": 4660}, tx_id="tx-1")
    with pytest.raises(ContractError, match="direction unsupported"):
        strategy.validate_instance(instance)

    document = read_yaml(_PROFILE_YAML)
    document["capabilities"] = ["tx"]
    document["rx_effects"] = []
    tx_only = load_profile(json.dumps(document), catalog.protocols)
    strategy = replace(strategy, profile=tx_only)
    event = RxSignal("rx-1", _TX_CASES[0]["timings_us"])
    assert strategy.decode(event) == ()
    with pytest.raises(ContractError, match="direction unsupported"):
        strategy.validate_instance(replace(instance, tx_id=None, rx_id="rx-1"))
    (frame,) = catalog.strategy(_PROFILE_REF).decode(event)
    with pytest.raises(ContractError, match="RX is not supported"):
        strategy.effect(frame)


def test_rx_only_allows_additional_decoded_fields(catalog):
    class TelemetryCodec:
        ref = DefinitionRef("test_telemetry", 1)
        counter_policy = None

        def __init__(self):
            self.field_ranges = {
                "address": (0, 15),
                "command": (0, 3),
                "measurement": (0, 255),
            }

        def encode(self, fields):
            raise AssertionError("RX-only strategy attempted to encode")

        def decode(self, event):
            fields = {"address": 3, "command": 0, "measurement": 25}
            return (DecodedFrame(self.ref, fields, event),)

    codec = TelemetryCodec()
    catalog.protocols.register(codec)
    document = read_yaml(_PROFILE_YAML)
    document["protocol"] = {"id": codec.ref.id, "revision": codec.ref.revision}
    document["capabilities"] = ["rx"]
    document["actions"] = {}
    document["entities"] = {}
    document["rx_effects"] = []
    profile = load_profile(json.dumps(document), catalog.protocols)
    strategy = StructuredStrategy(profile, codec)

    event = RxSignal("rx-1", ())
    instance = Instance("device", profile.ref, {"address": 3}, rx_id="rx-1")
    (frame,) = strategy.decode(event)
    assert strategy.matches(instance, frame)
    assert frame.fields["measurement"] == 25

    document["capabilities"] = ["tx", "rx"]
    with pytest.raises(
        DefinitionReferenceError, match="unmapped codec fields.*measurement"
    ):
        load_profile(json.dumps(document), catalog.protocols)
