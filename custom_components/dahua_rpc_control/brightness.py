"""Map confirmed visible outputs to a single HA brightness value."""

CONTINUOUS_PERCENT = "continuous_percent"
DEFAULT_PERCENT = 40
WHITE_CONTROL = "white_control"


def daylight_off(data):
    """Code 2 alone can occur while the LEDs are on during a transition."""
    need = data.get("NeedFillLight")
    return data.get("WhiteLightStatus") == 2 and type(need) is int and need == 0


def white_matches(data, mode, percent):
    """Require saved settings and a compatible live status after a command."""
    code = data.get("WhiteLightStatus")
    if data.get("white_mode") != mode:
        return False
    if mode == "Manual":
        return data.get("saved_percent") == percent and code == 3
    if mode == "Off":
        return code == 4
    if data.get("status_only"):
        # Accept the saved Auto setting during the settling window, without unlocking.
        return mode == "Auto" and type(code) is int and code in (1, 2, 4)
    return mode == "Auto" and (code in (1, 4) or daylight_off(data))


def white_brightness(data, auto_percent):
    mode = data.get("white_mode")
    if mode == "Manual" and data.get("WhiteLightStatus") == 3:
        return max(1, round(data["saved_percent"] * 255 / 100))
    if mode == "Off" and data.get("WhiteLightStatus") == 4:
        return 0
    if mode == "Auto" and white_matches(data, mode, None):
        return visible_brightness(False, data.get("continuous"), auto_percent)
    return None


def estimate_illumination(model, diagnostic, *, settled=False):
    """Provisional observations for these two models, never a power reading."""
    code = diagnostic.get("WhiteLightStatus")
    need = diagnostic.get("NeedFillLight")
    if type(code) is not int:
        return None
    if model not in ("E871AB", "E896AB"):
        return {3: True, 4: False}.get(code)
    if model == "E896AB":
        if code == 2:
            return False if settled else None
        return {1: True, 3: True, 4: False}.get(code)
    if code == 1 and type(need) is int and need in (0, 1):
        return bool(need)
    if daylight_off(diagnostic):
        return False
    if code in (3, 4):
        return code == 3
    return None


def visible_brightness(deterrence, continuous, percent=DEFAULT_PERCENT):
    if deterrence is True:
        return 255
    if deterrence is None or continuous is None:
        return None
    return round(255 * percent / 100) if continuous else 0
