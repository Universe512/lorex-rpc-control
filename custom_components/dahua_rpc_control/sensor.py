from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from .entity import CameraEntity


def estimate_basis(data):
    if data.get("status_only"):
        code = data.get("WhiteLightStatus")
        if code == 2:
            return "Stable off status" if data.get("continuous") is False else "Checking off status"
        if code == 1:
            return "Automatic white light status"
    if data.get("continuous") is None:
        return "Inconclusive"
    return {1: "Auto and fill demand", 2: "Daylight, no fill needed",
            3: "Manual status", 4: "White light inactive"}.get(
        data.get("WhiteLightStatus"), "Inconclusive"
    )


async def async_setup_entry(hass, entry, async_add_entities):
    entities = [Mode(entry, "white_light_status")]
    for key, name, icon in (
        ("spotlight_access", "Spotlight control", "mdi:lightbulb-outline"),
        ("control_target", "Camera light controls", "mdi:light-switch"),
        ("scene_name", "Selected lighting profile", "mdi:camera"),
        ("scene_source", "Profile source", "mdi:calendar-clock"),
        ("ir_mode", "Saved IR mode", "mdi:lightbulb-auto"),
        ("ir_percent", "Saved IR brightness", "mdi:brightness-percent"),
        ("configured_profile", "Configured profile", "mdi:numeric"),
        ("configured_scheme", "Fill light type", "mdi:lightbulb-group"),
        ("configured_mode", "Saved white light mode", "mdi:lightbulb-auto"),
        ("configured_percent", "Saved manual brightness", "mdi:brightness-percent"),
        ("NeedFillLight", "Fill light needed", "mdi:brightness-6"),
        ("DncMode", "Day/night mode code", "mdi:theme-light-dark"),
        ("estimate_basis", "Illumination estimate basis", "mdi:information-outline"),
    ):
        entities.append(Diagnostic(entry, key, name, icon))
    camera = getattr(entry.runtime_data, "camera", None)
    if camera and camera.model == "E871AB":
        entities.append(Diagnostic(entry, "ir_second_percent", "Saved IR brightness 2", "mdi:brightness-percent"))
    if getattr(entry.runtime_data, "standard_talk", False):
        entities.append(TalkStatus(entry, "talk_status"))
    if getattr(entry.runtime_data, "detections", None) is not None:
        entities.append(LastDetectedObject(entry, "last_detected_object"))
    async_add_entities(entities)


class LastDetectedObject(CameraEntity, SensorEntity):
    _attr_name = "Last detected object"
    _attr_icon = "mdi:account-search"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.detections.subscribe(self.async_write_ha_state))

    @property
    def native_value(self):
        return self.coordinator.detections.last.get("object_type")

    @property
    def extra_state_attributes(self):
        return dict(self.coordinator.detections.last)


class TalkStatus(CameraEntity, SensorEntity):
    _attr_name = "Live talk status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:microphone"

    @property
    def native_value(self):
        return self.coordinator.talk_status

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.talk_changed = self.async_write_ha_state
        self.async_on_remove(lambda: setattr(self.coordinator, "talk_changed", None))


class Diagnostic(CameraEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry, key, name, icon):
        super().__init__(entry, key.lower())
        self.key = key
        self._attr_name = name
        self._attr_icon = icon
        if key in ("configured_percent", "ir_percent", "ir_second_percent"):
            self._attr_native_unit_of_measurement = "%"
            self._attr_suggested_display_precision = 0

    @property
    def native_value(self):
        data = self.coordinator.data
        value = data.get(self.key)
        if self.key == "spotlight_access":
            return "Available"
        if self.key == "control_target":
            return "Manual white / IR" if self.coordinator.white_control else "Deterrence spotlight"
        if self.key == "estimate_basis":
            return estimate_basis(data)
        if self.key == "NeedFillLight":
            return {1: "Yes", 0: "No"}.get(value)
        if self.key == "configured_scheme":
            return {"WhiteMode": "Warm white", "InfraredMode": "Infrared",
                    "AIMode": "Smart Illumination"}.get(value, value)
        return value


class Mode(CameraEntity, SensorEntity):
    _attr_name = "White light status code"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self.coordinator.data.get("WhiteLightStatus")

    @property
    def extra_state_attributes(self):
        return {key: value for key, value in self.coordinator.data.items()
                if key not in ("WhiteLightStatus", "deterrence", "speaker", "continuous")}

