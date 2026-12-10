"""Test the syntax and resource limits of RF Hub YAML definitions."""

import pytest

from custom_components.rf_hub.yaml_reader import (
    YamlError,
    YamlLimits,
    read_yaml,
)


def test_reader_loads_only_document_scalar_types():
    text = """
# Definitions are ordinary YAML data.
items: [0, -12, +7, 2.5, 1e3, -.5, 3., true, false, null]
strings: ["true", 'null', "12", "1e3", "00123", 00123, 0x01234,
          2026-12-10, yes, on, True, "", .inf, .nan, "1.0"]
nested:
  "true": pré
  lines: |
    keep
    text
"""
    assert read_yaml(text.encode()) == {
        "items": [0, -12, 7, 2.5, 1000.0, -0.5, 3.0, True, False, None],
        "strings": [
            "true",
            "null",
            "12",
            "1e3",
            "00123",
            "00123",
            "0x01234",
            "2026-12-10",
            "yes",
            "on",
            "True",
            "",
            ".inf",
            ".nan",
            "1.0",
        ],
        "nested": {"true": "pré", "lines": "keep\ntext\n"},
    }
    assert [type(value) for value in read_yaml(text)["items"]] == [
        int,
        int,
        int,
        float,
        float,
        float,
        float,
        bool,
        bool,
        type(None),
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "one YAML document"),
        (" # comment only", "one YAML document"),
        ("---\n", "mapping at the root"),
        ("[1, 2]", "mapping at the root"),
        ("a: 1\na: 2", "duplicate key"),
        ('a: 1\n"a": 2', "duplicate key"),
        (r'{a: {test: 1, "te\u0073t": 2}}', "duplicate key"),
        ("a: !!str test", "explicit tags"),
        ("a: ! [test]", "explicit tags"),
        ("a: !device {test: 1}", "explicit tags"),
        ("a: &name test", "anchors"),
        ("a: &name {test: 1}", "anchors"),
        ("a: *name", "aliases"),
        ("a: {<<: {b: 1}}", "merge keys"),
        ('a: {"<<": {b: 1}}', "merge keys"),
        ("a: 1\n---\nb: 2", "exactly one document"),
        ("a: 1\n---\n", "exactly one document"),
        ("true: 1", "keys must be strings"),
        ("? [complex, key]\n: 1", "keys must be strings"),
        ("a:", "use null"),
        ("a: 1e999", "floating-point values must be finite"),
        (r'a: "\U00110000"', "invalid Unicode character escape"),
        (r'a: "\UFFFFFFFF"', "invalid Unicode character escape"),
        (r'a: "\uD800"', "invalid Unicode character escape"),
        (b"a: \xff", "valid UTF-8"),
        (b"\xff\xfea\x00:\x00 \x001\x00", "valid UTF-8"),
        ("a: [1", "expected"),
    ],
)
def test_reader_rejects_unsupported_yaml(text, message):
    with pytest.raises(YamlError, match=message):
        read_yaml(text)


@pytest.mark.parametrize(
    ("limit", "text", "overflow", "error"),
    [
        ("max_bytes", "x: é" + " " * (256 * 1024 - 5), " ", "UTF-8 bytes"),
        ("max_depth", "x: " + "[" * 14 + "0" + "]" * 14, "", "depth"),
        ("max_nodes", "x: [" + ", ".join("0" for _ in range(9_997)) + "]", "", "nodes"),
        ("max_scalar_chars", "x: " + "s" * 4_096, "s", "characters"),
    ],
    ids=["bytes", "depth", "nodes", "scalar"],
)
def test_default_limits_at_boundary_and_above(limit, text, overflow, error):
    limits = YamlLimits()
    assert read_yaml(text, limits=limits)
    if limit == "max_depth":
        invalid = text.replace("0", "[0]")
    elif limit == "max_nodes":
        invalid = text[:-1] + ", 0]"
    else:
        invalid = text + overflow
    with pytest.raises(YamlError, match=error):
        read_yaml(invalid, limits=limits)


def test_caller_can_limit_size_further():
    limits = YamlLimits(max_bytes=5)
    assert read_yaml("x: é", limits=limits) == {"x": "é"}
    with pytest.raises(YamlError, match="5 UTF-8 bytes"):
        read_yaml("x: é ", limits=limits)


def test_caller_cannot_raise_builtin_limits():
    with pytest.raises(ValueError, match="max_depth"):
        YamlLimits(max_depth=17)


def test_coordinates_identify_duplicate_key():
    with pytest.raises(YamlError) as caught:
        read_yaml("a:\n  key: 1\n  'key': 2\n", source="device.yaml")
    error = caught.value
    assert (error.source, error.line, error.column) == ("device.yaml", 3, 3)
    assert str(error) == "device.yaml:3:3: duplicate key 'key'"


def test_reader_can_return_schema_locations_without_changing_values():
    locations = {}
    expected = {"actions": [{"command": 12}]}
    assert read_yaml("actions:\n  - command: 12", locations=locations) == expected
    assert locations == {
        (): (1, 1),
        ("actions",): (2, 3),
        ("actions", 0): (2, 5),
        ("actions", 0, "command"): (2, 14),
    }


def test_reader_does_not_publish_locations_on_failure():
    locations = {}
    with pytest.raises(YamlError, match="duplicate key"):
        read_yaml("a: 1\na: 2", locations=locations)
    assert locations == {}
