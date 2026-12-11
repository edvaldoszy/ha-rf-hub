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

## RAW and fixed signal schema, version 1

The fixtures contain a [synthetic RAW signal](../tests/fixtures/stage07_synthetic_raw.yaml), a [synthetic fixed signal](../tests/fixtures/stage07_synthetic_fixed.yaml), and a [synthetic fixed profile](../tests/fixtures/stage07_synthetic_profile.yaml) that references its signal for both TX and RX.

| Field | Meaning |
| --- | --- |
| `schema_version`, `id`, `revision` | Schema version `1`, definition ID, and a positive integer revision. A reference uses both `id` and `revision`. |
| `strategy` | `raw` or `fixed`. |
| `frequency_hz`, `modulation` | Positive integer in Hz and `ook`. The transport uses the canonical modulation name `OOK`. |
| `total_frames` | Total transmitted frames, from 1 to 32. The nominal duration is at most 500,000 µs per frame and 2,000,000 µs per transmission. |
| `tolerance_us`, `tolerance_pct` | Integer absolute tolerance from 0 to 5,000 µs and integer percent tolerance from 0 to 30. Use zeros for exact timing. |
| `required_metadata` | Optional mapping of capture metadata keys to scalar values. A required key must be present with the same type and value. The official Home Assistant adapter supplies frequency and modulation in dedicated fields and leaves this mapping empty. |
| `timings_us` | RAW only. Provide 1 to 512 signed pulses in µs, starting positive and alternating signs. Positive pulses are marks and negative pulses are spaces. Each absolute duration is between 1 and 100,000 µs. |
| `code`, `encoding` | Fixed only. Quote a binary string of 1 to 64 bits, including any leading zeros. `encoding.zero_us` and `encoding.one_us` each supply a positive mark and a negative space, with the same individual limits as RAW. Bits are transmitted and read from left to right. |
| `comparison`, `mask` | Fixed only. `exact` compares every bit and requires the mask field to be omitted. `masked` requires a quoted binary mask of the same length as the code, with at least one `1`. A `1` compares the corresponding bit. A `0` accepts either decoded bit. TX always uses the full configured code. |

RX matches one complete frame. The pulse count and polarities must match. For each pulse, the permitted difference in absolute duration is the greater of `tolerance_us` and the expected duration times `tolerance_pct`, divided by 100 and rounded down. The threshold is inclusive. Fixed encoding must distinguish `0` from `1` under those tolerance rules before any mask is applied. Captures with truncated or concatenated frames fail matching. `total_frames` controls TX repetition, and the runtime handles RX frames that arrive as separate captures.

RX only considers active instances on the resolved receiver. Supplied frequency and modulation must match. Missing frequency or modulation leaves the other matching criteria in effect. The runtime discards captures with competing actions or instances before applying effects.

### Profiles that reference signals

Use `schema_version: 1`, `id`, `revision`, `strategy`, and `capabilities`. Each key under `actions` identifies an action. Include a `tx` or `rx` entry, or both, according to the capabilities of the profile. Each direction entry has a `signal` reference (`id` and `revision`) and an `effect` mapping of state fields to scalar values. Use `{}` for an empty effect. All signals in one profile use its strategy and share one frequency and modulation. The optional `entities` mapping uses the existing fan and timer button definitions and refers to TX actions. The standard fan fields use the same value rules as in structured profiles, including the declared number of speeds when the profile defines a fan.

Call `load_signal()` with YAML or a mapping of manually entered values and register the result in `catalog.signals`. Validate the profile with `load_signal_profile(data, catalog.signals)` and register it in `catalog.profiles`. Both loaders apply the same field rules to YAML and mappings. The `limits` argument controls YAML parsing. A caller assembling or importing multiple definitions provides its own aggregate input limits. Provide the exact profile revision and an empty `identity` when creating an `Instance`. The normal runtime entry points then handle TX and RX. User signal storage and the Home Assistant forms are part of stage 09.
