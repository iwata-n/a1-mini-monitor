"""Loopback upstream for Tailscale Serve. The monitor keeps its own port."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import threading

from . import android_camera, live_camera, pages
from .http_policy import MonitorServer, RequestError, WebHandler, allowed_fetch, single_header
from .viewer_status import dashboard_status, readings

VIEWER_PORT = 18765
MONITOR_PORT = int(os.environ.get("A1_MONITOR_PORT", "8765"))


class Viewer(WebHandler):
    upload_lock = threading.Lock()
    preview_slots = threading.BoundedSemaphore(2)
    android_slots = threading.BoundedSemaphore(8)

    def reply(self, status, body=b"", mime="text/plain; charset=utf-8"):
        self.send_bytes(status, body, mime)

    def valid_host(self):
        host = single_header(self.headers, "Host")
        return bool(host and host.lower() in self.server.allowed_hosts)

    def is_owner(self):
        # Serve sets this identity on authenticated, user-owned tailnet devices.
        logins = self.headers.get_all("Tailscale-User-Login") or []
        return len(logins) == 1 and logins[0].casefold() == self.server.owner.casefold()

    def problem(self, status, message):
        self.reply(status, json.dumps({"error": message}).encode(), "application/json")

    def forward_setting(self, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=300 if path == "/reference" else 45)
        try:
            if body is None:
                conn.request("GET", self.prefix + path)
            else:
                headers = {"Content-Type": self.headers.get_content_type(), "Origin": f"http://127.0.0.1:{MONITOR_PORT}"}
                if path == "/reference":
                    for key in ("X-Reference-Job", "X-Reference-Plate"):
                        if key in self.headers:
                            headers[key] = self.headers[key]
                conn.request("POST", self.prefix + path, body, headers)
            response = conn.getresponse()
            payload = response.read()
            if path == "/history" and response.status == 200:
                data = json.loads(payload)
                payload = json.dumps({"id": data["id"], "end": data["end"],
                                      "readings": readings(data["readings"])}).encode()
            self.reply(response.status, payload, response.getheader("Content-Type", "application/json"))
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
            self.problem(502, "監視サービスへの接続を確認してください。")
        finally:
            conn.close()

    def do_POST(self):
        if not self.valid_host() or not self.is_owner():
            return self.problem(403, "設定の変更には所有者のアカウントが必要です。")
        try:
            self.require_post(self.server.origin)
            with self.request_body(self.upload_lock) as body:
                self.forward_setting(self.path, body)
        except RequestError as err:
            self.problem(err.status, str(err))

    def do_GET(self):
        if not self.valid_host() or (self.prefix and not self.is_owner()):
            return self.reply(403)
        if self.path == "/":
            if self.is_owner():
                return self.forward_setting("/")
            return self.reply(200, pages.dashboard(owner=False), "text/html; charset=utf-8")
        if not allowed_fetch(self.headers):
            return self.reply(403)
        if self.path in pages.PUBLIC_ASSETS:
            return self.reply(200, *pages.asset(self.path))
        if self.path == android_camera.FRAME_PATH:
            return self.forward_android_frame()
        if self.path == "/history":
            return self.forward_setting(self.path)
        if self.path in ("/status", live_camera.VIEW_STATUS_PATH):
            return self.forward_monitor(status_path=True)
        if re.fullmatch(r"/camera/[a-f0-9]{32}", self.path):
            return self.forward_monitor(status_path=False)
        owner_route = self.path in (
            "/settings", "/slack-bot", "/reference", "/reference/current", "/reference/preview",
            "/anomalies", android_camera.SETTINGS_PATH,
        ) or self.path.startswith(("/anomalies/", "/inspection-events/"))
        if not owner_route and self.path not in pages.OWNER_ASSETS:
            return self.reply(404)
        # Owner identity must be checked before forwarding or reading private assets.
        if not self.is_owner():
            return self.problem(403, "この操作には所有者のアカウントが必要です。")
        if self.path in pages.OWNER_ASSETS:
            return self.reply(200, *pages.asset(self.path))
        if self.path == "/reference/preview":
            if not self.preview_slots.acquire(blocking=False):
                return self.reply(503)
            try:
                self.connection.settimeout(10)
                return self.forward_setting(self.path)
            except OSError:
                return
            finally:
                self.preview_slots.release()
        return self.forward_setting(self.path)

    def forward_monitor(self, *, status_path):
        conn = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=45)
        started = False
        try:
            conn.request("GET", self.prefix + self.path)
            response = conn.getresponse()
            if response.status != 200:
                return self.reply(404 if response.status == 404 else 502)
            if status_path:
                view = dashboard_status(json.loads(response.read()), owner=self.is_owner())
                return self.reply(200, json.dumps(view).encode(), "application/json")
            content_type = response.getheader("Content-Type", "")
            if not content_type.startswith("multipart/x-mixed-replace;"):
                return self.reply(502)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            started = True
            self.connection.settimeout(10)
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
            if not started:
                self.reply(503)
        finally:
            conn.close()

    def forward_android_frame(self):
        if not self.android_slots.acquire(blocking=False):
            return self.reply(503)
        conn = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=5)
        try:
            conn.request("GET", self.prefix + android_camera.FRAME_PATH)
            with conn.getresponse() as response:
                status = response.status
                if status == 200 and response.headers.get_content_type() == "image/jpeg":
                    frame = response.read(android_camera.MAX_JPEG + 1)
                    if 0 < len(frame) <= android_camera.MAX_JPEG:
                        status, body = 200, frame
                    else:
                        status, body = 503, b""
                else:
                    status, body = (status if status in (202, 404, 503) else 503), b""
        except (OSError, http.client.HTTPException):
            status, body = 503, b""
        finally:
            conn.close()
        try:
            self.connection.settimeout(5)
            self.reply(status, body, "image/jpeg" if status == 200 else "text/plain; charset=utf-8")
        except OSError:
            pass
        finally:
            self.android_slots.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--authority", required=True, help="MagicDNS hostname and HTTPS port")
    parser.add_argument("--owner-file", type=Path, required=True, help="file with the owner's Tailscale login")
    args = parser.parse_args()
    with MonitorServer(("127.0.0.1", VIEWER_PORT), Viewer) as server:
        server.owner = args.owner_file.read_text(encoding="utf-8").strip()
        if not server.owner:
            parser.error("Tailscaleアカウントを確認してください。")
        server.origin = "https://" + args.authority.lower()
        server.allowed_hosts = {args.authority.lower(), f"127.0.0.1:{VIEWER_PORT}", f"localhost:{VIEWER_PORT}"}
        server.serve_forever()
