# RF Hub YAML definitions

The built-in `ventisol.aires` profile defines the entities and commands for the Ventisol Aires. The [profile YAML](../custom_components/rf_hub/profiles/ventisol.aires.yaml) is a complete example. The YAML reader runs independently of Home Assistant and can also be used by protocol validation and definition import.

## Supported YAML

Each UTF-8 file contains one document with a mapping at its root. Mapping keys are strings. Values can be mappings, sequences, or scalars. Comments are supported. Use `null` for a null value and `""` for an empty string.

| Type | Syntax |
| --- | --- |
| String | Plain or quoted text. Quote values such as `"true"`, `"null"`, `"12"`, `"1e3"`, `"00123"`, `"0x01234"`, and `"2026-12-10"` to preserve them as strings across readers with different YAML resolution rules. |
| Integer | Decimal with an optional sign and no leading zeros, such as `0`, `22`, or `-3`. |
| Float | Finite decimal with a decimal point, an exponent, or both. Examples include `1.25`, `-0.5`, and `1e3`. |
| Boolean | Lowercase `true` or `false`. |
| Null | Lowercase `null`. |

The reader matches the entire plain scalar against these patterns. In the patterns, `I` stands for `0|[1-9][0-9]*` and `E` stands for `[eE][+-]?[0-9]+`.

- Integers follow `[+-]?(?:I)`.
- Floats follow `[+-]?(?:(?:(?:I)\.[0-9]*|\.[0-9]+)(?:E)?|(?:I)E)`.

Plain dates, hexadecimal literals, `yes`, and `on` resolve to strings. An integer field requires a YAML integer. A boolean such as `true` fails integer validation.

The reader rejects duplicate keys, explicit tags (including `!!str`), anchors, aliases, the reserved merge key `<<`, complex keys, empty input, and additional documents. The default limits are 256 KiB of UTF-8, 16 levels (root at level 1), 10,000 nodes (including keys and values), and 4,096 characters per scalar. Callers can apply lower limits.

Read errors identify the source and include line and column numbers when available. Schema and reference errors identify the affected definition and field.

## Structured profile schema, version 1

| Field | Meaning |
| --- | --- |
| `schema_version` | YAML schema version. The profile loader supports version `1`. |
| `id`, `revision` | Stable definition ID and positive revision number. |
| `capabilities` | Supported directions, using `tx` and/or `rx`. |
| `strategy` | `structured` selects a codec that encodes and decodes fields by name. |
| `protocol` | Codec `id` and exact `revision`. |
| `identity_fields`, `command_field` | Protocol fields that identify the device instance and the command. |
| `entities` | Entity definitions keyed by stable ID. The fan references actions for power off, speed, and direction. Each timer button references its action. |
| `actions` | Action definitions keyed by ID. Each entry defines the TX command code and its partial state update. |
| `rx_effects` | List of command and effect pairs. A command can have an empty effect. |

In this profile, `percentage: 0` means the fan is off. A positive percentage means the fan is on and indicates its speed. `last_speed` is the speed level from 1 to 6. `current_direction` is `forward` or `reverse`. Effects update only the listed fields. Timer buttons specify a duration in hours and have empty effects. The instance address is a 20-bit integer represented as five uppercase hexadecimal digits when formatted as text.

## Loading definitions from Python

`builtin_catalog()` loads the bundled profile and makes it available under `DefinitionRef("ventisol.aires", 1)`. To prepare a TX signal, supply the action, device instance, and reserved counter value to the strategy. For RX, the strategy decodes the event, checks whether the frame matches the instance, and provides the state updates. The decoded frame retains the original event, including an absent frequency.

`read_yaml()` accepts text or UTF-8 bytes, with optional limits and source locations. `load_profile()` validates the profile document and resolves its codec against the caller's registry by exact ID and revision.
