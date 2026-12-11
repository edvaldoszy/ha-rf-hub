"""RF Hub integration and standalone RF protocol definitions."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .integration import RFHubConfigEntry


async def async_setup_entry(hass: HomeAssistant, entry: RFHubConfigEntry) -> None:
    """Set up an RF Hub appliance in Home Assistant."""
    from .integration import async_setup_entry as setup_entry

    await setup_entry(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: RFHubConfigEntry) -> bool:
    """Unload an RF Hub appliance from Home Assistant."""
    from .integration import async_unload_entry as unload_entry

    return await unload_entry(hass, entry)
