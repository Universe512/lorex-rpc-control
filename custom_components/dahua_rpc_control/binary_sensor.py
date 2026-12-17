from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import EntityCategory
from .entity import CameraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    entities = [Illumination(entry, "continuous_white"), DeterrenceStatus(entry, "deterrence_status")]
    detections = getattr(entry.runtime_data, "detections", None)
    if detections is not None:
        entities.append(SmartDetection(entry))
        entities.extend(SmartDetection(entry, rule) for rule in detections.rules)
    async_add_entities(entities)


class SmartDetection(CameraEntity, BinarySensorEntity):
    _attr_translation_key = "smart_detection"

    @property
    def icon(self):
        return "mdi:motion-sensor" if self.is_on else "mdi:motion-sensor-off"

    def __init__(self, entry, rule=None):
        suffix = "smart_detection" if rule is None else f"smart_rule_{rule[0]}_{rule[1]}"
        super().__init__(entry, suffix)
        self.rule = rule
        self.stream = self.coordinator.detections
        self._attr_name = "Smart detection"
        if rule is not None:
            self._attr_name = "Smart " + self.stream.rules[rule]["rule_name"]

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.stream.subscribe(self.async_write_ha_state))

    @property
    def available(self):
        return super().available and self.stream.connected

    @property
    def is_on(self):
        return any(self.rule is None or key[0] == self.rule for key in self.stream.active)

    @property
    def extra_state_attributes(self):
        if self.rule is not None:
            return dict(self.stream.rules[self.rule])
        active = {key[0] for key in self.stream.active}
        return {"active_rules": [self.stream.rules[k]["rule_name"] for k in sorted(active)]}


class DeterrenceStatus(CameraEntity, BinarySensorEntity):
    _attr_name = "Deterrence spotlight"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:spotlight-beam"

    @property
    def is_on(self):
        return self.coordinator.data["deterrence"]


class Illumination(CameraEntity, BinarySensorEntity):
    _attr_name = "Continuous white illumination (estimated)"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        return {"estimated": True, "white_light_status": data.get("WhiteLightStatus"),
                "need_fill_light": data.get("NeedFillLight")}

    @property
    def is_on(self):
        return self.coordinator.data["continuous"]

