"""Load versioned profiles and resolve structured RF actions."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from itertools import chain
from types import MappingProxyType
from typing import ClassVar, Generic, Protocol, TypeVar

from .contracts import (
    Action,
    Codec,
    ContractError,
    CounterPolicy,
    DecodedFrame,
    DefinitionRef,
    Effect,
    IdentificationStrategy,
    IdentityInput,
    Instance,
    RxSignal,
    Scalar,
    StateOrigin,
    TxSignal,
)
from .definition_schema import (
    DefinitionReferenceError,
    Path,
    ProfileError,
    Schema,
    read_definition,
)
from .registered_signals import SignalDefinition
from .ventisol_rf32 import ADDRESS_INPUT, CODEC, identification_for
from .yaml_reader import YamlLimits

_NO_EFFECT = Effect()
_DEFAULT_YAML_LIMITS = YamlLimits()
__all__ = (
    "Catalog",
    "DefinitionReferenceError",
    "DefinitionRegistry",
    "FanEntity",
    "Profile",
    "ProfileAction",
    "ProfileError",
    "SignalAction",
    "SignalProfile",
    "SignalStrategy",
    "StructuredStrategy",
    "TimerButton",
    "builtin_catalog",
    "load_profile",
    "load_signal_profile",
)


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
    identification: IdentificationStrategy | None = None
    identity_inputs: Mapping[str, IdentityInput] = field(default_factory=dict)
    synchronize_remote: bool = False

    def __post_init__(self) -> None:
        if (
            self.profile.strategy != "structured"
            or self.profile.codec_ref != self.codec.ref
        ):
            raise DefinitionReferenceError(
                f"{self.profile.ref!r}.protocol: incompatible codec for strategy"
            )

    @property
    def rx_ref(self) -> DefinitionRef:
        return self.codec.ref

    @property
    def counter_policy(self) -> CounterPolicy | None:
        return self.codec.counter_policy

    @property
    def frequency_hz(self) -> int:
        return self.codec.frequency_hz

    @property
    def modulation(self) -> str:
        return self.codec.modulation

    @property
    def supports_sync(self) -> bool:
        """Whether an optional receiver can track the physical remote state."""
        return self.synchronize_remote and {"tx", "rx"} <= self.profile.capabilities

    @property
    def test_action(self) -> Action | None:
        """Return the safe, protocol-defined test action when available."""
        if self.identification is None or "tx" not in self.profile.capabilities:
            return None
        action = self.identification.test_action
        return action if action.id in self.profile.actions else None

    def parse_identity(self, name: str, text: str) -> int:
        """Parse wizard text using the protocol format and the codec's range."""
        if name not in self.profile.identity_fields:
            raise ContractError(name, "unknown identity field")
        input_format = self.identity_inputs.get(name)
        try:
            value = input_format.parse(text) if input_format else int(text.strip(), 10)
        except ValueError as error:
            raise ContractError(name, "invalid identity value") from error
        return self._identity_value(name, value)

    def format_identity_field(self, name: str, value: Scalar) -> str:
        """Render a validated identity value in its protocol's canonical format."""
        value = self._identity_value(name, value)
        input_format = self.identity_inputs.get(name)
        return input_format.format(value) if input_format else str(value)

    def identity_example(self, name: str) -> str | None:
        input_format = self.identity_inputs.get(name)
        return input_format.example if input_format else None

    def identity_description_key(self, name: str) -> str:
        input_format = self.identity_inputs.get(name)
        return input_format.description_key if input_format else "decimal"

    def identity_key(self, identity: Mapping[str, Scalar]) -> str:
        """Render a stable identity in profile field order."""
        if identity.keys() != set(self.profile.identity_fields):
            raise ContractError(
                "identity", f"expected fields {self.profile.identity_fields}"
            )
        return "/".join(
            self.format_identity_field(name, identity[name])
            for name in self.profile.identity_fields
        )

    def _identity_value(self, name: str, value: Scalar) -> int:
        lower, upper = self.codec.field_ranges[name]
        if type(value) is not int or not lower <= value <= upper:
            raise ContractError(
                f"identity.{name}", f"expected integer in {lower}..{upper}"
            )
        return value

    def validate_instance(self, instance: Instance) -> None:
        _validate_bindings(instance, self.profile.ref, self.profile.capabilities)
        if instance.identity.keys() != set(self.profile.identity_fields):
            raise ContractError(
                "identity", f"expected fields {self.profile.identity_fields}"
            )
        for name, value in instance.identity.items():
            self._identity_value(name, value)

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

    def echo_frames(self, event: RxSignal) -> tuple[DecodedFrame, ...]:
        frames = self.codec.decode(event)
        return frames if len(frames) == 1 else ()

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
class SignalAction:
    signal: DefinitionRef
    effect: Effect


@dataclass(frozen=True)
class SignalProfile:
    schema_version: int
    ref: DefinitionRef
    strategy: str
    capabilities: frozenset[str]
    tx_actions: Mapping[str, SignalAction]
    rx_actions: Mapping[str, SignalAction]
    entities: Mapping[str, FanEntity | TimerButton]

    def __post_init__(self) -> None:
        for name in ("tx_actions", "rx_actions", "entities"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


@dataclass(frozen=True)
class SignalStrategy:
    """Resolve the registered signals of an exact RAW or fixed profile revision."""

    profile: SignalProfile
    frequency_hz: int
    modulation: str
    tx_signals: Mapping[str, SignalDefinition]
    rx_signals: Mapping[str, SignalDefinition]
    counter_policy: ClassVar[None] = None

    @property
    def rx_ref(self) -> DefinitionRef:
        return self.profile.ref

    def validate_instance(self, instance: Instance) -> None:
        _validate_bindings(instance, self.profile.ref, self.profile.capabilities)
        if instance.identity:
            raise ContractError("identity", "registered signals require empty identity")
        if instance.counter_group is not None:
            raise ContractError("counter_group", "registered signals use no counter")

    def prepare_tx(
        self, instance: Instance, action: Action, *, counter: int | None = None
    ) -> TxSignal:
        self.validate_instance(instance)
        if instance.tx_id is None:
            raise ContractError("tx_id", "TX is not configured")
        if counter is not None:
            raise ContractError("counter", "registered signals use no counter")
        self.tx_effect(action)
        return self.tx_signals[action.id].tx_signal()

    def tx_effect(self, action: Action) -> Effect:
        if action.parameters:
            raise ContractError(
                f"actions.{action.id}.parameters", "expected no parameters"
            )
        if action.id not in self.profile.tx_actions:
            raise ContractError(f"actions.{action.id}", "unknown TX action")
        return self.profile.tx_actions[action.id].effect

    def decode(self, event: RxSignal) -> tuple[DecodedFrame, ...]:
        return self._decode(event, check_metadata=True)

    def echo_frames(self, event: RxSignal) -> tuple[DecodedFrame, ...]:
        # TX has no access to the capture metadata a receiver may later report.
        return self._decode(event, check_metadata=False)

    def _decode(
        self, event: RxSignal, *, check_metadata: bool
    ) -> tuple[DecodedFrame, ...]:
        return tuple(
            DecodedFrame(self.rx_ref, {"action": name}, event, matched[0])
            for name, signal in self.rx_signals.items()
            if (matched := signal.match(event, check_metadata=check_metadata))
            is not None
        )

    def effect(self, frame: DecodedFrame) -> Effect:
        action = frame.fields.get("action")
        if (
            frame.protocol != self.rx_ref
            or not isinstance(action, str)
            or action not in self.profile.rx_actions
        ):
            raise ContractError("action", "unknown RX action for this profile revision")
        return self.profile.rx_actions[action].effect

    def rx_origin(self, frame: DecodedFrame) -> StateOrigin:
        return StateOrigin.RX_OBSERVED


type Strategy = StructuredStrategy | SignalStrategy


def _validate_bindings(
    instance: Instance, ref: DefinitionRef, capabilities: frozenset[str]
) -> None:
    if instance.profile != ref:
        raise ContractError("profile", "instance and strategy revisions must match")
    if instance.tx_id is None and instance.rx_id is None:
        raise ContractError("tx_id/rx_id", "at least one radio binding is required")
    for direction, radio in (("tx", instance.tx_id), ("rx", instance.rx_id)):
        if radio is not None and direction not in capabilities:
            raise ContractError(
                f"{direction}_id", "direction unsupported by the profile"
            )


@dataclass(frozen=True)
class Catalog:
    protocols: DefinitionRegistry[Codec]
    profiles: DefinitionRegistry[Profile | SignalProfile]
    signals: DefinitionRegistry[SignalDefinition] = field(
        default_factory=DefinitionRegistry
    )
    identifiers: Mapping[
        DefinitionRef, Callable[[Profile, Codec], IdentificationStrategy | None]
    ] = field(default_factory=dict)
    setup_profiles: Mapping[DefinitionRef, str] = field(default_factory=dict)
    identity_inputs: Mapping[DefinitionRef, Mapping[str, IdentityInput]] = field(
        default_factory=dict
    )
    sync_profiles: frozenset[DefinitionRef] = frozenset()

    def strategy(self, ref: DefinitionRef) -> Strategy:
        profile = self.profiles.resolve(ref)
        if isinstance(profile, SignalProfile):
            return _resolve_signal_strategy(
                profile, self.signals, Schema("<profile>", {})
            )
        codec = self.protocols.resolve(profile.codec_ref)
        factory = self.identifiers.get(codec.ref)
        return StructuredStrategy(
            profile,
            codec,
            factory(profile, codec) if factory else None,
            self.identity_inputs.get(codec.ref, {}),
            ref in self.sync_profiles,
        )


def builtin_catalog() -> Catalog:
    """Load the built-in protocol and its profile resource."""
    protocols: DefinitionRegistry[Codec] = DefinitionRegistry([CODEC])
    resource = files(__package__).joinpath("profiles", "ventisol.aires.yaml")
    profile = load_profile(resource.read_bytes(), protocols, source=str(resource))
    return Catalog(
        protocols,
        DefinitionRegistry([profile]),
        identifiers={CODEC.ref: identification_for},
        setup_profiles=MappingProxyType({profile.ref: "Ventisol Aires"}),
        identity_inputs={CODEC.ref: {"address": ADDRESS_INPUT}},
        sync_profiles=frozenset({profile.ref}),
    )


def load_signal_profile(
    data: str | bytes | Mapping[str, object],
    signals: DefinitionRegistry[SignalDefinition],
    *,
    source: str = "<profile>",
    limits: YamlLimits = _DEFAULT_YAML_LIMITS,
) -> SignalProfile:
    """Validate a RAW or fixed profile and the exact revisions it references."""
    document, ref, schema = read_definition(data, source=source, limits=limits)
    schema.mapping(
        document,
        (),
        keys=(
            "schema_version",
            "id",
            "revision",
            "strategy",
            "capabilities",
            "actions",
        ),
        optional_keys=("entities",),
    )
    version = schema.integer(document["schema_version"], ("schema_version",), 1, 1)
    strategy = schema.identifier(document["strategy"], ("strategy",))
    if strategy not in ("raw", "fixed"):
        raise schema.error(("strategy",), "expected raw or fixed")
    capabilities = _load_capabilities(schema, document["capabilities"])
    directions: dict[str, dict[str, SignalAction]] = {"tx": {}, "rx": {}}
    for name, value in schema.mapping(document["actions"], ("actions",)).items():
        path = ("actions", name)
        schema.identifier(name, path)
        entries = schema.mapping(value, path, keys=(), optional_keys=capabilities)
        if not entries:
            raise schema.error(path, "expected at least one direction")
        for direction, entry in entries.items():
            direction_path = (*path, direction)
            item = schema.mapping(entry, direction_path, keys=("signal", "effect"))
            signal_ref = schema.reference(item["signal"], (*direction_path, "signal"))
            effect_path = (*direction_path, "effect")
            effect = schema.effect(item["effect"], effect_path, allow_extra=True)
            directions[direction][name] = SignalAction(signal_ref, effect)
    for direction in sorted(capabilities):
        if not directions[direction]:
            raise schema.error(
                ("actions",), f"expected at least one {direction.upper()} action"
            )

    # Existing fan and timer entity definitions refer to named TX actions.
    tx_effects = {name: action.effect for name, action in directions["tx"].items()}
    rx_effects = {name: action.effect for name, action in directions["rx"].items()}
    entities = _load_entities(
        schema, document.get("entities", {}), tx_effects, rx_effects
    )
    _validate_effect_speeds(
        schema,
        entities,
        (
            (("actions", name, direction, "effect"), action.effect)
            for direction, actions in directions.items()
            for name, action in actions.items()
        ),
    )
    profile = SignalProfile(
        version,
        ref,
        strategy,
        capabilities,
        directions["tx"],
        directions["rx"],
        entities,
    )
    _resolve_signal_strategy(profile, signals, schema)
    return profile


def _resolve_signal_strategy(
    profile: SignalProfile,
    signals: DefinitionRegistry[SignalDefinition],
    schema: Schema,
) -> SignalStrategy:
    schema.definition = f"{profile.ref.id}@{profile.ref.revision} "
    frequency_hz, modulation = None, None
    directions: dict[str, dict[str, SignalDefinition]] = {"tx": {}, "rx": {}}
    for direction, actions in (("tx", profile.tx_actions), ("rx", profile.rx_actions)):
        resolved = directions[direction]
        for name, action in actions.items():
            path = ("actions", name, direction, "signal")
            try:
                signal = signals.resolve(action.signal)
            except DefinitionReferenceError as err:
                raise schema.error(path, str(err), DefinitionReferenceError) from err
            if signal.strategy != profile.strategy:
                raise schema.error(
                    path,
                    "signal and profile strategies must match",
                    DefinitionReferenceError,
                )
            if frequency_hz is None:
                frequency_hz, modulation = signal.frequency_hz, signal.modulation
            elif (signal.frequency_hz, signal.modulation) != (frequency_hz, modulation):
                raise schema.error(
                    path,
                    "profile signals must share frequency and modulation",
                    DefinitionReferenceError,
                )
            if direction == "rx":
                for other_name, other in resolved.items():
                    if signal.overlaps(other):
                        raise schema.error(
                            path, f"ambiguous RX signal overlaps action {other_name!r}"
                        )
            resolved[name] = signal
    if frequency_hz is None or modulation is None:
        raise schema.error(("actions",), "expected at least one signal")
    return SignalStrategy(
        profile,
        frequency_hz,
        modulation,
        MappingProxyType(directions["tx"]),
        MappingProxyType(directions["rx"]),
    )


def _load_capabilities(schema: Schema, value: object) -> frozenset[str]:
    capabilities = frozenset(schema.identifiers(value, ("capabilities",)))
    if not capabilities or not capabilities <= {"tx", "rx"}:
        raise schema.error(("capabilities",), "expected at least one of tx or rx")
    return capabilities


def load_profile(
    data: str | bytes,
    protocols: DefinitionRegistry[Codec],
    *,
    source: str = "<profile>",
    limits: YamlLimits = _DEFAULT_YAML_LIMITS,
) -> Profile:
    """Parse and validate a structured profile document against known protocols."""
    document, ref, schema = read_definition(data, source=source, limits=limits)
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

    capabilities = _load_capabilities(schema, data_map["capabilities"])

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
    entities = _load_entities(
        schema,
        data_map["entities"],
        {name: action.effect for name, action in actions.items()},
        {
            name: rx_effects.get(action.command, _NO_EFFECT)
            for name, action in actions.items()
        },
    )
    _validate_effect_speeds(
        schema,
        entities,
        chain(
            (
                (("actions", name, "effect"), action.effect)
                for name, action in actions.items()
            ),
            (
                (("rx_effects", index, "effect"), effect)
                for index, effect in enumerate(rx_effects.values())
            ),
        ),
    )

    return Profile(
        version,
        ref,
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
    schema: Schema,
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
    schema: Schema, value: object, bounds: tuple[int, int]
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
    schema: Schema, value: object, bounds: tuple[int, int]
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
    schema: Schema, actions: Mapping[str, Effect], value: object, path: Path
) -> str:
    name = schema.identifier(value, path)
    if name not in actions:
        raise schema.error(path, f"unknown action {name!r}", DefinitionReferenceError)
    return name


def _load_entities(
    schema: Schema,
    value: object,
    actions: Mapping[str, Effect],
    rx_effects: Mapping[str, Effect],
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
                if actions[action].changes:
                    raise schema.error(
                        action_path, "timer action must have an empty state effect"
                    )
                if rx_effects.get(action, _NO_EFFECT).changes:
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
    schema: Schema,
    entry: dict[str, object],
    path: Path,
    actions: Mapping[str, Effect],
) -> FanEntity:
    schema.mapping(
        entry,
        path,
        keys=("platform", "off_action", "speed_actions", "direction_actions"),
    )
    off_path = (*path, "off_action")
    off = _action_reference(schema, actions, entry["off_action"], off_path)
    if actions[off].changes != {"percentage": 0}:
        raise schema.error(off_path, "off action must set percentage to zero")

    speed_path = (*path, "speed_actions")
    speeds = schema.identifiers(entry["speed_actions"], speed_path)
    if not speeds:
        raise schema.error(speed_path, "expected at least one speed action")
    previous = 0
    for index, speed in enumerate(speeds, start=1):
        item_path = (*speed_path, index - 1)
        _action_reference(schema, actions, speed, item_path)
        effect = actions[speed].changes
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
        if actions[action].changes != {"current_direction": direction}:
            raise schema.error(
                item_path, "direction action must set only the declared direction"
            )
        directions[direction] = action
    return FanEntity(off, speeds, directions)


def _validate_effect_speeds(
    schema: Schema,
    entities: Mapping[str, FanEntity | TimerButton],
    effects: Iterable[tuple[Path, Effect]],
) -> None:
    speed_counts = [
        len(entity.speed_actions)
        for entity in entities.values()
        if isinstance(entity, FanEntity)
    ]
    if not speed_counts:
        return
    maximum = min(speed_counts)
    for path, effect in effects:
        if "last_speed" in effect.changes:
            schema.integer(
                effect.changes["last_speed"],
                (*path, "last_speed"),
                1,
                maximum,
            )
