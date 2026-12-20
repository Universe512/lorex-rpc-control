"""Persistent automatic lighting choices for the active camera scene."""
from homeassistant.components.button import ButtonEntity

from .entity import CameraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.runtime_data.white_control:
        if entry.runtime_data.capabilities.smart:
            async_add_entities([LightingPreset(entry, "smart_illumination", "Light · Smart mode", "Smart", "mdi:lightbulb-auto")])
        async_add_entities([
            LightingPreset(entry, "dusk_to_dawn", "Light · Dusk to dawn", "Auto", "mdi:weather-sunset"),
            LightingPreset(entry, "auto_ir", "Light · Auto IR", "AutoIR", "mdi:weather-night"),
        ])


class LightingPreset(CameraEntity, ButtonEntity):
    def __init__(self, entry, suffix, name, choice, icon):
        super().__init__(entry, suffix)
        self._attr_name = name
        self._attr_icon = icon
        self._choice = choice

    async def async_press(self):
        await self.coordinator.lighting_command(self._choice)
