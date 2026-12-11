"""Load versioned profiles and resolve structured RF actions."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.resources import files
from types import MappingProxyType
from typing import ClassVar, Generic, Protocol, TypeVar

from .contracts import (
    Action,
    Codec,
    ContractError,
    DecodedFrame,
    DefinitionRef,
    Effect,
    Instance,
    RxSignal,
    Scalar,
    StateOrigin,
    TxSignal,
)
from .ventisol_rf32 import CODEC
from .yaml_reader import YamlLimits, YamlLocations, read_yaml

Path = tuple[str | int, ...]
_ID = re.compile(r"[a-z][a-z0-9_.-]*")
_NO_EFFECT = Effect()
_DEFAULT_YAML_LIMITS = YamlLimits()


class ProfileError(ValueError):
    """The profile document does not satisfy its schema."""


class DefinitionReferenceError(ValueError):
    """A definition reference cannot be resolved or is incompatible."""


class _Definition(Protocol):
    @property
    def ref(self) -> DefinitionRef: ...


_DefinitionT = TypeVar("_DefinitionT", bound=_Definition)


class DefinitionRegistry(Generic[_DefinitionT]):
    """Resolve definitions by exact ID and revision."""

    def __init__(self, definitions: Iterable[_DefinitionT] = ()) -> None:
        self._definitions: dict[DefinitionRef, _DefinitionT] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: _DefinitionT) -> None:
        if definition.ref in self._definitions:
            raise DefinitionReferenceError(f"duplicate definition {definition.ref!r}")
        self._definitions[definition.ref] = definition

    def resolve(self, ref: DefinitionRef) -> _DefinitionT:
        try:
            return self._definitions[ref]
        except KeyError as error:
            raise DefinitionReferenceError(f"unknown definition {ref!r}") from error


@dataclass(frozen=True)
class ProfileAction:
    command: int
    effect: Effect


@dataclass(frozen=True)
class FanEntity:
    platform: ClassVar[str] = "fan"
    off_action: str
    speed_actions: tuple[str, ...]
    direction_actions: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "direction_actions", MappingProxyType(dict(self.direction_actions))
        )


@dataclass(frozen=True)
class TimerButton:
    platform: ClassVar[str] = "button"
    action: str
    duration_hours: int


@dataclass(frozen=True)
class Profile:
    schema_version: int
    ref: DefinitionRef
    strategy: str
    codec_ref: DefinitionRef
    capabilities: frozenset[str]
    identity_fields: tuple[str, ...]
    command_field: str
    actions: Mapping[str, ProfileAction]
    rx_effects: Mapping[int, Effect]
    entities: Mapping[str, FanEntity | TimerButton]

    def __post_init__(self) -> None:
        for name in ("actions", "rx_effects", "entities"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


@dataclass(frozen=True)
class StructuredStrategy:
    """Resolve action fields and interpret frames for one profile revision."""

    profile: Profile
    codec: Codec

    def __post_init__(self) -> None:
        if (
            self.profile.strategy != "structured"
            or self.profile.codec_ref != self.codec.ref
        ):
            raise DefinitionReferenceError(
                f"{self.profile.ref!r}.protocol: incompatible codec for strategy"
            )

    def validate_instance(self, instance: Instance) -> None:
        if instance.profile != self.profile.ref:
            raise ContractError("profile", "instance and strategy revisions must match")
        if instance.tx_id is None and instance.rx_id is None:
            raise ContractError("tx_id/rx_id", "at least one radio binding is required")
        for direction, radio in (("tx", instance.tx_id), ("rx", instance.rx_id)):
            if radio is not None and direction not in self.profile.capabilities:
                raise ContractError(
                    f"{direction}_id", "direction unsupported by the profile"
                )
        if instance.identity.keys() != set(self.profile.identity_fields):
            raise ContractError(
                "identity", f"expected fields {self.profile.identity_fields}"
            )
        for name, value in instance.identity.items():
            lower, upper = self.codec.field_ranges[name]
            if type(value) is not int or not lower <= value <= upper:
                raise ContractError(
                    f"identity.{name}", f"expected integer in {lower}..{upper}"
                )

    def prepare_tx(
        self, instance: Instance, action: Action, *, counter: int | None = None
    ) -> TxSignal:
        self.validate_instance(instance)
        if instance.tx_id is None:
            raise ContractError("tx_id", "TX is not configured")
        fields = dict(instance.identity)
        fields[self.profile.command_field] = self._action(action).command
        policy = self.codec.counter_policy
        if policy is not None:
            if counter is None:
                raise ContractError(policy.field, "a counter value is required")
            fields[policy.field] = counter
        elif counter is not None:
            raise ContractError("counter", "protocol does not use a counter")
        return self.codec.encode(fields)

    def tx_effect(self, action: Action) -> Effect:
        """Return the planned TX effect for use after a successful send."""
        return self._action(action).effect

    def decode(self, event: RxSignal) -> tuple[DecodedFrame, ...]:
        if "rx" not in self.profile.capabilities:
            return ()
        return self.codec.decode(event)

    def matches(
        self, instance: Instance, frame: DecodedFrame, *, receiver_id: str | None = None
    ) -> bool:
        self.validate_instance(instance)
        return (
            (receiver_id if receiver_id is not None else instance.rx_id)
            == frame.event.receiver_id
            and frame.protocol == self.codec.ref
            and all(
                type(frame.fields.get(name)) is int and frame.fields[name] == value
                for name, value in instance.identity.items()
            )
        )

    def rx_origin(self, frame: DecodedFrame) -> StateOrigin:
        """Classify a decoded command as an observation of the remote control."""
        return StateOrigin.RX_OBSERVED

    def effect(self, frame: DecodedFrame) -> Effect:
        if "rx" not in self.profile.capabilities:
            raise ContractError("rx", "RX is not supported by the profile")
        if frame.protocol != self.codec.ref:
            raise ContractError("protocol", "frame revision does not match the profile")
        command = frame.fields.get(self.profile.command_field)
        lower, upper = self.codec.field_ranges[self.profile.command_field]
        if type(command) is not int or not lower <= command <= upper:
            raise ContractError(
                self.profile.command_field, f"expected an integer in {lower}..{upper}"
            )
        return self.profile.rx_effects.get(command, _NO_EFFECT)

    def _action(self, action: Action) -> ProfileAction:
        if action.parameters:
            raise ContractError(
                f"actions.{action.id}.parameters", "expected no parameters"
            )
        try:
            return self.profile.actions[action.id]
        except KeyError as error:
            raise ContractError(f"actions.{action.id}", "unknown action") from error


@dataclass(frozen=True)
class Catalog:
    protocols: DefinitionRegistry[Codec]
    profiles: DefinitionRegistry[Profile]

    def strategy(self, ref: DefinitionRef) -> StructuredStrategy:
        profile = self.profiles.resolve(ref)
        return StructuredStrategy(profile, self.protocols.resolve(profile.codec_ref))


def builtin_catalog() -> Catalog:
    """Load the built-in protocol and its profile resource."""
    protocols: DefinitionRegistry[Codec] = DefinitionRegistry([CODEC])
    resource = files(__package__).joinpath("profiles", "ventisol.aires.yaml")
    profile = load_profile(resource.read_bytes(), protocols, source=str(resource))
    return Catalog(protocols, DefinitionRegistry([profile]))


class _Schema:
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
        self, value: object, path: Path, *, keys: Iterable[str] | None = None
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise self.error(path, "expected a mapping")
        if keys is not None:
            expected = set(keys)
            for name in sorted(value.keys() - expected):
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

    def effect(self, value: object, path: Path) -> Effect:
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
                    raise self.error((*path, name), "unknown state field")
        return Effect(changes)


def load_profile(
    data: str | bytes,
    protocols: DefinitionRegistry[Codec],
    *,
    source: str = "<profile>",
    limits: YamlLimits = _DEFAULT_YAML_LIMITS,
) -> Profile:
    """Parse and validate a structured profile document against known protocols."""
    locations: YamlLocations = {}
    document = read_yaml(data, source=source, limits=limits, locations=locations)
    schema = _Schema(source, locations)
    profile_id = schema.identifier(document.get("id"), ("id",))
    schema.definition = f"{profile_id} "
    revision = schema.integer(document.get("revision"), ("revision",), 1)
    schema.definition = f"{profile_id}@{revision} "
    data_map = schema.mapping(
        document,
        (),
        keys=(
            "schema_version",
            "id",
            "revision",
            "strategy",
            "protocol",
            "capabilities",
            "identity_fields",
            "command_field",
            "actions",
            "rx_effects",
            "entities",
        ),
    )
    version = schema.integer(data_map["schema_version"], ("schema_version",), 1, 1)
    strategy = schema.identifier(data_map["strategy"], ("strategy",))
    if strategy != "structured":
        raise schema.error(("strategy",), "only the structured strategy is supported")
    codec_ref = schema.reference(data_map["protocol"], ("protocol",))
    try:
        codec = protocols.resolve(codec_ref)
    except DefinitionReferenceError as error:
        raise schema.error(
            ("protocol",), str(error), DefinitionReferenceError
        ) from error

    capabilities = frozenset(
        schema.identifiers(data_map["capabilities"], ("capabilities",))
    )
    if not capabilities or not capabilities <= {"tx", "rx"}:
        raise schema.error(("capabilities",), "expected at least one of tx or rx")

    identity = schema.identifiers(data_map["identity_fields"], ("identity_fields",))
    command_field = schema.identifier(data_map["command_field"], ("command_field",))
    _validate_fields(
        schema, codec, identity, command_field, has_tx="tx" in capabilities
    )

    bounds = codec.field_ranges[command_field]
    actions = _load_actions(schema, data_map["actions"], bounds)
    if bool(actions) != ("tx" in capabilities):
        raise schema.error(
            ("actions",), "TX actions must be defined exactly when TX is enabled"
        )
    rx_effects = _load_rx_effects(schema, data_map["rx_effects"], bounds)
    if rx_effects and "rx" not in capabilities:
        raise schema.error(("rx_effects",), "RX effects require RX capability")
    entities = _load_entities(schema, data_map["entities"], actions, rx_effects)
    _validate_effect_speeds(schema, entities, actions, rx_effects)

    return Profile(
        version,
        DefinitionRef(profile_id, revision),
        strategy,
        codec_ref,
        capabilities,
        identity,
        command_field,
        actions,
        rx_effects,
        entities,
    )


def _validate_fields(
    schema: _Schema,
    codec: Codec,
    identity: tuple[str, ...],
    command_field: str,
    *,
    has_tx: bool,
) -> None:
    if not identity:
        raise schema.error(("identity_fields",), "expected at least one identity field")
    reserved = {command_field}
    if codec.counter_policy is not None:
        if codec.counter_policy.field == command_field:
            raise schema.error(
                ("command_field",),
                "command overlaps codec counter field",
                DefinitionReferenceError,
            )
        reserved.add(codec.counter_policy.field)
    if command_field not in codec.field_ranges:
        raise schema.error(
            ("command_field",),
            f"unknown codec field {command_field!r}",
            DefinitionReferenceError,
        )
    for index, name in enumerate(identity):
        path = ("identity_fields", index)
        if name not in codec.field_ranges:
            raise schema.error(
                path, f"unknown codec field {name!r}", DefinitionReferenceError
            )
        if name in reserved:
            raise schema.error(
                path, f"overlaps reserved field {name!r}", DefinitionReferenceError
            )
    missing = codec.field_ranges.keys() - reserved - set(identity)
    if has_tx and missing:
        raise schema.error(
            ("protocol",),
            f"unmapped codec fields {sorted(missing)!r}",
            DefinitionReferenceError,
        )


def _load_actions(
    schema: _Schema, value: object, bounds: tuple[int, int]
) -> dict[str, ProfileAction]:
    path = ("actions",)
    actions: dict[str, ProfileAction] = {}
    commands: set[int] = set()
    for name, raw_entry in schema.mapping(value, path).items():
        entry_path = (*path, name)
        schema.identifier(name, entry_path)
        entry = schema.mapping(raw_entry, entry_path, keys=("command", "effect"))
        command_path = (*entry_path, "command")
        command = schema.integer(entry["command"], command_path, *bounds)
        if command in commands:
            raise schema.error(command_path, f"duplicate TX command {command}")
        commands.add(command)
        actions[name] = ProfileAction(
            command, schema.effect(entry["effect"], (*entry_path, "effect"))
        )
    return actions


def _load_rx_effects(
    schema: _Schema, value: object, bounds: tuple[int, int]
) -> dict[int, Effect]:
    path = ("rx_effects",)
    effects: dict[int, Effect] = {}
    for index, raw_entry in enumerate(schema.sequence(value, path)):
        entry_path = (*path, index)
        entry = schema.mapping(raw_entry, entry_path, keys=("command", "effect"))
        command_path = (*entry_path, "command")
        command = schema.integer(entry["command"], command_path, *bounds)
        if command in effects:
            raise schema.error(command_path, f"duplicate RX command {command}")
        effects[command] = schema.effect(entry["effect"], (*entry_path, "effect"))
    return effects


def _action_reference(
    schema: _Schema, actions: Mapping[str, ProfileAction], value: object, path: Path
) -> str:
    name = schema.identifier(value, path)
    if name not in actions:
        raise schema.error(path, f"unknown action {name!r}", DefinitionReferenceError)
    return name


def _load_entities(
    schema: _Schema,
    value: object,
    actions: Mapping[str, ProfileAction],
    rx_effects: Mapping[int, Effect],
) -> dict[str, FanEntity | TimerButton]:
    path = ("entities",)
    entities: dict[str, FanEntity | TimerButton] = {}
    timer_durations: dict[str, int] = {}
    for name, raw_entry in schema.mapping(value, path).items():
        entry_path = (*path, name)
        schema.identifier(name, entry_path)
        entry = schema.mapping(raw_entry, entry_path)
        match entry.get("platform"):
            case "fan":
                entities[name] = _load_fan(schema, entry, entry_path, actions)
            case "button":
                schema.mapping(
                    entry, entry_path, keys=("platform", "action", "duration_hours")
                )
                action_path = (*entry_path, "action")
                action = _action_reference(
                    schema, actions, entry["action"], action_path
                )
                duration_path = (*entry_path, "duration_hours")
                duration = schema.integer(entry["duration_hours"], duration_path, 1)
                definition = actions[action]
                if definition.effect.changes:
                    raise schema.error(
                        action_path, "timer action must have an empty state effect"
                    )
                if rx_effects.get(definition.command, _NO_EFFECT).changes:
                    raise schema.error(
                        action_path,
                        "matching RX command must have an empty timer effect",
                    )
                if timer_durations.setdefault(action, duration) != duration:
                    raise schema.error(
                        duration_path, "timer action already has a different duration"
                    )
                entities[name] = TimerButton(action, duration)
            case _:
                raise schema.error((*entry_path, "platform"), "expected fan or button")
    return entities


def _load_fan(
    schema: _Schema,
    entry: dict[str, object],
    path: Path,
    actions: Mapping[str, ProfileAction],
) -> FanEntity:
    schema.mapping(
        entry,
        path,
        keys=("platform", "off_action", "speed_actions", "direction_actions"),
    )
    off_path = (*path, "off_action")
    off = _action_reference(schema, actions, entry["off_action"], off_path)
    if actions[off].effect.changes != {"percentage": 0}:
        raise schema.error(off_path, "off action must set percentage to zero")

    speed_path = (*path, "speed_actions")
    speeds = schema.identifiers(entry["speed_actions"], speed_path)
    if not speeds:
        raise schema.error(speed_path, "expected at least one speed action")
    previous = 0
    for index, speed in enumerate(speeds, start=1):
        item_path = (*speed_path, index - 1)
        _action_reference(schema, actions, speed, item_path)
        effect = actions[speed].effect.changes
        percentage = effect.get("percentage")
        if (
            type(percentage) is not int
            or percentage <= previous
            or effect.keys() != {"percentage", "last_speed"}
            or effect.get("last_speed") != index
        ):
            raise schema.error(
                item_path,
                "speed action must increase percentage and set its speed index",
            )
        previous = percentage

    direction_path = (*path, "direction_actions")
    directions: dict[str, str] = {}
    for direction, action in schema.mapping(
        entry["direction_actions"], direction_path
    ).items():
        item_path = (*direction_path, direction)
        if direction not in ("forward", "reverse"):
            raise schema.error(item_path, "expected forward or reverse")
        action = _action_reference(schema, actions, action, item_path)
        if actions[action].effect.changes != {"current_direction": direction}:
            raise schema.error(
                item_path, "direction action must set only the declared direction"
            )
        directions[direction] = action
    return FanEntity(off, speeds, directions)


def _validate_effect_speeds(
    schema: _Schema,
    entities: Mapping[str, FanEntity | TimerButton],
    actions: Mapping[str, ProfileAction],
    rx_effects: Mapping[int, Effect],
) -> None:
    speed_counts = [
        len(entity.speed_actions)
        for entity in entities.values()
        if isinstance(entity, FanEntity)
    ]
    if not speed_counts:
        return
    maximum = min(speed_counts)
    for name, action in actions.items():
        if "last_speed" in action.effect.changes:
            schema.integer(
                action.effect.changes["last_speed"],
                ("actions", name, "effect", "last_speed"),
                1,
                maximum,
            )
    for index, effect in enumerate(rx_effects.values()):
        if "last_speed" in effect.changes:
            schema.integer(
                effect.changes["last_speed"],
                ("rx_effects", index, "effect", "last_speed"),
                1,
                maximum,
            )
