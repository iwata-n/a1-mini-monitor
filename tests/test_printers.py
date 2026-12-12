import io
import json
import tempfile
import threading
import unittest
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from a1_mini_monitor import capture, model_reference, monitor, tailnet_viewer
from a1_mini_monitor.discovery import candidate
from a1_mini_monitor.fleet import Fleet
from a1_mini_monitor.http_policy import MonitorServer
from a1_mini_monitor.preferences import Preferences, result_text
from a1_mini_monitor.print_events import PrintProgress, filament_info, source
from a1_mini_monitor.printer_telemetry import normalize_report
from a1_mini_monitor.printers import detect, select
from a1_mini_monitor.webui import Handler
from tests.test_model_reference import archive, SLICED


class ModelTests(unittest.TestCase):
    def test_discovery_and_serial_fallback(self):
        for name, code, prefix, camera in [
            ("P3C", "N11", "331", "rtsps"), ("A1 mini", "N1", "030", "jpeg"),
            ("P1S", "C12", "01P", "jpeg"), ("P2S", "N7", "22E", "rtsps"),
            ("A1", "N2S", "039", "jpeg"), ("X1C", "BL-P001", "00M", "rtsps"),
        ]:
            with self.subTest(name):
                packet = (f"NOTIFY * HTTP/1.1\r\nNT: urn:bambulab-com:device:3dprinter:1\r\n"
                          f"DevModel.bambu.com: {code}\r\nUSN: NEWEXAMPLE\r\n\r\n")
                self.assertEqual(candidate(packet.encode(), "192.0.2.1")["model"], name)
                printer = detect(prefix.lower() + "EXAMPLE")
                self.assertEqual((printer.name, printer.camera), (name, camera))
                self.assertEqual(select("NEWEXAMPLE", name), printer)

    def test_unknown_model_is_read_only_and_invalid_choices_are_rejected(self):
        self.assertTrue(select("NEWEXAMPLE").monitor_only)
        self.assertFalse(select("030DEMO").monitor_only)
        for value in ("A1 mini", "not-a-model", None, 0, {}):
            with self.assertRaises(ValueError):
                select("331EXAMPLE", value)

    def test_camera_selection_for_manual_and_auto(self):
        with patch("a1_mini_monitor.rtsps.frames", return_value=iter([b"preview"])) as frames:
            self.assertEqual(list(capture.camera_frames("host", "331DEMO", "test", None)), [b"preview"])
            list(capture.camera_frames("host", "OTHER", "test", None, printer_model="P3C"))
            self.assertEqual(frames.call_count, 2)

    def test_p3c_temperature_and_ams_deltas(self):
        model = select("331DEMO")
        tracker = PrintProgress(rack=True)
        raw = {"gcode_state": "RUNNING", "mc_percent": 61, "layer_num": 31,
               "device": {"extruder": {"info": [{"id": 0, "temp": (225 << 16) | 221, "snow": 0x2106}]},
                          "bed": {"info": {"temp": (60 << 16) | 59}}, "ctc": {"info": {"temp": 34}}},
               "ams": {"tray_exist_bits": f"{1 << 43:x}", "ams": [{"id": "33", "tray": [
                   {"id": "6", "tray_type": "PLA", "tray_color": "FF0000FF"}, {"id": "8", "tray_type": "ignore"}
               ]}]}}
        patch_data = normalize_report(raw, model)
        self.assertNotIn("tray_now", raw["ams"])
        self.assertEqual(source(patch_data), "スロット7")
        self.assertEqual(filament_info(patch_data)["material"], "PLA")
        job = tracker.update(patch_data, datetime.now())
        self.assertEqual((job["percent"], job["layer"]), (61, 31))
        data = job["telemetry"]
        self.assertEqual([data[k] for k in ("nozzle", "nozzle_target", "bed", "bed_target", "chamber")],
                         [221, 225, 59, 60, 34])
        feeder = data["feeder"]
        self.assertEqual((len(feeder["slots"]), feeder["active"]), (7, 6))
        self.assertEqual(feeder["slots"][6]["material"], "PLA")
        new = tracker.update({"ams": {"tray_exist_bits": "0"}}, datetime.now())["telemetry"]
        self.assertIsNone(new["feeder"]["active"])
        self.assertEqual(new["feeder"]["slots"][6], {"present": False})
        self.assertEqual(new["nozzle"], 221)

    def test_packed_invalid_fields_do_not_become_fabricated_readings(self):
        data = normalize_report({"device": {"ctc": 1, "bed_temp": 0xffffffff,
                                "extruder": {"info": ["bad", {"id": 0, "snow": 0x210a}]}}}, select("331TEST"))
        self.assertIsNone(data["bed_temper"])
        self.assertIsNone(data["ams"]["tray_now"])
        self.assertNotIn("chamber_temper", data)

    def test_p3c_never_publishes_automated_print_commands(self):
        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(output=Path(root), roi=monitor.DEFAULT_ROI, min_sharpness=75)
            for layer, anomaly in [(0, "stop"), (4, "pause"), (4, "stop")]:
                job = {"gcode_state": "RUNNING", "task_id": "1", "layer_num": layer}
                finding = {"event": "inspection", "verdict": "suspect", "reason": "demo", "photo": "demo.jpg"}
                with patch.object(monitor, "printer_report", return_value=job) as report, \
                        patch.object(monitor, "check", return_value=finding):
                    result = monitor.monitor_once("host", "331SAMPLE", "fake", None, args,
                                                  Preferences(anomaly=anomaly))
                    self.assertIn("監視専用", result["action_status"])
                    self.assertTrue(result_text(result).startswith("P3C · "))
                    self.assertIn("AMS 3P", result["progress"])
                    self.assertEqual(report.call_count, 1)
                    self.assertNotIn("action", report.call_args.kwargs)

    def test_large_bed_path_in_right_hand_corner_is_not_clipped(self):
        with tempfile.TemporaryDirectory() as root:
            sliced = SLICED.replace(b"X10", b"X200").replace(b"X50", b"X240").replace(b"X60", b"X250")
            model_reference.register(Path(root), archive({"Metadata/plate_1.gcode": sliced}),
                                     "demo", 1, bed_mm=256)
            report = dict(gcode_state="RUNNING", subtask_name="demo", gcode_file="Metadata/plate_1.gcode",
                          layer_num=2, total_layer_num=2)
            _, data = model_reference.lookup(Path(root), report)
            with Image.open(io.BytesIO(data)) as image:
                self.assertEqual(image.getpixel((344, 288)), (0, 120, 99))


class FleetTests(unittest.TestCase):
    first = dict(host="192.0.2.10", serial="030SAMPLE", code="demo-a")
    second = dict(host="192.0.2.11", serial="331SAMPLE", code="demo-b", printer_model="P3C")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = SimpleNamespace(output=self.root, service=False)
        self.resolve = self.enterContext(patch("a1_mini_monitor.session.resolve", return_value="demo"))
        self.fleet = self.new_fleet()

    def new_fleet(self):
        fleet = Fleet(self.args, Mock(return_value={"event": "idle"}), Mock(), Mock(), 600)
        self.addCleanup(fleet.close)
        return fleet

    def server(self, handler):
        srv = MonitorServer(("127.0.0.1", 0), handler)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv

    def test_save_stop_restart_two_sessions_and_do_not_reuse_secrets(self):
        self.fleet.start(1, self.first)
        self.assertEqual(self.fleet.start(None, self.second), 2)
        a, b = self.fleet.sessions.values()
        self.assertNotEqual(a.history.id, b.history.id)
        self.assertIsNot(a.live, b.live)
        self.assertTrue(a.prefs.ai_enabled)
        self.assertFalse(b.prefs.ai_enabled)
        self.assertEqual(b.prefs.notifications, ())
        self.assertFalse(b.android_camera.settings()["url"])
        self.assertEqual(a.settings_path, self.root / "printer.json")
        self.assertEqual(b.settings_path, self.root / "printers/2/printer.json")
        self.assertNotIn("demo-b", b.settings_path.read_text())
        b.update_builtin_camera(False)
        b.stop()
        self.assertFalse(a.stop_requested.is_set())
        self.assertIsNone(a.prefs.builtin_camera_enabled)
        self.fleet.close()
        restored = self.new_fleet()
        self.assertEqual([s["model"] for s in restored.summary()], ["A1 mini", "P3C"])
        self.assertTrue(restored.sessions[1].enabled)
        self.assertFalse(restored.sessions[2].enabled)
        self.assertFalse(restored.sessions[2].prefs.builtin_camera_enabled)

    def test_restore_secondary_without_an_explicit_model_and_keep_manual_model(self):
        self.fleet.start(1, self.first)
        self.fleet.start(None, dict(self.second, serial="FUTURE"))
        self.fleet.start(None, dict(self.second, serial="331AUTO", printer_model=""))
        self.fleet.close()
        restored = self.new_fleet()
        for slot in (2, 3):
            session = restored.sessions[slot]
            self.assertTrue(session.enabled)
            self.assertEqual(session.printer.name, "P3C")
            session.start({"host": session.host, "serial": session.serial, "code": ""}, automatic=True)
            self.assertEqual(session.snapshot()["camera_protocol"], "rtsps")
            self.assertFalse(session.prefs.ai_enabled)

    def test_bad_or_duplicate_addition_never_overwrites_primary(self):
        self.fleet.start(1, self.first)
        with self.assertRaises(RuntimeError):
            self.fleet.start(None, dict(self.first, serial="030sample", code="other"))
        with self.assertRaises(ValueError):
            self.fleet.start(None, dict(self.second, printer_model="A1 mini"))
        with self.assertRaises(ValueError):
            self.fleet.start(None, dict(self.second, preferences={"ai_enabled": True}))
        self.assertEqual(self.resolve.call_count, 1)
        self.assertEqual(len(self.fleet.sessions), 1)
        self.assertFalse((self.root / "printers/2/printer.json").exists())

    def test_corrupt_or_symlinked_secondaries_are_not_reused(self):
        second = self.root / "printers/2"
        second.mkdir(parents=True)
        (second / "printer.json").write_text("broken")
        (self.root / "printers/3").symlink_to(self.root, target_is_directory=True)
        fleet = self.new_fleet()
        self.assertEqual(fleet.failures, {2, 3})
        self.assertEqual(fleet.start(None, self.second), 4)
        self.assertFalse((self.root / "printer.json").exists())

    def test_only_owner_can_add_and_access_second_printer(self):
        app = self.server(Handler)
        app.session, app.fleet = self.fleet.sessions[1], self.fleet
        viewer = self.server(tailnet_viewer.Viewer)
        viewer.origin = f"http://127.0.0.1:{viewer.server_port}"
        viewer.allowed_hosts = {viewer.origin[7:]}
        viewer.owner = "owner@example.test"
        self.enterContext(patch.object(tailnet_viewer, "MONITOR_PORT", app.server_port))

        def request(path, data=None, *, owner=True):
            headers = {"Origin": viewer.origin, "Content-Type": "application/json"}
            if owner:
                headers["Tailscale-User-Login"] = viewer.owner
            conn = HTTPConnection(*viewer.server_address, timeout=3)
            try:
                conn.request("POST" if data is not None else "GET", path,
                             json.dumps(data) if data is not None else None, headers)
                res = conn.getresponse()
                return res.status, res.read()
            finally:
                conn.close()

        self.assertEqual(request("/start", self.first)[0], 200)
        self.assertEqual(request("/printers", self.second, owner=False)[0], 403)
        self.assertEqual(request("/printers", self.second)[0], 201)
        for path in ("/", "/settings", "/status", "/history", "/android-camera.jpg", "/camera/" + "a"*32):
            self.assertEqual(request("/p/2" + path, owner=False)[0], 403)
        self.assertEqual(request("/p/2/stop", {}, owner=False)[0], 403)
        self.assertNotIn("printers", json.loads(request("/status", owner=False)[1]))
        self.assertNotIn(b"331SAMPLE", request("/status")[1])
        self.assertEqual(json.loads(request("/p/2/status")[1])["printer_model"], "P3C")
        self.assertEqual(request("/p/2/settings")[0], 200)
        for path in ("/p/1/status", "/p/2//status", "/p/2/p/2/status", "/p/3/status", "/p/02/status"):
            self.assertEqual(request(path)[0], 404)
        self.assertEqual(request("/p/2/stop", {})[0], 200)
        self.assertTrue(self.fleet.sessions[1].enabled)
        self.assertFalse(self.fleet.sessions[2].enabled)
