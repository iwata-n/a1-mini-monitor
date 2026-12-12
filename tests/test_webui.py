import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1_mini_monitor.discovery import candidate
from a1_mini_monitor.print_events import PrintEvents
from a1_mini_monitor.telemetry_history import TelemetryHistory
from a1_mini_monitor.webui import Handler, MonitorSession
from PIL import Image, ImageDraw
from a1_mini_monitor import android_camera, monitor
from tests.test_monitor import as_jpeg


class DiscoveryTests(unittest.TestCase):
    def test_notify_and_unicast(self):
        for first, service in [("HTTP/1.1 200 OK", "ST"), ("NOTIFY * HTTP/1.1", "NT")]:
            packet = (f"{first}\r\n{service}: urn:bambulab-com:device:3dprinter:1\r\n"
                      "USN: 030EXAMPLE\r\nDevModel.bambu.com: N1\r\n"
                      "DevName.bambu.com: Desk\r\n\r\n").encode()
            result = candidate(packet, "198.51.100.1")
            self.assertEqual(result, {"serial":"030EXAMPLE", "model":"A1 mini",
                                      "host":"198.51.100.1", "name":"Desk"})

    def test_unrelated_or_departing_devices(self):
        for header in ["NT: upnp:rootdevice", "NT: urn:bambulab-com:device:3dprinter:1\r\nNTS: ssdp:byebye"]:
            self.assertIsNone(candidate(f"NOTIFY * HTTP/1.1\r\n{header}\r\nUSN: XX1".encode(),
                                        "198.51.100.1"))


class SettingsTests(unittest.TestCase):
    def test_inspection_endpoint_only_serves_the_check_and_photo_linked_to_the_event(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            stamp = int(time.time())
            name = "20261206-080002-000001.jpg"
            (directory / name).write_bytes(b"jpeg")
            log = directory / "checks.jsonl"
            record = {
                "event": "inspection", "verdict": "ok", "reason": "確認済み", "photo": name, "progress": "ジョブ名",
            }
            log.write_text(json.dumps(record) + "\n")
            history = TelemetryHistory()
            history.record_event(stamp, "inspection_ok", 8, 20, inspection=name)
            request = object.__new__(Handler)
            request.headers = {}
            request.server = SimpleNamespace(session=SimpleNamespace(lock=threading.Lock(), history=history,
                                                                     args=SimpleNamespace(output=directory)))
            request.reply = Mock()
            path = f"/inspection-events/{stamp}/inspection_ok/{name}"
            request.path = path
            request.inspection_event()
            request.reply.assert_called_once_with(200, {"verdict": "ok", "reason": "確認済み", "photo_url": path + "/photo"})
            request.reply.reset_mock()
            log.write_text(json.dumps({**record, "camera_views": ["builtin", "android"]}) + "\n")
            request.inspection_event()
            request.reply.assert_called_once_with(200, {"verdict": "ok", "reason": "確認済み", "photo_url": path + "/photo",
                                                        "camera_views": ["builtin", "android"]})
            android = name.replace(".jpg", "-android.jpg")
            (directory / android).write_bytes(b"external jpeg")
            record.update(camera_views=["builtin", "android"], android_photo=android)
            log.write_text(json.dumps(record) + "\n")
            request.reply.reset_mock()
            request.inspection_event()
            request.reply.assert_called_once_with(200, {
                "verdict": "ok", "reason": "確認済み", "camera_views": ["builtin", "android"],
                "photo_url": path + "/photo", "android_photo_url": path + "/android-photo",
            })
            request.reply.reset_mock()
            request.path = path + "/android-photo"
            request.inspection_event()
            request.reply.assert_called_once_with(200, b"external jpeg", "image/jpeg")
            (directory / android).unlink()
            request.reply.reset_mock()
            request.inspection_event()
            request.reply.assert_called_once_with(404, {})
            request.reply.reset_mock()
            request.path = path + "/photo"
            request.inspection_event()
            request.reply.assert_called_once_with(200, b"jpeg", "image/jpeg")
            for denied in (path.replace("inspection_ok", "anomaly"), path.replace(name, "20261206-080003-000001.jpg")):
                request.reply.reset_mock()
                request.path = denied
                request.inspection_event()
                request.reply.assert_called_once_with(404, {})
            request.reply.reset_mock()
            request.path = path + "/android-photo"
            request.headers["Sec-Fetch-Site"] = "cross-site"
            request.inspection_event()
            request.reply.assert_called_once_with(403, {})

    def setUp(self):
        self.items = {}
        store = Mock()
        store.set_password.side_effect = lambda service, account, value: self.items.update({(service, account): value})
        store.get_password.side_effect = lambda service, account: self.items.get((service, account))
        keychain = patch("a1_mini_monitor.lan_codes.Keyring", return_value=store)
        keychain.start()
        self.addCleanup(keychain.stop)

    def test_remembers_replaces_and_isolates_codes_across_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(output=Path(folder))
            def start(serial, code):
                captured = []
                ready = threading.Event()
                def run(host, serial, actual, *args, **kwargs):
                    captured.append(actual)
                    ready.set()
                    return {"event": "idle"}
                session = MonitorSession(args, run, Mock(), Mock(), 600)
                session.start(dict(host="192.0.2.1", serial=serial, code=code))
                self.assertTrue(ready.wait(2))
                session.stop()
                return captured[0]
            self.assertEqual(start("SERIAL1", "first"), "first")
            self.assertEqual(start("serial1", ""), "first")
            self.assertEqual(start("SERIAL1", "second"), "second")
            self.assertEqual(start("SERIAL1", ""), "second")
            with self.assertRaisesRegex(ValueError, "未保存"):
                start("SERIAL2", "")
            self.assertNotIn("second", (args.output / "printer.json").read_text())

    def test_save_reload_and_stop_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(output=Path(folder))
            entered, release = threading.Event(), threading.Event()
            def run(*args, **kwargs):
                entered.set()
                release.wait(4)
                return {"event":"idle","printer_state":"IDLE"}
            session = MonitorSession(args, run, Mock(), Mock(), 600)
            fields = dict(host="198.51.100.1", serial="030EXAMPLE", code="demo-code")
            session.start(fields)
            self.assertTrue(entered.wait(2))
            preview = session.snapshot()["preview"]
            self.assertEqual(preview["state"], "waiting")
            with self.assertRaises(RuntimeError):
                session.start(fields)
            session.stop()
            self.assertEqual(session.snapshot()["phase"], "stopping")
            release.set()
            deadline = time.monotonic() + 2
            while session.snapshot()["phase"] != "stopped" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(session.snapshot()["last"]["event"], "idle")
            self.assertNotIn("demo-code", json.dumps(session.snapshot()))
            saved = json.loads(session.settings_path.read_text())
            self.assertEqual((saved["host"], saved["serial"]), (fields["host"], fields["serial"]))
            self.assertNotIn("code", saved)
            restored = MonitorSession(args, run, Mock(), Mock(), 600).snapshot()
            self.assertEqual(restored["serial"], fields["serial"])
            self.assertEqual(restored["phase"], "stopped")

    def test_api_key_saved_only_in_keychain_and_reused_after_restart(self):
        secret = "sk-fixture00"
        with tempfile.TemporaryDirectory() as folder, patch("a1_mini_monitor.openai_inspection.Keyring") as keyring:
            store = keyring.return_value
            store.get_password.side_effect = lambda *key: self.items.get(key)
            store.set_password.side_effect = lambda service, account, key: self.items.update({(service, account): key})
            args = SimpleNamespace(output=Path(folder))
            login = Mock()
            ran = threading.Event()
            check = Mock(side_effect=lambda *a, **kw: ran.set() or {"event": "idle"})
            session = MonitorSession(args, check, Mock(), login, 600)
            fields = dict(host="192.0.2.1", serial="DEMO", code="test",
                          preferences={"ai_provider": "openai", "api_model": "other-model"})
            with self.assertRaisesRegex(ValueError, "APIキー"):
                session.start(fields)
            session.start({**fields, "api_key": secret})
            self.assertTrue(ran.wait(2))
            self.assertNotIn(secret, json.dumps(session.snapshot()))
            self.assertNotIn(secret, session.settings_path.read_text())
            session.stop(remember=False)
            restored = MonitorSession(args, check, Mock(), login, 600)
            self.assertEqual(restored.prefs.api_model, "other-model")
            ran.clear()
            restored.start(dict(host=restored.host, serial=restored.serial, code=""), automatic=True)
            self.assertTrue(ran.wait(2))
            restored.stop()
            login.assert_not_called()
            store.set_password.assert_called_once()


    def test_service_restores_legacy_config_and_respects_explicit_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(output=Path(folder), service=True)
            path = args.output / "printer.json"
            path.write_text(json.dumps({"host": "192.0.2.1", "serial": "DEMO"}))
            self.items[("A1 mini 造形監視", "DEMO")] = "test"
            checked = threading.Event()
            def run(*args, **kwargs):
                checked.set()
                return {"event": "idle", "printer_state": "FINISH"}
            login = Mock()
            session = MonitorSession(args, run, Mock(), login, 600)
            self.assertIsNone(session.prefs.builtin_camera_enabled)
            shutdown = threading.Event()
            worker = threading.Thread(target=session.maintain, args=(shutdown,))
            worker.start()
            try:
                self.assertTrue(checked.wait(2))
                session.stop()
            finally:
                shutdown.set()
                worker.join(2)
            self.assertFalse(json.loads(path.read_text())["enabled"])
            login.assert_not_called()
            restored = MonitorSession(args, run, Mock(), login, 600)
            self.assertFalse(restored.enabled)
            restored.start(dict(host="192.0.2.1", serial="DEMO", code=""), automatic=True)
            self.assertEqual(restored.snapshot()["phase"], "stopped")

    def test_independent_settings_are_reused_by_connection_only_start(self):
        args = SimpleNamespace(output=Path(self.enterContext(tempfile.TemporaryDirectory())))
        resolve_api_key = self.enterContext(patch("a1_mini_monitor.session.api_key"))
        resolve_webhook = self.enterContext(patch("a1_mini_monitor.session.slack_url"))
        ran = threading.Event()
        check = Mock(side_effect=lambda *args, **kwargs: ran.set() or {"event": "idle"})
        session = MonitorSession(args, check, Mock(), Mock(), 600)
        session.update_ai_settings({"ai_provider": "openai", "api_model": "example-model",
                                    "api_key": "sk-fixture00", "minutes": 15})
        session.update_slack_delivery({"slack_transport": "webhook", "cool_bed_c": 38,
                                       "webhook": "test-webhook", "serial": "DEMO"})
        resolve_api_key.assert_called_once_with("sk-fixture00")
        resolve_webhook.assert_called_once_with("DEMO", "test-webhook")
        self.assertFalse(session.enabled)
        with self.assertRaisesRegex(ValueError, "プリンター設定"):
            session.update_notifications(["cool"])
        for secret in ("sk-fixture00", "test-webhook"):
            self.assertNotIn(secret, session.settings_path.read_text())
            self.assertNotIn(secret, json.dumps(session.snapshot()))

        restored = MonitorSession(args, check, Mock(), Mock(), 600)
        fields = dict(host="192.0.2.1", serial="DEMO", code="test")
        restored.start(fields)
        self.addCleanup(restored.stop, remember=False)
        self.assertTrue(ran.wait(2))
        self.assertEqual(restored.prefs, session.prefs)
        resolve_api_key.assert_called_with("")
        restored.update_notifications(["cool"])
        resolve_webhook.assert_called_with("DEMO", "")
        for update in (restored.update_ai_settings, restored.update_slack_delivery):
            with self.assertRaisesRegex(RuntimeError, "監視を停止"):
                update({})
        self.assertEqual(restored.prefs.notifications, ("cool",))
        self.assertEqual(restored.prefs.api_model, "example-model")
        self.assertEqual(restored.prefs.cool_bed_c, 38)

    def test_connection_only_start_skips_openai_key_when_ai_is_disabled(self):
        args = SimpleNamespace(output=Path(self.enterContext(tempfile.TemporaryDirectory())))
        (args.output / "printer.json").write_text(json.dumps({
            "host": "192.0.2.1", "serial": "DEMO", "enabled": False,
            "preferences": {"ai_provider": "openai", "ai_enabled": False},
        }))
        resolve_api_key = self.enterContext(patch("a1_mini_monitor.session.api_key"))
        check, login = Mock(), Mock()
        session = MonitorSession(args, check, Mock(), login, 600)
        session.start(dict(host="192.0.2.1", serial="DEMO", code="test"))
        self.addCleanup(session.stop, remember=False)
        deadline = time.monotonic() + 2
        while session.snapshot()["phase"] == "checking" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(session.snapshot()["phase"], "waiting")
        self.assertFalse(session.prefs.ai_enabled)
        resolve_api_key.assert_not_called()
        check.assert_not_called()
        login.assert_not_called()

    def test_notifications_migrate_and_save_without_changing_monitor_state(self):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(output=Path(folder))
            path = args.output / "printer.json"
            saved = {"host":"192.0.2.1","serial":"DEMO","enabled":True,
                     "preferences":{"slack_transport":"bot","slack_normal":True,"slack_events":True}}
            path.write_text(json.dumps(saved))
            session = MonitorSession(args, Mock(), Mock(), Mock(), 600)
            self.assertEqual(set(session.prefs.notifications),
                             {"ok","unclear","slot_first","slot_change","finish","cool"})
            session.phase = "waiting"
            for selected in (["suspect","finish"], []):
                session.update_notifications(selected)
                self.assertEqual(session.phase, "waiting")
                self.assertTrue(session.enabled)
                restored = MonitorSession(args, Mock(), Mock(), Mock(), 600)
                self.assertEqual(list(restored.prefs.notifications), selected)
            with self.assertRaises(ValueError):
                session.update_notifications(["unknown"])
            self.assertEqual(session.prefs.notifications, ())

    def test_http_toggle_keeps_monitoring_and_discards_inflight_verdict(self):
        for field, endpoint in (("ai_enabled", "/ai-detection"), ("builtin_camera_enabled", "/builtin-camera")):
            with self.subTest(field=field):
                self.check_http_toggle(field, endpoint)

    def check_http_toggle(self, field, endpoint):
        camera_toggle = field == "builtin_camera_enabled"
        image = Image.new("L", (400, 300), 180)
        pen = ImageDraw.Draw(image)
        for x in range(85, 320, 8):
            pen.line((x, 90, x, 235), fill=45, width=3)
        frame = as_jpeg(image)
        external = {key: as_jpeg(Image.new("RGB", (160, 90), color))
                    for key, color in (("1", "blue"), ("2", "green"))}
        entered, release, advance, advanced, watch_ready = [threading.Event() for _ in range(5)]
        resumed = threading.Event()
        job = {"gcode_state": "RUNNING", "task_id": "1", "layer_num": 2,
               "ams": {"tray_now": "0"}}

        def watch(host, serial, code, tls, output, prefs, webhook, stop, status, live,
                  set_progress, notification_settings, link, history):
            events = PrintEvents(output, serial, prefs, webhook, Mock(), stop.is_set, status)
            live.set_printer_state("RUNNING")
            set_progress({"state": "RUNNING", "layer": 2})
            events.observe(job)
            watch_ready.set()
            if advance.wait(3):
                job.update(task_id="2", layer_num=4)
                events.prefs, events.webhook = notification_settings()
                events.observe(job)
                set_progress({"state": "RUNNING", "layer": 4})
                advanced.set()
            stop.wait(5)

        def camera(*args, cancelled, **kwargs):
            while not cancelled():
                yield frame
                time.sleep(0.01)

        inference_jobs = []
        def infer(*args, cancelled, **kwargs):
            self.assertEqual(kwargs["android_jpeg"], external[job["task_id"]])
            inference_jobs.append(job["task_id"])
            if len(inference_jobs) == 1:
                entered.set()
                release.wait(4)
                self.assertTrue(cancelled())
                return {"verdict": "suspect", "reason": "破棄する結果"}
            return {"verdict": "ok", "reason": "現在のジョブ"}

        def read(*args, **kwargs):
            self.assertNotIn("action", kwargs)
            return job.copy()

        def notify(*args, **kwargs):
            resumed.set()
            return "link"

        with tempfile.TemporaryDirectory() as folder, \
                patch("a1_mini_monitor.monitor.printer_report", side_effect=read), \
                patch("a1_mini_monitor.monitor.openai_inspection.inspect", side_effect=infer), \
                patch.object(android_camera, "fetch_frame", side_effect=lambda *a, **kw: external[job["task_id"]]) as fetch, \
                patch.object(android_camera, "FRAME_INTERVAL", 0.01), \
                patch("a1_mini_monitor.session.api_key"), \
                patch("a1_mini_monitor.monitor.deliver_bot", side_effect=notify) as ai_notify, \
                patch("a1_mini_monitor.print_events.deliver_bot", return_value="link") as event_notify, \
                ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            args = SimpleNamespace(output=Path(folder), roi=monitor.DEFAULT_ROI, min_sharpness=75)
            server.session = session = MonitorSession(args, monitor.monitor_once, Mock(), Mock(), 600,
                                                      watch=Mock(side_effect=watch), camera=camera, burst_size=1)
            session.android_camera.configure("http://192.168.0.20:8080/snapshot")
            android_worker = threading.Thread(target=session.android_camera.run)
            android_worker.start()
            server_worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            server_worker.start()

            def request(path, body=None):
                port = server.server_port
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    conn.request("GET" if body is None else "POST", path,
                                 None if body is None else json.dumps(body),
                                 {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            def toggle(enabled):
                return request(endpoint, {field: enabled})

            try:
                fields = dict(host="192.0.2.1", serial="DEMO", code="test",
                              preferences={"ai_provider": "openai", "anomaly": "stop",
                                           "notifications": ["ok", "suspect", "slot_first"]})
                self.assertEqual(request("/start", fields)[0], 200)
                self.assertTrue(watch_ready.wait(2))
                self.assertTrue(entered.wait(2))
                _, before = request("/status")
                self.assertEqual(fetch.call_count, 1)
                self.assertTrue(before["preferences"]["ai_enabled"])
                self.assertIsNone(before["preferences"]["builtin_camera_enabled"])
                self.assertEqual(toggle("false")[0], 400)
                with patch("a1_mini_monitor.private_files.os.replace", side_effect=OSError("save failed")):
                    self.assertEqual(toggle(False)[0], 500)
                self.assertTrue(request("/status")[1]["preferences"]["ai_enabled"])
                self.assertTrue(json.loads(session.settings_path.read_text())["preferences"]["ai_enabled"])

                status, off = toggle(False)
                self.assertEqual(status, 200)
                self.assertFalse(off["preferences"][field])
                self.assertEqual(off["preferences"]["ai_enabled"], camera_toggle)
                self.assertEqual(off["phase"], "waiting")
                self.assertIsNone(off["next_check"])
                self.assertFalse(off["recheck_pending"])
                restored = MonitorSession(args, Mock(), Mock(), Mock(), 600)
                self.assertIs(getattr(restored.prefs, field), False)
                self.assertEqual(restored.prefs.ai_enabled, camera_toggle)
                advance.set()
                self.assertTrue(advanced.wait(2))
                _, off = request("/status")
                if camera_toggle:
                    self.assertEqual(off["preview"], {"state": "off"})
                else:
                    self.assertEqual(off["preview"]["url"], before["preview"]["url"])
                self.assertEqual(off["print_progress"]["layer"], 4)
                self.assertEqual(event_notify.call_count, 2)
                self.assertEqual(inference_jobs, ["1"])
                self.assertEqual(fetch.call_count, 1)
                ai_notify.assert_not_called()

                self.assertTrue(toggle(True)[1]["preferences"][field])
                release.set()
                self.assertTrue(resumed.wait(2))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    _, on = request("/status")
                    if on["last"]:
                        break
                    time.sleep(0.01)
                self.assertTrue(on["preferences"]["ai_enabled"])
                self.assertEqual(on["last"]["reason"], "現在のジョブ")
                self.assertEqual(on["last"]["camera_views"], ["builtin", "android"])
                if camera_toggle:
                    self.assertNotEqual(on["preview"]["url"], before["preview"]["url"])
                else:
                    self.assertEqual(on["preview"]["url"], before["preview"]["url"])
                self.assertEqual(inference_jobs, ["1", "2"])
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(ai_notify.call_count, 1)
                self.assertEqual(session.watch.call_count, 1)
                self.assertEqual(len(list(args.output.rglob("*.jpg"))), 2)
                self.assertEqual(len((args.output / "checks.jsonl").read_text().splitlines()), 1)
                self.assertEqual([event["kind"] for event in on["print_history"]], ["inspection_ok"])
                self.assertEqual(on["print_history"][0]["camera_views"], ["builtin", "android"])
                self.assertEqual(toggle(False)[0], 200)
                session.wake_check.set()
                time.sleep(0.1)
                self.assertEqual(inference_jobs, ["1", "2"])
                self.assertIsNone(request("/status")[1]["next_check"])
            finally:
                release.set()
                advance.set()
                session.stop(remember=False)
                session.android_camera.close()
                android_worker.join(2)
                server.shutdown()
                server_worker.join(2)
                deadline = time.monotonic() + 2
                while session.phase != "stopped" and time.monotonic() < deadline:
                    time.sleep(0.01)

    def test_idle_start_keeps_preview_waiting(self):
        with tempfile.TemporaryDirectory() as folder:
            done = threading.Event()
            run = Mock(side_effect=lambda *args, **kwargs: done.set() or {"event": "idle"})
            session = MonitorSession(SimpleNamespace(output=Path(folder)), run, Mock(), Mock(), 600)
            session.start(dict(host="192.0.2.1", serial="030EXAMPLE", code="test"))
            self.assertTrue(done.wait(2))
            session.stop()
            self.assertEqual(session.snapshot()["preview"], {"state": "waiting"})
            self.assertIsNone(session.live.photo)

    def test_status_after_restart_exposes_saved_trace_before_any_live_report(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "printer.json").write_text(json.dumps({"host": "192.0.2.1", "serial": "A1EXAMPLE", "enabled": False}))
            stamp = int(time.time()) - 1800
            history = TelemetryHistory(directory, "A1EXAMPLE")
            history.record(1, stamp, {"bed": 55, "fan_percent": 0})
            history.record_event(stamp, "pause", 4, 20)
            history.flush(force=True)
            session = MonitorSession(SimpleNamespace(output=directory), Mock(), Mock(), Mock(), 300)
            for _ in range(2):
                status = session.snapshot()
                self.assertEqual(status["phase"], "stopped")
                self.assertEqual(status["print_history"], [{"time": stamp, "kind": "pause", "layer": 4, "total": 20}])
                data = status["print_progress"]["telemetry"]
                self.assertTrue(data["historical"])
                self.assertNotIn("fan_percent", data)
                self.assertEqual(data["history"]["fan_percent"], [(stamp, 0)])
                self.assertEqual(data["updated_at"], stamp)
                self.assertGreater(data["history_end"], stamp)
