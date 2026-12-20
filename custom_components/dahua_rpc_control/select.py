"""Select the saved operating mode without relying on the light dialog."""
from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .entity import CameraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.runtime_data.capabilities.talk:
        async_add_entities([WarningPreset(entry, "warning_preset")])
    if getattr(entry.runtime_data, "profile_options", ()):
        async_add_entities([
            SceneProfile(entry, "scene_profile"),
            ImageMode(entry, "image_mode"),
            *([InfraredMode(entry, "ir_mode_control")] if entry.runtime_data.capabilities.ir else []),
        ])
    if entry.runtime_data.white_control:
        async_add_entities([
            WhiteMode(entry, "white_mode_control"),
            FillMode(entry, "fill_mode_control"),
        ])


class WarningPreset(CameraEntity, SelectEntity):
    """Mirror the player's source list without starting playback."""
    _attr_name = "Warning preset"
    _attr_icon = "mdi:playlist-music"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.warning_changed = self.async_write_ha_state

    async def async_will_remove_from_hass(self):
        self.coordinator.warning_changed = None
        await super().async_will_remove_from_hass()

    @property
    def available(self):
        return super().available and self.coordinator.warning_player is not None

    @property
    def options(self):
        player = self.coordinator.warning_player
        return list(player.source_list or ()) if player is not None else []

    @property
    def current_option(self):
        player = self.coordinator.warning_player
        return player.source if player is not None else None

    async def async_select_option(self, option):
        if not self.available or option not in self.options:
            raise HomeAssistantError("Choose an available warning recording")
        await self.coordinator.warning_player.async_select_source(option)


class SceneProfile(CameraEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Active scene"
    _attr_icon = "mdi:calendar-clock"

    @property
    def options(self):
        return list(self.coordinator.profile_options)

    @property
    def current_option(self):
        return self.coordinator.data.get("profile_choice")

    @property
    def available(self):
        return super().available and self.current_option in self.options

    async def async_select_option(self, option):
        if not self.available or option not in self.options:
            raise HomeAssistantError("Scene profile is unavailable")
        if option != self.current_option:
            await self.coordinator.profile_command(option)


class ImageMode(CameraEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Day/night image"
    _attr_icon = "mdi:theme-light-dark"
    _attr_options = ["Auto", "Colour", "B/W"]
    key = "image_mode"

    @property
    def current_option(self):
        return self.coordinator.data.get(self.key)

    @property
    def available(self):
        return super().available and self.current_option in self._attr_options

    async def async_select_option(self, option):
        if not self.available or option not in self._attr_options:
            raise HomeAssistantError("This setting is unavailable in the current scene")
        if option != self.current_option:
            await self.coordinator.scene_setting(self.key, option)


class InfraredMode(ImageMode):
    _attr_name = "IR mode"
    _attr_icon = "mdi:lightbulb-auto"
    _attr_options = ["Auto", "Manual", "Off"]
    key = "ir_mode"

    @property
    def available(self):
        return super().available and self.coordinator.data.get("configured_scheme") == "InfraredMode"


class FillMode(CameraEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Fill light"
    _attr_icon = "mdi:theme-light-dark"
    _schemes = {"White light": "WhiteMode", "IR": "InfraredMode", "Smart Illumination": "AIMode"}
    @property
    def options(self):
        return [name for name, key in self._schemes.items()
                if key != "AIMode" or self.coordinator.capabilities.smart]

    @property
    def current_option(self):
        data = self.coordinator.data
        if data.get("configured_profile") is None:
            return None
        return next((label for label, scheme in self._schemes.items()
                     if scheme == data.get("configured_scheme")), None)

    @property
    def available(self):
        return super().available and self.current_option is not None

    async def async_select_option(self, option):
        if not self.available or option not in self.options:
            raise HomeAssistantError("Fill light mode is unavailable for this profile")
        if option != self.current_option:
            await self.coordinator.fill_command(self._schemes[option])


class WhiteMode(CameraEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "White mode"
    _attr_icon = "mdi:lightbulb-auto"
    _attr_options = ["Auto", "Manual", "Off"]

    @property
    def current_option(self):
        data = self.coordinator.data
        return data.get("white_mode") if data.get("configured_scheme") == "WhiteMode" else None

    @property
    def available(self):
        return super().available and self.current_option in self._attr_options

    async def async_select_option(self, option):
        if option not in self._attr_options or not self.available:
            raise HomeAssistantError("White light mode is unavailable for this profile")
        if option == self.current_option:
            return
        data = self.coordinator.data
        if option == "Manual":
            percent = data.get("saved_percent")
            if type(percent) is not int or not 1 <= percent <= 100:
                raise HomeAssistantError("Set a brightness with the Camera light slider first")
            await self.coordinator.white_command("Manual", percent)
        else:
            await self.coordinator.white_command(option)
