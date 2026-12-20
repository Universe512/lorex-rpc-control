"""Run with Home Assistant Core installed, using simulated cameras only."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.dahua_rpc_control import compatibility as compat
from custom_components.dahua_rpc_control.rpc import Camera, CameraError

PRIVATE = "private-example.invalid"


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.camera = Camera(None, PRIVATE, PRIVATE, PRIVATE, PRIVATE)
        self.camera.model = "E910AB"
        self.tables = {
            "Lighting_V2": [[[{"LightType": "WhiteLight", "Mode": "Auto",
                               "NearLight": [{"Light": 71, "secret": PRIVATE}]},
                              {"LightType": "InfraredLight", "Mode": "Manual",
                               "MiddleLight": [{"Light": 10}, {"Light": 20}]},
                              {"LightType": "AIMixLight", "AIMixLightSwitchDelay": 90},
                              {"LightType": PRIVATE, "Mode": PRIVATE}]]],
            "LightingScheme": [[{"LightingMode": "AIMode"}, {"LightingMode": PRIVATE}]],
            "VideoInDayNight": [[{"Name": "Day", "Mode": "Color"}, {"Name": PRIVATE}]],
            "VideoInMode": [{"TimeSectionV2": [PRIVATE], "Config": [PRIVATE]}],
            "VideoAnalyseRule": [[{"Name": PRIVATE, "Id": 38172, "Type": "FaceDetection",
                                   "ObjectTypes": ["Human", PRIVATE], "Region": PRIVATE},
                                  {"Type": PRIVATE}]],
            "Encode": [{"MainFormat": [{"Video": {"Compression": "H.265"},
                                       "Audio": {"Compression": PRIVATE}}]}],
        }
        self.calls = []

        async def read(method, params):
            self.calls.append((method, params))
            if method == "CoaxialControlIO.getStatus":
                return {"params": {"status": {"Speaker": "Off", "WhiteLight": "On", PRIVATE: "On"}}}
            return {"params": {"table": self.tables[params["name"]], "secret": PRIVATE}}

        self.camera.read = read

    async def test_basic_read_only(self):
        with patch.object(compat, "_describe") as describe:
            report = await compat.collect(self.camera)
            describe.assert_not_called()
        self.assertEqual(self.calls, [("CoaxialControlIO.getStatus", {"channel": 0})] + [
            ("configManager.getConfig", {"name": name}) for name in self.tables])
        self.assertEqual(report["detection"], "automatic")
        self.assertEqual(report["model"], "E910AB")
        self.assertEqual(report["outputs"], ["WhiteLight", "Speaker"])
        lights = report["Lighting_V2"]
        self.assertEqual(lights["WhiteLight"]["brightness_channels"], {"NearLight": [1]})
        self.assertEqual(lights["InfraredLight"]["brightness_channels"], {"MiddleLight": [2]})
        self.assertTrue(lights["AIMixLight"]["delay_field"])
        self.assertEqual(report["VideoAnalyseRule"]["objects"], ["Human"])
        self.assertEqual(report["VideoInDayNight"]["profiles"], ["Day"])
        self.assertEqual(report["Encode"]["MainFormat"]["video"], ["H.265"])
        for secret in (PRIVATE, "38172", "71", "90"):
            self.assertNotIn(secret, json.dumps(report))

    async def test_private_fields_do_not_affect_output(self):
        self.camera.model = PRIVATE
        first = await compat.collect(self.camera)
        self.tables = json.loads(json.dumps(self.tables).replace(PRIVATE, "different@example.org"))
        self.camera.model = "192.0.2.1"
        self.assertEqual(first, await compat.collect(self.camera))
        self.assertEqual(first["model"], "other")

    async def test_unavailable(self):
        self.camera.read = AsyncMock(side_effect=CameraError(PRIVATE))
        report = await compat.collect(self.camera)
        self.assertEqual(report["outputs"], "unavailable")
        self.assertNotIn(PRIVATE, json.dumps(report))

    async def test_describe_only(self):
        writer = Mock()
        sdp = ("s=" + PRIVATE + "\r\nm=video 0 RTP/AVP 96\r\nm=audio 0 RTP/AVP 8\r\n"
               "a=sendonly\r\na=rtpmap:8 PCMA/8000\r\na=control:" + PRIVATE)
        with patch.object(asyncio, "open_connection", return_value=(None, writer)), \
             patch.object(compat.Backchannel, "_send", return_value=({}, sdp)) as send:
            report = await compat.collect(self.camera, True)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], "DESCRIBE")
        writer.close.assert_called_once()
        self.assertTrue(report["rtsp"]["speaker_pcma_8000"])
        self.assertNotIn(PRIVATE, json.dumps(report))

    async def test_partial_data(self):
        self.tables["Lighting_V2"] = {"error": PRIVATE}
        self.tables["VideoAnalyseRule"] = [[None, {"Type": [PRIVATE]}]]
        with patch.object(compat, "_describe", side_effect=TimeoutError(PRIVATE)):
            report = await compat.collect(self.camera, True)
        self.assertEqual(report["rtsp"], "unavailable")
        self.assertEqual(report["Lighting_V2"], "unavailable")
        self.assertEqual(report["LightingScheme"], ["AIMode"])
        self.assertNotIn(PRIVATE, json.dumps(report))
