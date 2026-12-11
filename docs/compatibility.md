# RF Hub compatibility

Use the **Profile** list in the RF Hub setup flow to see the devices available in your installed version. For a device that is missing, include its brand and exact model in a [GitHub issue](https://github.com/edvaldoszy/ha-rf-hub/issues/new).

## Supported profiles

| Brand | Model | Radio requirements | Setup details |
| --- | --- | --- | --- |
| Ventisol | Aires | OOK at 433.92 MHz. Transmitter required. Automatic identification uses an available receiver. | With a Ventisol RF32 remote, use two presses of the speed 1 button to identify the address. Manual setup takes one to five hexadecimal digits, optionally prefixed with `0x`. |

### Ventisol Aires validation

| Evidence | Coverage |
| --- | --- |
| Physical observation | The maintainer installed RF Hub with one Ventisol Aires and saw the Home Assistant fan state update after using the physical remote. The precise fan variant, remote, proxy, firmware and software revisions were unavailable for this observation. |
| Bench validation | The maintainer confirmed bench validation of automatic identification and the transmission test on a Ventisol Aires. |
| Simulated radios | Clean installation, TX-only and TX+RX, six speeds, both directions, three timer actions, state updates on RX, reconfiguration, reload, unload, restart from persisted configuration, independent TX/RX recovery and routing for two instances on a shared proxy. |
| Physical tests pending | Individual speed and direction commands, timer expiry, two fans on a shared proxy, restart and proxy failure or recovery. These scenarios were exercised in software where applicable. |

Fan state is inferred from sent commands or observed remote commands. Timer buttons represent individual actions. The integration exposes the receiver's status through `rf_sync`.

See the [installation guide](local-installation.md) for setup and operating details.
