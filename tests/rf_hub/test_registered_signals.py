"""Synthetic waveform vectors and matching rules for registered signals."""

from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.rf_hub.contracts import DefinitionRef, RxSignal, TxSignal
from custom_components.rf_hub.profile import DefinitionRegistry, load_signal_profile
from custom_components.rf_hub.registered_signals import load_signal
from custom_components.rf_hub.yaml_reader import read_yaml

FIXTURES = Path(__file__).parents[1] / "fixtures"
RAW = (203, -710, 301, -1650)
ZERO = (170, -670)
ONE = (760, -190)
FIXED = ZERO + ZERO + ONE + ZERO
FREQUENCY = 433_920_000


@pytest.fixture
def raw_document():
    return read_yaml((FIXTURES / "stage07_synthetic_raw.yaml").read_bytes())


@pytest.fixture
def fixed_document():
    return read_yaml((FIXTURES / "stage07_synthetic_fixed.yaml").read_bytes())


@pytest.mark.parametrize(
    ("strategy", "timings", "frames"), [("raw", RAW, 3), ("fixed", FIXED, 2)]
)
def test_signal_generation_from_yaml_and_form(strategy, timings, frames):
    path = FIXTURES / f"stage07_synthetic_{strategy}.yaml"
    yaml_definition = load_signal(path.read_bytes(), source=str(path))
    form_definition = load_signal(read_yaml(path.read_bytes()), source="form")
    assert yaml_definition == form_definition
    assert yaml_definition.ref == DefinitionRef(f"synthetic.{strategy}", 1)
    assert yaml_definition.tx_signal() == TxSignal("OOK", FREQUENCY, timings, frames)


def test_profile_from_yaml_and_form_resolves_exact_revision(fixed_document):
    path = FIXTURES / "stage07_synthetic_profile.yaml"
    signals = DefinitionRegistry(
        [load_signal(fixed_document), load_signal(fixed_document | {"revision": 2})]
    )
    profile = load_signal_profile(path.read_bytes(), signals, source=str(path))
    assert profile == load_signal_profile(
        read_yaml(path.read_bytes()), signals, source="form"
    )
    with pytest.raises(ValueError, match=r"actions\.activate\.tx\.signal") as error:
        load_signal_profile(
            path.read_bytes(),
            DefinitionRegistry([load_signal(fixed_document | {"revision": 2})]),
            source=str(path),
        )
    assert str(path) in str(error.value)


def test_registered_profile_validates_effects_against_fan_schema(raw_document):
    off = load_signal(raw_document | {"id": "synthetic.fan-off"})
    speed = load_signal(
        raw_document | {"id": "synthetic.fan-speed", "timings_us": [420, -888]}
    )
    signals = DefinitionRegistry([off, speed])
    speed_effect = {"percentage": 100, "last_speed": 1}
    document = {
        "schema_version": 1,
        "id": "synthetic.fan",
        "revision": 1,
        "strategy": "raw",
        "capabilities": ["tx", "rx"],
        "actions": {
            "off": {
                "tx": {
                    "signal": {"id": off.ref.id, "revision": 1},
                    "effect": {"percentage": 0},
                }
            },
            "speed": {
                "tx": {
                    "signal": {"id": speed.ref.id, "revision": 1},
                    "effect": dict(speed_effect),
                },
                "rx": {
                    "signal": {"id": speed.ref.id, "revision": 1},
                    "effect": dict(speed_effect),
                },
            },
        },
        "entities": {
            "fan": {
                "platform": "fan",
                "off_action": "off",
                "speed_actions": ["speed"],
                "direction_actions": {},
            }
        },
    }
    profile = load_signal_profile(document, signals)
    assert profile.entities["fan"].speed_actions == ("speed",)

    for direction, field, value in (
        ("tx", "percentage", 101),
        ("tx", "last_speed", True),
        ("rx", "last_speed", 2),
    ):
        action = document["actions"]["speed"][direction]
        action["effect"][field] = value
        with pytest.raises(
            ValueError, match=rf"actions\.speed\.{direction}\.effect\.{field}"
        ):
            load_signal_profile(document, signals)
        action["effect"][field] = speed_effect[field]


@pytest.mark.parametrize(
    ("timings", "matches"),
    [
        (RAW, True),
        ((178, -639, 271, -1485), True),
        ((228, -781, 331, -1815), True),
        ((177, -710, 301, -1650), False),
        ((229, -710, 301, -1650), False),
        ((203, -638, 301, -1650), False),
        ((203, -782, 301, -1650), False),
        ((0, -710, 301, -1650), False),
        ((-203, -710, 301, -1650), False),
        (RAW[:-1], False),
        (RAW * 2, False),
    ],
)
def test_raw_tolerance_and_matching(raw_document, timings, matches):
    result = load_signal(raw_document).match(RxSignal("rx", timings))
    assert (result is not None) is matches


def test_zero_tolerance_matches_exact_raw(raw_document):
    signal = load_signal(raw_document | {"tolerance_us": 0, "tolerance_pct": 0})
    assert signal.match(RxSignal("rx", RAW)) is not None
    assert signal.match(RxSignal("rx", (204, *RAW[1:]))) is None


def test_radio_metadata_and_strict_scalar_types(raw_document):
    signal = load_signal(
        raw_document | {"required_metadata": {"channel": 1, "tag": None}}
    )
    event = RxSignal(
        "rx", RAW, FREQUENCY, "OOK", {"channel": 1, "tag": None, "extra": 9}
    )
    assert signal.match(event) is not None
    assert signal.match(replace(event, frequency_hz=None, modulation=None)) is not None
    assert signal.match(replace(event, frequency_hz=FREQUENCY + 1)) is None
    assert signal.match(replace(event, modulation="FSK")) is None
    assert signal.match(replace(event, metadata={"channel": True, "tag": None})) is None
    assert signal.match(replace(event, metadata={"channel": 1})) is None


def test_exact_and_masked_fixed_matching_checks_every_pair(fixed_document):
    signal = load_signal(fixed_document)
    assert signal.match(RxSignal("rx", FIXED)) == (2,)
    alternative = ZERO + ZERO + ONE + ONE
    assert signal.match(RxSignal("rx", alternative)) == (3,)
    assert signal.match(RxSignal("rx", ZERO * 4)) is None
    assert signal.match(RxSignal("rx", FIXED[:-2] + (500, -500))) is None
    assert signal.match(RxSignal("rx", FIXED[:-1])) is None

    exact = dict(fixed_document, comparison="exact")
    del exact["mask"]
    signal = load_signal(exact)
    assert signal.match(RxSignal("rx", FIXED)) == (2,)
    assert signal.match(RxSignal("rx", alternative)) is None
    for mark in (153, 187):
        assert signal.match(RxSignal("rx", (mark, *FIXED[1:]))) == (2,)
    for mark in (152, 188):
        assert signal.match(RxSignal("rx", (mark, *FIXED[1:]))) is None


@pytest.mark.parametrize(
    ("patch", "field"),
    [
        ({"frequency_hz": 0}, "frequency_hz"),
        ({"frequency_hz": True}, "frequency_hz"),
        ({"modulation": "FSK"}, "modulation"),
        ({"total_frames": 0}, "total_frames"),
        ({"total_frames": 33}, "total_frames"),
        ({"tolerance_us": -1}, "tolerance_us"),
        ({"tolerance_us": 5001}, "tolerance_us"),
        ({"tolerance_pct": 31}, "tolerance_pct"),
        ({"tolerance_pct": 1.5}, "tolerance_pct"),
        ({"timings_us": []}, "timings_us"),
        ({"timings_us": [1, -1] * 256 + [1]}, "timings_us"),
        ({"timings_us": [1, 0]}, "timings_us"),
        ({"timings_us": [-1, 1]}, "timings_us"),
        ({"timings_us": [1, 1]}, "timings_us"),
        ({"timings_us": [100001]}, "timings_us"),
        ({"timings_us": [100000, -100000] * 3}, "timings_us"),
        ({"total_frames": 21, "timings_us": [50000, -50000]}, "total_frames"),
    ],
)
def test_invalid_raw_definition_names_offending_field(raw_document, patch, field):
    with pytest.raises(ValueError, match=field):
        load_signal(raw_document | patch)


@pytest.mark.parametrize(
    ("timings", "frames"),
    [
        ([1], 1),
        ([1, -1] * 256, 32),
        ([100000, -100000, 100000, -100000, 100000], 4),
    ],
)
def test_raw_accepts_inclusive_definition_limits(raw_document, timings, frames):
    tx = load_signal(
        raw_document | {"timings_us": timings, "total_frames": frames}
    ).tx_signal()
    assert tx.timings_us == tuple(timings)
    assert tx.total_frames == frames


@pytest.mark.parametrize(
    ("patch", "field"),
    [
        ({"code": 10}, "code"),
        ({"code": "0012"}, "code"),
        ({"code": "0" * 65}, "code"),
        ({"mask": ""}, "mask"),
        ({"mask": "111"}, "mask"),
        ({"mask": "0000"}, "mask"),
        ({"mask": "11X0"}, "mask"),
        ({"comparison": "exact"}, "mask"),
        ({"encoding": {"zero_us": [100, -100], "one_us": [120, -100]}}, "encoding"),
        ({"encoding": {"zero_us": [100, -100], "one_us": [100, 100]}}, "encoding"),
    ],
)
def test_invalid_fixed_definition_names_offending_field(fixed_document, patch, field):
    with pytest.raises(ValueError, match=field):
        load_signal(fixed_document | patch)


def test_overlap_uses_intervals_metadata_and_fixed_alternatives(
    raw_document, fixed_document
):
    raw = load_signal(raw_document | {"tolerance_us": 10, "tolerance_pct": 0})
    touches = raw_document | {
        "timings_us": [223, *RAW[1:]],
        "tolerance_us": 10,
        "tolerance_pct": 0,
    }
    assert raw.overlaps(load_signal(touches))
    assert not raw.overlaps(load_signal(touches | {"timings_us": [224, *RAW[1:]]}))
    assert not raw.overlaps(load_signal(touches | {"frequency_hz": FREQUENCY + 1}))
    channel_one = load_signal(raw_document | {"required_metadata": {"channel": 1}})
    channel_two = load_signal(raw_document | {"required_metadata": {"channel": 2}})
    assert not channel_one.overlaps(channel_two)

    fixed = load_signal(fixed_document)
    alternative = load_signal(
        raw_document | {"timings_us": list(ZERO + ZERO + ONE + ONE)}
    )
    unrelated = load_signal(raw_document | {"timings_us": list(ONE + ZERO + ONE + ONE)})
    assert fixed.overlaps(alternative)
    assert alternative.overlaps(fixed)
    assert not fixed.overlaps(unrelated)
    assert fixed.overlaps(load_signal(fixed_document | {"code": "0011"}))
    assert not fixed.overlaps(load_signal(fixed_document | {"code": "1010"}))
