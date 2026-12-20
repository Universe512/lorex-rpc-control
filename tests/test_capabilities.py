"""Synthetic configuration tables only. No transport or real devices."""
import copy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from custom_components.dahua_rpc_control import capabilities, rpc


class DetectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.camera = rpc.Camera(None, "example.invalid", "", "", "fixture")
        self.camera.model = "E910AB"
        self.camera.speaker = False
        self.white = {"LightType": "WhiteLight", "Mode": "Auto", "FarLight": [{"Light": 68}]}
        self.ir = {"LightType": "InfraredLight", "Mode": "Auto", "MiddleLight": [{"Light": 42}]}
        self.smart = {"LightType": "AIMixLight", "Mode": "Auto", "AIMixLightSwitchDelay": 60}
        self.tables = {
            "Lighting_V2": [[[self.white, self.ir, self.smart]]],
            "VideoInMode": [{"Mode": 0, "Config": [0], "TimeSectionV2": [[]]*12}],
            "VideoInDayNight": [[{"Name": n, "Mode": "Brightness"} for n in rpc.SCENES]],
            "LightingScheme": [[{"LightingMode": "WhiteMode"}]],
            "Encode": [{"MainFormat": [{"Video": {"Compression": "H.265"}}]}],
        }
        self.camera._table = AsyncMock(side_effect=lambda k: copy.deepcopy(self.tables[k]))
        self.camera.status = AsyncMock(return_value=False)
        self.camera._post = AsyncMock(return_value={"result": True})

    async def test_channels_and_saved_payload(self):
        for model, field in (("E910AB", "FarLight"), ("E896AB", "NearLight"),
                             ("E871AB", "MiddleLight"), ("unlisted", "FarLight")):
            self.camera.model = model
            self.white.clear()
            self.white.update({"LightType": "WhiteLight", "Mode": "Auto", field: [{"Light": 68}]})
            self.assertEqual((await self.camera.profiles())["configured_percent"], 68)
            await self.camera.set_white("Manual", 34, expected=0)
            expected = copy.deepcopy(self.tables["Lighting_V2"])
            expected[0][0][0].update({"Mode": "Manual", field: [{"Light": 34}]})
            self.camera._post.assert_awaited_once_with(
                "configManager.setConfig", {"name": "Lighting_V2", "table": expected, "options": []})
            self.camera._post.reset_mock()

    async def test_ambiguous_white(self):
        self.white["NearLight"] = [{"Light": 1}]
        self.assertNotIn("configured_percent", await self.camera.profiles())
        with self.assertRaises(rpc.UnsupportedProfile):
            await self.camera.set_white("Manual", 34, expected=0)
        self.camera._post.assert_not_called()

    async def test_ir_dual(self):
        self.ir.update(Mode="Manual", MiddleLight=[{"Light": 20}, {"Light": 21}])
        self.tables["LightingScheme"][0][0]["LightingMode"] = "InfraredMode"
        self.assertNotIn("ir_brightness", await self.camera.profiles())
        with self.assertRaises(rpc.UnsupportedProfile):
            await self.camera.set_scene_setting("ir_brightness", 55, 0)
        self.camera._post.assert_not_called()
        self.ir["MiddleLight"][1]["Light"] = 20
        self.assertEqual((await self.camera.profiles())["ir_brightness"], 20)

    async def test_detection_without_model_mapping(self):
        self.camera.model = "unlisted"
        with patch.object(capabilities.compatibility, "_describe",
                          return_value={"video_track": True, "speaker_pcma_8000": True}):
            caps = await capabilities.discover(self.camera)
        self.assertEqual(caps.defaults(), {"white_control": True, "scene_controls": True,
                                           "standard_talk": True})
        self.assertTrue(caps.video and caps.smart and caps.delay)
        self.assertEqual(caps.ir_channels, 1)
        self.camera._post.assert_not_called()

    async def test_partial(self):
        self.tables["Lighting_V2"][0][0].remove(self.smart)
        with patch.object(capabilities.compatibility, "_describe", side_effect=TimeoutError):
            caps = await capabilities.discover(self.camera)
        self.assertFalse(caps.smart or caps.delay or caps.talk or caps.substream)
        self.assertTrue(caps.video and caps.white)
        self.assertFalse(caps.defaults()["enable_siren"])
        self.camera._post.assert_not_called()

    def test_migration_is_narrow(self):
        entry = SimpleNamespace(data={}, options=dict.fromkeys(capabilities.FEATURES, False))
        entry.options["continuous_percent"] = 45
        self.assertEqual(capabilities.upgrade_options(entry, "E910AB"),
                         {"enable_siren": False, "use_substream": False, "continuous_percent": 45})
        for model in ("E871AB", "E896AB", None):
            self.assertIsNone(capabilities.upgrade_options(entry, model))
        entry.data["capability_schema"] = 1
        self.assertIsNone(capabilities.upgrade_options(entry, "E910AB"))
