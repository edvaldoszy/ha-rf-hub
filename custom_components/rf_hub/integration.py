"""Connect Home Assistant config entries to the shared RF Hub runtime."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field

from homeassistant.components import button, fan
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.util.hass_dict import HassKey

from .const import CONF_IDENTITY, CONF_PROFILE, CONF_RX, CONF_TX, DOMAIN
from .contracts import ContractError, DefinitionRef, Instance
from .profile import Catalog, Profile, builtin_catalog
from .runtime import DeviceRuntime, RFHubRuntime
from .transport import async_get_transport

_LOGGER = logging.getLogger(__name__)
# The component entry points raise on platform failure. ConfigEntries forwarding
# logs per-platform failures internally and does not return their outcome.
_PLATFORM_SETUPS = (
    (Platform.FAN, fan.async_setup_entry),
    (Platform.BUTTON, button.async_setup_entry),
)


@dataclass(slots=True)
class EntryData:
    instance: Instance
    profile: Profile
    device: DeviceRuntime


type RFHubConfigEntry = ConfigEntry[EntryData | None]


@dataclass(slots=True)
class _Hub:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    catalog: Catalog | None = None
    runtime: RFHubRuntime | None = None


_HUB_KEY: HassKey[_Hub] = HassKey(DOMAIN)


def _get_hub(hass: HomeAssistant) -> _Hub:
    if (hub := hass.data.get(_HUB_KEY)) is None:
        hub = hass.data[_HUB_KEY] = _Hub()
    return hub


async def async_get_catalog(hass: HomeAssistant) -> Catalog:
    """Read the embedded catalog off the event loop, once per Home Assistant."""
    hub = _get_hub(hass)
    async with hub.lock:
        if hub.catalog is None:
            hub.catalog = await hass.async_add_executor_job(builtin_catalog)
        return hub.catalog


async def async_get_runtime(hass: HomeAssistant) -> RFHubRuntime:
    """Return the runtime shared by installed devices and setup previews."""
    hub = _get_hub(hass)
    if hub.runtime is None:
        catalog = await async_get_catalog(hass)
        if hub.runtime is None:
            hub.runtime = RFHubRuntime(catalog, async_get_transport(hass))
    return hub.runtime


def _instance_from_entry(entry: RFHubConfigEntry) -> Instance:
    profile = entry.data[CONF_PROFILE]
    identity = entry.data[CONF_IDENTITY]
    tx = entry.data.get(CONF_TX)
    if not isinstance(profile, Mapping):
        raise ContractError(CONF_PROFILE, "expected a mapping")
    if not isinstance(identity, Mapping):
        raise ContractError(CONF_IDENTITY, "expected a mapping")
    return Instance(
        entry.entry_id,
        DefinitionRef(profile["id"], profile["revision"]),
        identity,
        tx,
        entry.data.get(CONF_RX),
    )


async def async_setup_entry(hass: HomeAssistant, entry: RFHubConfigEntry) -> None:
    """Bind the appliance and bring up every entity platform."""
    try:
        instance = _instance_from_entry(entry)
        catalog = await async_get_catalog(hass)
        profile = catalog.profiles.resolve(instance.profile)
        if "tx" in profile.capabilities and instance.tx_id is None:
            raise ContractError(CONF_TX, "a transmitter is required")
        runtime = await async_get_runtime(hass)
        device = runtime.register(instance)
    except (KeyError, ValueError) as err:
        raise ConfigEntryError(f"Invalid RF Hub configuration: {err}") from err
    except OSError as err:
        raise ConfigEntryNotReady("Could not read the RF Hub profile catalog") from err

    entry.runtime_data = EntryData(instance, profile, device)
    attempted: list[Platform] = []
    try:
        for platform, setup in _PLATFORM_SETUPS:
            attempted.append(platform)
            await asyncio.create_task(
                setup(hass, entry), name=f"rf_hub setup {platform}"
            )
    except (Exception, asyncio.CancelledError):
        try:
            if not await hass.config_entries.async_unload_platforms(entry, attempted):
                _LOGGER.error(
                    "Could not unload all RF Hub platforms for %s", entry.title
                )
        finally:
            device.close()
            entry.runtime_data = None
        raise


async def async_unload_entry(hass: HomeAssistant, entry: RFHubConfigEntry) -> bool:
    """Unload entities before releasing their shared-radio binding."""
    if not await hass.config_entries.async_unload_platforms(
        entry, [platform for platform, _ in _PLATFORM_SETUPS]
    ):
        return False
    if entry.runtime_data is not None:
        entry.runtime_data.device.close()
        entry.runtime_data = None
    return True
