import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import closing

from a1_mini_monitor.print_events import PrintProgress
from a1_mini_monitor.telemetry_history import TelemetryHistory


class PrinterTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tracker = PrintProgress()
        self.start = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def report(self, patch, seconds=0):
        return self.tracker.update(patch, self.start + timedelta(seconds=seconds))

    def test_event_history_upgrades_sensor_only_db_and_expires_per_printer(self):
        t = int(self.start.timestamp())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with closing(sqlite3.connect(path / TelemetryHistory.DB)) as db, db:
                db.execute("CREATE TABLE readings (printer TEXT, channel TEXT, stamp INTEGER, "
                           "stream INTEGER, value REAL, PRIMARY KEY(printer, channel, stream, stamp)) WITHOUT ROWID")
                db.execute("INSERT INTO readings VALUES ('A1', 'bed', ?, 1, 55)", (t,))
                db.execute("CREATE TABLE print_events (printer TEXT, stamp INTEGER, kind TEXT, layer INTEGER, total INTEGER)")
                db.execute("INSERT INTO print_events VALUES ('A1', ?, 'start', 0, 30)", (t,))
            history = TelemetryHistory(path, "A1", t)
            self.assertEqual(history.snapshot(t)["bed"], [(t, 55)])
            self.assertEqual([e["kind"] for e in history.events(t)], ["start"])
            history.record_event(t + 1, "pause", 2, 30)
            history.record_event(t + 1, "resume", 2, 30)
            name = "20261201-090001-000001.jpg"
            history.record_event(t + 1, "inspection_ok", 2, 30, inspection=name)
            history.flush(force=True, now=t + 1)
            restored = TelemetryHistory(path, "a1", t + 1)
            self.assertEqual(restored.snapshot(t + 1)["bed"], [(t, 55)])
            events = restored.events(t + 1)
            self.assertEqual([e["kind"] for e in events], ["inspection_ok", "resume", "pause", "start"])
            self.assertEqual(events[0]["inspection"], name)
            self.assertNotIn("inspection", events[-1])
            self.assertEqual(TelemetryHistory(path, "other", t + 1).events(t + 1), [])
            self.assertEqual(len(restored.events(t + 3602)), 4)
            restored.expire_saved(t + TelemetryHistory.WINDOW + 2)
            self.assertEqual(TelemetryHistory(path, "A1", t + 1).events(t + 1), [])

    def test_job_change_clears_percent_but_idle_and_pause_keep_printer_readings(self):
        first = self.report({"gcode_state": "RUNNING", "task_id": "one", "mc_percent": "42", "bed_temper": 60})
        self.assertEqual(first["percent"], 42)
        paused = self.report({"gcode_state": "PAUSE"}, 15)
        self.assertEqual(paused["percent"], 42)
        next_print = self.report({"task_id": "two", "gcode_state": "PREPARE"}, 30)
        self.assertNotIn("percent", next_print)
        self.assertEqual(next_print["telemetry"]["bed"], 60)
        self.assertEqual(self.report({"mc_percent": 0}, 40)["percent"], 0)
        self.assertIsNone(self.report({"mc_percent": 101}, 50)["percent"])
        idle = self.report({"gcode_state": "IDLE", "mc_percent": 100, "bed_target_temper": 0}, 60)
        self.assertNotIn("percent", idle)
        self.assertEqual(idle["telemetry"]["bed_target"], 0)

    def test_traces_sample_each_sensor_only_when_it_reports_and_expire(self):
        first = self.report({"nozzle_temper": "205.25", "bed_temper": 60, "nozzle_target_temper": 210})
        t = int(self.start.timestamp())
        self.report({"nozzle_temper": 206}, 3)
        data = self.report({"bed_temper": 59.5}, 20)["telemetry"]
        self.assertEqual(data["history"], {"nozzle": [(t + 3, 206)], "bed": [(t, 60), (t + 20, 59.5)], "fan_percent": []})
        self.assertEqual(first["telemetry"]["history"]["nozzle"], [(t, 205.2)])
        self.assertEqual(data["nozzle_target"], 210)
        for seconds in range(21, 3700, 3):
            self.report({"nozzle_temper": 200}, seconds)
        data = self.report({"layer_num": 3}, 3700)["telemetry"]
        self.assertEqual(data["history"]["bed"], [])
        self.assertLessEqual(len(data["history"]["nozzle"]), 361)
        self.assertGreaterEqual(data["history"]["nozzle"][0][0], t + 100)
        self.assertNotIn("telemetry", PrintProgress().update({}, self.start))

    def test_unavailable_sensor_is_not_zero_and_fan_uses_studio_scaling(self):
        data = self.report({"nozzle_temper": "nan", "bed_temper": -1, "nozzle_target_temper": False,
                            "wifi_signal": "?", "spd_mag": 100, "cooling_fan_speed": "15"})["telemetry"]
        self.assertEqual([data[k] for k in ("nozzle", "bed", "nozzle_target", "wifi_dbm")], [None] * 4)
        self.assertEqual((data["speed_percent"], data["fan_percent"]), (100, 100))
        data = self.report({"cooling_fan_speed": "8", "wifi_signal": "-48dBm", "nozzle_target_temper": 0}, 10)["telemetry"]
        self.assertEqual((data["fan_percent"], data["wifi_dbm"], data["nozzle_target"]), (50, -48, 0))
        data = self.report({"fan_gear": 0xCC8800, "cooling_fan_speed": "15"}, 20)["telemetry"]
        self.assertEqual(data["fan_percent"], 0)
        self.assertEqual(self.report({"fan_gear": 128}, 30)["telemetry"]["fan_percent"], 50)
        self.assertIsNone(self.report({"cooling_fan_speed": "16"}, 40)["telemetry"]["fan_percent"])

    def test_fan_trace_preserves_changes_and_zero_and_carries_only_known_output(self):
        t = int(self.start.timestamp())
        self.assertEqual(self.report({"bed_temper": 60})["telemetry"]["history"]["fan_percent"], [])
        first = self.report({"fan_gear": 0}, 1)["telemetry"]
        self.report({"layer_num": 1}, 2)
        self.report({"layer_num": 2}, 3)
        self.report({"cooling_fan_speed": "15"}, 4)
        self.report({"fan_gear": 128}, 6)
        self.report({"fan_gear": -1}, 7)
        self.report({"nozzle_temper": 215}, 20)
        self.report({"fan_gear": 102}, 95)
        result = self.report({"fan_gear": 0}, 95)["telemetry"]
        self.assertEqual(result["history"]["fan_percent"],
                         [(t + sec, level) for sec, level in ((1, 0), (3, 0), (4, 100), (6, 50),
                                                              (7, None), (20, None), (95, 0))])
        self.assertEqual(first["history"]["fan_percent"], [(t + 1, 0)])
        self.assertEqual(self.report({"layer_num": 3}, 0)["telemetry"]["history"]["fan_percent"], [(t, 0)])

    def test_fan_trace_is_bounded_even_when_output_changes_every_second(self):
        t = int(self.start.timestamp())
        store = TelemetryHistory()
        for sec in range(3700):
            store.record(1, t + sec, {"fan_percent": 100 if sec % 2 else 0})
        history = store.snapshot(t + 3699)["fan_percent"]
        self.assertEqual((len(history), history[0], history[-1]), (3601, (t + 99, 100), (t + 3699, 100)))
        self.assertNotIn("telemetry", PrintProgress().update({"gcode_state": "IDLE"}, self.start))

    def test_saved_hour_survives_restart_and_is_scoped_to_printer_and_connection(self):
        t = int(self.start.timestamp())
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            first = TelemetryHistory(directory, "printer-a", t)
            first.record(1, t, {"nozzle": 180, "fan_percent": 0})
            first.record(1, t + 2, {"nozzle": 185})
            first.flush(force=True, now=t + 2)
            first.record(1, t + 4, {"nozzle": 190, "fan_percent": 100})
            first.flush(force=True, now=t + 4)
            second = TelemetryHistory(directory, "PRINTER-A", t + 5)
            self.assertEqual(second.snapshot(t + 5), first.snapshot(t + 5))
            self.assertEqual(second.snapshot(t + 5)["nozzle"], [(t + 4, 190)])
            second.record(2, t + 6, {"nozzle": 200, "fan_percent": 30})
            second.flush(force=True, now=t + 6)
            reopened = TelemetryHistory(directory, "printer-a", t + 1800)
            self.assertEqual(reopened.snapshot(t + 1800)["fan_percent"],
                             [(t, 0), (t + 4, 100), (t + 6, None), (t + 6, 30)])
            self.assertFalse(any(TelemetryHistory(directory, "printer-b", t + 6).snapshot(t + 6).values()))
            self.assertFalse(any(TelemetryHistory(directory, "printer-a", t + 3607).snapshot(t + 3607).values()))
            extended = TelemetryHistory(directory, "printer-a", t + 23 * 3600)
            self.assertEqual(extended.snapshot(t + 23 * 3600, extended=True)["nozzle"],
                             [(t + 4, 190), (t + 6, None), (t + 6, 200)])
            reopened.expire_saved(t + TelemetryHistory.WINDOW + 7)
            self.assertFalse(any(TelemetryHistory(directory, "printer-a", t + 6).snapshot(t + 6).values()))

    def test_failed_checkpoint_keeps_live_samples_for_retry(self):
        t = int(self.start.timestamp())
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            history = TelemetryHistory(directory, "A1", t)
            history.path.mkdir()
            history.record(3, t, {"bed": 49, "fan_percent": 0})
            history.flush(force=True, now=t)
            self.assertTrue(history.error)
            history.path.rmdir()
            history.record(3, t + 1, {"bed": 50, "fan_percent": 100})
            history.flush(force=True, now=t + 1)
            self.assertFalse(history.error)
            restored = TelemetryHistory(directory, "A1", t + 1).snapshot(t + 1)
            self.assertEqual(restored["bed"], [(t + 1, 50)])
            self.assertEqual(restored["fan_percent"], [(t, 0), (t + 1, 100)])

    def test_ams_deltas_by_slot_removal_reinsertion_and_external_spool(self):
        first = self.report({"ams": {"ams_exist_bits": "1", "tray_exist_bits": "a", "tray_now": "3",
            "ams": [{"id": "0", "sn": "private-serial", "tray": [
                {"id": "1", "tray_type": "PLA", "tray_color": "121212FF", "tag_uid": "private-tag"},
                {"id": "3", "tray_type": "PETG", "tray_color": "FFFFFF"}]}]}})
        feeder = first["telemetry"]["feeder"]
        self.assertEqual((feeder["active"], feeder["connected"]), (3, True))
        self.assertEqual([slot["present"] for slot in feeder["slots"]], [False, True, False, True])
        self.assertEqual(feeder["slots"][1]["colour"], "黒")
        self.assertNotIn("private-", json.dumps(first))
        feeder = self.report({"ams": {"ams": [{"id": "0", "tray": [{"id": "3", "tray_color": "1850DCFF"}]}]}}, 10)["telemetry"]["feeder"]
        self.assertEqual((feeder["slots"][1]["material"], feeder["slots"][3]["material"], feeder["slots"][3]["rgb"]),
                         ("PLA", "PETG", "#1850DC"))
        removed = self.report({"ams": {"tray_exist_bits": "2"}}, 20)["telemetry"]["feeder"]
        self.assertEqual((removed["slots"][3], removed["active"]), ({"present": False}, None))
        self.assertEqual(first["telemetry"]["feeder"]["slots"][3]["rgb"], "#FFFFFF")
        inserted = self.report({"ams": {"tray_exist_bits": "a", "tray_now": 255}}, 25)["telemetry"]["feeder"]
        self.assertEqual((inserted["slots"][3], inserted["active"]), ({"present": True}, 255))
        external = self.report({"ams": {"ams_exist_bits": "0", "tray_now": "254"},
                                "vt_tray": {"tray_type": "TPU", "tray_color": "FFF000FF"}}, 40)["telemetry"]["feeder"]
        self.assertEqual((external["connected"], external["active"], external["external"]["material"]), (False, 254, "TPU"))
        self.assertEqual(external["slots"], [{}] * 4)
        invalid = self.report({"ams": {"ams_exist_bits": "1", "tray_now": "999", "ams": [{"tray": [None, {"id": "9"}]}]}}, 60)
        self.assertIsNone(invalid["telemetry"]["feeder"]["active"])
