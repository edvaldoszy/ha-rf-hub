"""Exercise a clean RF Hub install with the real Core and simulated radios."""

import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

import probatio
from homeassistant import auth, config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import button
from homeassistant.components import fan as fan_component
from homeassistant.components import radio_frequency as rf
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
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


class IncompatibleReceiver(Receiver):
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
    links = {}
    if tx is not None:
        links["tx"] = tx.entity_id
    links["rx"] = rx.entity_id if rx is not None else "none"
    return {
        "profile": "ventisol.aires",
        "name": name,
        "rf_connection": links,
        "identification": {"setup_method": "manual", "address": address},
    }


def auto_form_data(tx, rx, **fields):
    data = form_data(tx, rx, **fields)
    data["identification"] = {"setup_method": "automatic"}
    return data


def manual_form_data(form, tx, rx=None, **fields):
    data = form_data(tx, rx, **fields)
    if "setup_method" not in section_fields(form, "identification"):
        del data["identification"]["setup_method"]
    return data


async def choose(hass, flow_id, step):
    return await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": step}
    )


def section_fields(result, name):
    marker, data = next(
        (key, value)
        for key, value in result["data_schema"].schema.items()
        if key.schema == name
    )
    # The native frontend reads child defaults only when the section has no default.
    assert marker.default is probatio.UNDEFINED
    return {key.schema: (key, value) for key, value in data.schema.schema.items()}


async def assert_reason(hass, result, key):
    config = await async_get_translations(hass, "en", "selector", {DOMAIN})
    assert (
        result["description_placeholders"]["reason"]
        == config[f"component.rf_hub.selector.flow_reason.options.{key}"]
    ), result


async def complete(hass, flow_id, *, synchronize=None, finish=None):
    if finish is None:
        finish = await choose(hass, flow_id, "finish")
    if finish["type"] is FlowResultType.ABORT:
        return finish
    if finish["type"] is FlowResultType.FORM:
        assert finish["step_id"] == "finish", finish
        return await hass.config_entries.flow.async_configure(
            flow_id,
            {}
            if synchronize is None
            else {"synchronization": {"keep_receiver": synchronize}},
        )
    assert finish["step_id"] == "finish_without_sync", finish
    return await choose(hass, flow_id, "create_device")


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
        flow["flow_id"], manual_form_data(flow, tx, rx, **fields)
    )
    assert result["type"] is FlowResultType.MENU, result
    assert result["step_id"] == "review_manual", result
    result = await complete(hass, flow["flow_id"])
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


async def start_automatic(hass, tx, rx):
    flow = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], auto_form_data(tx, rx)
    )
    assert result["step_id"] == "prepare_identification", result
    result = await choose(hass, flow["flow_id"], "capture_first")
    assert result["type"] is FlowResultType.SHOW_PROGRESS, result
    assert result["step_id"] == "capture_first"
    return flow["flow_id"]


async def wait_for_step(hass, flow_id, step):
    manager = hass.config_entries.flow
    async with asyncio.timeout(3):
        while manager.async_get(flow_id)["step_id"] != step:
            await asyncio.sleep(0.005)
    return await manager.async_configure(flow_id)


def capture_speed_1(rx, address, counter):
    rx.capture(encode_timings(encode_frame(address, 16, counter)))


async def capture_first_press(hass, flow_id, rx, address, counter):
    capture_speed_1(rx, address, counter)
    ready = await wait_for_step(hass, flow_id, "capture_second_ready")
    assert ready["step_id"] == "capture_second_ready", ready
    result = await choose(hass, flow_id, "capture_second")
    assert result["type"] is FlowResultType.SHOW_PROGRESS, result
    assert result["step_id"] == "capture_second"


async def reach_review(hass, tx, rx, address):
    flow_id = await start_automatic(hass, tx, rx)
    await capture_first_press(hass, flow_id, rx, address, 7)
    capture_speed_1(rx, address, 0)
    review = await wait_for_step(hass, flow_id, "review")
    assert review["step_id"] == "review", review
    return flow_id, review


@pytest.mark.parametrize("back_to_review", [False, True])
def test_automatic_capture_review_and_test_transmission(exercise, back_to_review):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            flow_id = await start_automatic(hass, tx, rx)
            assert rx.subscription_attempts == 1

            result = await hass.config_entries.flow.async_configure(flow_id)
            assert result["type"] is FlowResultType.SHOW_PROGRESS
            assert rx.subscription_attempts == 1
            rx.capture(encode_timings(encode_frame(0xA345, 22, 7)))
            rx.capture(encode_timings(encode_frame(0xA345, 16, 7) ^ 1))
            await capture_first_press(hass, flow_id, rx, 0xA345, 7)
            assert (rx.subscription_attempts, rx.unsubscribes) == (2, 1)
            capture_speed_1(rx, 0xA345, 7)
            await asyncio.sleep(0)
            assert (
                hass.config_entries.flow.async_get(flow_id)["step_id"]
                == "capture_second"
            )
            capture_speed_1(rx, 0xA345, 0)
            review = await wait_for_step(hass, flow_id, "review")
            assert "0A345" in review["description_placeholders"].values()
            assert not hass.config_entries.async_entries(DOMAIN)
            assert not any(
                entity.platform == DOMAIN
                for entity in er.async_get(hass).entities.values()
            )
            assert (rx.subscription_attempts, rx.unsubscribes) == (2, 2)
            tx.send.assert_not_called()

            result = await choose(hass, flow_id, "prepare_test")
            assert result["type"] is FlowResultType.MENU
            assert result["step_id"] == "prepare_test"
            assert result["menu_options"] == ["test_transmission", "review"]
            assert (
                "wait for the blades to stop"
                in result["description_placeholders"]["test_instruction"]
            )
            tx.send.assert_not_called()
            if back_to_review:
                result = await choose(hass, flow_id, "review")
                assert result["step_id"] == "review"
                tx.send.assert_not_called()
                await choose(hass, flow_id, "prepare_test")
            result = await choose(hass, flow_id, "test_transmission")
            assert result["type"] is FlowResultType.SHOW_PROGRESS, result
            assert result["step_id"] == "test_transmission"
            result = await wait_for_step(hass, flow_id, "test_result")
            assert result["type"] is FlowResultType.MENU
            assert result["menu_options"] == [
                "confirm_test",
                "decline_test",
                "prepare_test",
                "review",
            ]
            assert (
                "running at speed 1"
                in result["description_placeholders"]["expected_result"]
            )
            tx.send.assert_awaited_once()
            command = tx.send.await_args.args[0]
            frame = sent_frame(command)
            assert (frame.address, frame.command) == (0xA345, 16)
            assert command.repeat_count == BASELINE["signal"]["repeat_count"]
            assert not hass.config_entries.async_entries(DOMAIN)
            assert not async_get_transport(hass)._bindings
            assert (
                hass.config_entries.flow.async_get(flow_id)["context"]["unique_id"]
                is None
            )

            if back_to_review:
                result = await choose(hass, flow_id, "review")
                assert result["step_id"] == "review"
                finish = await choose(hass, flow_id, "finish")
            else:
                finish = await choose(hass, flow_id, "confirm_test")
            expected = (
                "sent but not confirmed" if back_to_review else "confirmed by you"
            )
            assert any(
                expected in value.lower()
                for value in finish["description_placeholders"].values()
            ), finish
            tx.send.assert_awaited_once()
            if back_to_review:
                result = await hass.config_entries.flow.async_configure(
                    flow_id, {"synchronization": {"keep_receiver": False}, "back": True}
                )
                assert result["step_id"] == "review"
                finish = await choose(hass, flow_id, "finish")
                assert (
                    section_fields(finish, "synchronization")["keep_receiver"][
                        0
                    ].default()
                    is False
                )
                result = await complete(hass, flow_id, finish=finish)
            else:
                result = await complete(hass, flow_id, synchronize=False, finish=finish)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            await hass.async_block_till_done()
            entry = result["result"]
            assert entry.unique_id == "ventisol.aires:0A345"
            assert entry.data == {
                "profile": {"id": "ventisol.aires", "revision": 1},
                "identity": {"address": 0xA345},
                "tx": reference(hass, tx),
                "rx": None,
            }
            assert (
                live_state(hass, entries(hass, entry)["fan"]).attributes["rf_sync"]
                == "disabled"
            )

    exercise(scenario)


def test_automatic_concurrent_submissions_share_capture_session(exercise, monkeypatch):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            manager = hass.config_entries.flow
            form = await start_flow(hass)
            flow_id = form["flow_id"]
            integration = await loader.async_get_integration(hass, DOMAIN)
            module = await integration.async_get_platform("config_flow")

            async def delayed_translations(*args, **kwargs):
                await asyncio.sleep(0)
                return await async_get_translations(*args, **kwargs)

            monkeypatch.setattr(
                module.translation, "async_get_translations", delayed_translations
            )
            data = auto_form_data(tx, rx)
            data["identification"]["address"] = "stale invalid hidden value"
            result = await manager.async_configure(flow_id, data)
            assert result["step_id"] == "prepare_identification", result
            data = {"next_step_id": "capture_first"}
            results = await asyncio.gather(
                manager.async_configure(flow_id, data),
                manager.async_configure(flow_id, data),
            )
            assert all(r["step_id"] == "capture_first" for r in results)
            assert rx.subscription_attempts == 1
            await capture_first_press(hass, flow_id, rx, 0xA345, 7)
            capture_speed_1(rx, 0xA345, 0)
            result = await wait_for_step(hass, flow_id, "review")
            assert result["description_placeholders"]["address"] == "0A345"
            manager.async_abort(flow_id)
            assert not async_get_transport(hass)._bindings

    exercise(scenario)


def test_automatic_capture_abort_preserves_runtime_receiver(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            entry = await configure(hass, tx, rx)
            flow_id = await start_automatic(hass, tx, rx)
            transport = async_get_transport(hass)
            assert len(transport._bindings) == 2
            assert rx.subscription_attempts == 1
            hass.config_entries.flow.async_abort(flow_id)
            await hass.async_block_till_done()
            with pytest.raises(UnknownFlow):
                hass.config_entries.flow.async_get(flow_id)
            assert rx.unsubscribes == 0
            assert len(transport._bindings) == 1
            capture_speed_1(rx, 0x1234, 7)
            fan = entries(hass, entry)["fan"]
            assert live_state(hass, fan).attributes["percentage"] == 17
            tx.send.assert_not_called()

    exercise(scenario)


@pytest.mark.parametrize(
    ("scenario_name", "expected_error"),
    [
        ("timeout", "capture_timeout"),
        ("incompatible", "capture_incompatible"),
        ("second_timeout", "capture_timeout"),
        ("repeated_press", "capture_no_press"),
        ("offline", "receiver_unavailable"),
        ("subscribe_error", "receiver_unavailable"),
        ("mismatched_address", "identity_mismatch"),
    ],
)
def test_automatic_capture_recovery(
    exercise, monkeypatch, scenario_name, expected_error
):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            integration = await loader.async_get_integration(hass, DOMAIN)
            flow_module = await integration.async_get_platform("config_flow")
            if scenario_name in {"timeout", "incompatible"}:
                monkeypatch.setattr(flow_module, "_CAPTURE_TIMEOUT", 0.03)
            if scenario_name == "subscribe_error":
                rx.fail_subscription = True
            flow_id = await start_automatic(hass, tx, rx)
            if scenario_name == "incompatible":
                rx.capture(encode_timings(encode_frame(0xA345, 22, 7)))
            if scenario_name == "offline":
                await set_available(hass, rx, False)
            if scenario_name == "mismatched_address":
                await capture_first_press(hass, flow_id, rx, 0xA345, 7)
                capture_speed_1(rx, 0xA567, 0)
            if scenario_name in {"second_timeout", "repeated_press"}:
                capture_speed_1(rx, 0xA345, 7)
                await wait_for_step(hass, flow_id, "capture_second_ready")
                monkeypatch.setattr(flow_module, "_CAPTURE_TIMEOUT", 0.03)
                await choose(hass, flow_id, "capture_second")
                if scenario_name == "repeated_press":
                    capture_speed_1(rx, 0xA345, 7)

            result = await wait_for_step(hass, flow_id, "recovery")
            assert result["type"] is FlowResultType.MENU
            await assert_reason(hass, result, expected_error)
            transport = async_get_transport(hass)
            assert not transport._bindings
            assert not transport._receivers
            assert not transport._state_listeners
            assert transport._remove_registry_listener is None
            assert not hass.config_entries.async_entries(DOMAIN)
            tx.send.assert_not_called()

            result = await choose(hass, flow_id, "manual_address")
            assert result["step_id"] == "manual_address", result
            result = await hass.config_entries.flow.async_configure(
                flow_id, {"address": "A345"}
            )
            assert result["step_id"] == "review_manual", result
            result = await complete(hass, flow_id, synchronize=False)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result

    exercise(scenario)


def test_automatic_capture_can_reselect_receiver_after_loss(exercise):
    async def scenario(home):
        async with home() as hass:
            tx = BenchTransmitter("Bench TX")
            rx, other_rx = Receiver("Bench RX"), Receiver("Other RX")
            await add_radios(hass, tx, rx, other_rx)
            flow_id = await start_automatic(hass, tx, rx)
            await set_available(hass, rx, False)
            await wait_for_step(hass, flow_id, "recovery")
            manager = hass.config_entries.flow
            result = await choose(hass, flow_id, "change_connection_menu")
            assert result["step_id"] == "change_connection_menu"
            result = await choose(hass, flow_id, "change_connection")
            assert result["step_id"] == "change_connection"
            result = await manager.async_configure(
                flow_id, {"rf_connection": form_data(tx, other_rx)["rf_connection"]}
            )
            assert result["step_id"] == "prepare_identification", result
            result = await choose(hass, flow_id, "capture_first")
            assert result["step_id"] == "capture_first"
            await capture_first_press(hass, flow_id, other_rx, 0xA345, 7)
            capture_speed_1(other_rx, 0xA345, 0)
            await wait_for_step(hass, flow_id, "review")
            result = await complete(hass, flow_id)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            assert result["result"].data["rx"] == reference(hass, other_rx)
            assert rx.unsubscribes == 1

    exercise(scenario)


def test_unchanged_connection_keeps_the_first_capture(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            flow_id = await start_automatic(hass, tx, rx)
            capture_speed_1(rx, 0xA345, 7)
            await wait_for_step(hass, flow_id, "capture_second_ready")
            await choose(hass, flow_id, "change_connection_menu")
            await choose(hass, flow_id, "change_connection")
            result = await hass.config_entries.flow.async_configure(
                flow_id, {"rf_connection": form_data(tx, rx)["rf_connection"]}
            )
            assert result["step_id"] == "capture_second_ready"
            await choose(hass, flow_id, "capture_second")
            capture_speed_1(rx, 0xA345, 0)
            review = await wait_for_step(hass, flow_id, "review")
            assert review["description_placeholders"]["address"] == "0A345"
            assert rx.subscription_attempts == rx.unsubscribes == 2

    exercise(scenario)


def test_automatic_setup_without_compatible_receiver_keeps_manual(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), IncompatibleReceiver("Wrong RX")
            await add_radios(hass, tx, rx)
            form = await start_flow(hass)
            assert "setup_method" not in section_fields(form, "identification")
            assert form["description_placeholders"]["automatic_status"]
            entry = await configure(hass, tx)
            assert entry.data["rx"] is None
            assert rx.subscription_attempts == 0

    exercise(scenario)


def test_automatic_duplicate_against_manual_entry_does_not_send(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            await configure(hass, tx, address="A345")
            flow_id = await start_automatic(hass, tx, rx)
            await capture_first_press(hass, flow_id, rx, 0xA345, 7)
            capture_speed_1(rx, 0xA345, 0)
            result = await wait_for_step(hass, flow_id, "review")
            assert result["type"] is FlowResultType.ABORT, result
            assert result["reason"] == "already_configured"
            assert len(hass.config_entries.async_entries(DOMAIN)) == 1
            assert (rx.subscription_attempts, rx.unsubscribes) == (2, 2)
            tx.send.assert_not_called()

    exercise(scenario)


def test_automatic_review_rechecks_duplicates(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            first, _ = await reach_review(hass, tx, rx, 0xA345)
            second, _ = await reach_review(hass, tx, rx, 0xA345)
            result = await choose(hass, second, "prepare_test")
            assert result["step_id"] == "prepare_test"
            result = await complete(hass, first)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            assert result["result"].data["rx"] == reference(hass, rx)
            result = await choose(hass, second, "test_transmission")
            assert result["type"] is FlowResultType.ABORT, result
            assert result["reason"] == "already_configured"
            assert len(hass.config_entries.async_entries(DOMAIN)) == 1
            tx.send.assert_not_called()

    exercise(scenario)


def test_automatic_review_concurrent_confirmation_creates_one_entry(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            first, _ = await reach_review(hass, tx, rx, 0xA345)
            second, _ = await reach_review(hass, tx, rx, 0xA345)
            results = await asyncio.gather(
                *(complete(hass, flow_id) for flow_id in (first, second))
            )
            created = [r for r in results if r["type"] is FlowResultType.CREATE_ENTRY]
            aborted = [r for r in results if r["type"] is FlowResultType.ABORT]
            assert len(created) == len(aborted) == 1, results
            assert aborted[0]["reason"] in ("already_configured", "already_in_progress")
            assert len(hass.config_entries.async_entries(DOMAIN)) == 1
            tx.send.assert_not_called()

    exercise(scenario)


@pytest.mark.parametrize("failure", ["unavailable", "error", "uncertain", "cancel"])
def test_automatic_transmission_failure_and_cancellation(exercise, failure):
    async def scenario(home):
        async with home() as hass:
            tx, rx = BenchTransmitter("Bench TX"), Receiver("Bench RX")
            await add_radios(hass, tx, rx)
            flow_id, _ = await reach_review(hass, tx, rx, 0xA345)
            sending = asyncio.Event()

            async def send(command):
                sending.set()
                await asyncio.Future()

            if failure == "unavailable":
                await set_available(hass, tx, False)
            elif failure == "error":
                tx.send.side_effect = HomeAssistantError(
                    translation_domain=rf.DOMAIN,
                    translation_key="unsupported_frequency",
                )
            elif failure == "uncertain":
                tx.send.side_effect = TimeoutError("send outcome unknown")
            else:
                tx.send.side_effect = send

            result = await choose(hass, flow_id, "prepare_test")
            assert result["step_id"] == "prepare_test"
            result = await choose(hass, flow_id, "test_transmission")
            assert result["type"] is FlowResultType.SHOW_PROGRESS, result
            if failure == "cancel":
                await asyncio.wait_for(sending.wait(), timeout=3)
                hass.config_entries.flow.async_abort(flow_id)
                await hass.async_block_till_done()
            else:
                expected = {
                    "unavailable": "transmitter_unavailable",
                    "error": "test_failed",
                    "uncertain": "test_uncertain",
                }
                result = await wait_for_step(hass, flow_id, "test_recovery")
                assert result["type"] is FlowResultType.MENU
                await assert_reason(hass, result, expected[failure])
                hass.config_entries.flow.async_abort(flow_id)
            assert not async_get_transport(hass)._bindings
            assert not hass.config_entries.async_entries(DOMAIN)
            assert tx.send.await_count == (failure != "unavailable")

    exercise(scenario)


def test_manual_tx_only_can_test_decline_and_repeat(exercise):
    async def scenario(home):
        async with home() as hass:
            tx = BenchTransmitter("Bench TX")
            await add_radios(hass, tx)
            form = await start_flow(hass)
            flow_id = form["flow_id"]
            manager = hass.config_entries.flow
            result = await manager.async_configure(
                flow_id, manual_form_data(form, tx, name="Study")
            )
            assert result["step_id"] == "review_manual", result
            assert result["description_placeholders"]["name"] == "Study"
            assert "prepare_test" in result["menu_options"]
            for expected_sends in (1, 2):
                result = await choose(hass, flow_id, "prepare_test")
                assert result["step_id"] == "prepare_test"
                assert tx.send.await_count == expected_sends - 1
                await choose(hass, flow_id, "test_transmission")
                result = await wait_for_step(hass, flow_id, "test_result")
                assert result["step_id"] == "test_result"
                assert tx.send.await_count == expected_sends
                result = await choose(hass, flow_id, "decline_test")
                assert result["step_id"] == "test_recovery"
                assert "prepare_test" in result["menu_options"]
                assert "manual_address" in result["menu_options"]
                assert "change_connection_menu" in result["menu_options"]
            result = await choose(hass, flow_id, "review")
            assert result["step_id"] == "review_manual"
            result = await choose(hass, flow_id, "finish")
            assert result["step_id"] == "finish_without_sync"
            assert "failed" in str(result["description_placeholders"]).lower()
            result = await complete(hass, flow_id, finish=result)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            assert tx.send.await_count == 2
            assert result["result"].data["rx"] is None

    exercise(scenario)


def test_manual_changes_keep_context_and_invalidate_test_evidence(exercise):
    async def scenario(home):
        async with home() as hass:
            tx, other_tx = BenchTransmitter("First TX"), BenchTransmitter("Second TX")
            rx = Receiver("Bench RX")
            await add_radios(hass, tx, other_tx, rx)
            form = await start_flow(hass)
            flow_id = form["flow_id"]
            manager = hass.config_entries.flow
            await manager.async_configure(flow_id, form_data(tx, rx, name="Study"))
            await choose(hass, flow_id, "prepare_test")
            await choose(hass, flow_id, "test_transmission")
            await wait_for_step(hass, flow_id, "test_result")
            await choose(hass, flow_id, "review")
            await choose(hass, flow_id, "change_identification")
            await choose(hass, flow_id, "change_connection_menu")
            result = await choose(hass, flow_id, "back_to_connection_origin")
            if result["step_id"] != "review_manual":
                result = await choose(hass, flow_id, "review")
            assert result["step_id"] == "review_manual"
            assert (
                "sent but not confirmed"
                in str(result["description_placeholders"]).lower()
            )

            await choose(hass, flow_id, "change_identification")
            await choose(hass, flow_id, "change_connection_menu")
            await choose(hass, flow_id, "change_connection")
            result = await manager.async_configure(
                flow_id, {"rf_connection": form_data(other_tx, rx)["rf_connection"]}
            )
            if result["step_id"] != "review_manual":
                result = await choose(hass, flow_id, "review")
            assert result["description_placeholders"]["name"] == "Study"
            assert result["description_placeholders"]["address"] == "01234"
            assert "not tested" in str(result["description_placeholders"]).lower()
            await choose(hass, flow_id, "prepare_test")
            await choose(hass, flow_id, "test_transmission")
            await wait_for_step(hass, flow_id, "test_result")
            await choose(hass, flow_id, "review")

            await choose(hass, flow_id, "change_identification")
            await choose(hass, flow_id, "manual_address")
            result = await manager.async_configure(flow_id, {"address": "0x2345"})
            assert result["step_id"] == "review_manual"
            assert result["description_placeholders"]["address"] == "02345"
            assert "not tested" in str(result["description_placeholders"]).lower()
            result = await complete(hass, flow_id)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            assert result["result"].data["tx"] == reference(hass, other_tx)
            assert result["result"].data["rx"] == reference(hass, rx)
            assert result["result"].title == "Study"
            tx.send.assert_awaited_once()
            other_tx.send.assert_awaited_once()

    exercise(scenario)


def test_automatic_receiver_replacement_requires_identity_reconfirmation(exercise):
    async def scenario(home):
        async with home() as hass:
            tx = BenchTransmitter("Bench TX")
            rx, other_rx = Receiver("Bench RX"), Receiver("Other RX")
            await add_radios(hass, tx, rx, other_rx)
            flow_id, _ = await reach_review(hass, tx, rx, 0xA345)
            await choose(hass, flow_id, "change_identification")
            await choose(hass, flow_id, "change_connection_menu")
            await choose(hass, flow_id, "change_connection")
            manager = hass.config_entries.flow
            result = await manager.async_configure(
                flow_id, {"rf_connection": form_data(tx, other_rx)["rf_connection"]}
            )
            assert result["step_id"] == "change_identification"
            assert "review" not in result["menu_options"]
            assert "prepare_identification" in result["menu_options"]
            result = await choose(hass, flow_id, "manual_address")
            assert result["step_id"] == "manual_address"
            address = next(
                key for key in result["data_schema"].schema if key.schema == "address"
            )
            assert address.description["suggested_value"] == "0A345"
            result = await manager.async_configure(flow_id, {"address": "0A345"})
            assert result["step_id"] == "review_manual"
            result = await complete(hass, flow_id)
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["result"].data["rx"] == reference(hass, other_rx)
            tx.send.assert_not_called()

    exercise(scenario)


def test_add_form_groups_compatible_radios_with_friendly_labels(exercise):
    async def scenario(home):
        async with home() as hass:
            first, second = BenchTransmitter("Bench One"), BenchTransmitter("Bench Two")
            bad_tx = IncompatibleTransmitter("Wrong band TX")
            rx = Receiver("Remote Receiver")
            await add_radios(hass, first, second, bad_tx, rx)
            registry = er.async_get(hass)
            areas = ar.async_get(hass)
            for transmitter, area in ((first, "Office"), (second, "Workshop")):
                registry.async_update_entity(
                    transmitter.entity_id,
                    name="RF Transmitter",
                    area_id=areas.async_create(area).id,
                )
            await hass.async_block_till_done()
            form = await start_flow(hass)
            choices = section_fields(form, "rf_connection")
            tx_options = {
                option["value"]: option["label"]
                for option in choices["tx"][1].config["options"]
            }
            assert set(tx_options) == {first.entity_id, second.entity_id}
            assert "RF Transmitter" in tx_options[first.entity_id]
            assert "Office" in tx_options[first.entity_id]
            assert "Workshop" in tx_options[second.entity_id]
            assert any(
                option == {"value": rx.entity_id, "label": "Remote Receiver"}
                for option in choices["rx"][1].config["options"]
            )
            identification = section_fields(form, "identification")
            assert identification["address"][0].visible["field"] == "setup_method"

    exercise(scenario)


def test_rx_only_profile_requires_receiver_without_transmission_or_sync_toggle(
    exercise, monkeypatch
):
    async def scenario(home):
        async with home() as hass:
            rx = Receiver("Bench RX")
            await add_radios(hass, rx)
            integration = await loader.async_get_integration(hass, DOMAIN)
            module = await integration.async_get_platform("config_flow")
            hub_integration = await integration.async_get_platform("integration")
            catalog = hub_integration.builtin_catalog()
            profile = replace(
                catalog.profiles.resolve(next(iter(catalog.setup_profiles))),
                capabilities=frozenset({"rx"}),
                actions={},
                entities={},
            )
            fixture = replace(
                catalog,
                profiles=type(catalog.profiles)([profile]),
                setup_profiles={profile.ref: "Example receiver"},
            )
            monkeypatch.setattr(hub_integration, "builtin_catalog", lambda: fixture)
            assert module.async_get_catalog is hub_integration.async_get_catalog
            form = await start_flow(hass)
            flow_id = form["flow_id"]
            assert set(section_fields(form, "rf_connection")) == {"rx"}
            manager = hass.config_entries.flow
            missing = manual_form_data(form, None)
            with pytest.raises(InvalidData):
                await manager.async_configure(flow_id, missing)
            result = await manager.async_configure(
                flow_id, manual_form_data(form, None, rx)
            )
            assert result["step_id"] == "review_manual"
            assert "prepare_test" not in result["menu_options"]
            result = await choose(hass, flow_id, "finish_review")
            assert result["step_id"] == "finish_without_sync"
            result = await complete(hass, flow_id, finish=result)
            assert result["type"] is FlowResultType.CREATE_ENTRY
            entry = result["result"]
            await hass.async_block_till_done()
            assert entry.state is config_entries.ConfigEntryState.LOADED
            assert entry.data["rx"] == reference(hass, rx)
            assert entry.data.get("tx") is None
            assert rx.subscription_attempts == 1

    exercise(scenario)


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

            for language, timer_name, speed_button in (
                ("en", "1-hour timer", "Speed 1"),
                ("pt-BR", "Temporizador de 1 hora", "Velocidade 1"),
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
                    "component.rf_hub.config.step.user.sections.identification.data.address"
                ]
                assert (
                    "{button}"
                    in flow_translations[
                        "component.rf_hub.config.progress.capture_first"
                    ]
                )
                assert (
                    "{button}"
                    in flow_translations[
                        "component.rf_hub.config.progress.capture_second"
                    ]
                )
                assert (
                    "{address}"
                    in flow_translations[
                        "component.rf_hub.config.step.review.description"
                    ]
                )
                assert flow_translations[
                    "component.rf_hub.config.step.test_result.menu_options.confirm_test"
                ]
                assert flow_translations[
                    "component.rf_hub.config.step.test_result.menu_option_descriptions.confirm_test"
                ]
                selector_translations = await async_get_translations(
                    hass, language, "selector", {DOMAIN}
                )
                assert (
                    selector_translations[
                        "component.rf_hub.selector.identification_button.options.speed_1"
                    ]
                    == speed_button
                )
                assert (
                    speed_button.lower()
                    in selector_translations[
                        "component.rf_hub.selector.transmission_result.options.speed_1"
                    ].lower()
                )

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
            assert result["errors"]["base"] == "invalid_address"
            for field, candidate in (
                ("tx", bad_tx.entity_id),
                ("rx", tx.entity_id),
            ):
                data = form_data(tx)
                data["rf_connection"][field] = candidate
                with pytest.raises(InvalidData) as rejected:
                    await hass.config_entries.flow.async_configure(
                        flow["flow_id"], data
                    )
                assert rejected.value.schema_errors

            await set_available(hass, tx, False)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], form_data(tx, address="0xa")
            )
            assert result["step_id"] == "review_manual", result
            result = await complete(hass, flow["flow_id"])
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
                flow["flow_id"],
                {"rf_connection": {"tx": tx2.entity_id, "rx": stale_receiver}},
            )
            assert result["type"] is FlowResultType.FORM
            assert result["errors"]["base"] == "invalid_receiver"
            assert entry.data["tx"] == reference(hass, tx1)
            assert rx1.unsubscribes == 0

            rx2 = Receiver("Second RX")
            await add_radios(hass, rx2)
            flow = await start_flow(hass, source="reconfigure", entry_id=entry_id)
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"],
                {"rf_connection": {"tx": tx2.entity_id, "rx": rx2.entity_id}},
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
                flow["flow_id"],
                {"rf_connection": {"tx": tx2.entity_id, "rx": rx2.entity_id}},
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
            assert result["step_id"] == "review_manual", result
            result = await complete(hass, flow["flow_id"])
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
