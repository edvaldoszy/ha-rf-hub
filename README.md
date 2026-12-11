# RF Hub

RF Hub connects radio-frequency (RF) devices to Home Assistant through its `radio_frequency` integration. Each supported device has a profile that determines which controls and state updates Home Assistant exposes. The list of available profiles grows as support for more devices is added.

## Requirements

- Home Assistant Core 2026.12.0 or later.
- A Home Assistant radio or proxy that exposes the transmit or receive capabilities required by your device profile. Check the [compatibility list](docs/compatibility.md) for profile-specific requirements.

<!-- ha-marketplace:exclude-start -->

## Install from the Marketplace

[![Open RF Hub in your Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=edvaldoszy&repository=ha-rf-hub&category=integration)

Open the link in your Home Assistant instance, add the repository if prompted, and select **Install**. Restart Home Assistant if prompted.

<!-- ha-marketplace:exclude-end -->

## Configure a device

1. Open **Settings → Devices & services → Add integration → RF Hub**.
2. Select your device in the **Profile** list, fill in the requested details and select the compatible radios shown in the form.

With a compatible receiver, you can identify a Ventisol Aires that uses a Ventisol RF32 remote. Manual address entry is available for transmit-only installations. See the [installation guide](docs/local-installation.md#add-a-device) for both setup methods.

## Request device support

If your device is missing from the profile list, include its brand, exact model and any known radio or remote details when you [open a GitHub issue](https://github.com/edvaldoszy/ha-rf-hub/issues/new).

[Apache License 2.0](LICENSE)
