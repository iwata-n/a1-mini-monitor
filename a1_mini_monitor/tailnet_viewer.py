"""Loopback upstream for Tailscale Serve. The monitor keeps its own port."""
import argparse
import http.client
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading

from . import android_camera, live_camera
from .resources import WEB_DIR

VIEWER_PORT = 18765
MONITOR_PORT = int(os.environ.get("A1_MONITOR_PORT", "8765"))
ADMIN_POSTS = {"/reference", "/reference/clear", "/start", "/stop", "/discover", "/ai-detection",
               "/ai-settings", "/slack-events", "/slack-delivery", "/slack-bot", "/slack-bot/test", live_camera.SETTINGS_PATH}


class Viewer(BaseHTTPRequestHandler):
    preview_slots = threading.BoundedSemaphore(2)
    android_slots = threading.BoundedSemaphore(8)

    def reply(self, status, body=b"", mime="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.privacy_headers()
        self.end_headers()
        self.wfile.write(body)

    def privacy_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")

    def valid_host(self):
        return self.headers.get("Host", "").lower() in self.server.allowed_hosts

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
                conn.request("GET", path)
            else:
                headers = {"Content-Type": self.headers.get_content_type(), "Origin": f"http://127.0.0.1:{MONITOR_PORT}"}
                if path == "/reference":
                    for key in ("X-Reference-Job", "X-Reference-Plate"):
                        headers[key] = self.headers.get(key, "")
                conn.request("POST", path, body, headers)
            response = conn.getresponse()
            self.reply(response.status, response.read(), response.getheader("Content-Type", "application/json"))
        except (OSError, http.client.HTTPException):
            self.problem(502, "監視サービスへの接続を確認してください。")
        finally:
            conn.close()

    def do_POST(self):
        if not self.valid_host() or not self.is_owner() or self.headers.get_all("Origin") != [self.server.origin]:
            return self.problem(403, "このMacと同じTailscaleアカウントの設定画面から操作してください。")
        if self.path not in ADMIN_POSTS and self.path != android_camera.SETTINGS_PATH:
            return self.reply(404)
        upload = self.path == "/reference"
        if self.headers.get_content_type() != ("application/octet-stream" if upload else "application/json"):
            return self.problem(415, "JSON形式で送信してください。")
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
            return self.problem(400, "入力内容を確認してください。")
        length = int(lengths[0])
        if not 0 < length <= (96 * 1024 * 1024 if upload else 2048):
            return self.problem(400, "入力内容を確認してください。")
        self.forward_setting(self.path, self.rfile.read(length))

    def do_GET(self):
        if not self.valid_host():
            return self.reply(403)
        if self.path == android_camera.SETTINGS_PATH:
            if not self.is_owner():
                return self.reply(403)
            return self.forward_setting(self.path)
        if self.path == android_camera.SCRIPT_PATH:
            return self.forward_setting(self.path)
        if self.path == android_camera.FRAME_PATH:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403)
            return self.forward_android_frame()
        if self.path in ("/reference/preview", "/print-preview.js"):
            if not self.is_owner() or self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403)
            if not self.preview_slots.acquire(blocking=False):
                return self.reply(503)
            try:
                self.connection.settimeout(10)
                return self.forward_setting(self.path)
            except OSError:
                return
            finally:
                self.preview_slots.release()
        if self.path == "/history":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403)
            return self.forward_setting(self.path)
        if self.path == "/anomalies" or self.path.startswith(("/anomalies/", "/inspection-events/")):
            if not self.is_owner() or self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.problem(403, "保存した写真は、このMacと同じTailscaleアカウントで確認できます。")
            return self.forward_setting(self.path)
        if self.path in ("/settings", "/slack-bot", "/reference", "/reference/current"):
            if not self.is_owner():
                return self.problem(403, "設定にはこのMacと同じTailscaleアカウントで接続してください。")
            return self.forward_setting(self.path)
        if self.path == "/":
            if self.is_owner():
                return self.forward_setting("/")
            page = (WEB_DIR / "tailnet-viewer.html").read_bytes()
            page = page.replace(b"<!--printer-telemetry-->", (WEB_DIR / "telemetry.html").read_bytes())
            page = page.replace(b"<!--android-camera-->", (WEB_DIR / "android-camera.html").read_bytes())
            return self.reply(200, page, "text/html; charset=utf-8")
        status_path = self.path in ("/status", live_camera.VIEW_STATUS_PATH)
        if not status_path and not re.fullmatch(r"/camera/[a-f0-9]{32}", self.path):
            return self.reply(404)
        if self.path != "/status" and self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403)
        conn = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=45)
        started = False
        try:
            conn.request("GET", self.path)
            response = conn.getresponse()
            if response.status != 200:
                return self.reply(404 if response.status == 404 else 502)
            if status_path:
                s = json.loads(response.read())
                if self.is_owner():
                    s.update(can_configure=True, minutes=s["preferences"]["minutes"])
                    return self.reply(200, json.dumps(s).encode(), "application/json")
                last = s.get("last") or {}
                view = {k: s.get(k) for k in ("phase", "next_check", "preview", "print_progress", "print_history",
                                              "history_id", "recheck_pending")}
                if view["print_history"]:
                    view["print_history"] = [{k: event[k] for k in ("time", "kind", "layer", "total") if k in event}
                                             for event in view["print_history"]]
                if view["print_progress"]:
                    job = view["print_progress"]
                    view["print_progress"] = {k: job[k] for k in ("state", "layer", "total", "eta", "remaining_minutes", "percent", "telemetry")
                                              if k in job}
                view["minutes"] = s["preferences"]["minutes"]
                view["ai_enabled"] = s["preferences"].get("ai_enabled", True)
                view["builtin_camera_enabled"] = s["preferences"].get("builtin_camera_enabled")
                view["last"] = {k: last[k] for k in ("time", "event", "printer_state", "progress", "verdict", "reason",
                                                      "recheck", "action_status", "resume_confirmed")
                                if k in last}
                return self.reply(200, json.dumps(view).encode(), "application/json")
            content_type = response.getheader("Content-Type", "")
            if not content_type.startswith("multipart/x-mixed-replace;"):
                return self.reply(502)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.privacy_headers()
            self.end_headers()
            started = True
            self.connection.settimeout(10)
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            if not started:
                self.reply(503)
        finally:
            conn.close()

    def forward_android_frame(self):
        if not self.android_slots.acquire(blocking=False):
            return self.reply(503)
        conn = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=5)
        try:
            conn.request("GET", android_camera.FRAME_PATH)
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

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--authority", required=True, help="MagicDNS hostname and HTTPS port")
    parser.add_argument("--owner-file", type=Path, required=True, help="file with the owner's Tailscale login")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", VIEWER_PORT), Viewer) as server:
        server.owner = args.owner_file.read_text(encoding="utf-8").strip()
        if not server.owner:
            parser.error("Tailscaleアカウントを確認してください。")
        server.origin = "https://" + args.authority.lower()
        server.allowed_hosts = {args.authority.lower(), f"127.0.0.1:{VIEWER_PORT}", f"localhost:{VIEWER_PORT}"}
        server.serve_forever()
