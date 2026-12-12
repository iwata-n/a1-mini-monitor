import base64
import io
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from PIL import Image, ImageDraw, ImageFilter

from a1_mini_monitor import android_camera, codex_inspection, monitor
from a1_mini_monitor.printer_link import PrinterLink
from a1_mini_monitor.telemetry_history import TelemetryHistory


def as_jpeg(image):
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.output = Path(workspace.name)
        image = Image.new("L", (400, 300), 180)
        pen = ImageDraw.Draw(image)
        for x in range(85, 320, 8):
            pen.line((x, 90, x, 235), fill=45, width=3)
        self.clear = as_jpeg(image)
        self.blurred = as_jpeg(image.filter(ImageFilter.GaussianBlur(6)))
        self.dark = as_jpeg(Image.new("L", image.size, 3))
        self.ai = Mock(return_value={"verdict": "suspect", "reason": "糸の塊が見える"})

    def check(self, frames, state="RUNNING"):
        return monitor.check(state, frames, self.ai, self.output, monitor.DEFAULT_ROI, 75)

    @contextmanager
    def external_camera(self, side_effect):
        android = android_camera.AndroidCamera(self.output, interface="camera-test")
        android.configure("http://192.168.0.20:8080/snapshot")
        worker = threading.Thread(target=android.run)
        with patch.object(android_camera, "fetch_frame", side_effect=side_effect) as fetch:
            worker.start()
            try:
                yield android, fetch
            finally:
                android.close()
                worker.join(2)
                self.assertFalse(worker.is_alive())

    def test_two_camera_inspection_sends_both_photos_to_responses(self):
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        prefs = monitor.Preferences(ai_provider="openai", api_model="test-model", notifications=("ok",))
        report = {"gcode_state": "RUNNING", "task_id": "1", "layer_num": 2}
        for deposited, verdict in ((False, "waiting"), (True, "ok")):
            with (self.subTest(deposited=deposited), self.external_camera(lambda *a, **kw: self.dark) as (android, fetch),
                  patch.object(monitor, "printer_report", return_value=report),
                  patch.object(monitor.openai_inspection, "api_key", return_value="fake-key"),
                  patch.object(monitor.openai_inspection.http.client, "HTTPSConnection") as https,
                  patch.object(monitor, "deliver_bot", return_value="test-link") as notify):
                response = https.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = json.dumps({"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text",
                     "text": json.dumps({"verdict": verdict, "reason": "判定"})}]}]}).encode()
                guard = monitor.PrintStart()
                guard.deposited = deposited
                result = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, prefs, start_guard=guard,
                                              frames=lambda: [self.clear], android=android)
                fetch.assert_called_once_with(("192.168.0.20", 8080), interface="camera-test")
                request = https.return_value.request
                request.assert_called_once()
                body = json.loads(request.call_args.args[2])
                prompt, *images = body["input"][0]["content"]
                self.assertIn("1枚目はプリンターの内蔵カメラ、2枚目はAndroid", prompt["text"])
                self.assertEqual(images, [
                    {"type": "input_image", "image_url": "data:image/jpeg;base64," +
                     base64.b64encode(frame).decode("ascii")}
                    for frame in (self.clear, self.dark)])
                self.assertEqual(result["camera_views"], ["builtin", "android"])
                self.assertEqual(result["event"], "inspection" if deposited else "startup_wait")
                self.assertEqual(notify.call_count, int(deposited))
                if deposited:
                    self.assertEqual(notify.call_args.args[1].read_bytes(), self.clear)
                    self.assertEqual((self.output / result["android_photo"]).read_bytes(), self.dark)
                    self.assertEqual((self.output / result["photo"]).read_bytes(), self.clear)
                else:
                    self.assertNotIn("android_photo", result)
                self.assertEqual(json.loads((self.output / "checks.jsonl").read_text().splitlines()[-1]), result)
                self.assertEqual(len(list(self.output.glob("*.jpg"))), 1 + 2 * int(deposited))

    def test_inspection_ignores_failed_expired_and_previous_job_frames(self):
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        report = {"gcode_state": "RUNNING", "task_id": "1", "layer_num": 2}
        for failure in ("disconnected", "invalid", "late", "stale", "next_job"):
            with self.subTest(failure=failure):
                release = threading.Event()

                def fetch(*_args, **_kwargs):
                    if failure == "disconnected":
                        raise ConnectionError()
                    if failure == "invalid":
                        raise ValueError("Invalid camera response")
                    if failure == "late":
                        release.wait(2)
                    return self.dark

                def frames():
                    return [(self.clear, time.monotonic() - 10)] if failure == "stale" else [self.clear]

                new_report = {**report, "task_id": "2"} if failure == "next_job" else report
                with (patch.object(android_camera, "FETCH_TIMEOUT", 0.4),
                      self.external_camera(fetch) as (android, get_frame),
                      patch.object(monitor, "printer_report", side_effect=[report, new_report]),
                      patch.object(monitor, "inspect_photo", return_value={"verdict": "ok", "reason": "判定"}) as ai):
                    try:
                        result = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, frames=frames, android=android)
                    finally:
                        release.set()
                    if failure == "next_job":
                        self.assertEqual(result["event"], "job_changed")
                        ai.assert_not_called()
                    else:
                        self.assertEqual(result["event"], "inspection")
                        self.assertEqual(result["camera_views"], ["builtin"])
                        self.assertNotIn("android_photo", result)
                        self.assertNotIn("android_jpeg", ai.call_args.kwargs)
                    self.assertEqual(get_frame.call_count, int(failure != "stale"))

    def test_codex_receives_ordered_images_and_reference_in_one_invocation(self):
        photo = self.output / "builtin.jpg"
        photo.write_bytes(self.clear)
        with patch.object(codex_inspection.subprocess, "Popen") as popen:
            def launched(command, *, cwd, **kwargs):
                images = [Path(command[i + 1]) for i, token in enumerate(command) if token == "--image"]
                self.assertEqual([image.read_bytes() for image in images], [self.clear, self.dark, b"diagram"])
                self.assertEqual(command[command.index("--") + 1], "inspect")
                Path(command[command.index("-o") + 1]).write_text('{"verdict":"ok","reason":"test"}')
                return nullcontext(Mock(returncode=0, communicate=Mock(return_value=(None, ""))))

            popen.side_effect = launched
            result = monitor.inspect_photo(photo, prompt="inspect", android_jpeg=self.dark, reference=b"diagram")
        self.assertEqual(result["verdict"], "ok")
        popen.assert_called_once()
        self.assertFalse(Path(popen.call_args.kwargs["cwd"]).exists())

    def test_plate_check_and_paused_recheck_use_android(self):
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        for state, layer, prompt, event in (("PREPARE", 0, monitor.BED_PROMPT, "startup_wait"),
                                           ("PAUSE", 3, monitor.RECHECK_PROMPT, "inspection")):
            report = {"gcode_state": state, "task_id": "1", "layer_num": layer}
            guard, link = monitor.PrintStart(), Mock()
            link.pause_state.return_value = "paused"
            if state == "PAUSE":
                guard.recheck = monitor.PauseRecheck(1, monitor.job_key(report), None, time.monotonic())
            with (self.subTest(state=state), self.external_camera(lambda *a, **kw: self.dark) as (android, fetch),
                  patch.object(monitor, "printer_report", return_value=report),
                  patch.object(monitor, "inspect_photo", return_value={"verdict": "ok" if state == "PREPARE" else "unclear",
                                                                      "reason": "判定"}) as ai):
                result = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, start_guard=guard, printer_link=link,
                                              frames=lambda: [self.clear], paused_frames=lambda: [self.clear],
                                              android=android)
                self.assertEqual(result["event"], event)
                self.assertEqual(result["camera_views"], ["builtin", "android"])
                self.assertIn(prompt, ai.call_args.args[2])
                self.assertEqual(ai.call_args.kwargs["android_jpeg"], self.dark)
                fetch.assert_called_once()

    def test_auto_pause_and_ten_minute_rechecks_resume_only_after_clear_fresh_photo(self):
        link = PrinterLink()
        printer = Mock()
        link.subscribed(printer)
        commands = []
        state = {"command": "push_status", "gcode_state": "RUNNING", "task_id": "123",
                 "layer_num": 8, "total_layer_num": 20, "print_error": 0}

        def publish(_topic, payload, **kwargs):
            packet = json.loads(payload)
            if "pushing" in packet:
                link.receive(printer, state.copy())
            else:
                action = packet["print"]
                commands.append(action["command"])
                state["gcode_state"] = {"pause": "PAUSE", "resume": "RUNNING"}[action["command"]]
                link.receive(printer, state.copy())
                link.receive(printer, {**action, "result": "success"})
            return SimpleNamespace(rc=0)

        printer.publish.side_effect = publish
        clock = 100
        guard = monitor.PrintStart()
        prefs = monitor.Preferences(anomaly="pause")
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        history = TelemetryHistory()
        paused_frames = Mock(side_effect=[[self.dark], [self.clear], [self.clear]])
        with patch.object(monitor.time, "monotonic", side_effect=lambda: clock), patch.object(
                monitor, "inspect_photo", side_effect=[{"verdict": verdict, "reason": "判定"}
                                                       for verdict in ("suspect", "unclear", "ok")]) as analyze:
            def run():
                return monitor.monitor_once("host", "030EXAMPLE", "code", None, args, prefs, frames=lambda: [self.clear],
                                            start_guard=guard, printer_link=link, paused_frames=paused_frames, history=history)

            self.assertEqual(run()["verdict"], "suspect")
            self.assertEqual(guard.recheck.due, 700)
            clock = 699
            self.assertEqual(run()["event"], "recheck_wait")
            paused_frames.assert_not_called()
            clock = 700
            self.assertEqual(run()["event"], "quality_skip")
            self.assertEqual(analyze.call_count, 1)
            clock = 1300
            self.assertEqual(run()["verdict"], "unclear")
            self.assertEqual(commands, ["pause"])
            clock = 1900
            self.assertIn("自動再開の指示", run()["action_status"])
            self.assertIsNone(guard.recheck)
        self.assertEqual(commands, ["pause", "resume"])
        self.assertEqual([e["kind"] for e in history.events(int(monitor.time.time()))],
                         ["auto_resume", "recheck_ok", "recheck_unclear", "recheck_pending", "anomaly"])

    def test_completion_photo_accepts_dark_frame_and_closes_reader(self):
        closed = []
        def frames():
            try:
                yield b"bad image"
                yield self.dark
                self.fail("An extra frame was requested")
            finally:
                closed.append(True)
        self.assertEqual(monitor.first_valid_photo(frames()), self.dark)
        self.assertEqual(closed, [True])

    def test_selects_only_sharp_frame(self):
        result = self.check(lambda: [self.blurred, self.clear, self.dark])
        self.assertEqual(result["verdict"], "suspect")
        self.assertEqual((self.output / result["photo"]).read_bytes(), self.clear)
        self.ai.assert_called_once()

    def test_skips_bad_frames_without_using_codex(self):
        result = self.check(lambda: [b"bad", self.dark, self.blurred])
        self.assertEqual(result["event"], "quality_skip")
        self.assertEqual(result["frames"], 2)
        self.ai.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_requires_live_print_before_opening_camera(self):
        camera = Mock(side_effect=AssertionError)
        for state in ("IDLE", "PAUSE", "FINISH", "UNKNOWN"):
            self.assertEqual(self.check(camera, state)["event"], "idle")
        camera.assert_not_called()
        self.ai.assert_not_called()

    def test_rechecks_print_and_job_after_photograph(self):
        first = {"gcode_state": "RUNNING", "task_id": "15"}
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        for state, task, event in (("PAUSE", "15", "idle"), ("FINISH", "15", "idle"),
                                   ("RUNNING", "16", "job_changed"), ("RUNNING", "15", "inspection")):
            with self.subTest(state=state, task=task), patch.object(monitor, "printer_report",
                    side_effect=[first, {"gcode_state": state, "task_id": task}]), patch.object(
                    monitor, "camera_frames", return_value=[self.clear]), patch.object(
                    monitor, "inspect_photo", return_value={"verdict": "ok", "reason": "OK"}) as ai:
                self.assertEqual(monitor.monitor_once("host", "030EXAMPLE", "code", None, args)["event"], event)
                self.assertEqual(ai.call_count, int(event == "inspection"))

    def test_preview_uses_first_decodable_printing_frame_only(self):
        preview = Mock()
        camera = Mock(return_value=[b"corrupt", self.dark, self.blurred])
        for state in ("IDLE", "FINISH", "PAUSE", "PREPARE", "FAILED", "UNKNOWN"):
            monitor.check(state, camera, self.ai, self.output, monitor.DEFAULT_ROI, 75, preview=preview)
        camera.assert_not_called()
        preview.assert_not_called()
        monitor.check("RUNNING", camera, self.ai, self.output, monitor.DEFAULT_ROI, 75, preview=preview)
        camera.assert_called_once()
        preview.assert_called_once_with(self.dark)
        self.ai.assert_not_called()

    def test_ai_failure_preserves_evidence(self):
        self.ai.side_effect = RuntimeError("利用上限")
        result = self.check(lambda: [self.clear])
        self.assertEqual(result["event"], "analysis_error")
        self.assertEqual((self.output / result["photo"]).read_bytes(), self.clear)

    def test_openai_provider_only_analyzes_sharp_running_frames(self):
        prefs = monitor.Preferences(ai_provider="openai", api_model="vision-test", anomaly="stop")
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        with patch.object(monitor, "printer_report") as report, patch.object(monitor, "inspect_photo") as codex, \
             patch.object(monitor.openai_inspection, "inspect") as api:
            for state, frame, event in (("IDLE", self.clear, "idle"), ("RUNNING", self.dark, "quality_skip"),
                                        ("RUNNING", self.clear, "inspection"), ("RUNNING", self.clear, "analysis_error")):
                report.return_value = {"gcode_state": state, "task_id": "123"}
                api.return_value = {"verdict": "ok" if event == "inspection" else "suspect", "reason": "確認" if event == "inspection" else ""}
                result = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, prefs, frames=lambda: [frame])
                self.assertEqual(result["event"], event)
                if event in ("inspection", "analysis_error"):
                    api.assert_called_once_with(self.output / result["photo"], "vision-test", monitor.FIRST_LAYER_PROMPT,
                                                first_layer=True, cancelled=ANY)
                else:
                    api.assert_not_called()
                api.reset_mock()
            self.assertTrue(all("action" not in call.kwargs for call in report.call_args_list))
            codex.assert_not_called()

    def test_reference_only_sent_after_sharp_capture_on_stable_print_layer(self):
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        running = {"gcode_state": "RUNNING", "layer_num": 2, "total_layer_num": 10}
        for provider in ("openai", "codex"):
            prefs = monitor.Preferences(ai_provider=provider)
            for layer, fresh, expected in ((2, 2, True), (2, 3, False), (0, 0, False)):
                with self.subTest(provider=provider, layer=layer, fresh=fresh):
                    call = "openai_inspection.inspect" if provider == "openai" else "inspect_photo"
                    with patch("a1_mini_monitor.monitor." + call, return_value={"verdict":"ok","reason":"確認"}) as ai, \
                         patch.object(monitor.model_reference, "lookup", return_value=("予定高さ", b"PNG", "3MF参照")) as lookup:
                        result = monitor.inspect_report(dict(running, layer_num=layer), monitor.PrintStart(),
                            lambda: dict(running, layer_num=fresh), lambda: [self.clear], prefs, args, lambda: False, None)
                        self.assertEqual(lookup.called, expected)
                        self.assertEqual("model_reference" in result, expected)
                        self.assertEqual(ai.call_args.kwargs.get("reference"), b"PNG" if expected else None)

    def test_partial_network_reads_and_end_of_stream(self):
        wire = io.BytesIO(struct.pack("<4I", len(self.clear), 0, 1, 0) + self.clear)
        stream = Mock()
        stream.recv.side_effect = lambda size: wire.read(min(size, 37))
        tls = Mock()
        tls.wrap_socket.return_value = nullcontext(stream)
        with patch.object(socket, "create_connection", return_value=nullcontext(Mock())):
            frames = list(monitor.camera_frames("192.0.2.1", "SERIAL", "12345678", tls))
        self.assertEqual(frames, [self.clear])
        stream.sendall.assert_called_once_with(struct.pack("<4I32s32s", 64, 0x3000, 0, 0,
                                                            b"bblp", b"12345678"))

    def test_invalid_frames_are_not_a_healthy_verdict(self):
        with self.assertRaisesRegex(ValueError, "JPEG"):
            self.check(lambda: [b"corrupt"])
        self.ai.assert_not_called()

    def test_plate_check_then_first_deposition_then_regular_notifications(self):
        prefs = monitor.Preferences(notifications=("ok", "unclear", "suspect"))
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        guard = monitor.PrintStart()
        with patch.object(monitor, "printer_report") as mqtt, patch.object(monitor, "inspect_photo") as ai, \
             patch.object(monitor, "deliver_bot", return_value="link") as slack:
            for layer, verdict, prompt, posted in [
                    (0, "unclear", monitor.BED_PROMPT, False), (0, "ok", monitor.BED_PROMPT, False),
                    (0, None, None, False), (1, "waiting", monitor.FIRST_LAYER_PROMPT, False),
                    (1, "ok", monitor.FIRST_LAYER_PROMPT, True), (2, "unclear", monitor.PROMPT, True)]:
                mqtt.return_value = {"gcode_state":"RUNNING", "task_id":"job1", "layer_num":layer}
                ai.return_value = {"verdict":verdict, "reason":"test"}
                r = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, prefs,
                                         frames=lambda: [self.clear], start_guard=guard)
                self.assertEqual(r["event"], "inspection" if posted else "startup_wait")
                self.assertEqual(slack.called, posted)
                if prompt is None:
                    ai.assert_not_called()
                else:
                    self.assertEqual(ai.call_args.args[-1], prompt)
                ai.reset_mock()
                slack.reset_mock()

    def test_preexisting_object_stops_same_job_and_preserves_evidence(self):
        prefs = monitor.Preferences(anomaly="continue", notifications=("suspect",))
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        guard = monitor.PrintStart()
        with patch.object(monitor, "printer_report") as mqtt, patch.object(monitor, "inspect_photo", self.ai), \
             patch.object(monitor, "deliver_bot", return_value="link") as slack:
            for state in ("PREPARE", "RUNNING"):
                report = {"gcode_state":state, "task_id":state, "layer_num":0}
                mqtt.return_value = report
                def cycle():
                    return monitor.monitor_once("host", "030EXAMPLE", "code", None, args, prefs,
                                                frames=lambda: [self.clear], start_guard=guard)
                r = cycle()
                self.assertTrue(r["bed_obstruction"])
                self.assertEqual(mqtt.call_args.kwargs["action"], "stop")
                self.assertEqual(mqtt.call_args.kwargs["expected_job"], monitor.job_key(report))
                self.assertEqual(Path(r["photo"]).parent, Path("anomalies"))
                self.assertEqual((self.output / r["photo"]).read_bytes(), self.clear)
                slack.assert_called_once()
                slack.reset_mock()
                self.assertEqual(cycle()["event"], "startup_wait")
                slack.assert_not_called()

    def test_layer_changes_during_bed_capture_discard_the_frame(self):
        args = SimpleNamespace(output=self.output, roi=monitor.DEFAULT_ROI, min_sharpness=75)
        report = {"gcode_state":"RUNNING", "task_id":"job1", "layer_num":0}
        with patch.object(monitor, "printer_report", side_effect=[report, {**report,"layer_num":1}]), \
             patch.object(monitor, "inspect_photo", self.ai):
            r = monitor.monitor_once("host", "030EXAMPLE", "code", None, args, frames=lambda: [self.clear])
            self.assertEqual(r["event"], "startup_wait")
            self.ai.assert_not_called()


if __name__ == "__main__":
    unittest.main()
