"""Defensive checks for both local and Tailscale entry points. No printer or LAN needed."""
from email.message import Message
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from a1_mini_monitor import android_camera, pages, tailnet_viewer
from a1_mini_monitor.http_policy import (ADMIN_POSTS, JSON_LIMIT, MonitorServer, RequestError,
                                         body_size, json_object)
from a1_mini_monitor.viewer_status import dashboard_status
from a1_mini_monitor.webui import Handler, MonitorSession


class RequestTests(unittest.TestCase):
    def headers(self):
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        headers["Content-Length"] = "2"
        return headers

    def test_only_one_length_and_type(self):
        self.assertEqual(body_size(self.headers(), upload=False), 2)
        for key, value in (("Content-Type", "application/json"), ("Content-Length", "2"),
                           ("Transfer-Encoding", ""), ("Transfer-Encoding", "chunked")):
            with self.subTest(key=key, value=value):
                headers = self.headers()
                headers[key] = value
                with self.assertRaises(RequestError):
                    body_size(headers, upload=False)

    def test_size_limits_and_encoding(self):
        for length in ("", "0", "-2", "+2", "2.0", "２", str(JSON_LIMIT + 1)):
            with self.subTest(length=length):
                headers = self.headers()
                headers.replace_header("Content-Length", length)
                with self.assertRaises(RequestError):
                    body_size(headers, upload=False)
        for body in (b'[]', b'null', b'{"x":true,"x":false}', b'{"a":{"k":1,"k":2}}',
                     b'{"x":NaN}', b'{"x":1e999}', b'{"x":"\\ud800"}', b'\xff', b'{}{}'):
            with self.subTest(body=body), self.assertRaises(RequestError):
                json_object(body)
        self.assertEqual(json_object('{"例":1}'.encode()), {"例": 1})

    def test_invalid_requests_do_not_reach_session(self):
        for key, value in (("Host", "localhost:9090"), ("Origin", "http://localhost:9090"),
                           ("Sec-Fetch-Site", "same-site"), ("Content-Length", "2")):
            with self.subTest(key=key):
                r = object.__new__(Handler)
                r.server = SimpleNamespace(server_port=9090, session=Mock())
                r.headers = self.headers()
                r.headers["Host"] = "localhost:9090"
                r.headers["Origin"] = "http://localhost:9090"
                r.headers[key] = value
                r.path, r.rfile, r.reply = "/stop", BytesIO(b"{}"), Mock()
                r.do_POST()
                r.server.session.stop.assert_not_called()
                self.assertIn(r.reply.call_args.args[0], (400, 403))

    def test_partial_upload_releases_lock(self):
        r = object.__new__(Handler)
        r.headers = self.headers()
        r.headers.replace_header("Content-Type", "application/octet-stream")
        r.path, r.rfile = "/reference", BytesIO(b"x")
        lock = threading.Lock()
        with self.assertRaises(RequestError), r.request_body(lock):
            self.fail("A truncated upload must not be processed")
        self.assertFalse(lock.locked())
        r.headers["X-Reference-Plate"] = "1"
        r.headers["X-Reference-Plate"] = "2"
        with self.assertRaises(RequestError):
            body_size(r.headers, upload=True)


class PrivacyTests(unittest.TestCase):
    def test_nested_projection_removes_opaque_fields_and_job_text(self):
        private = {"extra": "private"}
        feeder = dict(slots=[dict(material="PLA", **private)], external=private, connected=True, **private)
        telemetry = dict(history=dict(bed=[[1, 60]], **private), feeder=feeder, **private)
        state = dict(preferences={"minutes": 10}, preview={"state": "error", "error": "private"},
                     last=dict(progress="ジョブ private", reason="private", action_status="private", verdict="ok"),
                     print_progress={"telemetry": telemetry, "subtask_name": "private"},
                     print_history=[dict(time=5, kind="inspection_ok", inspection="private", **private)])
        guest = dashboard_status(state, owner=False)
        self.assertNotIn("private", json.dumps(guest))
        self.assertEqual(guest["last"]["verdict"], "ok")
        self.assertEqual(guest["print_progress"]["telemetry"]["feeder"]["slots"], [{"material": "PLA"}])
        self.assertEqual(dashboard_status(state, owner=True)["last"], state["last"])
        self.assertNotIn("can_configure", state)

    def test_views_cache_is_refreshed_when_a_delayed_log_appears(self):
        output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = MonitorSession(SimpleNamespace(output=output), None, None, None, 600)
        photo = "20260101-000001-000000.jpg"
        log = output / "checks.jsonl"
        log.write_text("")
        events = [{"inspection": photo}]
        self.assertNotIn("camera_views", session.history_with_views(events)[0])
        log.write_text(json.dumps({"photo": photo, "camera_views": ["builtin", "android"]}))
        self.assertEqual(session.history_with_views(events)[0]["camera_views"], ["builtin", "android"])


class HttpTests(unittest.TestCase):
    @classmethod
    def start_server(cls, handler):
        server = MonitorServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        thread.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.shutdown)
        return server

    @classmethod
    def setUpClass(cls):
        output = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.monitor = cls.start_server(Handler)
        cls.monitor.session = MonitorSession(SimpleNamespace(output=output), None, None, None, 600)
        cls.viewer = cls.start_server(tailnet_viewer.Viewer)
        cls.viewer.owner = "owner@example.test"
        cls.viewer.origin = f"http://127.0.0.1:{cls.viewer.server_port}"
        cls.viewer.allowed_hosts = {cls.viewer.origin[7:]}
        cls.enterClassContext(patch.object(tailnet_viewer, "MONITOR_PORT", cls.monitor.server_port))

    def response(self, server, path, *, owner=False, body=None, headers=None):
        request_headers = dict(headers or {})
        if owner:
            request_headers["Tailscale-User-Login"] = self.viewer.owner
        if body is not None:
            request_headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{server.server_port}"})
        conn = HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.request("GET" if body is None else "POST", path, body, request_headers)
            res = conn.getresponse()
            return res.status, res.headers, res.read()
        finally:
            conn.close()

    def test_pages_and_scripts_are_self_contained(self):
        for server, owner, routes in ((self.monitor, False, ("/", "/anomalies", "/settings")),
                                      (self.viewer, False, ("/",)), (self.viewer, True, ("/", "/settings"))):
            for path in routes:
                with self.subTest(port=server.server_port, path=path, owner=owner):
                    code, headers, html = self.response(server, path, owner=owner)
                    self.assertEqual(code, 200)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                    self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
                    self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
                    self.assertNotIn("unsafe-inline", headers["Content-Security-Policy"])
                    self.assertNotRegex(html, rb"<style|<script(?![^>]+src=)|\son\w+=")
                    self.assertNotIn(b"<!--", html)
                    paths = re.findall(r'(?:src|href)="(/[^"]+\.(?:css|js))"', html.decode())
                    self.assertTrue(paths)
                    for asset in paths:
                        self.assertEqual(self.response(server, asset, owner=owner)[0], 200, asset)

    def test_manifest_covers_all_modules_and_private_assets(self):
        for path in pages.PUBLIC_ASSETS | pages.OWNER_ASSETS:
            with self.subTest(path=path):
                status, headers, source = self.response(self.viewer, path, owner=True)
                self.assertEqual(status, 200)
                required = re.findall(r"import (?:.* from )?'\.(/[^']+)'", source.decode())
                allowed = pages.PUBLIC_ASSETS
                if path in pages.OWNER_ASSETS:
                    allowed = allowed | pages.OWNER_ASSETS
                self.assertTrue(set(required) <= allowed)
                expected = 403 if path in pages.OWNER_ASSETS else 200
                self.assertEqual(self.response(self.viewer, path)[0], expected)
                self.assertEqual(headers.get_content_type(), "text/css" if path.endswith(".css") else "text/javascript")
        self.assertEqual(self.response(self.monitor, "/web/monitor.html")[0], 404)

    def test_guest_cannot_write_any_setting(self):
        for path in ADMIN_POSTS:
            with self.subTest(path=path):
                self.assertEqual(self.response(self.viewer, path, body=b"{}")[0], 403)
        with patch.object(self.monitor.session, "stop") as stop:
            for server in (self.monitor, self.viewer):
                for body in (b"null", b'{"unexpected":1}', b'{"duplicate":1,"duplicate":2}'):
                    self.assertEqual(self.response(server, "/stop", body=body, owner=True)[0], 400)
            stop.assert_not_called()

    def test_cross_origin_data_requests_are_rejected(self):
        for server in (self.monitor, self.viewer):
            for path in ("/status", "/status?camera=1", "/history", android_camera.SETTINGS_PATH,
                         android_camera.FRAME_PATH, "/reference", "/anomalies", "/inspection-events/1/anomaly"):
                with self.subTest(path=path, server=server.server_port):
                    code, headers, _ = self.response(server, path, owner=True, headers={"Sec-Fetch-Site": "cross-site"})
                    self.assertEqual(code, 403)
                    self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
