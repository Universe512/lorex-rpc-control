"""Rule metadata and short-lived, camera-local smart detection events."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import re

_LOGGER = logging.getLogger(__name__)
START_TIMEOUT = 60
PULSE_TIMEOUT = 5
HEADER = re.compile(rb"^Code=(\w+);action=(Start|Stop|Pulse);index=0(?:;|$)")


def _id(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    return None


def enabled_rules(table):
    rules = {}
    if not isinstance(table, list) or not table or not isinstance(table[0], list):
        return rules
    for row in table[0]:
        if not isinstance(row, dict) or row.get("Enable") is not True:
            continue
        number = _id(row.get("Id"))
        code = row.get("Type")
        if number is None or not isinstance(code, str) or not re.fullmatch(r"\w{1,64}", code):
            continue
        name = row.get("Name")
        name = name.strip()[:100] if isinstance(name, str) else ""
        types = row.get("ObjectTypes")
        rules[code, number] = {
            "rule_id": number, "rule_type": code, "rule_name": name or f"Rule {number}",
            "object_types": [s[:32] for s in types if isinstance(s, str)] if isinstance(types, list) else [],
        }
    return rules


class Detections:
    def __init__(self, rules):
        self.rules = rules
        self.connected = False
        self.active = {}
        self.last = {}
        self.listeners = set()

    def subscribe(self, callback):
        self.listeners.add(callback)
        return lambda: self.listeners.discard(callback)

    def _notify(self):
        for callback in tuple(self.listeners):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Cannot publish smart sensor state")

    def connection(self, connected):
        if self.connected == connected:
            return
        self.connected = connected
        if not connected:
            for handle in self.active.values():
                handle.cancel()
            self.active.clear()
        self._notify()

    def _expire(self, key):
        if self.active.pop(key, None) is not None:
            self._notify()

    def consume(self, body):
        if not self.connected:
            return
        match = HEADER.match(body.strip())
        if not match:
            return
        code, action = (v.decode("ascii") for v in match.groups())
        candidates = [k for k in self.rules if k[0] == code]
        if not candidates:
            return
        _, _, raw = body.partition(b";data=")
        try:
            detail = json.loads(raw.strip()) if raw else {}
        except (ValueError, RecursionError):
            return
        if not isinstance(detail, dict):
            return
        number = detail.get("RuleID", detail.get("RuleId"))
        name = detail.get("Name", detail.get("RuleName"))
        if number is not None:
            candidates = [k for k in candidates if k[1] == _id(number)]
        elif name:
            candidates = [k for k in candidates if self.rules[k]["rule_name"] == name]
        if len(candidates) != 1:
            return
        rule = candidates[0]
        obj = detail.get("Object")
        if isinstance(obj, list):
            obj = obj[0] if obj else None
        if not isinstance(obj, dict):
            obj = {}
        event = _id(detail.get("EventID"))
        track = _id(obj.get("ObjectID"))
        key = (rule, event, None if event is not None else track)
        if action == "Stop":
            if event is None and track is None:
                # Some firmware only identifies the rule on Stop.
                keys = [k for k in self.active if k[0] == rule]
                if len(keys) != 1:
                    return
                key = keys[0]
            handle = self.active.pop(key, None)
            if handle:
                handle.cancel()
                self._notify()
            return
        previous = self.active.get(key)
        if previous:
            previous.cancel()
        ttl = START_TIMEOUT if action == "Start" else PULSE_TIMEOUT
        self.active[key] = asyncio.get_running_loop().call_later(ttl, self._expire, key)
        if previous and action == "Start":
            return
        kind = obj.get("ObjectType") or detail.get("ObjectType")
        if not isinstance(kind, str) or not kind.strip():
            kind = None
        self.last = {**self.rules[rule], "object_type": kind.strip()[:64] if kind else None,
                     "detected_at": datetime.now(timezone.utc).isoformat()}
        self._notify()
