import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1_mini_monitor import monitor
from a1_mini_monitor.printer_link import PrinterLink


class PrinterLinkTests(unittest.TestCase):
    def setUp(self):
        self.link = PrinterLink()
        self.client = Mock()
        self.link.subscribed(self.client)
        self.state = {"command": "push_status", "gcode_state": "RUNNING", "task_id": "12"}
        self.commands = []

        def publish(topic, body, **kwargs):
            payload = json.loads(body)
            if "pushing" in payload:
                self.link.receive(self.client, dict(self.state))
            else:
                command = payload["print"]
                self.commands.append(command["command"])
                self.link.receive(self.client, {**command, "sequence_id": "unrelated", "result": "failed"})
                self.link.receive(self.client, {**command, "result": "success"})
            return SimpleNamespace(rc=0)

        self.client.publish.side_effect = publish
        self.enterContext(patch.object(monitor, "PrinterMQTT", side_effect=AssertionError("second connection")))

    def query(self, **kwargs):
        return monitor.printer_report("host", "serial", "code", None, link=self.link, **kwargs)

    def test_resume_requires_continuous_owned_pause_and_no_printer_error(self):
        job = monitor.job_key(self.state)
        pause = self.query(action="pause", expected_job=job)["_pause_ticket"]
        self.state["gcode_state"] = "PAUSE"
        self.link.receive(self.client, self.state.copy())
        self.assertEqual(self.link.pause_state(pause), "paused")
        self.state["print_error"] = 1
        with self.assertRaises(RuntimeError):
            self.query(action="resume", expected_job=job, pause_ticket=pause)
        self.assertEqual(self.commands, ["pause"])

        self.state["print_error"] = 0
        self.link.receive(self.client, {**self.state, "gcode_state": "RUNNING"})
        with self.assertRaises(RuntimeError):
            self.query(action="resume", expected_job=job, pause_ticket=pause)
        self.assertEqual(self.commands, ["pause"])

    def test_pause_ticket_cannot_match_after_job_change_or_reconnect(self):
        job = monitor.job_key(self.state)
        pause = self.query(action="pause", expected_job=job)["_pause_ticket"]
        self.link.receive(self.client, {**self.state, "gcode_state": "PAUSE", "task_id": "13"})
        self.assertIsNone(self.link.pause_state(pause))
        self.state["task_id"] = "13"
        pause = self.query(action="pause", expected_job=monitor.job_key(self.state))["_pause_ticket"]
        self.link.disconnect(self.client)
        self.link.subscribed(self.client)
        self.link.receive(self.client, {**self.state, "gcode_state": "PAUSE"})
        self.assertIsNone(self.link.pause_state(pause))

    def test_fresh_reports_and_ack_on_subscribed_socket(self):
        first = self.query()
        self.state["layer_num"] = 3
        self.assertEqual(self.query()["layer_num"], 3)
        self.query(action="pause", expected_job=monitor.job_key(first))
        self.assertEqual(self.commands, ["pause"])
        self.state["task_id"] = "other"
        with self.assertRaisesRegex(RuntimeError, "同じ印刷"):
            self.query(action="stop", expected_job=monitor.job_key(first))
        self.assertEqual(self.commands, ["pause"])

    def test_disconnect_discards_even_queued_response_and_recovers(self):
        def dropped(client):
            self.link.receive(client, self.state)
            self.link.disconnect(client)
        with self.assertRaises(ConnectionError):
            self.link.exchange(dropped, Mock(side_effect=AssertionError), lambda: False)
        replacement = Mock()
        self.link.subscribed(replacement)
        def request(client):
            self.link.receive(self.client, {"task_id": "old"})
            self.link.receive(client, {"task_id": "new"})
        accept = Mock(return_value=True)
        self.link.exchange(request, accept, lambda: False)
        accept.assert_called_once_with(replacement, {"task_id": "new"})

    def test_no_stale_report_or_command_replay_after_timeout(self):
        self.link.receive(self.client, self.state)
        send = Mock()
        with self.assertRaises(TimeoutError):
            self.link.exchange(send, Mock(side_effect=AssertionError), lambda: False, timeout=0.01)
        send.assert_called_once()
        self.assertEqual(self.query()["task_id"], "12")
