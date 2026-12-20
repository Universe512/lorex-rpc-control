"""Live video, JPEG previews and user-initiated WebRTC talk for Lorex."""
import asyncio
from time import monotonic
from urllib.parse import quote, urlsplit

import aiohttp
from homeassistant.components.camera import Camera, CameraEntityCapabilities, CameraEntityFeature

from .entity import CameraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.runtime_data.capabilities.video:
        async_add_entities([LiveFeed(entry)])


class LiveFeed(CameraEntity, Camera):
    """Provide the direct RTSP source to HA, never to a state attribute."""

    _attr_name = "Live view"
    _attr_brand = "Lorex"
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)
    _attr_should_poll = False
    _attr_frame_interval = 2.0

    def __init__(self, entry):
        Camera.__init__(self)
        CameraEntity.__init__(self, entry, "live_view")
        self._device = self.coordinator.camera
        self._attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=self.coordinator.capabilities.talk)
        self._attr_model = self._device.model
        self._subtype = 1 if self.coordinator.capabilities.substream and entry.options.get("use_substream", False) else 0
        self._digest = aiohttp.DigestAuthMiddleware(self._device.username, self._device.password)
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_time = 0.0
        self._snapshot = None
        self.stream_options["rtsp_transport"] = "tcp"

    async def stream_source(self):
        bridge = getattr(self.coordinator, "talk_bridge", None)
        if bridge:
            return bridge.source
        device = self._device
        host = urlsplit(device.url).hostname
        user = quote(device.username, safe="")
        password = quote(device.password, safe="")
        source = (f"rtsp://{user}:{password}@{host}:554/cam/realmonitor?"
                  f"channel=1&subtype={self._subtype}")
        # Standard addressing narrows these cameras' advertised talk formats to PCMA/8000.
        if getattr(self.coordinator, "standard_talk", False):
            return source
        return source + "&unicast=true&proto=Onvif"

    async def async_camera_image(self, width=None, height=None):
        # Share near-simultaneous card requests. Keep only the last JPEG in memory.
        async with self._snapshot_lock:
            if self._snapshot is not None and monotonic() - self._snapshot_time < 2:
                return self._snapshot
            self._snapshot = None
            try:
                async with self._device.http.get(
                    self._device.url + "/cgi-bin/snapshot.cgi?channel=1",
                    middlewares=(self._digest,), allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as response:
                    if response.status != 200:
                        return None
                    image = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        image.extend(chunk)
                        if len(image) > 12 * 1024 * 1024:
                            return None
                    if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
                        return None
                    self._snapshot = bytes(image)
                    self._snapshot_time = monotonic()
                    return self._snapshot
            except (TimeoutError, aiohttp.ClientError):
                return None
