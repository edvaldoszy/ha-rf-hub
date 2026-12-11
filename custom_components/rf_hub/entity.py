"""Common Home Assistant bindings for the device runtime."""

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .contracts import Action, Instance, RadioStatus, TransportError
from .runtime import DeviceRuntime, DeviceSnapshot


class RFHubEntity(Entity):
    """Attach an entity to a registered RF Hub device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, instance: Instance, key: str, name: str, runtime: DeviceRuntime
    ) -> None:
        super().__init__()
        self._runtime = runtime
        self._attr_unique_id = f"{instance.id}:{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, instance.id)}, name=name
        )
        self._attr_translation_key = key

    @property
    def available(self) -> bool:
        """Report whether actions can be sent."""
        return self._runtime.snapshot.transport.tx is RadioStatus.AVAILABLE

    async def async_added_to_hass(self) -> None:
        """Refresh the entity when the device snapshot changes."""
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self._async_snapshot_changed))

    @callback
    def _async_snapshot_changed(self, snapshot: DeviceSnapshot) -> None:
        self.async_write_ha_state()

    async def _async_send_action(self, action: str) -> None:
        try:
            await self._runtime.async_send(Action(action))
        except TransportError as error:
            raise HomeAssistantError(str(error)) from error
