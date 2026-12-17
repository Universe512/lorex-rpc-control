from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN


class CameraEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, suffix):
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
            manufacturer="Lorex", model=self.coordinator.camera.model
        )

