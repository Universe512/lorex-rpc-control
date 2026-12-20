"""Derive controls from the camera's current, validated configuration."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass

from .brightness import WHITE_CONTROL
from . import compatibility
from .rpc import CameraError, FILL_TYPES, IR_MODES, LEGACY_MODELS

FEATURES = (WHITE_CONTROL, "scene_controls", "use_substream", "standard_talk", "enable_siren")


@dataclass(frozen=True)
class Capabilities:
    white: bool = False
    scenes: bool = False
    ir: bool = False
    ir_channels: int = 0
    smart: bool = False
    delay: bool = False
    video: bool = False
    substream: bool = False
    talk: bool = False
    siren: bool = False

    @property
    def options(self):
        flags = (self.white, self.scenes, self.substream, self.talk, self.siren)
        return tuple(key for key, flag in zip(FEATURES, flags) if flag)

    def defaults(self):
        return {key: key in (WHITE_CONTROL, "scene_controls", "standard_talk")
                for key in self.options}


def infer(camera, profile, streams, tracks):
    # White On/Off and restore require a complete IR, image and white row.
    ir = profile.get("ir_mode") in IR_MODES
    channels = profile.get("ir_channels", 0)
    if profile.get("ir_percent") is None or (channels == 2 and profile.get("ir_second_percent") is None):
        channels = 0
    image = profile.get("image_mode") in ("Auto", "Colour", "B/W")
    smart = profile.get("smart_supported", False)
    fill = profile.get("configured_scheme")
    white = (image and ir and fill in FILL_TYPES and (fill != "AIMode" or smart)
             and profile.get("configured_mode") in IR_MODES
             and type(profile.get("configured_percent")) is int)
    video = bool(tracks.get("video_track") or streams.get("MainFormat", {}).get("video"))
    speaker = tracks.get("speaker_pcma_8000", False)
    # Preserve verified media support on older installations during transient
    # communication failures. Never infer a talk channel from a microphone.
    known = camera.model in LEGACY_MODELS
    if known and not tracks:
        video = speaker = True
    return Capabilities(
        white=white, scenes=image and profile.get("scene_selector", False),
        ir=ir, ir_channels=channels if ir else 0, smart=smart,
        delay=smart and "smart_delay" in profile, video=video,
        substream=video and (bool(streams.get("ExtraFormat", {}).get("video")) or known),
        talk=video and speaker,
        # A speaker alone doesn't prove the vendor-specific siren mapping.
        siren=camera.speaker is not None and (known or camera.model == "E910AB"),
    )


async def discover(camera, profile=None):
    """Run only at setup/reload. No stream setup, playback or camera writes."""
    if not camera.identity:
        return Capabilities()
    streams, tracks = {}, {}
    async with camera.lock:
        if profile is None:
            profile = {}
            with suppress(CameraError, KeyError, TypeError, IndexError, AttributeError, ValueError):
                profile = await camera.profiles()
        if camera.model not in LEGACY_MODELS:
            with suppress(CameraError, TimeoutError, OSError):
                async with asyncio.timeout(3):
                    streams = compatibility._encode(await camera._table("Encode"))
    if camera.model not in LEGACY_MODELS:
        # A failed optional media probe must not break lighting or rules.
        with suppress(Exception):
            async with asyncio.timeout(4):
                tracks = await compatibility._describe(camera)
    return infer(camera, profile, streams, tracks)


def upgrade_options(entry, model):
    """v2.26 basic setup wrote False for every feature without showing them."""
    if (entry.data.get("capability_schema") or not isinstance(model, str) or not model
            or model in LEGACY_MODELS
            or not all(entry.options.get(key) is False for key in FEATURES)):
        return None
    return {k: v for k, v in entry.options.items()
            if k not in (WHITE_CONTROL, "scene_controls", "standard_talk")}
