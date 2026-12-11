"""Expose profile-defined fan actions and state in Home Assistant."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.fan import DIRECTION_FORWARD, FanEntity, FanEntityFeature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.percentage import percentage_to_ordered_list_item

from .contracts import Instance, RadioStatus
from .entity import RFHubEntity
from .profile import FanEntity as FanDefinition
from .profile import Profile, TimerButton
from .runtime import DeviceRuntime

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .integration import RFHubConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFHubConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the fans declared by the configured profile."""
    data = entry.runtime_data
    assert data is not None
    async_add_entities(
        create_fans(data.instance, data.profile, entry.title, data.device)
    )


def create_fans(
    instance: Instance, profile: Profile, name: str, runtime: DeviceRuntime
) -> list[RFHubFan]:
    """Build the fans declared by the resolved device profile."""
    timer_keys = [
        key
        for key, definition in profile.entities.items()
        if isinstance(definition, TimerButton)
    ]
    return [
        RFHubFan(instance, key, name, runtime, definition, timer_keys)
        for key, definition in profile.entities.items()
        if isinstance(definition, FanDefinition)
    ]


class RFHubFan(RFHubEntity, FanEntity):
    """Control a fan through its profile's action and effect mappings."""

    _attr_assumed_state = True
    _attr_name = None

    def __init__(
        self,
        instance: Instance,
        key: str,
        name: str,
        runtime: DeviceRuntime,
        definition: FanDefinition,
        timer_keys: list[str],
    ) -> None:
        super().__init__(instance, key, name, runtime)
        self._definition = definition
        self._speed_actions = list(definition.speed_actions)
        self._attr_speed_count = len(self._speed_actions)
        self._attr_supported_features = (
            FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
            | FanEntityFeature.SET_SPEED
        )
        if direction_actions := definition.direction_actions:
            self._attr_supported_features |= FanEntityFeature.DIRECTION
            self._initial_direction = (
                DIRECTION_FORWARD
                if DIRECTION_FORWARD in direction_actions
                else next(iter(direction_actions))
            )
        else:
            self._initial_direction = None
        # The Core validates legacy timer keys before handing over turn_on.
        self._attr_preset_modes = list(timer_keys) or None

    @property
    def percentage(self) -> int:
        """Return current speed or the initial off state."""
        return cast(int, self._runtime.snapshot.values.get("percentage", 0))

    @property
    def current_direction(self) -> str | None:
        """Return the direction currently known to the runtime."""
        if self._initial_direction is None:
            return None
        return cast(
            str,
            self._runtime.snapshot.values.get(
                "current_direction", self._initial_direction
            ),
        )

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Report whether the radio receiver is listening."""
        status = self._runtime.snapshot.rf_sync
        return {
            "rf_sync": "active" if status is RadioStatus.AVAILABLE else status.value
        }

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: object,
    ) -> None:
        """Turn on at the requested or most recent speed."""
        if percentage is not None:
            await self.async_set_percentage(percentage)
            return
        last_speed = cast(int, self._runtime.snapshot.values.get("last_speed", 1))
        await self._async_send_action(self._speed_actions[last_speed - 1])

    async def async_turn_off(self, **kwargs: object) -> None:
        """Send the profile's off action."""
        await self._async_send_action(self._definition.off_action)

    async def async_set_percentage(self, percentage: int) -> None:
        """Map a percentage request to an action in the profile."""
        if percentage == 0:
            await self.async_turn_off()
            return
        await self._async_send_action(
            percentage_to_ordered_list_item(self._speed_actions, percentage)
        )

    async def async_set_direction(self, direction: str) -> None:
        """Send one of the directions declared by the profile."""
        if (action := self._definition.direction_actions.get(direction)) is None:
            raise ServiceValidationError(f"Unsupported fan direction {direction!r}")
        await self._async_send_action(action)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Ignore timer presets in scenes while the fan is already on."""
