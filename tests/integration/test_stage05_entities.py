"""Exercise the profile adapters through Home Assistant services and state."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from homeassistant import auth, config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import button, fan
from homeassistant.components.fan import FanEntityFeature
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.state import async_reproduce_state
from homeassistant.runner import create_event_loop
from homeassistant.setup import async_setup_component

from custom_components.rf_hub.button import create_buttons
from custom_components.rf_hub.contracts import (
    Action,
    DefinitionRef,
    Effect,
    Instance,
    RadioStatus,
    TransportError,
    TransportFailureKind,
    TransportStatus,
)
from custom_components.rf_hub.fan import create_fans
from custom_components.rf_hub.profile import FanEntity, TimerButton, builtin_catalog
from custom_components.rf_hub.runtime import DeviceSnapshot, StateOrigin

VENTISOL = DefinitionRef("ventisol.aires", 1)
AVAILABLE = RadioStatus.AVAILABLE
UNAVAILABLE = RadioStatus.UNAVAILABLE
DISABLED = RadioStatus.DISABLED


class SimulatedRuntime:
    def __init__(self, profile, *, tx=AVAILABLE, rx=AVAILABLE):
        self.profile = profile
        self.snapshot = DeviceSnapshot({}, {}, TransportStatus(tx=tx, rx=rx))
        self.listeners = []
        self.sent = []
        self.on_send = None

    def subscribe(self, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def publish(self, snapshot):
        self.snapshot = snapshot
        for listener in self.listeners.copy():
            listener(snapshot)

    def observe(self, **values):
        self._apply(values, StateOrigin.RX_OBSERVED)

    def receive_action(self, action):
        command = self.profile.actions[action].command
        self._apply(self.profile.rx_effects[command].changes, StateOrigin.RX_OBSERVED)

    def _apply(self, values, origin):
        if values:
            self.publish(
                replace(
                    self.snapshot,
                    values={**self.snapshot.values, **values},
                    origins={**self.snapshot.origins, **dict.fromkeys(values, origin)},
                )
            )

    def status(self, **changes):
        self.publish(
            replace(
                self.snapshot, transport=replace(self.snapshot.transport, **changes)
            )
        )

    async def async_send(self, action):
        self.sent.append(action)
        if self.on_send is not None:
            await self.on_send(action)
            return
        self._apply(
            self.profile.actions[action.id].effect.changes, StateOrigin.TX_ASSUMED
        )


@pytest.fixture
def exercise(tmp_path):
    async def run(scenario):
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        loader.async_setup(hass)
        assert await async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        try:
            assert await async_setup_component(hass, "fan", {})
            assert await async_setup_component(hass, "button", {})
            await scenario(hass)
        finally:
            await hass.async_block_till_done()
            await hass.async_stop(force=True)

    def execute(scenario):
        with asyncio.Runner(loop_factory=create_event_loop) as runner:
            runner.run(asyncio.wait_for(run(scenario), timeout=10))

    return execute


def profile_and_instance():
    profile = builtin_catalog().profiles.resolve(VENTISOL)
    instance = Instance("aires-1", profile.ref, {"address": 123}, "tx", "rx")
    return profile, instance


async def add_entities(hass, profile, instance, runtime, name="Living Room"):
    (fan_entity,) = create_fans(instance, profile, name, runtime)
    buttons = create_buttons(instance, profile, name, runtime)
    await hass.data[fan.DATA_COMPONENT].async_add_entities([fan_entity])
    await hass.data[button.DATA_COMPONENT].async_add_entities(buttons)
    await hass.async_block_till_done()
    return fan_entity, buttons


async def call(hass, entity, service, **data):
    await hass.services.async_call(
        entity.entity_id.split(".")[0],
        service,
        {"entity_id": entity.entity_id, **data},
        blocking=True,
    )


def published(hass, entity):
    state = hass.states.get(entity.entity_id)
    assert state is not None
    return state


def test_initial_state_and_features(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile)
        entity, buttons = await add_entities(hass, profile, instance, runtime)
        state = published(hass, entity)
        assert state.state == "off"
        assert state.attributes["percentage"] == 0
        assert state.attributes["direction"] == "forward"
        assert state.attributes["assumed_state"] is True
        assert state.attributes["rf_sync"] == "active"
        assert state.attributes["supported_features"] == (
            FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
            | FanEntityFeature.SET_SPEED
            | FanEntityFeature.DIRECTION
        )
        assert entity.speed_count == 6
        assert len(buttons) == 3
        assert runtime.sent == []
        await call(hass, entity, "turn_on")
        assert runtime.sent == [Action("speed_1")]

    exercise(scenario)


def test_speed_boundaries_direction_and_memory(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile)
        entity, _ = await add_entities(hass, profile, instance, runtime)
        for low, high, speed, reported in (
            (1, 16, 1, 17),
            (17, 33, 2, 33),
            (34, 50, 3, 50),
            (51, 66, 4, 67),
            (67, 83, 5, 83),
            (84, 100, 6, 100),
        ):
            for requested in (low, high):
                await call(hass, entity, "set_percentage", percentage=requested)
                assert runtime.sent[-1] == Action(f"speed_{speed}")
                assert published(hass, entity).attributes["percentage"] == reported

        await call(hass, entity, "set_percentage", percentage=0)
        assert runtime.sent[-1] == Action("off")
        await call(hass, entity, "set_direction", direction="reverse")
        assert runtime.sent[-1] == Action("reverse")
        assert published(hass, entity).state == "off"
        await call(hass, entity, "turn_on")
        assert runtime.sent[-1] == Action("speed_6")
        assert published(hass, entity).attributes["direction"] == "reverse"

        sends = len(runtime.sent)
        runtime.observe(percentage=50, last_speed=3, current_direction="forward")
        assert published(hass, entity).attributes["percentage"] == 50
        assert len(runtime.sent) == sends
        await call(hass, entity, "turn_off")
        await call(hass, entity, "turn_on")
        assert runtime.sent[-2:] == [Action("off"), Action("speed_3")]

    exercise(scenario)


def test_timers_are_only_sent_by_buttons(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile)
        entity, buttons = await add_entities(hass, profile, instance, runtime)
        initial = runtime.snapshot
        for timer, action in zip(
            buttons, ("timer_1h", "timer_2h", "timer_4h"), strict=True
        ):
            await call(hass, timer, "press")
            assert runtime.sent[-1] == Action(action)
            assert runtime.snapshot is initial
        assert runtime.sent == [
            Action("timer_1h"),
            Action("timer_2h"),
            Action("timer_4h"),
        ]
        runtime.receive_action("timer_4h")
        assert runtime.snapshot is initial
        assert len(runtime.sent) == 3

        await async_reproduce_state(
            hass,
            [
                State(
                    entity.entity_id,
                    "on",
                    {
                        "percentage": 50,
                        "preset_mode": "timer_1h",
                        "direction": "reverse",
                    },
                ),
                published(hass, buttons[0]),
            ],
        )
        assert runtime.sent[3:] == [Action("speed_3"), Action("reverse")]
        await async_reproduce_state(
            hass,
            State(
                entity.entity_id,
                "on",
                {"percentage": 83, "preset_mode": "timer_4h", "direction": "reverse"},
            ),
        )
        assert runtime.sent[5:] == [Action("speed_5")]
        assert published(hass, entity).attributes["preset_mode"] is None

    exercise(scenario)


def test_radio_status_changes_are_independent(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile, rx=DISABLED)
        entity, buttons = await add_entities(hass, profile, instance, runtime)
        assert published(hass, entity).attributes["rf_sync"] == "disabled"
        runtime.status(rx=UNAVAILABLE)
        assert published(hass, entity).attributes["rf_sync"] == "unavailable"
        assert all(item.available for item in (entity, *buttons))
        await call(hass, entity, "turn_on", percentage=50)
        await call(hass, buttons[1], "press")
        assert runtime.sent == [Action("speed_3"), Action("timer_2h")]

        runtime.status(rx=AVAILABLE, tx=UNAVAILABLE)
        assert all(
            published(hass, item).state == "unavailable" for item in (entity, *buttons)
        )
        runtime.observe(percentage=100, last_speed=6)
        runtime.status(tx=AVAILABLE)
        assert all(item.available for item in (entity, *buttons))
        state = published(hass, entity)
        assert state.attributes["rf_sync"] == "active"
        assert state.attributes["percentage"] == 100
        assert len(runtime.sent) == 2

    exercise(scenario)


def test_failed_tx_and_snapshot_published_during_tx(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile)
        entity, buttons = await add_entities(hass, profile, instance, runtime)

        async def fail(_action):
            raise TransportError(TransportFailureKind.FAILED, "simulated send failure")

        runtime.observe(percentage=33, last_speed=2)
        runtime.on_send = fail
        with pytest.raises(HomeAssistantError):
            await call(hass, entity, "turn_off")
        assert published(hass, entity).attributes["percentage"] == 33
        with pytest.raises(HomeAssistantError):
            await call(hass, buttons[0], "press")

        async def receive_during_tx(_action):
            await asyncio.sleep(0)
            runtime.observe(percentage=100, last_speed=6)

        runtime.on_send = receive_during_tx
        await call(hass, entity, "set_percentage", percentage=50)
        assert published(hass, entity).attributes["percentage"] == 100
        assert runtime.sent == [Action("off"), Action("timer_1h"), Action("speed_3")]

    exercise(scenario)


def test_entity_identity_grouping_and_restore(exercise):
    async def scenario(hass):
        profile, instance = profile_and_instance()
        runtime = SimulatedRuntime(profile)
        runtime.observe(percentage=67, last_speed=4, current_direction="reverse")
        entity, buttons = await add_entities(hass, profile, instance, runtime)
        original = (entity, *buttons)
        assert published(hass, entity).attributes["percentage"] == 67
        assert published(hass, entity).attributes["direction"] == "reverse"
        assert [item.unique_id for item in original] == [
            "aires-1:fan",
            "aires-1:timer_1h",
            "aires-1:timer_2h",
            "aires-1:timer_4h",
        ]
        assert all(
            item.device_info.identifiers == {("rf_hub", "aires-1")} for item in original
        )
        assert all(item.device_info.name == "Living Room" for item in original)

        reconfigured = replace(instance, tx_id="other-tx", rx_id="other-rx")
        renamed = (
            *create_fans(reconfigured, profile, "New name", runtime),
            *create_buttons(reconfigured, profile, "New name", runtime),
        )
        assert [item.unique_id for item in renamed] == [
            item.unique_id for item in original
        ]
        assert all(item.device_info.name == "New name" for item in renamed)
        other_instance = replace(instance, id="aires-2", identity={"address": 124})
        (other,) = create_fans(other_instance, profile, "Living Room", runtime)
        assert other.unique_id != entity.unique_id
        assert other.device_info.identifiers != entity.device_info.identifiers

        assert len(runtime.listeners) == 4
        for item in original:
            await item.async_remove()
        assert runtime.listeners == []
        removed_states = [hass.states.get(item.entity_id) for item in original]
        runtime.observe(percentage=83, last_speed=5)
        assert [hass.states.get(item.entity_id) for item in original] == removed_states

        restored, restored_buttons = await add_entities(
            hass, profile, reconfigured, runtime, "New name"
        )
        assert restored.unique_id == entity.unique_id
        assert published(hass, restored).attributes["percentage"] == 83
        assert published(hass, restored).attributes["direction"] == "reverse"
        for item in (restored, *restored_buttons):
            await item.async_remove()

        fresh = SimulatedRuntime(profile)
        new_entity, _ = await add_entities(
            hass, profile, reconfigured, fresh, "New name"
        )
        assert published(hass, new_entity).state == "off"
        assert published(hass, new_entity).attributes["direction"] == "forward"
        assert runtime.sent == fresh.sent == []

    exercise(scenario)


def test_alternate_profile_drives_actions_without_direction(exercise):
    async def scenario(hass):
        base, instance = profile_and_instance()
        profile = replace(
            base,
            ref=DefinitionRef("test.simple", 1),
            actions={
                "stop": base.actions["off"],
                "run": replace(
                    base.actions["speed_1"],
                    effect=Effect({"percentage": 100, "last_speed": 1}),
                ),
                "schedule": base.actions["timer_1h"],
            },
            entities={
                "motor": FanEntity("stop", ("run",), {}),
                "schedule_button": TimerButton("schedule", 1),
            },
        )
        instance = replace(instance, profile=profile.ref)
        runtime = SimulatedRuntime(profile)
        entity, (schedule_button,) = await add_entities(
            hass, profile, instance, runtime
        )
        assert schedule_button.unique_id == "aires-1:schedule_button"
        assert entity.speed_count == 1
        assert entity.unique_id == "aires-1:motor"
        assert entity.supported_features == (
            FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
            | FanEntityFeature.SET_SPEED
        )
        assert "direction" not in published(hass, entity).attributes
        await call(hass, entity, "turn_on", percentage=100)
        await call(hass, schedule_button, "press")
        await call(hass, entity, "turn_off")
        assert runtime.sent == [Action("run"), Action("schedule"), Action("stop")]

    exercise(scenario)


@pytest.mark.parametrize("locale", ["en", "pt-BR"])
def test_timer_translation_keys_match_profile(locale):
    profile, instance = profile_and_instance()
    buttons = create_buttons(
        instance, profile, "Living Room", SimulatedRuntime(profile)
    )
    path = (
        Path(__file__).parents[2]
        / "custom_components"
        / "rf_hub"
        / "translations"
        / f"{locale}.json"
    )
    translated = json.loads(path.read_text(encoding="utf-8"))["entity"]["button"]
    assert set(translated) == {item.translation_key for item in buttons}
    assert all(entry["name"] for entry in translated.values())
