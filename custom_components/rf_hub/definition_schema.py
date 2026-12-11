"""Shared validation for YAML and manually entered definitions."""

import re
from collections.abc import Iterable, Mapping
from typing import cast

from .contracts import ContractError, DefinitionRef, Effect, Scalar
from .yaml_reader import YamlLimits, YamlLocations, read_yaml

type Path = tuple[str | int, ...]
_ID = re.compile(r"[a-z][a-z0-9_.-]*")
_DEFAULT_YAML_LIMITS = YamlLimits()


class ProfileError(ValueError):
    """The profile document does not satisfy its schema."""


class DefinitionReferenceError(ValueError):
    """A definition reference cannot be resolved or is incompatible."""


class Schema:
    def __init__(self, source: str, locations: Mapping[Path, tuple[int, int]]) -> None:
        self.source = source
        self.locations = locations
        self.definition = ""

    def error(
        self, path: Path, message: str, error_type: type[ValueError] = ProfileError
    ) -> ValueError:
        location_path = path
        while location_path and location_path not in self.locations:
            location_path = location_path[:-1]
        position = self.locations.get(location_path)
        location = self.source
        if position:
            location = f"{location}:{position[0]}:{position[1]}"
        field = ".".join(map(str, path)) or "<root>"
        return error_type(f"{location}: {self.definition}{field}: {message}")

    def mapping(
        self,
        value: object,
        path: Path,
        *,
        keys: Iterable[str] | None = None,
        optional_keys: Iterable[str] = (),
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise self.error(path, "expected a mapping")
        if any(not isinstance(name, str) for name in value):
            raise self.error(path, "expected string keys")
        if keys is not None:
            expected = set(keys)
            for name in sorted(value.keys() - expected - set(optional_keys)):
                raise self.error((*path, name), "unknown field")
            for name in sorted(expected - value.keys()):
                raise self.error((*path, name), "required field")
        return value

    def sequence(self, value: object, path: Path) -> list[object]:
        if not isinstance(value, list):
            raise self.error(path, "expected a list")
        return value

    def identifier(self, value: object, path: Path) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise self.error(path, "expected an identifier matching [a-z][a-z0-9_.-]*")
        return value

    def identifiers(self, value: object, path: Path) -> tuple[str, ...]:
        entries = self.sequence(value, path)
        result = tuple(
            self.identifier(item, (*path, index)) for index, item in enumerate(entries)
        )
        if len(result) != len(set(result)):
            raise self.error(path, "duplicate identifier")
        return result

    def integer(
        self, value: object, path: Path, lower: int, upper: int | None = None
    ) -> int:
        if (
            type(value) is not int
            or value < lower
            or (upper is not None and value > upper)
        ):
            bounds = f"in {lower}..{upper}" if upper is not None else f">= {lower}"
            raise self.error(path, f"expected an integer {bounds}")
        return value

    def reference(self, value: object, path: Path) -> DefinitionRef:
        mapping = self.mapping(value, path, keys=("id", "revision"))
        return DefinitionRef(
            self.identifier(mapping["id"], (*path, "id")),
            self.integer(mapping["revision"], (*path, "revision"), 1),
        )

    def effect(self, value: object, path: Path, *, allow_extra: bool = False) -> Effect:
        changes: dict[str, Scalar] = {}
        for name, field in self.mapping(value, path).items():
            match name:
                case "percentage":
                    changes[name] = self.integer(field, (*path, name), 0, 100)
                case "last_speed":
                    changes[name] = self.integer(field, (*path, name), 1)
                case "current_direction":
                    if not isinstance(field, str) or field not in (
                        "forward",
                        "reverse",
                    ):
                        raise self.error((*path, name), "expected forward or reverse")
                    changes[name] = field
                case _:
                    if not allow_extra:
                        raise self.error((*path, name), "unknown state field")
                    changes[name] = cast(Scalar, field)
        try:
            return Effect(changes)
        except ContractError as err:
            name = err.field.removeprefix("changes.")
            raise self.error((*path, name), str(err)) from err


def read_definition(
    data: str | bytes | Mapping[str, object],
    *,
    source: str,
    limits: YamlLimits = _DEFAULT_YAML_LIMITS,
) -> tuple[dict[str, object], DefinitionRef, Schema]:
    locations: YamlLocations = {}
    schema = Schema(source, locations)
    document = (
        dict(data)
        if isinstance(data, Mapping)
        else read_yaml(data, source=source, limits=limits, locations=locations)
    )
    document = schema.mapping(document, ())
    identifier = schema.identifier(document.get("id"), ("id",))
    schema.definition = f"{identifier} "
    revision = schema.integer(document.get("revision"), ("revision",), 1)
    schema.definition = f"{identifier}@{revision} "
    return document, DefinitionRef(identifier, revision), schema
