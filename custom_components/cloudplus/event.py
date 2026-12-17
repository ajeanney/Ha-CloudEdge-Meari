"""Event platform for CloudEdge / Meari — doorbell presses."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CloudEdgeMeariCoordinator
from .entity import CloudEdgeMeariEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the doorbell event entity for doorbell cameras."""
    coord: CloudEdgeMeariCoordinator = hass.data[DOMAIN][entry.entry_id]
    if coord.is_doorbell:
        async_add_entities([CloudEdgeMeariDoorbellEvent(coord, entry)])


class CloudEdgeMeariDoorbellEvent(CloudEdgeMeariEntity, EventEntity):
    """Fires ``ring`` when the doorbell button is pressed."""

    _attr_name = "Doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring"]

    def __init__(
        self, coordinator: CloudEdgeMeariCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{coordinator.device_uuid}_doorbell"
        self._unsub_ring: Any = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub_ring = self._coordinator.register_ring_callback(self._handle_ring)

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        if self._unsub_ring:
            self._unsub_ring()

    @callback
    def _handle_ring(self) -> None:
        self._trigger_event("ring")
        self.async_write_ha_state()
