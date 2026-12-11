# Install RF Hub in a disposable Home Assistant instance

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

## Add a Ventisol Aires

1. Add a test proxy or radio through its Home Assistant integration. Check that it exposes a compatible `radio_frequency` transmitter for OOK at 433.92 MHz. To receive remote commands, also make a compatible receiver available. The transmitter and receiver may belong to the same proxy.
2. Open **Settings → Devices & services → Add integration** and select **RF Hub**.
3. Select **Ventisol Aires** and enter a device name and the address of the remote you are testing. Enter the address as one to five hexadecimal digits, optionally prefixed by `0x`. This setup uses an address you already know.
4. Select the transmitter and, if available, a receiver. Choose **No receiver** for transmit-only use. Submit the form and open the new device. It has a fan and one button for each timer duration of one, two, and four hours.

The fan exposes six speeds and two directions. Each timer button sends one timer action when pressed. To test transmission, explicitly operate a fan control or press a timer button. To see reception, press the physical remote and inspect the fan state and its `rf_sync` attribute under **Developer tools → States**. `active` indicates the receiver is listening. Fan state reflects the commands the integration has sent or observed. Setup, radio changes, reload, unload, and incoming frames send no RF.

To replace a radio, open the RF Hub entry menu and select **Reconfigure**. Select compatible replacements and submit. The same device and entities are used after reload. Temporarily unavailable radios can recover when they come back online. If the receiver is absent, the fan can still be operated when TX is available.

## Verify with simulated radios

Run the stage 06 integration tests in the same Core image. They register simulated radios using Home Assistant's `radio_frequency` API and exercise the real Config Flow, native fan and button services, and reception with baseline signal fixtures. The test container has its network disabled.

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
