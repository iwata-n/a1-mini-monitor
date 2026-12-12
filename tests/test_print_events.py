import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from a1_mini_monitor.preferences import Preferences, result_text
from a1_mini_monitor.print_events import PrintEvents, PrintProgress, PrintRunTracker, progress


class ProgressTests(unittest.TestCase):
    def test_print_log_records_distinct_transitions_and_preserves_pause_through_reheat(self):
        tracker = PrintProgress()
        now = datetime.fromisoformat("2026-12-05T16:00:00+09:00")
        patches = [
            {"gcode_state": "IDLE"},
            {"gcode_state": "PREPARE", "subtask_id": "first"},
            {"gcode_state": "RUNNING", "layer_num": 1, "total_layer_num": 20},
            {"layer_num": 3},
            {"gcode_state": "PAUSE"},
            {"gcode_state": "PAUSE", "bed_temper": 55},
            {"gcode_state": "PREPARE"},
            {"gcode_state": "RUNNING"},
            {"gcode_state": "FINISH", "layer_num": 20},
            {"gcode_state": "IDLE"},
        ]
        for i, report in enumerate(patches):
            tracker.update(report, now + timedelta(seconds=i))
        t = int(now.timestamp())
        events = tracker.instruments.history.events(t + 10)
        self.assertEqual([(e["time"] - t, e["kind"], e["layer"], e["total"]) for e in events],
                         [(8, "finish", 20, 20), (7, "resume", 3, 20), (4, "pause", 3, 20), (2, "start", 1, 20)])

    def test_print_log_does_not_infer_a_pause_on_connect_or_resume_across_jobs(self):
        tracker = PrintProgress()
        now = datetime.fromisoformat("2026-12-05T16:00:00+09:00")
        tracker.update({"gcode_state": "PAUSE", "subtask_id": "first", "layer_num": 3}, now)
        tracker.update({"gcode_state": "PAUSE"}, now)
        self.assertEqual(tracker.instruments.history.events(int(now.timestamp())), [])
        tracker.update({"gcode_state": "RUNNING", "subtask_id": "second", "layer_num": 0}, now)
        tracker.update({"gcode_state": "FAILED"}, now)
        events = tracker.instruments.history.events(int(now.timestamp()))
        self.assertEqual([(e["kind"], e["layer"]) for e in events], [("failed", 0), ("start", 0)])

    def test_partial_reports_and_estimate_across_midnight(self):
        tracker = PrintProgress()
        now = datetime.fromisoformat("2026-11-24T23:55:00+09:00")
        data = tracker.update({"gcode_state":"RUNNING", "layer_num":0, "total_layer_num":"15",
                               "mc_remaining_time":"10"}, now)
        self.assertEqual(data["eta"], "2026-11-25T00:05:00+09:00")
        update = tracker.update({"layer_num":1}, now + timedelta(minutes=1))
        self.assertEqual((update["layer"], update["total"], update["eta"]), (1, 15, data["eta"]))
        self.assertIsNone(tracker.update({"gcode_state":"PAUSE"}, now).get("eta"))
        self.assertIsNone(tracker.update({"gcode_state":"RUNNING"}, now).get("eta"))
        self.assertEqual(tracker.update({"mc_remaining_time":0}, now)["remaining_minutes"], 0)
        for invalid in (-1, "unknown", 4294967295):
            self.assertIsNone(tracker.update({"mc_remaining_time":invalid}, now)["eta"])

    def test_new_job_or_idle_never_shows_previous_layers(self):
        tracker = PrintProgress()
        now = datetime.now().astimezone()
        tracker.update({"task_id":"a", "gcode_state":"RUNNING", "layer_num":4,
                        "total_layer_num":8, "mc_remaining_time":2}, now)
        data = tracker.update({"task_id":"b", "layer_num":1}, now)
        self.assertEqual(data["layer"], 1)
        self.assertNotIn("total", data)
        self.assertNotIn("eta", data)
        self.assertEqual(tracker.update({"gcode_state":"IDLE"}, now), {"state":"IDLE"})


class PrintEventTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name)
        self.capture = Mock(return_value=b"captured at finish")
        self.send = self.enterContext(patch("a1_mini_monitor.print_events.deliver_bot", return_value="link"))
        self.running = dict(gcode_state="RUNNING", subtask_id="42", layer_num=8, total_layer_num=50,
                            mc_remaining_time=11, ams={"tray_now": "2"}, bed_temper=60, bed_target_temper=60)
        self.finish = dict(self.running, gcode_state="FINISH", layer_num=50, mc_remaining_time=0,
                           ams={"tray_now": "255"}, bed_target_temper=0)

    def tracker(self):
        return PrintEvents(self.output, "030EXAMPLE", Preferences.parse({"slack_events":True}), None,
                           self.capture, lambda: False, Mock())

    def test_run_thread_survives_restart_and_cooling_but_not_reprint(self):
        runs = PrintRunTracker(self.output, "printer")
        events = self.tracker()
        def observe(report):
            thread_file = runs.observe(report)
            events.observe({**report, "_slack_thread": thread_file})
            return thread_file
        first = observe(self.running)
        self.assertEqual(self.send.call_args.kwargs["thread_file"], first)
        self.assertEqual(runs.observe({"subtask_name": "case"}), first)
        self.assertEqual(runs.observe({"gcode_state": "PAUSE"}), first)
        self.assertEqual(observe(self.finish), first)
        runs = PrintRunTracker(self.output, "printer")
        self.assertEqual(observe(dict(self.finish, gcode_state="IDLE", bed_temper=32)), first)
        self.assertEqual(self.send.call_args.kwargs["thread_file"], first)
        second = observe(self.running)
        self.assertNotEqual(first, second)
        self.assertNotEqual(runs.observe(dict(self.running, subtask_id="43")), second)

    def test_slot_changes_finish_and_cool_once_across_restart(self):
        events = self.tracker()
        for slot in (2, 2, 255, 3):
            events.observe(dict(self.running, ams={"tray_now":str(slot)}))
        events.observe(self.finish)
        caption, photo, _ = self.send.call_args.args
        self.assertIn("印刷完了", caption)
        self.assertIn("層 50／50 · 残り 0分 · AMS Lite 最終使用 スロット4", caption)
        self.assertEqual(photo.read_bytes(), b"captured at finish")
        events = self.tracker()
        for bed, target in [(0,0), (38,0), (34,55), (35,0), (32,0)]:
            events.observe(dict(self.finish, bed_temper=bed, bed_target_temper=target))
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("35.0°C", self.send.call_args.args[0])
        self.capture.assert_called_once()

    def test_initial_finish_pause_cancel_and_different_job_do_not_post_completion(self):
        events = self.tracker()
        events.observe(self.finish)
        events.observe(self.running)
        events.observe(dict(self.running, gcode_state="PAUSE"))
        events.observe(dict(self.finish, subtask_id="99"))
        events.observe(self.running)
        events.observe(dict(self.running, gcode_state="FAILED"))
        events.observe(self.finish)
        self.capture.assert_not_called()

    def test_only_selected_lifecycle_event_posts(self):
        for selected, text in (("slot_first","スロット3"), ("slot_change","スロット4"),
                               ("finish","印刷完了"), ("cool","ベッド冷却完了")):
            with self.subTest(selected=selected):
                events = self.tracker()
                events.state = {}
                events.prefs = Preferences(notifications=(selected,))
                self.send.reset_mock()
                self.capture.reset_mock()
                events.observe(self.running)
                events.observe(dict(self.running, ams={"tray_now":"3"}))
                events.observe(dict(self.finish, bed_temper=32))
                self.send.assert_called_once()
                self.assertIn(text,self.send.call_args.args[0])
                self.assertEqual(self.capture.call_count,int(selected=="finish"))

    def test_job_percent_and_active_filament_survive_unload_and_restart(self):
        events = self.tracker()
        trays = [{"id":"3", "tray_color":"F72323FF","tray_type":"PETG"},
                 {"id":"2", "tray_color":"FFFFFFFF","tray_type":"PLA"}]
        report = dict(self.running, subtask_name="ケース本体", mc_percent=42,
                      ams={"tray_now":"2","ams":[{"id":"0","tray":trays}]})
        events.observe(report)
        message = self.send.call_args.args[0]
        self.assertIn("ジョブ ケース本体 · 進捗 42%", message)
        self.assertIn("スロット3（白 PLA）", message)
        self.assertIn("スロット4（赤 PETG）",progress(dict(report,ams=dict(report["ams"],tray_now="3"))))
        events.observe(dict(report, ams={"tray_now":"255"}))
        events = self.tracker()
        events.observe(dict(self.finish, mc_percent=100, subtask_name=""))
        finish = self.send.call_args.args[0]
        self.assertIn("ジョブ ケース本体 · 進捗 100%", finish)
        self.assertIn("最終使用 スロット3（白 PLA）",finish)
        events.observe(dict(self.finish, bed_temper=31))
        self.assertIn("最終使用 スロット3（白 PLA）",self.send.call_args.args[0])

    def test_external_filament_and_filename_fallback(self):
        report = dict(self.running, gcode_file="/jobs/example.3mf", mc_percent=0, ams={"tray_now":"254"},
                      vt_tray={"tray_type":"PLA","tray_color":"00FFFFFF"})
        self.assertIn("ジョブ example.3mf · 進捗 0%",progress(report))
        self.assertIn("外部スプール（#00FFFF PLA）",progress(report))
        self.assertIn("進捗 不明",progress(dict(report,mc_percent=255)))

    def test_finish_can_clear_job_fields(self):
        events = self.tracker()
        events.observe(dict(self.running, task_id="42", gcode_file="plate.3mf"))
        events.observe(dict(self.finish, subtask_id="0", task_id="42", gcode_file=""))
        self.capture.assert_called_once()

    def test_new_job_supersedes_cooling(self):
        events = self.tracker()
        events.observe(self.running)
        events.observe(self.finish)
        events.observe(dict(self.running, subtask_id="51", bed_temper=30))
        self.assertFalse(any("ベッド冷却完了" in c.args[0] for c in self.send.call_args_list))

    def test_photo_failure_retries_and_delivery_uncertainty_does_not_duplicate(self):
        events = self.tracker()
        events.observe(self.running)
        self.capture.side_effect = [TimeoutError(), b"retried"]
        events.observe(self.finish)
        self.assertEqual(self.send.call_count, 1)
        events = self.tracker()
        self.send.side_effect = RuntimeError("uncertain")
        events.observe(self.finish)
        self.tracker().observe(self.finish)
        self.assertEqual(self.send.call_count, 2)
        rows = (self.output / "events.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[-1])["error"], "uncertain")

    def test_finish_notification_is_text_when_camera_is_off_or_capture_was_revoked(self):
        for revision_at_start in (None, 0):
            with self.subTest(revision=revision_at_start):
                events = self.tracker()
                events.state = {}
                revision = revision_at_start
                events.photo_revision = lambda: revision

                def capture(cancelled):
                    nonlocal revision
                    revision = 1  # An OFF → ON race during capture.
                    self.assertTrue(cancelled())
                    return b"revoked"

                self.capture.reset_mock(side_effect=True)
                self.capture.side_effect = capture
                self.send.reset_mock()
                events.observe(self.running)
                events.observe(self.finish)
                events.observe(dict(self.finish, bed_temper=30))
                self.assertEqual(self.capture.call_count, int(revision_at_start is not None))
                finish, cool = self.send.call_args_list[-2:]
                self.assertIn("印刷完了", finish.args[0])
                self.assertIsNone(finish.args[1])
                self.assertIn("ベッド冷却完了", cool.args[0])
                self.assertEqual(list(self.output.glob("*.jpg")), [])

    def test_ai_message_includes_telemetry_and_handles_external_and_absent(self):
        self.assertIn("層 8／50 · 残り 11分 · AMS Lite スロット3", result_text({
            "verdict":"ok","reason":"確認済み","time":"now","progress":progress(self.running)}))
        self.assertIn("外部スプール", progress({"ams":{"tray_now":254}}))
        self.assertIn("残り 不明", progress({}))
        self.assertIn("未装填", progress({"ams":{"tray_now":255}}))
