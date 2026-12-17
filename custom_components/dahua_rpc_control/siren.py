"""Timed siren on explicitly provisioned cameras."""
import asyncio
import logging

from homeassistant.components.siren import ATTR_DURATION, SirenEntity, SirenEntityFeature
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .entity import CameraEntity
from .rpc import CameraError
from .siren_settings import MAX_DURATION, configured_duration, siren_enabled

LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    if await siren_enabled(hass, entry):
        async_add_entities([CameraSiren(entry)])


class CameraSiren(CameraEntity, SirenEntity):
    _attr_name = "Siren"
    _attr_supported_features = (
        SirenEntityFeature.TURN_ON | SirenEntityFeature.TURN_OFF | SirenEntityFeature.DURATION
    )

    def __init__(self, entry):
        super().__init__(entry, "siren")
        self._entry = entry
        self._lock = asyncio.Lock()
        self._cancel = None
        self._generation = 0
        self._closing = False

    @property
    def is_on(self):
        return self.coordinator.data.get("speaker")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._shutdown
        ))

    def _clear_timer(self):
        self._generation += 1
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    def _arm(self, seconds, retries=2):
        self._clear_timer()
        generation = self._generation

        async def expire(_now):
            async with self._lock:
                if generation != self._generation:
                    return
                self._clear_timer()
                try:
                    await self.coordinator.camera.set_siren(False)
                except CameraError:
                    if retries and not self._closing:
                        self._arm(2, retries - 1)
                    else:
                        LOGGER.error("Automatic siren stop failed for %s", self.entity_id)
                finally:
                    self.coordinator.wake.set()

        self._cancel = async_call_later(self.hass, seconds, expire)

    async def async_turn_on(self, **kwargs):
        duration = kwargs.get(ATTR_DURATION, configured_duration(self._entry))
        if type(duration) is not int or not 1 <= duration <= MAX_DURATION:
            raise HomeAssistantError("Siren duration must be 1 to 300 seconds")
        async with self._lock:
            if self._closing or not self.coordinator.last_update_success:
                raise HomeAssistantError("Camera is unavailable")
            # Even a lost acknowledgement can mean the siren started.
            self._arm(duration)
            try:
                await self.coordinator.camera.set_siren(True)
            except CameraError:
                self._arm(0)
                raise HomeAssistantError(
                    "Siren start unconfirmed. Requesting an immediate stop."
                ) from None
            finally:
                self.coordinator.wake.set()

    async def async_turn_off(self, **kwargs):
        async with self._lock:
            try:
                await self.coordinator.camera.set_siren(False)
            except CameraError:
                self._arm(2, retries=1)
                raise HomeAssistantError("Siren stop unconfirmed. Retrying stop.") from None
            else:
                self._clear_timer()
            finally:
                self.coordinator.wake.set()

    async def _shutdown(self, _event=None):
        self._closing = True
        async with self._lock:
            if self._cancel is None:
                return
            self._clear_timer()
            try:
                await self.coordinator.camera.set_siren(False)
            except CameraError:
                LOGGER.error("Could not stop %s during shutdown", self.entity_id)

    async def async_will_remove_from_hass(self):
        await self._shutdown()
        await super().async_will_remove_from_hass()
