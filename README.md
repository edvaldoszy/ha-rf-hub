# RF Hub

RF Hub connects radio-frequency (RF) devices to Home Assistant through its `radio_frequency` integration. Each supported device has a profile that determines which controls and state updates Home Assistant exposes. The list of available profiles grows as support for more devices is added.

## Requirements

- Home Assistant Core 2026.12.0 or later.
- A Home Assistant radio or proxy that exposes the transmit or receive capabilities required by your device profile. Check the [compatibility list](docs/compatibility.md) for profile-specific requirements.

## Install

1. Copy the complete `custom_components/rf_hub` directory into your Home Assistant configuration's `custom_components` directory and restart Home Assistant.
2. Open **Settings → Devices & services → Add integration → RF Hub**.
3. Select your device in the **Profile** list, fill in the requested details and select the compatible radios shown in the form.

See the [installation guide](docs/local-installation.md) for disposable Docker setup, reconfiguration and removal.

## Request device support

If your device is missing from the profile list, include its brand, exact model and any known radio or remote details when you [open a GitHub issue](https://github.com/edvaldoszy/ha-rf-hub/issues/new).

[Apache License 2.0](LICENSE)
