import io
import json
import socket
import struct
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from PIL import Image, ImageDraw, ImageFilter

from a1_mini_monitor import monitor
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
                return monitor.monitor_once("host", "serial", "code", None, args, prefs, frames=lambda: [self.clear],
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

    def test_startup_photo_accepts_dark_frame_and_closes_stream(self):
        closed = []
        def frames():
            try:
                yield b"bad image"
                yield self.dark
                self.fail("An extra frame was requested")
            finally:
                closed.append(True)
        with patch.object(monitor, "camera_frames", return_value=frames()):
            self.assertEqual(monitor.startup_photo("host", "serial", "code", None), self.dark)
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
                self.assertEqual(monitor.monitor_once("host", "serial", "code", None, args)["event"], event)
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
                result = monitor.monitor_once("host", "serial", "code", None, args, prefs, frames=lambda: [frame])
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
                r = monitor.monitor_once("host", "serial", "code", None, args, prefs,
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
                    return monitor.monitor_once("host", "serial", "code", None, args, prefs,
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
            r = monitor.monitor_once("host", "serial", "code", None, args, frames=lambda: [self.clear])
            self.assertEqual(r["event"], "startup_wait")
            self.ai.assert_not_called()


if __name__ == "__main__":
    unittest.main()
