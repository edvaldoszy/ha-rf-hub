"""Expose profile-defined timer actions as Home Assistant buttons."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription

from .contracts import Instance
from .entity import RFHubEntity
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
    """Add the buttons declared by the configured profile."""
    data = entry.runtime_data
    assert data is not None
    async_add_entities(
        create_buttons(data.instance, data.profile, entry.title, data.device)
    )


def create_buttons(
    instance: Instance, profile: Profile, name: str, runtime: DeviceRuntime
) -> list[RFHubButton]:
    """Build the buttons declared by the resolved device profile."""
    return [
        RFHubButton(instance, key, name, runtime, definition)
        for key, definition in profile.entities.items()
        if isinstance(definition, TimerButton)
    ]


class RFHubButton(RFHubEntity, ButtonEntity):
    """Send one timer action when a button is pressed."""

    def __init__(
        self,
        instance: Instance,
        key: str,
        name: str,
        runtime: DeviceRuntime,
        definition: TimerButton,
    ) -> None:
        super().__init__(instance, key, name, runtime)
        self._action = definition.action
        self.entity_description = ButtonEntityDescription(
            key=key,
            name=f"{definition.duration_hours}-hour timer",
            icon="mdi:timer-outline",
        )

    async def async_press(self) -> None:
        """Send the action without updating the fan state."""
        await self._async_send_action(self._action)
