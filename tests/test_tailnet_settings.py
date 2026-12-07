import io
import json
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1_mini_monitor.tailnet_viewer import Viewer


class TailnetSettingsTests(unittest.TestCase):
    def test_extended_history_is_available_to_guest_but_requires_same_site(self):
        r = self.request("/history")
        del r.headers["Tailscale-User-Login"]
        r.do_GET()
        r.forward_setting.assert_called_once_with("/history")
        r.headers["Sec-Fetch-Site"] = "cross-site"
        r.do_GET()
        self.assertEqual(r.reply.call_args.args[0], 403)

    def request(self, path="/slack-events"):
        req = object.__new__(Viewer)
        req.server = SimpleNamespace(owner="alice@example.com", origin="https://monitor.example:8443",
                                     allowed_hosts={"monitor.example:8443"})
        req.headers = Message()
        for k, v in {"Host":"monitor.example:8443", "Origin":req.server.origin, "Content-Type":"application/json",
                     "Content-Length":"2", "Tailscale-User-Login":req.server.owner}.items():
            req.headers[k] = v
        req.path, req.rfile = path, io.BytesIO(b"{}")
        req.reply, req.forward_setting = Mock(), Mock()
        return req

    def test_owner_same_origin_actions(self):
        for path in ("/slack-events", "/slack-delivery", "/ai-detection", "/ai-settings", "/builtin-camera"):
            r = self.request(path)
            r.do_POST()
            r.forward_setting.assert_called_once_with(path, b"{}")
            guest = self.request(path)
            del guest.headers["Tailscale-User-Login"]
            guest.do_POST()
            guest.forward_setting.assert_not_called()
            self.assertEqual(guest.reply.call_args.args[0], 403)
            other_origin = self.request(path)
            other_origin.headers.replace_header("Origin", "https://other.example")
            other_origin.do_POST()
            other_origin.forward_setting.assert_not_called()
            self.assertEqual(other_origin.reply.call_args.args[0], 403)
        for path in ("/", "/settings", "/slack-bot", "/reference", "/reference/current"):
            r = self.request(path)
            r.do_GET()
            r.forward_setting.assert_called_once_with(path)

    def test_guest_dashboard_has_no_settings(self):
        for path in ("/", "/settings", "/slack-bot", "/reference", "/reference/current"):
            r = self.request(path)
            del r.headers["Tailscale-User-Login"]
            r.do_GET()
            r.forward_setting.assert_not_called()
            args = r.reply.call_args.args
            self.assertEqual(args[0], 200 if path == "/" else 403)
            if path == "/":
                self.assertNotIn(b'href="/settings"', args[1])
                self.assertNotIn(b'id="builtinCamera"', args[1])
                self.assertIn(b'id="printerData"', args[1])

    def test_guest_gets_display_instruments_without_private_job_or_settings_fields(self):
        r = self.request("/status?camera=1")
        del r.headers["Tailscale-User-Login"]
        response = Mock(status=200)
        progress = {"state": "RUNNING", "percent": 23, "telemetry": {"bed": 60},
                    "subtask_name": "private-name", "gcode_file": "private-path", "internal_id": "private-id"}
        events = [{"time": 1796455701, "kind": "anomaly", "layer": 8, "total": 20}]
        response.read.return_value = json.dumps({"print_progress": progress,
                                                  "print_history": [{**events[0], "inspection": "private-photo",
                                                                     "camera_views": ["builtin", "android"]}],
                                                  "preferences": {"minutes": 5, "ai_enabled": False,
                                                                  "builtin_camera_enabled": True, "host": "private-host"}}).encode()
        with patch("a1_mini_monitor.tailnet_viewer.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value = response
            r.do_GET()
            connection.return_value.request.assert_called_once_with("GET", "/status?camera=1")
        body = r.reply.call_args.args[1]
        self.assertNotIn(b'private-', body)
        self.assertEqual(json.loads(body)["print_progress"], {"state": "RUNNING", "percent": 23, "telemetry": {"bed": 60}})
        self.assertEqual(json.loads(body)["print_history"], events)
        self.assertFalse(json.loads(body)["ai_enabled"])
        self.assertTrue(json.loads(body)["builtin_camera_enabled"])

    def test_other_users_or_origins_cannot_write(self):
        for k,v in (("Host","other.example"), ("Origin","https://other.example"),
                    ("Tailscale-User-Login","bob@example.com"), ("Tailscale-User-Login","")):
            with self.subTest(k=k, v=v):
                r = self.request()
                r.headers.replace_header(k, v)
                r.do_POST()
                r.forward_setting.assert_not_called()
                self.assertEqual(r.reply.call_args.args[0],403)
        r = self.request("/slack-bot")
        del r.headers["Tailscale-User-Login"]
        r.do_GET()
        self.assertEqual(r.reply.call_args.args[0],403)

    def test_reference_upload_is_owner_only_binary_and_size_limited(self):
        r = self.request("/reference")
        r.headers.replace_header("Content-Type", "application/octet-stream")
        r.do_POST()
        r.forward_setting.assert_called_once_with("/reference", b"{}")
        r.forward_setting.reset_mock()
        r.headers.replace_header("Content-Length", str(97 * 1024 * 1024))
        r.do_POST()
        r.forward_setting.assert_not_called()
        del r.headers["Tailscale-User-Login"]
        r.do_POST()
        self.assertEqual(r.reply.call_args.args[0], 403)

    def test_unknown_route_and_ambiguous_identity(self):
        r = self.request("/other")
        r.do_POST()
        self.assertEqual(r.reply.call_args.args[0],404)
        r = self.request()
        r.headers["Tailscale-User-Login"] = "bob@example.com"
        r.do_POST()
        self.assertEqual(r.reply.call_args.args[0],403)

    def test_stored_photos_are_owner_only(self):
        for path in ("/anomalies", "/anomalies/20261125-120000-123456.jpg",
                     "/inspection-events/1796455701/anomaly", "/inspection-events/1796455701/anomaly/photo",
                     "/inspection-events/1796455701/anomaly/android-photo"):
            owner = self.request(path)
            owner.do_GET()
            owner.forward_setting.assert_called_once_with(path)
            guest = self.request(path)
            del guest.headers["Tailscale-User-Login"]
            guest.do_GET()
            guest.forward_setting.assert_not_called()
            self.assertEqual(guest.reply.call_args.args[0], 403)
