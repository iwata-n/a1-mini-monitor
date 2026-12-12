import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1_mini_monitor import codex_inspection, monitor
from a1_mini_monitor.session import inspection_delay
from a1_mini_monitor.preferences import Preferences, post_result, slack_url


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.scope = ExitStack()
        self.addCleanup(self.scope.close)
        output = self.scope.enter_context(tempfile.TemporaryDirectory())
        self.args = SimpleNamespace(output=Path(output), roi=monitor.DEFAULT_ROI, min_sharpness=75)
        self.job = {"gcode_state":"RUNNING","task_id":"54","gcode_file":"plate.gcode"}
        self.report = self.scope.enter_context(patch.object(monitor, "printer_report", return_value=self.job))
        self.check = self.scope.enter_context(patch.object(monitor, "check"))
        self.guard = monitor.PrintStart()
        self.guard.deposited = True
        self.slack = self.scope.enter_context(patch.object(monitor, "deliver_bot", return_value="https://example.slack.com/archives/test"))

    def cycle(self, prefs, cancelled=lambda: False):
        return monitor.monitor_once("host","030EXAMPLE","code",None,self.args,prefs,"test",cancelled,start_guard=self.guard)

    def test_blurry_retakes_once_and_rechecks_state(self):
        self.check.side_effect = [{"event":"quality_skip"},{"event":"quality_skip"}]
        result = self.cycle(Preferences(blurry="retry", notifications=("ok",)))
        self.assertTrue(result["retaken"])
        self.assertEqual(self.check.call_count, 2)
        self.assertEqual(self.report.call_count, 2)
        self.slack.assert_not_called()

    def test_wait_has_no_immediate_retake(self):
        self.check.return_value = {"event":"quality_skip"}
        self.cycle(Preferences())
        self.assertEqual(self.check.call_count, 1)

    def test_verdict_routing(self):
        for verdict in ("suspect", "unclear", "ok"):
            for action in ("pause","stop","continue"):
                for normal, anomaly in ((False,False),(True,False),(False,True),(True,True)):
                    with self.subTest(verdict=verdict,action=action,normal=normal,anomaly=anomaly):
                        self.report.reset_mock()
                        self.slack.reset_mock()
                        self.check.return_value = {"event":"inspection","photo":"frame.jpg","verdict":verdict,"reason":"test"}
                        self.cycle(Preferences.parse(dict(anomaly=action,slack_normal=normal,slack_anomaly=anomaly)))
                        should_command = verdict == "suspect" and action != "continue"
                        self.assertEqual(self.report.call_count, 2 if should_command else 1)
                        if should_command:
                            self.assertEqual(self.report.call_args.kwargs["action"], action)
                        self.assertEqual(self.slack.called, anomaly if verdict == "suspect" else normal)
                        if self.slack.called:
                            self.assertEqual(self.slack.call_args.args[1], self.args.output / "frame.jpg")

    def test_unclear_can_be_selected_without_ok(self):
        for verdict in ("ok","unclear"):
            self.slack.reset_mock()
            self.check.return_value = {"event":"inspection","photo":"f.jpg","verdict":verdict,"reason":"test"}
            self.cycle(Preferences(notifications=("unclear",)))
            self.assertEqual(self.slack.called,verdict=="unclear")

    def test_inspection_routes_to_the_thread_for_the_captured_job(self):
        thread = self.args.output / "run.ts"
        self.report.return_value = {**self.job, "_slack_thread": thread}
        self.check.return_value = {"event":"inspection","photo":"frame.jpg","verdict":"ok","reason":"test"}
        self.cycle(Preferences(notifications=("ok",)))
        self.assertEqual(self.slack.call_args.kwargs["thread_file"], thread)

    def test_existing_webhook_delivery_stays_separate(self):
        self.check.return_value = {"event":"inspection","photo":"frame.jpg","verdict":"ok","reason":"test"}
        with patch.object(monitor, "post_result") as webhook:
            self.cycle(Preferences(slack_transport="webhook",notifications=("ok",)))
            webhook.assert_called_once()
        self.slack.assert_not_called()

    def test_stopped_during_inspection(self):
        self.check.return_value = {"event":"inspection","photo":"frame.jpg","verdict":"suspect","reason":"test"}
        self.cycle(Preferences(anomaly="stop", notifications=("suspect",)), cancelled=lambda: True)
        self.assertEqual(self.report.call_count, 1)
        self.slack.assert_not_called()

    def test_failed_action_still_notifies(self):
        self.report.side_effect = [self.job, RuntimeError("ジョブが変わりました")]
        self.check.return_value = {"event":"inspection","photo":"frame.jpg","verdict":"suspect","reason":"test"}
        result = self.cycle(Preferences(anomaly="stop",notifications=("suspect",)))
        self.assertIn("ジョブが変わりました",result["action_status"])
        self.slack.assert_called_once()

    def test_service_journal_omits_inspection_details_while_history_keeps_them(self):
        self.args.service = True
        self.check.return_value = dict(event="inspection", verdict="ok", photo="private.jpg", reason="private detail")
        with patch("builtins.print", wraps=print) as printer:
            result = self.cycle(Preferences())
        journal = json.loads(printer.call_args.args[0])
        self.assertEqual(journal, {key: result[key] for key in ("time", "event", "verdict")})
        saved = json.loads((self.args.output / "checks.jsonl").read_text())
        self.assertEqual(saved["reason"], "private detail")

    def test_invalid_or_oversized_ai_reasons_are_not_saved(self):
        for reason in ["x" * 4097, chr(0xd800)]:
            with self.assertRaises(ValueError):
                monitor.validate_verdict({"verdict": "ok", "reason": reason})

    def test_model_reaches_cli(self):
        def fake_popen(command, **kwargs):
            self.assertIn("--model", command)
            self.assertEqual(command[command.index("--model")+1], "test-image-model")
            Path(command[command.index("-o")+1]).write_text('{"verdict":"ok","reason":"test"}')
            return popen.return_value
        with patch.object(codex_inspection.subprocess, "Popen", side_effect=fake_popen) as popen:
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 0
            proc.communicate.return_value = (None, "")
            self.assertEqual(monitor.inspect_photo(self.args.output/"photo.jpg","test-image-model")["verdict"],"ok")

    def test_cancels_running_codex_process_group(self):
        with patch.object(codex_inspection.subprocess, "Popen") as popen, patch.object(codex_inspection.os, "killpg") as kill:
            child = popen.return_value.__enter__.return_value
            child.communicate.side_effect = subprocess.TimeoutExpired("codex", 0.25)
            cancelled = Mock(side_effect=[False, False, True])
            with self.assertRaisesRegex(RuntimeError, "中止"):
                monitor.inspect_photo(self.args.output / "photo.jpg", cancelled=cancelled)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            kill.assert_called_once_with(child.pid, codex_inspection.signal.SIGKILL)

    def test_slack_http_transport(self):
        with patch("a1_mini_monitor.preferences.http.client.HTTPSConnection") as connection:
            channel = connection.return_value
            response = channel.getresponse.return_value
            response.status = 200
            response.read.return_value = b"ok"
            post_result("https://hooks.slack.com/services/T/B/S", {"verdict":"ok","time":"now","reason":"fine"})
            method,path,body,headers = channel.request.call_args.args
            self.assertEqual((method,path), ("POST","/services/T/B/S"))
            self.assertIn("fine", json.loads(body)["text"])
            response.status = 403
            with self.assertRaisesRegex(RuntimeError,"403"):
                post_result("https://hooks.slack.com/services/T/B/S", {"verdict":"ok","time":"now","reason":"fine"})

    def test_invalid_settings(self):
        for values in [{"minutes":0},{"minutes":True},{"model":"--image"},{"anomaly":"resume"},
                       {"blurry":"forever"},{"slack_normal":"true"}, {"ai_enabled": 0}]:
            with self.assertRaises(ValueError):
                Preferences.parse(values)
        with patch("a1_mini_monitor.preferences.Keyring") as store:
            with self.assertRaises(ValueError):
                slack_url("serial","http://invalid.host/secret")
            store.return_value.set_password.assert_not_called()


class ScheduleTests(unittest.TestCase):
    def test_intervals_and_retries(self):
        self.assertEqual(inspection_delay({"event": "inspection"}, 900, 42), 858)
        self.assertEqual(inspection_delay({"event": "inspection"}, 60, 80), 0)
        for event in ("startup_wait", "printer_error", "job_changed", "idle"):
            self.assertEqual(inspection_delay({"event": event}, 900, 4), 30)
        self.assertEqual(inspection_delay({"event": "quality_skip"}, 900, 4), 600)
        self.assertEqual(inspection_delay({"event": "quality_skip", "startup_check": True}, 900, 4), 30)
        self.assertEqual(inspection_delay({"event": "analysis_error"}, 900, 4, login_failed=True), 30)

    def test_recheck_takes_precedence(self):
        pending = SimpleNamespace(due=45)
        self.assertEqual(inspection_delay({"event": "idle"}, 600, 3, recheck=pending, now=36), 9)
        self.assertEqual(inspection_delay({"event": "idle"}, 600, 3, recheck=pending, now=60), 0)


class MqttControlTests(unittest.TestCase):
    def run_command(self, task="alpha", ack="success", cancelled=False, action="pause", state="RUNNING", bed_stop=False):
        client = Mock()
        messages = [{"command":"push_status","gcode_state":state,"task_id":task}]
        def publish(topic, packet, **kwargs):
            cmd = json.loads(packet)["print"]
            self.assertEqual((topic, cmd["command"], kwargs["qos"]), ("device/serial/request",action,1))
            messages.append({**cmd,"result":ack})
            return SimpleNamespace(rc=0)
        def loop(timeout):
            client.on_message(client,None,SimpleNamespace(retain=False,payload=json.dumps({"print":messages.pop(0)})))
            return 0
        client.publish.side_effect=publish
        client.loop.side_effect=loop
        with patch.object(monitor,"PrinterMQTT",return_value=client):
            monitor.printer_report("host","serial","code",None, action=action, bed_stop=bed_stop,
                                   expected_job=monitor.job_key({"task_id":"alpha"}),cancelled=lambda:cancelled)
        return client

    def test_matching_job_and_ack(self):
        client = self.run_command()
        self.assertEqual(client.publish.call_count, 1)

    def test_prepare_accepts_only_bed_obstruction_stop_for_same_job(self):
        self.run_command(state="PREPARE", action="stop", bed_stop=True)
        for kwargs in ({"bed_stop":False}, {"task":"beta"}, {"cancelled":True}, {"state":"FINISH"}):
            with self.assertRaises(RuntimeError):
                self.run_command(**({"state":"PREPARE", "action":"stop", "bed_stop":True} | kwargs))

    def test_rejects_wrong_job_cancel_and_failed_ack(self):
        for kwargs in ({"task":"beta"},{"cancelled":True},{"ack":"failed"}):
            with self.assertRaises(RuntimeError):
                self.run_command(**kwargs)
