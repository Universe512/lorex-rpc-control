"""Per-scene camera levels and a local siren default."""
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.exceptions import HomeAssistantError

from .entity import CameraEntity
from .siren_settings import DURATION_OPTION, MAX_DURATION, configured_duration, siren_enabled


async def async_setup_entry(hass, entry, async_add_entities):
    if getattr(entry.runtime_data, "profile_options", ()):
        if entry.runtime_data.capabilities.ir_channels:
            async_add_entities([InfraredBrightness(entry)])
        if entry.runtime_data.capabilities.delay:
            async_add_entities([SmartDelay(entry, "smart_delay")])
    if getattr(entry.runtime_data, "white_control", False):
        async_add_entities([WhiteBrightness(entry, "manual_white_brightness")])
    if await siren_enabled(hass, entry):
        async_add_entities([SirenDuration(entry)])


class SmartDelay(CameraEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Smart delay"
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 30
    _attr_native_max_value = 300
    _attr_native_step = 1
    key = "smart_delay"
    scheme = "AIMode"

    @property
    def native_value(self):
        return self.coordinator.data.get(self.key)

    @property
    def available(self):
        return (super().available and self.native_value is not None
                and self.coordinator.data.get("configured_scheme") == self.scheme)

    async def async_set_native_value(self, value):
        if (not self.available or type(value) not in (int, float)
                or not self._attr_native_min_value <= value <= self._attr_native_max_value
                or int(value) != value):
            raise HomeAssistantError("Check the current illumination mode and allowed range")
        if value != self.native_value:
            await self.coordinator.scene_setting(self.key, int(value))


class InfraredBrightness(SmartDelay):
    _attr_mode = NumberMode.SLIDER
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_icon = "mdi:brightness-percent"
    key = "ir_brightness"
    scheme = "InfraredMode"

    def __init__(self, entry):
        super().__init__(entry, self.key)
        dual = self.coordinator.capabilities.ir_channels == 2
        self._attr_name = "IR brightness (both)" if dual else "IR brightness"

    @property
    def available(self):
        return super().available and self.coordinator.data.get("ir_mode") == "Manual"


class WhiteBrightness(CameraEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "White brightness"
    _attr_mode = NumberMode.SLIDER
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_icon = "mdi:brightness-percent"

    @property
    def native_value(self):
        return self.coordinator.data.get("saved_percent")

    @property
    def available(self):
        return (super().available and self.coordinator.data.get("configured_scheme") == "WhiteMode"
                and self.coordinator.data.get("white_mode") == "Manual"
                and self.native_value is not None)

    async def async_set_native_value(self, value):
        if (not self.available or type(value) not in (int, float)
                or not 1 <= value <= 100 or int(value) != value):
            raise HomeAssistantError("Select Manual white light and enter 1 to 100 percent")
        if value != self.native_value:
            await self.coordinator.white_command("Manual", int(value))


class SirenDuration(CameraEntity, NumberEntity):
    _attr_name = "Siren duration"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = MAX_DURATION
    _attr_native_step = 1

    def __init__(self, entry):
        super().__init__(entry, "siren_duration")
        self._entry = entry

    @property
    def native_value(self):
        return configured_duration(self._entry)

    async def async_set_native_value(self, value):
        if type(value) not in (int, float) or not 1 <= value <= MAX_DURATION or int(value) != value:
            raise HomeAssistantError("Siren duration must be 1 to 300 whole seconds")
        if value != self.native_value:
            self.hass.config_entries.async_update_entry(
                self._entry, options={**self._entry.options, DURATION_OPTION: int(value)}
            )
            self.async_write_ha_state()
