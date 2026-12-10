"""Read an RF Hub definition as bounded data, with explicit scalar resolution."""

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, fields
from typing import ClassVar

import yaml
from yaml.error import Mark
from yaml.events import (
    AliasEvent,
    DocumentStartEvent,
    Event,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
)
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

type YamlPath = tuple[str | int, ...]
type YamlLocations = dict[YamlPath, tuple[int, int]]
type YamlScalar = str | int | float | bool | None
type YamlValue = YamlScalar | list[YamlValue] | dict[str, YamlValue]

_INTEGER = re.compile(r"[+-]?(?:0|[1-9][0-9]*)")
_FLOAT = re.compile(
    r"[+-]?(?:(?:(?:0|[1-9][0-9]*)\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    r"|(?:0|[1-9][0-9]*)[eE][+-]?[0-9]+)"
)
_SURROGATE = re.compile(r"[\ud800-\udfff]")


class YamlError(ValueError):
    """A YAML input error with a source and optional one-based coordinates."""

    def __init__(self, source: str, message: str, mark: Mark | None = None) -> None:
        self.source = source
        self.line = mark.line + 1 if mark else None
        self.column = mark.column + 1 if mark else None
        location = f"{source}:{self.line}:{self.column}" if mark else source
        super().__init__(f"{location}: {message}")


@dataclass(frozen=True, slots=True)
class YamlLimits:
    """Maximum input size and complexity. Callers may choose smaller values."""

    max_bytes: int = 256 * 1024
    max_depth: int = 16
    max_nodes: int = 10_000
    max_scalar_chars: int = 4_096

    def __post_init__(self) -> None:
        for limit in fields(self):
            value = getattr(self, limit.name)
            if type(value) is not int or not 1 <= value <= limit.default:
                raise ValueError(f"{limit.name} must be between 1 and {limit.default}")


class _DefinitionLoader(yaml.SafeLoader):
    """Leave scalar interpretation to the definition grammar."""

    yaml_implicit_resolvers: ClassVar[
        dict[str | None, list[tuple[str, re.Pattern]]]
    ] = {}


def read_yaml(
    data: str | bytes,
    *,
    source: str = "<yaml>",
    limits: YamlLimits = YamlLimits(),
    locations: YamlLocations | None = None,
) -> dict[str, YamlValue]:
    """Read one mapping and optionally record the positions of its values.

    Positions are keyed by tuples of mapping keys and sequence indices, with
    the empty tuple denoting the root. The caller's map is updated on success.
    """
    if not isinstance(data, (str, bytes)):
        raise YamlError(source, "expected text or UTF-8 bytes")

    # Every encoded code point occupies at least one byte.
    if len(data) > limits.max_bytes:
        raise YamlError(source, f"input exceeds {limits.max_bytes} UTF-8 bytes")
    try:
        encoded = data.encode("utf-8") if isinstance(data, str) else data
        if len(encoded) > limits.max_bytes:
            raise YamlError(source, f"input exceeds {limits.max_bytes} UTF-8 bytes")
        document = encoded.decode("utf-8")
    except UnicodeError as err:
        raise YamlError(source, "input must be valid UTF-8") from err

    try:
        _check_events(document, source, limits)
        root = yaml.compose(document, Loader=_DefinitionLoader)
    except yaml.YAMLError as err:
        mark = getattr(err, "problem_mark", None)
        problem = getattr(err, "problem", None) or str(err)
        raise YamlError(source, problem, mark) from err

    if not isinstance(root, MappingNode):
        mark = root.start_mark if root is not None else None
        raise YamlError(source, "expected a mapping at the root", mark)
    positions: YamlLocations = {}
    result = _load_mapping(root, source, (), positions)
    if locations is not None:
        locations.update(positions)
    return result


def _check_events(document: str, source: str, limits: YamlLimits) -> None:
    loader = _DefinitionLoader(document)
    try:
        _check_document(loader, source, limits)
    finally:
        loader.dispose()


def _check_document(loader: _DefinitionLoader, source: str, limits: YamlLimits) -> None:
    depth = nodes = documents = 0
    container_starts = (MappingStartEvent, SequenceStartEvent)
    for event in _events(loader, source):
        mark = event.start_mark
        if isinstance(event, DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise YamlError(source, "expected exactly one document", mark)
        if isinstance(event, AliasEvent):
            raise YamlError(source, "aliases are forbidden", mark)
        if isinstance(event, (ScalarEvent, *container_starts)):
            if event.anchor is not None:
                raise YamlError(source, "anchors are forbidden", mark)
            if event.tag is not None:
                raise YamlError(source, "explicit tags are forbidden", mark)
            nodes += 1
            if nodes > limits.max_nodes:
                raise YamlError(source, f"input exceeds {limits.max_nodes} nodes", mark)
            if depth + 1 > limits.max_depth:
                raise YamlError(source, f"input exceeds depth {limits.max_depth}", mark)
        if isinstance(event, container_starts):
            depth += 1
        if isinstance(event, (MappingEndEvent, SequenceEndEvent)):
            depth -= 1
        if isinstance(event, ScalarEvent):
            if len(event.value) > limits.max_scalar_chars:
                raise YamlError(
                    source, f"scalar exceeds {limits.max_scalar_chars} characters", mark
                )
            if _SURROGATE.search(event.value):
                raise YamlError(source, "invalid Unicode character escape", mark)
    if documents == 0:
        raise YamlError(source, "expected one YAML document")


def _events(loader: _DefinitionLoader, source: str) -> Iterator[Event]:
    try:
        yield from iter(loader.get_event, None)
    except (ValueError, OverflowError) as err:
        # The PyYAML scanner calls chr() directly for double-quoted escapes.
        raise YamlError(
            source, "invalid Unicode character escape", loader.get_mark()
        ) from err


def _load_node(
    node: Node, source: str, path: YamlPath, positions: YamlLocations
) -> YamlValue:
    if isinstance(node, MappingNode):
        return _load_mapping(node, source, path, positions)
    positions[path] = (node.start_mark.line + 1, node.start_mark.column + 1)
    if isinstance(node, ScalarNode):
        return _load_scalar(node, source)
    assert isinstance(node, SequenceNode)
    return [
        _load_node(item, source, (*path, index), positions)
        for index, item in enumerate(node.value)
    ]


def _load_mapping(
    node: MappingNode, source: str, path: YamlPath, positions: YamlLocations
) -> dict[str, YamlValue]:
    positions[path] = (node.start_mark.line + 1, node.start_mark.column + 1)
    result: dict[str, YamlValue] = {}
    for key_node, value_node in node.value:
        if not isinstance(key_node, ScalarNode):
            raise YamlError(source, "mapping keys must be strings", key_node.start_mark)
        key = _load_scalar(key_node, source)
        if not isinstance(key, str):
            raise YamlError(source, "mapping keys must be strings", key_node.start_mark)
        if key == "<<":
            raise YamlError(source, "merge keys are forbidden", key_node.start_mark)
        if key in result:
            raise YamlError(source, f"duplicate key {key!r}", key_node.start_mark)
        result[key] = _load_node(value_node, source, (*path, key), positions)
    return result


def _load_scalar(node: ScalarNode, source: str) -> YamlScalar:
    value = node.value
    if node.style is not None:
        return value
    if not value:
        raise YamlError(source, 'expected a value; use null or ""', node.start_mark)
    if value == "null":
        return None
    if value in ("true", "false"):
        return value == "true"
    if _INTEGER.fullmatch(value):
        try:
            return int(value)
        except ValueError as err:
            raise YamlError(
                source, "integer exceeds the runtime limit", node.start_mark
            ) from err
    if _FLOAT.fullmatch(value):
        number = float(value)
        if not math.isfinite(number):
            raise YamlError(
                source, "floating-point values must be finite", node.start_mark
            )
        return number
    return value
