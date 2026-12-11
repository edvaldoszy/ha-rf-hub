# Install RF Hub

## Install manually

Copy the complete `custom_components/rf_hub` directory into the `custom_components` directory of your Home Assistant configuration. Restart Home Assistant, then follow [Add a device](#add-a-device). This integration requires Core 2026.12.0 or later. See the [compatibility list](compatibility.md) for supported profiles and radio requirements.

To remove RF Hub, delete its entries in **Settings → Devices & services**, remove `custom_components/rf_hub` from the configuration and restart Home Assistant. To reinstall an earlier version when one is available, back up the configuration and replace the entire integration directory with the files from that version before restarting.

## Try RF Hub in disposable Home Assistant

This guide uses Home Assistant Core 2026.12.0 and Docker. Start from the root of the RF Hub checkout. Use a dedicated test radio if you want to test with hardware. The integration suite below can exercise the same controls and receive path with simulated radios.

## Start a clean instance

```sh
rf_hub_config=$(mktemp -d)
mkdir -p "$rf_hub_config/custom_components"
cp -R custom_components/rf_hub "$rf_hub_config/custom_components/"
printf 'default_config:\n' > "$rf_hub_config/configuration.yaml"

docker run --rm --name rf-hub-local \
  -p 127.0.0.1:8123:8123 -v "$rf_hub_config:/config" \
  ghcr.io/home-assistant/home-assistant:2026.12.0
```

Open `http://127.0.0.1:8123` and complete onboarding. If port 8123 is in use, change the first `8123` in the port mapping and open the corresponding URL.

## Add a device

1. Add your radio or proxy through its Home Assistant integration. Check that it exposes Home Assistant `radio_frequency` radios that meet the requirements of your device profile.
2. Open **Settings → Devices & services → Add integration** and select **RF Hub**.
3. Select your device in the **Profile** list. If it is missing, [request device support on GitHub](https://github.com/edvaldoszy/ha-rf-hub/issues/new) and include its brand and exact model.
4. Enter a device name and the details requested by the form. Select the compatible radios for the profile. If the form offers **No receiver**, choose it to operate without receiving RF commands.
5. Submit the form and open the new device to see the entities provided by the selected profile.

For profiles that transmit, try a control provided by the device in Home Assistant. For profiles that update entity state from incoming RF signals, trigger a supported signal and check the entity under **Developer tools → States**. If the entity exposes `rf_sync`, `active` means the receiver is listening.

To replace a radio, open the RF Hub entry menu and select **Reconfigure**. Select compatible replacements and submit. The same device and entities are used after reload. Temporarily unavailable radios can recover when they come back online.

## Verify with simulated radios

Run the installation integration tests in the same Core image. They register simulated radios using Home Assistant's `radio_frequency` API and exercise device setup, entity controls and signal reception. The test container has its network disabled.

```sh
rf_hub_tools=$(mktemp -d)
docker run --rm --entrypoint python -v "$PWD:/source:ro" \
  -v "$rf_hub_tools:/tools" -w /source \
  ghcr.io/home-assistant/home-assistant:2026.12.0 \
  -m pip install --target /tools -r requirements-dev.txt

docker run --rm --network none --entrypoint python -v "$PWD:/source:ro" \
  -v "$rf_hub_tools:/tools:ro" -w /source \
  -e PYTHONPATH=/tools:/source -e PYTHONDONTWRITEBYTECODE=1 \
  ghcr.io/home-assistant/home-assistant:2026.12.0 \
  -m pytest -q -p no:cacheprovider tests/integration/test_stage06_installation.py
```

## Remove the test instance

Stop `rf-hub-local` with Ctrl+C in its terminal or `docker stop rf-hub-local` from another terminal. Docker removes the container after it stops. The path printed by `printf '%s\n' "$rf_hub_config"` contains the disposable configuration and can be removed when you no longer need it.
