"""Loopback-only settings and monitor controls for the A1 mini."""
import ipaddress
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import webbrowser
from urllib.parse import unquote
from dataclasses import asdict, replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import anomalies, model_reference
from . import android_camera, live_camera
from .slack_bot import deliver_bot, save_token
from .discovery import discover
from .lan_codes import resolve
from .openai_inspection import api_key
from .preferences import NOTIFICATION_EVENTS, Preferences, model_names, slack_url
from .print_events import PrintStart
from .printer_link import PrinterLink
from .printer_reference import AutomaticReference
from .resources import WEB_DIR
from .telemetry_history import TelemetryHistory


class MonitorSession:
    def __init__(self, args, run_check, make_tls, check_login, interval, watch=None, camera=None, burst_size=8):
        self.args = args
        self.run_check = run_check
        self.make_tls = make_tls
        self.check_login = check_login
        self.webhook = None
        self.prefs = Preferences(minutes=interval // 60)
        self.models = model_names()
        self.next_check = None
        self.recheck_pending = False
        self.camera = camera
        self.burst_size = burst_size
        self.watch = watch
        self.event_status = ""
        self.live = None
        self.print_progress = None
        self.auto_reference = None
        self.settings_path = args.output / "printer.json"
        self.android_camera = android_camera.AndroidCamera(
            args.output, interface=os.getenv("A1_ANDROID_CAMERA_INTERFACE"))
        self.host = os.getenv("BAMBU_IP", "")
        self.serial = os.getenv("BAMBU_SERIAL", "")
        self.enabled = False
        if self.settings_path.exists():
            saved = json.loads(self.settings_path.read_text())
            self.host, self.serial = saved["host"], saved["serial"]
            self.enabled = saved.get("enabled", True)
            stored = saved.get("preferences", {})
            if "slack_transport" not in stored and (stored.get("slack_normal") or stored.get("slack_anomaly")):
                stored["slack_transport"] = "webhook"
            self.prefs = Preferences.parse(stored)
        self.lock = threading.Lock()
        self.history = TelemetryHistory(self.args.output, self.serial)
        self.history_views_lock = threading.Lock()
        self.history_views = {}
        self.phase = "stopped"
        self.last = None
        self.error = ""
        self.stop_requested = threading.Event()
        self.wake_check = threading.Event()
        self.inspection_revision = 0

    def snapshot(self, *, view_camera=False):
        with self.lock:
            if view_camera and self.live:
                self.live.request_view()
            progress = self.print_progress
            public_progress = {k: v for k, v in progress.items() if k != "_reference_run"} if progress else None
            state = dict(print_progress=public_progress, event_status=self.event_status, phase=self.phase, last=self.last, error=self.error, preview=self.live.snapshot() if self.live else None,
                         preferences=asdict(self.prefs), next_check=self.next_check, recheck_pending=self.recheck_pending)
            state["auto_reference"] = self.auto_reference.snapshot() if self.auto_reference else None
            state["builtin_camera_configurable"] = self.settings_path.exists()
            if self.phase == "stopped":
                state.update(host=self.host, serial=self.serial, models=self.models)
            history = self.history
        state["preview_key"] = model_reference.preview_identity(self.args.output, progress)
        job = state["print_progress"] or {}
        now = int(time.time())
        state["history_id"] = history.id
        state["print_history"] = self.history_with_views(history.events(now))
        if not job.get("telemetry"):
            series = history.snapshot(now)
            latest = max((points[-1][0] for points in series.values() if points), default=None)
            if latest is not None:
                state["print_progress"] = {**job, "telemetry": {"historical": True, "updated_at": latest,
                                                               "history_end": now, "history": series}}
        if history.error:
            state["event_status"] = history.error
        return state

    def history_with_views(self, events):
        keys = {event["inspection"] for event in events if "inspection" in event}
        with self.history_views_lock:
            missing = keys - self.history_views.keys()
            views = {key: self.history_views.get(key, []) for key in keys}
            if missing:
                try:
                    for record in anomalies.check_reports(self.args.output):
                        key = anomalies.inspection_photo_name(record)
                        if key in missing:
                            views[key] = anomalies.inspection_views(record)
                            missing.remove(key)
                            if not missing:
                                break
                except OSError:
                    # Leave unread entries eligible for a retry without hiding the event list.
                    for key in missing:
                        views.pop(key, None)
            self.history_views = views
        for event in events:
            if cameras := views.get(event.get("inspection")):
                event["camera_views"] = cameras
        return events

    def save_settings(self, host, serial, prefs, enabled):
        self.args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.args.output, delete=False) as f:
                tmp = Path(f.name)
                json.dump({"host": host, "serial": serial, "preferences": asdict(prefs), "enabled": enabled}, f)
            tmp.replace(self.settings_path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        self.enabled = enabled

    def update_ai_detection(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("AI異常検知の設定を確認してください。")
        with self.lock:
            if self.phase in ("stopped", "stopping"):
                raise RuntimeError("監視中にAI異常検知を切り替えてください。")
            if enabled == self.prefs.ai_enabled:
                return
            prefs = replace(self.prefs, ai_enabled=enabled)
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs
            self.inspection_revision += 1
            self.next_check = None
            self.recheck_pending = False
            if not enabled:
                self.phase = "waiting"
                self.live.wake_samples()
            self.wake_check.set()

    def update_builtin_camera(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("内蔵カメラの設定を確認してください。")
        with self.lock:
            if not self.settings_path.exists():
                raise ValueError("先にプリンターの接続設定を保存してください。")
            previous = self.prefs.builtin_camera_enabled
            if previous == enabled:
                return
            prefs = replace(self.prefs, builtin_camera_enabled=enabled)
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs
            if self.live:
                self.live.set_enabled(enabled)
            if previous is False or not enabled:
                self.inspection_revision += 1
                self.next_check = None
                self.recheck_pending = False
                if self.phase == "checking" and not enabled:
                    self.phase = "waiting"
                self.wake_check.set()

    def notification_settings(self):
        with self.lock:
            return self.prefs, self.webhook

    def update_ai_settings(self, data):
        fields = ("minutes", "model", "blurry", "anomaly", "ai_provider", "api_model")
        with self.lock:
            if self.phase != "stopped":
                raise RuntimeError("画像判定の設定を変更するには、監視を停止してください。")
            prefs = Preferences.parse({**asdict(self.prefs), **{key: data[key] for key in fields if key in data}})
            if prefs.ai_provider == "openai" and (prefs.ai_enabled or data.get("api_key")):
                api_key(data.get("api_key", ""))
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs

    def update_slack_delivery(self, data):
        fields = ("slack_transport", "cool_bed_c")
        with self.lock:
            if self.phase != "stopped":
                raise RuntimeError("Slackの投稿方法や通知温度を変更するには、監視を停止してください。")
            prefs = Preferences.parse({**asdict(self.prefs), **{key: data[key] for key in fields if key in data}})
            entered = data.get("webhook", "")
            webhook = None
            if prefs.slack_transport == "webhook":
                serial = data.get("serial") or self.serial
                if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial):
                    raise ValueError("プリンター接続のシリアル番号を半角英数字で入力してください。")
                saved_url = slack_url(serial, entered)
                if serial.upper() == self.serial.upper():
                    webhook = saved_url
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs, self.webhook = prefs, webhook

    def update_notifications(self, selected):
        with self.lock:
            if not self.settings_path.exists() or not (self.host and self.serial):
                raise ValueError("監視画面で先にプリンター設定を保存してください。")
            prefs = Preferences.parse({**asdict(self.prefs), "notifications": selected})
            webhook = self.webhook
            if prefs.slack_transport == "webhook" and prefs.notifications and not webhook:
                webhook = slack_url(self.serial, "")
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs, self.webhook = prefs, webhook
            return prefs.notifications

    def maintain(self, shutdown):
        while not shutdown.is_set():
            with self.lock:
                resume = self.enabled and self.phase == "stopped"
                offline_history = self.history if self.phase == "stopped" else None
                data = {"host": self.host, "serial": self.serial, "code": ""}
            if offline_history is not None:
                offline_history.expire_saved()
            if resume:
                try:
                    self.start(data, automatic=True)
                except (OSError, RuntimeError, ValueError) as err:
                    with self.lock:
                        if self.phase == "stopped" and self.enabled:
                            self.error = str(err)
            shutdown.wait(30)

    def start(self, data, automatic=False):
        if not isinstance(data, dict):
            raise ValueError("接続情報を入力してください。")
        host, serial, code = (data.get(key) for key in ("host", "serial", "code"))
        try:
            host = str(ipaddress.ip_address(host.strip()))
        except (ValueError, AttributeError):
            raise ValueError("有効なIPアドレスを入力してください。") from None
        if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial.strip()):
            raise ValueError("シリアル番号を半角英数字で入力してください。")
        serial = serial.strip()
        with self.lock:
            if automatic and (not self.enabled or self.phase != "stopped"
                              or (host, serial) != (self.host, self.serial)):
                return
            if self.phase != "stopped":
                raise RuntimeError("監視がすでに動作しています。")
            prefs = data.get("preferences", asdict(self.prefs))
            if not isinstance(prefs, dict):
                raise ValueError("監視設定を確認してください。")
            prefs = Preferences.parse({"ai_enabled": self.prefs.ai_enabled, **prefs,
                                       "builtin_camera_enabled": self.prefs.builtin_camera_enabled})
            webhook = None
            if prefs.slack_transport == "webhook" and prefs.notifications:
                webhook = slack_url(serial, data.get("webhook", ""))
            code = resolve(serial, code)
            if prefs.ai_provider == "openai" and (data.get("api_key") or
                    (prefs.ai_enabled and prefs.builtin_camera_enabled is not False)):
                api_key(data.get("api_key", ""))
            if not automatic:
                self.save_settings(host, serial, prefs, True)
            self.host, self.serial, self.prefs, self.webhook = host, serial, prefs, webhook
            if serial.upper() != self.history.printer:
                self.history = TelemetryHistory(self.args.output, serial)
            self.last, self.error, self.event_status = None, "", ""
            self.stop_requested.clear()
            self.phase = "checking"
            self.print_progress = None
            self.live = live_camera.LiveCamera(prefs.builtin_camera_enabled)
            threading.Thread(target=self._run, args=(host, serial, code, webhook), daemon=True).start()

    def stop(self, remember=True):
        with self.lock:
            if remember and self.enabled:
                self.save_settings(self.host, self.serial, self.prefs, False)
            if self.phase != "stopped":
                self.phase = "stopping"
                self.stop_requested.set()
                self.live.close()
                self.wake_check.set()

    def _run(self, host, serial, code, webhook):
        workers = []
        live = self.live
        link = PrinterLink() if self.watch else None
        guard = PrintStart()
        def set_progress(value):
            nonlocal guard
            with self.lock:
                previous = self.print_progress or {}
                current = value or {}
                previous_run = previous.get("_reference_run")
                current_run = current.get("_reference_run")
                if (current.get("state") in ("PREPARE", "RUNNING") and
                        (previous.get("state") in ("FINISH", "IDLE", "FAILED")
                         or previous_run and current_run and previous_run != current_run)):
                    guard = PrintStart()
                    self.wake_check.set()
                elif previous.get("layer") == 0 and (current.get("layer") or 0) > 0:
                    self.wake_check.set()
                elif guard.recheck and previous.get("state") == "PAUSE" and current.get("state") != "PAUSE":
                    self.wake_check.set()
                self.print_progress = value
                if self.auto_reference is not None:
                    self.auto_reference.observe(value)

        def event_status(message):
            with self.lock:
                self.event_status = message
        try:
            tls = self.make_tls()
            if self.camera:
                def open_frames(cancelled):
                    return self.camera(host, serial, code, tls, continuous=True, cancelled=cancelled)
                workers.append(threading.Thread(target=live.run, args=(open_frames,), daemon=True))
            if self.watch:
                automatic = AutomaticReference(self.args.output, host, serial, code, tls, self.stop_requested)
                with self.lock:
                    self.auto_reference = automatic
                workers.append(threading.Thread(target=automatic.run, daemon=True))
                workers.append(threading.Thread(target=self.watch, args=(host, serial, code, tls, self.args.output,
                               self.prefs, webhook, self.stop_requested, event_status, live, set_progress, self.notification_settings, link, self.history), daemon=True))
            for worker in workers:
                worker.start()
            if self.stop_requested.is_set():
                return
            verify_codex = not getattr(self.args, "service", False) and self.prefs.ai_provider == "codex"
            while not self.stop_requested.is_set():
                start = time.monotonic()
                with self.lock:
                    if self.stop_requested.is_set():
                        break
                    prefs = self.prefs
                    revision = self.inspection_revision
                    inspect = prefs.ai_enabled and prefs.builtin_camera_enabled is not False
                    self.phase = "checking" if inspect else "waiting"
                    self.next_check = None
                    self.wake_check.clear()
                    current_guard = guard
                if not inspect:
                    self.wake_check.wait()
                    continue

                def inactive():
                    return (self.stop_requested.is_set() or current_guard is not guard
                            or revision != self.inspection_revision)

                login_error = None
                if verify_codex and not inactive():
                    try:
                        self.check_login()
                        verify_codex = False
                    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
                        login_error = str(err)
                if inactive():
                    continue
                if login_error is not None:
                    result = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "event": "analysis_error", "error": login_error}
                else:
                    result = self.run_check(host, serial, code, tls, self.args, prefs, webhook,
                                            inactive, frames=lambda: live.sample(self.burst_size, cancelled=inactive, timestamped=True),
                                            notification_settings=self.notification_settings, start_guard=current_guard, printer_link=link,
                                            paused_frames=lambda: live.sample(self.burst_size, paused=True, cancelled=inactive,
                                                                              timestamped=True),
                                            history=self.history, commit_lock=self.lock, android=self.android_camera)
                delay = max(0, prefs.minutes * 60 - (time.monotonic() - start))
                if login_error is not None or result["event"] in ("idle", "printer_error", "job_changed"):
                    delay = 30
                if result.get("event") == "quality_skip":
                    delay = 600
                if (result.get("event") == "startup_wait" and not result.get("waiting_for_extrusion")
                        or result.get("startup_check")):
                    delay = 30
                if current_guard.recheck:
                    delay = max(0, current_guard.recheck.due - time.monotonic())
                with self.lock:
                    if revision != self.inspection_revision or current_guard is not guard:
                        continue
                    if result["event"] != "recheck_wait":
                        self.last = result
                    self.recheck_pending = current_guard.recheck is not None
                    if not self.stop_requested.is_set():
                        self.phase = "waiting"
                        self.next_check = time.time() + delay
                self.wake_check.wait(delay)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
            with self.lock:
                self.error = str(err)
        finally:
            self.stop_requested.set()
            live.close()
            for worker in workers:
                worker.join()
            with self.lock:
                self.phase = "stopped"
                self.print_progress = None
                self.auto_reference = None
                self.next_check = None
                self.recheck_pending = False


class Handler(BaseHTTPRequestHandler):
    preview_slots = threading.BoundedSemaphore(2)

    def reply(self, status, data, mime="application/json"):
        if mime == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.path == android_camera.FRAME_PATH:
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)

    def reply_page(self, title, fragment):
        shell = (WEB_DIR / "shell.html").read_text(encoding="utf-8")
        html = shell.replace("<!--page-title-->", title).replace("<!--page-->", fragment)
        self.reply(200, html.encode(), "text/html; charset=utf-8")

    def local_host(self):
        return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}",
                                           f"localhost:{self.server.server_port}"}

    def reply_status(self, *, view_camera=False):
        session = self.server.session
        state = session.snapshot(view_camera=view_camera)
        versions = []
        for name in (model_reference.DB, model_reference.AUTO_DB):
            if name == model_reference.AUTO_DB and (state["auto_reference"] or {}).get("state") != "ready":
                continue
            try:
                versions.append(f"{name}:{(session.args.output / name).stat().st_mtime_ns}")
            except FileNotFoundError:
                pass
        state["reference_version"] = "|".join(versions) or None
        return self.reply(200, state)

    def do_GET(self):
        if not self.local_host():
            return self.reply(403, {})
        if self.path in (model_reference.PREVIEW_SCRIPT, android_camera.SCRIPT_PATH):
            script = (WEB_DIR / self.path.lstrip("/")).read_bytes()
            return self.reply(200, script, "text/javascript; charset=utf-8")
        if self.path == android_camera.SETTINGS_PATH:
            return self.reply(200, self.server.session.android_camera.settings())
        if self.path == android_camera.FRAME_PATH:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            status, frame = self.server.session.android_camera.get_frame()
            self.connection.settimeout(5)
            try:
                return self.reply(status, frame or b"", "image/jpeg" if frame else "text/plain")
            except OSError:
                return
        if self.path == model_reference.PREVIEW_URL:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            if not self.preview_slots.acquire(blocking=False):
                return self.reply(503, {})
            try:
                return self.reply_print_preview()
            except (OSError, ValueError):
                return
            finally:
                self.preview_slots.release()
        if self.path == "/reference/current":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            session = self.server.session
            with session.lock:
                progress = session.print_progress
            return self.reply(200, model_reference.dashboard_view(session.args.output, progress))
        if self.path == "/reference":
            return self.reply(200, {"reference": model_reference.lookup(self.server.session.args.output)})
        if self.path in ("/", "/settings", "/slack-bot"):
            page = "monitor.html" if self.path == "/" else "settings.html"
            options = "".join(f'<label class="check"><input type="checkbox" name="notification" value="{key}">{label}</label>'
                              for key, label in NOTIFICATION_EVENTS.items())
            fragment = (WEB_DIR / page).read_text(encoding="utf-8").replace("<!--notification-options-->", options)
            if page == "monitor.html":
                fragment = fragment.replace("<!--printer-telemetry-->", (WEB_DIR / "telemetry.html").read_text(encoding="utf-8"))
                fragment = fragment.replace("<!--print-preview-->", (WEB_DIR / "print-preview.html").read_text(encoding="utf-8"))
                fragment = fragment.replace("<!--android-camera-->", (WEB_DIR / "android-camera.html").read_text(encoding="utf-8"))
            else:
                camera_settings = (WEB_DIR / "android-camera-settings.html").read_text(encoding="utf-8")
                fragment = fragment.replace("</main>", camera_settings + "</main>", 1)
            title = "造形監視" if self.path == "/" else "設定"
            return self.reply_page(title, fragment)
        if self.path == "/status":
            return self.reply_status()
        if self.path == live_camera.VIEW_STATUS_PATH:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            return self.reply_status(view_camera=True)
        if self.path == "/history":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            session = self.server.session
            with session.lock:
                history = session.history
            now = int(time.time())
            return self.reply(200, {"id": history.id, "end": now, "readings": history.snapshot(now, extended=True)})
        if self.path.startswith("/inspection-events/"):
            return self.inspection_event()
        if self.path == "/anomalies" or self.path.startswith("/anomalies/"):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            output = self.server.session.args.output
            if self.path == "/anomalies":
                return self.reply_page("異常検知の写真", anomalies.gallery(output))
            name = self.path.removeprefix("/anomalies/")
            if anomalies.PHOTO_NAME.fullmatch(name):
                path = output / "anomalies" / name
                if not path.exists():
                    path, _ = anomalies.evidence(output).get(name, (None, ""))
                if path and not path.is_symlink() and path.is_file():
                    try:
                        image = path.read_bytes()
                    except FileNotFoundError:
                        return self.reply(404, {})
                    return self.reply(200, image, "image/jpeg")
            return self.reply(404, {})
        if self.path.startswith("/camera/"):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reply(403, {})
            live = self.server.session.live
            if live is None or live.snapshot().get("url") != self.path:
                return self.reply(404, {})
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=a1frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.connection.settimeout(10)
            try:
                for frame in live.frames(self.path, cancelled=lambda: not live.view_active(self.path)):
                    if not live.view_active(self.path):
                        break
                    self.wfile.write(f"--a1frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode())
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                self.wfile.write(b"--a1frame--\r\n")
            except OSError:
                pass  # The viewer disconnected or stopped reading.
            return
        if self.path == "/favicon.ico":
            return self.reply(204, b"", "image/x-icon")
        self.reply(404, {})

    def reply_print_preview(self):
        session = self.server.session
        output = session.args.output
        with session.lock:
            progress = session.print_progress
        key = model_reference.preview_identity(output, progress)
        payload = model_reference.dashboard_preview(output, progress)
        with session.lock:
            current = session.print_progress
        if key != model_reference.preview_identity(output, current):
            return self.reply(409, {})
        self.connection.settimeout(10)
        envelope = b'{"key":"' + key.encode("ascii") + b'","preview":' + payload + b"}"
        return self.reply(200, envelope, "application/json; charset=utf-8")

    def inspection_event(self):
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {})
        match = re.fullmatch(r"/inspection-events/([0-9]{1,12})/([a-z_]+)(?:/([0-9-]+\.jpg))?(?:/(photo|android-photo))?", self.path)
        if not match:
            return self.reply(404, {})
        stamp, kind, key, image = match.groups()
        if kind not in anomalies.DETAIL_EVENTS or (key and not anomalies.PHOTO_NAME.fullmatch(key)):
            return self.reply(404, {})
        session = self.server.session
        with session.lock:
            history = session.history
        events = [event for event in history.events(int(time.time())) if event["time"] == int(stamp)
                  and event["kind"] == kind and event.get("inspection") == key]
        if len(events) != 1:
            return self.reply(404, {})
        try:
            record = anomalies.find_inspection(session.args.output, events[0])
            if record is None:
                return self.reply(404, {})
            if image:
                photo = anomalies.inspection_file(session.args.output, record, android=image == "android-photo")
                return self.reply(200, photo.read_bytes(), "image/jpeg") if photo else self.reply(404, {})
            photo = anomalies.inspection_file(session.args.output, record)
            android_photo = anomalies.inspection_file(session.args.output, record, android=True)
        except FileNotFoundError:
            return self.reply(404, {})
        except OSError:
            return self.reply(503, {})
        detail = {key: record[key] for key in ("verdict", "reason", "error", "frames", "sharpness",
                                                "model_reference", "camera_views", "retaken", "action_status") if key in record}
        if photo is not None:
            detail["photo_url"] = self.path + "/photo"
        if android_photo is not None:
            detail["android_photo_url"] = self.path + "/android-photo"
        return self.reply(200, detail)

    def do_POST(self):
        if not self.local_host() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
            return self.reply(403, {"error": "設定画面から操作してください。"})
        if self.path == "/reference":
            if self.headers.get_content_type() != "application/octet-stream":
                return self.reply(415, {})
            lengths = self.headers.get_all("Content-Length") or []
            if (self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdecimal()
                    or len(lengths[0]) > 9 or not 0 < int(lengths[0]) <= model_reference.MAX_UPLOAD):
                return self.reply(413, {"error": "3MFは96 MiBまでです。"})
            if not self.server.reference_lock.acquire(blocking=False):
                return self.reply(409, {"error": "別の3MFを解析中です。"})
            try:
                data = self.rfile.read(int(lengths[0]))
                info = model_reference.register(self.server.session.args.output, data,
                        unquote(self.headers.get("X-Reference-Job", "")), int(self.headers.get("X-Reference-Plate", "1")))
                return self.reply(200, {"reference": info})
            except (ValueError, OSError) as err:
                return self.reply(400, {"error": str(err)})
            finally:
                self.server.reference_lock.release()
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                return self.reply(400, {"error": "入力内容を確認してください。"})
            data = json.loads(self.rfile.read(length))
            if self.path == android_camera.SETTINGS_PATH:
                url = data.get("url") if isinstance(data, dict) else None
                return self.reply(200, self.server.session.android_camera.configure(url))
            if self.path == "/reference/clear":
                with self.server.reference_lock:
                    (self.server.session.args.output / model_reference.DB).unlink(missing_ok=True)
                return self.reply(200, {"reference": None})
            if self.path == "/slack-events":
                selected = data.get("notifications") if isinstance(data, dict) else None
                return self.reply(200, {"notifications": self.server.session.update_notifications(selected)})
            if self.path in ("/ai-settings", "/slack-delivery"):
                if not isinstance(data, dict):
                    raise ValueError("設定を確認してください。")
                if self.path == "/ai-settings":
                    self.server.session.update_ai_settings(data)
                else:
                    self.server.session.update_slack_delivery(data)
                return self.reply(200, {})
            if self.path == "/ai-detection":
                enabled = data.get("ai_enabled") if isinstance(data, dict) else None
                self.server.session.update_ai_detection(enabled)
                return self.reply_status()
            if self.path == live_camera.SETTINGS_PATH:
                enabled = data.get("builtin_camera_enabled") if isinstance(data, dict) else None
                self.server.session.update_builtin_camera(enabled)
                return self.reply_status()
            if self.path == "/slack-bot":
                name = save_token(data.get("token") if isinstance(data, dict) else None)
                return self.reply(200, {"bot": name})
            if self.path == "/slack-bot/test":
                if data != {}:
                    return self.reply(400, {"error": "テスト投稿の内容は固定です。"})
                link = deliver_bot("A1 mini 造形監視Botの接続テストです。")
                return self.reply(200, {"permalink": link})
            if self.path == "/discover":
                if not self.server.discovery_lock.acquire(blocking=False):
                    return self.reply(409, {"error": "別の画面で検索中です。少し待って再検索してください。"})
                try:
                    printers = discover()
                except OSError:
                    return self.reply(503, {"error": "LAN検索を開始できません。ネットワークへのアクセスを確認してください。"})
                finally:
                    self.server.discovery_lock.release()
                return self.reply(200, {"printers": printers})
            if self.path == "/start":
                self.server.session.start(data)
            elif self.path == "/stop":
                self.server.session.stop()
            else:
                return self.reply(404, {})
        except ValueError as err:
            return self.reply(400, {"error": str(err)})
        except RuntimeError as err:
            return self.reply(409, {"error": str(err)})
        except OSError:
            return self.reply(500, {"error": "設定を保存できません。保存先を確認してください。"})
        self.reply(200, self.server.session.snapshot())

    def log_message(self, fmt, *args):
        pass  # Avoid printing a line for each status poll.


def serve(args, run_check, make_tls, check_login, interval, watch=None, camera=None, burst_size=8):
    session = MonitorSession(args, run_check, make_tls, check_login, interval, watch, camera, burst_size)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.session = session
        server.reference_lock = threading.Lock()
        server.discovery_lock = threading.Lock()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"造形監視  {url}", flush=True)
        shutdown = threading.Event()
        threading.Thread(target=session.android_camera.run, daemon=True).start()
        if args.service:
            threading.Thread(target=session.maintain, args=(shutdown,), daemon=True).start()
        if not args.service and not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        finally:
            shutdown.set()
            session.android_camera.close()
            session.stop(remember=False)
