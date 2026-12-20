"""One serialized RPC session and one event subscription per camera."""
import asyncio
from datetime import timedelta
import logging
from pathlib import Path
from time import monotonic

from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .brightness import WHITE_CONTROL, estimate_illumination, white_matches
from .capabilities import Capabilities, discover, upgrade_options
from .detections import Detections, enabled_rules
from .events import listen, reconcile
from .talk import SplitTalk
from .rpc import LEGACY_MODELS, PROFILE_OPTIONS, Camera, CameraError, InvalidAuth, UnsupportedProfile

DOMAIN = "dahua_rpc_control"
PLATFORMS = ["light", "button", "sensor", "binary_sensor", "select", "siren", "number", "media_player", "camera"]


class Coordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(hass, logging.getLogger(__name__), name=DOMAIN,
                         config_entry=entry, update_interval=timedelta(seconds=15),
                         always_update=False)
        self.camera = Camera(async_get_clientsession(hass), **{
            key: entry.data.get(key) for key in ("host", "username", "password", "identity")
        })
        self.detections = None
        self.profiles = {}
        self.white_control = entry.options.get(WHITE_CONTROL, False)
        self.profile_options = ()
        self.capabilities = Capabilities()
        self.warning_player = None
        self.warning_changed = None
        self.talk_bridge = None
        self.talk_status = "No microphone packets yet"
        self.talk_changed = None
        self.command_lock = asyncio.Lock()
        self._return_modes = {}
        self.next_profiles = 0
        self.wake = asyncio.Event()
        self.tasks = []

    _off_window = None
    _off_timer = None

    def _reset_off(self):
        if self._off_timer is not None:
            self._off_timer.cancel()
        self._off_timer = self._off_window = None

    def _estimate(self, diagnostic, profile):
        code = diagnostic.get("WhiteLightStatus")
        model = self.camera.model
        if model != "E896AB" or type(code) is not int or code != 2:
            self._reset_off()
            return estimate_illumination(model, diagnostic)
        key = tuple(profile.get(k) for k in (
            "profile_choice", "configured_profile", "configured_scheme", "white_mode"))
        now = monotonic()
        if (self._off_window is None or self._off_window[0] != key
                or now - self._off_window[2] > 25):
            self._reset_off()
            self._off_window = (key, now, now)
            # Request new camera samples. Elapsed time alone never unlocks the light.
            self._off_timer = asyncio.get_running_loop().call_later(2.5, self.wake.set)
            return None
        start = self._off_window[1]
        self._off_window = (key, start, now)
        if self._off_timer is not None:
            self._off_timer.cancel()
            self._off_timer = None
        if now - start < 5:
            self._off_timer = asyncio.get_running_loop().call_later(
                min(2.5, 5 - (now - start)), self.wake.set)
            return None
        return estimate_illumination(model, diagnostic, settled=True)

    async def _async_update_data(self):
        async with self.camera.lock:
            try:
                state = await self.camera.status()
            except InvalidAuth:
                self._reset_off()
                raise ConfigEntryAuthFailed("Camera login rejected") from None
            except CameraError:
                self._reset_off()
                raise UpdateFailed("Cannot verify camera light status") from None
            optional_errors = (CameraError, KeyError, TypeError, IndexError, AttributeError, ValueError)
            try:
                diagnostic = await self.camera.diagnostics()
            except optional_errors:
                diagnostic = {}
            if self.white_control or monotonic() >= self.next_profiles:
                try:
                    self.profiles = await self.camera.profiles()
                except optional_errors:
                    self.profiles = {}
                self.next_profiles = monotonic() + (300 if self.profiles else 30)
            # The camera UI or a separate automation can end an override.
            index = self.profiles.get("configured_profile")
            if (index is not None and not self.command_lock.locked()
                    and self.profiles.get("configured_scheme") in ("WhiteMode", "InfraredMode", "AIMode")
                    and self.profiles.get("configured_mode") in ("Off", "Manual", "Auto")
                    and (self.profiles["configured_scheme"] != "WhiteMode"
                         or self.profiles["configured_mode"] != "Manual")):
                self._return_modes.pop(index, None)
            estimate = self._estimate(diagnostic, self.profiles)
            diagnostic["status_only"] = self.camera.model == "E896AB"
            return {"deterrence": state, "speaker": self.camera.speaker,
                    "continuous": estimate, **diagnostic, **self.profiles}

    async def profile_command(self, target):
        if target not in self.profile_options:
            raise HomeAssistantError("Profile selection is unavailable")
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    await self.camera.set_profile(target)
            except CameraError:
                self.wake.set()
                raise HomeAssistantError("Could not verify profile or schedule. Check the camera time plan.") from None
            for delay in (0, 0.6, 1.4, 2):
                if delay:
                    await asyncio.sleep(delay)
                self.next_profiles = 0
                await self.async_refresh()
                if self.last_update_success and self.data.get("profile_choice") == target:
                    return
            raise HomeAssistantError("Camera did not confirm the requested profile")

    def _lighting_target(self):
        index = self.data.get("configured_profile")
        if type(index) is not int or not self.last_update_success:
            raise HomeAssistantError("Cannot determine the current camera profile")
        return index

    async def scene_setting(self, key, value):
        if not self.profile_options:
            raise HomeAssistantError("Scene settings are disabled")
        index = self._lighting_target()
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    await self.camera.set_scene_setting(key, value, index)
            except CameraError:
                self.wake.set()
                raise HomeAssistantError("Could not save the setting. Check the scene and fill mode.") from None
            for delay in (0, 0.6, 1.4, 2):
                if delay:
                    await asyncio.sleep(delay)
                self.next_profiles = 0
                await self.async_refresh()
                if (self.last_update_success and self.data.get("configured_profile") == index
                        and self.data.get(key) == value):
                    return
            raise HomeAssistantError("Camera did not confirm the saved setting")

    async def _confirm_fill(self, index, target, ir_mode=None, image_mode=None):
        for delay in (0, 0.25, 0.5, 1):
            if delay:
                await asyncio.sleep(delay)
            state = await self.camera.profiles()
            if state.get("configured_profile") != index:
                raise UnsupportedProfile()
            if (state.get("configured_scheme") == target
                    and (ir_mode is None or state.get("ir_mode") == ir_mode)
                    and (image_mode is None or state.get("image_mode") == image_mode)):
                return state
        raise CameraError()

    async def _activate_auto_ir(self, index):
        """Use the same full preset for the Auto IR button and Smart handoff."""
        await self.camera.set_fill_mode("InfraredMode", index)
        ir = await self._confirm_fill(index, "InfraredMode")
        if ir.get("ir_mode") != "Auto":
            await self.camera.set_scene_setting("ir_mode", "Auto", index)
        if ir.get("image_mode") != "B/W":
            await self.camera.set_scene_setting("image_mode", "B/W", index)
        await self._confirm_fill(index, "InfraredMode", "Auto", "B/W")

    async def _select_fill(self, target, index, *, return_image=None):
        """Called under both locks. Re-engage IR before handing control to Smart."""
        if target != "AIMode":
            await self.camera.set_fill_mode(target, index)
            return
        state = await self.camera.profiles()
        previous = state.get("ir_mode")
        if return_image is None:
            return_image = state.get("image_mode")
        if (state.get("configured_profile") != index or previous not in ("Auto", "Manual", "Off")
                or return_image not in ("Colour", "Auto", "B/W")):
            raise UnsupportedProfile()
        await self._activate_auto_ir(index)
        await self.camera.set_fill_mode("AIMode", index)
        smart = await self._confirm_fill(index, "AIMode")
        if previous != "Auto":
            await self.camera.restore_inactive_ir(previous, index)
        if smart.get("image_mode") != return_image:
            await self.camera.set_scene_setting("image_mode", return_image, index)
        await self._confirm_fill(index, "AIMode", previous, return_image)

    async def fill_command(self, target):
        if not self.white_control:
            raise HomeAssistantError("Fill light control is disabled")
        index = self._lighting_target()
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    await self._select_fill(target, index)
                    self._return_modes.pop(index, None)
            except UnsupportedProfile:
                self.wake.set()
                raise HomeAssistantError("Profile changed or fill type is unsupported. Check the current scene.") from None
            except CameraError:
                self.wake.set()
                raise HomeAssistantError("Could not confirm the fill light change. Rechecking status.") from None
            for delay in (0, 0.6, 1.4, 2):
                if delay:
                    await asyncio.sleep(delay)
                await self.async_refresh()
                if (self.last_update_success and self.data.get("configured_profile") == index
                        and self.data.get("configured_scheme") == target):
                    return
            raise HomeAssistantError("Camera did not confirm the requested fill light mode")

    async def white_command(self, mode, percent=None):
        if not self.white_control:
            raise HomeAssistantError("White light control is disabled")
        index = self._lighting_target()
        scheme = "WhiteMode"
        if self.data.get("configured_scheme") != scheme:
            raise HomeAssistantError("Select White light before editing white settings.")
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    await self.camera.set_white(mode, percent, index, scheme)
                    if mode != "Manual":
                        self._return_modes.pop(index, None)
            except UnsupportedProfile:
                self.wake.set()
                raise HomeAssistantError(
                    "Scene or fill type changed or does not support white illumination"
                ) from None
            except CameraError:
                self.wake.set()
                raise HomeAssistantError("Could not confirm the lighting write. Rechecking status.") from None
            # Settings and imaging status can settle at different times. Retry reads only.
            for delay in (0, 0.6, 1.4, 2):
                if delay:
                    await asyncio.sleep(delay)
                await self.async_refresh()
                if (not self.last_update_success or self.data.get("configured_profile") != index
                        or self.data.get("configured_scheme") != scheme):
                    continue
                if white_matches(self.data, mode, percent):
                    return
            raise HomeAssistantError("Camera did not confirm the saved mode and live light status")

    async def _reset_white_output(self, index, scheme):
        """Clear the previous output before applying either automatic preset."""
        if scheme != "WhiteMode":
            await self.camera.set_fill_mode("WhiteMode", index)
            for delay in (0, 0.25, 0.5, 1):
                if delay:
                    await asyncio.sleep(delay)
                check = await self.camera.profiles()
                if check.get("configured_profile") != index:
                    raise UnsupportedProfile()
                if check.get("configured_scheme") == "WhiteMode":
                    break
            else:
                raise CameraError()
        await self.camera.set_white("Off", None, index, "WhiteMode")
        for delay in (0, 0.25, 0.5, 1, 2):
            if delay:
                await asyncio.sleep(delay)
            check = await self.camera.profiles()
            if check.get("configured_profile") != index or check.get("configured_scheme") != "WhiteMode":
                raise UnsupportedProfile()
            if check.get("white_mode") == "Off":
                diagnostic = await self.camera.diagnostics()
                if white_matches({**check, **diagnostic}, "Off", None):
                    return
        raise CameraError()

    async def _restore_light(self, index, scheme, saved):
        """Restore just the fields the manual override can change, under both locks."""
        target = saved["configured_scheme"]
        mode = saved["configured_mode"]
        if target == "AIMode" or (target == "WhiteMode" and mode == "Auto"):
            await self._reset_white_output(index, scheme)
            scheme = "WhiteMode"
        if target != scheme:
            await self._select_fill(target, index, return_image=saved["image_mode"])
            if target != "AIMode":
                await self._confirm_fill(index, target)
        # Apply an inactive white row only after switching to IR or Smart.
        await self.camera.restore_white(mode, saved["configured_percent"], index, target)
        if target != "AIMode":
            await self.camera.set_scene_setting("image_mode", saved["image_mode"], index)

    async def lighting_command(self, choice, percent=None):
        """Persist a lighting choice on the current scene, independent of the LED estimate."""
        targets = {"Manual": "WhiteMode", "Auto": "WhiteMode",
                   "IR": "InfraredMode", "AutoIR": "InfraredMode", "Smart": "AIMode"}
        preset_image = {"Auto": "Colour", "Smart": "Auto"}.get(choice)
        if not self.white_control or (choice not in targets and choice != "Restore"):
            raise HomeAssistantError("Unsupported lighting choice")
        if percent is not None and (choice != "Manual" or type(percent) is not int or not 1 <= percent <= 100):
            raise HomeAssistantError("Select a brightness from 1 to 100 percent")
        index = self._lighting_target()
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    running = await self.camera.status()
                    current = await self.camera.profiles()
                    scheme = current.get("configured_scheme")
                    if current.get("configured_profile") != index or scheme not in targets.values():
                        raise UnsupportedProfile()
                    if (current.get("ir_mode") not in ("Off", "Auto", "Manual")
                            or current.get("configured_mode") not in ("Off", "Auto", "Manual")
                            or current.get("image_mode") not in ("Auto", "Colour", "B/W")
                            or (choice == "Smart" and not current.get("smart_supported"))):
                        raise UnsupportedProfile()
                    mode = current.get("configured_mode")
                    manual = scheme == "WhiteMode" and mode == "Manual"
                    saved = self._return_modes.get(index) if choice == "Restore" else None
                    if choice == "Restore" and not saved:
                        choice = "IR"
                    target = saved["configured_scheme"] if saved else targets[choice]
                    if choice == "Manual" and (not manual or index not in self._return_modes):
                        level = current.get("configured_percent")
                        if (mode not in ("Manual", "Off", "Auto") or type(level) is not int
                                or not 0 <= level <= 100 or current.get("image_mode") not in ("Auto", "Colour", "B/W")):
                            raise UnsupportedProfile()
                        self._return_modes[index] = {key: current[key] for key in (
                            "configured_scheme", "configured_mode", "configured_percent", "image_mode")}
                    if choice == "Manual" and percent is None:
                        percent = current.get("configured_percent")
                        if type(percent) is not int or not 0 <= percent <= 100:
                            raise UnsupportedProfile()
                        percent = max(1, percent)
                    # A separate spotlight (including one left by an earlier release)
                    # can mask white brightness or keep the LEDs lit in IR.
                    if running:
                        await self.camera.set_deterrence(False)
                        for delay in (0, 0.25, 0.5, 1):
                            if delay:
                                await asyncio.sleep(delay)
                            if await self.camera.status() is False:
                                break
                        else:
                            raise CameraError()
                    if saved:
                        await self._restore_light(index, scheme, saved)
                    if choice == "Manual" and current.get("image_mode") != "Colour":
                        await self.camera.set_scene_setting("image_mode", "Colour", index)
                    if choice in ("Auto", "Smart"):
                        await self._reset_white_output(index, scheme)
                        scheme = "WhiteMode"
                    if not saved and target == "WhiteMode":
                        await self.camera.set_white(choice, percent, index, scheme)
                        if scheme != target:
                            # Stage the level first so selecting white cannot flash at a stale level.
                            for delay in (0, 0.25, 0.5, 1):
                                if delay:
                                    await asyncio.sleep(delay)
                                check = await self.camera.profiles()
                                if check.get("configured_profile") != index or check.get("configured_scheme") != scheme:
                                    raise UnsupportedProfile()
                                if check.get("configured_mode") == choice and (
                                        percent is None or check.get("configured_percent") == percent):
                                    break
                            else:
                                raise CameraError()
                    if choice == "AutoIR":
                        await self._activate_auto_ir(index)
                    elif not saved and scheme != target:
                        await self._select_fill(target, index, return_image=preset_image)
                    if choice == "Auto":
                        await self.camera.set_scene_setting("image_mode", preset_image, index)
            except (CameraError, KeyError, TypeError, IndexError, AttributeError):
                self.wake.set()
                raise HomeAssistantError("Could not verify the lighting change. Check the current scene.") from None
            for delay in (0, 0.5, 1, 2):
                if delay:
                    await asyncio.sleep(delay)
                await self.async_refresh()
                if (not self.last_update_success or self.data.get("configured_profile") != index
                        or self.data.get("configured_scheme") != target or self.data.get("deterrence") is not False):
                    continue
                if choice == "AutoIR" and (self.data.get("ir_mode") != "Auto"
                                           or self.data.get("image_mode") != "B/W"):
                    continue
                if preset_image is not None and self.data.get("image_mode") != preset_image:
                    continue
                if saved:
                    if all(self.data.get(key) == value for key, value in saved.items()):
                        self._return_modes.pop(index, None)
                        return
                    continue
                if target != "WhiteMode" or (self.data.get("white_mode") == choice and
                        (percent is None or self.data.get("saved_percent") == percent)):
                    if choice != "Manual":
                        self._return_modes.pop(index, None)
                    if choice == "Manual" and self.data.get("image_mode") != "Colour":
                        continue
                    return
            self.wake.set()
            raise HomeAssistantError("Camera did not confirm the requested lighting mode")

    async def command(self, on):
        """Legacy spotlight-only installations with white control disabled."""
        if self.white_control:
            return await self.lighting_command("Manual" if on else "Restore")
        async with self.command_lock:
            try:
                async with self.camera.lock:
                    await self.camera.set_deterrence(on)
            except CameraError:
                self.wake.set()
                raise HomeAssistantError("Spotlight command failed. Checking status.") from None
            for delay in (0, 0.4, 1):
                if delay:
                    await asyncio.sleep(delay)
                await self.async_refresh()
                if self.last_update_success and self.data.get("deterrence") is on:
                    return
            self.wake.set()
            raise HomeAssistantError("Camera did not confirm the requested spotlight state")

    def report_talk(self, status):
        if status != self.talk_status:
            self.talk_status = status
            if self.talk_changed:
                self.talk_changed()

    async def stop(self):
        if self.talk_bridge:
            await self.talk_bridge.close()
        self._reset_off()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.camera.close()


def _white_default(path, entry_id):
    """Optional site default for existing entries, scoped to exact HA entry IDs."""
    try:
        return entry_id in Path(path).read_text(encoding="utf8").splitlines()
    except FileNotFoundError:
        return False


async def _entry_feature(hass, entry, key, legacy_file):
    """Explicit choices override pre-wizard, installation-specific defaults."""
    if key in entry.options:
        return entry.options[key] is True
    return await hass.async_add_executor_job(
        _white_default, hass.config.path(legacy_file), entry.entry_id
    )


async def async_setup_entry(hass, entry):
    if WHITE_CONTROL not in entry.options and await hass.async_add_executor_job(
        _white_default, hass.config.path("dahua_rpc_control_white_entries.txt"), entry.entry_id
    ):
        hass.config_entries.async_update_entry(entry, options={**entry.options, WHITE_CONTROL: True})
    coordinator = Coordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
        if not entry.data.get("identity"):
            hass.config_entries.async_update_entry(
                entry, data=dict(entry.data, identity=coordinator.camera.identity)
            )
        camera = coordinator.camera
        pinned = bool(camera.identity and camera.identity == entry.unique_id == entry.data.get("identity"))
        if pinned:
            caps = coordinator.capabilities = await discover(camera, coordinator.profiles)
            camera.siren_capable = caps.siren
            migrated = upgrade_options(entry, camera.model)
            if migrated is not None:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "capability_schema": 1}, options=migrated
                )
            auto = camera.model not in LEGACY_MODELS
            coordinator.white_control = caps.white and entry.options.get(WHITE_CONTROL, auto) is True
            if caps.scenes and ((auto and "scene_controls" not in entry.options)
                                or await _entry_feature(
                                    hass, entry, "scene_controls", "dahua_rpc_control_profile_entries.txt"
                                )):
                coordinator.profile_options = tuple(PROFILE_OPTIONS)
            try:
                async with coordinator.camera.lock:
                    table = await coordinator.camera._table("VideoAnalyseRule")
                rules = enabled_rules(table)
                if rules:
                    coordinator.detections = Detections(rules)
            except CameraError:
                coordinator.logger.warning("Smart rules unavailable. Reload this camera to retry discovery.")
        else:
            coordinator.white_control = False
        coordinator.standard_talk = coordinator.capabilities.talk and (
            (camera.model not in LEGACY_MODELS and "standard_talk" not in entry.options)
            or await _entry_feature(hass, entry, "standard_talk", "dahua_rpc_control_standard_talk.txt")
        )
        if coordinator.standard_talk:
            bridge = SplitTalk(coordinator.camera, int(bool(entry.options.get("use_substream"))),
                               coordinator.report_talk)
            try:
                await bridge.start()
            except OSError:
                coordinator.report_talk("Local connection failed, using direct feed")
            else:
                coordinator.talk_bridge = bridge
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await coordinator.stop()
        raise
    coordinator.tasks = [
        entry.async_create_background_task(hass, listen(coordinator.camera, coordinator.wake, coordinator.detections), "Lorex CGI"),
        entry.async_create_background_task(hass, reconcile(coordinator.wake, coordinator.async_refresh), "Lorex status"),
    ]
    return True


async def async_unload_entry(hass, entry):
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.stop()
    return True

