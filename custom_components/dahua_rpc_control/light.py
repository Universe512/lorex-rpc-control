from homeassistant.components.light import (
    ATTR_BRIGHTNESS, ATTR_EFFECT, ColorMode, LightEntity, LightEntityFeature,
)

from .brightness import CONTINUOUS_PERCENT, DEFAULT_PERCENT, visible_brightness, white_brightness
from .entity import CameraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    cls = WhiteLight if entry.runtime_data.white_control else CameraLight
    async_add_entities([cls(entry)])


class CameraLight(CameraEntity, LightEntity):
    """Control visible white lighting and report both sources of illumination."""

    _attr_name = "Camera light"
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(self, entry):
        super().__init__(entry, "coaxial_white_light")
        self.percent = entry.options.get(CONTINUOUS_PERCENT, DEFAULT_PERCENT)
        self.white_control = self.coordinator.white_control

    @property
    def effect(self):
        mode = self.coordinator.data.get("white_mode")
        return mode if self.white_control and mode in ("Manual", "Auto") else None

    @property
    def brightness(self):
        data = self.coordinator.data
        if data["deterrence"] is True:
            return 255
        if self.white_control:
            level = white_brightness(data, self.percent)
            if level is not None and level > 0:
                return level
        if data["continuous"] is None and data["deterrence"] is False:
            if self.white_control and data.get("configured_scheme") != "InfraredMode" and data.get("white_mode") != "Off":
                return None
            return 0
        return visible_brightness(data["deterrence"], data["continuous"], self.percent)

    @property
    def is_on(self):
        level = self.brightness
        return None if level is None else level > 0

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        attrs = {
            "control_locked": False,
            "control_lock_reason": None,
            "control_target": "manual_white_or_ir" if self.white_control else "deterrence_spotlight",
            "deterrence": data["deterrence"],
            "continuous_illumination": data["continuous"],
            "continuous_illumination_estimated": data["continuous"] is not None,
            "brightness_scope": "deterrence_only" if data["continuous"] is None else "combined",
        }
        if self.white_control:
            attrs.update(white_mode=data.get("white_mode"), saved_percent=data.get("saved_percent"),
                         brightness_estimated=not data["deterrence"] and data["continuous"] is True
                         and data.get("white_mode") != "Manual")
        return attrs

    async def async_turn_on(self, **kwargs):
        value = kwargs.get(ATTR_BRIGHTNESS)
        if value == 0:
            await self.async_turn_off()
        elif not self.white_control:
            await self.coordinator.command(True)
        elif kwargs.get(ATTR_EFFECT) == "Auto":
            await self.coordinator.lighting_command("Auto")
        else:
            percent = None if value is None else max(1, round(value * 100 / 255))
            await self.coordinator.lighting_command("Manual", percent)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.command(False)


class WhiteLight(CameraLight):
    """Advertise effects from class creation, including during registration."""

    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_effect_list = ["Auto", "Manual"]

