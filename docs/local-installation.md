# Install RF Hub

RF Hub requires Home Assistant Core 2026.12.0 or later. See the [compatibility list](compatibility.md) for supported profiles and radio requirements.

## Install from the Marketplace

1. Open [RF Hub in the Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=edvaldoszy&repository=ha-rf-hub&category=integration). If prompted, connect your GitHub account and add RF Hub as a custom repository.
2. Select **Install**, confirm the version, and restart Home Assistant if prompted.
3. Follow [Add a device](#add-a-device).

You can also enter `edvaldoszy/ha-rf-hub` under **Settings → Marketplace → Add from link**.

### Update a Marketplace installation

When a new RF Hub version is available, go to **Settings → Updates**, review the release notes and install the update. Restart Home Assistant to apply it. For repositories added by link, the Marketplace checks for updates through the GitHub connection. [Home Assistant Marketplace guide](https://www.home-assistant.io/integrations/marketplace/#keeping-installations-up-to-date)

### Remove a Marketplace installation

1. Remove the RF Hub entries under **Settings → Devices & services**. Removing an entry also removes its devices and entities.
2. If Home Assistant offers to uninstall RF Hub after you remove the last entry, confirm. You can also open RF Hub under **Settings → Marketplace** and select **Uninstall** from the three-dot menu.
3. Restart Home Assistant if prompted.

## Install manually

Copy the complete `custom_components/rf_hub` directory into the `custom_components` directory of your Home Assistant configuration. Restart Home Assistant, then follow [Add a device](#add-a-device).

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
4. Enter a device name. Under **RF connection**, choose a compatible transmitter and, if available, a receiver. Under **Device identification**, choose a setup method.

   - **Identify with the remote (recommended).** Select an online receiver and start identification with the original remote ready. Press and release the speed 1 button when prompted. When the first press is received, release the button and select **Ready for the second press**. Press and release it again at the second prompt. If identification fails, you can retry, change radios or enter the known address.
   - **Enter the address manually.** For the Ventisol Aires, enter one to five hexadecimal digits. The `0x` prefix is optional. Choose **No receiver** to use a transmitter on its own.

5. Review the device and address. Choose **Test device (recommended)** to check transmission, **Skip test and continue** to proceed without a verified response, or **Change identification** to edit the address, retry identification or change radios.
6. To test a Ventisol Aires, turn it off with the remote and wait for the blades to stop. Select **Send test command**, then say whether the fan started at speed 1. If the fan did not respond, you can repeat the test or review the radios and address. You can also return to the device review without confirming the response.
7. Check the summary under **Complete setup**. If you selected a receiver and want Home Assistant to update the fan state from remote commands, keep **Synchronize with physical remote** enabled. Finish setup and open the new device to see its controls.

For profiles that transmit, try a control provided by the device in Home Assistant. For profiles that update entity state from incoming RF signals, trigger a supported signal and check the entity under **Developer tools → States**. If the entity exposes `rf_sync`, `active` means the receiver is listening.

To replace a radio, open the RF Hub entry menu and select **Reconfigure**. Select compatible replacements and submit. The same device and entities are used after reload. Temporarily unavailable radios can recover when they come back online.

## Verify with simulated radios

Run the installation integration tests in the same Core image. They register simulated radios using Home Assistant's `radio_frequency` API and exercise automatic identification, manual setup, entity controls and signal reception. The test container has its network disabled.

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
