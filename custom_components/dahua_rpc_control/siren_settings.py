"""Shared provisioning and per-camera siren defaults."""
from pathlib import Path

DEFAULT_DURATION = 10
MAX_DURATION = 300
DURATION_OPTION = "siren_duration"


def configured_duration(entry):
    value = entry.options.get(DURATION_OPTION, DEFAULT_DURATION)
    return value if type(value) is int and 1 <= value <= MAX_DURATION else DEFAULT_DURATION


def _enabled(path, entry_id):
    try:
        return entry_id in Path(path).read_text(encoding="utf8").splitlines()
    except FileNotFoundError:
        return False


async def siren_enabled(hass, entry):
    camera = entry.runtime_data.camera
    if camera.model not in ("E896AB", "E871AB") or not camera.identity:
        return False
    if not camera.identity == entry.unique_id == entry.data.get("identity"):
        return False
    if "enable_siren" in entry.options:
        return entry.options["enable_siren"] is True
    return await hass.async_add_executor_job(
        _enabled, hass.config.path("dahua_rpc_control_siren_entry.txt"), entry.entry_id
    )
