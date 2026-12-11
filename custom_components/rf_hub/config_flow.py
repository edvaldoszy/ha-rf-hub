"""Configure an RF device and replace its radio bindings."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant import config_entries
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import translation
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_IDENTITY,
    CONF_PROFILE,
    CONF_RX,
    CONF_TX,
    DOMAIN,
    VENTISOL_PROFILE,
)
from .contracts import DefinitionRef, Instance, RadioDirection, RadioTarget
from .integration import async_get_catalog
from .profile import StructuredStrategy
from .transport import RadioCandidate, async_get_transport
from .ventisol_rf32 import format_address

_ADDRESS = re.compile(r"(?:0x)?([0-9a-f]{1,5})", re.IGNORECASE | re.ASCII)
_DIRECTIONS = {CONF_TX: RadioDirection.TX, CONF_RX: RadioDirection.RX}
_NO_RECEIVER = "none"
_PROFILE_NAME = "Ventisol Aires"


def _selector(options: list[SelectOptionDict]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
    )


class RFHubConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create one config entry per device."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Select a profile, enter the device identity, and choose radios."""
        return await self._async_device_form("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change radios for a device that is already configured."""
        return await self._async_device_form(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

    async def _async_device_form(
        self,
        step: str,
        user_input: dict[str, Any] | None,
        entry: config_entries.ConfigEntry | None = None,
    ) -> config_entries.ConfigFlowResult:
        catalog = await async_get_catalog(self.hass)
        try:
            profile_ref = (
                DefinitionRef(**entry.data[CONF_PROFILE]) if entry else VENTISOL_PROFILE
            )
            strategy = catalog.strategy(profile_ref)
        except (KeyError, TypeError, ValueError):
            return self.async_abort(reason="invalid_profile")
        if not isinstance(strategy, StructuredStrategy):
            return self.async_abort(reason="invalid_profile")

        codec = strategy.codec
        transport = async_get_transport(self.hass)
        candidates = {
            key: transport.async_discover(
                direction, codec.frequency_hz, codec.modulation
            )
            for key, direction in _DIRECTIONS.items()
        }
        errors: dict[str, str] = {}
        if not candidates[CONF_TX]:
            errors["base"] = "no_transmitters"

        suggested = dict(user_input or {})
        if user_input is not None:
            links: dict[str, str | None] = {}
            for key, direction in _DIRECTIONS.items():
                reference = user_input.get(key)
                if key == CONF_RX and reference in (None, "", _NO_RECEIVER):
                    links[key] = None
                    continue
                if reference and (
                    radio := transport.async_validate(
                        direction,
                        RadioTarget(reference, codec.frequency_hz, codec.modulation),
                    )
                ):
                    links[key] = radio.reference
                    suggested[key] = radio.entity_id
                elif key != CONF_TX or candidates[CONF_TX]:
                    errors[key] = (
                        "invalid_transmitter" if key == CONF_TX else "invalid_receiver"
                    )

            if entry is not None:
                if not errors:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates=links,
                        reload_even_if_entry_is_unchanged=False,
                    )
            else:
                if user_input.get(CONF_PROFILE) != profile_ref.id:
                    errors[CONF_PROFILE] = "invalid_profile"
                name = user_input.get(CONF_NAME, "").strip()
                if not name:
                    errors[CONF_NAME] = "invalid_name"
                match = _ADDRESS.fullmatch(user_input.get(CONF_ADDRESS, "").strip())
                if match is None:
                    errors[CONF_ADDRESS] = "invalid_address"
                else:
                    address = int(match[1], 16)
                    suggested[CONF_ADDRESS] = format_address(address)
                    if not errors:
                        return await self._async_create_device(
                            strategy, profile_ref, address, name, links
                        )

        return await self._async_show_device_form(
            step, profile_ref, entry, candidates, suggested, errors
        )

    async def _async_show_device_form(
        self,
        step: str,
        profile_ref: DefinitionRef,
        entry: config_entries.ConfigEntry | None,
        candidates: Mapping[str, tuple[RadioCandidate, ...]],
        suggested: dict[str, Any],
        errors: dict[str, str],
    ) -> config_entries.ConfigFlowResult:
        labels = await translation.async_get_translations(
            self.hass, self.hass.config.language, "selector", [DOMAIN]
        )
        prefix = f"component.{DOMAIN}.selector.radio_status.options."
        offline = labels.get(prefix + "offline", "Offline")
        missing = labels.get(prefix + "missing", "Unavailable or incompatible")
        no_receiver = labels.get(prefix + "none", "No receiver")

        fields = {}
        if entry is None:
            fields.update(
                {
                    probatio.Required(CONF_PROFILE, default=profile_ref.id): _selector(
                        [SelectOptionDict(value=profile_ref.id, label=_PROFILE_NAME)]
                    ),
                    probatio.Required(CONF_NAME, default=_PROFILE_NAME): str,
                    probatio.Required(CONF_ADDRESS): str,
                }
            )

        registry = er.async_get(self.hass)
        for key, radios in candidates.items():
            options = [
                SelectOptionDict(
                    value=radio.entity_id,
                    label=radio.entity_id
                    if radio.available
                    else f"{radio.entity_id} ({offline})",
                )
                for radio in radios
            ]
            if entry is not None and (saved := entry.data.get(key)):
                current = er.async_resolve_entity_id(registry, saved) or saved
                if not any(option["value"] == current for option in options):
                    options.append(
                        SelectOptionDict(value=current, label=f"{current} ({missing})")
                    )
                suggested.setdefault(key, current)
            if key == CONF_RX:
                options.insert(
                    0, SelectOptionDict(value=_NO_RECEIVER, label=no_receiver)
                )
                fields[probatio.Optional(key, default=_NO_RECEIVER)] = _selector(
                    options
                )
            elif options:
                fields[probatio.Required(key)] = _selector(options)

            if not any(option["value"] == suggested.get(key) for option in options):
                suggested.pop(key, None)

        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), suggested
            ),
            errors=errors,
        )

    async def _async_create_device(
        self,
        strategy: StructuredStrategy,
        profile_ref: DefinitionRef,
        address: int,
        name: str,
        links: dict[str, str | None],
    ) -> config_entries.ConfigFlowResult:
        identity = {CONF_ADDRESS: address}
        unique_id = f"{profile_ref.id}:{format_address(address)}"
        strategy.validate_instance(
            Instance(unique_id, profile_ref, identity, links[CONF_TX], links[CONF_RX])
        )
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=name,
            data={
                CONF_PROFILE: {"id": profile_ref.id, "revision": profile_ref.revision},
                CONF_IDENTITY: identity,
                **links,
            },
        )
