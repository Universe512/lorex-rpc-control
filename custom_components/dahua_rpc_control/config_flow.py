"""Native Home Assistant onboarding and per-camera settings."""
from ipaddress import IPv4Address
import json
import re

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import DOMAIN
from .compatibility import collect
from .brightness import CONTINUOUS_PERCENT, DEFAULT_PERCENT, WHITE_CONTROL
from .rpc import Camera, CameraError, InvalidAuth, WHITE_FIELD, FILL_TYPES
from .siren_settings import siren_enabled

try:
    from homeassistant.components.labs import async_is_preview_feature_enabled
    from homeassistant.generated.labs import LABS_PREVIEW_FEATURES
except ImportError:  # Core versions without Labs or its feature registry
    async_is_preview_feature_enabled = None
    LABS_PREVIEW_FEATURES = {}

FEATURES = (WHITE_CONTROL, "scene_controls", "use_substream", "standard_talk", "enable_siren")


def talk_labs_status(hass):
    """Read the global switch each time a form opens. Never change Labs."""
    enabled = None
    if (async_is_preview_feature_enabled is not None
            and "two_way_audio" in LABS_PREVIEW_FEATURES.get("camera", {})
            and "labs" in hass.config.components):
        try:
            enabled = async_is_preview_feature_enabled(hass, "camera", "two_way_audio")
        except (KeyError, AttributeError, TypeError, RuntimeError):
            pass
    if enabled is True:
        return "Two-way audio is enabled in Home Assistant Labs."
    if enabled is False:
        return ("Two-way audio is off in Home Assistant Labs. You can finish setup now. "
                "To use the microphone, enable Two-way audio in Settings → System → Labs.")
    return ("Could not verify Two-way audio in Labs. Check Settings → System → Labs "
            "for this feature on your Home Assistant version.")


def normalize_host(value):
    """Accept a direct camera address without URL credentials or paths."""
    value = value.strip().lower().removeprefix("http://").removesuffix("/")
    host, sep, port = value.partition(":")
    host = host.removesuffix(".")
    if sep and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise ValueError
    if re.fullmatch(r"[0-9.]+", host):
        host = str(IPv4Address(host))
    elif len(host) > 253 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError
    return f"{host}:{int(port)}" if sep and int(port) != 80 else host


def _credentials(values, *, address=True):
    fields = {}
    for key in (("host", "username") if address else ("username",)):
        value = values.get(key, "")
        if key == "host" and any(char in value for char in "@?#"):
            value = ""
        fields[vol.Required(key, description={"suggested_value": value})] = str
    fields[vol.Required("password")] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
    return vol.Schema(fields)


def _setup_defaults(model, lighting):
    """Defaults for a new camera only. Existing entries retain their choices."""
    return {WHITE_CONTROL: lighting, "scene_controls": lighting, "standard_talk": model in WHITE_FIELD}


def _features(values):
    return {vol.Required(key, default=values.get(key, False)): bool for key in FEATURES}


class LightingOptions(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        return self.async_show_menu(step_id="init", menu_options=["features", "compatibility"])

    async def async_step_compatibility(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="compatibility",
                data_schema=vol.Schema({vol.Required("include_rtsp", default=False): bool}),
            )
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None:
            return self.async_abort(reason="camera_unavailable")
        report = await collect(runtime.camera, user_input["include_rtsp"])
        return self.async_show_form(
            step_id="report",
            data_schema=vol.Schema({
                vol.Optional("report", default=json.dumps(report, indent=2)):
                    TextSelector(TextSelectorConfig(multiline=True)),
            }),
            last_step=True,
        )

    async def async_step_report(self, user_input=None):
        # Never persist the report or treat the form as an options update.
        return self.async_abort(reason="report_closed")

    async def async_step_features(self, user_input=None):
        entry = self.config_entry
        if user_input is not None:
            return self.async_create_entry(title="", data={**entry.options, **user_input})
        values = dict(entry.options)
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            values.setdefault("scene_controls", bool(runtime.profile_options))
            values.setdefault("standard_talk", runtime.standard_talk)
            if "enable_siren" not in values:
                values["enable_siren"] = await siren_enabled(self.hass, entry)
        fields = _features(values) if runtime and runtime.camera.model in WHITE_FIELD else {}
        fields[vol.Required(CONTINUOUS_PERCENT, default=values.get(CONTINUOUS_PERCENT, DEFAULT_PERCENT))] = (
            vol.All(vol.Coerce(int), vol.Range(min=1, max=100))
        )
        return self.async_show_form(
            step_id="features", data_schema=vol.Schema(fields),
            description_placeholders={"talk_status": talk_labs_status(self.hass) if "standard_talk" in fields else ""},
        )


class LorexFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return LightingOptions()

    async def _connect(self, values, entry=None):
        errors = {}
        try:
            host = normalize_host(values["host"])
        except ValueError:
            errors["host"] = "invalid_host"
        username = values["username"].strip()
        if not username:
            errors["username"] = "empty_username"
        if not values["password"]:
            errors["password"] = "empty_password"
        if errors:
            return errors
        for other in self._async_current_entries():
            if entry and other.entry_id == entry.entry_id:
                continue
            try:
                if normalize_host(other.data["host"]) == host:
                    return {"host": "host_in_use"}
            except (KeyError, ValueError):
                continue
        data = {"host": host, "username": username, "password": values["password"]}
        camera = Camera(async_get_clientsession(self.hass), **data)
        try:
            await camera.status()
            if not camera.identity:
                return {"base": "cannot_connect"}
            if entry:
                if any(pin and pin != camera.identity for pin in (entry.unique_id, entry.data.get("identity"))):
                    return {"base": "wrong_camera"}
            else:
                await self.async_set_unique_id(camera.identity)
                self._abort_if_unique_id_configured()
                self._model = camera.model if isinstance(camera.model, str) and camera.model in WHITE_FIELD else None
                self._lighting = False
                if not self._model:
                    # Keep the original basic spotlight path for other RPC models.
                    self._connection = dict(data, identity=camera.identity)
                    return {}
                try:
                    profile = await camera.profiles()
                except (CameraError, KeyError, IndexError, TypeError, AttributeError, ValueError):
                    pass  # A restricted account can still use the base entities.
                else:
                    self._lighting = (
                        isinstance(profile, dict) and profile.get("configured_scheme") in FILL_TYPES
                        and profile.get("configured_mode") in ("Manual", "Off", "Auto")
                        and type(profile.get("configured_percent")) is int
                        and profile.get("image_mode") in ("Auto", "Colour", "B/W")
                    )
            self._connection = dict(data, identity=camera.identity)
        except InvalidAuth:
            return {"base": "invalid_auth"}
        except (CameraError, OSError, TimeoutError):
            return {"base": "cannot_connect"}
        finally:
            await camera.close()
        return {}

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            errors = await self._connect(user_input)
            if not errors:
                return await self.async_step_camera()
        return self.async_show_form(step_id="user", errors=errors,
                                    data_schema=_credentials(user_input or {}))

    async def async_step_camera(self, user_input=None):
        errors = {}
        defaults = _setup_defaults(self._model, self._lighting)
        name = ""
        if user_input is not None:
            name = user_input["name"].strip()
            defaults.update(user_input)
            if not name or len(name) > 64 or not name.isprintable():
                errors["name"] = "invalid_name"
            elif any(e.title.casefold() == name.casefold() for e in self._async_current_entries()):
                errors["name"] = "name_in_use"
            else:
                self._abort_if_unique_id_configured()
                self._async_abort_entries_match({"host": self._connection["host"]})
                return self.async_create_entry(
                    title=name, data=self._connection,
                    options={key: defaults.get(key, False) for key in FEATURES},
                    description="camera_talk" if defaults["standard_talk"] else "camera",
                    description_placeholders=(
                        {"talk_status": talk_labs_status(self.hass)} if defaults["standard_talk"] else {}
                    ),
                )
        step = "camera" if self._lighting else "limited"
        placeholders = {"host": self._connection["host"]}
        if self._model:
            placeholders["model"] = self._model
            placeholders["talk_status"] = talk_labs_status(self.hass)
        else:
            step = "basic"
        return self.async_show_form(
            step_id=step, errors=errors, description_placeholders=placeholders,
            data_schema=vol.Schema({
                vol.Required("name", description={"suggested_value": name}): str,
                **(_features(defaults) if self._model else {}),
            }),
        )

    async def async_step_limited(self, user_input=None):
        return await self.async_step_camera(user_input)

    async def async_step_basic(self, user_input=None):
        return await self.async_step_camera(user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._repair(self._get_reconfigure_entry(), user_input, "reconfigure")

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        return await self._repair(self._get_reauth_entry(), user_input, "reauth_confirm")

    async def _repair(self, entry, user_input, step):
        errors = {}
        change_host = step == "reconfigure"
        if user_input is not None:
            values = user_input if change_host else {**user_input, "host": entry.data["host"]}
            errors = await self._connect(values, entry)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates=self._connection,
                    reason="reconfigure_successful" if change_host else "reauth_successful",
                )
        return self.async_show_form(
            step_id=step, errors=errors,
            description_placeholders={"name": entry.title, "host": entry.data["host"]},
            data_schema=_credentials(user_input or entry.data, address=change_host),
        )
