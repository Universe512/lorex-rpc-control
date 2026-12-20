"""Direct camera RPC with separate deterrence and white illumination commands."""
import asyncio
from datetime import datetime, time
import hashlib
from time import monotonic

import aiohttp


class CameraError(Exception):
    pass


class InvalidAuth(CameraError):
    pass


class Rejected(CameraError):
    pass


class UnsupportedProfile(CameraError):
    pass


LEGACY_MODELS = ("E896AB", "E871AB")


PROFILE_OPTIONS = {"Customized Scene": None, "Self-adaptive": 2, "Day": 0, "Night": 1}


def profile_choice(mode, config):
    if type(mode) is not int or not isinstance(config, list):
        return None
    if mode == 3 and not config:
        return "Customized Scene"
    if mode == 0 and len(config) == 1 and type(config[0]) is int:
        return next((name for name, index in PROFILE_OPTIONS.items() if index == config[0]), None)
    return None


SCENES = ("Day", "Night", "Normal", "FrontLight", "BackLight", "StrongLight",
          "LowLight", "Custom", "Custom1")
SCENE_LABELS = ("Day", "Night", "General", "Front Light", "Backlight", "Strong Backlight",
                "Low Illuminance", "Custom 1", "Custom 2")
IMAGE_MODES = {"Auto": "Brightness", "Colour": "Color", "B/W": "BlackWhite"}
IR_MODES = ("Auto", "Manual", "Off")
FILL_TYPES = ("WhiteMode", "InfraredMode", "AIMode")


def scheduled_index(plan, clock):
    """Camera-local monthly blocks may be unsorted and use inclusive end seconds."""
    try:
        now = datetime.fromisoformat(clock)
        if not isinstance(plan, list) or len(plan) != 12:
            return None
        matches = set()
        for block in plan[now.month - 1]:
            span, name = block.split()
            start, end = span.split("-")
            begin = time.fromisoformat(start)
            finish = time.max if end == "24:00:00" else time.fromisoformat(end)
            if finish < begin:
                return None
            if begin <= now.time().replace(microsecond=0) <= finish:
                matches.add(SCENES.index(name))
        return matches.pop() if len(matches) == 1 else None
    except (TypeError, ValueError, IndexError, AttributeError):
        return None


def white_row(table, index):
    """Resolve the white row and its model-specific brightness entry together."""
    try:
        if not isinstance(table, list) or len(table) != 1:
            raise UnsupportedProfile()
        rows = [r for r in table[0][index] if r.get("LightType") == "WhiteLight"]
        if len(rows) != 1 or rows[0]["Mode"] not in ("Off", "Manual", "Auto"):
            raise UnsupportedProfile()
        # Only one populated, unambiguous channel may be modified.
        field, = [k for k in ("NearLight", "MiddleLight", "FarLight")
                  if rows[0].get(k) not in (None, [])]
        if not isinstance(rows[0][field], list):
            raise UnsupportedProfile()
        level, = rows[0][field]
        if type(level["Light"]) is not int or not 0 <= level["Light"] <= 100:
            raise UnsupportedProfile()
        return rows[0], level
    except (ValueError, IndexError, TypeError, KeyError, AttributeError):
        raise UnsupportedProfile() from None


def digest(value):
    return hashlib.md5(value.encode()).hexdigest().upper()


class Camera:
    def __init__(self, http, host, username, password, identity=None):
        self.http = http
        self.url = "http://" + host
        self.username = username
        self.password = password
        self.session = 0
        self.seq = 0
        self.lock = asyncio.Lock()
        self.identity = identity
        self.model = None
        self.siren_capable = False
        self.video = None
        self.keepalive_at = None
        self.speaker = None

    async def _post(self, method, params, **extra):
        self.seq += 1
        login = method == "global.login"
        body = dict(method=method, params=params, session=self.session,
                    id=self.seq, **extra)
        try:
            async with self.http.post(
                self.url + ("/RPC2_Login" if login else "/RPC2"),
                json=body, timeout=aiohttp.ClientTimeout(total=5),
                allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise CameraError()
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, ValueError, TimeoutError, OSError):
            raise CameraError() from None
        # A fully expired RPC session can return only an error and result=false.
        # Recognize this as a failure before checking IDs, never as usable data.
        if (not login and isinstance(data, dict) and data.get("result") is False
                and isinstance(data.get("error"), dict)
                and data["error"].get("code") == 287637505):
            self.session = 0
            self.video = None
            self.keepalive_at = None
            raise Rejected()
        if not isinstance(data, dict) or data.get("id") != self.seq:
            raise CameraError()
        if not login and data.get("session", self.session) != self.session:
            if data.get("result") is False:
                raise Rejected()
            raise CameraError()
        return data

    async def _login(self):
        params = dict(userName=self.username, password="", clientType="Web3.0",
                      loginType="Direct")
        challenge = await self._post("global.login", params)
        p = challenge.get("params") or {}
        if not isinstance(p, dict) or not p.get("realm") or not p.get("random") or not challenge.get("session"):
            raise CameraError()
        first = digest(f"{self.username}:{p['realm']}:{self.password}")
        self.session = challenge["session"]
        params.update(password=digest(f"{self.username}:{p['random']}:{first}"),
                      authorityType="Default")
        try:
            reply = await self._post("global.login", params)
            if reply.get("result") is not True:
                raise InvalidAuth()
            self.session = reply.get("session") or self.session
            self.video = None
            serial = (await self._post("magicBox.getSerialNo", None)).get("params") or {}
            if not isinstance(serial, dict) or not serial.get("sn"):
                raise CameraError()
            identity = hashlib.sha256(str(serial["sn"]).encode()).hexdigest()
            if self.identity and identity != self.identity:
                raise CameraError()
            self.identity = identity
            model = (await self._post("magicBox.getDeviceType", None)).get("params") or {}
            self.model = model.get("type") if isinstance(model, dict) else None
            self.keepalive_at = monotonic() + 25
        except BaseException:
            self.session = 0
            raise

    async def read(self, method, params, **extra):
        if not self.session:
            await self._login()
        data = await self._post(method, params, **extra)
        # These cameras can return only the request ID and session after expiry.
        if data.get("result") is False or "error" in data or (
            "result" not in data and "params" not in data
        ):
            raise Rejected()
        return data

    async def status(self):
        self.speaker = None
        for attempt in range(2):
            try:
                if self.session and self.keepalive_at is not None and monotonic() >= self.keepalive_at:
                    heartbeat = await self.read("global.keepAlive", {"timeout": 300, "active": True})
                    if heartbeat.get("result") is not True:
                        raise Rejected()
                    self.keepalive_at = monotonic() + 25
                reply = await self.read("CoaxialControlIO.getStatus", {"channel": 0})
                outputs = reply["params"]["status"]
                value = outputs["WhiteLight"]
                if value in ("On", "Off"):
                    speaker = outputs.get("Speaker")
                    if speaker in ("On", "Off"):
                        self.speaker = speaker == "On"
                    return value == "On"
                raise CameraError()
            except (TypeError, KeyError):
                raise CameraError() from None
            except Rejected:
                self.session = 0
                self.video = None
                self.keepalive_at = None
                if attempt:
                    raise

    async def set_siren(self, on):
        """Use the site's existing CGI speaker mapping. Never replay a start."""
        if type(on) is not bool or not self.identity or not self.siren_capable:
            raise CameraError()
        auth = aiohttp.DigestAuthMiddleware(self.username, self.password)
        params = {"action": "control", "channel": "1", "info[0].Type": "2",
                  "info[0].IO": "1" if on else "2"}
        try:
            async with aiohttp.ClientSession(
                middlewares=(auth,), timeout=aiohttp.ClientTimeout(total=5)
            ) as client:
                async with client.get(
                    self.url + "/cgi-bin/coaxialControlIO.cgi",
                    params=params, allow_redirects=False,
                ) as response:
                    if response.status != 200 or (await response.read()).strip() != b"OK":
                        raise Rejected()
        except (aiohttp.ClientError, ValueError, TimeoutError, OSError):
            raise CameraError() from None

    async def set_deterrence(self, on):
        # Never retry an ambiguous write, even if the session expires.
        result = await self.read("CoaxialControlIO.control", {
            "channel": 0, "info": [{"Type": 3, "TriggerMode": 2, "IO": int(on)}]
        })
        if result.get("result") is not True:
            raise CameraError()

    async def diagnostics(self):
        if self.video is None:
            self.video = (await self.read("devVideoInput.factory.instance", {"channel": 0}))["result"]
        try:
            reply = await self.read("devVideoInput.getVideoInStatus", None, object=self.video)
            status = reply["params"]["status"]
            return {key: status.get(key) for key in ("WhiteLightStatus", "NeedFillLight", "DncMode")}
        except (CameraError, KeyError, TypeError, AttributeError):
            self.video = None
            raise

    async def _table(self, name):
        reply = await self.read("configManager.getConfig", {"name": name})
        try:
            return reply["params"]["table"]
        except (TypeError, KeyError):
            raise CameraError() from None

    async def set_profile(self, target):
        """Caller holds the camera lock. Keep the entire time plan in place."""
        if target not in PROFILE_OPTIONS:
            raise UnsupportedProfile()
        await self.status()
        if not self.identity:
            raise UnsupportedProfile()
        table = await self._table("VideoInMode")
        if not isinstance(table, list) or len(table) != 1 or not isinstance(table[0], dict):
            raise UnsupportedProfile()
        row = table[0]
        current = profile_choice(row.get("Mode"), row.get("Config"))
        plan = row.get("TimeSectionV2")
        if not current or not isinstance(plan, list) or len(plan) != 12:
            raise UnsupportedProfile()
        if current == target:
            return
        index = PROFILE_OPTIONS[target]
        desired = dict(row, Mode=3 if index is None else 0,
                       Config=[] if index is None else [index])
        reply = await self._post("configManager.setConfig", {
            "name": "VideoInMode", "table": [desired], "options": []
        })
        if reply.get("result") is not True or "error" in reply:
            raise Rejected()
        saved = await self._table("VideoInMode")
        if (not isinstance(saved, list) or len(saved) != 1 or not isinstance(saved[0], dict)
                or any(saved[0].get(k) != v for k, v in row.items() if k.startswith("TimeSection"))):
            raise Rejected()

    async def _profile_index(self, selector):
        choice = profile_choice(selector.get("Mode"), selector.get("Config"))
        if choice != "Customized Scene":
            return PROFILE_OPTIONS.get(choice)
        plan = selector.get("TimeSectionV2")
        if not plan:
            return None
        try:
            clock = (await self.read("global.getCurrentTime", None))["params"]["time"]
        except (CameraError, KeyError, TypeError):
            return None
        return scheduled_index(plan, clock)

    async def _lighting_index(self, expected):
        selectors = await self._table("VideoInMode")
        if not isinstance(selectors, list) or len(selectors) != 1 or not isinstance(selectors[0], dict):
            raise UnsupportedProfile()
        index = await self._profile_index(selectors[0])
        if index is None or (expected is not None and index != expected):
            raise UnsupportedProfile()
        return index

    async def set_fill_mode(self, target, expected=None):
        """Change only the fill type of the resolved profile."""
        allowed = FILL_TYPES
        if target not in allowed:
            raise ValueError("Invalid fill light mode")
        await self.status()
        if not self.identity:
            raise UnsupportedProfile()
        index = await self._lighting_index(expected)
        try:
            table = await self._table("LightingScheme")
            profiles, = table
            if not isinstance(profiles, list) or profiles[index]["LightingMode"] not in allowed:
                raise UnsupportedProfile()
        except (ValueError, TypeError, KeyError, IndexError):
            raise UnsupportedProfile() from None
        source = profiles[index]["LightingMode"]
        if source == target:
            return
        lighting = await self._table("Lighting_V2")
        white_row(lighting, index)
        if target != "WhiteMode":
            kind = "InfraredLight" if target == "InfraredMode" else "AIMixLight"
            if sum(r.get("LightType") == kind for r in lighting[0][index]) != 1:
                raise UnsupportedProfile()
        profiles[index]["LightingMode"] = target
        reply = await self._post("configManager.setConfig", {
            "name": "LightingScheme", "table": table, "options": []
        })
        if reply.get("result") is not True or "error" in reply:
            raise Rejected()

    async def set_white(self, mode, percent=None, expected=None, scheme_type="WhiteMode"):
        """Called under the camera lock. Read fresh configuration and never replay a write."""
        if mode == "Manual":
            if type(percent) is not int or not 1 <= percent <= 100:
                raise ValueError("Invalid manual brightness")
        elif mode not in ("Off", "Auto") or percent is not None:
            raise ValueError("Invalid white light mode")
        await self._write_white(mode, percent, expected, scheme_type)

    async def restore_white(self, mode, percent, expected, scheme_type):
        """Restore a previously read row, including the dormant dimmer level."""
        if mode not in ("Off", "Auto", "Manual") or type(percent) is not int or not 0 <= percent <= 100:
            raise UnsupportedProfile()
        await self._write_white(mode, percent, expected, scheme_type)

    async def _write_white(self, mode, percent, expected, scheme_type):
        await self.status()
        if not self.identity:
            raise UnsupportedProfile()
        index = await self._lighting_index(expected)
        try:
            schemes, = await self._table("LightingScheme")
            scheme = schemes[index]
            if scheme_type not in FILL_TYPES or scheme["LightingMode"] != scheme_type:
                raise UnsupportedProfile()
        except (IndexError, TypeError, KeyError, ValueError):
            raise UnsupportedProfile() from None
        table = await self._table("Lighting_V2")
        white, level = white_row(table, index)
        if white["Mode"] == mode and (percent is None or level["Light"] == percent):
            return
        white["Mode"] = mode
        if percent is not None:
            level["Light"] = percent
        response = await self._post("configManager.setConfig", {
            "name": "Lighting_V2", "table": table, "options": []
        })
        if response.get("result") is not True or "error" in response:
            raise Rejected()

    async def set_scene_setting(self, key, value, expected):
        """Apply one validated change to the same scene shown in HA."""
        await self._write_scene_setting(key, value, expected)

    async def restore_inactive_ir(self, value, expected):
        """Undo the temporary IR Auto setting only after Smart is active."""
        await self._write_scene_setting("ir_mode", value, expected, inactive_ir=True)

    async def _write_scene_setting(self, key, value, expected, *, inactive_ir=False):
        if type(expected) is not int or not 0 <= expected < len(SCENES):
            raise UnsupportedProfile()
        await self.status()
        if not self.identity:
            raise UnsupportedProfile()
        index = await self._lighting_index(expected)
        try:
            if key == "image_mode":
                name = "VideoInDayNight"
                table = await self._table(name)
                channel, = table
                row = channel[index]
                if row["Name"] != SCENES[index] or row["Mode"] not in IMAGE_MODES.values():
                    raise UnsupportedProfile()
                edits = [(row, "Mode", IMAGE_MODES[value])]
            else:
                smart = key == "smart_delay"
                kind = "AIMixLight" if smart else "InfraredLight"
                scheme = "AIMode" if smart or inactive_ir else "InfraredMode"
                if (await self._table("LightingScheme"))[0][index]["LightingMode"] != scheme:
                    raise UnsupportedProfile()
                name = "Lighting_V2"
                table = await self._table(name)
                channel, = table
                row, = [r for r in channel[index] if r["LightType"] == kind]
                if (smart and row["Mode"] == "Auto" and type(value) is int and 30 <= value <= 300
                        and type(row.get("AIMixLightSwitchDelay")) is int
                        and 30 <= row["AIMixLightSwitchDelay"] <= 300):
                    edits = [(row, "AIMixLightSwitchDelay", value)]
                elif key == "ir_mode" and row["Mode"] in IR_MODES and value in IR_MODES:
                    edits = [(row, "Mode", value)]
                elif (key == "ir_brightness" and row["Mode"] == "Manual"
                      and type(value) is int and 1 <= value <= 100):
                    levels = row["MiddleLight"]
                    if not isinstance(levels, list) or len(levels) not in (1, 2):
                        raise UnsupportedProfile()
                    if any(type(v["Light"]) is not int or not 0 <= v["Light"] <= 100 or v["Light"] != levels[0]["Light"]
                           for v in levels):
                        raise UnsupportedProfile()
                    edits = [(v, "Light", value) for v in levels]
                else:
                    raise UnsupportedProfile()
            if all(row[field] == new for row, field, new in edits):
                return
            for row, field, new in edits:
                row[field] = new
        except (TypeError, ValueError, KeyError, IndexError):
            raise UnsupportedProfile() from None
        reply = await self._post("configManager.setConfig", {
            "name": name, "table": table, "options": []
        })
        if reply.get("result") is not True or "error" in reply:
            raise Rejected()

    async def profiles(self):

        scheme, = await self._table("LightingScheme")
        table = await self._table("Lighting_V2")
        lighting, = table
        mode, = await self._table("VideoInMode")
        result = {
            "scheme": [row.get("LightingMode") for row in scheme],
            "white_operation": [
                next((item.get("Mode") for item in row if item.get("LightType") == "WhiteLight"), None)
                for row in lighting
            ],
            "profile_choice": profile_choice(mode.get("Mode"), mode.get("Config")),
            "video_mode": mode.get("Mode"),
            "config": mode.get("Config"),
            "config_ex": mode.get("ConfigEx"),
        }
        index = await self._profile_index(mode)
        if index is None or index >= min(len(scheme), len(lighting)):
            return result
        fill = scheme[index].get("LightingMode")
        result.update(configured_profile=index, configured_scheme=fill,
                      scene_name=SCENE_LABELS[index],
                      scene_source="Camera schedule" if mode.get("Mode") == 3 else "Fixed selection")
        try:
            images, = await self._table("VideoInDayNight")
            plan = mode.get("TimeSectionV2")
            if (isinstance(plan, list) and len(plan) == 12 and len(images) >= 3
                    and all(images[i].get("Name") == SCENES[i] for i in range(3))):
                result["scene_selector"] = True
            image = images[index]
            if image.get("Name") == SCENES[index]:
                result["image_mode"] = next((label for label, raw in IMAGE_MODES.items()
                                             if raw == image.get("Mode")), None)
        except (CameraError, KeyError, TypeError, AttributeError, IndexError, ValueError):
            pass
        kinds = [row.get("LightType") for row in lighting[index]]
        for item in lighting[index]:
            if kinds.count(item.get("LightType")) != 1:
                continue
            if item.get("LightType") == "AIMixLight" and item.get("Mode") == "Auto":
                result["smart_supported"] = True
                delay = item.get("AIMixLightSwitchDelay")
                if type(delay) is int and 30 <= delay <= 300:
                    result["smart_delay"] = delay
            if item.get("LightType") == "InfraredLight":
                result["ir_mode"] = item.get("Mode")
                levels = item.get("MiddleLight")
                if isinstance(levels, list) and 1 <= len(levels) <= 2:
                    result["ir_channels"] = len(levels)
                    for key, level in zip(("ir_percent", "ir_second_percent"), levels):
                        value = level.get("Light") if isinstance(level, dict) else None
                        if type(value) is int and 0 <= value <= 100:
                            result[key] = value
        first = result.get("ir_percent")
        if (first is not None and first >= 1 and
                (result.get("ir_channels") == 1 or result.get("ir_second_percent") == first)):
            result["ir_brightness"] = first
        try:
            row, level = white_row(table, index)
        except UnsupportedProfile:
            return result
        result.update(configured_mode=row["Mode"], configured_percent=level["Light"])
        if fill == "WhiteMode":
            result.update(white_mode=row["Mode"], saved_percent=level["Light"])
        return result

    async def close(self):
        async with self.lock:
            if self.session:
                try:
                    await self._post("global.logout", None)
                except CameraError:
                    pass
                finally:
                    self.session = 0

