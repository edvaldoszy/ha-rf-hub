"""Exercise a clean RF Hub install with the real Core and simulated radios."""

import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from homeassistant import auth, config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import button
from homeassistant.components import fan as fan_component
from homeassistant.components import radio_frequency as rf
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from homeassistant.runner import create_event_loop
from homeassistant.setup import async_setup_component
from test_stage03_transport import (
    FREQUENCY_HZ,
    BenchReceiver,
    BenchTransmitter,
    add_radios,
    reference,
    set_available,
)

from custom_components.rf_hub.transport import async_get_transport
from custom_components.rf_hub.ventisol_rf32 import (
    decode_frame,
    encode_frame,
    encode_timings,
)

DOMAIN = "rf_hub"
PROJECT = Path(__file__).resolve().parents[2]
BASELINE = json.loads(
    (PROJECT / "tests/fixtures/ventisol_rf32_baseline.json").read_text()
)
TX_VECTORS = {case["id"]: case for case in BASELINE["tx"]}
RX_VECTORS = {case["id"]: case for case in BASELINE["rx"]}


class Receiver(BenchReceiver):
    def capture(self, timings):
        self._handle_received_signal(
            rf.RadioFrequencyReceivedSignal(list(timings), FREQUENCY_HZ)
        )


class IncompatibleTransmitter(BenchTransmitter):
    @property
    def supported_frequency_ranges(self):
        return [(315_000_000, 315_100_000)]


@pytest.fixture
def exercise(tmp_path):
    source = PROJECT / "custom_components" / DOMAIN
    shutil.copytree(source, tmp_path / "custom_components" / DOMAIN)

    @asynccontextmanager
    async def home():
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        loader.async_setup(hass)
        await hass.config_entries.async_initialize()
        assert await async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        try:
            yield hass
        finally:
            await hass.async_block_till_done()
            await hass.async_stop(force=True)

    def execute(scenario):
        with asyncio.Runner(loop_factory=create_event_loop) as runner:
            runner.run(asyncio.wait_for(scenario(home), timeout=20))

    return execute


def form_data(tx, rx=None, *, name="Living Room", address="0x1234"):
    result = {
        "profile": "ventisol.aires",
        "name": name,
        "address": address,
        "tx": tx.entity_id,
    }
    if rx is not None:
        result["rx"] = rx.entity_id
    return result


async def start_flow(hass, *, source="user", **context):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source, **context}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == source
    return result


async def configure(hass, tx, rx=None, **fields):
    flow = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], form_data(tx, rx, **fields)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    return entry


def entries(hass, entry):
    return {
        entity.unique_id.removeprefix(f"{entry.entry_id}:"): entity
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


def live_state(hass, entity):
    state = hass.states.get(entity.entity_id)
    assert state is not None
    return state


async def call(hass, entity, service, **data):
    await hass.services.async_call(
        entity.domain, service, {"entity_id": entity.entity_id, **data}, blocking=True
    )


def assert_command(command, vector):
    assert command.frequency == BASELINE["signal"]["frequency_hz"]
    assert command.modulation is rf.ModulationType.OOK
    assert command.repeat_count == BASELINE["signal"]["repeat_count"]
    assert command.timings == TX_VECTORS[f"tx_{vector}"]["timings_us"]


def sent_frame(command):
    bits = "".join("1" if pulse == 700 else "0" for pulse in command.timings[0:64:2])
    frame = decode_frame(int(bits, 2))
    assert frame is not None
    return frame


def test_clean_install_controls_receive_and_translations(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            entry = await configure(hass, tx, rx)
            assert entry.data == {
                "profile": {"id": "ventisol.aires", "revision": 1},
                "identity": {"address": 0x1234},
                "tx": reference(hass, tx),
                "rx": reference(hass, rx),
            }
            assert entry.title == "Living Room"
            entities = entries(hass, entry)
            assert set(entities) == {"fan", "timer_1h", "timer_2h", "timer_4h"}
            fan = entities["fan"]
            assert {entity.device_id for entity in entities.values()} == {fan.device_id}
            device = dr.async_get(hass).async_get(fan.device_id)
            assert device.identifiers == {(DOMAIN, entry.entry_id)}
            assert device.name == entry.title
            assert live_state(hass, fan).state == "off"
            assert live_state(hass, fan).attributes["rf_sync"] == "active"
            assert rx.subscription_attempts == 1
            tx.send.assert_not_called()

            for language, timer_name in (
                ("en", "1-hour timer"),
                ("pt-BR", "Temporizador de 1 hora"),
            ):
                translations = await async_get_translations(
                    hass, language, "entity", {DOMAIN}
                )
                assert (
                    translations["component.rf_hub.entity.button.timer_1h.name"]
                    == timer_name
                )
                flow_translations = await async_get_translations(
                    hass, language, "config", {DOMAIN}
                )
                assert flow_translations[
                    "component.rf_hub.config.step.user.data.address"
                ]

            for speed, (percent, reported) in enumerate(
                [(1, 17), (17, 33), (34, 50), (51, 67), (67, 83), (84, 100)], start=1
            ):
                await call(hass, fan, "set_percentage", percentage=percent)
                assert live_state(hass, fan).attributes["percentage"] == reported
                assert_command(tx.send.await_args.args[0], f"speed_{speed}")

            for direction in ("forward", "reverse"):
                await call(hass, fan, "set_direction", direction=direction)
                assert live_state(hass, fan).attributes["direction"] == direction
                assert_command(tx.send.await_args.args[0], direction)

            for timer in ("timer_1h", "timer_2h", "timer_4h"):
                await call(hass, entities[timer], "press")
                assert live_state(hass, fan).attributes["percentage"] == 100
                assert_command(tx.send.await_args.args[0], timer)

            await call(hass, fan, "turn_off")
            assert live_state(hass, fan).state == "off"
            off_frame = sent_frame(tx.send.await_args.args[0])
            assert off_frame.address == 0x1234
            assert off_frame.command == TX_VECTORS["tx_off"]["fields"]["command"]
            assert off_frame.counter == 3
            assert tx.send.await_count == 12

            rx.capture(RX_VECTORS["rx_bad_checksum"]["timings_us"])
            rx.capture(encode_timings(encode_frame(0x3456, 28, 2)))
            assert live_state(hass, fan).state == "off"
            rx.capture(RX_VECTORS["rx_speed_4"]["timings_us"])
            assert live_state(hass, fan).attributes["percentage"] == 67
            assert tx.send.await_count == 12

            assert await hass.config_entries.async_unload(entry.entry_id)
            assert rx.unsubscribes == 1
            assert (
                hass.data[fan_component.DATA_COMPONENT].get_entity(fan.entity_id)
                is None
            )
            for key in ("timer_1h", "timer_2h", "timer_4h"):
                assert (
                    hass.data[button.DATA_COMPONENT].get_entity(entities[key].entity_id)
                    is None
                )
            assert tx.send.await_count == 12

    exercise(scenario)


def test_flow_validation_and_offline_tx_only_recovery(exercise):
    async def scenario(home):
        async with home() as hass:
            unavailable = await start_flow(hass)
            assert unavailable["errors"]["base"] == "no_transmitters"
            tx = BenchTransmitter("Bench TX")
            other_tx = BenchTransmitter("Other TX")
            bad_tx = IncompatibleTransmitter("Wrong band TX")
            rx = Receiver("Bench RX")
            await add_radios(hass, tx, other_tx, bad_tx, rx)
            flow = await start_flow(hass)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], form_data(tx, address="100000")
            )
            assert result["type"] is FlowResultType.FORM
            assert result["errors"]["address"] == "invalid_address"
            for field, candidate in (
                ("tx", bad_tx.entity_id),
                ("rx", tx.entity_id),
            ):
                data = {**form_data(tx), field: candidate}
                with pytest.raises(InvalidData) as rejected:
                    await hass.config_entries.flow.async_configure(
                        flow["flow_id"], data
                    )
                assert field in rejected.value.schema_errors

            await set_available(hass, tx, False)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], form_data(tx, address="0xa")
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            await hass.async_block_till_done()
            entry = result["result"]
            assert entry.state is config_entries.ConfigEntryState.LOADED
            fan = entries(hass, entry)["fan"]
            assert live_state(hass, fan).state == "unavailable"
            assert rx.subscription_attempts == 0

            flow = await start_flow(hass)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], form_data(other_tx, rx, address="0000A")
            )
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "already_configured"

            await set_available(hass, tx, True)
            assert live_state(hass, fan).state == "off"
            assert live_state(hass, fan).attributes["rf_sync"] == "disabled"
            tx.send.assert_not_called()
            await call(hass, fan, "turn_on")
            assert sent_frame(tx.send.await_args.args[0]).address == 0xA
            tx.send.assert_awaited_once()
            other_tx.send.assert_not_called()
            bad_tx.send.assert_not_called()

    exercise(scenario)


def registry_identity(hass, entry):
    return {
        key: (entity.id, entity.entity_id, entity.unique_id, entity.device_id)
        for key, entity in entries(hass, entry).items()
    }


def test_reconfigure_reload_and_persisted_identity(exercise):
    async def scenario(home):
        async with home() as hass:
            tx1, rx1 = BenchTransmitter("First TX"), Receiver("First RX")
            tx2, rx2 = BenchTransmitter("Second TX"), Receiver("Second RX")
            await add_radios(hass, tx1, rx1, tx2, rx2)
            entry = await configure(hass, tx1, rx1)
            old = entries(hass, entry)["fan"]
            new_entity_id = "fan.my_aires"
            er.async_get(hass).async_update_entity(
                old.entity_id, new_entity_id=new_entity_id
            )
            await hass.async_block_till_done()
            identity = registry_identity(hass, entry)
            entry_id = entry.entry_id
            unique_id = entry.unique_id
            flow = await start_flow(hass, source="reconfigure", entry_id=entry_id)
            stale_receiver = rx2.entity_id
            await hass.data[rf.DATA_COMPONENT].async_remove_entity(stale_receiver)
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {"tx": tx2.entity_id, "rx": stale_receiver}
            )
            assert result["type"] is FlowResultType.FORM
            assert result["errors"]["rx"] == "invalid_receiver"
            assert entry.data["tx"] == reference(hass, tx1)
            assert rx1.unsubscribes == 0

            rx2 = Receiver("Second RX")
            await add_radios(hass, rx2)
            flow = await start_flow(hass, source="reconfigure", entry_id=entry_id)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {"tx": tx2.entity_id, "rx": rx2.entity_id}
            )
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "reconfigure_successful"
            await hass.async_block_till_done()
            assert entry.state is config_entries.ConfigEntryState.LOADED
            assert entry.unique_id == unique_id
            assert registry_identity(hass, entry) == identity
            assert entry.data["tx"] == reference(hass, tx2)
            assert entry.data["rx"] == reference(hass, rx2)
            assert (rx1.unsubscribes, rx2.subscription_attempts) == (1, 1)
            rx1.capture(RX_VECTORS["rx_speed_4"]["timings_us"])
            assert hass.states.get(new_entity_id).state == "off"
            rx2.capture(RX_VECTORS["rx_speed_4"]["timings_us"])
            assert hass.states.get(new_entity_id).attributes["percentage"] == 67

            flow = await start_flow(hass, source="reconfigure", entry_id=entry_id)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {"tx": tx2.entity_id, "rx": rx2.entity_id}
            )
            assert result["reason"] == "reconfigure_successful"
            await hass.async_block_till_done()
            assert rx2.subscription_attempts == 1

            assert await hass.config_entries.async_reload(entry_id)
            await hass.async_block_till_done()
            assert registry_identity(hass, entry) == identity
            assert hass.states.get(new_entity_id).state == "off"
            assert rx2.subscription_attempts == 2
            assert await hass.config_entries.async_unload(entry_id)
            assert rx2.unsubscribes == 2
            tx1.send.assert_not_called()
            tx2.send.assert_not_called()

        async with home() as hass:
            tx2, rx2 = BenchTransmitter("Second TX"), Receiver("Second RX")
            entry = hass.config_entries.async_get_entry(entry_id)
            assert entry is not None
            assert entry.unique_id == unique_id
            assert await async_setup_component(hass, DOMAIN, {})
            await hass.async_block_till_done()
            assert entry.state is config_entries.ConfigEntryState.LOADED
            assert registry_identity(hass, entry) == identity
            assert hass.states.get(new_entity_id).state == "unavailable"
            await add_radios(hass, tx2, rx2)
            assert entry.data["tx"] == reference(hass, tx2)
            assert entry.data["rx"] == reference(hass, rx2)
            assert hass.states.get(new_entity_id).state == "off"
            rx2.capture(RX_VECTORS["rx_speed_3"]["timings_us"])
            assert hass.states.get(new_entity_id).attributes["percentage"] == 50
            tx2.send.assert_not_called()

    exercise(scenario)


def test_shared_proxy_routes_and_serializes_until_last_unload(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Shared TX"), Receiver("Shared RX")
            await add_radios(hass, tx, rx)
            first = await configure(hass, tx, rx)
            second = await configure(hass, tx, rx, name="Bedroom", address="2345")
            first_fan = entries(hass, first)["fan"]
            second_fan = entries(hass, second)["fan"]
            assert rx.subscription_attempts == 1
            rx.capture(RX_VECTORS["rx_speed_4"]["timings_us"])
            assert live_state(hass, first_fan).attributes["percentage"] == 67
            assert live_state(hass, second_fan).state == "off"
            tx.send.assert_not_called()

            entered, release = asyncio.Event(), asyncio.Event()

            async def send(command):
                if sent_frame(command).address == 0x1234:
                    entered.set()
                    await release.wait()

            tx.send.side_effect = send
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(call(hass, first_fan, "turn_on"))
                await entered.wait()
                tasks.create_task(call(hass, second_fan, "turn_on"))
                await asyncio.sleep(0)
                assert tx.send.await_count == 1
                release.set()

            first_frame, second_frame = (
                sent_frame(item.args[0]) for item in tx.send.await_args_list
            )
            assert (first_frame.address, first_frame.counter) == (0x1234, 0)
            assert (second_frame.address, second_frame.counter) == (0x2345, 0)
            assert await hass.config_entries.async_unload(first.entry_id)
            assert rx.unsubscribes == 0
            rx.capture(encode_timings(encode_frame(0x2345, 28, 2)))
            assert live_state(hass, second_fan).attributes["percentage"] == 50
            assert live_state(hass, second_fan).attributes["rf_sync"] == "active"
            assert await hass.config_entries.async_unload(second.entry_id)
            assert rx.unsubscribes == 1
            transport = async_get_transport(hass)
            assert not transport._state_listeners
            assert transport._remove_registry_listener is None
            assert tx.send.await_count == 2

    exercise(scenario)


def test_partial_platform_setup_releases_resources_and_can_retry(exercise, monkeypatch):
    async def scenario(home):
        async with home() as hass:
            tx, shared_rx = BenchTransmitter("Shared TX"), Receiver("Shared RX")
            failed_rx = Receiver("Other RX")
            await add_radios(hass, tx, shared_rx, failed_rx)
            working = await configure(hass, tx, shared_rx)
            working_fan = entries(hass, working)["fan"]
            integration = await loader.async_get_integration(hass, DOMAIN)
            custom_button = await integration.async_get_platform("button")
            setup_button = custom_button.async_setup_entry
            invoked = []

            async def fail_button(hass, entry, add_entities):
                await hass.async_block_till_done()
                fan = entries(hass, entry)["fan"]
                assert live_state(hass, fan).state == "off"
                invoked.append(fan.entity_id)
                raise RuntimeError("simulated button setup failure")

            monkeypatch.setattr(custom_button, "async_setup_entry", fail_button)
            flow = await start_flow(hass)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"],
                form_data(tx, failed_rx, name="Bedroom", address="2345"),
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            await hass.async_block_till_done()
            failed = result["result"]
            assert failed.state is config_entries.ConfigEntryState.SETUP_ERROR
            (failed_fan,) = invoked
            assert (
                hass.data[fan_component.DATA_COMPONENT].get_entity(failed_fan) is None
            )
            assert not any(
                hass.data[button.DATA_COMPONENT].get_entity(entity.entity_id)
                for entity in entries(hass, failed).values()
                if entity.domain == "button"
            )
            assert (failed_rx.subscription_attempts, failed_rx.unsubscribes) == (1, 1)
            assert (shared_rx.subscription_attempts, shared_rx.unsubscribes) == (1, 0)
            shared_rx.capture(RX_VECTORS["rx_speed_4"]["timings_us"])
            assert live_state(hass, working_fan).attributes["percentage"] == 67
            tx.send.assert_not_called()

            monkeypatch.setattr(custom_button, "async_setup_entry", setup_button)
            assert await hass.config_entries.async_reload(failed.entry_id)
            await hass.async_block_till_done()
            assert failed.state is config_entries.ConfigEntryState.LOADED
            assert set(entries(hass, failed)) == {
                "fan",
                "timer_1h",
                "timer_2h",
                "timer_4h",
            }
            assert failed_rx.subscription_attempts == 2
            assert await hass.config_entries.async_unload(failed.entry_id)
            assert failed_rx.unsubscribes == 2
            assert shared_rx.unsubscribes == 0
            tx.send.assert_not_called()

    exercise(scenario)
