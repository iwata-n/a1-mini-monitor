"""Display fields from this A1 mini's existing MQTT status subscription."""
import math
import re
import time

from .telemetry_history import TelemetryHistory


def integer(value):
    try:
        if isinstance(value, bool) or not str(value).isdecimal():
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


COLOURS = {
    "黒": (18, 18, 18), "白": (248, 248, 248), "グレー": (137, 137, 137),
    "赤": (244, 32, 32), "黄": (255, 223, 0), "オレンジ": (255, 136, 20),
    "緑": (0, 155, 65), "青": (0, 80, 220), "紫": (130, 65, 185),
    "ピンク": (255, 155, 190), "茶": (138, 84, 50),
}


def colour_name(code):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", code):
        return ""
    rgb = bytes.fromhex(code[:6])
    distance, name = min((sum((a-b)**2 for a, b in zip(rgb, sample)), name)
                         for name, sample in COLOURS.items())
    return name if distance <= 60**2 else "#" + code[:6].upper()


def number_in_range(value, maximum):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not isinstance(value, bool) and math.isfinite(number) and 0 <= number <= maximum:
        return round(number, 1)
    return None


def bitmap(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{1,16}", value):
        return int(value, 16)
    return integer(value) if isinstance(value, int) else None


def update_filament(profile, tray):
    if "tray_type" in tray:
        material = tray["tray_type"]
        profile["material"] = material.strip()[:40] if isinstance(material, str) else None
    if "tray_color" in tray:
        code = tray["tray_color"]
        profile["colour"] = colour_name(code) or None
        profile["rgb"] = "#" + code[:6].upper() if profile["colour"] else None


class Feeder:
    def __init__(self):
        self.connected = self.active = None
        self.slots = [{} for _ in range(4)]
        self.external = {}

    def update(self, report):
        if isinstance(report.get("vt_tray"), dict):
            update_filament(self.external, report["vt_tray"])
        ams = report.get("ams")
        if not isinstance(ams, dict):
            return
        units = ams.get("ams")
        unit = next((u for u in units if isinstance(u, dict) and integer(u.get("id", 0)) == 0),
                    None) if isinstance(units, list) else None
        attached = bitmap(ams.get("ams_exist_bits"))
        if attached is not None:
            self.connected = bool(attached & 1)
        elif unit is not None:
            self.connected = True
        if "tray_now" in ams:
            active = integer(ams["tray_now"])
            self.active = active if active in (0, 1, 2, 3, 254, 255) else None
        if self.connected is False:
            self.slots = [{} for _ in range(4)]
            if self.active in range(4):
                self.active = None
            return
        occupied = bitmap(ams.get("tray_exist_bits"))
        if occupied is not None:
            for index, slot in enumerate(self.slots):
                if occupied & (1 << index):
                    slot["present"] = True
                else:
                    self.slots[index] = {"present": False}
        trays = unit.get("tray") if unit else None
        if isinstance(trays, list):
            for tray in trays:
                index = integer(tray.get("id")) if isinstance(tray, dict) else None
                if index in range(4) and self.slots[index].get("present") is not False:
                    update_filament(self.slots[index], tray)
        if self.active in range(4) and self.slots[self.active].get("present") is False:
            self.active = None

    def snapshot(self):
        return {"connected": self.connected, "active": self.active, "external": self.external.copy(),
                "slots": [slot.copy() for slot in self.slots]}


class PrinterTelemetry:
    """Keep current instruments scoped to this connection and feed the printer's history."""
    TEMPERATURES = {
        "nozzle_temper": ("nozzle", 400), "nozzle_target_temper": ("nozzle_target", 400),
        "bed_temper": ("bed", 160), "bed_target_temper": ("bed_target", 160),
    }

    def __init__(self, history=None):
        self.values = {}
        self.feeder = None
        self.history = history if history is not None else TelemetryHistory()
        self.stream = time.time_ns()

    def update(self, patch, received):
        stamp = int(received.timestamp())
        readings = {}
        for field, (key, maximum) in self.TEMPERATURES.items():
            if field not in patch:
                continue
            value = number_in_range(patch[field], maximum)
            self.values[key] = value
            if key in ("nozzle", "bed"):
                readings[key] = value
        if "spd_mag" in patch:
            self.values["speed_percent"] = number_in_range(patch["spd_mag"], 1000)
        if "fan_gear" in patch:
            gear = integer(patch["fan_gear"])
            self.values["fan_percent"] = round((gear & 255) * 100 / 255) if gear is not None and gear < 0xFFFFFFFF else None
        elif "cooling_fan_speed" in patch:
            # Studio converts the legacy 0–15 setting to 10% steps.
            level = integer(patch["cooling_fan_speed"])
            self.values["fan_percent"] = (level * 2 // 3) * 10 if level in range(16) else None
        if "fan_percent" in self.values:
            # push_status is a delta. The output holds until this connection reports a new setting.
            readings["fan_percent"] = self.values["fan_percent"]
        if "wifi_signal" in patch:
            signal = re.fullmatch(r"\s*(-\d{1,3})\s*(?:dBm)?\s*", str(patch["wifi_signal"]), re.IGNORECASE)
            dbm = int(signal[1]) if signal else None
            self.values["wifi_dbm"] = dbm if dbm is not None and -127 <= dbm < 0 else None
        if isinstance(patch.get("ams"), dict) or isinstance(patch.get("vt_tray"), dict):
            if self.feeder is None:
                self.feeder = Feeder()
            self.feeder.update(patch)
        if not self.values and self.feeder is None:
            return None
        self.history.record(self.stream, stamp, readings)
        snapshot = dict(self.values, updated_at=stamp, history=self.history.snapshot(stamp))
        if self.feeder is not None:
            snapshot["feeder"] = self.feeder.snapshot()
        return snapshot
