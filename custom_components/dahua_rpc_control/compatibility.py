"""On-demand capability evidence. Never serialize an entry, response or exception."""
import asyncio
from contextlib import suppress
import re

from .playback import Backchannel
from .rpc import FILL_TYPES, IMAGE_MODES, IR_MODES, SCENES, WHITE_FIELD


def _rows(value):
    return value if isinstance(value, list) else []


def _first(value):
    return value[0] if _rows(value) else None


def _fields(value):
    return value if isinstance(value, dict) else {}


def _recognized(values, allowed):
    # Emit constants from this module, never strings supplied by a camera.
    return [label for label in allowed if label in values]


def _lighting(table):
    profiles = _rows(_first(table))
    rows = [_fields(row) for profile in profiles[:16] for row in _rows(profile)]
    result = {}
    for kind in ("WhiteLight", "InfraredLight", "AIMixLight"):
        matches = [row for row in rows if row.get("LightType") == kind]
        if not matches:
            continue
        channels = {}
        for field in ("NearLight", "MiddleLight", "FarLight"):
            widths = set()
            for row in matches:
                levels = _rows(row.get(field))
                if levels and all(type(_fields(level).get("Light")) is int
                                  and 0 <= level["Light"] <= 100 for level in levels):
                    widths.add(len(levels) if len(levels) <= 4 else "multiple")
            if widths:
                channels[field] = sorted(widths, key=str)
        result[kind] = {
            "observed_modes": _recognized([row.get("Mode") for row in matches], IR_MODES),
            "brightness_channels": channels,
            "delay_field": any(type(row.get("AIMixLightSwitchDelay")) is int for row in matches),
        }
    return result


def _rules(table):
    rows = [_fields(row) for row in _rows(_first(table))]
    return {
        "rules_present": bool(rows),
        "types": _recognized([row.get("Type") for row in rows], (
            "CrossLineDetection", "CrossRegionDetection", "ObjectMonitor",
            "FaceDetection", "SmartMotionDetect", "SmartMotionHuman", "SmartMotionVehicle",
            "HumanDetection", "VehicleDetection", "AnimalDetection", "MotionDetect",
            "LoiteringDetection", "ParkingDetection", "PeopleCounting",
        )),
        "objects": _recognized([obj for row in rows for obj in _rows(row.get("ObjectTypes"))],
                               ("Human", "Person", "Vehicle", "MotorVehicle", "Animal",
                                "NonMotorVehicle", "Car", "Pet", "Face")),
        "has_event_ids": any("Id" in row for row in rows),
    }


def _encode(table):
    stream = _fields(_first(table))
    result = {}
    for key in ("MainFormat", "ExtraFormat"):
        rows = [_fields(row) for row in _rows(stream.get(key))]
        if rows:
            result[key] = {
                "video": _recognized([_fields(row.get("Video")).get("Compression") for row in rows],
                                     ("H.264", "H.265", "H264", "H265", "MJPEG")),
                "audio": _recognized([_fields(row.get("Audio")).get("Compression") for row in rows],
                                     ("G.711A", "G.711Mu", "G.711U", "AAC", "PCM", "G.726")),
            }
    return result


def _sdp(text):
    tracks = re.split(r"(?m)^m=", text)[1:]
    audio = [track for track in tracks if track.startswith("audio ")]
    back = [track for track in audio if "a=sendonly" in track.splitlines()]
    return {
        "video_track": any(track.startswith("video ") for track in tracks),
        "camera_audio_track": any(track not in back for track in audio),
        "speaker_track": bool(back),
        "speaker_pcma_8000": any("a=rtpmap:8 PCMA/8000" in t.splitlines() for t in back),
    }


async def _describe(camera):
    # No SETUP, PLAY, audio packets, or following SDP-provided URLs.
    client = Backchannel(camera)
    client.reader, client.writer = await asyncio.open_connection(client.host, 554)
    try:
        _, text = await client._send("DESCRIBE", client.uri, "Accept: application/sdp\r\n")
        return _sdp(text)
    finally:
        client.writer.close()


async def collect(camera, include_rtsp=False):
    """Only inspect the first channel. Missing evidence does not imply lack of support."""
    model = next((m for m in (*WHITE_FIELD, "E910AB") if camera.model == m), "other")
    report = {"format": 1, "model": model, "full_controls_listed": model in WHITE_FIELD,
              "siren_activation": "not_tested", "rtsp": "not_requested"}
    tables = {
        "Lighting_V2": _lighting,
        "LightingScheme": lambda t: _recognized(
            [_fields(r).get("LightingMode") for r in _rows(_first(t))], FILL_TYPES),
        "VideoInDayNight": lambda t: {
            "profiles": _recognized([_fields(r).get("Name") for r in _rows(_first(t))], SCENES),
            "observed_modes": _recognized([_fields(r).get("Mode") for r in _rows(_first(t))],
                                          IMAGE_MODES.values()),
        },
        "VideoInMode": lambda t: [k for k in ("Mode", "Config", "TimeSectionV2")
                                  if k in _fields(_first(t))],
        "VideoAnalyseRule": _rules,
        "Encode": _encode,
    }
    # Release the existing session lock between probes so normal commands can run.
    async def read(name):
        async with camera.lock:
            if name == "outputs":
                reply = await camera.read("CoaxialControlIO.getStatus", {"channel": 0})
                status = _fields(_fields(reply.get("params")).get("status"))
                return [label for label in ("WhiteLight", "Speaker", "Siren")
                        if status.get(label) in ("On", "Off")]
            table = await camera._table(name)
            return tables[name](table) if isinstance(table, list) else "unavailable"

    for key in ("outputs", *tables):
        report[key] = "unavailable"
    try:
        async with asyncio.timeout(12):
            for key in ("outputs", *tables):
                with suppress(Exception):
                    async with asyncio.timeout(2.5):
                        report[key] = await read(key)
    except TimeoutError:
        pass
    if include_rtsp:
        report["rtsp"] = "unavailable"
        with suppress(Exception):
            async with asyncio.timeout(4):
                report["rtsp"] = await _describe(camera)
    return report
