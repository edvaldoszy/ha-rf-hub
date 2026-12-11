"""The frozen Stage 01 fixtures exercise the port through its public codec."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.rf_hub.contracts import (
    ContractError,
    CounterPolicy,
    CounterState,
    DefinitionRef,
    IdentificationOutcome,
    Instance,
    RxSignal,
    TransportError,
    TransportFailureKind,
    TxSignal,
)
from custom_components.rf_hub.profile import Catalog, builtin_catalog
from custom_components.rf_hub.ventisol_rf32 import CODEC, encode_timings, format_address

_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "ventisol_rf32_baseline.json"
    ).read_text()
)
_TX_BY_ID = {vector["id"]: vector for vector in _VECTORS["tx"]}
_PROFILE = DefinitionRef("ventisol.aires", 1)


def _capture(address=0, *, command=16, counter=0, repeats=1):
    signal = CODEC.encode({"address": address, "command": command, "counter": counter})
    return RxSignal("receiver", signal.timings_us * repeats)


@pytest.mark.parametrize("address", [0, 0xFFFFF])
@pytest.mark.parametrize("second_counter", [0, 2], ids=["wrap", "skipped"])
def test_identification_requires_two_acts_and_supports_counter_wrap(
    address, second_counter
):
    identification = builtin_catalog().strategy(_PROFILE).identification
    assert identification.test_action.id == "speed_1"
    session = identification.new_session()
    burst = _capture(address, counter=7, repeats=10)

    assert (
        session.observe(burst, now=0, confirming=False) is IdentificationOutcome.WAITING
    )
    assert session.identity == {"address": address}
    assert session.quiet_until == 0.5
    assert (
        session.observe(burst, now=0.25, confirming=False)
        is IdentificationOutcome.WAITING
    )
    assert session.quiet_until == 0.75

    second = _capture(address, counter=second_counter)
    assert (
        session.observe(second, now=0.5, confirming=True)
        is IdentificationOutcome.WAITING
    )
    assert (
        session.observe(burst, now=0.75, confirming=True)
        is IdentificationOutcome.WAITING
    )
    assert (
        session.observe(second, now=1, confirming=True)
        is IdentificationOutcome.CONFIRMED
    )
    assert identification.format_identity(session.identity) == f"{address:05X}"
    assert identification.new_session().identity is None


@pytest.mark.parametrize(
    "capture",
    [
        _capture(command=22),
        replace(_capture(), timings_us=(220, -760) * 31),
        replace(_capture(), timings_us=(100, -880) + _capture().timings_us[2:]),
        replace(_capture(), timings_us=tuple(encode_timings(0x803))),
        replace(_capture(), frequency_hz=315_000_000),
        replace(_capture(), modulation="FSK"),
        replace(_capture(), timings_us=_capture().timings_us + _capture(1).timings_us),
    ],
    ids=["command", "short", "timing", "checksum", "frequency", "modulation", "mixed"],
)
def test_identification_ignores_invalid_or_ambiguous_observations(capture):
    session = builtin_catalog().strategy(_PROFILE).identification.new_session()
    assert (
        session.observe(capture, now=0, confirming=False)
        is IdentificationOutcome.INCOMPATIBLE
    )
    assert session.identity is None
    assert session.quiet_until is None


def test_identification_rejects_second_address():
    session = builtin_catalog().strategy(_PROFILE).identification.new_session()
    session.observe(_capture(1, counter=1), now=0, confirming=False)
    assert (
        session.observe(_capture(2, counter=2), now=1, confirming=True)
        is IdentificationOutcome.MISMATCH
    )


def test_identification_decodes_frozen_vector_and_waits_for_release():
    vector = _TX_BY_ID["tx_speed_1"]
    signal = RxSignal("receiver", tuple(vector["timings_us"]))
    session = builtin_catalog().strategy(_PROFILE).identification.new_session()
    for now in (0, 0.25, 0.5, 0.75, 1):
        assert (
            session.observe(signal, now=now, confirming=False)
            is IdentificationOutcome.WAITING
        )
        assert session.quiet_until == now + 0.5
    assert session.identity == {"address": vector["fields"]["address"]}


def test_identification_is_optional_in_catalog():
    catalog = builtin_catalog()
    plain_catalog = Catalog(catalog.protocols, catalog.profiles)
    assert plain_catalog.strategy(_PROFILE).identification is None


@pytest.mark.parametrize(
    ("text", "canonical"),
    [("0", "00000"), (" 0x09ed0 ", "09ED0"), ("0Xfffff", "FFFFF")],
)
def test_manual_setup_identity_matches_existing_config_entry_key(text, canonical):
    catalog = builtin_catalog()
    assert list(catalog.setup_profiles.items()) == [(_PROFILE, "Ventisol Aires")]
    strategy = catalog.strategy(_PROFILE)
    value = strategy.parse_identity("address", text)
    assert strategy.identity_key({"address": value}) == canonical
    assert strategy.identification.format_identity({"address": value}) == canonical
    assert strategy.identity_example("address") == "09ED0"
    assert strategy.identity_description_key("address") == "hexadecimal"
    assert strategy.test_action.id == "speed_1"
    assert strategy.supports_sync is True


@pytest.mark.parametrize(
    "text", ["", "0x", "100000", "0x100000", "-12", "12_34", "12z"]
)
def test_manual_setup_rejects_invalid_rf32_addresses(text):
    strategy = builtin_catalog().strategy(_PROFILE)
    with pytest.raises(ContractError, match="address"):
        strategy.parse_identity("address", text)


def test_setup_defaults_for_structured_profile_without_manual_codec_metadata():
    builtin = builtin_catalog()
    strategy = Catalog(builtin.protocols, builtin.profiles).strategy(_PROFILE)
    assert strategy.parse_identity("address", "1234") == 1234
    assert strategy.identity_key({"address": 1234}) == "1234"
    assert strategy.identity_example("address") is None
    assert strategy.identity_description_key("address") == "decimal"
    assert strategy.test_action is None
    assert strategy.supports_sync is False


@pytest.mark.parametrize("vector", _VECTORS["tx"], ids=lambda vector: vector["id"])
def test_encode_matches_frozen_vector(vector):
    signal = CODEC.encode(vector["fields"])
    expected = _VECTORS["signal"]
    assert signal.frequency_hz == expected["frequency_hz"]
    assert signal.modulation == expected["modulation"]
    assert signal.total_frames == expected["total_frames"]
    assert signal.timings_us == tuple(vector["timings_us"])
    duration = sum(map(abs, signal.timings_us))
    assert duration == CODEC.frame_duration_us == expected["frame_duration_us"]
    assert duration * signal.total_frames == CODEC.burst_duration_us
    (frame,) = CODEC.decode(RxSignal("simulated", signal.timings_us))
    assert f"{frame.raw:08X}" == vector["frame_hex"]
    assert frame.raw & 15 == vector["checksum"]


@pytest.mark.parametrize("vector", _VECTORS["rx"], ids=lambda vector: vector["id"])
def test_decode_matches_frozen_vector(vector):
    event = RxSignal("simulated", tuple(vector["timings_us"]))
    decoded = CODEC.decode(event)
    assert len(decoded) == len(vector["expected_frames"])
    for actual, expected in zip(decoded, vector["expected_frames"], strict=True):
        assert actual.protocol == CODEC.ref
        assert actual.fields == expected["fields"]
        assert f"{actual.raw:08X}" == expected["frame_hex"]
        assert actual.raw & 15 == expected["checksum"]
        assert actual.event is event


@pytest.mark.parametrize(
    "vector", _VECTORS["tx_rejections"], ids=lambda vector: vector["id"]
)
def test_tx_rejects_out_of_range_fields(vector):
    field = vector["id"].split("_")[1]
    with pytest.raises(ContractError, match=field) as error:
        CODEC.encode(vector["fields"])
    assert error.value.field == field


@pytest.mark.parametrize("value", [True, 1.0, "1", None])
def test_tx_rejects_wrong_field_types(value):
    with pytest.raises(ContractError, match="address"):
        CODEC.encode({"address": value, "command": 0, "counter": 0})


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"address": 1, "command": 0}, "counter"),
        ({"address": 1, "command": 0, "counter": 0, "checksum": 1}, "checksum"),
    ],
)
def test_tx_requires_exact_field_names(fields, reason):
    with pytest.raises(ContractError, match=reason):
        CODEC.encode(fields)


def test_rx_matches_explicit_metadata_and_keeps_sources():
    vector = _TX_BY_ID["tx_off"]
    original_pulses = vector["timings_us"].copy()
    metadata = {"rssi_dbm": -63, "antenna": "internal"}
    event = RxSignal(
        "simulated", original_pulses, CODEC.frequency_hz, CODEC.modulation, metadata
    )
    original_pulses.clear()
    metadata["rssi_dbm"] = -12
    (frame,) = CODEC.decode(event)
    assert frame.event is event
    assert frame.event.metadata == {"rssi_dbm": -63, "antenna": "internal"}
    assert frame.event.receiver_id == "simulated"
    with pytest.raises(TypeError):
        event.metadata["rssi_dbm"] = -30
    with pytest.raises(TypeError):
        frame.fields["address"] = 0
    assert CODEC.decode(replace(event, frequency_hz=315_000_000)) == ()
    assert CODEC.decode(replace(event, modulation="FSK")) == ()
    assert CODEC.decode(replace(event, frequency_hz=None, modulation=None))


def test_rx_skips_bad_segment_before_valid_frame():
    invalid = next(
        tuple(vector["timings_us"])
        for vector in _VECTORS["rx"]
        if vector["id"] == "rx_bad_checksum"
    )
    signal = CODEC.encode(_TX_BY_ID["tx_off"]["fields"])
    (decoded,) = CODEC.decode(RxSignal("simulated", invalid + signal.timings_us))
    assert decoded.fields == _TX_BY_ID["tx_off"]["fields"]


@pytest.mark.parametrize(
    ("argument", "value", "reason"),
    [
        ("timings_us", (True,), r"timings_us\[0\]"),
        ("timings_us", "220", "timings_us"),
        ("frequency_hz", 0, "frequency_hz"),
        ("modulation", "", "modulation"),
        ("metadata", {"rssi_dbm": float("inf")}, r"metadata\.rssi_dbm"),
        ("receiver_id", "", "receiver_id"),
    ],
)
def test_rx_contract_errors_point_to_bad_payload(argument, value, reason):
    with pytest.raises(ContractError, match=reason):
        replace(RxSignal("simulated", ()), **{argument: value})


@pytest.mark.parametrize(
    ("argument", "value", "reason"),
    [
        ("timings_us", (), "timings_us"),
        ("timings_us", (0,), r"timings_us\[0\]"),
        ("total_frames", False, "total_frames"),
        ("frequency_hz", -1, "frequency_hz"),
    ],
)
def test_tx_contract_errors_point_to_bad_payload(argument, value, reason):
    with pytest.raises(ContractError, match=reason):
        replace(TxSignal("OOK", 433_920_000, (220, -760), 1), **{argument: value})


@pytest.mark.parametrize("kind", TransportFailureKind)
def test_adapter_failure_reports_outcome(kind):
    failure = TransportError(kind, "simulated")
    assert failure.kind is kind
    assert str(failure) == "simulated"


def test_wrap_allocates_once_per_action():
    owner = Instance("fan", _PROFILE, {"address": 4660}, tx_id="shared-radio")
    counters = CounterState()
    for vector_id in _VECTORS["counter_sequences"][0]["tx_ids"]:
        expected = _TX_BY_ID[vector_id]
        counter = counters.reserve(owner, CODEC.counter_policy)
        fields = {**expected["fields"], "counter": counter}
        assert counter == expected["fields"]["counter"]
        signal = CODEC.encode(fields)
        assert signal.total_frames == 10
        assert signal.timings_us == tuple(expected["timings_us"])


def test_counters_isolate_instances_and_support_group_ownership():
    counters = CounterState()
    first = Instance("fan1", _PROFILE, {"address": 1}, tx_id="shared-radio")
    second = Instance("fan2", _PROFILE, {"address": 2}, tx_id="shared-radio")
    policy = CODEC.counter_policy
    assert counters.reserve(first, policy) == 0
    assert counters.reserve(second, policy) == 0
    rebound_first = replace(first, tx_id="other-radio")
    assert counters.reserve(rebound_first, policy) == 1
    first_in_group = replace(first, counter_group=first.id)
    second_in_group = replace(second, counter_group=first.id)
    assert counters.reserve(first_in_group, policy) == 0
    with pytest.raises(ContractError, match="counter_group"):
        counters.reserve(second_in_group, CounterPolicy("counter", 4))
    assert counters.reserve(second_in_group, policy) == 1
    assert counters.reserve(first, policy) == 2


@pytest.mark.parametrize(
    ("address", "text"), [(0, "00000"), (0x0A, "0000A"), (0xFFFFF, "FFFFF")]
)
def test_address_format(address, text):
    assert format_address(address) == text


def test_address_format_rejects_out_of_range():
    with pytest.raises(ContractError, match="address"):
        format_address(0x100000)
