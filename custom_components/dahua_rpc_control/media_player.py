"""Per-camera local warning player. Loading or choosing a source is silent."""
import asyncio
from contextlib import suppress
from datetime import timedelta
import logging
import math
from urllib.parse import unquote

from homeassistant.components.media_player import (
    BrowseMedia, MediaPlayerEntity, MediaPlayerEntityFeature as Feature, MediaPlayerState,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .entity import CameraEntity
from .playback import Backchannel, PlaybackError, convert, read_clip, recordings

LOGGER = logging.getLogger(__name__)
LOCAL = "media-source://media_source/local/lorex/"


async def async_setup_entry(hass, entry, async_add_entities):
    camera = entry.runtime_data.camera
    if (camera.model in ("E896AB", "E871AB") and camera.identity
            and camera.identity == entry.unique_id == entry.data.get("identity")):
        folder = hass.config.media_dirs.get("local")
        sources = await hass.async_add_executor_job(recordings, folder)
        async_add_entities([WarningPlayer(entry, folder, list(sources))])


class WarningPlayer(CameraEntity, MediaPlayerEntity):
    _attr_name = "Warning player"
    _attr_icon = "mdi:bullhorn-outline"
    _attr_supported_features = (Feature.PLAY | Feature.STOP | Feature.PLAY_MEDIA |
                                Feature.SELECT_SOURCE | Feature.VOLUME_SET | Feature.BROWSE_MEDIA)
    _attr_state = MediaPlayerState.IDLE
    _attr_media_content_type = "music"

    def __init__(self, entry, folder, sources):
        super().__init__(entry, "warning_player")
        self._entry = entry
        self._folder = folder
        self._attr_source_list = sources
        self._attr_source = "Audio check"
        self._attr_volume_level = entry.options.get("warning_volume", 0.20)
        self._task = None
        self._lock = asyncio.Lock()
        self._error = None
        self._closing = False

    @property
    def extra_state_attributes(self):
        return {"last_playback_error": self._error}

    def _notify_selection(self):
        notify = getattr(self.coordinator, "warning_changed", None)
        if notify is not None:
            notify()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.warning_player = self
        self._notify_selection()
        self.async_on_remove(async_track_time_interval(
            self.hass, self._refresh, timedelta(seconds=60)))

    async def _refresh(self, _now=None):
        files = await self.hass.async_add_executor_job(recordings, self._folder)
        if list(files) != self._attr_source_list and not self._closing:
            self._attr_source_list = list(files)
            if self._attr_source not in files:
                self._attr_source = None
            self._notify_selection()
            self.async_write_ha_state()

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        await self._refresh()
        return BrowseMedia(
            title="Camera recordings", media_class="directory", media_content_id="lorex",
            media_content_type="directory", can_play=False, can_expand=True,
            children=[BrowseMedia(title=name, media_class="music", media_content_id=name,
                                  media_content_type="music", can_play=True, can_expand=False)
                      for name in self._attr_source_list])

    async def async_select_source(self, source):
        if source not in self._attr_source_list:
            raise HomeAssistantError("Choose an available recording")
        self._attr_source = source
        self._notify_selection()
        self.async_write_ha_state()

    async def async_set_volume_level(self, volume):
        if not math.isfinite(volume) or not 0 <= volume <= 1:
            raise HomeAssistantError("Invalid recording volume")
        self._attr_volume_level = volume
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, "warning_volume": volume})
        self.async_write_ha_state()

    async def async_play_media(self, media_type, media_id, **kwargs):
        if media_id.startswith(LOCAL):
            media_id = unquote(media_id[len(LOCAL):])
        await self._start(media_id)

    async def async_media_play(self):
        await self._start(self._attr_source)

    async def _start(self, name):
        async with self._lock:
            if self._closing or not self.available:
                raise HomeAssistantError("Camera is unavailable")
            if self._task is not None:
                raise HomeAssistantError("Stop the current recording before starting another")
            if not name or self._attr_volume_level <= 0:
                raise HomeAssistantError("Choose a recording and a nonzero playback volume")
            if name not in self._attr_source_list:
                await self._refresh()
            if name not in self._attr_source_list:
                raise HomeAssistantError("Choose a preset or a file under My media / lorex")
            if self.coordinator.data.get("speaker") is not False:
                raise HomeAssistantError("Camera speaker busy or status unavailable")
            self._error = None
            self._attr_media_title = self._attr_source = name
            self._notify_selection()
            self._attr_state = MediaPlayerState.PLAYING
            self._task = self._entry.async_create_background_task(
                self.hass, self._play(name, self._attr_volume_level), "Lorex warning playback")
            self.async_write_ha_state()

    async def _play(self, name, level):
        try:
            fmt, raw = await self.hass.async_add_executor_job(read_clip, self._folder, name)
            audio = await convert(fmt, raw, level)
            camera = self.coordinator.camera
            async with camera.lock:
                await camera.status()
                if camera.speaker is not False or camera.identity != self._entry.unique_id:
                    raise PlaybackError("Camera speaker unavailable")
            await Backchannel(camera).play(audio)
        except Exception as exc:
            self._error = (str(exc) if isinstance(exc, PlaybackError) else
                           "Playback failed. Check the local file, FFmpeg and speaker connection.")
            LOGGER.error("Warning player %s: %s (%s)", self.entity_id, self._error, type(exc).__name__)
        finally:
            self._idle()

    def _idle(self):
        self._task = None
        self._attr_state = MediaPlayerState.IDLE
        self._attr_media_title = None
        if not self._closing:
            self.async_write_ha_state()

    async def async_media_stop(self):
        async with self._lock:
            task = self._task
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                if self._task is task:
                    self._idle()

    async def async_will_remove_from_hass(self):
        self._closing = True
        if self.coordinator.warning_player is self:
            self.coordinator.warning_player = None
            self._notify_selection()
        await self.async_media_stop()
        await super().async_will_remove_from_hass()
